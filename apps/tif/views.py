import csv
import json
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_ops_dashboard_cache, invalidate_tif_cache
from apps.core.models import AuditLog
from apps.core.modules import has_module_access
from apps.core.pagination import paginate_items
from apps.core.sorting import apply_table_sort
from apps.core.permissions import (
    require_module_access,
    require_tif_settings_access,
)
from apps.core.security import log_sensitive_access
from apps.core.time_utils import eastern_today
from apps.tif.forms import (
    TifEnrollmentForm,
    TifQuarterUpdateForm,
    TifSettingsForm,
    TifSinglePaymentForm,
)
from apps.tif.importer import import_tif_workbook
from apps.tif.models import (
    TifEnrollment,
    TifPayment,
    TifQuarterRecord,
    TifSettings,
)
from apps.tif.permissions import (
    tif_admin_required,
    tif_write_required,
    user_can_write_tif,
    user_is_tif_admin,
)
from apps.tif.services import (
    close_prior_enrollments_for_rehack,
    commit_ach_payments,
    compute_tif_forecast,
    date_to_quarter,
    generate_enrollment_quarters,
    parse_ach_payment_rows,
    parse_quarter_code,
    quarter_date_bounds,
    safe_sync_tif_enrollments_from_bekmans,
    sanitize_csv_cell,
    send_tif_application_email,
    set_owner_direct_override,
    sync_tif_enrollments_from_bekmans,
    sync_tif_trips,
)

VALID_TIF_TABS = ("tracker", "trips", "payments", "forecast")


def _parse_int_param(raw, default: int, *, min_val: int = 2018, max_val: int = 2050) -> int:
    try:
        val = int(str(raw or "").strip())
        if min_val <= val <= max_val:
            return val
    except ValueError:
        pass
    return default


def _parse_decimal_param(raw) -> Decimal | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _build_tracker_rows(year: int, *, q_search: str = "", status_filter: str = "", pill: str = "") -> list[dict]:
    qs = TifEnrollment.objects.prefetch_related("quarters").select_related("hack_up").all()
    if q_search:
        qs = qs.filter(
            Q(medallion_no__icontains=q_search)
            | Q(vin__icontains=q_search)
            | Q(vehicle_model__icontains=q_search)
            | Q(notes__icontains=q_search)
        )
    if status_filter:
        qs = qs.filter(status=status_filter)

    rows: list[dict] = []
    for enr in qs:
        all_quarters = list(enr.quarters.all())
        by_q = {qrec.quarter: qrec for qrec in all_quarters if qrec.year == year}
        qtrs_used = sum(
            1
            for qrec in all_quarters
            if qrec.status
            in (
                TifQuarterRecord.Status.PAID,
                TifQuarterRecord.Status.SHORT_TRIPS,
                TifQuarterRecord.Status.MISSING_PAYMENT,
                TifQuarterRecord.Status.PENDING_PAYOUT,
            )
        )
        year_q_list = [by_q.get(1), by_q.get(2), by_q.get(3), by_q.get(4)]

        is_owner_direct = enr.is_owner_direct_override or enr.status == TifEnrollment.Status.OWNER_DIRECT
        # Default Tracker view hides OWNER_DIRECT and REMOVED unless explicitly filtered or searched
        if pill == "all" and not status_filter and not q_search:
            if is_owner_direct or enr.status == TifEnrollment.Status.REMOVED:
                continue

        if pill == "needs_hack_up_date":
            if enr.initial_hack_up_date is not None or not enr.is_eligible_for_ops:
                continue
        if pill == "pending_apps" and (enr.status != TifEnrollment.Status.PENDING_APP or is_owner_direct):
            continue
        if pill == "hack_up_due" and enr.hack_up_balance_due <= Decimal("0.00"):
            continue
        if pill == "missing_payment":
            if is_owner_direct or not any(q and q.status == TifQuarterRecord.Status.MISSING_PAYMENT for q in all_quarters):
                continue
        if pill == "short_trips":
            if is_owner_direct or not any(q and q.status == TifQuarterRecord.Status.SHORT_TRIPS for q in all_quarters):
                continue
        if pill == "owner_direct" and not is_owner_direct:
            continue
        if pill == "removed" and enr.status != TifEnrollment.Status.REMOVED:
            continue
        if pill == "expired" and enr.status != TifEnrollment.Status.EXPIRED:
            continue

        rows.append(
            {
                "enrollment": enr,
                "q1": year_q_list[0],
                "q2": year_q_list[1],
                "q3": year_q_list[2],
                "q4": year_q_list[3],
                "qtrs_used": qtrs_used,
            }
        )
    return rows


def _build_trips_pace_context(year: int, quarter: int, today_ny: date, cfg: TifSettings) -> dict:
    q_start, q_end = quarter_date_bounds(year, quarter)
    total_days = (q_end - q_start).days + 1
    if today_ny < q_start:
        days_elapsed = 0
        days_remaining = total_days
    elif today_ny > q_end:
        days_elapsed = total_days
        days_remaining = 0
    else:
        days_elapsed = (today_ny - q_start).days + 1
        days_remaining = max(0, (q_end - today_ny).days)

    quarter_pct = min(100, int((days_elapsed / total_days) * 100)) if total_days > 0 else 0
    threshold = int(cfg.trip_threshold or 750)

    qrecs = list(
        TifQuarterRecord.objects.select_related("enrollment")
        .filter(
            year=year,
            quarter=quarter,
            enrollment__is_owner_direct_override=False,
            enrollment__status__in=[
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            ],
        )
        .order_by("enrollment__medallion_no")
    )

    pace_rows: list[dict] = []
    qualified_count = 0
    on_pace_count = 0
    at_risk_count = 0
    at_risk_revenue = Decimal("0.00")

    for qrec in qrecs:
        enr = qrec.enrollment
        trips = qrec.effective_trips
        trips_needed = max(0, threshold - trips)
        pct = min(100, int((trips / threshold) * 100)) if threshold > 0 else 100

        if days_elapsed > 0:
            projected = int(round((trips / days_elapsed) * total_days))
        else:
            projected = 0

        if trips >= threshold:
            pace_status = "QUALIFIED"
            pace_label = "Qualified (750+)"
            pace_sort = 2
            qualified_count += 1
        elif days_elapsed == 0:
            pace_status = "NOT_STARTED"
            pace_label = "Quarter Upcoming"
            pace_sort = 1
        elif days_remaining == 0 or projected < threshold:
            pace_status = "AT_RISK"
            pace_label = "At Risk (<750)" if days_remaining > 0 else "Short (<750)"
            pace_sort = 0
            at_risk_count += 1
            at_risk_revenue += Decimal(enr.expected_quarterly_rate or Decimal("0.00"))
        else:
            pace_status = "ON_PACE"
            pace_label = "On Pace"
            pace_sort = 1
            on_pace_count += 1

        pace_rows.append(
            {
                "qrec": qrec,
                "enrollment": enr,
                "trips": trips,
                "threshold": threshold,
                "pct": pct,
                "projected": projected,
                "trips_needed": trips_needed,
                "pace_status": pace_status,
                "pace_label": pace_label,
                "pace_sort": pace_sort,
            }
        )

    pace_rows.sort(key=lambda r: (r["pace_sort"], r["trips"], r["enrollment"].medallion_no))
    return {
        "trip_year": year,
        "trip_quarter": quarter,
        "trip_quarter_code": f"{year}Q{quarter}",
        "q_start": q_start,
        "q_end": q_end,
        "total_days": total_days,
        "days_elapsed": days_elapsed,
        "days_remaining": days_remaining,
        "quarter_pct": quarter_pct,
        "threshold": threshold,
        "pace_rows": pace_rows,
        "qualified_count": qualified_count,
        "on_pace_count": on_pace_count,
        "at_risk_count": at_risk_count,
        "at_risk_revenue": at_risk_revenue,
    }


def _payments_tab_context(request) -> dict:
    q_search = (request.GET.get("q") or "").strip()
    pay_type = (request.GET.get("payment_type") or "").strip().upper()
    qs = TifPayment.objects.select_related("enrollment", "quarter_record", "recorded_by").all()
    if q_search:
        qs = qs.filter(
            Q(medallion_no__icontains=q_search)
            | Q(bank_reference__icontains=q_search)
            | Q(notes__icontains=q_search)
        )
    if pay_type in (TifPayment.PaymentType.HACK_UP, TifPayment.PaymentType.OPERATIONAL):
        qs = qs.filter(payment_type=pay_type)
    else:
        pay_type = ""

    qs, pay_sort_state = apply_table_sort(
        qs,
        request,
        {
            "date": "payment_date",
            "medallion": "medallion_no",
            "type": "payment_type",
            "quarter": ("year", "quarter"),
            "amount": "amount",
            "ref": "bank_reference",
            "recorded_by": "recorded_by__username",
        },
    )
    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    today_ny = eastern_today()
    cur_yr, cur_q = date_to_quarter(today_ny)
    return {
        "payments_page": page_obj,
        "sort_state": pay_sort_state,
        "pay_search": q_search,
        "pay_type": pay_type,
        "pay_type_choices": TifPayment.PaymentType.choices,
        "default_pay_date": today_ny.isoformat(),
        "default_pay_year": cur_yr,
        "default_pay_quarter": cur_q,
    }


@require_module_access("tif")
@require_GET
def dashboard(request):
    """Main TIF Payments dashboard with Tracker, 750-Trip Pace, Bank ACH Payments, and Forecast tabs."""
    tab = (request.GET.get("tab") or "tracker").strip().lower()
    if tab not in VALID_TIF_TABS:
        tab = "tracker"

    cfg = TifSettings.get_solo()
    today_ny = eastern_today()
    cur_year, cur_quarter = date_to_quarter(today_ny)
    selected_year = _parse_int_param(request.GET.get("year"), cur_year)
    can_write = user_can_write_tif(request.user)
    is_admin = user_is_tif_admin(request.user)

    year_choices = sorted(
        set(
            list(range(cur_year - 2, cur_year + 3))
            + list(TifQuarterRecord.objects.values_list("year", flat=True).distinct())
        )
    )

    context = {
        "active_tab": tab,
        "config": cfg,
        "can_write": can_write,
        "is_admin": is_admin,
        "selected_year": selected_year,
        "year_choices": year_choices,
        "today_ny": today_ny,
    }

    if tab == "tracker":
        q_search = (request.GET.get("q") or "").strip()
        status_filter = (request.GET.get("status") or "").strip().upper()
        if status_filter not in {c[0] for c in TifEnrollment.Status.choices}:
            status_filter = ""
        pill = (request.GET.get("pill") or "all").strip().lower()

        rows = _build_tracker_rows(
            selected_year,
            q_search=q_search,
            status_filter=status_filter,
            pill=pill,
        )
        pending_apps_count = TifEnrollment.objects.filter(
            is_owner_direct_override=False,
            status=TifEnrollment.Status.PENDING_APP,
        ).count()
        owner_direct_count = TifEnrollment.objects.filter(
            Q(is_owner_direct_override=True) | Q(status=TifEnrollment.Status.OWNER_DIRECT)
        ).count()
        eligible_enrs = list(
            TifEnrollment.objects.filter(
                is_owner_direct_override=False,
                status__in=[
                    TifEnrollment.Status.PENDING_APP,
                    TifEnrollment.Status.APP_SENT,
                    TifEnrollment.Status.ACTIVE,
                ],
            )
        )
        hack_ups_due_list = [e for e in eligible_enrs if e.hack_up_balance_due > Decimal("0.00")]
        hack_ups_due_count = len(hack_ups_due_list)
        hack_ups_due_amount = sum(
            (e.hack_up_balance_due for e in hack_ups_due_list),
            Decimal("0.00"),
        )
        missing_payment_count = TifQuarterRecord.objects.filter(
            status=TifQuarterRecord.Status.MISSING_PAYMENT,
            enrollment__is_owner_direct_override=False,
            enrollment__status__in=[
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            ],
        ).count()
        forecast_summary = compute_tif_forecast(year=selected_year)

        export_params = {"year": selected_year}
        if q_search:
            export_params["q"] = q_search
        if status_filter:
            export_params["status"] = status_filter
        if pill and pill != "all":
            export_params["pill"] = pill

        rows, sort_state = apply_table_sort(
            rows,
            request,
            {
                "medallion": "enrollment.medallion_no",
                "status": "enrollment.status",
                "hack_up_date": "enrollment.initial_hack_up_date",
                "app_sent": "enrollment.application_sent_date",
                "hack_up_paid": "enrollment.hack_up_paid_amount",
                "qtrs_used": "qtrs_used",
            },
        )
        tracker_pg = paginate_items(rows, request, per_page=50)

        context.update(
            {
                "tracker_rows": tracker_pg["items"],
                "tracker_pg": tracker_pg,
                "sort_state": sort_state,
                "q_search": q_search,
                "status_filter": status_filter,
                "active_pill": pill,
                "status_choices": TifEnrollment.Status.choices,
                "owner_direct_count": owner_direct_count,
                "kpi_pending_apps": pending_apps_count,
                "kpi_hack_ups_due_count": hack_ups_due_count,
                "kpi_hack_ups_due_amount": hack_ups_due_amount,
                "kpi_missing_payments": missing_payment_count,
                "kpi_annual_forecast": forecast_summary["total_tif_income_estimate"],
                "tracker_export_url": f"{reverse('tif:export_tracker')}?{urlencode(export_params)}",
            }
        )
    elif tab == "trips":
        q_code = (request.GET.get("quarter") or "").strip()
        if q_code:
            try:
                t_year, t_qtr = parse_quarter_code(q_code)
            except ValueError:
                t_year, t_qtr = cur_year, cur_quarter
        else:
            t_year = _parse_int_param(request.GET.get("year"), cur_year)
            t_qtr = _parse_int_param(request.GET.get("qtr"), cur_quarter, min_val=1, max_val=4)

        quarter_options = []
        for yr in range(cur_year - 1, cur_year + 2):
            for q in (1, 2, 3, 4):
                quarter_options.append((f"{yr}Q{q}", f"Q{q} {yr}"))

        context["quarter_options"] = quarter_options
        trips_ctx = _build_trips_pace_context(t_year, t_qtr, today_ny, cfg)
        trips_ctx["pace_rows"], trips_sort_state = apply_table_sort(
            trips_ctx["pace_rows"],
            request,
            {
                "medallion": "enrollment.medallion_no",
                "model": "enrollment.vehicle_model",
                "rate": "enrollment.expected_quarterly_rate",
                "trips": "trips",
                "projected": "projected",
                "needed": "trips_needed",
                "pace": "pace_sort",
            },
        )
        trips_ctx["sort_state"] = trips_sort_state
        context.update(trips_ctx)
    elif tab == "payments":
        context.update(_payments_tab_context(request))
    elif tab == "forecast":
        miss_override = _parse_decimal_param(request.GET.get("miss_rate_pct"))
        growth_override = _parse_decimal_param(request.GET.get("growth_rate_pct"))
        ret_override = _parse_decimal_param(request.GET.get("retirement_years"))
        scope_override = (request.GET.get("fleet_scope") or "").strip().upper() or None

        forecast = compute_tif_forecast(
            year=selected_year,
            miss_rate_pct=miss_override,
            growth_rate_pct=growth_override,
            retirement_years=ret_override,
            fleet_scope=scope_override,
        )
        context["forecast"] = forecast
        context["scope_choices"] = TifSettings.ForecastScope.choices
        context["can_access_csuite"] = has_module_access(request.user, "csuite")

    return render(request, "tif/dashboard.html", context)


@require_module_access("tif")
@tif_write_required
def enrollment_create(request):
    """Manually add a WAV TIF enrollment and generate its 16 quarterly slots."""
    cfg = TifSettings.get_solo()
    is_admin = user_is_tif_admin(request.user)
    if request.method == "POST":
        form = TifEnrollmentForm(request.POST)
        if form.is_valid():
            if not is_admin and form.cleaned_data.get("status") == TifEnrollment.Status.OWNER_DIRECT:
                return render(request, "403.html", status=403)
            with transaction.atomic():
                enr = form.save(commit=False)
                if enr.status == TifEnrollment.Status.OWNER_DIRECT:
                    enr.is_owner_direct_override = True
                    enr.owner_direct_reason = "Owner receives TIF directly"
                    enr.owner_direct_set_by = request.user
                enr.created_by = request.user
                enr.updated_by = request.user
                if request.POST.get("close_prior") == "on" and enr.medallion_no:
                    close_prior_enrollments_for_rehack(
                        enr.medallion_no,
                        enr.initial_hack_up_date or eastern_today(),
                        actor=request.user,
                    )
                enr.save()
                generate_enrollment_quarters(enr)
                AuditLog.objects.create(
                    actor=request.user,
                    module="tif",
                    record_id=str(enr.pk),
                    action="TIF_ENROLLMENT_CREATED",
                    diff_json={
                        "medallion_no": enr.medallion_no,
                        "status": enr.status,
                        "vehicle_model": enr.vehicle_model,
                    },
                )
            messages.success(request, f"Created TIF enrollment for medallion {enr.medallion_no}.")
            return redirect("tif:enrollment_detail", pk=enr.pk)
    else:
        form = TifEnrollmentForm(
            initial={
                "status": TifEnrollment.Status.PENDING_APP,
                "initial_hack_up_date": eastern_today(),
                "expected_hack_up_amount": cfg.default_hack_up_amount,
                "expected_quarterly_rate": cfg.default_quarterly_rate,
                "max_quarters": 16,
            }
        )
    return render(
        request,
        "tif/enrollment_form.html",
        {
            "form": form,
            "is_admin": is_admin,
        },
    )


@require_module_access("tif")
def enrollment_detail(request, pk: int):
    """Full 16-quarter timeline, edit form, linked HackUp, and payment history for one TIF enrollment."""
    enr = get_object_or_404(TifEnrollment.objects.select_related("hack_up", "owner_direct_set_by"), pk=pk)
    can_write = user_can_write_tif(request.user)
    is_admin = user_is_tif_admin(request.user)

    if request.method == "POST":
        if not can_write:
            return render(request, "403.html", status=403)
        old_status = enr.status
        was_owner_direct = enr.is_owner_direct_override or old_status == TifEnrollment.Status.OWNER_DIRECT
        form = TifEnrollmentForm(request.POST, instance=enr)
        if form.is_valid():
            new_status = form.cleaned_data.get("status")
            # Block non-Admins from switching status to/from OWNER_DIRECT
            if not is_admin and (
                (not was_owner_direct and new_status == TifEnrollment.Status.OWNER_DIRECT)
                or (was_owner_direct and new_status != TifEnrollment.Status.OWNER_DIRECT)
            ):
                return render(request, "403.html", status=403)
            with transaction.atomic():
                updated = form.save(commit=False)
                updated.updated_by = request.user
                updated.save()
                generate_enrollment_quarters(updated)
                AuditLog.objects.create(
                    actor=request.user,
                    module="tif",
                    record_id=str(updated.pk),
                    action="TIF_ENROLLMENT_UPDATED",
                    diff_json={
                        "medallion_no": updated.medallion_no,
                        "status": {"old": old_status, "new": updated.status},
                        "expected_quarterly_rate": str(updated.expected_quarterly_rate),
                    },
                )
            messages.success(request, f"Saved changes for medallion {updated.medallion_no}.")
            return redirect("tif:enrollment_detail", pk=updated.pk)
    else:
        form = TifEnrollmentForm(instance=enr)

    quarters = list(enr.quarters.order_by("quarter_number", "year", "quarter"))
    payments = list(enr.payments.select_related("recorded_by", "quarter_record").all())
    cfg = TifSettings.get_solo()

    return render(
        request,
        "tif/enrollment_detail.html",
        {
            "enrollment": enr,
            "form": form,
            "quarters": quarters,
            "payments": payments,
            "quarter_status_choices": TifQuarterRecord.Status.choices,
            "can_write": can_write,
            "is_admin": is_admin,
            "threshold": cfg.trip_threshold,
        },
    )


@require_module_access("tif")
@tif_write_required
@require_POST
def sync_wavs_view(request):
    """Manually trigger Bekman's WAV enrollment auto-sync and flash summary."""
    res = sync_tif_enrollments_from_bekmans(actor=request.user)
    if res.get("skipped"):
        messages.warning(request, f"Bekman's WAV sync skipped: {res.get('reason')}")
    else:
        messages.success(
            request,
            f"Synced Bekman's WAVs: {res['active_count']} active, "
            f"{res['created_count']} new, {res['removed_count']} removed.",
        )
    return redirect(reverse("tif:dashboard") + "?tab=tracker")


@require_module_access("tif")
@tif_write_required
@require_POST
def confirm_hack_up_paid(request, pk: int):
    """1-click confirmation posting the remaining hack-up grant payout and promoting enrollment to ACTIVE."""
    enr = get_object_or_404(TifEnrollment, pk=pk)
    balance_due = enr.hack_up_balance_due
    next_url = request.POST.get("next") or (reverse("tif:dashboard") + "?tab=tracker")

    if balance_due <= Decimal("0.00"):
        messages.info(request, f"Medallion {enr.medallion_no} has no remaining hack-up balance due.")
        return redirect(next_url)

    today_ny = eastern_today()
    commit_ach_payments(
        [
            {
                "payment_date": today_ny,
                "medallion_no": enr.medallion_no,
                "amount": balance_due,
                "payment_type": TifPayment.PaymentType.HACK_UP,
                "enrollment_id": enr.pk,
                "notes": "Confirmed via 1-click Hack-Up Paid",
            }
        ],
        actor=request.user,
    )
    messages.success(
        request,
        f"Confirmed ${balance_due:,.2f} Hack-Up Grant paid for medallion {enr.medallion_no} (status: Active).",
    )
    return redirect(next_url)


@tif_admin_required
@require_POST
def toggle_owner_direct(request, pk: int):
    """Admin-only Owner Direct TIF Override toggle (403 for Operations & Read-Only)."""
    enr = get_object_or_404(TifEnrollment, pk=pk)
    raw_enabled = (request.POST.get("enabled") or "").strip().lower()
    if raw_enabled in ("1", "true", "on", "yes"):
        target = True
    elif raw_enabled in ("0", "false", "off", "no"):
        target = False
    else:
        target = not (enr.is_owner_direct_override or enr.status == TifEnrollment.Status.OWNER_DIRECT)

    reason = (request.POST.get("reason") or "").strip()
    set_owner_direct_override(enr, target, reason=reason, actor=request.user)

    if target:
        messages.success(
            request,
            f"Enabled Owner Direct TIF override for medallion {enr.medallion_no} (excluded from tracking, Curb trips & forecasts).",
        )
    else:
        messages.success(
            request,
            f"Cleared Owner Direct TIF override for medallion {enr.medallion_no} (restored status: {enr.get_status_display()}).",
        )
    next_url = request.POST.get("next") or reverse("tif:enrollment_detail", args=[enr.pk])
    return redirect(next_url)


def _staged_workbook_dir() -> Path:
    d = Path(settings.MEDIA_ROOT) / "tmp_tif_imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


@tif_admin_required
def import_workbook_view(request):
    """Admin-only 2-step TIF Payments.xlsx preloader (Step 1: Dry-Run Preview, Step 2: Confirm & Commit)."""
    preview_data = None
    staged_token = ""
    staged_filename = ""

    if request.method == "POST":
        step = (request.POST.get("step") or "preview").strip().lower()

        if step == "commit":
            token = (request.POST.get("staged_token") or "").strip()
            session_token = request.session.get("tif_import_staged_token", "")
            if not token or token != session_token:
                messages.error(request, "Upload preview expired or invalid. Please upload the workbook again.")
                return redirect("tif:import_workbook")
            staged_path = _staged_workbook_dir() / f"{token}.xlsx"
            if not staged_path.is_file():
                messages.error(request, "Staged workbook file not found. Please upload again.")
                return redirect("tif:import_workbook")
            try:
                res = import_tif_workbook(str(staged_path), dry_run=False, actor=request.user)
            except Exception as exc:  # noqa: BLE001
                messages.error(request, f"Workbook import failed: {exc}")
                return redirect("tif:import_workbook")
            finally:
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError:
                    pass
                request.session.pop("tif_import_staged_token", None)
                request.session.pop("tif_import_staged_filename", None)

            c = res["counts"]
            messages.success(
                request,
                f"Imported TIF workbook: {c['total_medallions']} medallions "
                f"({res['created_enrollments']} created, {res['updated_enrollments']} merged, "
                f"{c['owner_direct']} Owner Direct, {c['removed']} Removed, {c['expired']} Expired, "
                f"{res['created_payments']} new payment record(s)).",
            )
            return redirect(reverse("tif:dashboard") + "?tab=tracker")

        # Step 1: Preview uploaded .xlsx
        uploaded = request.FILES.get("workbook_file")
        if uploaded is None:
            messages.error(request, "Choose a .xlsx workbook file to preview.")
            return redirect("tif:import_workbook")
        if not uploaded.name.lower().endswith(".xlsx"):
            messages.error(request, "Only .xlsx Excel workbooks are supported.")
            return redirect("tif:import_workbook")

        token = uuid.uuid4().hex
        staged_path = _staged_workbook_dir() / f"{token}.xlsx"
        with staged_path.open("wb") as fh:
            for chunk in uploaded.chunks():
                fh.write(chunk)

        try:
            preview_data = import_tif_workbook(str(staged_path), dry_run=True, actor=request.user)
        except Exception as exc:  # noqa: BLE001
            staged_path.unlink(missing_ok=True)
            messages.error(request, f"Could not parse workbook: {exc}")
            return redirect("tif:import_workbook")

        request.session["tif_import_staged_token"] = token
        request.session["tif_import_staged_filename"] = uploaded.name[:150]
        staged_token = token
        staged_filename = uploaded.name[:150]

    return render(
        request,
        "tif/import_workbook.html",
        {
            "preview": preview_data,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
        },
    )


@require_module_access("tif")
@tif_write_required
@require_POST
def mark_app_sent(request, pk: int):
    """1-click Mark Application Sent (supports HTMX inline cell swap or redirect)."""
    enr = get_object_or_404(TifEnrollment, pk=pk)
    today_ny = eastern_today()
    old_status = enr.status

    with transaction.atomic():
        if enr.status == TifEnrollment.Status.PENDING_APP:
            enr.status = TifEnrollment.Status.APP_SENT
        enr.application_sent_date = enr.application_sent_date or today_ny
        enr.updated_by = request.user
        enr.save(update_fields=["status", "application_sent_date", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="tif",
            record_id=str(enr.pk),
            action="TIF_APPLICATION_MARKED_SENT",
            diff_json={
                "medallion_no": enr.medallion_no,
                "status": {"old": old_status, "new": enr.status},
                "application_sent_date": enr.application_sent_date.isoformat(),
            },
        )

    if request.headers.get("HX-Request") == "true":
        return render(
            request,
            "tif/_app_status_cell.html",
            {"enrollment": enr, "can_write": True},
        )
    messages.success(request, f"Marked TLC TIF application sent for medallion {enr.medallion_no}.")
    next_url = request.POST.get("next") or (reverse("tif:dashboard") + "?tab=tracker")
    return redirect(next_url)


@require_module_access("tif")
@tif_write_required
@require_POST
def resend_app_email(request, pk: int):
    enr = get_object_or_404(TifEnrollment, pk=pk)
    res = send_tif_application_email(enr, actor=request.user, force=True)
    if res["sent"]:
        messages.success(request, f"Sent TLC TIF application alert email for medallion {enr.medallion_no}.")
    else:
        messages.error(request, f"Could not send email: {res['error']}")
    return redirect("tif:enrollment_detail", pk=enr.pk)


@require_module_access("tif")
@tif_write_required
@require_POST
def mark_enrollment_removed(request, pk: int):
    enr = get_object_or_404(TifEnrollment, pk=pk)
    removed_dt = eastern_today()
    raw_dt = (request.POST.get("removed_date") or "").strip()
    if raw_dt:
        try:
            removed_dt = date.fromisoformat(raw_dt)
        except ValueError:
            pass

    with transaction.atomic():
        old_status = enr.status
        enr.status = TifEnrollment.Status.REMOVED
        enr.removed_date = removed_dt
        enr.updated_by = request.user
        enr.save(update_fields=["status", "removed_date", "updated_by", "updated_at"])

        rem_yr, rem_q = date_to_quarter(removed_dt)
        for qrec in enr.quarters.exclude(status=TifQuarterRecord.Status.PAID):
            if (qrec.year, qrec.quarter) > (rem_yr, rem_q) or qrec.status == TifQuarterRecord.Status.UPCOMING:
                qrec.status = TifQuarterRecord.Status.NOT_EXPECTED
                qrec.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="tif",
            record_id=str(enr.pk),
            action="TIF_ENROLLMENT_MARKED_REMOVED",
            diff_json={
                "medallion_no": enr.medallion_no,
                "status": {"old": old_status, "new": enr.status},
                "removed_date": removed_dt.isoformat(),
            },
        )
    messages.success(request, f"Marked medallion {enr.medallion_no} as Removed / Replaced.")
    return redirect("tif:enrollment_detail", pk=enr.pk)


@tif_admin_required
@require_POST
def enrollment_delete(request, pk: int):
    enr = get_object_or_404(TifEnrollment, pk=pk)
    med = enr.medallion_no
    enr_id = str(enr.pk)
    with transaction.atomic():
        AuditLog.objects.create(
            actor=request.user,
            module="tif",
            record_id=enr_id,
            action="TIF_ENROLLMENT_DELETED",
            diff_json={"medallion_no": med, "status": enr.status},
        )
        enr.delete()
    messages.success(request, f"Deleted TIF enrollment for medallion {med}.")
    return redirect(reverse("tif:dashboard") + "?tab=tracker")


@require_module_access("tif")
@tif_write_required
@require_POST
def quarter_update(request, q_pk: int):
    """Update one quarterly slot's status, notes, paid info, or (Admin-only) trip_count_override."""
    qrec = get_object_or_404(TifQuarterRecord.objects.select_related("enrollment"), pk=q_pk)
    form = TifQuarterUpdateForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect("tif:enrollment_detail", pk=qrec.enrollment_id)

    is_admin = user_is_tif_admin(request.user)
    data = form.cleaned_data
    old_status = qrec.status
    old_override = qrec.trip_count_override

    with transaction.atomic():
        qrec.status = data["status"]
        if data.get("paid_amount") is not None:
            qrec.paid_amount = data["paid_amount"]
        qrec.paid_date = data.get("paid_date")
        qrec.notes = (data.get("notes") or "").strip()[:200]
        if is_admin and "trip_count_override" in request.POST:
            raw_ov = (request.POST.get("trip_count_override") or "").strip()
            qrec.trip_count_override = data["trip_count_override"] if raw_ov != "" else None
        qrec.save()

        AuditLog.objects.create(
            actor=request.user,
            module="tif",
            record_id=str(qrec.pk),
            action="TIF_QUARTER_UPDATED",
            diff_json={
                "medallion_no": qrec.enrollment.medallion_no,
                "quarter": qrec.quarter_label,
                "status": {"old": old_status, "new": qrec.status},
                "trip_count_override": {"old": old_override, "new": qrec.trip_count_override},
            },
        )

    messages.success(request, f"Updated {qrec.enrollment.medallion_no} {qrec.quarter_label}.")
    return redirect("tif:enrollment_detail", pk=qrec.enrollment_id)


@require_module_access("tif")
@tif_write_required
@require_POST
def sync_trips_view(request):
    """Sync Curb GET_TRIPS_LOG11 trips for the selected quarter (whole fleet or single medallion)."""
    today_ny = eastern_today()
    cur_yr, cur_q = date_to_quarter(today_ny)
    q_code = (request.POST.get("quarter") or f"{cur_yr}Q{cur_q}").strip()
    try:
        yr, q = parse_quarter_code(q_code)
    except ValueError:
        yr, q = cur_yr, cur_q

    q_start, q_end = quarter_date_bounds(yr, q)
    date_to = min(q_end, today_ny)
    med = (request.POST.get("medallion") or "").strip().upper()

    if date_to < q_start:
        messages.info(request, f"Quarter Q{q} {yr} has not started yet.")
        return redirect(f"{reverse('tif:dashboard')}?tab=trips&quarter={yr}Q{q}")

    res = sync_tif_trips(
        date_from=q_start,
        date_to=date_to,
        medallions=[med] if med else None,
        max_workers=1 if med else 4,
    )
    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Curb API is not configured.")
    else:
        err_cnt = len(res["errors"])
        scope_text = f"medallion {med}" if med else f"{res['medallions_checked']} WAV(s)"
        msg = f"Synced Curb trips for {scope_text} in Q{q} {yr} ({res['days_upserted']} day-records updated)."
        if err_cnt:
            msg += f" {err_cnt} error(s): {res['errors'][0]}"
            messages.warning(request, msg)
        else:
            messages.success(request, msg)

    return redirect(f"{reverse('tif:dashboard')}?tab=trips&quarter={yr}Q{q}")


@require_module_access("tif")
@tif_write_required
@require_POST
def payment_create_single(request):
    """Record one Bank ACH TIF payment cleanly."""
    form = TifSinglePaymentForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("tif:dashboard") + "?tab=payments")

    data = form.cleaned_data
    res = commit_ach_payments(
        [
            {
                "payment_date": data["payment_date"],
                "medallion_no": data["medallion_no"],
                "amount": data["amount"],
                "payment_type": data["payment_type"],
                "quarter_year": data.get("quarter_year"),
                "quarter_num": data.get("quarter_num"),
                "bank_reference": data.get("bank_reference") or "",
                "notes": data.get("notes") or "",
            }
        ],
        default_year=data.get("quarter_year"),
        default_quarter=data.get("quarter_num"),
        reconcile_quarter=False,
        actor=request.user,
    )
    messages.success(
        request,
        f"Posted ${res['total_amount']:,.2f} TIF payment for medallion {data['medallion_no']}.",
    )
    return redirect(reverse("tif:dashboard") + "?tab=payments")


@require_module_access("tif")
@tif_write_required
@require_POST
def payment_import_preview(request):
    """Parse uploaded CSV or pasted ACH rows and render the preview/confirm panel on ?tab=payments."""
    raw_text = (request.POST.get("raw_rows") or "").strip()
    uploaded_csv = request.FILES.get("csv_file")
    if uploaded_csv is not None:
        try:
            raw_text = uploaded_csv.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            messages.error(request, "Unable to decode uploaded CSV file as UTF-8.")
            return redirect(reverse("tif:dashboard") + "?tab=payments")

    parsed_rows = parse_ach_payment_rows(raw_text)
    if not parsed_rows:
        messages.error(request, "Paste at least one 'Date, Medallion, Amount' row or upload a CSV file.")
        return redirect(reverse("tif:dashboard") + "?tab=payments")

    today_ny = eastern_today()
    cur_yr, cur_q = date_to_quarter(today_ny)
    default_year = _parse_int_param(request.POST.get("default_year"), cur_yr)
    default_quarter = _parse_int_param(request.POST.get("default_quarter"), cur_q, min_val=1, max_val=4)
    bank_reference = (request.POST.get("bank_reference") or "").strip()[:120]
    reconcile_quarter = request.POST.get("reconcile_quarter") in ("on", "1", "true", "yes")

    serializable_rows = [
        {
            "payment_date": r["payment_date_str"],
            "medallion_no": r["medallion_no"],
            "amount": r["amount_str"],
            "payment_type": r["payment_type"],
            "enrollment_id": r["enrollment_id"],
            "bank_reference": r.get("bank_reference", ""),
            "error": r["error"],
            "is_duplicate": r["is_duplicate"],
        }
        for r in parsed_rows
        if not r["error"]
    ]

    cfg = TifSettings.get_solo()
    context = {
        "active_tab": "payments",
        "config": cfg,
        "can_write": True,
        "is_admin": user_is_tif_admin(request.user),
        "selected_year": cur_yr,
        "year_choices": list(range(cur_yr - 2, cur_yr + 3)),
        "today_ny": today_ny,
        "ach_preview_rows": parsed_rows,
        "ach_preview_json": json.dumps(serializable_rows),
        "ach_valid_count": len(serializable_rows),
        "ach_duplicate_count": sum(1 for r in parsed_rows if r["is_duplicate"]),
        "ach_unmatched_count": sum(1 for r in parsed_rows if not r["error"] and not r["is_matched"]),
        "ach_default_year": default_year,
        "ach_default_quarter": default_quarter,
        "ach_bank_reference": bank_reference,
        "ach_reconcile_quarter": reconcile_quarter,
    }
    context.update(_payments_tab_context(request))
    return render(request, "tif/dashboard.html", context)


@require_module_access("tif")
@tif_write_required
@require_POST
def payment_import_commit(request):
    """Commit previewed Bank ACH payment rows and optionally reconcile unpaid quarter medallions."""
    raw_json = (request.POST.get("rows_json") or "").strip()
    skip_duplicates = request.POST.get("skip_duplicates") in ("on", "1", "true", "yes")
    reconcile_quarter = request.POST.get("reconcile_quarter") in ("on", "1", "true", "yes")
    bank_reference = (request.POST.get("bank_reference") or "").strip()[:120]

    today_ny = eastern_today()
    cur_yr, cur_q = date_to_quarter(today_ny)
    default_year = _parse_int_param(request.POST.get("default_year"), cur_yr)
    default_quarter = _parse_int_param(request.POST.get("default_quarter"), cur_q, min_val=1, max_val=4)

    try:
        rows = json.loads(raw_json) if raw_json else []
    except json.JSONDecodeError:
        messages.error(request, "Invalid ACH preview payload.")
        return redirect(reverse("tif:dashboard") + "?tab=payments")

    if skip_duplicates:
        rows = [r for r in rows if not r.get("is_duplicate")]

    res = commit_ach_payments(
        rows,
        default_year=default_year,
        default_quarter=default_quarter,
        reconcile_quarter=reconcile_quarter,
        bank_reference=bank_reference,
        actor=request.user,
    )
    msg = (
        f"Posted {res['posted_count']} Bank ACH payment(s) totaling ${res['total_amount']:,.2f} "
        f"({res['hack_up_count']} Hack-Up, {res['operational_count']} Operational)."
    )
    if reconcile_quarter:
        msg += (
            f" Q{default_quarter} {default_year} reconciled: "
            f"{res['reconciled_short']} Short Trips, {res['reconciled_missing']} Missing Payment."
        )
    messages.success(request, msg)
    return redirect(reverse("tif:dashboard") + "?tab=payments")


@tif_admin_required
@require_POST
def payment_delete(request, pk: int):
    """Admin-only deletion of a TifPayment row, reversing amounts on linked enrollment/quarter cleanly."""
    payment = get_object_or_404(
        TifPayment.objects.select_related("enrollment", "quarter_record"),
        pk=pk,
    )
    med = payment.medallion_no
    amt = payment.amount
    pay_id = str(payment.pk)

    with transaction.atomic():
        if payment.payment_type == TifPayment.PaymentType.HACK_UP and payment.enrollment:
            enr = payment.enrollment
            enr.hack_up_paid_amount = max(Decimal("0.00"), enr.hack_up_paid_amount - amt)
            if enr.hack_up_paid_amount == Decimal("0.00"):
                enr.hack_up_paid_date = None
            enr.save(update_fields=["hack_up_paid_amount", "hack_up_paid_date", "updated_at"])
        elif payment.payment_type == TifPayment.PaymentType.OPERATIONAL and payment.quarter_record:
            qrec = payment.quarter_record
            qrec.paid_amount = max(Decimal("0.00"), qrec.paid_amount - amt)
            if qrec.paid_amount == Decimal("0.00"):
                qrec.paid_date = None
                qrec.status = TifQuarterRecord.Status.PENDING_PAYOUT
            qrec.save(update_fields=["paid_amount", "paid_date", "status", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="tif",
            record_id=pay_id,
            action="TIF_PAYMENT_DELETED",
            diff_json={
                "medallion_no": med,
                "amount": f"{amt:.2f}",
                "payment_type": payment.payment_type,
            },
        )
        payment.delete()

    messages.success(request, f"Deleted ${amt:,.2f} TIF payment for medallion {med}.")
    return redirect(reverse("tif:dashboard") + "?tab=payments")


@require_module_access("tif")
@tif_write_required
@require_POST
def forecast_save_defaults(request):
    """Save TIF-specific forecast defaults (miss rate & fleet scope); growth/retirement live in C-Suite."""
    cfg = TifSettings.get_solo()
    miss = _parse_decimal_param(request.POST.get("miss_rate_pct"))
    scope = (request.POST.get("fleet_scope") or "").strip().upper()
    year = _parse_int_param(request.POST.get("year"), eastern_today().year)

    if miss is None or not (Decimal("0") <= miss <= Decimal("100")):
        messages.error(request, "Operational miss rate must be between 0% and 100%.")
        return redirect(f"{reverse('tif:dashboard')}?tab=forecast&year={year}")
    if scope not in (TifSettings.ForecastScope.ALL_ACTIVE, TifSettings.ForecastScope.WAV_ONLY):
        scope = TifSettings.ForecastScope.ALL_ACTIVE

    cfg.operational_miss_rate_pct = miss
    cfg.forecast_fleet_scope = scope
    cfg.updated_by = request.user
    cfg.save(update_fields=["operational_miss_rate_pct", "forecast_fleet_scope", "updated_by", "updated_at"])

    AuditLog.objects.create(
        actor=request.user,
        module="tif",
        record_id="tif_settings",
        action="TIF_FORECAST_DEFAULTS_UPDATED",
        diff_json={
            "operational_miss_rate_pct": str(miss),
            "forecast_fleet_scope": scope,
        },
    )
    messages.success(
        request,
        "Saved TIF forecast defaults (Operational Miss Rate & Fleet Scope). "
        "Growth Rate & Retirement Years are managed in C-Suite Growth Model.",
    )
    return redirect(f"{reverse('tif:dashboard')}?tab=forecast&year={year}")


@require_module_access("tif")
@require_GET
def export_tracker_csv(request):
    today_ny = eastern_today()
    selected_year = _parse_int_param(request.GET.get("year"), today_ny.year)
    q_search = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip().upper()
    pill = (request.GET.get("pill") or "all").strip().lower()

    rows = _build_tracker_rows(
        selected_year,
        q_search=q_search,
        status_filter=status_filter,
        pill=pill,
    )

    filename = f"tif_tracker_{selected_year}_{today_ny.isoformat()}.csv"
    log_sensitive_access(
        request,
        module="tif",
        action="FINANCE_EXPORT",
        record_id="export_tracker_csv",
        extra={"year": selected_year, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Model",
            "VIN",
            "Status",
            "TLC Hack-Up Date",
            "Expiration Date",
            "App Sent Date",
            "Expected Hack-Up",
            "Hack-Up Paid",
            "Hack-Up Due",
            "Quarterly Rate",
            f"Q1 {selected_year}",
            f"Q2 {selected_year}",
            f"Q3 {selected_year}",
            f"Q4 {selected_year}",
            "Quarters Used",
            "Notes",
        ]
    )

    def _fmt_q(qrec) -> str:
        if qrec is None:
            return "—"
        if qrec.status == TifQuarterRecord.Status.PAID:
            return f"Paid ${qrec.paid_amount:.2f} ({qrec.effective_trips} trips)"
        return f"{qrec.get_status_display()} ({qrec.effective_trips} trips)"

    for r in rows:
        enr = r["enrollment"]
        writer.writerow(
            [
                sanitize_csv_cell(enr.medallion_no),
                sanitize_csv_cell(enr.vehicle_model),
                sanitize_csv_cell(enr.vin),
                sanitize_csv_cell(enr.get_status_display()),
                enr.initial_hack_up_date.isoformat() if enr.initial_hack_up_date else "",
                enr.expiration_date.isoformat() if enr.expiration_date else "",
                enr.application_sent_date.isoformat() if enr.application_sent_date else "",
                f"{enr.expected_hack_up_amount:.2f}",
                f"{enr.hack_up_paid_amount:.2f}",
                f"{enr.hack_up_balance_due:.2f}",
                f"{enr.expected_quarterly_rate:.2f}",
                sanitize_csv_cell(_fmt_q(r["q1"])),
                sanitize_csv_cell(_fmt_q(r["q2"])),
                sanitize_csv_cell(_fmt_q(r["q3"])),
                sanitize_csv_cell(_fmt_q(r["q4"])),
                f"{r['qtrs_used']}/{enr.max_quarters}",
                sanitize_csv_cell(enr.notes),
            ]
        )
    return response


@require_module_access("tif")
@require_GET
def export_payments_csv(request):
    today_ny = eastern_today()
    q_search = (request.GET.get("q") or "").strip()
    pay_type = (request.GET.get("payment_type") or "").strip().upper()
    qs = TifPayment.objects.select_related("recorded_by").all()
    if q_search:
        qs = qs.filter(
            Q(medallion_no__icontains=q_search)
            | Q(bank_reference__icontains=q_search)
            | Q(notes__icontains=q_search)
        )
    if pay_type in (TifPayment.PaymentType.HACK_UP, TifPayment.PaymentType.OPERATIONAL):
        qs = qs.filter(payment_type=pay_type)

    filename = f"tif_payments_{today_ny.isoformat()}.csv"
    log_sensitive_access(
        request,
        module="tif",
        action="FINANCE_EXPORT",
        record_id="export_payments_csv",
        extra={"filename": filename},
    )
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        ["Payment Date", "Medallion", "Type", "Quarter", "Amount", "Bank Reference", "Notes", "Recorded By"]
    )
    for p in qs:
        writer.writerow(
            [
                p.payment_date.isoformat(),
                sanitize_csv_cell(p.medallion_no),
                sanitize_csv_cell(p.get_payment_type_display()),
                sanitize_csv_cell(p.quarter_display),
                f"{p.amount:.2f}",
                sanitize_csv_cell(p.bank_reference),
                sanitize_csv_cell(p.notes),
                sanitize_csv_cell(p.recorded_by.username if p.recorded_by else ""),
            ]
        )
    return response


# ============================================================================
# Admin Settings -> TIF Settings (/ops/settings/tif/)
# ============================================================================

@require_tif_settings_access
def tif_settings_view(request):
    """Admin-only configuration page for TIF WAV keywords, email alerts, program & forecast defaults."""
    cfg = TifSettings.get_solo()
    if request.method == "POST":
        form = TifSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                updated = form.save(commit=False)
                updated.updated_by = request.user
                updated.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="tif",
                    record_id="tif_settings",
                    action="TIF_SETTINGS_UPDATED",
                    diff_json={
                        "wav_model_keywords": updated.wav_model_keywords,
                        "auto_create_on_hack_up": updated.auto_create_on_hack_up,
                        "app_email_enabled": updated.app_email_enabled,
                        "default_hack_up_amount": str(updated.default_hack_up_amount),
                        "default_quarterly_rate": str(updated.default_quarterly_rate),
                        "trip_threshold": updated.trip_threshold,
                        "missing_payment_grace_days": updated.missing_payment_grace_days,
                        "hack_up_payment_overdue_days": updated.hack_up_payment_overdue_days,
                        "operational_miss_rate_pct": str(updated.operational_miss_rate_pct),
                        "estimated_growth_rate_pct": str(updated.estimated_growth_rate_pct),
                        "retirement_years": str(updated.retirement_years),
                        "forecast_fleet_scope": updated.forecast_fleet_scope,
                    },
                )
            invalidate_tif_cache()
            invalidate_ops_dashboard_cache()
            messages.success(request, "Saved TIF Payments settings.")
            return redirect("tif_settings:tif_settings")
    else:
        form = TifSettingsForm(instance=cfg)

    from apps.tif.services import _load_csuite_growth_and_retirement

    csuite_growth_pct, csuite_ret_years, _ = _load_csuite_growth_and_retirement(cfg)
    return render(
        request,
        "tif/tif_settings.html",
        {
            "config": cfg,
            "form": form,
            "csuite_growth_rate_pct": csuite_growth_pct,
            "csuite_retirement_years": csuite_ret_years,
            "can_access_csuite": has_module_access(request.user, "csuite"),
        },
    )
