import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import parse_qs, urlencode, urlparse

from django.contrib import messages
from django.db import DatabaseError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.balances.models import (
    BalanceRiskSettings,
    DEFAULT_AT_RISK_SMS_TEMPLATE,
    WeeklyBalanceEntry,
    WeeklyBalanceSheet,
)
from apps.balances.permissions import (
    balances_admin_required,
    balances_sms_required,
    balances_write_required,
    user_can_send_balance_sms,
    user_can_write_balances,
    user_is_balances_admin,
)
from apps.balances.services import (
    AT_RISK_SMS_MERGE_TAGS,
    AT_RISK_TIER_CHOICES,
    LEASE_TYPE_FILTER_CHOICES,
    MIN_OWED_PRESETS,
    STATUS_FILTER_CHOICES,
    create_weekly_balance_sheet,
    enqueue_at_risk_sms_batch,
    filter_at_risk_rows,
    filter_balance_entries,
    format_min_owed_label,
    format_min_owed_param,
    get_at_risk_medallions_data,
    get_current_week_monday,
    get_enriched_sheet_data,
    get_enriched_single_entry,
    parse_min_owed,
    sanitize_csv_cell,
)
from apps.core.models import AuditLog
from apps.core.modules import has_module_access
from apps.core.pagination import paginate_items
from apps.core.permissions import require_module_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime, to_eastern

STATUS_DISPLAY_LABELS = {
    "all": "All",
    "open": "Unpaid / Open",
    "paid_full": "Paid Full",
    "cc_covering": "CC Covering",
    "not_covered": "Not Covered by CC",
}


def _resolve_selected_sheet(raw_week: str) -> tuple[list[WeeklyBalanceSheet], WeeklyBalanceSheet | None]:
    sheets = list(WeeklyBalanceSheet.objects.all())
    if not sheets:
        return [], None

    cleaned = (raw_week or "").strip()
    if cleaned:
        try:
            target_date = datetime.strptime(cleaned, "%Y-%m-%d").date()
        except ValueError:
            target_date = None
        if target_date is not None:
            for s in sheets:
                if s.week_date == target_date:
                    return sheets, s

    return sheets, sheets[0]


def _parse_filters(request) -> dict:
    query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "all").strip().lower()
    if status_filter not in STATUS_FILTER_CHOICES:
        status_filter = "all"

    lease_type = request.GET.get("lease_type", "").strip().upper()
    if lease_type not in LEASE_TYPE_FILTER_CHOICES:
        lease_type = ""

    min_owed = parse_min_owed(request.GET.get("min_owed", ""))

    return {
        "query": query,
        "status": status_filter,
        "lease_type": lease_type,
        "min_owed": min_owed,
        "min_owed_str": format_min_owed_param(min_owed),
        "min_owed_label": format_min_owed_label(min_owed),
    }


def _build_query_string(sheet: WeeklyBalanceSheet | None, filters: dict) -> str:
    params: dict[str, str] = {}
    if sheet is not None:
        params["week"] = sheet.week_date.isoformat()
    if filters["min_owed_str"]:
        params["min_owed"] = filters["min_owed_str"]
    if filters["status"] and filters["status"] != "all":
        params["status"] = filters["status"]
    if filters["lease_type"]:
        params["lease_type"] = filters["lease_type"]
    if filters["query"]:
        params["q"] = filters["query"]
    return urlencode(params)


def _parse_at_risk_filters(request) -> dict:
    query = request.GET.get("q", "").strip()
    tier = (request.GET.get("tier") or "flagged").strip().lower()
    if tier not in AT_RISK_TIER_CHOICES:
        tier = "flagged"

    lease_type = request.GET.get("lease_type", "").strip().upper()
    if lease_type not in LEASE_TYPE_FILTER_CHOICES:
        lease_type = ""

    min_shortfall = parse_min_owed(request.GET.get("min_shortfall", ""))

    return {
        "query": query,
        "tier": tier,
        "lease_type": lease_type,
        "min_shortfall": min_shortfall,
        "min_shortfall_str": format_min_owed_param(min_shortfall),
        "min_shortfall_label": format_min_owed_label(min_shortfall),
    }


def _build_at_risk_query_string(filters: dict, *, include_tab: bool = False) -> str:
    params: dict[str, str] = {}
    if include_tab:
        params["tab"] = "at_risk"
    if filters["tier"] and filters["tier"] != "flagged":
        params["tier"] = filters["tier"]
    if filters["lease_type"]:
        params["lease_type"] = filters["lease_type"]
    if filters["min_shortfall_str"]:
        params["min_shortfall"] = filters["min_shortfall_str"]
    if filters["query"]:
        params["q"] = filters["query"]
    return urlencode(params)


@require_module_access("balances")
@require_GET
def balances_dashboard(request):
    raw_tab = (request.GET.get("tab") or "collections").strip().lower()
    active_tab = "at_risk" if raw_tab == "at_risk" else "collections"

    can_write = user_can_write_balances(request.user)
    is_admin = user_is_balances_admin(request.user)
    can_access_savings = has_module_access(request.user, "savings")
    can_access_sms = has_module_access(request.user, "sms")
    can_send_sms = user_can_send_balance_sms(request.user)

    if active_tab == "at_risk":
        from apps.sms.models import JustCallSettings, SmsTemplate

        ar_filters = _parse_at_risk_filters(request)
        at_risk_data = get_at_risk_medallions_data()
        filtered_ar_rows = filter_at_risk_rows(
            at_risk_data["all_rows"],
            query=ar_filters["query"],
            tier=ar_filters["tier"],
            lease_type=ar_filters["lease_type"],
            min_shortfall=ar_filters["min_shortfall"],
        )
        filtered_ar_rows, sort_state = apply_table_sort(
            filtered_ar_rows,
            request,
            {
                "medallion": "medallion_no",
                "driver": "driver_name",
                "lease_type": "lease_type_code",
                "live_balance": "live_balance",
                "weekly_charges": "expected_weekly",
                "open_cc": "open_cc",
                "pace": "pace_pct",
                "shortfall": "shortfall",
                "projected_net": "projected_net",
                "savings": "savings_balance",
                "installments": "installments_remaining",
            },
        )
        pg = paginate_items(filtered_ar_rows, request, per_page=50)

        filtered_meds_with_phone = [
            r["medallion_no"] for r in filtered_ar_rows if r["has_phone"]
        ]
        all_filtered_meds = [
            r["medallion_no"] for r in filtered_ar_rows if r["medallion_no"]
        ]
        sms_handoff_url = ""
        if can_access_sms and all_filtered_meds:
            sms_handoff_url = (
                f"{reverse('sms:dashboard')}?"
                f"{urlencode({'tab': 'batch', 'medallions': ','.join(all_filtered_meds)})}"
            )

        jc_cfg = JustCallSettings.get_solo()
        sms_templates = list(SmsTemplate.objects.all()) if can_send_sms else []
        at_risk_export_qs = _build_at_risk_query_string(ar_filters)
        at_risk_return_qs = _build_at_risk_query_string(ar_filters, include_tab=True)

        context = {
            "active_tab": active_tab,
            "can_write": can_write,
            "is_admin": is_admin,
            "can_access_savings": can_access_savings,
            "can_access_sms": can_access_sms,
            "can_send_sms": can_send_sms,
            "lease_type_choices": LEASE_TYPE_FILTER_CHOICES,
            "sort_state": sort_state,
            "at_risk": at_risk_data,
            "at_risk_kpis": at_risk_data["kpis"],
            "at_risk_settings": at_risk_data["settings"],
            "at_risk_filters": ar_filters,
            "at_risk_rows": pg["items"],
            "at_risk_pg": pg,
            "at_risk_filtered_count": len(filtered_ar_rows),
            "at_risk_export_qs": at_risk_export_qs,
            "at_risk_return_qs": at_risk_return_qs,
            "filtered_meds_with_phone_csv": ",".join(filtered_meds_with_phone),
            "filtered_meds_with_phone_count": len(filtered_meds_with_phone),
            "sms_handoff_url": sms_handoff_url,
            "justcall_ready": bool(jc_cfg.is_enabled and jc_cfg.is_configured),
            "justcall_enabled": bool(jc_cfg.is_enabled),
            "justcall_configured": bool(jc_cfg.is_configured),
            "sms_templates": sms_templates,
            "at_risk_merge_tags": AT_RISK_SMS_MERGE_TAGS,
            "min_shortfall_presets": [
                {
                    "value": format_min_owed_param(p),
                    "label": format_min_owed_label(p),
                    "active": ar_filters["min_shortfall"] == p,
                }
                for p in MIN_OWED_PRESETS
            ],
        }
        return render(request, "balances/dashboard.html", context)

    sheets, selected_sheet = _resolve_selected_sheet(request.GET.get("week", ""))
    filters = _parse_filters(request)

    current_week_monday = get_current_week_monday()
    current_week_exists = any(s.week_date == current_week_monday for s in sheets)

    filtered_rows: list[dict] = []
    total_sheet_rows = 0
    kpis = None
    export_query_string = ""
    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}

    if selected_sheet is not None:
        sheet_data = get_enriched_sheet_data(
            selected_sheet,
            min_owed=filters["min_owed"],
        )
        total_sheet_rows = len(sheet_data["all_rows"])
        kpis = sheet_data["kpis"]
        filtered_rows = filter_balance_entries(
            sheet_data["rows"],
            query=filters["query"],
            status_filter=filters["status"],
            lease_type=filters["lease_type"],
        )
        filtered_rows, sort_state = apply_table_sort(
            filtered_rows,
            request,
            {
                "medallion": "entry.medallion_no",
                "driver": "entry.driver_name",
                "hack": "hack_license",
                "lease_type": "lease_type_code",
                "monday_balance": "entry.monday_balance",
                "status": ("entry.payment_status", "entry.amount_paid"),
                "open_cc": "open_cc",
                "installments": "installments_remaining",
                "savings": "savings_balance",
            },
        )
        export_query_string = _build_query_string(selected_sheet, filters)

    min_owed_presets = [
        {
            "value": format_min_owed_param(p),
            "label": format_min_owed_label(p),
            "active": filters["min_owed"] == p,
        }
        for p in MIN_OWED_PRESETS
    ]

    context = {
        "active_tab": active_tab,
        "sheets": sheets,
        "selected_sheet": selected_sheet,
        "current_week_monday": current_week_monday,
        "current_week_exists": current_week_exists,
        "rows": filtered_rows,
        "total_sheet_rows": total_sheet_rows,
        "filtered_count": len(filtered_rows),
        "kpis": kpis,
        "filters": filters,
        "min_owed_str": filters["min_owed_str"],
        "min_owed_presets": min_owed_presets,
        "lease_type_choices": LEASE_TYPE_FILTER_CHOICES,
        "payment_status_choices": WeeklyBalanceEntry.PaymentStatus.choices,
        "can_write": can_write,
        "is_admin": is_admin,
        "can_access_savings": can_access_savings,
        "can_access_sms": can_access_sms,
        "can_send_sms": can_send_sms,
        "sort_state": sort_state,
        "export_query_string": export_query_string,
    }
    return render(request, "balances/dashboard.html", context)


@require_module_access("balances")
@balances_write_required
@require_POST
def start_current_week_sheet(request):
    """
    1-click idempotent creation of the current week's Monday WeeklyBalanceSheet
    from live Bekman's negative balances (no date picker).
    """
    target_monday = get_current_week_monday()

    try:
        sheet, created, msg = create_weekly_balance_sheet(
            week_date=target_monday,
            actor=request.user,
            is_auto=False,
        )
    except DatabaseError as exc:
        messages.error(
            request,
            f"Could not read Bekman's live driver balances mirror: {exc}",
        )
        return redirect("balances:dashboard")

    if created:
        messages.success(request, msg)
    else:
        messages.info(request, msg)

    return redirect(f"{reverse('balances:dashboard')}?week={sheet.week_date.isoformat()}")


@require_module_access("balances")
@balances_admin_required
@require_POST
def delete_sheet(request, pk: int):
    with transaction.atomic():
        sheet = get_object_or_404(WeeklyBalanceSheet.objects.select_for_update(), pk=pk)
        entry_count = sheet.entries.count()
        title = sheet.title
        week_iso = sheet.week_date.isoformat()
        AuditLog.objects.create(
            actor=request.user,
            module="balances",
            record_id=str(sheet.pk),
            action="WEEKLY_BALANCE_SHEET_DELETED",
            diff_json={
                "week_date": week_iso,
                "title": title,
                "deleted_entries_count": entry_count,
            },
        )
        sheet.delete()

    messages.success(request, f"Deleted weekly balance sheet '{title}' ({entry_count} entries).")
    return redirect("balances:dashboard")


@require_module_access("balances")
@balances_write_required
@require_POST
def update_entry(request, pk: int):
    valid_statuses = set(WeeklyBalanceEntry.PaymentStatus.values)
    min_owed = parse_min_owed(request.POST.get("min_owed", ""))
    min_owed_str = format_min_owed_param(min_owed)

    with transaction.atomic():
        entry = get_object_or_404(
            WeeklyBalanceEntry.objects.select_related("sheet").select_for_update(),
            pk=pk,
        )
        old_status = entry.payment_status
        old_amount = entry.amount_paid_note
        old_notes = entry.notes

        quick_action = (request.POST.get("quick_action") or "").strip()
        if quick_action == "toggle_paid_full":
            if entry.payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL:
                entry.payment_status = WeeklyBalanceEntry.PaymentStatus.UNPAID
                if entry.amount_paid_note.upper() == "PAID FULL":
                    entry.amount_paid_note = ""
            else:
                entry.payment_status = WeeklyBalanceEntry.PaymentStatus.PAID_FULL
                if not entry.amount_paid_note.strip():
                    entry.amount_paid_note = "PAID FULL"
        else:
            if "payment_status" in request.POST:
                submitted_status = (request.POST.get("payment_status") or "").strip().upper()
                if submitted_status in valid_statuses:
                    entry.payment_status = submitted_status
            if "amount_paid_note" in request.POST:
                entry.amount_paid_note = (request.POST.get("amount_paid_note") or "").strip()[:60]
            if "notes" in request.POST:
                entry.notes = (request.POST.get("notes") or "").strip()

            if (
                entry.payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL
                and not entry.amount_paid_note.strip()
            ):
                entry.amount_paid_note = "PAID FULL"

        diff = {}
        if old_status != entry.payment_status:
            diff["payment_status"] = {"old": old_status, "new": entry.payment_status}
        if old_amount != entry.amount_paid_note:
            diff["amount_paid_note"] = {"old": old_amount, "new": entry.amount_paid_note}
        if old_notes != entry.notes:
            diff["notes"] = {"old": old_notes, "new": entry.notes}

        if diff:
            entry.updated_by = request.user
            entry.save(
                update_fields=[
                    "payment_status",
                    "amount_paid_note",
                    "notes",
                    "updated_by",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=request.user,
                module="balances",
                record_id=str(entry.pk),
                action="BALANCE_ENTRY_UPDATED",
                diff_json={
                    "sheet_date": entry.sheet.week_date.isoformat(),
                    "hack_license": entry.hack_license,
                    "medallion_no": entry.medallion_no,
                    **diff,
                },
            )

    if request.headers.get("HX-Request") == "true":
        row = get_enriched_single_entry(entry)
        kpis = get_enriched_sheet_data(entry.sheet, min_owed=min_owed)["kpis"]
        cur_qs = parse_qs(urlparse(request.headers.get("HX-Current-URL") or "").query)
        cur_status = (cur_qs.get("status") or ["all"])[0].strip().lower()
        if cur_status not in STATUS_FILTER_CHOICES:
            cur_status = "all"
        cur_lt = (cur_qs.get("lease_type") or [""])[0].strip().upper()
        if cur_lt not in LEASE_TYPE_FILTER_CHOICES:
            cur_lt = ""
        cur_q = (cur_qs.get("q") or [""])[0].strip()
        return render(
            request,
            "balances/_entry_update_response.html",
            {
                "row": row,
                "kpis": kpis,
                "selected_sheet": entry.sheet,
                "filters": {
                    "status": cur_status,
                    "lease_type": cur_lt,
                    "query": cur_q,
                },
                "min_owed_str": min_owed_str,
                "can_write": True,
                "can_access_savings": has_module_access(request.user, "savings"),
                "payment_status_choices": WeeklyBalanceEntry.PaymentStatus.choices,
                "saved_flash": bool(diff),
            },
        )

    redirect_url = f"{reverse('balances:dashboard')}?week={entry.sheet.week_date.isoformat()}"
    if min_owed_str:
        redirect_url += f"&min_owed={min_owed_str}"
    return redirect(redirect_url)


@require_module_access("balances")
@require_GET
def export_balances_csv(request):
    _, selected_sheet = _resolve_selected_sheet(request.GET.get("week", ""))
    filters = _parse_filters(request)

    if selected_sheet is None:
        rows = []
        date_slug = eastern_today().isoformat()
        pulled_at_est = ""
    else:
        sheet_data = get_enriched_sheet_data(
            selected_sheet,
            min_owed=filters["min_owed"],
        )
        rows = filter_balance_entries(
            sheet_data["rows"],
            query=filters["query"],
            status_filter=filters["status"],
            lease_type=filters["lease_type"],
        )
        date_slug = selected_sheet.week_date.isoformat()
        pulled_at_est = format_est_csv_datetime(selected_sheet.pulled_at)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="driver-balances-{date_slug}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Week Date",
            "Medallion (Monday)",
            "Current Medallion",
            "Driver Name",
            "Hack License",
            "Lease Type",
            "Monday Balance",
            "Live Bekman's Balance",
            "Payment Status",
            "Amount Paid",
            "Notes",
            "Open CC",
            "CC Covering",
            "Installments (Live)",
            "Savings (Live)",
            "Pulled At",
        ]
    )

    for r in rows:
        e = r["entry"]
        live_bal_str = (
            "Cleared ($0.00)"
            if r["cleared_in_bekmans"]
            else (
                f"{r['live_bekmans_balance']:.2f}"
                if r["live_bekmans_balance"] is not None
                else ""
            )
        )
        writer.writerow(
            [
                date_slug,
                sanitize_csv_cell(e.medallion_no),
                sanitize_csv_cell(r["current_medallion"]),
                sanitize_csv_cell(e.driver_name),
                sanitize_csv_cell(r["hack_license"]),
                sanitize_csv_cell(e.lease_type),
                f"{e.monday_balance:.2f}",
                live_bal_str,
                sanitize_csv_cell(e.get_payment_status_display()),
                sanitize_csv_cell(e.amount_paid_note),
                sanitize_csv_cell(e.notes),
                f"{r['open_cc']:.2f}",
                "YES" if r["cc_is_covering"] else "NO",
                f"{r['installments_remaining']:.2f}",
                f"{r['savings_balance']:.2f}",
                sanitize_csv_cell(pulled_at_est),
            ]
        )

    return response


@require_module_access("balances")
@require_GET
def print_balances(request):
    """Standalone colored landscape print / Save-to-PDF view for Driver Balances."""
    _, selected_sheet = _resolve_selected_sheet(request.GET.get("week", ""))
    filters = _parse_filters(request)

    rows: list[dict] = []
    kpis = None
    back_query_string = _build_query_string(selected_sheet, filters)

    if selected_sheet is not None:
        sheet_data = get_enriched_sheet_data(
            selected_sheet,
            min_owed=filters["min_owed"],
        )
        kpis = sheet_data["kpis"]
        rows = filter_balance_entries(
            sheet_data["rows"],
            query=filters["query"],
            status_filter=filters["status"],
            lease_type=filters["lease_type"],
        )

    active_filters_summary: list[str] = []
    if filters["min_owed_label"]:
        active_filters_summary.append(f"Min Owed: {filters['min_owed_label']}")
    if filters["status"] and filters["status"] != "all":
        active_filters_summary.append(
            f"Status: {STATUS_DISPLAY_LABELS.get(filters['status'], filters['status'])}"
        )
    if filters["lease_type"]:
        active_filters_summary.append(f"Lease Type: {filters['lease_type']}")
    if filters["query"]:
        active_filters_summary.append(f'Search: "{filters["query"]}"')

    return render(
        request,
        "balances/print.html",
        {
            "selected_sheet": selected_sheet,
            "rows": rows,
            "kpis": kpis,
            "filters": filters,
            "active_filters_summary": active_filters_summary,
            "back_query_string": back_query_string,
            "printed_at": to_eastern(timezone.now()),
        },
    )


@require_module_access("balances")
@require_GET
def export_at_risk_csv(request):
    """Export filtered At-Risk Next Week medallion rows cleanly to CSV."""
    ar_filters = _parse_at_risk_filters(request)
    data = get_at_risk_medallions_data()
    rows = filter_at_risk_rows(
        data["all_rows"],
        query=ar_filters["query"],
        tier=ar_filters["tier"],
        lease_type=ar_filters["lease_type"],
        min_shortfall=ar_filters["min_shortfall"],
    )

    date_slug = data["as_of"].isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="at-risk-next-week-{date_slug}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "As Of (ET)",
            "Day of Week",
            "Medallion",
            "Driver Name",
            "Hack License",
            "Cell Phone",
            "Lease Type",
            "Risk Tier",
            "Risk Reasons",
            "Live Balance",
            "Expected Weekly Charges",
            "Open CC",
            "Expected CC by Today",
            "Pace %",
            "Projected Next-Week Net",
            "Projected Shortfall",
            "Installments Remaining",
            "Savings Balance",
            "Current Week Sheet Status",
            "Last SMS Sent (ET)",
        ]
    )

    day_label = f"Day {data['days_elapsed']}/7 ({data['weekday_label']})"
    for r in rows:
        last_sms_csv = (
            format_est_csv_datetime(r["last_sms_sent_at"])
            if r["last_sms_sent_at"]
            else ""
        )
        writer.writerow(
            [
                date_slug,
                day_label,
                sanitize_csv_cell(r["medallion_no"]),
                sanitize_csv_cell(r["driver_name"]),
                sanitize_csv_cell(r["hack_license"]),
                sanitize_csv_cell(r["phone"] or r["raw_phone"]),
                sanitize_csv_cell(r["lease_type"]),
                sanitize_csv_cell(r["risk_label"]),
                sanitize_csv_cell(r["risk_reason_summary"]),
                f"{r['live_balance']:.2f}",
                f"{r['expected_weekly']:.2f}",
                f"{r['open_cc']:.2f}",
                f"{r['expected_cc_by_today']:.2f}",
                f"{r['pace_pct']}%",
                f"{r['projected_net']:.2f}",
                f"{r['shortfall']:.2f}",
                f"{r['installments_remaining']:.2f}",
                f"{r['savings_balance']:.2f}",
                sanitize_csv_cell(r["current_week_status"]),
                sanitize_csv_cell(last_sms_csv),
            ]
        )

    return response


@balances_sms_required
@require_POST
def send_at_risk_sms(request):
    """
    Queue inline SMS warnings for selected At-Risk medallions via apps/sms/ queue.
    Requires EDIT access on BOTH balances and sms modules.
    """
    med_list = [m.strip() for m in request.POST.getlist("medallions") if m.strip()]
    raw_csv = (request.POST.get("medallions_csv") or "").strip()
    if raw_csv:
        med_list.extend(tok for tok in re.split(r"[\s,;]+", raw_csv) if tok.strip())

    message_template = (request.POST.get("message_template") or "").strip()
    return_qs = (request.POST.get("return_qs") or "tab=at_risk").strip()
    if not return_qs or "tab=" not in return_qs:
        return_qs = "tab=at_risk"
    redirect_url = f"{reverse('balances:dashboard')}?{return_qs}"

    res = enqueue_at_risk_sms_batch(
        medallions=med_list,
        message_template=message_template,
        actor=request.user,
    )
    if not res["ok"]:
        messages.error(request, res["error"])
        return redirect(redirect_url)

    notes: list[str] = [
        f"Queued SMS batch #{res['job'].pk} for {res['queued_count']} "
        f"driver{'s' if res['queued_count'] != 1 else ''} "
        f"(~{res['estimated_segments']} seg)."
    ]
    if res["missing_phone_meds"]:
        notes.append(
            f"Skipped {len(res['missing_phone_meds'])} without valid cell phone: "
            + ", ".join(res["missing_phone_meds"][:8])
        )
    if res["collapsed_duplicate_phones"]:
        notes.append(
            f"Collapsed {res['collapsed_duplicate_phones']} duplicate phone(s)."
        )
    messages.success(request, " ".join(notes))
    return redirect(redirect_url)


@balances_admin_required
@require_POST
def update_at_risk_settings(request):
    """Admin-only update of singleton BalanceRiskSettings thresholds & default SMS template."""
    cfg = BalanceRiskSettings.get_solo()
    old_snapshot = {
        "min_shortfall_threshold": str(cfg.min_shortfall_threshold),
        "high_risk_pace_pct": cfg.high_risk_pace_pct,
        "watch_pace_pct": cfg.watch_pace_pct,
        "include_savings_presets": cfg.include_savings_presets,
        "excluded_lease_types": cfg.excluded_lease_types,
        "default_sms_template": cfg.default_sms_template,
    }

    raw_min = (request.POST.get("min_shortfall_threshold") or "").strip().replace("$", "").replace(",", "")
    try:
        min_val = abs(Decimal(raw_min)).quantize(Decimal("0.01")) if raw_min else Decimal("0.00")
    except (InvalidOperation, ValueError):
        messages.error(request, "Enter a valid dollar amount for Minimum Shortfall Threshold.")
        return redirect(f"{reverse('balances:dashboard')}?tab=at_risk")

    try:
        high_pct = int((request.POST.get("high_risk_pace_pct") or "60").strip())
        watch_pct = int((request.POST.get("watch_pace_pct") or "85").strip())
    except ValueError:
        messages.error(request, "Pace thresholds must be whole numbers between 1 and 100.")
        return redirect(f"{reverse('balances:dashboard')}?tab=at_risk")

    if not (1 <= high_pct <= 100 and 1 <= watch_pct <= 100):
        messages.error(request, "Pace thresholds must be between 1% and 100%.")
        return redirect(f"{reverse('balances:dashboard')}?tab=at_risk")
    if high_pct > watch_pct:
        messages.error(
            request,
            "High Risk Pace % must be less than or equal to Behind Pace (Watch) %.",
        )
        return redirect(f"{reverse('balances:dashboard')}?tab=at_risk")

    include_savings = (request.POST.get("include_savings_presets") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    excluded_list = [
        lt.strip().upper()
        for lt in request.POST.getlist("excluded_lease_types")
        if lt.strip().upper() in LEASE_TYPE_FILTER_CHOICES
    ]
    default_tpl = (request.POST.get("default_sms_template") or "").strip() or DEFAULT_AT_RISK_SMS_TEMPLATE

    cfg.min_shortfall_threshold = min_val
    cfg.high_risk_pace_pct = high_pct
    cfg.watch_pace_pct = watch_pct
    cfg.include_savings_presets = include_savings
    cfg.excluded_lease_types = ",".join(dict.fromkeys(excluded_list))
    cfg.default_sms_template = default_tpl
    cfg.updated_by = request.user
    cfg.save()

    AuditLog.objects.create(
        actor=request.user,
        module="balances",
        record_id=str(cfg.pk),
        action="BALANCE_RISK_SETTINGS_UPDATED",
        diff_json={
            "old": old_snapshot,
            "new": {
                "min_shortfall_threshold": str(cfg.min_shortfall_threshold),
                "high_risk_pace_pct": cfg.high_risk_pace_pct,
                "watch_pace_pct": cfg.watch_pace_pct,
                "include_savings_presets": cfg.include_savings_presets,
                "excluded_lease_types": cfg.excluded_lease_types,
                "default_sms_template": cfg.default_sms_template,
            },
        },
    )
    messages.success(request, "Saved At-Risk Next Week thresholds and default SMS template.")
    return redirect(f"{reverse('balances:dashboard')}?tab=at_risk")
