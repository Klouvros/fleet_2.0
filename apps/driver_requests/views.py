import csv
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_crm_cache
from apps.core.models import AuditLog
from apps.core.permissions import admin_required, require_module_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime
from apps.driver_requests.curb import fetch_cab_drivers_from_curb
from apps.driver_requests.forms import (
    VALID_MVR_STATUSES,
    CurbApiSettingsForm,
    parse_and_validate_driver_request,
    parse_bekmans_override_value,
    parse_curb_override_value,
    post_contains_override_fields,
)
from apps.driver_requests.models import (
    FULFILLMENT_STEPS,
    VALID_FULFILLMENT_STEP_KEYS,
    VALID_MANUAL_STEP_KEYS,
    CurbApiSettings,
    CurbFleetReconciliation,
    CurbFleetSyncRun,
    DriverChangeItem,
    DriverChangeRequest,
)
from apps.driver_requests.permissions import (
    driver_requests_admin_required,
    driver_requests_write_required,
    user_can_write_driver_requests,
    user_is_driver_requests_admin,
)
from apps.driver_requests.services import (
    build_item_snapshot_kwargs,
    completed_requests_q,
    enrich_requests_with_live_bekmans,
    get_curb_reconciliation_summary,
    get_driver_requests_kpis,
    lookup_driver_profile,
    lookup_medallion_drivers,
    open_requests_q,
    reconcile_curb_for_open_requests,
    reconcile_fleet_curb,
    safe_reconcile_open_driver_requests,
    sanitize_csv_cell,
    sync_crm_insurance_from_driver_request,
)

VALID_RECON_FILTERS = (
    "mismatches",
    "unaddressed",
    "in_curb_only",
    "in_bekmans_only",
    "errors",
    "matched",
    "excluded",
)


def _parse_board_filters(request) -> dict:
    tab = (request.GET.get("tab") or "open").strip().lower()
    if tab not in ("open", "reconciliation", "completed", "cancelled"):
        tab = "open"

    q = (request.GET.get("q") or "").strip()
    request_type = (request.GET.get("request_type") or "").strip().upper()
    if request_type not in ("ADD", "REMOVE", "ADD_REMOVE"):
        request_type = ""

    urgency = (request.GET.get("urgency") or "").strip().lower()
    if urgency not in ("urgent", "next_week"):
        urgency = ""

    missing_step = (request.GET.get("missing_step") or "").strip().lower()
    if missing_step not in VALID_FULFILLMENT_STEP_KEYS:
        missing_step = ""

    mvr = (request.GET.get("mvr") or "").strip()
    if mvr != "pending" and mvr not in VALID_MVR_STATUSES:
        mvr = ""

    recon_filter = (request.GET.get("recon_filter") or "mismatches").strip().lower()
    if recon_filter not in VALID_RECON_FILTERS:
        recon_filter = "mismatches"

    return {
        "tab": tab,
        "q": q,
        "request_type": request_type,
        "urgency": urgency,
        "missing_step": missing_step,
        "mvr": mvr,
        "recon_filter": recon_filter,
    }


def _recon_row_matches_query(row: CurbFleetReconciliation, q_lower: str) -> bool:
    if q_lower in (row.medallion_no or "").lower():
        return True
    if q_lower in (row.curb_error or "").lower():
        return True
    if q_lower in (row.exclude_reason or "").lower():
        return True
    for bucket in (
        row.rate_card_drivers,
        row.curb_drivers,
        row.in_curb_only,
        row.in_bekmans_only,
    ):
        for entry in bucket or []:
            if not isinstance(entry, dict):
                continue
            for val in (entry.get("hack"), entry.get("raw_hack"), entry.get("name")):
                if val and q_lower in str(val).lower():
                    return True
    return False


def _get_filtered_reconciliation_rows(
    recon_filter: str,
    q: str,
    open_request_medallions: dict[str, int],
) -> list[CurbFleetReconciliation]:
    qs = CurbFleetReconciliation.objects.select_related("excluded_by")

    if recon_filter == "excluded":
        qs = qs.filter(is_excluded=True)
    elif recon_filter == "matched":
        qs = qs.filter(
            is_in_active_scope=True,
            is_excluded=False,
            status=CurbFleetReconciliation.Status.MATCHED,
        )
    elif recon_filter == "errors":
        qs = qs.filter(
            is_in_active_scope=True,
            is_excluded=False,
            status=CurbFleetReconciliation.Status.CURB_ERROR,
        )
    elif recon_filter == "in_curb_only":
        qs = qs.filter(
            is_in_active_scope=True,
            is_excluded=False,
            status=CurbFleetReconciliation.Status.MISMATCH,
            mismatch_type__in=[
                CurbFleetReconciliation.MismatchType.IN_CURB_ONLY,
                CurbFleetReconciliation.MismatchType.BOTH,
            ],
        )
    elif recon_filter == "in_bekmans_only":
        qs = qs.filter(
            is_in_active_scope=True,
            is_excluded=False,
            status=CurbFleetReconciliation.Status.MISMATCH,
            mismatch_type__in=[
                CurbFleetReconciliation.MismatchType.IN_BEKMANS_ONLY,
                CurbFleetReconciliation.MismatchType.BOTH,
            ],
        )
    else:
        # "mismatches" or "unaddressed"
        qs = qs.filter(
            is_in_active_scope=True,
            is_excluded=False,
            status=CurbFleetReconciliation.Status.MISMATCH,
        )

    rows = list(qs.order_by("medallion_no"))

    if recon_filter == "unaddressed":
        rows = [r for r in rows if r.medallion_no not in open_request_medallions]

    q_lower = (q or "").strip().lower()
    if q_lower:
        rows = [r for r in rows if _recon_row_matches_query(r, q_lower)]

    for row in rows:
        row.open_request_pk = open_request_medallions.get(row.medallion_no)

    return rows


def _build_filtered_queryset(filters: dict):
    tab = filters["tab"]
    qs = (
        DriverChangeRequest.objects.select_related(
            "submitted_by",
            "overridden_by",
            "bekmans_done_by",
            "curb_done_by",
            "charged_done_by",
            "ins_done_by",
            "cancelled_by",
            "crm_opportunity",
            "crm_case",
        )
        .prefetch_related("items")
    )

    if tab == "open":
        qs = qs.filter(open_requests_q())
    elif tab == "completed":
        qs = qs.filter(completed_requests_q())
    else:
        qs = qs.filter(is_cancelled=True)

    if filters["q"]:
        q_text = filters["q"]
        qs = qs.filter(
            Q(medallion_no__icontains=q_text)
            | Q(notes__icontains=q_text)
            | Q(items__hack_license__icontains=q_text)
            | Q(items__driver_name_snapshot__icontains=q_text)
        ).distinct()

    if filters["request_type"]:
        qs = qs.filter(request_type=filters["request_type"])

    if filters["urgency"] == "urgent":
        qs = qs.filter(add_timing=DriverChangeRequest.AddTiming.URGENT)
    elif filters["urgency"] == "next_week":
        qs = qs.filter(
            Q(add_timing=DriverChangeRequest.AddTiming.NEXT_WEEK)
            | Q(remove_timing=DriverChangeRequest.RemoveTiming.NEXT_WEEK)
        )

    if filters["missing_step"]:
        qs = qs.filter(**{f"{filters['missing_step']}_done": False})

    if filters["mvr"] == "pending":
        qs = qs.filter(mvr_payment_status="")
    elif filters["mvr"]:
        qs = qs.filter(mvr_payment_status=filters["mvr"])

    if tab == "open":
        qs = qs.annotate(
            urgent_rank=Case(
                When(add_timing=DriverChangeRequest.AddTiming.URGENT, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by("urgent_rank", "created_at", "id")
    elif tab == "completed":
        qs = qs.order_by("-completed_at", "-updated_at", "-id")
    else:
        qs = qs.order_by("-cancelled_at", "-updated_at", "-id")

    return qs


def _filters_to_querystring(filters: dict) -> str:
    params = {"tab": filters["tab"]}
    for key in ("q", "request_type", "urgency", "missing_step", "mvr"):
        if filters[key]:
            params[key] = filters[key]
    return urlencode(params)


def _override_bool_form_value(val: bool | None) -> str:
    if val is True:
        return "done"
    if val is False:
        return "pending"
    return "auto"


def _apply_admin_overrides(
    req_obj: DriverChangeRequest,
    *,
    actor,
    clear_override: bool,
    bekmans_override: bool | None,
    curb_override: bool | None,
    net_change_override: int | None,
    override_reason: str,
) -> tuple[bool, bool]:
    """
    Mutate Admin override fields on req_obj in place (caller saves inside transaction).
    Returns (override_changed, should_reconcile_bekmans).
    """
    old_ov = (
        req_obj.bekmans_override,
        req_obj.curb_override,
        req_obj.net_change_override,
        req_obj.override_reason,
    )
    now = timezone.now()
    should_reconcile = False

    if clear_override:
        if req_obj.bekmans_override is not None:
            should_reconcile = True
            req_obj.completed_at = None
        if req_obj.curb_override is not None:
            req_obj.completed_at = None
        req_obj.bekmans_override = None
        req_obj.curb_override = None
        req_obj.net_change_override = None
        req_obj.override_reason = ""
        req_obj.overridden_by = None
        req_obj.overridden_at = None
    else:
        old_bekmans_ov = req_obj.bekmans_override
        old_curb_ov = req_obj.curb_override
        req_obj.bekmans_override = bekmans_override
        req_obj.curb_override = curb_override
        req_obj.net_change_override = net_change_override
        req_obj.override_reason = override_reason

        if bekmans_override is True:
            req_obj.bekmans_done = True
            req_obj.bekmans_done_at = now
            req_obj.bekmans_done_by = actor
        elif bekmans_override is False:
            req_obj.bekmans_done = False
            req_obj.bekmans_done_at = None
            req_obj.bekmans_done_by = None
            req_obj.completed_at = None
        elif old_bekmans_ov is not None:
            # Returned to Auto from an explicit override -> re-open completed_at so reconciliation evaluates fresh
            req_obj.completed_at = None
            should_reconcile = True

        if curb_override is True:
            req_obj.curb_done = True
            req_obj.curb_done_at = now
            req_obj.curb_done_by = actor
            req_obj.curb_last_error = ""
        elif curb_override is False:
            req_obj.curb_done = False
            req_obj.curb_done_at = None
            req_obj.curb_done_by = None
            req_obj.completed_at = None
        elif old_curb_ov is not None:
            req_obj.completed_at = None

        if req_obj.is_completed and req_obj.completed_at is None:
            req_obj.completed_at = now

        if req_obj.has_admin_override:
            req_obj.overridden_by = actor
            req_obj.overridden_at = now
        else:
            req_obj.overridden_by = None
            req_obj.overridden_at = None

    new_ov = (
        req_obj.bekmans_override,
        req_obj.curb_override,
        req_obj.net_change_override,
        req_obj.override_reason,
    )
    return old_ov != new_ov, should_reconcile


@require_module_access("driver_requests")
@require_GET
def dashboard(request):
    """Main Add / Remove Drivers board with Live Queue, Curb vs. Bekman's, Completed, and Cancelled tabs."""
    prefill_action = (request.GET.get("prefill_action") or "").strip().upper()
    if prefill_action in ("ADD", "REMOVE"):
        qs_encoded = request.GET.urlencode()
        target = reverse("driver_requests:new")
        return redirect(f"{target}?{qs_encoded}" if qs_encoded else target)

    safe_reconcile_open_driver_requests()

    filters = _parse_board_filters(request)
    tab = filters["tab"]
    recon_summary = get_curb_reconciliation_summary()

    rows = []
    page_obj = None
    recon_rows = []
    recon_export_url = ""

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    if tab == "reconciliation":
        recon_rows = _get_filtered_reconciliation_rows(
            filters["recon_filter"],
            filters["q"],
            recon_summary["open_request_medallions"],
        )
        recon_rows, sort_state = apply_table_sort(
            recon_rows,
            request,
            {
                "medallion": "medallion_no",
                "status": "status",
                "last_checked": "last_checked_at",
            },
        )
        recon_params = {"recon_filter": filters["recon_filter"]}
        if filters["q"]:
            recon_params["q"] = filters["q"]
        recon_export_url = f"{reverse('driver_requests:recon_export')}?{urlencode(recon_params)}"
    else:
        qs = _build_filtered_queryset(filters)
        qs, sort_state = apply_table_sort(
            qs,
            request,
            {
                "submitted": "created_at",
                "medallion": "medallion_no",
                "type": "request_type",
                "mvr": "mvr_paid",
                "bekmans": "bekmans_confirmed",
                "curb": "curb_confirmed",
                "charged": "charged",
                "ins": "ins_confirmed",
            },
        )
        if tab == "open":
            rows = list(qs)
        else:
            paginator = Paginator(qs, 50)
            page_obj = paginator.get_page(request.GET.get("page"))
            rows = list(page_obj.object_list)
        enrich_requests_with_live_bekmans(rows)

    filter_qs = _filters_to_querystring(filters)
    refresh_qs = filter_qs
    if sort_state["sort"]:
        refresh_qs = f"{filter_qs}&{urlencode({'sort': sort_state['sort'], 'dir': sort_state['dir']})}"
    context = {
        "active_tab": tab,
        "filters": filters,
        "filter_qs": filter_qs,
        "rows": rows,
        "page_obj": page_obj,
        "kpis": get_driver_requests_kpis(),
        "recon_summary": recon_summary,
        "recon_rows": recon_rows,
        "recon_export_url": recon_export_url,
        "sort_state": sort_state,
        "can_write": user_can_write_driver_requests(request.user),
        "is_admin": user_is_driver_requests_admin(request.user),
        "fulfillment_steps": FULFILLMENT_STEPS,
        "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
        "export_url": f"{reverse('driver_requests:export')}?{filter_qs}",
        "live_refresh_url": f"{reverse('driver_requests:live_queue')}?{refresh_qs}",
    }
    return render(request, "driver_requests/dashboard.html", context)


@require_module_access("driver_requests")
@require_GET
def live_queue_partial(request):
    """HTMX 30-second auto-refresh partial for the Live Queue tab."""
    safe_reconcile_open_driver_requests()

    filters = _parse_board_filters(request)
    filters["tab"] = "open"
    qs = _build_filtered_queryset(filters)
    qs, sort_state = apply_table_sort(
        qs,
        request,
        {
            "submitted": "created_at",
            "medallion": "medallion_no",
            "type": "request_type",
            "mvr": "mvr_paid",
            "bekmans": "bekmans_confirmed",
            "curb": "curb_confirmed",
            "charged": "charged",
            "ins": "ins_confirmed",
        },
    )
    rows = list(qs)
    enrich_requests_with_live_bekmans(rows)
    filter_qs = _filters_to_querystring(filters)
    refresh_qs = filter_qs
    if sort_state["sort"]:
        refresh_qs = f"{filter_qs}&{urlencode({'sort': sort_state['sort'], 'dir': sort_state['dir']})}"
    return render(
        request,
        "driver_requests/_queue_panel.html",
        {
            "active_tab": "open",
            "filters": filters,
            "filter_qs": filter_qs,
            "rows": rows,
            "page_obj": None,
            "sort_state": sort_state,
            "kpis": get_driver_requests_kpis(),
            "can_write": user_can_write_driver_requests(request.user),
            "is_admin": user_is_driver_requests_admin(request.user),
            "fulfillment_steps": FULFILLMENT_STEPS,
            "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
            "live_refresh_url": f"{reverse('driver_requests:live_queue')}?{refresh_qs}",
        },
    )


def _form_template_context(
    *,
    is_edit: bool,
    req_obj: DriverChangeRequest | None,
    form_values: dict,
    errors: list[str],
    is_admin: bool,
) -> dict:
    med_lookup = (
        lookup_medallion_drivers(form_values.get("medallion_no", ""))
        if form_values.get("medallion_no")
        else None
    )
    return {
        "is_edit": is_edit,
        "req_obj": req_obj,
        "form_values": form_values,
        "errors": errors,
        "is_admin": is_admin,
        "med_lookup": med_lookup,
        "add_timing_choices": DriverChangeRequest.AddTiming.choices,
        "remove_timing_choices": DriverChangeRequest.RemoveTiming.choices,
        "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
    }


@driver_requests_write_required
def new_request(request):
    """Create a new Add / Remove Drivers request with live Bekman's Rate Card lookup."""
    is_admin = user_is_driver_requests_admin(request.user)
    if request.method == "GET":
        initial_med = (request.GET.get("medallion") or "").strip().upper()
        prefill_action = (request.GET.get("prefill_action") or "").strip().upper()
        initial_hack = (request.GET.get("hack") or "").strip().upper()
        initial_name = (request.GET.get("driver_name") or "").strip()
        source = (request.GET.get("source") or "").strip().lower()
        is_primary = (request.GET.get("is_primary") or "").strip().lower() in ("1", "true", "yes")
        crm_opp_id = (request.GET.get("crm_opp_id") or "").strip()
        crm_case_id = (request.GET.get("crm_case_id") or "").strip()

        adds_init = [("", "")]
        removes_init = [("", "")]
        if prefill_action == "ADD" and (initial_hack or initial_name):
            adds_init = [(initial_hack, initial_name)]
        elif prefill_action == "REMOVE" and (initial_hack or initial_name):
            removes_init = [(initial_hack, initial_name)]

        form_values = {
            "medallion_no": initial_med,
            "adds": adds_init,
            "removes": removes_init,
            "add_timing": "",
            "remove_timing": "",
            "mvr_payment_status": "",
            "notes": "Handoff from CRM" if source == "crm" else "",
            "is_primary_driver": is_primary,
            "crm_opp_id": crm_opp_id,
            "crm_case_id": crm_case_id,
        }
        return render(
            request,
            "driver_requests/request_form.html",
            _form_template_context(
                is_edit=False,
                req_obj=None,
                form_values=form_values,
                errors=[],
                is_admin=is_admin,
            ),
        )

    cleaned, errors = parse_and_validate_driver_request(
        request.POST,
        is_create=True,
        allow_admin_overrides=False,
    )
    if errors or cleaned is None:
        raw_adds = list(
            zip(
                request.POST.getlist("add_hack_license"),
                request.POST.getlist("add_driver_name")
                or [""] * len(request.POST.getlist("add_hack_license")),
            )
        ) or [("", "")]
        raw_removes = list(
            zip(
                request.POST.getlist("remove_hack_license"),
                request.POST.getlist("remove_driver_name")
                or [""] * len(request.POST.getlist("remove_hack_license")),
            )
        ) or [("", "")]
        form_values = {
            "medallion_no": (request.POST.get("medallion_no") or "").strip().upper(),
            "adds": raw_adds,
            "removes": raw_removes,
            "add_timing": (request.POST.get("add_timing") or "").strip(),
            "remove_timing": (request.POST.get("remove_timing") or "").strip(),
            "mvr_payment_status": (request.POST.get("mvr_payment_status") or "").strip(),
            "notes": (request.POST.get("notes") or "").strip(),
            "is_primary_driver": bool(request.POST.get("is_primary_driver")),
            "crm_opp_id": (request.POST.get("crm_opp_id") or "").strip(),
            "crm_case_id": (request.POST.get("crm_case_id") or "").strip(),
        }
        return render(
            request,
            "driver_requests/request_form.html",
            _form_template_context(
                is_edit=False,
                req_obj=None,
                form_values=form_values,
                errors=errors,
                is_admin=is_admin,
            ),
            status=400,
        )

    add_snapshots = [
        build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.ADD,
            hack_license=hack,
            sort_order=idx,
            fallback_name=name,
        )
        for idx, (hack, name) in enumerate(cleaned["adds"])
    ]
    remove_snapshots = [
        build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.REMOVE,
            hack_license=hack,
            sort_order=idx,
            fallback_name=name,
        )
        for idx, (hack, name) in enumerate(cleaned["removes"])
    ]

    crm_opp_id_raw = (request.POST.get("crm_opp_id") or "").strip()
    crm_case_id_raw = (request.POST.get("crm_case_id") or "").strip()
    crm_opp = None
    crm_case = None
    if crm_opp_id_raw.isdigit() or crm_case_id_raw.isdigit():
        from apps.crm.models import CrmCase, CrmOpportunity

        if crm_opp_id_raw.isdigit():
            crm_opp = CrmOpportunity.objects.filter(pk=int(crm_opp_id_raw)).first()
        if crm_case_id_raw.isdigit():
            crm_case = CrmCase.objects.filter(pk=int(crm_case_id_raw)).first()

    with transaction.atomic():
        req_obj = DriverChangeRequest.objects.create(
            medallion_no=cleaned["medallion_no"],
            add_timing=cleaned["add_timing"],
            remove_timing=cleaned["remove_timing"],
            mvr_payment_status=cleaned["mvr_payment_status"],
            notes=cleaned["notes"],
            is_primary_driver=cleaned["is_primary_driver"],
            crm_opportunity=crm_opp,
            crm_case=crm_case,
            submitted_by=request.user,
        )
        for item_kwargs in add_snapshots + remove_snapshots:
            DriverChangeItem.objects.create(request=req_obj, **item_kwargs)

        req_obj.recalculate_auto_counts(save=True)

        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action="DRIVER_REQUEST_CREATED",
            diff_json={
                "medallion_no": req_obj.medallion_no,
                "request_type": req_obj.request_type,
                "is_primary_driver": req_obj.is_primary_driver,
                "crm_opportunity_id": req_obj.crm_opportunity_id,
                "crm_case_id": req_obj.crm_case_id,
                "auto_net_change": req_obj.auto_net_change,
                "adds": [i["hack_license"] for i in add_snapshots],
                "removes": [i["hack_license"] for i in remove_snapshots],
            },
        )

    # Immediately reconcile against Bekman's Rate Card so already-reflected requests show Auto-Synced
    safe_reconcile_open_driver_requests([req_obj.pk])
    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()

    messages.success(
        request,
        f"Created {req_obj.get_request_type_display()} request for medallion {req_obj.medallion_no}.",
    )
    return redirect(reverse("driver_requests:dashboard") + "?tab=open")


@driver_requests_write_required
def edit_request(request, pk: int):
    """Edit request items/timing/MVR/notes; Admin-only panel for Rate Card, Curb & Net +/- overrides."""
    req_obj = get_object_or_404(
        DriverChangeRequest.objects.prefetch_related("items").select_related(
            "overridden_by", "crm_opportunity", "crm_case"
        ),
        pk=pk,
    )
    is_admin = user_is_driver_requests_admin(request.user)

    if request.method == "GET":
        existing_adds = [
            (i.hack_license, i.driver_name_snapshot)
            for i in req_obj.items.all()
            if i.action == DriverChangeItem.Action.ADD
        ] or [("", "")]
        existing_removes = [
            (i.hack_license, i.driver_name_snapshot)
            for i in req_obj.items.all()
            if i.action == DriverChangeItem.Action.REMOVE
        ] or [("", "")]
        form_values = {
            "medallion_no": req_obj.medallion_no,
            "adds": existing_adds,
            "removes": existing_removes,
            "add_timing": req_obj.add_timing,
            "remove_timing": req_obj.remove_timing,
            "mvr_payment_status": req_obj.mvr_payment_status,
            "notes": req_obj.notes,
            "is_primary_driver": req_obj.is_primary_driver,
            "crm_opp_id": str(req_obj.crm_opportunity_id or ""),
            "crm_case_id": str(req_obj.crm_case_id or ""),
            "bekmans_override": _override_bool_form_value(req_obj.bekmans_override),
            "curb_override": _override_bool_form_value(req_obj.curb_override),
            "net_change_override": (
                "" if req_obj.net_change_override is None else str(req_obj.net_change_override)
            ),
            "override_reason": req_obj.override_reason,
        }
        return render(
            request,
            "driver_requests/request_form.html",
            _form_template_context(
                is_edit=True,
                req_obj=req_obj,
                form_values=form_values,
                errors=[],
                is_admin=is_admin,
            ),
        )

    # Explicitly reject non-Admin override attempts with HTTP 403
    if not is_admin and post_contains_override_fields(request.POST):
        return render(request, "403.html", status=403)

    cleaned, errors = parse_and_validate_driver_request(
        request.POST,
        is_create=False,
        allow_admin_overrides=is_admin,
    )
    if errors or cleaned is None:
        raw_adds = list(
            zip(
                request.POST.getlist("add_hack_license"),
                request.POST.getlist("add_driver_name")
                or [""] * len(request.POST.getlist("add_hack_license")),
            )
        ) or [("", "")]
        raw_removes = list(
            zip(
                request.POST.getlist("remove_hack_license"),
                request.POST.getlist("remove_driver_name")
                or [""] * len(request.POST.getlist("remove_hack_license")),
            )
        ) or [("", "")]
        form_values = {
            "medallion_no": (request.POST.get("medallion_no") or "").strip().upper(),
            "adds": raw_adds,
            "removes": raw_removes,
            "add_timing": (request.POST.get("add_timing") or "").strip(),
            "remove_timing": (request.POST.get("remove_timing") or "").strip(),
            "mvr_payment_status": (request.POST.get("mvr_payment_status") or "").strip(),
            "notes": (request.POST.get("notes") or "").strip(),
            "is_primary_driver": bool(request.POST.get("is_primary_driver")),
            "crm_opp_id": str(req_obj.crm_opportunity_id or ""),
            "crm_case_id": str(req_obj.crm_case_id or ""),
            "bekmans_override": (request.POST.get("bekmans_override") or "auto").strip(),
            "curb_override": (request.POST.get("curb_override") or "auto").strip(),
            "net_change_override": (request.POST.get("net_change_override") or "").strip(),
            "override_reason": (request.POST.get("override_reason") or "").strip(),
        }
        return render(
            request,
            "driver_requests/request_form.html",
            _form_template_context(
                is_edit=True,
                req_obj=req_obj,
                form_values=form_values,
                errors=errors,
                is_admin=is_admin,
            ),
            status=400,
        )

    add_snapshots = [
        build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.ADD,
            hack_license=hack,
            sort_order=idx,
            fallback_name=name,
        )
        for idx, (hack, name) in enumerate(cleaned["adds"])
    ]
    remove_snapshots = [
        build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.REMOVE,
            hack_license=hack,
            sort_order=idx,
            fallback_name=name,
        )
        for idx, (hack, name) in enumerate(cleaned["removes"])
    ]

    with transaction.atomic():
        req_obj.medallion_no = cleaned["medallion_no"]
        req_obj.add_timing = cleaned["add_timing"]
        req_obj.remove_timing = cleaned["remove_timing"]
        req_obj.mvr_payment_status = cleaned["mvr_payment_status"]
        req_obj.notes = cleaned["notes"]
        req_obj.is_primary_driver = cleaned["is_primary_driver"]

        override_changed = False
        if is_admin:
            override_changed, _ = _apply_admin_overrides(
                req_obj,
                actor=request.user,
                clear_override=cleaned["clear_override"],
                bekmans_override=cleaned["bekmans_override"],
                curb_override=cleaned["curb_override"],
                net_change_override=cleaned["net_change_override"],
                override_reason=cleaned["override_reason"],
            )

        req_obj.save()
        req_obj.items.all().delete()
        for item_kwargs in add_snapshots + remove_snapshots:
            DriverChangeItem.objects.create(request=req_obj, **item_kwargs)
        req_obj.recalculate_auto_counts(save=True)

        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action="DRIVER_REQUEST_UPDATED",
            diff_json={
                "medallion_no": req_obj.medallion_no,
                "request_type": req_obj.request_type,
                "add_timing": req_obj.add_timing,
                "remove_timing": req_obj.remove_timing,
                "mvr_payment_status": req_obj.mvr_payment_status,
                "adds": [i["hack_license"] for i in add_snapshots],
                "removes": [i["hack_license"] for i in remove_snapshots],
            },
        )
        if override_changed:
            AuditLog.objects.create(
                actor=request.user,
                module="driver_requests",
                record_id=str(req_obj.pk),
                action="DRIVER_REQUEST_OVERRIDDEN",
                diff_json={
                    "bekmans_override": req_obj.bekmans_override,
                    "curb_override": req_obj.curb_override,
                    "net_change_override": req_obj.net_change_override,
                    "override_reason": req_obj.override_reason,
                },
            )

    safe_reconcile_open_driver_requests([req_obj.pk])
    req_obj.refresh_from_db()
    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()

    messages.success(request, f"Updated request for medallion {req_obj.medallion_no}.")
    target_tab = (
        "cancelled"
        if req_obj.is_cancelled
        else ("completed" if req_obj.is_completed else "open")
    )
    return redirect(reverse("driver_requests:dashboard") + f"?tab={target_tab}")


@driver_requests_write_required
@require_POST
def toggle_step(request, pk: int, step: str):
    """
    Server-driven HTMX button toggle for the 2 manual fulfillment steps (charged, ins).
    Bekman's Rate Card and Curb are reconciled automatically (rejected here; Admins override on Edit page).
    """
    step_key = (step or "").strip().lower()
    if step_key == "bekmans":
        return HttpResponse(
            "Bekman's Rate Card status is reconciled automatically; Admins can override it on the Edit page.",
            status=403,
        )
    if step_key == "curb":
        return HttpResponse(
            "Curb status is reconciled automatically; Admins can override it on the Edit page.",
            status=403,
        )
    if step_key not in VALID_MANUAL_STEP_KEYS:
        return HttpResponse("Invalid fulfillment step.", status=400)

    req_obj = get_object_or_404(
        DriverChangeRequest.objects.prefetch_related("items").select_related(
            "submitted_by",
            "overridden_by",
            "bekmans_done_by",
            "curb_done_by",
            "charged_done_by",
            "ins_done_by",
            "crm_opportunity",
            "crm_case",
        ),
        pk=pk,
    )
    tab = (request.POST.get("tab") or "open").strip().lower()
    raw_val = request.POST.get("value")
    done_field = f"{step_key}_done"
    at_field = f"{step_key}_done_at"
    by_field = f"{step_key}_done_by"

    old_val = bool(getattr(req_obj, done_field))
    if raw_val in ("1", "true", "True"):
        new_val = True
    elif raw_val in ("0", "false", "False"):
        new_val = False
    else:
        new_val = not old_val

    was_completed = req_obj.completed_at is not None
    reopened = False

    with transaction.atomic():
        now = timezone.now()
        setattr(req_obj, done_field, new_val)
        setattr(req_obj, at_field, now if new_val else None)
        setattr(req_obj, by_field, request.user if new_val else None)

        if req_obj.is_completed:
            if req_obj.completed_at is None:
                req_obj.completed_at = now
        else:
            if req_obj.completed_at is not None:
                req_obj.completed_at = None
                reopened = True

        req_obj.save(
            update_fields=[done_field, at_field, by_field, "completed_at", "updated_at"]
        )

        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action="DRIVER_REQUEST_STEP_TOGGLED",
            diff_json={
                "medallion_no": req_obj.medallion_no,
                "step": step_key,
                "old": old_val,
                "new": new_val,
                "is_completed": req_obj.is_completed,
                "reopened": reopened,
            },
        )

        if step_key == "ins":
            sync_crm_insurance_from_driver_request(req_obj, actor=request.user)

    if reopened or (was_completed and not req_obj.is_completed):
        safe_reconcile_open_driver_requests([req_obj.pk])
        req_obj.refresh_from_db()

    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()

    if request.headers.get("HX-Request"):
        kpis = get_driver_requests_kpis()
        if tab == "open" and req_obj.is_completed:
            return render(
                request,
                "driver_requests/_kpi_strip.html",
                {"kpis": kpis, "oob": True},
            )
        if tab == "completed" and not req_obj.is_completed:
            return render(
                request,
                "driver_requests/_kpi_strip.html",
                {"kpis": kpis, "oob": True},
            )

        enrich_requests_with_live_bekmans([req_obj])
        return render(
            request,
            "driver_requests/_request_row_with_kpis.html",
            {
                "req": req_obj,
                "active_tab": tab,
                "kpis": kpis,
                "can_write": True,
                "is_admin": user_is_driver_requests_admin(request.user),
                "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
            },
        )

    return redirect(reverse("driver_requests:dashboard") + f"?tab={tab}")


@driver_requests_write_required
@require_POST
def sync_curb_all(request):
    """On-demand Sync Curb Now button for all open requests (Admin / Operations)."""
    tab = (request.POST.get("tab") or "open").strip().lower()
    if tab not in ("open", "completed", "cancelled"):
        tab = "open"

    res = reconcile_curb_for_open_requests(actor=request.user)
    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Curb API sync skipped.")
    else:
        summary = (
            f"Curb sync checked {res['checked_medallions']} medallion"
            f"{'s' if res['checked_medallions'] != 1 else ''}: "
            f"{res['synced']} synced, {res['reverted']} reverted, "
            f"{res['errors']} error{'s' if res['errors'] != 1 else ''}, "
            f"{res['auto_completed']} auto-completed."
        )
        if res["errors"] > 0:
            messages.error(request, summary)
        else:
            messages.success(request, summary)

    return redirect(reverse("driver_requests:dashboard") + f"?tab={tab}")


@driver_requests_write_required
@require_POST
def sync_curb_row(request, pk: int):
    """Per-row Curb refresh button for a single open request (Admin / Operations)."""
    req_obj = get_object_or_404(
        DriverChangeRequest.objects.prefetch_related("items").select_related(
            "submitted_by",
            "overridden_by",
            "bekmans_done_by",
            "curb_done_by",
            "charged_done_by",
            "ins_done_by",
            "crm_opportunity",
            "crm_case",
        ),
        pk=pk,
    )
    tab = (request.POST.get("tab") or "open").strip().lower()
    res = reconcile_curb_for_open_requests(request_ids=[req_obj.pk], actor=request.user)
    req_obj.refresh_from_db()
    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()

    if request.headers.get("HX-Request"):
        kpis = get_driver_requests_kpis()
        if tab == "open" and req_obj.is_completed:
            return render(
                request,
                "driver_requests/_kpi_strip.html",
                {"kpis": kpis, "oob": True},
            )
        enrich_requests_with_live_bekmans([req_obj])
        return render(
            request,
            "driver_requests/_request_row_with_kpis.html",
            {
                "req": req_obj,
                "active_tab": tab,
                "kpis": kpis,
                "can_write": True,
                "is_admin": user_is_driver_requests_admin(request.user),
                "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
            },
        )

    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Curb API sync skipped.")
    elif req_obj.curb_last_error and not req_obj.curb_done:
        messages.error(request, f"Curb error for {req_obj.medallion_no}: {req_obj.curb_last_error}")
    else:
        messages.success(
            request,
            f"Refreshed Curb for medallion {req_obj.medallion_no} ({req_obj.curb_status_mode}).",
        )
    return redirect(reverse("driver_requests:dashboard") + f"?tab={tab}")


@driver_requests_write_required
@require_POST
def update_mvr(request, pk: int):
    """Inline HTMX update for MVR Payment Status."""
    req_obj = get_object_or_404(
        DriverChangeRequest.objects.prefetch_related("items").select_related(
            "submitted_by",
            "overridden_by",
            "bekmans_done_by",
            "curb_done_by",
            "charged_done_by",
            "ins_done_by",
            "crm_opportunity",
            "crm_case",
        ),
        pk=pk,
    )
    new_mvr = (request.POST.get("mvr_payment_status") or "").strip()
    if new_mvr not in VALID_MVR_STATUSES:
        return HttpResponse("Invalid MVR payment status.", status=400)

    tab = (request.POST.get("tab") or "open").strip().lower()
    old_mvr = req_obj.mvr_payment_status
    if new_mvr != old_mvr:
        with transaction.atomic():
            req_obj.mvr_payment_status = new_mvr
            req_obj.save(update_fields=["mvr_payment_status", "updated_at"])
            AuditLog.objects.create(
                actor=request.user,
                module="driver_requests",
                record_id=str(req_obj.pk),
                action="DRIVER_REQUEST_MVR_UPDATED",
                diff_json={
                    "medallion_no": req_obj.medallion_no,
                    "old": old_mvr or "Pending",
                    "new": new_mvr or "Pending",
                },
            )

    if request.headers.get("HX-Request"):
        enrich_requests_with_live_bekmans([req_obj])
        return render(
            request,
            "driver_requests/_request_row_with_kpis.html",
            {
                "req": req_obj,
                "active_tab": tab,
                "kpis": get_driver_requests_kpis(),
                "can_write": True,
                "is_admin": user_is_driver_requests_admin(request.user),
                "mvr_choices": DriverChangeRequest.MvrPaymentStatus.choices,
            },
        )

    return redirect(reverse("driver_requests:dashboard") + f"?tab={tab}")


@driver_requests_write_required
@require_POST
def cancel_request(request, pk: int):
    """Cancel an open request (or reopen a cancelled request)."""
    req_obj = get_object_or_404(DriverChangeRequest, pk=pk)
    action = (request.POST.get("action") or "cancel").strip().lower()
    reopen = action == "reopen"

    with transaction.atomic():
        if reopen:
            req_obj.is_cancelled = False
            req_obj.cancelled_at = None
            req_obj.cancelled_by = None
            audit_action = "DRIVER_REQUEST_REOPENED"
        else:
            req_obj.is_cancelled = True
            req_obj.cancelled_at = timezone.now()
            req_obj.cancelled_by = request.user
            audit_action = "DRIVER_REQUEST_CANCELLED"
        req_obj.save(update_fields=["is_cancelled", "cancelled_at", "cancelled_by", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action=audit_action,
            diff_json={
                "medallion_no": req_obj.medallion_no,
                "is_cancelled": req_obj.is_cancelled,
            },
        )

    if reopen:
        safe_reconcile_open_driver_requests([req_obj.pk])
        if req_obj.crm_opportunity_id or req_obj.crm_case_id:
            invalidate_crm_cache()
        messages.success(request, f"Reopened request for medallion {req_obj.medallion_no}.")
        return redirect(reverse("driver_requests:dashboard") + "?tab=open")

    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()
    messages.success(request, f"Cancelled request for medallion {req_obj.medallion_no}.")
    return redirect(reverse("driver_requests:dashboard") + "?tab=open")


@driver_requests_admin_required
@require_POST
def override_request(request, pk: int):
    """Dedicated Admin-only endpoint to set or clear Rate Card, Curb, and Net +/- overrides."""
    req_obj = get_object_or_404(DriverChangeRequest, pk=pk)
    clear_override = bool(request.POST.get("clear_override"))
    raw_bekmans = request.POST.get("bekmans_override")
    raw_curb = request.POST.get("curb_override")
    raw_net = (request.POST.get("net_change_override") or "").strip()
    override_reason = (request.POST.get("override_reason") or "").strip()[:200]

    bekmans_override = None
    curb_override = None
    net_override = None
    if not clear_override:
        bekmans_override, bekmans_err = parse_bekmans_override_value(raw_bekmans)
        if bekmans_err:
            return HttpResponse(bekmans_err, status=400)
        curb_override, curb_err = parse_curb_override_value(raw_curb)
        if curb_err:
            return HttpResponse(curb_err, status=400)
        if raw_net != "":
            try:
                net_override = int(raw_net)
            except ValueError:
                return HttpResponse("Net +/- Override must be an integer.", status=400)

    with transaction.atomic():
        _apply_admin_overrides(
            req_obj,
            actor=request.user,
            clear_override=clear_override,
            bekmans_override=bekmans_override,
            curb_override=curb_override,
            net_change_override=net_override,
            override_reason=override_reason,
        )
        req_obj.save(
            update_fields=[
                "bekmans_override",
                "bekmans_done",
                "bekmans_done_at",
                "bekmans_done_by",
                "curb_override",
                "curb_done",
                "curb_done_at",
                "curb_done_by",
                "curb_last_error",
                "completed_at",
                "net_change_override",
                "override_reason",
                "overridden_by",
                "overridden_at",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action="DRIVER_REQUEST_OVERRIDDEN",
            diff_json={
                "medallion_no": req_obj.medallion_no,
                "bekmans_override": req_obj.bekmans_override,
                "curb_override": req_obj.curb_override,
                "net_change_override": req_obj.net_change_override,
                "override_reason": req_obj.override_reason,
            },
        )

    safe_reconcile_open_driver_requests([req_obj.pk])
    if req_obj.crm_opportunity_id or req_obj.crm_case_id:
        invalidate_crm_cache()

    messages.success(request, f"Updated Admin overrides for medallion {req_obj.medallion_no}.")
    return redirect("driver_requests:edit", pk=req_obj.pk)


@driver_requests_admin_required
@require_POST
def delete_request(request, pk: int):
    """Admin-only permanent deletion of a completed or cancelled request."""
    req_obj = get_object_or_404(DriverChangeRequest.objects.prefetch_related("items"), pk=pk)
    if req_obj.is_open:
        return HttpResponse(
            "Only completed or cancelled requests can be permanently deleted.",
            status=400,
        )

    med = req_obj.medallion_no
    has_crm_link = bool(req_obj.crm_opportunity_id or req_obj.crm_case_id)
    target_tab = "cancelled" if req_obj.is_cancelled else "completed"
    snapshot = {
        "record_id": req_obj.pk,
        "medallion_no": req_obj.medallion_no,
        "request_type": req_obj.request_type,
        "is_cancelled": req_obj.is_cancelled,
        "items": [
            {
                "action": item.action,
                "hack_license": item.hack_license,
                "driver_name_snapshot": item.driver_name_snapshot,
            }
            for item in req_obj.items.all()
        ],
    }

    with transaction.atomic():
        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=str(req_obj.pk),
            action="DRIVER_REQUEST_DELETED",
            diff_json=snapshot,
        )
        req_obj.delete()

    if has_crm_link:
        invalidate_crm_cache()

    if request.headers.get("HX-Request"):
        return HttpResponse("")

    messages.success(request, f"Deleted request for medallion {med}.")
    return redirect(reverse("driver_requests:dashboard") + f"?tab={target_tab}")


@require_module_access("driver_requests")
@require_GET
def lookup_medallion(request):
    """Live HTMX / JSON lookup of drivers currently on Bekman's Rate Card for a medallion."""
    med = (request.GET.get("medallion") or request.GET.get("medallion_no") or "").strip()
    data = lookup_medallion_drivers(med)

    wants_json = (
        request.GET.get("format") == "json"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if wants_json:
        return JsonResponse(data)

    return render(
        request,
        "driver_requests/_medallion_lookup_result.html",
        {"data": data},
    )


@require_module_access("driver_requests")
@require_GET
def lookup_driver(request):
    """Live HTMX / JSON lookup of a driver profile in Bekman's by Hack License."""
    hack = (
        request.GET.get("hack")
        or request.GET.get("hack_license")
        or request.GET.get("add_hack_license")
        or request.GET.get("remove_hack_license")
        or ""
    ).strip()
    data = lookup_driver_profile(hack)
    from apps.insurance.services import get_not_approved_driver_alert

    not_approved_alert = get_not_approved_driver_alert(hack)

    wants_json = (
        request.GET.get("format") == "json"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if wants_json:
        payload = dict(data)
        if not_approved_alert:
            payload["not_approved_alert"] = {
                "driver_name": not_approved_alert["driver_name"],
                "driver_hack": not_approved_alert["driver_hack"],
                "reason": not_approved_alert["reason"],
                "disposition": not_approved_alert["disposition"],
            }
        else:
            payload["not_approved_alert"] = None
        return JsonResponse(payload)

    return render(
        request,
        "driver_requests/_driver_lookup_result.html",
        {"data": data, "query": hack, "not_approved_alert": not_approved_alert},
    )


@require_module_access("driver_requests")
@require_GET
def export_csv(request):
    """Export filtered Add / Remove Drivers requests to CSV."""
    safe_reconcile_open_driver_requests()

    filters = _parse_board_filters(request)
    rows = list(_build_filtered_queryset(filters))
    enrich_requests_with_live_bekmans(rows)

    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="add_remove_drivers_{filters["tab"]}_{today_str}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(
        [
            "Submitted At",
            "Submitted By",
            "Medallion",
            "Type",
            "Drivers Added",
            "Drivers Removed",
            "Net +/-",
            "Admin Override",
            "Add Timing",
            "Remove Timing",
            "MVR Paid",
            "Bekman's Rate Card",
            "Curb",
            "Curb Drivers",
            "Charged",
            "INS",
            "Status",
            "Notes",
        ]
    )

    for req in rows:
        adds_str = "; ".join(
            f"{i.hack_license} ({i.driver_name_snapshot})" if i.driver_name_snapshot else i.hack_license
            for i in req.ordered_items
            if i.action == DriverChangeItem.Action.ADD
        )
        removes_str = "; ".join(
            f"{i.hack_license} ({i.driver_name_snapshot})" if i.driver_name_snapshot else i.hack_license
            for i in req.ordered_items
            if i.action == DriverChangeItem.Action.REMOVE
        )
        status_label = (
            "Cancelled" if req.is_cancelled else ("Completed" if req.is_completed else "Open")
        )
        writer.writerow(
            [
                sanitize_csv_cell(format_est_csv_datetime(req.created_at)),
                sanitize_csv_cell(req.submitted_by.username if req.submitted_by else ""),
                sanitize_csv_cell(req.medallion_no),
                sanitize_csv_cell(req.display_request_type),
                sanitize_csv_cell(adds_str),
                sanitize_csv_cell(removes_str),
                sanitize_csv_cell(req.effective_net_change_display),
                sanitize_csv_cell("Yes" if req.has_admin_override else "No"),
                sanitize_csv_cell(req.get_add_timing_display() if req.add_timing else ""),
                sanitize_csv_cell(req.get_remove_timing_display() if req.remove_timing else ""),
                sanitize_csv_cell(req.mvr_display),
                sanitize_csv_cell(req.bekmans_status_mode),
                sanitize_csv_cell(req.curb_status_mode),
                sanitize_csv_cell(req.curb_last_drivers),
                sanitize_csv_cell("Yes" if req.charged_done else "No"),
                sanitize_csv_cell("Yes" if req.ins_done else "No"),
                sanitize_csv_cell(status_label),
                sanitize_csv_cell(req.notes),
            ]
        )
    return response


# ============================================================================
# Fleet-Wide Curb vs. Bekman's Reconciliation Actions & CSV Export
# ============================================================================

@driver_requests_write_required
@require_POST
def recheck_fleet_mismatches(request):
    """Re-query Curb live for all current MISMATCH and CURB_ERROR medallions."""
    recon_filter = (request.POST.get("recon_filter") or "mismatches").strip().lower()
    if recon_filter not in VALID_RECON_FILTERS:
        recon_filter = "mismatches"

    res = reconcile_fleet_curb(
        run_scope=CurbFleetSyncRun.RunScope.MISMATCHES,
        actor=request.user,
    )
    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Curb reconciliation skipped.")
    else:
        summary = (
            f"Re-checked {res['checked']} cab{'s' if res['checked'] != 1 else ''} in "
            f"{res['duration_seconds']:.1f}s: {res['matched']} matched, "
            f"{res['mismatches']} mismatch{'es' if res['mismatches'] != 1 else ''}, "
            f"{res['errors']} error{'s' if res['errors'] != 1 else ''}."
        )
        if res["errors"] > 0:
            messages.error(request, summary)
        else:
            messages.success(request, summary)

    return redirect(
        f"{reverse('driver_requests:dashboard')}?tab=reconciliation&recon_filter={recon_filter}"
    )


@driver_requests_write_required
@require_POST
def recheck_fleet_medallion(request, medallion: str):
    """Single-cab Curb vs. Bekman's Rate Card re-check (HTMX in-place row + OOB KPI swap)."""
    med = (medallion or "").strip().upper()
    recon_filter = (request.POST.get("recon_filter") or "mismatches").strip().lower()
    if recon_filter not in VALID_RECON_FILTERS:
        recon_filter = "mismatches"

    res = reconcile_fleet_curb(
        medallions=[med],
        run_scope=CurbFleetSyncRun.RunScope.SINGLE,
        max_workers=1,
        actor=request.user,
    )

    if request.headers.get("HX-Request"):
        row = CurbFleetReconciliation.objects.select_related("excluded_by").filter(
            medallion_no=med
        ).first()
        recon_summary = get_curb_reconciliation_summary()
        if row is None:
            return render(
                request,
                "driver_requests/_reconciliation_kpi_strip.html",
                {"recon_summary": recon_summary, "oob": True},
            )
        row.open_request_pk = recon_summary["open_request_medallions"].get(row.medallion_no)
        return render(
            request,
            "driver_requests/_reconciliation_row_with_kpis.html",
            {
                "row": row,
                "recon_summary": recon_summary,
                "recon_filter": recon_filter,
                "can_write": True,
                "is_admin": user_is_driver_requests_admin(request.user),
            },
        )

    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Curb re-check skipped.")
    else:
        messages.success(request, f"Re-checked medallion {med} against Curb and Bekman's Rate Card.")
    return redirect(
        f"{reverse('driver_requests:dashboard')}?tab=reconciliation&recon_filter={recon_filter}"
    )


@driver_requests_admin_required
@require_POST
def toggle_fleet_exclude(request, medallion: str):
    """Admin-only Exclude / Restore toggle for non-Curb / CMT / storage cabs."""
    med = (medallion or "").strip().upper()
    recon_filter = (request.POST.get("recon_filter") or "mismatches").strip().lower()
    if recon_filter not in VALID_RECON_FILTERS:
        recon_filter = "mismatches"

    row = get_object_or_404(CurbFleetReconciliation, medallion_no=med)
    reason = (request.POST.get("exclude_reason") or "").strip()[:150]
    action_param = (request.POST.get("action") or "").strip().lower()

    if action_param == "restore":
        new_excluded = False
    elif action_param == "exclude":
        new_excluded = True
    else:
        new_excluded = not row.is_excluded

    now = timezone.now()
    with transaction.atomic():
        row.is_excluded = new_excluded
        if new_excluded:
            row.exclude_reason = reason or row.exclude_reason or "Non-Curb / excluded by Admin"
            row.excluded_by = request.user
            row.excluded_at = now
            audit_action = "CURB_RECON_EXCLUDED"
        else:
            row.exclude_reason = ""
            row.excluded_by = None
            row.excluded_at = None
            audit_action = "CURB_RECON_RESTORED"
        row.save(
            update_fields=[
                "is_excluded",
                "exclude_reason",
                "excluded_by",
                "excluded_at",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="driver_requests",
            record_id=med,
            action=audit_action,
            diff_json={
                "medallion_no": med,
                "is_excluded": row.is_excluded,
                "exclude_reason": row.exclude_reason,
            },
        )

    if request.headers.get("HX-Request"):
        recon_summary = get_curb_reconciliation_summary()
        return render(
            request,
            "driver_requests/_reconciliation_kpi_strip.html",
            {"recon_summary": recon_summary, "oob": True},
        )

    if new_excluded:
        messages.success(request, f"Excluded medallion {med} from Curb reconciliation.")
    else:
        messages.success(request, f"Restored medallion {med} to Curb reconciliation.")
    return redirect(
        f"{reverse('driver_requests:dashboard')}?tab=reconciliation&recon_filter={recon_filter}"
    )


def _format_driver_bucket(drivers: list[dict]) -> str:
    parts = []
    for drv in drivers or []:
        if not isinstance(drv, dict):
            continue
        hack = drv.get("raw_hack") or drv.get("hack") or ""
        name = drv.get("name") or ""
        if name and hack:
            parts.append(f"{name} ({hack})")
        elif hack:
            parts.append(str(hack))
        elif name:
            parts.append(str(name))
    return "; ".join(parts)


@require_module_access("driver_requests")
@require_GET
def export_reconciliation_csv(request):
    """Export filtered Curb vs. Bekman's Rate Card reconciliation audit to CSV."""
    recon_filter = (request.GET.get("recon_filter") or "mismatches").strip().lower()
    if recon_filter not in VALID_RECON_FILTERS:
        recon_filter = "mismatches"
    q = (request.GET.get("q") or "").strip()

    recon_summary = get_curb_reconciliation_summary()
    rows = _get_filtered_reconciliation_rows(
        recon_filter,
        q,
        recon_summary["open_request_medallions"],
    )

    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="curb_vs_bekmans_{recon_filter}_{today_str}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Status",
            "Mismatch Type",
            "Open Request",
            "Bekman's Rate Card (Now)",
            "Curb (Now)",
            "In Curb Only",
            "In Bekman's Only",
            "Curb Error",
            "First Mismatched At",
            "Last Checked At",
            "Excluded",
            "Exclude Reason",
        ]
    )

    for row in rows:
        writer.writerow(
            [
                sanitize_csv_cell(row.medallion_no),
                sanitize_csv_cell(row.get_status_display()),
                sanitize_csv_cell(row.get_mismatch_type_display() if row.mismatch_type else ""),
                sanitize_csv_cell("Yes" if row.open_request_pk else "No"),
                sanitize_csv_cell(_format_driver_bucket(row.rate_card_drivers)),
                sanitize_csv_cell(_format_driver_bucket(row.curb_drivers)),
                sanitize_csv_cell(_format_driver_bucket(row.in_curb_only)),
                sanitize_csv_cell(_format_driver_bucket(row.in_bekmans_only)),
                sanitize_csv_cell(row.curb_error),
                sanitize_csv_cell(format_est_csv_datetime(row.first_mismatched_at)),
                sanitize_csv_cell(format_est_csv_datetime(row.last_checked_at)),
                sanitize_csv_cell("Yes" if row.is_excluded else "No"),
                sanitize_csv_cell(row.exclude_reason),
            ]
        )
    return response


# ============================================================================
# Admin Settings -> Curb API (/ops/settings/curb/)
# ============================================================================

@admin_required
def curb_settings(request):
    """Admin-only configuration page for Curb Taxitronic SOAP API credentials."""
    config = CurbApiSettings.get_solo()

    if request.method == "POST":
        form = CurbApiSettingsForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            raw_password = (data.get("password") or "").strip()
            password_updated = bool(raw_password)

            diff: dict = {}
            for field_name in ("is_enabled", "endpoint_url", "user_id", "merchant"):
                old_val = getattr(config, field_name)
                new_val = bool(data[field_name]) if field_name == "is_enabled" else data[field_name]
                if old_val != new_val:
                    diff[field_name] = {"old": old_val, "new": new_val}

            with transaction.atomic():
                config.is_enabled = bool(data["is_enabled"])
                config.endpoint_url = data["endpoint_url"]
                config.user_id = data["user_id"]
                config.merchant = data["merchant"]
                if password_updated:
                    config.set_password(raw_password)
                    diff["password_updated"] = True
                config.updated_by = request.user
                config.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="driver_requests",
                    record_id="curb_api_settings",
                    action="CURB_API_SETTINGS_UPDATED",
                    diff_json=diff,
                )

            messages.success(
                request,
                "Saved Curb API settings."
                + (" Password encrypted and updated." if password_updated else ""),
            )
            return redirect("driver_requests_settings:curb_settings")
    else:
        form = CurbApiSettingsForm(
            initial={
                "is_enabled": config.is_enabled,
                "endpoint_url": config.endpoint_url,
                "user_id": config.user_id,
                "merchant": config.merchant,
            }
        )

    return render(
        request,
        "driver_requests/curb_settings.html",
        {
            "config": config,
            "form": form,
            "test_medallion": "",
            "test_result": None,
        },
    )


@admin_required
@require_POST
def curb_settings_test(request):
    """Admin-only Test Curb Lookup endpoint for verifying Taxitronic SOAP Read_CabDrivers."""
    config = CurbApiSettings.get_solo()
    medallion_no = (
        request.POST.get("medallion_no") or request.POST.get("cab") or ""
    ).strip().upper()

    if not medallion_no:
        messages.error(request, "Enter a medallion number to test Curb lookup.")
        return redirect("driver_requests_settings:curb_settings")

    result = fetch_cab_drivers_from_curb(medallion_no, settings_obj=config)
    test_result = {
        "medallion_no": medallion_no,
        "ok": result["ok"],
        "drivers": sorted(result["drivers"]),
        "raw": result["raw"],
        "error": result["error"],
    }

    form = CurbApiSettingsForm(
        initial={
            "is_enabled": config.is_enabled,
            "endpoint_url": config.endpoint_url,
            "user_id": config.user_id,
            "merchant": config.merchant,
        }
    )

    return render(
        request,
        "driver_requests/curb_settings.html",
        {
            "config": config,
            "form": form,
            "test_medallion": medallion_no,
            "test_result": test_result,
        },
    )
