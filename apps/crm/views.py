from __future__ import annotations

import csv
import uuid
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_crm_cache
from apps.core.models import AuditLog
from apps.core.pagination import paginate_items
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime
from apps.crm.email_services import (
    render_crm_inventory_email,
    send_crm_inventory_report_email,
    send_crm_scoreboard_email,
)
from apps.crm.forms import (
    CrmCaseForm,
    CrmContactForm,
    CrmInventoryReportEmailConfigForm,
    CrmOpportunityForm,
    CrmSettingsForm,
)
from apps.crm.importers import import_crm_workbook
from apps.crm.lead_services import get_crm_subnav_counts
from apps.crm.models import (
    SEED_DROPDOWN_OPTIONS,
    CrmCase,
    CrmContact,
    CrmDigestEmailLog,
    CrmDropdownOption,
    CrmInventoryReportEmailConfig,
    CrmInventoryReportEmailLog,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
    normalize_crm_hack,
)
from apps.notifications.models import SmtpSettings
from apps.crm.permissions import (
    crm_access_required,
    crm_edit_required,
    crm_settings_admin_required,
    crm_superuser_required,
    user_can_edit_crm,
    user_is_crm_admin,
)
from apps.crm.services import (
    build_cases_board,
    build_contacts_board,
    build_insurance_handoff_board,
    build_opportunities_board,
    build_price_management_board,
    build_return_history_board,
    get_crm_purge_counts,
    lookup_driver_combined,
    lookup_medallion_details,
    lookup_tlc_license,
    purge_crm_data,
)

VALID_TABS = (
    "cases",
    "return_history",
    "opportunities",
    "price_management",
    "insurance_handoff",
    "contacts",
)
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def _staged_crm_dir() -> Path:
    d = Path(settings.MEDIA_ROOT) / "tmp_crm_imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _default_owner_for_user(user) -> str:
    return (getattr(user, "email", "") or "").strip() or getattr(user, "username", "")


def _crm_dashboard_redirect(tab: str, filter_mode: str, query: str = ""):
    safe_tab = tab if tab in VALID_TABS else "cases"
    params = {"tab": safe_tab, "filter": filter_mode}
    if query:
        params["q"] = query
    return redirect(f"{reverse('crm:dashboard')}?{urlencode(params)}")


def _case_post_save_redirect(obj: CrmCase):
    if obj.is_in_inventory:
        return _crm_dashboard_redirect("cases", "inventory")
    if (
        (obj.marked or "").strip().lower() == "scheduled"
        and obj.return_date is None
        and obj.lease_date is None
    ):
        return _crm_dashboard_redirect("cases", "scheduled")
    if obj.is_confirmed_return:
        return _crm_dashboard_redirect("return_history", "all")
    return _crm_dashboard_redirect("cases", "inventory")


# ============================================================================
# 1. Unified 6-Tab CRM Dashboard (/ops/crm/)
# ============================================================================

@crm_access_required
@require_GET
def dashboard(request):
    tab = (request.GET.get("tab") or "cases").strip().lower()
    if tab not in VALID_TABS:
        tab = "cases"

    query = (request.GET.get("q") or "").strip()
    can_edit = user_can_edit_crm(request.user)
    is_admin = user_is_crm_admin(request.user)
    is_superuser = bool(request.user.is_superuser)

    context: dict = {
        "active_tab": tab,
        "query": query,
        "can_edit": can_edit,
        "is_admin": is_admin,
        "is_superuser": is_superuser,
        "crm_subnav": get_crm_subnav_counts(),
    }

    if tab == "cases":
        filter_mode = (request.GET.get("filter") or "inventory").strip().lower()
        board = build_cases_board(filter_mode=filter_mode, query=query)
        default_sort = "return_date" if board["filter_mode"] == "scheduled" else ""
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "medallion": "medallion_no",
                "vehicle": ("vehicle_year", "vehicle_model"),
                "driver": "contact_name",
                "status": ("marked", "upcoming_status"),
                "return_date": lambda r: r["return_date"] or r["scheduled_return_date"],
                "inventory_days": "days_in_inventory",
                "validation": "validated",
            },
            default_sort=default_sort,
            default_dir="asc",
        )
        if board["filter_mode"] in ("inventory", "available", "reserved"):
            sorted_rows = sorted(sorted_rows, key=lambda r: r["return_group_rank"])
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "cases_board": board,
                "cases_pg": pg,
                "sort_state": sort_state,
            }
        )
    elif tab == "return_history":
        filter_mode = (request.GET.get("filter") or "pending").strip().lower()
        board = build_return_history_board(filter_mode=filter_mode, query=query)
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "return_date": ("return_date", "date_added"),
                "medallion": ("medallion_no", "vehicle_year", "vehicle_model"),
                "driver": ("contact_name", "driver_hack"),
                "status": ("marked", "return_reason", "upcoming_status"),
                "inventory_days": ("days_in_inventory", "lease_date"),
                "validation": "validated",
            },
        )
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "ret_hist_board": board,
                "ret_hist_pg": pg,
                "sort_state": sort_state,
            }
        )
    elif tab == "opportunities":
        filter_mode = (request.GET.get("filter") or "open").strip().lower()
        board = build_opportunities_board(filter_mode=filter_mode, query=query)
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "driver": ("driver_name", "created_datetime"),
                "source": "source",
                "deal": ("medallion_no", "model_looking_for"),
                "stage": ("stage", "follow_up_date"),
                "validation": "validated",
            },
        )
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "opps_board": board,
                "opps_pg": pg,
                "sort_state": sort_state,
            }
        )
    elif tab == "price_management":
        filter_mode = (request.GET.get("filter") or "pending").strip().lower()
        board = build_price_management_board(filter_mode=filter_mode, query=query)
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "close_date": ("close_date", "created_datetime"),
                "medallion": ("medallion_no", "lease_type"),
                "driver": ("driver_name", "driver_hack"),
                "lease_amount": ("lease_amount", "quoted_amount"),
                "deposit": ("deposit", "deposit_weekly"),
                "validation": "validated",
            },
        )
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "price_board": board,
                "price_pg": pg,
                "sort_state": sort_state,
            }
        )
    elif tab == "insurance_handoff":
        filter_mode = (request.GET.get("filter") or "pending").strip().lower()
        board = build_insurance_handoff_board(filter_mode=filter_mode, query=query)
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "date": ("event_date", "action_label"),
                "medallion": ("medallion_no", "vehicle_label"),
                "policy": "policy_number",
                "driver": "driver_name",
                "lease": "lease_or_reason",
                "status": ("insurance_validated", "status_detail"),
            },
        )
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "ins_board": board,
                "ins_pg": pg,
                "sort_state": sort_state,
            }
        )
    else:
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        board = build_contacts_board(filter_mode=filter_mode, query=query)
        sorted_rows, sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "hack": "hack_license",
                "name": "name",
                "source": "source_badge",
                "tlc_exp": ("tlc_status", "tlc_expiration_date"),
            },
        )
        pg = paginate_items(sorted_rows, request, per_page=50)
        context.update(
            {
                "filter_mode": board["filter_mode"],
                "contacts_board": board,
                "contacts_pg": pg,
                "sort_state": sort_state,
            }
        )

    return render(request, "crm/dashboard.html", context)


# ============================================================================
# 2. Returns & Inventory (CrmCase) CRUD & Inline Actions
# ============================================================================

@crm_edit_required
def case_create(request):
    if request.method == "GET":
        initial = {
            "date_added": eastern_today(),
            "owner": _default_owner_for_user(request.user),
            "marked": "Scheduled",
            "upcoming_status": "Available",
            "medallion_no": (request.GET.get("medallion") or "").strip().upper(),
            "driver_hack": (request.GET.get("hack") or "").strip().upper(),
        }
        form = CrmCaseForm(initial=initial)
        return render(
            request,
            "crm/case_form.html",
            {
                "form": form,
                "is_edit": False,
                "case_obj": None,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
            },
        )

    form = CrmCaseForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.created_by = request.user
            obj.updated_by = request.user
            if not obj.owner:
                obj.owner = _default_owner_for_user(request.user)
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_CASE_CREATED",
                diff_json={
                    "medallion_no": obj.medallion_no,
                    "driver_hack": obj.driver_hack,
                    "marked": obj.marked,
                },
            )
        invalidate_crm_cache()
        messages.success(request, f"Created CRM return case for medallion {obj.medallion_no}.")
        return _case_post_save_redirect(obj)

    return render(
        request,
        "crm/case_form.html",
        {"form": form, "is_edit": False, "case_obj": None, "is_admin": user_is_crm_admin(request.user)},
        status=400,
    )


@crm_edit_required
def case_edit(request, pk: int):
    case_obj = get_object_or_404(CrmCase, pk=pk)
    if request.method == "GET":
        form = CrmCaseForm(instance=case_obj)
        return render(
            request,
            "crm/case_form.html",
            {
                "form": form,
                "is_edit": True,
                "case_obj": case_obj,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
            },
        )

    form = CrmCaseForm(request.POST, instance=case_obj)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            if obj.return_date is None:
                obj.return_datetime = None
            if not obj.is_confirmed_return:
                obj.validated = False
                obj.validated_at = None
                obj.validated_by = None
            if not obj.is_insurance_handoff_candidate:
                obj.insurance_validated = False
                obj.insurance_validated_at = None
                obj.insurance_validated_by = None
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_CASE_UPDATED",
                diff_json={
                    "medallion_no": obj.medallion_no,
                    "marked": obj.marked,
                    "upcoming_status": obj.upcoming_status,
                },
            )
        invalidate_crm_cache()
        messages.success(request, f"Updated CRM case for medallion {obj.medallion_no}.")
        return _case_post_save_redirect(obj)

    return render(
        request,
        "crm/case_form.html",
        {
            "form": form,
            "is_edit": True,
            "case_obj": case_obj,
            "is_admin": user_is_crm_admin(request.user),
        },
        status=400,
    )


@crm_edit_required
@require_POST
def case_mark_returned(request, pk: int):
    with transaction.atomic():
        obj = get_object_or_404(CrmCase.objects.select_for_update(), pk=pk)
        today = eastern_today()
        obj.marked = "Inventory"
        if obj.return_date is None:
            obj.return_date = today
        if obj.return_datetime is None:
            obj.return_datetime = timezone.now()
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "marked",
                "return_date",
                "return_datetime",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_CASE_MARKED_RETURNED",
            diff_json={"medallion_no": obj.medallion_no, "return_date": obj.return_date.isoformat()},
        )
    invalidate_crm_cache()
    messages.success(request, f"Marked {obj.medallion_no} returned into Inventory.")
    next_filter = (request.POST.get("next_filter") or "inventory").strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    return _crm_dashboard_redirect("cases", next_filter, next_q)


@crm_edit_required
@require_POST
def case_toggle_validated(request, pk: int):
    with transaction.atomic():
        obj = get_object_or_404(CrmCase.objects.select_for_update(), pk=pk)
        if not obj.is_confirmed_return:
            return HttpResponse("Only confirmed returns can be validated.", status=400)
        obj.validated = not obj.validated
        if obj.validated:
            obj.validated_at = timezone.now()
            obj.validated_by = request.user
        else:
            obj.validated_at = None
            obj.validated_by = None
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "validated",
                "validated_at",
                "validated_by",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_CASE_VALIDATED_TOGGLED",
            diff_json={"medallion_no": obj.medallion_no, "validated": obj.validated},
        )
    invalidate_crm_cache()
    messages.success(
        request,
        f"Medallion {obj.medallion_no} marked {'Validated' if obj.validated else 'Unvalidated'}.",
    )
    next_tab = (request.POST.get("next_tab") or "cases").strip().lower()
    if next_tab not in VALID_TABS:
        next_tab = "cases"
    default_filter = "pending" if next_tab == "return_history" else "inventory"
    next_filter = (request.POST.get("next_filter") or default_filter).strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    return _crm_dashboard_redirect(next_tab, next_filter, next_q)


@crm_edit_required
@require_POST
def case_toggle_insurance_validated(request, pk: int):
    with transaction.atomic():
        obj = get_object_or_404(CrmCase.objects.select_for_update(), pk=pk)
        obj.insurance_validated = not obj.insurance_validated
        if obj.insurance_validated:
            obj.insurance_validated_at = timezone.now()
            obj.insurance_validated_by = request.user
        else:
            obj.insurance_validated_at = None
            obj.insurance_validated_by = None
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "insurance_validated",
                "insurance_validated_at",
                "insurance_validated_by",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_CASE_INSURANCE_VALIDATED_TOGGLED",
            diff_json={
                "medallion_no": obj.medallion_no,
                "insurance_validated": obj.insurance_validated,
            },
        )
    invalidate_crm_cache()
    messages.success(
        request,
        f"Insurance Handoff for case {obj.medallion_no}: "
        f"{'Validated' if obj.insurance_validated else 'Pending'}.",
    )
    next_tab = (request.POST.get("next_tab") or "insurance_handoff").strip().lower()
    next_filter = (request.POST.get("next_filter") or "pending").strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    return _crm_dashboard_redirect(next_tab, next_filter, next_q)


@crm_edit_required
@require_POST
def case_delete(request, pk: int):
    if not user_is_crm_admin(request.user):
        messages.error(request, "Admin access is required to delete CRM cases.")
        return redirect(f"{reverse('crm:dashboard')}?tab=cases")
    with transaction.atomic():
        obj = get_object_or_404(CrmCase.objects.select_for_update(), pk=pk)
        med = obj.medallion_no
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_CASE_DELETED",
            diff_json={"medallion_no": med, "driver_hack": obj.driver_hack},
        )
        obj.delete()
    invalidate_crm_cache()
    messages.success(request, f"Deleted CRM case for medallion {med}.")
    return redirect(f"{reverse('crm:dashboard')}?tab=cases&filter=inventory")


# ============================================================================
# 3. Opportunities (CrmOpportunity) CRUD & Inline Actions
# ============================================================================

@crm_edit_required
def opportunity_create(request):
    if request.method == "GET":
        initial = {
            "owner": _default_owner_for_user(request.user),
            "stage": "Open / Quoted",
            "driver_hack": (request.GET.get("hack") or "").strip().upper(),
            "driver_name": (request.GET.get("driver_name") or "").strip(),
            "phone": (request.GET.get("phone") or "").strip(),
            "email": (request.GET.get("email") or "").strip(),
            "medallion_no": (request.GET.get("medallion") or "").strip().upper(),
        }
        form = CrmOpportunityForm(initial=initial)
        return render(
            request,
            "crm/opportunity_form.html",
            {
                "form": form,
                "is_edit": False,
                "opp_obj": None,
                "origin_lead": None,
                "origin_appt": None,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
                "stage_lower": (form["stage"].value() or "").strip().lower(),
            },
        )

    form = CrmOpportunityForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.created_by = request.user
            obj.updated_by = request.user
            if not obj.owner:
                obj.owner = _default_owner_for_user(request.user)
            if obj.is_closed_won and obj.close_date is None:
                obj.close_date = eastern_today()
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_OPPORTUNITY_CREATED",
                diff_json={
                    "driver_hack": obj.driver_hack,
                    "driver_name": obj.driver_name,
                    "stage": obj.stage,
                    "medallion_no": obj.medallion_no,
                },
            )
        invalidate_crm_cache()
        messages.success(request, f"Created opportunity for {obj.driver_name or obj.driver_hack or 'driver'}.")
        return redirect(f"{reverse('crm:dashboard')}?tab=opportunities&filter=all")

    return render(
        request,
        "crm/opportunity_form.html",
        {
            "form": form,
            "is_edit": False,
            "opp_obj": None,
            "is_admin": user_is_crm_admin(request.user),
            "stage_lower": (form["stage"].value() or "").strip().lower(),
        },
        status=400,
    )


@crm_edit_required
def opportunity_edit(request, pk: int):
    opp_obj = get_object_or_404(CrmOpportunity, pk=pk)
    origin_lead = (
        opp_obj.source_leads.select_related("assigned_to")
        .prefetch_related("appointments__sales_rep")
        .first()
    )
    origin_appt = None
    if origin_lead is not None:
        appts = sorted(
            origin_lead.appointments.all(),
            key=lambda a: (a.scheduled_at, a.pk),
            reverse=True,
        )
        origin_appt = appts[0] if appts else None

    if request.method == "GET":
        form = CrmOpportunityForm(instance=opp_obj)
        return render(
            request,
            "crm/opportunity_form.html",
            {
                "form": form,
                "is_edit": True,
                "opp_obj": opp_obj,
                "origin_lead": origin_lead,
                "origin_appt": origin_appt,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
                "stage_lower": (form["stage"].value() or "").strip().lower(),
            },
        )

    form = CrmOpportunityForm(request.POST, instance=opp_obj)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            if obj.is_closed_won and obj.close_date is None:
                obj.close_date = eastern_today()
            if not obj.is_closed_won:
                obj.validated = False
                obj.validated_at = None
                obj.validated_by = None
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_OPPORTUNITY_UPDATED",
                diff_json={
                    "stage": obj.stage,
                    "medallion_no": obj.medallion_no,
                    "driver_hack": obj.driver_hack,
                },
            )
        invalidate_crm_cache()
        messages.success(request, f"Updated opportunity for {obj.driver_name or obj.driver_hack or 'driver'}.")
        return redirect(f"{reverse('crm:dashboard')}?tab=opportunities&filter=all")

    return render(
        request,
        "crm/opportunity_form.html",
        {
            "form": form,
            "is_edit": True,
            "opp_obj": opp_obj,
            "origin_lead": origin_lead,
            "origin_appt": origin_appt,
            "is_admin": user_is_crm_admin(request.user),
            "crm_subnav": get_crm_subnav_counts(),
            "stage_lower": (form["stage"].value() or "").strip().lower(),
        },
        status=400,
    )


@crm_edit_required
@require_POST
def opportunity_toggle_validated(request, pk: int):
    with transaction.atomic():
        obj = get_object_or_404(CrmOpportunity.objects.select_for_update(), pk=pk)
        if not obj.is_closed_won:
            return HttpResponse(
                "Only Closed Won opportunities can be validated.",
                status=400,
            )
        obj.validated = not obj.validated
        if obj.validated:
            obj.validated_at = timezone.now()
            obj.validated_by = request.user
        else:
            obj.validated_at = None
            obj.validated_by = None
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "validated",
                "validated_at",
                "validated_by",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_OPPORTUNITY_VALIDATED_TOGGLED",
            diff_json={"driver_hack": obj.driver_hack, "validated": obj.validated},
        )
    invalidate_crm_cache()
    messages.success(
        request,
        f"Opportunity marked {'Validated' if obj.validated else 'Unvalidated'}.",
    )
    next_tab = (request.POST.get("next_tab") or "opportunities").strip().lower()
    if next_tab not in VALID_TABS:
        next_tab = "opportunities"
    default_filter = "pending" if next_tab == "price_management" else "open"
    next_filter = (request.POST.get("next_filter") or default_filter).strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    return _crm_dashboard_redirect(next_tab, next_filter, next_q)


@crm_edit_required
@require_POST
def opportunity_toggle_insurance_validated(request, pk: int):
    with transaction.atomic():
        obj = get_object_or_404(CrmOpportunity.objects.select_for_update(), pk=pk)
        obj.insurance_validated = not obj.insurance_validated
        if obj.insurance_validated:
            obj.insurance_validated_at = timezone.now()
            obj.insurance_validated_by = request.user
        else:
            obj.insurance_validated_at = None
            obj.insurance_validated_by = None
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "insurance_validated",
                "insurance_validated_at",
                "insurance_validated_by",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_OPPORTUNITY_INSURANCE_VALIDATED_TOGGLED",
            diff_json={
                "medallion_no": obj.medallion_no,
                "driver_hack": obj.driver_hack,
                "insurance_validated": obj.insurance_validated,
            },
        )
    invalidate_crm_cache()
    messages.success(
        request,
        f"Insurance Handoff for {obj.driver_name or obj.driver_hack}: "
        f"{'Validated' if obj.insurance_validated else 'Pending'}.",
    )
    next_tab = (request.POST.get("next_tab") or "insurance_handoff").strip().lower()
    next_filter = (request.POST.get("next_filter") or "pending").strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    return _crm_dashboard_redirect(next_tab, next_filter, next_q)


@crm_edit_required
@require_POST
def opportunity_delete(request, pk: int):
    if not user_is_crm_admin(request.user):
        messages.error(request, "Admin access is required to delete CRM opportunities.")
        return redirect(f"{reverse('crm:dashboard')}?tab=opportunities")
    with transaction.atomic():
        obj = get_object_or_404(CrmOpportunity.objects.select_for_update(), pk=pk)
        who = obj.driver_name or obj.driver_hack
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(obj.pk),
            action="CRM_OPPORTUNITY_DELETED",
            diff_json={"driver_hack": obj.driver_hack, "driver_name": obj.driver_name},
        )
        obj.delete()
    invalidate_crm_cache()
    messages.success(request, f"Deleted CRM opportunity for {who}.")
    return redirect(f"{reverse('crm:dashboard')}?tab=opportunities&filter=all")


# ============================================================================
# 4. Contacts CRUD & Combined JSON Lookup APIs
# ============================================================================

@crm_edit_required
def contact_create(request):
    if request.method == "GET":
        initial = {
            "contact_owner": _default_owner_for_user(request.user),
            "hack_license": (request.GET.get("hack") or "").strip().upper(),
        }
        form = CrmContactForm(initial=initial)
        return render(
            request,
            "crm/contact_form.html",
            {
                "form": form,
                "is_edit": False,
                "contact_obj": None,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
            },
        )

    form = CrmContactForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            if not obj.contact_owner:
                obj.contact_owner = _default_owner_for_user(request.user)
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_CONTACT_CREATED",
                diff_json={"hack_license": obj.hack_license, "name": obj.full_name},
            )
        if obj.hack_license and not CrmTlcStatus.objects.filter(hack_license=obj.hack_license).exists():
            lookup_tlc_license(obj.hack_license, persist=True)
        invalidate_crm_cache()
        messages.success(request, f"Saved CRM contact {obj.full_name or obj.hack_license}.")
        return redirect(f"{reverse('crm:dashboard')}?tab=contacts")

    return render(
        request,
        "crm/contact_form.html",
        {"form": form, "is_edit": False, "contact_obj": None},
        status=400,
    )


@crm_edit_required
def contact_edit(request, pk: int):
    contact_obj = get_object_or_404(CrmContact, pk=pk)
    if request.method == "GET":
        form = CrmContactForm(instance=contact_obj)
        return render(
            request,
            "crm/contact_form.html",
            {
                "form": form,
                "is_edit": True,
                "contact_obj": contact_obj,
                "is_admin": user_is_crm_admin(request.user),
                "crm_subnav": get_crm_subnav_counts(),
            },
        )

    old_hack = contact_obj.hack_license
    form = CrmContactForm(request.POST, instance=contact_obj)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id=str(obj.pk),
                action="CRM_CONTACT_UPDATED",
                diff_json={"hack_license": obj.hack_license, "name": obj.full_name},
            )
        if obj.hack_license and (
            obj.hack_license != old_hack
            or not CrmTlcStatus.objects.filter(hack_license=obj.hack_license).exists()
        ):
            lookup_tlc_license(obj.hack_license, persist=True)
        invalidate_crm_cache()
        messages.success(request, f"Updated CRM contact {obj.full_name or obj.hack_license}.")
        return redirect(f"{reverse('crm:dashboard')}?tab=contacts")

    return render(
        request,
        "crm/contact_form.html",
        {"form": form, "is_edit": True, "contact_obj": contact_obj},
        status=400,
    )


@crm_access_required
@require_GET
def api_lookup_driver(request):
    hack = (request.GET.get("hack") or "").strip()
    force_tlc = (request.GET.get("refresh") or "").strip() in ("1", "true", "yes")
    data = lookup_driver_combined(hack, include_tlc=True, force_tlc=force_tlc)
    return JsonResponse(data)


@crm_access_required
@require_GET
def api_lookup_medallion(request):
    med = (request.GET.get("medallion") or "").strip()
    return JsonResponse(lookup_medallion_details(med))


# ============================================================================
# 5. CSV Export (/ops/crm/export/)
# ============================================================================

@crm_access_required
@require_GET
def export_csv(request):
    tab = (request.GET.get("tab") or "cases").strip().lower()
    if tab not in VALID_TABS:
        tab = "cases"
    filter_mode = (request.GET.get("filter") or "").strip().lower()
    query = (request.GET.get("q") or "").strip()
    today_str = eastern_today().isoformat()

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="crm_{tab}_{today_str}.csv"'
    writer = csv.writer(response)

    if tab == "cases":
        board = build_cases_board(filter_mode=filter_mode or "inventory", query=query)
        writer.writerow(
            [
                "Date Added",
                "Medallion",
                "Returning Driver",
                "Driver Hack",
                "Scheduled Return",
                "Return Reason",
                "Marked",
                "Return Date",
                "Days In Inventory",
                "Upcoming Status",
                "Upcoming Hack",
                "Lease Date",
                "Validated",
                "Insurance Validated",
                "Owner",
                "Note",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    r["date_added"].isoformat() if r["date_added"] else "",
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["contact_name"]),
                    _sanitize_csv(r["driver_hack"]),
                    r["scheduled_return_date"].isoformat() if r["scheduled_return_date"] else "",
                    _sanitize_csv(r["return_reason"]),
                    _sanitize_csv(r["marked"]),
                    r["return_date"].isoformat() if r["return_date"] else "",
                    "" if r["days_in_inventory"] is None else r["days_in_inventory"],
                    _sanitize_csv(r["upcoming_status"]),
                    _sanitize_csv(r["upcoming_hack"]),
                    r["lease_date"].isoformat() if r["lease_date"] else "",
                    "Yes" if r["validated"] else "No",
                    "Yes" if r["insurance_validated"] else "No",
                    _sanitize_csv(r["owner"]),
                    _sanitize_csv(r["note"]),
                ]
            )
    elif tab == "return_history":
        board = build_return_history_board(filter_mode=filter_mode or "all", query=query)
        writer.writerow(
            [
                "Date Added",
                "Medallion",
                "Vehicle Year",
                "Vehicle Model",
                "Returning Driver",
                "Driver Hack",
                "Scheduled Return",
                "Actual Return Date",
                "Return Reason",
                "Marked",
                "Days In Inventory",
                "Upcoming Status",
                "Upcoming Hack",
                "Re-Leased Date",
                "Validated",
                "Validated By",
                "Validated At (ET)",
                "Insurance Validated",
                "Owner",
                "Note",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    r["date_added"].isoformat() if r["date_added"] else "",
                    _sanitize_csv(r["medallion_no"]),
                    r["vehicle_year"] or "",
                    _sanitize_csv(r["vehicle_model"]),
                    _sanitize_csv(r["contact_name"]),
                    _sanitize_csv(r["driver_hack"]),
                    r["scheduled_return_date"].isoformat() if r["scheduled_return_date"] else "",
                    r["return_date"].isoformat() if r["return_date"] else "",
                    _sanitize_csv(r["return_reason"]),
                    _sanitize_csv(r["marked"]),
                    "" if r["days_in_inventory"] is None else r["days_in_inventory"],
                    _sanitize_csv(r["upcoming_status"]),
                    _sanitize_csv(r["upcoming_hack"]),
                    r["lease_date"].isoformat() if r["lease_date"] else "",
                    "Yes" if r["validated"] else "No",
                    _sanitize_csv(r["validated_by"]),
                    format_est_csv_datetime(r["validated_at"]) if r["validated_at"] else "",
                    "Yes" if r["insurance_validated"] else "No",
                    _sanitize_csv(r["owner"]),
                    _sanitize_csv(r["note"]),
                ]
            )
    elif tab == "price_management":
        board = build_price_management_board(filter_mode=filter_mode or "all", query=query)
        writer.writerow(
            [
                "Close Date",
                "Medallion",
                "Lease Type",
                "Vehicle Year",
                "Vehicle Model",
                "Driver Name",
                "Driver Hack",
                "Phone",
                "Email",
                "Source",
                "Quoted Amount",
                "Weekly Lease Amount",
                "Security Deposit",
                "Deposit Weekly",
                "Deposit Weeks",
                "Deposit Notes",
                "Discount Amount",
                "Discount Term",
                "Discount Notes",
                "Starting Days Free",
                "Starting Discount",
                "Validated",
                "Validated By",
                "Validated At (ET)",
                "Insurance Validated",
                "Owner",
                "Note",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    r["close_date"].isoformat() if r["close_date"] else "",
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["lease_type"]),
                    r["vehicle_year"] or "",
                    _sanitize_csv(r["vehicle_model"]),
                    _sanitize_csv(r["driver_name"]),
                    _sanitize_csv(r["driver_hack"]),
                    _sanitize_csv(r["phone"]),
                    _sanitize_csv(r["email"]),
                    _sanitize_csv(r["source"]),
                    f"{r['quoted_amount']:.2f}" if r["quoted_amount"] is not None else "",
                    f"{r['lease_amount']:.2f}" if r["lease_amount"] is not None else "",
                    f"{r['deposit']:.2f}" if r["deposit"] is not None else "",
                    f"{r['deposit_weekly']:.2f}" if r["deposit_weekly"] is not None else "",
                    r["deposit_weeks"] if r["deposit_weeks"] is not None else "",
                    _sanitize_csv(r["deposit_notes"]),
                    f"{r['discount_amount']:.2f}" if r["discount_amount"] is not None else "",
                    _sanitize_csv(r["discount_term"]),
                    _sanitize_csv(r["discount_notes"]),
                    r["starting_days_free"] if r["starting_days_free"] is not None else "",
                    f"{r['starting_discount']:.2f}" if r["starting_discount"] is not None else "",
                    "Yes" if r["validated"] else "No",
                    _sanitize_csv(r["validated_by"]),
                    format_est_csv_datetime(r["validated_at"]) if r["validated_at"] else "",
                    "Yes" if r["insurance_validated"] else "No",
                    _sanitize_csv(r["owner"]),
                    _sanitize_csv(r["note"]),
                ]
            )
    elif tab == "opportunities":
        board = build_opportunities_board(filter_mode=filter_mode or "all", query=query)
        writer.writerow(
            [
                "Created",
                "Driver Name",
                "Driver Hack",
                "Phone",
                "Email",
                "Source",
                "Model Looking For",
                "Lease Looking For",
                "Quoted Amount",
                "Stage",
                "Follow-Up Date",
                "Medallion",
                "Lease Type",
                "Close Date",
                "Validated",
                "Insurance Validated",
                "Owner",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    format_est_csv_datetime(r["created_datetime"]) if r["created_datetime"] else "",
                    _sanitize_csv(r["driver_name"]),
                    _sanitize_csv(r["driver_hack"]),
                    _sanitize_csv(r["phone"]),
                    _sanitize_csv(r["email"]),
                    _sanitize_csv(r["source"]),
                    _sanitize_csv(r["model_looking_for"]),
                    _sanitize_csv(r["lease_looking_for"]),
                    f"{r['quoted_amount']:.2f}" if r["quoted_amount"] is not None else "",
                    _sanitize_csv(r["stage"]),
                    r["follow_up_date"].isoformat() if r["follow_up_date"] else "",
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["lease_type"]),
                    r["close_date"].isoformat() if r["close_date"] else "",
                    "Yes" if r["validated"] else "No",
                    "Yes" if r["insurance_validated"] else "No",
                    _sanitize_csv(r["owner"]),
                ]
            )
    elif tab == "insurance_handoff":
        board = build_insurance_handoff_board(filter_mode=filter_mode or "all", query=query)
        writer.writerow(
            [
                "Type",
                "Action",
                "Event Date",
                "Medallion",
                "Policy #",
                "Driver Hack",
                "Driver Name",
                "Vehicle",
                "Lease / Reason",
                "Insurance Validated",
                "Validated By",
                "Owner",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    r["kind"],
                    _sanitize_csv(r["action_label"]),
                    r["event_date"].isoformat() if r["event_date"] else "",
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["policy_number"]),
                    _sanitize_csv(r["driver_hack"]),
                    _sanitize_csv(r["driver_name"]),
                    _sanitize_csv(r["vehicle_label"]),
                    _sanitize_csv(r["lease_or_reason"]),
                    "Yes" if r["insurance_validated"] else "No",
                    _sanitize_csv(r["insurance_validated_by"]),
                    _sanitize_csv(r["owner"]),
                ]
            )
    else:
        board = build_contacts_board(filter_mode=filter_mode or "all", query=query)
        writer.writerow(
            [
                "Hack License",
                "Driver Name",
                "Phone",
                "Email",
                "Source",
                "Active Medallion",
                "Lease Type",
                "Lead Source",
                "Owner",
                "TLC Status",
                "TLC Expiration",
            ]
        )
        for r in board["rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["hack_license"]),
                    _sanitize_csv(r["name"]),
                    _sanitize_csv(r["phone"]),
                    _sanitize_csv(r["email"]),
                    _sanitize_csv(r["source_badge"]),
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["lease_type"]),
                    _sanitize_csv(r["lead_source"]),
                    _sanitize_csv(r["contact_owner"]),
                    _sanitize_csv(r.get("tlc_status", "")),
                    r["tlc_expiration_date"].isoformat() if r["tlc_expiration_date"] else "",
                ]
            )

    return response


# ============================================================================
# 5b. Executive Inventory Summary Report & On-Demand Email (/ops/crm/inventory-report/)
# ============================================================================


@crm_access_required
@require_GET
def inventory_report_view(request):
    email_cfg = CrmInventoryReportEmailConfig.get_solo()
    smtp = SmtpSettings.get_solo()
    smtp_ready = bool(smtp.get_service_account_info())
    rendered = render_crm_inventory_email(
        custom_intro=email_cfg.custom_intro,
        subject_template=email_cfg.subject_template,
        sender_email=email_cfg.sender_email,
    )
    recent_logs = list(
        CrmInventoryReportEmailLog.objects.select_related("triggered_by")[:15]
    )
    return render(
        request,
        "crm/inventory_report.html",
        {
            "email_cfg": email_cfg,
            "smtp_ready": smtp_ready,
            "smtp_master_enabled": smtp.master_enabled,
            "rendered": rendered,
            "report": rendered["report"],
            "recent_logs": recent_logs,
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": user_is_crm_admin(request.user),
            "crm_subnav": get_crm_subnav_counts(),
        },
    )


@crm_edit_required
@require_POST
def inventory_report_send_now(request):
    override_recipients = (request.POST.get("override_recipients") or "").strip()
    custom_intro = request.POST.get("custom_intro")
    res = send_crm_inventory_report_email(
        recipients=override_recipients or None,
        custom_intro=custom_intro if custom_intro is not None else None,
        trigger_type=CrmInventoryReportEmailLog.TriggerType.MANUAL,
        actor=request.user,
    )
    if res.get("sent"):
        messages.success(
            request,
            f"Sent Inventory Summary email ({res['summary_snapshot']}) to {', '.join(res['recipients'])}.",
        )
    else:
        messages.error(request, f"Could not send Inventory Summary email: {res.get('error')}")
    return redirect("crm:inventory_report")


# ============================================================================
# 6. Superuser Streaming `QML CRM.xlsx` Preloader (/ops/crm/import-workbook/)
# ============================================================================

@crm_superuser_required
def import_workbook_view(request):
    preview = None
    staged_token = ""
    staged_filename = ""

    if request.method == "POST":
        action = (request.POST.get("action") or "preview").strip().lower()
        if action == "commit":
            token = (request.POST.get("staged_token") or "").strip()
            session_token = request.session.get("crm_import_staged_token", "")
            if not token or token != session_token:
                messages.error(request, "Invalid or expired staged workbook session. Please upload again.")
                return redirect("crm:import_workbook")
            staged_path = _staged_crm_dir() / f"{token}.xlsx"
            if not staged_path.is_file():
                messages.error(request, "Staged workbook file not found. Please upload again.")
                return redirect("crm:import_workbook")
            try:
                res = import_crm_workbook(str(staged_path), dry_run=False, actor=request.user)
                messages.success(
                    request,
                    f"CRM Workbook imported: Opps +{res['opportunities_created']}/~{res['opportunities_updated']}, "
                    f"Cases +{res['cases_created']}/~{res['cases_updated']}, "
                    f"Insurance backfilled (Opps {res['insurance_opps_backfilled']}, Cases {res['insurance_cases_backfilled']}), "
                    f"Contacts +{res['contacts_imported']}.",
                )
            finally:
                staged_path.unlink(missing_ok=True)
                request.session.pop("crm_import_staged_token", None)
                request.session.pop("crm_import_staged_name", None)
            return redirect(f"{reverse('crm:dashboard')}?tab=cases&filter=inventory")

        uploaded = request.FILES.get("workbook")
        if not uploaded:
            messages.error(request, "Select a QML CRM .xlsx file to preview.")
        elif not uploaded.name.lower().endswith(".xlsx"):
            messages.error(request, "Only .xlsx Excel workbooks are supported.")
        else:
            token = uuid.uuid4().hex
            staged_path = _staged_crm_dir() / f"{token}.xlsx"
            with open(staged_path, "wb+") as dest:
                for chunk in uploaded.chunks():
                    dest.write(chunk)
            try:
                preview = import_crm_workbook(str(staged_path), dry_run=True, actor=request.user)
                staged_token = token
                staged_filename = uploaded.name
                request.session["crm_import_staged_token"] = token
                request.session["crm_import_staged_name"] = uploaded.name
            except Exception as exc:  # noqa: BLE001
                staged_path.unlink(missing_ok=True)
                messages.error(request, f"Could not parse workbook: {exc}")

    return render(
        request,
        "crm/import_workbook.html",
        {
            "preview": preview,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
            "purge_counts": get_crm_purge_counts(),
        },
    )


@crm_superuser_required
@require_POST
def purge_crm_data_view(request):
    """Superuser-only pre-transition purge of CRM Cases, Opportunities, and Contacts."""
    confirm = (request.POST.get("confirm_phrase") or "").strip().upper()
    if confirm != "PURGE":
        messages.error(request, "Purge cancelled: type PURGE exactly to confirm.")
        return redirect("crm:import_workbook")

    clear_tlc_cache = (request.POST.get("clear_tlc_cache") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    deleted = purge_crm_data(clear_tlc_cache=clear_tlc_cache, actor=request.user)
    tlc_note = (
        f", {deleted['tlc_statuses']} TLC cache rows" if clear_tlc_cache else " (TLC cache preserved)"
    )
    messages.success(
        request,
        f"Purged CRM data: {deleted['cases']} cases, {deleted['opportunities']} opportunities, "
        f"{deleted['contacts']} contacts{tlc_note}. Settings and Dropdown Options were preserved.",
    )
    return redirect("crm:import_workbook")


# ============================================================================
# 7. Admin-Customizable CRM Settings (/ops/settings/crm/)
# ============================================================================

@crm_settings_admin_required
@require_GET
def crm_settings_view(request):
    cfg = CrmSettings.get_solo()
    settings_form = CrmSettingsForm(instance=cfg)
    inventory_email_cfg = CrmInventoryReportEmailConfig.get_solo()
    inventory_email_form = CrmInventoryReportEmailConfigForm(instance=inventory_email_cfg)
    smtp = SmtpSettings.get_solo()
    smtp_ready = bool(smtp.get_service_account_info())

    grouped_categories = []
    opts_by_cat: dict[str, list[CrmDropdownOption]] = {}
    for opt in CrmDropdownOption.objects.all().order_by("category", "sort_order", "label"):
        opts_by_cat.setdefault(opt.category, []).append(opt)

    for cat_val, cat_label in CrmDropdownOption.Category.choices:
        grouped_categories.append(
            {
                "value": cat_val,
                "label": cat_label,
                "options": opts_by_cat.get(cat_val, []),
            }
        )

    from apps.crm.lead_services import build_channel_links_for_active_sources

    configured_base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    public_apply_base_url = (
        f"{configured_base}{reverse('public_lead_apply')}"
        if configured_base
        else request.build_absolute_uri(reverse("public_lead_apply"))
    )
    active_lead_source_labels = [
        o.label
        for o in opts_by_cat.get(CrmDropdownOption.Category.LEAD_SOURCE, [])
        if o.is_active
    ] or list(SEED_DROPDOWN_OPTIONS.get("LEAD_SOURCE", []))
    channel_links = build_channel_links_for_active_sources(
        public_apply_base_url, active_lead_source_labels
    )

    recent_digest_logs = list(
        CrmDigestEmailLog.objects.select_related("triggered_by")[:10]
    )

    return render(
        request,
        "crm/crm_settings.html",
        {
            "cfg": cfg,
            "settings_form": settings_form,
            "inventory_email_cfg": inventory_email_cfg,
            "inventory_email_form": inventory_email_form,
            "smtp_ready": smtp_ready,
            "smtp_master_enabled": smtp.master_enabled,
            "grouped_categories": grouped_categories,
            "channel_links": channel_links,
            "public_apply_base_url": public_apply_base_url,
            "recent_digest_logs": recent_digest_logs,
        },
    )


@crm_settings_admin_required
@require_POST
def crm_scoreboard_send_test(request):
    """Admin-only 'Send Test Scoreboard Now' POST endpoint (does NOT advance last_scoreboard_sent_date)."""
    cfg = CrmSettings.get_solo()
    recipients = cfg.get_scoreboard_recipient_list()
    if not recipients and (request.user.email or "").strip():
        recipients = [request.user.email.strip()]
    period = (
        "1d"
        if cfg.scoreboard_cadence == CrmSettings.ScoreboardCadence.DAILY_WEEKDAYS
        else "7d"
    )
    res = send_crm_scoreboard_email(
        recipients=recipients,
        period=period,
        trigger_type=CrmDigestEmailLog.TriggerType.MANUAL,
        actor=request.user,
    )
    if res.get("sent"):
        messages.success(
            request,
            f"Sent test Scoreboard email ({res['summary_snapshot']}) to {', '.join(res['recipients'])}.",
        )
    else:
        messages.error(request, f"Could not send test Scoreboard email: {res.get('error')}")
    return redirect("crm_settings:crm_settings")


@crm_settings_admin_required
@require_POST
def crm_inventory_report_settings_save(request):
    cfg = CrmInventoryReportEmailConfig.get_solo()
    form = CrmInventoryReportEmailConfigForm(request.POST, instance=cfg)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id="crm_inventory_email_config",
                action="CRM_INVENTORY_EMAIL_CONFIG_UPDATED",
                diff_json={
                    "is_enabled": obj.is_enabled,
                    "frequency": obj.frequency,
                    "send_day_of_week": obj.send_day_of_week,
                    "send_hour_est": obj.send_hour_est,
                    "sender_email": obj.sender_email,
                    "recipient_count": len(obj.get_recipient_list()),
                },
            )
        messages.success(
            request,
            f"Saved Inventory Report Email schedule ({obj.schedule_summary()}, Auto={'ON' if obj.is_enabled else 'OFF'}).",
        )
    else:
        messages.error(request, "Invalid Inventory Report Email settings input.")
    return redirect("crm_settings:crm_settings")


@crm_settings_admin_required
@require_POST
def crm_settings_save(request):
    cfg = CrmSettings.get_solo()
    form = CrmSettingsForm(request.POST, instance=cfg)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            raw_token = (form.cleaned_data.get("new_lead_intake_token") or "").strip()
            if request.POST.get("clear_lead_intake_token") in ("1", "true", "on"):
                obj.clear_lead_intake_token()
            elif raw_token:
                obj.set_lead_intake_token(raw_token)
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="crm",
                record_id="crm_settings",
                action="CRM_SETTINGS_UPDATED",
                diff_json={
                    "tlc_api_enabled": obj.tlc_api_enabled,
                    "inventory_alert_days": obj.inventory_alert_days,
                    "leasing_callback_phone": obj.leasing_callback_phone,
                    "winback_exclude_negative_balance": obj.winback_exclude_negative_balance,
                    "winback_max_debt_threshold": str(obj.winback_max_debt_threshold),
                    "auto_winback_enabled": obj.auto_winback_enabled,
                    "auto_winback_floor": obj.auto_winback_floor,
                    "auto_winback_batch_size": obj.auto_winback_batch_size,
                    "setter_self_pull_enabled": obj.setter_self_pull_enabled,
                    "setter_pull_batch_size": obj.setter_pull_batch_size,
                    "setter_max_open_assigned": obj.setter_max_open_assigned,
                    "setter_max_daily_pull": obj.setter_max_daily_pull,
                    "bonus_per_showed_usd": str(obj.bonus_per_showed_usd),
                    "bonus_per_won_lease_usd": str(obj.bonus_per_won_lease_usd),
                    "bonus_per_driver_referral_usd": str(obj.bonus_per_driver_referral_usd),
                    "daily_walkin_email_enabled": obj.daily_walkin_email_enabled,
                    "daily_walkin_send_hour_et": obj.daily_walkin_send_hour_et,
                    "scoreboard_email_enabled": obj.scoreboard_email_enabled,
                    "scoreboard_cadence": obj.scoreboard_cadence,
                    "scoreboard_send_hour_et": obj.scoreboard_send_hour_et,
                    "has_db_lead_intake_token": obj.has_db_lead_intake_token,
                },
            )
        invalidate_crm_cache()
        messages.success(request, "Saved CRM operational, TLC API, and Leasing Lead settings.")
    else:
        messages.error(request, "Invalid CRM settings input.")
    return redirect("crm_settings:crm_settings")


@crm_settings_admin_required
@require_POST
def crm_dropdown_create(request):
    category = (request.POST.get("category") or "").strip().upper()
    label = (request.POST.get("label") or "").strip()[:80]
    raw_order = (request.POST.get("sort_order") or "10").strip()
    sort_order = int(raw_order) if raw_order.isdigit() else 10

    valid_cats = {c[0] for c in CrmDropdownOption.Category.choices}
    if category not in valid_cats or not label:
        messages.error(request, "Category and option label are required.")
        return redirect("crm_settings:crm_settings")

    with transaction.atomic():
        opt, created = CrmDropdownOption.objects.get_or_create(
            category=category,
            label=label,
            defaults={"sort_order": sort_order, "is_active": True},
        )
        if not created:
            opt.sort_order = sort_order
            opt.is_active = True
            opt.save(update_fields=["sort_order", "is_active"])
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(opt.pk),
            action="CRM_DROPDOWN_OPTION_SAVED",
            diff_json={"category": category, "label": label, "sort_order": sort_order},
        )
    invalidate_crm_cache()
    messages.success(request, f"Saved option '{opt.label}' under {opt.get_category_display()}.")
    return redirect("crm_settings:crm_settings")


@crm_settings_admin_required
@require_POST
def crm_dropdown_update(request, pk: int):
    opt = get_object_or_404(CrmDropdownOption, pk=pk)
    new_label = (request.POST.get("label") or "").strip()[:80]
    raw_order = (request.POST.get("sort_order") or str(opt.sort_order)).strip()
    new_order = int(raw_order) if raw_order.isdigit() else opt.sort_order

    if not new_label:
        messages.error(request, "Option label cannot be empty.")
        return redirect("crm_settings:crm_settings")

    with transaction.atomic():
        old_label = opt.label
        opt.label = new_label
        opt.sort_order = new_order
        opt.save(update_fields=["label", "sort_order"])
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(opt.pk),
            action="CRM_DROPDOWN_OPTION_UPDATED",
            diff_json={
                "category": opt.category,
                "old_label": old_label,
                "new_label": new_label,
                "sort_order": new_order,
            },
        )
    invalidate_crm_cache()
    messages.success(request, f"Updated dropdown option '{opt.label}'.")
    return redirect("crm_settings:crm_settings")


@crm_settings_admin_required
@require_POST
def crm_dropdown_toggle(request, pk: int):
    with transaction.atomic():
        opt = get_object_or_404(CrmDropdownOption.objects.select_for_update(), pk=pk)
        opt.is_active = not opt.is_active
        opt.save(update_fields=["is_active"])
        AuditLog.objects.create(
            actor=request.user,
            module="crm",
            record_id=str(opt.pk),
            action="CRM_DROPDOWN_OPTION_TOGGLED",
            diff_json={"category": opt.category, "label": opt.label, "is_active": opt.is_active},
        )
    invalidate_crm_cache()
    messages.success(
        request,
        f"Option '{opt.label}' is now {'Active' if opt.is_active else 'Inactive'}.",
    )
    return redirect("crm_settings:crm_settings")
