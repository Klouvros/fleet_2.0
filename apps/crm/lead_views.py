"""
Views for QML Driver Leasing Leads, Setter Power Queue, Appointments Board,
Calendar Settings, and Bearer-Token Inbound Lead Intake Webhook.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import CACHE_NS_CRM, cached_call, invalidate_crm_cache
from apps.core.models import AuditLog, User as CoreUser
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime
from apps.crm.calendar_services import build_google_calendar_url
from apps.crm.lead_services import (
    book_lead_appointment,
    compute_lead_funnel_metrics,
    get_ordered_setter_queue_queryset,
    ingest_lead,
    record_lead_disposition,
    update_appointment_outcome,
    verify_lead_tlc_live,
)
from apps.crm.models import (
    DEFAULT_QML_OFFICE_LOCATION,
    CrmAppointment,
    CrmLead,
    CrmLeadActivity,
    CrmSettings,
    SalesRepCalendarProfile,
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


def _build_pagination_context(queryset, request, *, per_page: int = 50) -> dict:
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
    status_filter = (request.GET.get("status") or "").strip().upper()
    source_filter = (request.GET.get("source") or "").strip().upper()
    priority_filter = (request.GET.get("priority") or "").strip().upper()
    assigned_filter = (request.GET.get("assigned_to") or "").strip()
    tlc_filter = (request.GET.get("tlc_verified") or "").strip().lower()
    query = (request.GET.get("q") or "").strip()

    qs = CrmLead.objects.select_related("assigned_to", "converted_contact")
    if status_filter:
        qs = qs.filter(status=status_filter)
    if source_filter:
        qs = qs.filter(source=source_filter)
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
    if query:
        qs = qs.filter(
            Q(full_name__icontains=query)
            | Q(phone__icontains=query)
            | Q(hack_license__icontains=query)
            | Q(email__icontains=query)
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

    pg = _build_pagination_context(qs, request, per_page=50)
    funnel = cached_call(CACHE_NS_CRM, "leads_funnel_v1", compute_lead_funnel_metrics, timeout=120)
    staff_users = list(
        User.objects.filter(is_active=True, user_type=CoreUser.UserType.STAFF)
        .only("id", "username", "first_name", "last_name")
        .order_by("username")
    )

    return render(
        request,
        "crm/leads_list.html",
        {
            "pg": pg,
            "leads": pg["items"],
            "funnel": funnel,
            "staff_users": staff_users,
            "status_choices": CrmLead.Status.choices,
            "source_choices": CrmLead.Source.choices,
            "priority_choices": CrmLead.Priority.choices,
            "lease_type_choices": CrmLead.PreferredLeaseType.choices,
            "filters": {
                "status": status_filter,
                "source": source_filter,
                "priority": priority_filter,
                "assigned_to": assigned_filter,
                "tlc_verified": tlc_filter,
                "q": query,
            },
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": user_is_crm_admin(request.user),
        },
    )


@crm_edit_required
@require_POST
def lead_create_manual(request):
    """Allow CRM managers to add a manual Walk-In / Referral / Phone lead directly."""
    res = ingest_lead(
        phone=request.POST.get("phone"),
        full_name=request.POST.get("full_name") or "",
        email=request.POST.get("email") or "",
        hack_license=request.POST.get("hack_license") or "",
        source=request.POST.get("source") or CrmLead.Source.WALK_IN,
        preferred_lease_type=request.POST.get("preferred_lease_type") or CrmLead.PreferredLeaseType.UNDECIDED,
        notes=request.POST.get("notes") or "",
        referred_by_driver_id=request.POST.get("referred_by_driver_id") or "",
        assigned_to=(
            User.objects.filter(pk=int(request.POST["assigned_to"]), is_active=True).first()
            if (request.POST.get("assigned_to") or "").isdigit()
            else None
        ),
        skip_active_drivers=False,
        actor=request.user,
    )
    if res["ok"]:
        verb = "Created" if res.get("created") else "Updated existing"
        messages.success(request, f"{verb} lead for {res['lead'].full_name or res['lead'].phone_display}.")
    else:
        messages.error(request, res.get("reason") or "Could not create lead.")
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


@crm_lead_queue_access_required
@require_GET
def lead_queue(request):
    is_manager = bool(getattr(request, "is_crm_manager", False))
    setter_filter = (request.GET.get("setter") or "").strip()
    setter_id = int(setter_filter) if (is_manager and setter_filter.isdigit()) else None

    qs = get_ordered_setter_queue_queryset(
        request.user,
        is_crm_manager=is_manager,
        setter_id=setter_id,
    )
    pg = _build_pagination_context(qs, request, per_page=50)

    # Single query fetching active staff with optional sales_rep profile (serves both Sales Rep & Setter dropdowns)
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

    return render(
        request,
        "crm/lead_queue.html",
        {
            "pg": pg,
            "leads": pg["items"],
            "sales_reps": sales_reps,
            "setter_options": staff_with_profiles if is_manager else [],
            "selected_setter": setter_filter,
            "is_crm_manager": is_manager,
            "can_edit": bool(getattr(request, "can_edit_module", False)),
            "lease_type_choices": [
                (val, lbl)
                for val, lbl in CrmLead.PreferredLeaseType.choices
                if val != CrmLead.PreferredLeaseType.UNDECIDED
            ],
            "default_location": DEFAULT_QML_OFFICE_LOCATION,
            "default_appt_dt_local": default_appt_dt.strftime("%Y-%m-%dT%H:%M"),
        },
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
    return redirect("crm:lead_queue")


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
        messages.success(
            request,
            f"Logged '{outcome.replace('_', ' ').title()}' for {updated.full_name or updated.phone_display}.",
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("crm:lead_queue")


@crm_lead_queue_edit_required
@require_POST
def lead_queue_book_appointment(request, pk: int):
    lead, denied = _get_setter_scoped_lead_or_403(request, pk)
    if denied is not None:
        return denied

    sales_rep_id = (request.POST.get("sales_rep_id") or "").strip()
    sales_rep = (
        User.objects.filter(pk=int(sales_rep_id), is_active=True).first()
        if sales_rep_id.isdigit()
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
            scheduled_at=scheduled_at,
            hack_license=request.POST.get("hack_license") or "",
            preferred_lease_type=request.POST.get("preferred_lease_type") or "",
            full_name=request.POST.get("full_name") or "",
            duration_minutes=duration_minutes,
            location=request.POST.get("location") or DEFAULT_QML_OFFICE_LOCATION,
            notes=request.POST.get("notes") or "",
        )
        sms_note = "Confirmation SMS queued." if notif.get("confirmation_sms_queued") else "SMS not queued."
        cal_ok = notif.get("calendar", {}).get("email_sent")
        cal_note = "Sales Rep invite sent." if cal_ok else "Sales Rep email pending/unconfigured."
        messages.success(
            request,
            f"Appointment booked for {format_est_datetime(appt.scheduled_at)}. {cal_note} {sms_note}",
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("crm:lead_queue")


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

    qs = CrmAppointment.objects.select_related("lead", "sales_rep", "booked_by")
    if tab == "today":
        qs = qs.filter(scheduled_at__gte=today_start, scheduled_at__lt=tomorrow_start).order_by("scheduled_at", "id")
    elif tab == "upcoming":
        qs = qs.filter(scheduled_at__gte=tomorrow_start).order_by("scheduled_at", "id")
    else:
        qs = qs.filter(scheduled_at__lt=today_start).order_by("-scheduled_at", "-id")

    pg = _build_pagination_context(qs, request, per_page=50)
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
            "can_edit": user_can_edit_crm(request.user),
            "is_admin": user_is_crm_admin(request.user),
        },
    )


@crm_edit_required
@require_POST
def appointment_update_status(request, pk: int):
    appt = get_object_or_404(CrmAppointment.objects.select_related("lead"), pk=pk)
    action = (request.POST.get("action") or "").strip().upper()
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
        prof.google_sync_enabled = request.POST.get("google_sync_enabled") in ("1", "true", "on", "yes")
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
