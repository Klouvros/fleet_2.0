"""
Views for QML Driver Leasing Leads, Setter Power Queue, Appointments Board,
Calendar Settings, and Bearer-Token Inbound Lead Intake Webhook.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import secrets
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.cache_utils import CACHE_NS_CRM, cached_call, invalidate_crm_cache
from apps.core.models import AuditLog, User as CoreUser
from apps.core.permissions import admin_required
from apps.core.security import get_client_ip
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime
from apps.crm.calendar_services import build_google_calendar_url
from apps.crm.lead_services import (
    CSV_MAX_FILE_BYTES,
    LEGACY_SOURCE_CODES,
    UNREACHABLE_AUTO_RETIRE_ATTEMPT,
    UNREACHABLE_CADENCE_HOURS,
    book_lead_appointment,
    build_channel_qr_svg,
    build_public_apply_url,
    clear_all_leads,
    compute_crm_scoreboard_data,
    compute_lead_funnel_metrics,
    convert_lead_to_opportunity,
    get_crm_subnav_counts,
    get_lead_unreachable_streak,
    get_ordered_setter_queue_queryset,
    get_sales_rep_day_availability,
    import_leads_csv,
    ingest_lead,
    pull_next_leads_for_setter,
    record_lead_disposition,
    resolve_public_source,
    seed_qml_winback_leads,
    update_appointment_outcome,
    verify_lead_tlc_live,
)
from apps.insurance.services import get_not_approved_driver_alert
from apps.crm.models import (
    DEFAULT_QML_OFFICE_LOCATION,
    SEED_DROPDOWN_OPTIONS,
    CrmAppointment,
    CrmDropdownOption,
    CrmLead,
    CrmLeadActivity,
    CrmLeadSuppression,
    CrmSettings,
    SalesRepCalendarProfile,
    normalize_lead_phone,
)
from apps.crm.permissions import (
    crm_access_required,
    crm_edit_required,
    crm_lead_queue_access_required,
    crm_lead_queue_edit_required,
    user_can_edit_crm,
    user_is_crm_admin,
)

User = get_user_model()


def _parse_eastern_datetime_local(raw: str | None) -> datetime | None:
    """Parse HTML `<input type='datetime-local'>` string (YYYY-MM-DDTHH:MM) as America/New_York."""
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            return naive.replace(tzinfo=EASTERN_TZ)
        except ValueError:
            continue
    return None


class _KnownCountPaginator(Paginator):
    """Paginator subclass that reuses an already-computed exact count to avoid a duplicate COUNT(*) query."""

    def __init__(self, object_list, per_page, *, known_count: int):
        super().__init__(object_list, per_page)
        self._known_count = max(0, int(known_count))

    @cached_property
    def count(self):
        return self._known_count


def _build_pagination_context(
    queryset, request, *, per_page: int = 50, known_count: int | None = None
) -> dict:
    if known_count is not None:
        paginator = _KnownCountPaginator(queryset, per_page, known_count=known_count)
    else:
        paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get("page") or 1)
    qs_copy = request.GET.copy()
    qs_copy.pop("page", None)
    base_qs = qs_copy.urlencode()
    return {
        "page_obj": page_obj,
        "paginator": paginator,
        "items": list(page_obj.object_list),
        "total_count": paginator.count,
        "base_qs": base_qs,
    }


# ============================================================================
# 1. Website / Inbound Form Webhook (POST /api/crm/leads/intake/)
# ============================================================================


@csrf_exempt
@require_POST
def lead_intake_api(request):
    """
    CSRF-exempt bearer-token inbound lead webhook mounted outside /ops/.
    Returns 403 on missing/unconfigured/mismatched token, 201 on create, 200 on duplicate/suppressed.
    """
    expected_token = CrmSettings.get_solo().get_lead_intake_token()
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    parts = auth_header.split(None, 1)
    provided_token = (
        parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
    )

    if (
        not expected_token
        or not provided_token
        or not secrets.compare_digest(provided_token, expected_token)
    ):
        return JsonResponse(
            {"ok": False, "error": "Invalid or missing bearer token."},
            status=403,
        )

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            data = json.loads((request.body or b"{}").decode("utf-8"))
            if not isinstance(data, dict):
                return JsonResponse({"ok": False, "error": "JSON object expected."}, status=400)
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "Malformed JSON payload."}, status=400)
    else:
        data = request.POST

    res = ingest_lead(
        phone=data.get("phone"),
        full_name=str(data.get("full_name") or data.get("name") or ""),
        email=str(data.get("email") or ""),
        hack_license=str(data.get("hack_license") or data.get("hack") or ""),
        preferred_lease_type=str(data.get("preferred_lease_type") or CrmLead.PreferredLeaseType.UNDECIDED),
        source=str(data.get("source") or CrmLead.Source.WEB_FORM),
        campaign_tag=str(data.get("campaign_tag") or data.get("campaign") or ""),
        notes=str(data.get("notes") or ""),
        referred_by_driver_id=str(data.get("referred_by_driver_id") or ""),
        skip_active_drivers=False,
    )

    outcome = res.get("outcome")
    if outcome == "invalid_phone":
        return JsonResponse({"ok": False, "outcome": outcome, "error": res.get("reason")}, status=400)

    lead = res.get("lead")
    http_status = 201 if res.get("created") else 200
    return JsonResponse(
        {
            "ok": bool(res.get("ok")),
            "outcome": outcome,
            "created": bool(res.get("created")),
            "lead_id": lead.pk if lead else None,
            "status": lead.status if lead else None,
            "priority": lead.priority if lead else None,
            "reason": res.get("reason", ""),
        },
        status=http_status,
    )


# ============================================================================
# 2. Admin / Sales Manager Lead Management (/ops/crm/leads/)
# ============================================================================


@crm_access_required
@require_GET
def lead_list(request):
    quick_filter = (request.GET.get("quick") or "").strip().lower()
    if quick_filter not in ("", "all", "hot", "new", "callbacks", "booked", "converted"):
        quick_filter = ""
    status_filter = (request.GET.get("status") or "").strip().upper()
    source_filter = (request.GET.get("source") or "").strip()
    priority_filter = (request.GET.get("priority") or "").strip().upper()
    assigned_filter = (request.GET.get("assigned_to") or "").strip()
    tlc_filter = (request.GET.get("tlc_verified") or "").strip().lower()
    campaign_filter = (request.GET.get("campaign") or "").strip()
    query = (request.GET.get("q") or "").strip()

    qs = CrmLead.objects.select_related(
        "assigned_to", "converted_contact", "converted_opportunity"
    )
    if quick_filter == "hot":
        qs = qs.filter(priority=CrmLead.Priority.HOT).exclude(
            status__in=[CrmLead.Status.WON, CrmLead.Status.LOST, CrmLead.Status.DO_NOT_CALL]
        )
    elif quick_filter == "new":
        qs = qs.filter(status=CrmLead.Status.NEW)
    elif quick_filter == "callbacks":
        qs = qs.filter(next_follow_up_at__isnull=False).exclude(
            status__in=[
                CrmLead.Status.WON,
                CrmLead.Status.LOST,
                CrmLead.Status.DO_NOT_CALL,
                CrmLead.Status.APPOINTMENT_BOOKED,
                CrmLead.Status.SHOWED,
            ]
        )
    elif quick_filter == "booked":
        qs = qs.filter(status=CrmLead.Status.APPOINTMENT_BOOKED)
    elif quick_filter == "converted":
        qs = qs.filter(
            Q(converted_opportunity__isnull=False) | Q(status=CrmLead.Status.WON)
        )

    if status_filter:
        qs = qs.filter(status=status_filter)
    if source_filter:
        if source_filter.upper() in LEGACY_SOURCE_CODES:
            qs = qs.filter(source=source_filter.upper())
        else:
            qs = qs.filter(source__iexact=source_filter)
    if priority_filter:
        qs = qs.filter(priority=priority_filter)
    if assigned_filter == "unassigned":
        qs = qs.filter(assigned_to__isnull=True)
    elif assigned_filter.isdigit():
        qs = qs.filter(assigned_to_id=int(assigned_filter))
    if tlc_filter == "yes":
        qs = qs.filter(tlc_status_verified=True)
    elif tlc_filter == "no":
        qs = qs.filter(tlc_status_verified=False)
    if campaign_filter:
        qs = qs.filter(campaign_tag__icontains=campaign_filter)
    if query:
        qs = qs.filter(
            Q(full_name__icontains=query)
            | Q(phone__icontains=query)
            | Q(hack_license__icontains=query)
            | Q(email__icontains=query)
            | Q(campaign_tag__icontains=query)
        )

    sort_key = (request.GET.get("sort") or "created").strip().lower()
    sort_dir = (request.GET.get("dir") or "desc").strip().lower()
    sort_map = {
        "name": "full_name",
        "source": "source",
        "status": "status",
        "priority": "priority",
        "attempts": "attempt_count",
        "followup": "next_follow_up_at",
        "created": "created_at",
    }
    order_col = sort_map.get(sort_key, "created_at")
    if sort_dir != "asc":
        order_col = f"-{order_col}"
    qs = qs.order_by(order_col, "-id")

    crm_subnav = get_crm_subnav_counts()
    is_unfiltered = not any(
        (
            quick_filter and quick_filter != "all",
            status_filter,
            source_filter,
            priority_filter,
            assigned_filter,
            tlc_filter,
            campaign_filter,
            query,
        )
    )
    pg = _build_pagination_context(
        qs,
        request,
        per_page=50,
        known_count=crm_subnav["wipe_leads"] if is_unfiltered else None,
    )
    funnel = cached_call(CACHE_NS_CRM, "leads_funnel_v2", compute_lead_funnel_metrics, timeout=120)
    staff_users = list(
        User.objects.filter(is_active=True, user_type=CoreUser.UserType.STAFF)
        .only("id", "username", "first_name", "last_name")
        .order_by("username")
    )
    winback_summary = request.session.pop("crm_winback_summary", None)
    csv_import_summary = request.session.pop("crm_csv_import_summary", None)
    is_admin = user_is_crm_admin(request.user)

    return render(
        request,
        "crm/leads_list.html",
        {
            "pg": pg,
            "leads": pg["items"],
            "funnel": funnel,
            "crm_subnav": crm_subnav,
            "staff_users": staff_users,
            "status_choices": CrmLead.Status.choices,
            "source_choices": CrmLead.Source.choices,
            "lead_source_options": crm_subnav["lead_source_options"],
            "priority_choices": CrmLead.Priority.choices,
            "lease_type_choices": CrmLead.PreferredLeaseType.choices,
            "winback_summary": winback_summary,
            "csv_import_summary": csv_import_summary,
            "filters": {
                "quick": quick_filter,
                "status": status_filter,
                "source": source_filter,
                "priority": priority_filter,
                "assigned_to": assigned_filter,
                "tlc_verified": tlc_filter,
                "campaign": campaign_filter,
                "q": query,
            },
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": is_admin,
            "open_clear_modal": is_admin and request.GET.get("open_clear") == "1",
        },
    )


@crm_edit_required
@require_POST
def lead_convert_to_opportunity(request, pk: int):
    """1-click idempotent Lead -> CrmContact + CrmOpportunity conversion redirecting to opportunity_edit."""
    lead = get_object_or_404(CrmLead.objects.select_related("converted_opportunity"), pk=pk)
    already_linked = lead.converted_opportunity_id is not None
    opp = convert_lead_to_opportunity(lead, actor=request.user)

    if lead.hack_license:
        alert = get_not_approved_driver_alert(lead.hack_license)
        if alert:
            reason = alert.get("reason") or "Carrier Declined"
            messages.warning(
                request,
                f"INSURANCE WARNING: Hack {lead.hack_license} is on Not Approved Drivers ({reason}). Review with Management before leasing.",
            )

    if already_linked:
        messages.info(
            request,
            f"Lead already linked to Opportunity #{opp.pk} ({opp.driver_name or opp.driver_hack or 'Driver'}).",
        )
    else:
        messages.success(
            request,
            f"Created Opportunity #{opp.pk} for {opp.driver_name or lead.phone_display}.",
        )
    return redirect("crm:opportunity_edit", pk=opp.pk)


@admin_required
@require_POST
def lead_clear_all_view(request):
    """
    Admin-only testing wipe for CrmLead, CrmAppointment, and CrmLeadActivity.
    Requires exact confirmation string 'DELETE ALL LEADS'. Preserves CrmContact,
    CrmOpportunity, CrmCase, Settings, and pos_mirror.
    """
    confirm_phrase = (request.POST.get("confirm_phrase") or "").strip()
    if confirm_phrase != "DELETE ALL LEADS":
        messages.error(
            request,
            "Clear All Leads cancelled: you must type DELETE ALL LEADS exactly to confirm.",
        )
        return redirect("crm:lead_list")

    clear_suppressions = request.POST.get("clear_suppressions") in ("1", "true", "on", "yes")
    deleted = clear_all_leads(clear_suppressions=clear_suppressions, actor=request.user)
    supp_note = (
        f", {deleted['suppressions']} DNC suppression(s) cleared"
        if clear_suppressions
        else " (DNC suppressions preserved)"
    )
    messages.success(
        request,
        f"Cleared all leasing leads: {deleted['leads']} lead(s), {deleted['appointments']} appointment(s), "
        f"{deleted['activities']} activity row(s){supp_note}. CRM Contacts & Opportunities were preserved.",
    )
    return redirect("crm:lead_list")


@crm_edit_required
@require_POST
def lead_create_manual(request):
    """Quick Add Lead modal for walk-ins, garage referrals, and taxi school contacts."""
    res = ingest_lead(
        phone=request.POST.get("phone"),
        full_name=request.POST.get("full_name") or "",
        email=request.POST.get("email") or "",
        hack_license=request.POST.get("hack_license") or "",
        source=request.POST.get("source") or CrmLead.Source.WALK_IN,
        campaign_tag=request.POST.get("campaign_tag") or "",
        preferred_lease_type=request.POST.get("preferred_lease_type") or CrmLead.PreferredLeaseType.UNDECIDED,
        notes=request.POST.get("notes") or "",
        referred_by_driver_id=request.POST.get("referred_by_driver_id") or "",
        assigned_to=(
            User.objects.filter(pk=int(request.POST["assigned_to"]), is_active=True).first()
            if (request.POST.get("assigned_to") or "").isdigit()
            else None
        ),
        skip_active_drivers=False,
        skip_not_approved=True,
        actor=request.user,
    )
    if res["ok"]:
        lead = res["lead"]
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=f"lead:{lead.pk}",
            action="CRM_LEAD_CREATED_MANUAL" if res.get("created") else "CRM_LEAD_UPDATED_MANUAL",
            diff_json={
                "source": lead.source,
                "campaign_tag": lead.campaign_tag,
                "assigned_to_id": lead.assigned_to_id,
            },
        )
        verb = "Created" if res.get("created") else "Updated existing"
        messages.success(request, f"{verb} lead for {lead.full_name or lead.phone_display}.")
    else:
        messages.error(request, res.get("reason") or "Could not create lead.")
    return redirect("crm:lead_list")


WINBACK_SEED_LOCK_KEY = "crm_winback_seed_lock"
WINBACK_SEED_LOCK_TTL = 60


@admin_required
@require_POST
def lead_seed_winback_view(request):
    """
    Admin-only UI endpoint for seeding a clamped batch of dormant Bekman's win-back leads
    without SSH. Guarded by a 60s cache lock and hard-clamped to limit 10..200.
    """
    raw_days = (request.POST.get("days_inactive") or "60").strip()
    raw_limit = (request.POST.get("limit") or "100").strip()
    assign_id = (request.POST.get("assign_to") or "").strip()
    dry_run = request.POST.get("dry_run") in ("1", "true", "on", "yes")

    try:
        days_inactive = max(14, min(int(raw_days), 3650))
    except ValueError:
        days_inactive = 60

    try:
        limit = max(10, min(int(raw_limit), 200))
    except ValueError:
        limit = 100

    assign_user = None
    if assign_id.isdigit():
        assign_user = User.objects.filter(
            pk=int(assign_id),
            is_active=True,
            user_type=CoreUser.UserType.STAFF,
        ).first()

    if not cache.add(WINBACK_SEED_LOCK_KEY, request.user.username, timeout=WINBACK_SEED_LOCK_TTL):
        messages.error(
            request,
            "A Win-Back seed batch is already in progress. Please wait up to 60 seconds and try again.",
        )
        return redirect("crm:lead_list")

    try:
        res = seed_qml_winback_leads(
            days_inactive=days_inactive,
            limit=limit,
            assign_to=assign_user,
            dry_run=dry_run,
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id="winback_seed",
            action="CRM_WINBACK_SEED_RUN",
            diff_json={
                "days_inactive": days_inactive,
                "limit": limit,
                "assign_to": assign_user.username if assign_user else None,
                "dry_run": dry_run,
                "checked_tlc": res.get("candidates_checked_tlc", 0),
                "tlc_active": res.get("tlc_verified_eligible", 0),
                "created": res.get("created", 0),
                "would_create": res.get("would_create", 0),
                "errors": res.get("errors", []),
            },
        )
        request.session["crm_winback_summary"] = {
            "dry_run": dry_run,
            "days_inactive": days_inactive,
            "limit": limit,
            "assign_to": assign_user.username if assign_user else "Unassigned",
            "scanned": res.get("dormant_scanned", 0),
            "eligible_for_tlc": res.get("candidates_eligible_for_tlc", 0),
            "checked_tlc": res.get("candidates_checked_tlc", 0),
            "tlc_active": res.get("tlc_verified_eligible", 0),
            "tlc_inactive": res.get("tlc_inactive_skipped", 0),
            "created": res.get("created", 0),
            "would_create": res.get("would_create", 0),
            "skipped": res.get("skipped", {}),
            "errors": res.get("errors", []),
        }
        if res.get("errors"):
            messages.error(request, f"Win-Back seed encountered an API error: {res['errors'][0]}")
        elif dry_run:
            messages.success(
                request,
                f"[DRY RUN] Checked {res['candidates_checked_tlc']} TLC licenses: "
                f"{res['would_create']} active driver(s) eligible to seed (0 written).",
            )
        else:
            messages.success(
                request,
                f"Seeded {res['created']} new Win-Back lead(s) "
                f"(checked {res['candidates_checked_tlc']} TLC licenses, {res['tlc_verified_eligible']} active).",
            )
    finally:
        cache.delete(WINBACK_SEED_LOCK_KEY)

    return redirect("crm:lead_list")


@admin_required
@require_POST
def lead_import_csv_view(request):
    """
    Admin-only streaming CSV import endpoint (max 5 MB / 5,000 rows) for external lists
    (Mustafa's lists, taxi school sheets, etc.).
    """
    uploaded = request.FILES.get("csv_file")
    if uploaded is None:
        messages.error(request, "Select a .csv file to import.")
        return redirect("crm:lead_list")

    if (getattr(uploaded, "size", 0) or 0) > CSV_MAX_FILE_BYTES:
        messages.error(request, "CSV file exceeds the 5 MB limit.")
        return redirect("crm:lead_list")

    source = (request.POST.get("source") or CrmLead.Source.CSV_IMPORT).strip()[:80]
    campaign_tag = (request.POST.get("campaign_tag") or "").strip()[:80]
    assign_id = (request.POST.get("assign_to") or "").strip()
    assign_user = (
        User.objects.filter(
            pk=int(assign_id),
            is_active=True,
            user_type=CoreUser.UserType.STAFF,
        ).first()
        if assign_id.isdigit()
        else None
    )

    try:
        summary = import_leads_csv(
            uploaded,
            source=source,
            campaign_tag=campaign_tag,
            assign_to=assign_user,
            actor=request.user,
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id="csv_import",
            action="CRM_LEADS_CSV_IMPORT",
            diff_json={
                "filename": (getattr(uploaded, "name", "") or "")[:120],
                **summary,
            },
        )
        request.session["crm_csv_import_summary"] = {
            "filename": (getattr(uploaded, "name", "") or "upload.csv")[:120],
            "assign_to": assign_user.username if assign_user else "Unassigned",
            **summary,
        }
        messages.success(
            request,
            f"CSV Import complete: created {summary['created']} lead(s) out of {summary['total_rows']} row(s).",
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"CSV import failed: {exc}")

    return redirect("crm:lead_list")


@crm_edit_required
@require_POST
def lead_bulk_assign(request):
    """Bulk-assign selected lead IDs OR next N (25/50) unassigned NEW leads to a setter."""
    setter_id = (request.POST.get("setter_id") or "").strip()
    if not setter_id.isdigit():
        messages.error(request, "Select a Setter to assign leads to.")
        return redirect("crm:lead_list")

    setter = User.objects.filter(
        pk=int(setter_id),
        is_active=True,
        user_type=CoreUser.UserType.STAFF,
    ).first()
    if setter is None:
        messages.error(request, "Selected setter account was not found or is inactive.")
        return redirect("crm:lead_list")

    selected_ids = [int(x) for x in request.POST.getlist("lead_ids") if str(x).isdigit()]
    batch_count_raw = (request.POST.get("batch_count") or "").strip()

    with transaction.atomic():
        if selected_ids:
            target_ids = list(
                CrmLead.objects.filter(pk__in=selected_ids)
                .exclude(status=CrmLead.Status.DO_NOT_CALL)
                .values_list("pk", flat=True)
            )
        elif batch_count_raw.isdigit():
            n = max(1, min(int(batch_count_raw), 100))
            target_ids = list(
                CrmLead.objects.filter(
                    assigned_to__isnull=True,
                    status__in=[CrmLead.Status.NEW, CrmLead.Status.ATTEMPTING],
                )
                .order_by("priority", "-created_at")
                .values_list("pk", flat=True)[:n]
            )
        else:
            messages.error(request, "Select leads or choose a batch size (25 or 50).")
            return redirect("crm:lead_list")

        updated = CrmLead.objects.filter(pk__in=target_ids).update(
            assigned_to=setter,
            updated_at=timezone.now(),
        )
        if updated:
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=f"bulk_assign:{setter.username}",
                action="CRM_LEADS_BULK_ASSIGNED",
                diff_json={"setter": setter.username, "count": updated},
            )

    invalidate_crm_cache()
    messages.success(request, f"Assigned {updated} lead(s) to {setter.username}.")
    return redirect("crm:lead_list")


# ============================================================================
# 3. Sandboxed Setter Power Queue (/ops/crm/leads/queue/)
# ============================================================================


def _get_setter_scoped_lead_or_403(request, pk: int) -> tuple[CrmLead | None, HttpResponse | None]:
    """
    Fetch CrmLead by pk and enforce strict Setter isolation:
    Non-CRM-manager Setter accounts receive 403 Forbidden if lead is unassigned
    or assigned to another user.
    """
    lead = get_object_or_404(CrmLead.objects.select_related("assigned_to"), pk=pk)
    is_manager = bool(getattr(request, "is_crm_manager", False))
    if not is_manager and lead.assigned_to_id != request.user.pk:
        return None, render(
            request,
            "403.html",
            {"denied_reason": "You can only view or update leads assigned to you."},
            status=403,
        )
    return lead, None


def _queue_redirect_after_action(
    request,
    *,
    exclude_lead_id: int | None = None,
    stay_lead_id: int | None = None,
):
    """Build redirect URL back to Call Mode, auto-advancing to the next due lead unless stay_lead_id is set."""
    is_manager = bool(getattr(request, "is_crm_manager", False))
    queue_filter = (request.POST.get("filter") or request.GET.get("filter") or "due").strip().lower()
    if queue_filter not in ("due", "hot", "callbacks", "all"):
        queue_filter = "due"
    setter_filter = (request.POST.get("setter") or request.GET.get("setter") or "").strip()
    setter_id = int(setter_filter) if (is_manager and setter_filter.isdigit()) else None

    params: dict[str, str] = {"filter": queue_filter}
    if is_manager and setter_filter:
        params["setter"] = setter_filter

    if stay_lead_id is not None:
        params["lead"] = str(stay_lead_id)
    else:
        next_qs = get_ordered_setter_queue_queryset(
            request.user,
            is_crm_manager=is_manager,
            setter_id=setter_id,
            queue_filter=queue_filter,
        )
        if exclude_lead_id is not None:
            next_qs = next_qs.exclude(pk=exclude_lead_id)
        next_id = next_qs.values_list("pk", flat=True).first()
        if next_id is not None:
            params["lead"] = str(next_id)

    return redirect(f"{reverse('crm:lead_queue')}?{urlencode(params)}")


@crm_lead_queue_access_required
@require_GET
def lead_queue(request):
    is_manager = bool(getattr(request, "is_crm_manager", False))
    setter_filter = (request.GET.get("setter") or "").strip()
    setter_id = int(setter_filter) if (is_manager and setter_filter.isdigit()) else None
    queue_filter = (request.GET.get("filter") or "due").strip().lower()
    if queue_filter not in ("due", "hot", "callbacks", "all"):
        queue_filter = "due"

    now = timezone.now()
    today_ny = eastern_today()
    today_start = datetime(today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ)

    # 1. Single combined query for Top Bar filter counts + Today's Dials & Bookings + active LEAD_SOURCE options + Self-Pull config
    lead_tbl = CrmLead._meta.db_table
    act_tbl = CrmLeadActivity._meta.db_table
    opt_tbl = CrmDropdownOption._meta.db_table
    cfg_tbl = CrmSettings._meta.db_table
    lead_where = "status NOT IN ('WON', 'LOST', 'DO_NOT_CALL', 'APPOINTMENT_BOOKED', 'SHOWED')"
    lead_params: list = []
    act_where = "created_at >= %s"
    act_params: list = [today_start]
    if not is_manager:
        lead_where += " AND assigned_to_id = %s"
        lead_params.append(request.user.pk)
        act_where += " AND actor_id = %s"
        act_params.append(request.user.pk)
    elif setter_id:
        lead_where += " AND assigned_to_id = %s"
        lead_params.append(setter_id)
        act_where += " AND actor_id = %s"
        act_params.append(setter_id)

    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                (SELECT COUNT(*) FROM {lead_tbl} WHERE {lead_where} AND (priority = 'HOT' OR status = 'NEW' OR next_follow_up_at IS NULL OR next_follow_up_at <= %s)),
                (SELECT COUNT(*) FROM {lead_tbl} WHERE {lead_where} AND priority = 'HOT'),
                (SELECT COUNT(*) FROM {lead_tbl} WHERE {lead_where} AND (next_follow_up_at IS NOT NULL OR status = 'CONTACTED')),
                (SELECT COUNT(*) FROM {lead_tbl} WHERE {lead_where}),
                (SELECT COUNT(*) FROM {act_tbl} WHERE {act_where} AND activity_type = 'CALL'),
                (SELECT COUNT(*) FROM {act_tbl} WHERE {act_where} AND activity_type = 'BOOKING'),
                ARRAY(
                    SELECT label FROM {opt_tbl}
                    WHERE category = 'LEAD_SOURCE' AND is_active = TRUE
                    ORDER BY sort_order, label
                ),
                COALESCE((SELECT setter_self_pull_enabled FROM {cfg_tbl} WHERE id = 1), TRUE),
                COALESCE((SELECT setter_pull_batch_size FROM {cfg_tbl} WHERE id = 1), 15)
            """,
            [*lead_params, now, *lead_params, *lead_params, *lead_params, *act_params, *act_params],
        )
        stat_row = cur.fetchone() or (0,) * 6 + ([], True, 15)

    lead_source_options = list(stat_row[6] or []) or list(SEED_DROPDOWN_OPTIONS.get("LEAD_SOURCE", []))
    setter_self_pull_enabled = bool(stat_row[7])
    setter_pull_batch_size = max(5, min(int(stat_row[8] or 15), 50))

    queue_counts = {
        "due_now": int(stat_row[0] or 0),
        "hot_count": int(stat_row[1] or 0),
        "callbacks_count": int(stat_row[2] or 0),
        "all_assigned": int(stat_row[3] or 0),
    }
    today_stats = {
        "dials_today": int(stat_row[4] or 0),
        "booked_today": int(stat_row[5] or 0),
    }

    # 2. Filtered & prioritized queue queryset (50/page, reusing exact count -> 0 extra COUNT queries)
    qs = get_ordered_setter_queue_queryset(
        request.user,
        is_crm_manager=is_manager,
        setter_id=setter_id,
        queue_filter=queue_filter,
    )
    filter_count_map = {
        "due": queue_counts["due_now"],
        "hot": queue_counts["hot_count"],
        "callbacks": queue_counts["callbacks_count"],
        "all": queue_counts["all_assigned"],
    }
    pg = _build_pagination_context(
        qs, request, per_page=50, known_count=filter_count_map[queue_filter]
    )
    leads = pg["items"]

    # Determine active lead for Call Mode right pane (0 extra queries when on current page)
    selected_lead_raw = (request.GET.get("lead") or "").strip()
    active_lead = None
    if selected_lead_raw.isdigit():
        target_pk = int(selected_lead_raw)
        for item in leads:
            if item.pk == target_pk:
                active_lead = item
                break
        if active_lead is None:
            active_lead = qs.filter(pk=target_pk).first()
    if active_lead is None and leads:
        active_lead = leads[0]

    # 4. Single query fetching active staff with optional sales_rep profile (serves Sales Rep & Setter dropdowns)
    staff_with_profiles = list(
        User.objects.filter(is_active=True, user_type=CoreUser.UserType.STAFF)
        .select_related("sales_rep_calendar_profile")
        .only(
            "id",
            "username",
            "first_name",
            "last_name",
            "email",
            "sales_rep_calendar_profile__is_leasing_sales_rep",
        )
        .order_by("username")
    )
    sales_reps = [
        u
        for u in staff_with_profiles
        if getattr(u, "sales_rep_calendar_profile", None)
        and u.sales_rep_calendar_profile.is_leasing_sales_rep
    ]

    default_appt_dt = (timezone.now().astimezone(EASTERN_TZ) + timedelta(hours=3)).replace(
        minute=0, second=0, microsecond=0
    )

    # Compute NO_SHOW-safe unreachable streak ONLY for the single active_lead (never per queue row)
    active_lead_unreachable_streak = (
        get_lead_unreachable_streak(active_lead) if active_lead is not None else 0
    )
    next_unreachable_step = active_lead_unreachable_streak + 1
    if next_unreachable_step >= UNREACHABLE_AUTO_RETIRE_ATTEMPT:
        next_unreachable_label = "Retire -> Lost"
    else:
        next_unreachable_label = f"+{UNREACHABLE_CADENCE_HOURS.get(next_unreachable_step, 72)}h"

    active_lead_tlc_valid = bool(
        active_lead is not None
        and active_lead.tlc_status_verified
        and active_lead.tlc_expiration_date is not None
        and active_lead.tlc_expiration_date >= today_ny
    )

    return render(
        request,
        "crm/lead_queue.html",
        {
            "pg": pg,
            "leads": leads,
            "active_lead": active_lead,
            "active_lead_unreachable_streak": active_lead_unreachable_streak,
            "next_unreachable_label": next_unreachable_label,
            "active_lead_tlc_valid": active_lead_tlc_valid,
            "queue_filter": queue_filter,
            "queue_counts": queue_counts,
            "today_stats": today_stats,
            "sales_reps": sales_reps,
            "setter_options": staff_with_profiles if is_manager else [],
            "selected_setter": setter_filter,
            "is_crm_manager": is_manager,
            "is_admin": user_is_crm_admin(request.user) if is_manager else False,
            "crm_subnav": get_crm_subnav_counts() if is_manager else None,
            "can_edit": bool(getattr(request, "can_edit_module", False)),
            "lease_type_choices": [
                (CrmLead.PreferredLeaseType.WEEKLY, "Weekly"),
                (CrmLead.PreferredLeaseType.SHIFT, "DOV / Shift"),
                (CrmLead.PreferredLeaseType.LTO, "LTO"),
                (CrmLead.PreferredLeaseType.WAV, "WAV"),
            ],
            "lead_source_options": lead_source_options,
            "default_location": DEFAULT_QML_OFFICE_LOCATION,
            "default_appt_dt_local": default_appt_dt.strftime("%Y-%m-%dT%H:%M"),
            "default_appt_date": default_appt_dt.strftime("%Y-%m-%d"),
            "setter_self_pull_enabled": setter_self_pull_enabled,
            "setter_pull_batch_size": setter_pull_batch_size,
        },
    )


@crm_lead_queue_edit_required
@require_POST
def lead_queue_pull(request):
    """
    Bounded Setter Self-Pull (`POST /ops/crm/leads/queue/pull/`).
    Accessible to crm_leads_setter (EDIT) and CRM managers (EDIT); 403 for READ_ONLY.
    """
    res = pull_next_leads_for_setter(request.user)
    if res.get("ok"):
        messages.success(
            request,
            f"{res['message']} (Open: {res['open_after']}/{res['max_open']} · "
            f"Today: {res['pulled_today_after']}/{res['max_daily']}).",
        )
        params = {"filter": "due"}
        if res.get("first_lead_id"):
            params["lead"] = str(res["first_lead_id"])
        return redirect(f"{reverse('crm:lead_queue')}?{urlencode(params)}")

    if res.get("reason") in ("open_cap_reached", "daily_cap_reached", "disabled"):
        messages.warning(request, res.get("message") or "Cannot pull more leads right now.")
    else:
        messages.info(request, res.get("message") or "No unassigned due leads available.")
    return redirect("crm:lead_queue")


CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(val) -> str:
    text = str("" if val is None else val)
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


@crm_access_required
@require_GET
def lead_scoreboard(request):
    """
    Read-only Executive Scoreboard, Setter Bonus Payouts & Anti-Gaming Monitor.
    Strictly @crm_access_required (403 for crm_leads_setter). <= 10 SQL queries cold-cache.
    """
    period = (request.GET.get("period") or "7d").strip().lower()
    if period not in ("7d", "30d", "mtd"):
        period = "7d"

    scoreboard = compute_crm_scoreboard_data(period=period)
    return render(
        request,
        "crm/lead_scoreboard.html",
        {
            "scoreboard": scoreboard,
            "period": period,
            "crm_subnav": get_crm_subnav_counts(),
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": user_is_crm_admin(request.user),
        },
    )


@crm_access_required
@require_GET
def lead_scoreboard_export(request):
    """Formula-safe CSV export of Setter Payouts, Channel ROI & Verified Driver Referrals."""
    period = (request.GET.get("period") or "7d").strip().lower()
    if period not in ("7d", "30d", "mtd"):
        period = "7d"

    scoreboard = compute_crm_scoreboard_data(period=period)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="crm_scoreboard_{period}_{today_str}.csv"'
    )
    writer = csv.writer(response)

    writer.writerow([f"QML Leasing Scoreboard & Bonus Payouts ({scoreboard['period_label']})"])
    writer.writerow(
        [
            "Setter",
            "Dials",
            "Connect %",
            "Booked",
            "Showed",
            "Show Rate %",
            "Leases Signed (Total)",
            "POS Verified",
            "Manual WON",
            "Median Inter-Dial (sec)",
            "Speed-Click Flag",
            "Estimated Bonus ($)",
        ]
    )
    for s in scoreboard["setters"]:
        writer.writerow(
            [
                _sanitize_csv_cell(s["setter_label"]),
                s["dials"],
                f"{s['connect_rate_pct']:.1f}%",
                s["booked"],
                s["showed"],
                f"{s['show_rate_pct']:.1f}%",
                s["won_total"],
                s["won_pos_verified"],
                s["won_manual"],
                "" if s["median_inter_dial_sec"] is None else f"{s['median_inter_dial_sec']:.1f}",
                "SPEED-CLICK FLAG" if s["speed_click_flag"] else "OK",
                f"{s['estimated_bonus_usd']:.2f}",
            ]
        )

    writer.writerow([])
    writer.writerow(["Channel & Campaign ROI"])
    writer.writerow(
        [
            "Channel",
            "Campaign Tag",
            "Leads",
            "Booked",
            "Showed",
            "Signed (Total)",
            "Signed (POS Verified)",
        ]
    )
    for ch in scoreboard["channels"]:
        writer.writerow(
            [
                _sanitize_csv_cell(ch["source_label"]),
                _sanitize_csv_cell(ch["campaign_tag"]),
                ch["leads"],
                ch["booked"],
                ch["showed"],
                ch["won"],
                ch["won_pos_verified"],
            ]
        )

    writer.writerow([])
    writer.writerow(["Verified Driver Referral Ledger"])
    writer.writerow(
        [
            "Driver Name",
            "Hack #",
            "Referred By (Driver ID)",
            "Medallion #",
            "Verification",
            "Won At (ET)",
            "Referral Bonus ($)",
        ]
    )
    for ref in scoreboard["referrals"]:
        writer.writerow(
            [
                _sanitize_csv_cell(ref["driver_name"]),
                _sanitize_csv_cell(ref["hack_license"]),
                _sanitize_csv_cell(ref["referred_by_driver_id"]),
                _sanitize_csv_cell(ref["medallion_no"]),
                "POS Verified" if ref["won_verified_by_pos"] else "Manual WON",
                _sanitize_csv_cell(ref["won_at_est"]),
                f"{ref['referral_bonus_usd']:.2f}",
            ]
        )

    return response


@crm_lead_queue_edit_required
@require_POST
def lead_queue_create(request):
    """
    Sandboxed '+ Log New Lead' endpoint inside Setter Call Mode.
    Requires full_name, valid US phone, and dynamic LEAD_SOURCE.
    Protects cross-setter privacy on phone collisions without leaking existing lead details.
    """
    is_manager = bool(getattr(request, "is_crm_manager", False))
    full_name = (request.POST.get("full_name") or "").strip()[:150]
    raw_phone = (request.POST.get("phone") or "").strip()
    source = (request.POST.get("source") or "").strip()[:80]
    hack_license = (request.POST.get("hack_license") or "").strip()
    preferred_lease_type = (
        request.POST.get("preferred_lease_type") or CrmLead.PreferredLeaseType.UNDECIDED
    ).strip().upper()
    referred_by = (request.POST.get("referred_by_driver_id") or "").strip()[:40]
    notes = (request.POST.get("notes") or "").strip()

    if not full_name:
        messages.error(request, "Driver full name is required to log a new lead.")
        return redirect("crm:lead_queue")

    norm_phone = normalize_lead_phone(raw_phone)
    if not norm_phone:
        messages.error(request, "Enter a valid 10-digit US phone number.")
        return redirect("crm:lead_queue")

    if not source:
        messages.error(request, "Select a Lead Source before saving.")
        return redirect("crm:lead_queue")

    # Global DNC check first (never leaks another lead's internal status)
    if CrmLeadSuppression.objects.filter(phone=norm_phone).exists():
        messages.error(request, "Phone number is on the Do-Not-Call suppression list.")
        return redirect("crm:lead_queue")

    # Cross-setter collision guard: never expose or reassign another setter's / unassigned lead
    if not is_manager:
        existing = (
            CrmLead.objects.only("id", "assigned_to_id", "status", "priority")
            .filter(phone=norm_phone)
            .first()
        )
        if existing is not None and existing.assigned_to_id != request.user.pk:
            with transaction.atomic():
                if existing.status != CrmLead.Status.DO_NOT_CALL and existing.priority != CrmLead.Priority.HOT:
                    CrmLead.objects.filter(pk=existing.pk).update(
                        priority=CrmLead.Priority.HOT,
                        updated_at=timezone.now(),
                    )
                CrmLeadActivity.objects.create(
                    lead_id=existing.pk,
                    actor=request.user,
                    activity_type=CrmLeadActivity.ActivityType.NOTE,
                    notes=(
                        f"Duplicate inbound inquiry logged by {request.user.username} "
                        f"(source: {source}). {notes[:250]}"
                    ).strip(),
                )
                AuditLog.objects.create(
                    actor=request.user,
                    module="crm",
                    record_id=f"lead:{existing.pk}",
                    action="CRM_LEAD_SETTER_COLLISION_LOGGED",
                    diff_json={"source": source, "by_setter": request.user.username},
                )
            invalidate_crm_cache()
            messages.warning(
                request,
                "This phone number is already in the CRM — notify a manager if the driver needs immediate follow-up",
            )
            return redirect("crm:lead_queue")

    res = ingest_lead(
        phone=norm_phone,
        full_name=full_name,
        hack_license=hack_license,
        source=source,
        priority=CrmLead.Priority.HOT,
        preferred_lease_type=preferred_lease_type,
        referred_by_driver_id=referred_by,
        notes=notes,
        assigned_to=request.user,
        skip_active_drivers=True,
        skip_not_approved=True,
        actor=request.user,
    )
    if not res.get("ok"):
        messages.error(request, res.get("reason") or "Could not log new lead.")
        return redirect("crm:lead_queue")

    lead = res["lead"]
    AuditLog.objects.create(
        actor=request.user,
        module="crm",
        record_id=f"lead:{lead.pk}",
        action="CRM_LEAD_QUEUE_CREATED" if res.get("created") else "CRM_LEAD_QUEUE_UPDATED",
        diff_json={
            "source": lead.source,
            "priority": lead.priority,
            "assigned_to_id": lead.assigned_to_id,
        },
    )
    verb = "Logged new HOT lead" if res.get("created") else "Updated your existing lead"
    messages.success(request, f"{verb}: {lead.full_name or lead.phone_display} ({lead.get_source_display()}).")
    params = {"filter": "hot", "lead": str(lead.pk)}
    return redirect(f"{reverse('crm:lead_queue')}?{urlencode(params)}")


@crm_lead_queue_access_required
@require_GET
def lead_queue_availability(request):
    """
    Lightweight PII-free JSON availability endpoint for Call Mode & staff booking (<= 2 SQL queries).
    Returns ONLY active sales reps and their booked ET time ranges — zero driver PII.
    """
    raw_date = (request.GET.get("date") or "").strip()
    target_date = eastern_today()
    if raw_date:
        try:
            target_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            return JsonResponse({"ok": False, "error": "Invalid date format (expected YYYY-MM-DD)."}, status=400)

    reps = get_sales_rep_day_availability(target_date)
    return JsonResponse(
        {
            "ok": True,
            "date": target_date.isoformat(),
            "reps": reps,
        }
    )


@crm_lead_queue_edit_required
@require_POST
def lead_queue_verify_tlc(request, pk: int):
    lead, denied = _get_setter_scoped_lead_or_403(request, pk)
    if denied is not None:
        return denied

    hack_input = (request.POST.get("hack_license") or "").strip()
    res = verify_lead_tlc_live(lead, actor=request.user, hack_override=hack_input)
    if not res["ok"]:
        messages.error(request, res["error"])
    elif res["active"]:
        messages.success(
            request,
            f"TLC Verified ACTIVE for {lead.hack_license} (Exp: {res['expiration_date'] or 'N/A'}).",
        )
    else:
        messages.error(
            request,
            f"TLC License {lead.hack_license} is {'EXPIRED' if res['found'] else 'NOT FOUND'} in NYC Open Data.",
        )
    # Stay on the verified lead so the caller can immediately disposition or book
    return _queue_redirect_after_action(request, stay_lead_id=lead.pk)


@crm_lead_queue_edit_required
@require_POST
def lead_queue_disposition(request, pk: int):
    lead, denied = _get_setter_scoped_lead_or_403(request, pk)
    if denied is not None:
        return denied

    outcome = (request.POST.get("outcome") or "").strip().upper()
    notes = (request.POST.get("notes") or "").strip()
    callback_at = _parse_eastern_datetime_local(request.POST.get("callback_at"))
    hack_license = request.POST.get("hack_license")
    preferred_lease_type = request.POST.get("preferred_lease_type")
    full_name = request.POST.get("full_name")

    try:
        updated = record_lead_disposition(
            lead,
            actor=request.user,
            outcome=outcome,
            notes=notes,
            callback_at=callback_at,
            hack_license=hack_license,
            preferred_lease_type=preferred_lease_type,
            full_name=full_name,
        )
        if (
            outcome in (CrmLeadActivity.Outcome.NO_ANSWER, CrmLeadActivity.Outcome.VOICEMAIL)
            and updated.status == CrmLead.Status.LOST
        ):
            messages.warning(
                request,
                f"Auto-retired {updated.full_name or updated.phone_display} to Lost after 4 unreachable attempts.",
            )
        else:
            messages.success(
                request,
                f"Logged '{outcome.replace('_', ' ').title()}' for {updated.full_name or updated.phone_display}.",
            )
    except ValueError as exc:
        messages.error(request, str(exc))
        return _queue_redirect_after_action(request, stay_lead_id=lead.pk)
    return _queue_redirect_after_action(request, exclude_lead_id=lead.pk)


@crm_lead_queue_edit_required
@require_POST
def lead_queue_book_appointment(request, pk: int):
    lead, denied = _get_setter_scoped_lead_or_403(request, pk)
    if denied is not None:
        return denied

    sales_rep_id = (request.POST.get("sales_rep_id") or "").strip()
    auto_first = sales_rep_id.upper() == "FIRST_AVAILABLE"
    sales_rep = (
        User.objects.filter(pk=int(sales_rep_id), is_active=True).first()
        if (not auto_first and sales_rep_id.isdigit())
        else None
    )
    scheduled_at = _parse_eastern_datetime_local(request.POST.get("scheduled_at"))
    duration_raw = (request.POST.get("duration_minutes") or "30").strip()
    duration_minutes = int(duration_raw) if duration_raw.isdigit() else 30

    try:
        appt, notif = book_lead_appointment(
            lead,
            actor=request.user,
            sales_rep=sales_rep,
            auto_assign_first_available=auto_first,
            scheduled_at=scheduled_at,
            hack_license=request.POST.get("hack_license") or "",
            preferred_lease_type=request.POST.get("preferred_lease_type") or "",
            full_name=request.POST.get("full_name") or "",
            duration_minutes=duration_minutes,
            location=request.POST.get("location") or DEFAULT_QML_OFFICE_LOCATION,
            notes=request.POST.get("notes") or "",
        )
        rep_label = appt.sales_rep.get_full_name() or appt.sales_rep.username
        sms_note = "Confirmation SMS queued." if notif.get("confirmation_sms_queued") else "SMS not queued."
        cal_ok = notif.get("calendar", {}).get("email_sent")
        cal_note = "Sales Rep invite sent." if cal_ok else "Sales Rep email pending/unconfigured."
        messages.success(
            request,
            f"Appointment booked with {rep_label} for {format_est_datetime(appt.scheduled_at)}. {cal_note} {sms_note}",
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return _queue_redirect_after_action(request, stay_lead_id=lead.pk)
    return _queue_redirect_after_action(request, exclude_lead_id=lead.pk)


# ============================================================================
# 4. Appointments Board (/ops/crm/appointments/)
# ============================================================================


@crm_access_required
@require_GET
def appointments_board(request):
    tab = (request.GET.get("tab") or "today").strip().lower()
    if tab not in ("today", "upcoming", "past"):
        tab = "today"

    today_ny = eastern_today()
    today_start = datetime(today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ)
    tomorrow_start = today_start + timedelta(days=1)

    tab_counts = CrmAppointment.objects.aggregate(
        today=Count("id", filter=Q(scheduled_at__gte=today_start, scheduled_at__lt=tomorrow_start)),
        upcoming=Count("id", filter=Q(scheduled_at__gte=tomorrow_start)),
        past=Count("id", filter=Q(scheduled_at__lt=today_start)),
    )

    qs = CrmAppointment.objects.select_related(
        "lead", "lead__converted_opportunity", "sales_rep", "booked_by"
    )
    if tab == "today":
        qs = qs.filter(scheduled_at__gte=today_start, scheduled_at__lt=tomorrow_start).order_by("scheduled_at", "id")
    elif tab == "upcoming":
        qs = qs.filter(scheduled_at__gte=tomorrow_start).order_by("scheduled_at", "id")
    else:
        qs = qs.filter(scheduled_at__lt=today_start).order_by("-scheduled_at", "-id")

    pg = _build_pagination_context(
        qs, request, per_page=50, known_count=tab_counts[tab]
    )
    rows = [
        {
            "appt": appt,
            "scheduled_est": format_est_datetime(appt.scheduled_at),
            "gcal_url": build_google_calendar_url(appt),
        }
        for appt in pg["items"]
    ]

    return render(
        request,
        "crm/appointments_board.html",
        {
            "active_tab": tab,
            "tab_counts": tab_counts,
            "pg": pg,
            "rows": rows,
            "crm_subnav": get_crm_subnav_counts(),
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": user_is_crm_admin(request.user),
        },
    )


@crm_edit_required
@require_POST
def appointment_update_status(request, pk: int):
    appt = get_object_or_404(
        CrmAppointment.objects.select_related("lead", "sales_rep"), pk=pk
    )
    action = (request.POST.get("action") or "").strip().upper()
    open_opportunity = request.POST.get("open_opportunity") in ("1", "true", "on", "yes")
    if action == "SHOWED_CONVERT":
        action = "SHOWED"
        open_opportunity = True

    outcome_notes = (request.POST.get("sales_outcome_notes") or "").strip()
    next_tab = (request.POST.get("tab") or "today").strip().lower()
    if next_tab not in ("today", "upcoming", "past"):
        next_tab = "today"

    try:
        updated = update_appointment_outcome(
            appt,
            actor=request.user,
            action=action,
            outcome_notes=outcome_notes,
        )
        if action == "SHOWED" and open_opportunity:
            opp = convert_lead_to_opportunity(
                updated.lead,
                actor=request.user,
                sales_rep=updated.sales_rep,
                notes=outcome_notes,
            )
            if updated.lead.hack_license:
                alert = get_not_approved_driver_alert(updated.lead.hack_license)
                if alert:
                    reason = alert.get("reason") or "Carrier Declined"
                    messages.warning(
                        request,
                        f"INSURANCE WARNING: Hack {updated.lead.hack_license} is on Not Approved Drivers ({reason}). Review with Management before leasing.",
                    )
            messages.success(
                request,
                f"Appointment #{updated.pk} marked Showed and linked to Opportunity #{opp.pk}.",
            )
            return redirect("crm:opportunity_edit", pk=opp.pk)

        extra = (
            f" Lead promoted to CRM Contact ({updated.lead.hack_license})."
            if action == "WON"
            else ""
        )
        messages.success(request, f"Appointment #{updated.pk} updated ({action}).{extra}")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect(f"/ops/crm/appointments/?tab={next_tab}")


# ============================================================================
# 5. Sales Rep Calendar Settings (/ops/crm/settings/calendar/)
# ============================================================================


@crm_access_required
@require_GET
def calendar_settings_view(request):
    is_admin = user_is_crm_admin(request.user)
    can_edit = user_can_edit_crm(request.user)

    staff_qs = (
        User.objects.filter(is_active=True, user_type=CoreUser.UserType.STAFF)
        .select_related("sales_rep_calendar_profile")
        .order_by("username")
    )
    if not is_admin:
        staff_qs = staff_qs.filter(pk=request.user.pk)

    rep_rows = []
    for u in staff_qs:
        prof = getattr(u, "sales_rep_calendar_profile", None)
        rep_rows.append(
            {
                "user": u,
                "is_leasing_sales_rep": prof.is_leasing_sales_rep if prof else False,
                "calendar_sync_mode": (
                    prof.calendar_sync_mode
                    if prof
                    else SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE
                ),
                "google_calendar_id": prof.google_calendar_id if prof else "primary",
                "google_connected_email": prof.google_connected_email if prof else "",
                "google_sync_enabled": prof.google_sync_enabled if prof else False,
                "has_google_refresh_token": prof.has_google_refresh_token if prof else False,
            }
        )

    return render(
        request,
        "crm/calendar_settings.html",
        {
            "rep_rows": rep_rows,
            "sync_mode_choices": SalesRepCalendarProfile.CalendarSyncMode.choices,
            "crm_subnav": get_crm_subnav_counts(),
            "is_admin": is_admin,
            "can_edit": can_edit,
        },
    )


@crm_edit_required
@require_POST
def calendar_settings_save(request, user_id: int):
    is_admin = user_is_crm_admin(request.user)
    if not is_admin and request.user.pk != user_id:
        return render(
            request,
            "403.html",
            {"denied_reason": "Only Admins can update another Sales Rep's calendar settings."},
            status=403,
        )

    target_user = get_object_or_404(User, pk=user_id, is_active=True)
    mode = (request.POST.get("calendar_sync_mode") or SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE).strip().upper()
    valid_modes = {c[0] for c in SalesRepCalendarProfile.CalendarSyncMode.choices}
    if mode not in valid_modes:
        mode = SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE

    with transaction.atomic():
        prof, _ = SalesRepCalendarProfile.objects.get_or_create(user=target_user)
        if is_admin:
            prof.is_leasing_sales_rep = request.POST.get("is_leasing_sales_rep") in ("1", "true", "on", "yes")
        prof.calendar_sync_mode = mode
        prof.google_calendar_id = (request.POST.get("google_calendar_id") or "primary").strip()[:255]
        prof.google_connected_email = (request.POST.get("google_connected_email") or "").strip()
        if (
            "google_sync_field_present" in request.POST
            or "google_sync_enabled" in request.POST
        ):
            prof.google_sync_enabled = request.POST.get("google_sync_enabled") in (
                "1",
                "true",
                "on",
                "yes",
            )
        prof.save()

        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=f"calendar_profile:{target_user.pk}",
            action="SALES_REP_CALENDAR_UPDATED",
            diff_json={
                "user": target_user.username,
                "is_leasing_sales_rep": prof.is_leasing_sales_rep,
                "calendar_sync_mode": prof.calendar_sync_mode,
                "google_sync_enabled": prof.google_sync_enabled,
            },
        )

    messages.success(request, f"Saved calendar profile for {target_user.username}.")
    return redirect("crm:calendar_settings")


def _resolve_public_apply_base_url(request) -> str:
    from apps.core.models import TenantConfig

    tenant_base = TenantConfig.get_cached_values()["public_base_url"].rstrip("/")
    env_base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    default_base = TenantConfig.DEFAULT_VALUES["public_base_url"].rstrip("/")
    if tenant_base and tenant_base != default_base:
        configured = tenant_base
    else:
        configured = env_base
    if configured:
        return f"{configured}{reverse('public_lead_apply')}"
    return request.build_absolute_uri(reverse("public_lead_apply"))


def _sanitize_qr_filename_part(raw: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_")[:60]


@crm_access_required
@require_GET
def lead_channel_qr_svg(request):
    """
    Generate a crisp vector SVG QR code strictly for a QML /apply/ tracking URL.
    Never encodes arbitrary external URLs; gated to CRM staff (403 for setters).
    """
    src = (request.GET.get("src") or "").strip()[:80]
    campaign = (request.GET.get("campaign") or "").strip()[:80]
    download = (request.GET.get("download") or "").strip().lower() in ("1", "true", "yes")

    apply_base = _resolve_public_apply_base_url(request)
    target_url = build_public_apply_url(apply_base, src=src, campaign=campaign)
    svg_xml = build_channel_qr_svg(target_url, scale=6, border=2)

    resp = HttpResponse(svg_xml, content_type="image/svg+xml; charset=utf-8")
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, max-age=300"
    if download:
        parts = [p for p in (_sanitize_qr_filename_part(src), _sanitize_qr_filename_part(campaign)) if p]
        safe_slug = "_".join(parts)[:60] or "qml_apply"
        resp["Content-Disposition"] = f'attachment; filename="qml_qr_{safe_slug}.svg"'
    return resp


@crm_access_required
@require_GET
def lead_channel_qr_card(request):
    """Printable flyer/poster QR card displaying inline vector SVG + readable /apply/ URL."""
    src = (request.GET.get("src") or "").strip()[:80]
    campaign = (request.GET.get("campaign") or "").strip()[:80]
    label = (request.GET.get("label") or "").strip()[:80] or resolve_public_source(src)

    apply_base = _resolve_public_apply_base_url(request)
    target_url = build_public_apply_url(apply_base, src=src, campaign=campaign)
    svg_xml = build_channel_qr_svg(target_url, scale=8, border=2)

    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    cfg = CrmSettings.get_solo()
    dl_params = {"download": "1"}
    if src:
        dl_params["src"] = src
    if campaign:
        dl_params["campaign"] = campaign

    return render(
        request,
        "crm/channel_qr_card.html",
        {
            "channel_label": label,
            "src": src,
            "campaign": campaign,
            "target_url": target_url,
            "qr_svg_markup": svg_xml,
            "download_svg_url": f"{reverse('crm:lead_channel_qr_svg')}?{urlencode(dl_params)}",
            "office_address": tenant_vals["office_address_full"],
            "office_phone": (cfg.leasing_callback_phone or "").strip() or tenant_vals["leasing_phone"],
            "tenant_config": tenant_vals,
        },
    )


# ============================================================================
# 6. Public Mobile-First Driver Lead Form (/apply/, outside /ops/)
# ============================================================================

PUBLIC_APPLY_RL_MAX = 5
PUBLIC_APPLY_RL_WINDOW_SECONDS = 3600

PUBLIC_LEASE_CHOICES = (
    (CrmLead.PreferredLeaseType.WEEKLY, "Weekly Lease"),
    (CrmLead.PreferredLeaseType.SHIFT, "DOV / Shift"),
    (CrmLead.PreferredLeaseType.LTO, "Lease-to-Own"),
    (CrmLead.PreferredLeaseType.WAV, "WAV (Wheelchair Accessible)"),
    (CrmLead.PreferredLeaseType.UNDECIDED, "Not Sure Yet"),
)


def _get_client_ip(request) -> str:
    return get_client_ip(request)


@require_http_methods(["GET", "POST"])
def public_lead_apply(request):
    """
    Unauthenticated, mobile-first QML Driver Leasing inquiry form mounted at /apply/.
    Protected by Django CSRF, hidden honeypot field, and cache-based proxy-aware IP rate limiting (5/hr).
    """
    raw_src = (request.POST.get("src") or request.GET.get("src") or "").strip()[:40]
    raw_campaign = (request.POST.get("campaign") or request.GET.get("campaign") or "").strip()[:80]
    resolved_source = resolve_public_source(raw_src)

    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    cfg = CrmSettings.get_solo()
    office_phone = (cfg.leasing_callback_phone or "").strip() or tenant_vals["leasing_phone"]
    office_address = tenant_vals["office_address_full"]

    base_ctx = {
        "src": raw_src,
        "campaign": raw_campaign,
        "lease_choices": PUBLIC_LEASE_CHOICES,
        "office_phone": office_phone,
        "office_address": office_address,
        "company_name": tenant_vals["company_name"],
        "short_name": tenant_vals["short_name"],
        "tenant_config": tenant_vals,
        "submitted": False,
        "error_message": "",
        "form_values": {},
    }

    if request.method == "GET":
        return render(request, "crm/public_apply.html", base_ctx)

    # 1. Honeypot bot check -> silently show thank-you without touching DB
    if (request.POST.get("website_url") or "").strip():
        return render(request, "crm/public_apply.html", {**base_ctx, "submitted": True})

    # 2. Per-IP rate limit (max 10 POST submissions/IP/hour)
    ip_hash = hashlib.sha256(_get_client_ip(request).encode("utf-8")).hexdigest()[:24]
    rl_key = f"crm:apply_rl:{ip_hash}"
    current_hits = int(cache.get(rl_key) or 0)
    if current_hits >= PUBLIC_APPLY_RL_MAX:
        return render(
            request,
            "crm/public_apply.html",
            {
                **base_ctx,
                "error_message": (
                    "Too many submissions from your connection. "
                    f"Please call our leasing office directly at {office_phone}."
                ),
            },
            status=429,
        )

    full_name = (request.POST.get("full_name") or "").strip()[:150]
    raw_phone = (request.POST.get("phone") or "").strip()[:40]
    hack_license = (request.POST.get("hack_license") or "").strip()[:40]
    preferred_lease = (request.POST.get("preferred_lease_type") or CrmLead.PreferredLeaseType.UNDECIDED).strip().upper()
    referred_by = (request.POST.get("referred_by") or "").strip()[:40]

    form_values = {
        "full_name": full_name,
        "phone": raw_phone,
        "hack_license": hack_license,
        "preferred_lease_type": preferred_lease,
        "referred_by": referred_by,
    }

    if not full_name:
        return render(
            request,
            "crm/public_apply.html",
            {**base_ctx, "form_values": form_values, "error_message": "Please enter your full name."},
            status=400,
        )

    if not normalize_lead_phone(raw_phone):
        return render(
            request,
            "crm/public_apply.html",
            {
                **base_ctx,
                "form_values": form_values,
                "error_message": "Please enter a valid 10-digit US mobile phone number.",
            },
            status=400,
        )

    cache.set(rl_key, current_hits + 1, timeout=PUBLIC_APPLY_RL_WINDOW_SECONDS)

    ingest_lead(
        phone=raw_phone,
        full_name=full_name,
        hack_license=hack_license,
        source=resolved_source,
        campaign_tag=raw_campaign,
        priority=CrmLead.Priority.HOT,
        preferred_lease_type=preferred_lease,
        referred_by_driver_id=referred_by,
        notes=f"Public /apply/ form submission (src={raw_src or 'direct'}, campaign={raw_campaign or '-'}).",
        skip_active_drivers=False,
        skip_not_approved=False,
    )

    return render(
        request,
        "crm/public_apply.html",
        {**base_ctx, "submitted": True, "applicant_name": full_name},
    )
