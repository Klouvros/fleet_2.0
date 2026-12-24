from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import re

from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.db.models.functions import Trim, Upper
from django.utils import timezone

from apps.balances.models import (
    BalanceRiskSettings,
    WeeklyBalanceEntry,
    WeeklyBalanceSheet,
    format_week_title,
)
from apps.core.context_processors import SYNC_FRESHNESS_THRESHOLD_MINUTES
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverBalance,
    PosDriverLiveMetric,
    PosDriverPreset,
    PosMedallion,
    PosSavingsTransaction,
    PosSyncHeartbeat,
)

ZERO = Decimal("0.00")
MEDALLION_LEASE_EXPENSE_TYPE_ID = 1
SAVINGS_EXPENSE_TYPE_ID = 1101
LEASE_TYPE_FILTER_CHOICES = ("DOV", "WKLY", "MANAGER", "MOD")
STATUS_FILTER_CHOICES = ("all", "open", "paid_full", "cc_covering", "not_covered")
AT_RISK_TIER_CHOICES = ("flagged", "high", "watch", "on_track", "no_preset", "all")
MIN_OWED_PRESETS = (Decimal("150.00"), Decimal("300.00"), Decimal("500.00"))
WEEKDAY_SHORT_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
AT_RISK_SMS_MERGE_TAGS = (
    "{NAME}",
    "{DRIVER_NAME}",
    "{MEDALLION}",
    "{HACK}",
    "{OPEN_CC}",
    "{WEEKLY_CHARGES}",
    "{CURRENT_BALANCE}",
    "{SHORTFALL}",
)
_AT_RISK_MERGE_RE = re.compile(
    r"\{(NAME|DRIVER_NAME|FULL_NAME|MEDALLION|HACK|OPEN_CC|WEEKLY_CHARGES|CURRENT_BALANCE|SHORTFALL)\}",
    re.IGNORECASE,
)


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR) on text cells."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def normalize_hack(raw: str | None) -> str:
    return (raw or "").strip().upper()


def format_currency(amount: Decimal | None) -> str:
    val = Decimal(amount) if amount is not None else ZERO
    if val < ZERO:
        return f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


def format_min_owed_label(threshold: Decimal | None) -> str:
    if threshold is None or threshold <= ZERO:
        return ""
    if threshold == threshold.to_integral_value():
        return f"${int(threshold):,}+"
    return f"${threshold:,.2f}+"


def format_min_owed_param(threshold: Decimal | None) -> str:
    if threshold is None or threshold <= ZERO:
        return ""
    if threshold == threshold.to_integral_value():
        return str(int(threshold))
    return f"{threshold:.2f}"


def parse_min_owed(raw: str | Decimal | int | float | None) -> Decimal | None:
    """Parse positive or negative min_owed input (e.g. '150', '-150', '$300') into abs(Decimal)."""
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        val = abs(raw).quantize(Decimal("0.01"))
        return val if val > ZERO else None
    text = str(raw).strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        val = abs(Decimal(text)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return val if val > ZERO else None


def get_current_week_monday(as_of: date | None = None) -> date:
    """Return the Monday of the week containing `as_of` (defaults to Eastern today)."""
    ref = as_of or eastern_today()
    return ref - timedelta(days=ref.weekday())


def normalize_lease_type(raw_txt: str | None) -> str:
    cleaned = (raw_txt or "").strip().upper()
    if not cleaned:
        return "OTHER"
    if cleaned == "DOV" or cleaned.startswith("DOV"):
        return "DOV"
    if cleaned in ("WKLY", "WEEKLY") or cleaned.startswith("WKLY"):
        return "WKLY"
    if cleaned == "MANAGER" or cleaned.startswith("MANAGER"):
        return "MANAGER"
    if cleaned == "MOD" or cleaned.startswith("MOD"):
        return "MOD"
    return cleaned


def get_row_highlight(payment_status: str, cc_is_covering: bool) -> tuple[str, str, str]:
    """
    Deterministic full-row highlighting for screen (Tailwind) and print (hex):
      1. PAID_FULL -> Yellow (bg-yellow-200 / #FEF08A)
      2. PARTIAL -> Light Blue (bg-blue-100 / #DBEAFE)
      3. UNPAID + CC Covering -> Light Green (bg-green-100 / #DCFCE7)
      4. UNPAID + Not Covering -> Light Red (bg-red-100 / #FEE2E2)
    """
    if payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL:
        return ("bg-yellow-200 hover:bg-yellow-300/80", "#FEF08A", "paid_full")
    if payment_status == WeeklyBalanceEntry.PaymentStatus.PARTIAL:
        return ("bg-blue-100 hover:bg-blue-200/80", "#DBEAFE", "partial")
    if cc_is_covering:
        return ("bg-green-100 hover:bg-green-200/80", "#DCFCE7", "unpaid_cc_covering")
    return ("bg-red-100 hover:bg-red-200/80", "#FEE2E2", "unpaid_action_needed")


def check_bekmans_sync_freshness(now=None) -> tuple[bool, str]:
    """Verify PosSyncHeartbeat (pos_full_sync) is OK and within SYNC_FRESHNESS_THRESHOLD_MINUTES."""
    current = now or timezone.now()
    try:
        hb = PosSyncHeartbeat.get_primary()
    except DatabaseError as exc:
        return False, f"Bekman's mirror unavailable: {exc}"
    if not hb or not hb.last_success_at:
        return False, "Bekman's sync heartbeat is missing."
    if (hb.status or "").strip().upper() != "OK":
        return False, f"Bekman's sync heartbeat status is '{hb.status}'."
    age_seconds = max(0, (current - hb.last_success_at).total_seconds())
    if age_seconds > SYNC_FRESHNESS_THRESHOLD_MINUTES * 60:
        age_minutes = int(age_seconds // 60)
        return (
            False,
            f"Bekman's sync heartbeat is stale ({age_minutes}m old; max {SYNC_FRESHNESS_THRESHOLD_MINUTES}m).",
        )
    return True, ""


def create_weekly_balance_sheet(
    *,
    week_date: date | None = None,
    actor=None,
    is_auto: bool = False,
) -> tuple[WeeklyBalanceSheet, bool, str]:
    """
    Create a frozen WeeklyBalanceSheet snapshot from pos_mirror.pos_driver_balances,
    always normalized to the Monday of the target week.
    Idempotent on Monday week_date: if a sheet already exists for that week, returns it
    without modifying staff notes or payment statuses.
    """
    target_date = get_current_week_monday(week_date)

    existing = WeeklyBalanceSheet.objects.filter(week_date=target_date).first()
    if existing is not None:
        return (
            existing,
            False,
            f"Sheet already exists for {target_date.isoformat()} ({existing.title}).",
        )

    live_rows = list(
        PosDriverBalance.objects.all().order_by("balance", "medallion_no", "hack_license")
    )

    seen_keys: set[tuple[str, str]] = set()
    entries_to_create: list[WeeklyBalanceEntry] = []

    with transaction.atomic():
        sheet = WeeklyBalanceSheet.objects.create(
            week_date=target_date,
            title=format_week_title(target_date),
            created_by=actor,
            is_auto_created=is_auto,
        )

        for row in live_rows:
            norm_hack = normalize_hack(row.hack_license)
            norm_med = (row.medallion_no or "").strip().upper()
            if not norm_hack and not norm_med:
                continue
            dedupe_key = (norm_hack, norm_med)
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)

            entries_to_create.append(
                WeeklyBalanceEntry(
                    sheet=sheet,
                    medallion_no=norm_med,
                    driver_name=" ".join((row.driver_name or "").split())[:150] or "Unnamed Driver",
                    hack_license=norm_hack,
                    monday_balance=Decimal(row.balance or 0).quantize(Decimal("0.01")),
                    lease_type=(row.lease_type or "").strip()[:30],
                )
            )

        if entries_to_create:
            WeeklyBalanceEntry.objects.bulk_create(entries_to_create)

        AuditLog.objects.create(
            actor=actor,
            module="balances",
            record_id=str(sheet.pk),
            action="WEEKLY_BALANCE_SHEET_CREATED",
            diff_json={
                "week_date": target_date.isoformat(),
                "title": sheet.title,
                "entries_count": len(entries_to_create),
                "is_auto_created": is_auto,
            },
        )

    return (
        sheet,
        True,
        f"Created {sheet.title} with {len(entries_to_create)} driver balance entr{'y' if len(entries_to_create) == 1 else 'ies'}.",
    )


def _load_live_enrichment_maps(hack_licenses: set[str]) -> dict:
    """
    Bulk-load 5-minute live enrichment maps from pos_mirror (zero N+1 queries).
    Wrapped defensively against DatabaseError so a not-yet-synced mirror table
    never causes an HTTP 500.
    """
    metrics_by_hack: dict[str, tuple[Decimal, Decimal]] = {}
    savings_by_hack: dict[str, Decimal] = {}
    driver_by_hack: dict[str, tuple[str, object]] = {}
    live_balance_by_hack: dict[str, Decimal] = {}
    live_balances_available = False

    if not hack_licenses:
        return {
            "metrics_by_hack": metrics_by_hack,
            "savings_by_hack": savings_by_hack,
            "driver_by_hack": driver_by_hack,
            "live_balance_by_hack": live_balance_by_hack,
            "live_balances_available": True,
        }

    # 1. Live Open CC + Installments
    try:
        for m in (
            PosDriverLiveMetric.objects.annotate(norm_hack=Upper(Trim("hack_license")))
            .filter(norm_hack__in=hack_licenses)
        ):
            metrics_by_hack[m.norm_hack] = (
                Decimal(m.open_cc or 0).quantize(Decimal("0.01")),
                Decimal(m.installments_remaining or 0).quantize(Decimal("0.01")),
            )
    except DatabaseError:
        pass

    # 2. Live Savings Balance
    try:
        for agg in (
            PosSavingsTransaction.objects.exclude(hack_license__isnull=True)
            .annotate(norm_hack=Upper(Trim("hack_license")))
            .filter(norm_hack__in=hack_licenses)
            .values("norm_hack")
            .annotate(total=Sum("amount"))
        ):
            savings_by_hack[agg["norm_hack"]] = Decimal(agg["total"] or 0).quantize(
                Decimal("0.01")
            )
    except DatabaseError:
        pass

    # 3. Current Medallion & Driver Since (active primary status_id = 0)
    try:
        for drv in (
            PosDriver.objects.filter(status_id=0)
            .exclude(hack_license__isnull=True)
            .annotate(norm_hack=Upper(Trim("hack_license")))
            .filter(norm_hack__in=hack_licenses)
            .order_by("driver_id")
        ):
            driver_by_hack[drv.norm_hack] = (
                (drv.medallion_no or "").strip().upper(),
                drv.date_hire,
            )
    except DatabaseError:
        pass

    # 4. Live Bekman's Negative Balance (to detect cleared or reduced balances)
    try:
        for bal in PosDriverBalance.objects.all():
            h = normalize_hack(bal.hack_license)
            if not h:
                continue
            val = Decimal(bal.balance or 0).quantize(Decimal("0.01"))
            if h not in live_balance_by_hack or val < live_balance_by_hack[h]:
                live_balance_by_hack[h] = val
        live_balances_available = True
    except DatabaseError:
        live_balances_available = False

    return {
        "metrics_by_hack": metrics_by_hack,
        "savings_by_hack": savings_by_hack,
        "driver_by_hack": driver_by_hack,
        "live_balance_by_hack": live_balance_by_hack,
        "live_balances_available": live_balances_available,
    }


def _load_previous_week_notes(sheet: WeeklyBalanceSheet, hack_licenses: set[str]) -> dict[str, str]:
    if not hack_licenses:
        return {}
    prev_sheet = (
        WeeklyBalanceSheet.objects.filter(week_date__lt=sheet.week_date)
        .order_by("-week_date")
        .first()
    )
    if prev_sheet is None:
        return {}
    notes_map: dict[str, str] = {}
    for entry in (
        WeeklyBalanceEntry.objects.filter(sheet=prev_sheet)
        .exclude(notes="")
        .only("hack_license", "notes")
    ):
        h = normalize_hack(entry.hack_license)
        if h in hack_licenses and (entry.notes or "").strip():
            notes_map[h] = entry.notes.strip()
    return notes_map


def _build_enriched_row(
    entry: WeeklyBalanceEntry,
    *,
    enrichment: dict,
    prev_notes_by_hack: dict[str, str],
) -> dict:
    norm_hack = normalize_hack(entry.hack_license)
    open_cc, installments_rem = enrichment["metrics_by_hack"].get(
        norm_hack, (ZERO, ZERO)
    )
    savings_balance = enrichment["savings_by_hack"].get(norm_hack, ZERO)
    current_medallion, driver_since = enrichment["driver_by_hack"].get(
        norm_hack, ("", None)
    )
    live_balance = enrichment["live_balance_by_hack"].get(norm_hack)
    live_available = enrichment["live_balances_available"]

    cc_is_covering = open_cc > abs(entry.monday_balance)
    medallion_changed = bool(
        current_medallion
        and entry.medallion_no
        and current_medallion != entry.medallion_no
    )
    cleared_in_bekmans = live_available and (live_balance is None)
    live_balance_changed = (
        live_balance is not None and live_balance != entry.monday_balance
    )
    previous_week_note = prev_notes_by_hack.get(norm_hack, "")
    is_paid_full = entry.payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL
    row_bg_class, print_bg_hex, row_state = get_row_highlight(
        entry.payment_status, cc_is_covering
    )

    return {
        "entry": entry,
        "hack_license": norm_hack,
        "lease_type_code": normalize_lease_type(entry.lease_type),
        "monday_balance_formatted": format_currency(entry.monday_balance),
        "open_cc": open_cc,
        "open_cc_formatted": format_currency(open_cc),
        "cc_unsettled_7d": open_cc,
        "cc_unsettled_7d_formatted": format_currency(open_cc),
        "installments_remaining": installments_rem,
        "installments_remaining_formatted": format_currency(installments_rem),
        "savings_balance": savings_balance,
        "savings_balance_formatted": format_currency(savings_balance),
        "current_medallion": current_medallion,
        "medallion_changed": medallion_changed,
        "driver_since": driver_since,
        "live_bekmans_balance": live_balance,
        "live_bekmans_balance_formatted": (
            format_currency(live_balance) if live_balance is not None else "$0.00"
        ),
        "cleared_in_bekmans": cleared_in_bekmans,
        "live_balance_changed": live_balance_changed,
        "cc_is_covering": cc_is_covering,
        "previous_week_note": previous_week_note,
        "is_paid_full": is_paid_full,
        "row_bg_class": row_bg_class,
        "print_bg_hex": print_bg_hex,
        "row_state": row_state,
    }


def apply_min_owed_filter(rows: list[dict], min_owed: Decimal | None) -> list[dict]:
    """Filter rows to abs(monday_balance) >= min_owed (i.e. monday_balance <= -min_owed)."""
    if min_owed is None or min_owed <= ZERO:
        return list(rows)
    return [r for r in rows if abs(r["entry"].monday_balance) >= min_owed]


def compute_sheet_kpis(
    rows: list[dict],
    *,
    total_unfiltered: int | None = None,
    min_owed: Decimal | None = None,
) -> dict:
    total_drivers = len(rows)
    unfiltered = total_drivers if total_unfiltered is None else total_unfiltered
    paid_full_count = sum(1 for r in rows if r["is_paid_full"])
    unpaid_count = total_drivers - paid_full_count
    total_monday_balance = sum(
        (r["entry"].monday_balance for r in rows), ZERO
    ).quantize(Decimal("0.01"))
    open_balance_total = sum(
        (r["entry"].monday_balance for r in rows if not r["is_paid_full"]), ZERO
    ).quantize(Decimal("0.01"))
    cc_covering_count = sum(1 for r in rows if r["cc_is_covering"])
    not_covered_count = sum(1 for r in rows if not r["cc_is_covering"])
    unpaid_not_covered_count = sum(
        1 for r in rows if not r["is_paid_full"] and not r["cc_is_covering"]
    )

    return {
        "total_drivers": total_drivers,
        "total_unfiltered": unfiltered,
        "min_owed": min_owed,
        "min_owed_label": format_min_owed_label(min_owed),
        "is_min_owed_active": min_owed is not None and min_owed > ZERO,
        "unpaid_count": unpaid_count,
        "paid_full_count": paid_full_count,
        "total_monday_balance": total_monday_balance,
        "total_monday_balance_formatted": format_currency(total_monday_balance),
        "open_balance_total": open_balance_total,
        "open_balance_total_formatted": format_currency(open_balance_total),
        "cc_covering_count": cc_covering_count,
        "not_covered_count": not_covered_count,
        "unpaid_not_covered_count": unpaid_not_covered_count,
    }


def get_enriched_sheet_data(
    sheet: WeeklyBalanceSheet,
    *,
    min_owed: Decimal | None = None,
) -> dict:
    """
    Return all WeeklyBalanceEntry rows for `sheet` enriched with live 5-minute
    Bekman's metrics (Open CC, installments), savings balance, previous week notes,
    and summary KPIs (respecting optional `min_owed` threshold).
    """
    entries = list(
        sheet.entries.select_related("updated_by").order_by(
            "monday_balance", "medallion_no", "id"
        )
    )
    hacks = {normalize_hack(e.hack_license) for e in entries if normalize_hack(e.hack_license)}

    enrichment = _load_live_enrichment_maps(hacks)
    prev_notes = _load_previous_week_notes(sheet, hacks)

    all_rows = [
        _build_enriched_row(
            entry,
            enrichment=enrichment,
            prev_notes_by_hack=prev_notes,
        )
        for entry in entries
    ]
    scoped_rows = apply_min_owed_filter(all_rows, min_owed)
    kpis = compute_sheet_kpis(
        scoped_rows,
        total_unfiltered=len(all_rows),
        min_owed=min_owed,
    )

    return {
        "sheet": sheet,
        "all_rows": all_rows,
        "rows": scoped_rows,
        "kpis": kpis,
    }


def get_enriched_single_entry(entry: WeeklyBalanceEntry) -> dict:
    """Enrich a single WeeklyBalanceEntry for fast HTMX row swaps."""
    norm_hack = normalize_hack(entry.hack_license)
    hacks = {norm_hack} if norm_hack else set()
    enrichment = _load_live_enrichment_maps(hacks)
    prev_notes = _load_previous_week_notes(entry.sheet, hacks)
    return _build_enriched_row(
        entry,
        enrichment=enrichment,
        prev_notes_by_hack=prev_notes,
    )


def filter_balance_entries(
    rows: list[dict],
    *,
    query: str = "",
    status_filter: str = "all",
    lease_type: str = "",
    min_owed: Decimal | None = None,
) -> list[dict]:
    filtered = apply_min_owed_filter(rows, min_owed)

    sf = (status_filter or "all").strip().lower()
    if sf == "open":
        filtered = [r for r in filtered if not r["is_paid_full"]]
    elif sf == "paid_full":
        filtered = [r for r in filtered if r["is_paid_full"]]
    elif sf == "cc_covering":
        filtered = [r for r in filtered if r["cc_is_covering"]]
    elif sf == "not_covered":
        filtered = [r for r in filtered if not r["cc_is_covering"]]

    lt = (lease_type or "").strip().upper()
    if lt and lt in LEASE_TYPE_FILTER_CHOICES:
        filtered = [r for r in filtered if r["lease_type_code"] == lt]

    q = (query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in (r["entry"].medallion_no or "").lower()
            or q in (r["current_medallion"] or "").lower()
            or q in (r["entry"].driver_name or "").lower()
            or q in (r["hack_license"] or "").lower()
            or q in (r["entry"].notes or "").lower()
            or q in (r["entry"].amount_paid_note or "").lower()
        ]
    return filtered


def get_latest_sheet_ops_summary() -> dict | None:
    """
    Return lightweight attention summary for the latest WeeklyBalanceSheet
    for the /ops/ Operations Scorecard (returns None if no sheet exists).
    """
    latest = WeeklyBalanceSheet.objects.order_by("-week_date").first()
    if latest is None:
        return None
    enriched = get_enriched_sheet_data(latest)
    return {
        "sheet": latest,
        "kpis": enriched["kpis"],
    }


def _normalize_preset_to_weekly(preset: PosDriverPreset) -> Decimal:
    """
    Convert an active Bekman's PosDriverPreset into its weekly charge equivalent.
    Preserves negative discounts (which reduce weekly charges) and caps finite
    installment presets at `amount_left`.
    """
    raw_amt = Decimal(preset.amount or 0)
    if raw_amt == ZERO:
        return ZERO

    total_amt = Decimal(preset.total_amount or 0)
    amt_left = Decimal(preset.amount_left) if preset.amount_left is not None else None
    if total_amt > ZERO and amt_left is not None and amt_left <= ZERO:
        return ZERO

    pt = (preset.per_type or "").strip().upper()
    if pt in ("DAILY", "DAY") or "DAILY" in pt:
        weekly = raw_amt * Decimal("7")
    elif "BI" in pt and "WEEK" in pt:
        weekly = raw_amt / Decimal("2")
    elif "MONTH" in pt:
        weekly = (raw_amt * Decimal("12")) / Decimal("52")
    else:
        weekly = raw_amt

    weekly = weekly.quantize(Decimal("0.01"))

    if total_amt > ZERO and amt_left is not None and amt_left > ZERO and weekly > amt_left:
        return amt_left.quantize(Decimal("0.01"))
    return weekly


def _get_at_risk_row_styles(risk_tier: str) -> tuple[str, str, str]:
    """Return (row_bg_class, badge_class, label) for an At-Risk tier."""
    if risk_tier == "high":
        return (
            "bg-red-50/80 hover:bg-red-100/70",
            "bg-red-100 text-red-800 border-red-300",
            "High Risk",
        )
    if risk_tier == "watch":
        return (
            "bg-amber-50/75 hover:bg-amber-100/70",
            "bg-amber-100 text-amber-900 border-amber-300",
            "Behind Pace",
        )
    if risk_tier == "no_preset":
        return (
            "bg-slate-50/80 hover:bg-slate-100/80",
            "bg-slate-100 text-slate-700 border-slate-300",
            "No Active Preset",
        )
    return (
        "bg-emerald-50/40 hover:bg-emerald-50/80",
        "bg-emerald-100 text-emerald-800 border-emerald-300",
        "On Track",
    )


def get_at_risk_medallions_data(
    *,
    as_of: date | None = None,
    settings_obj: BalanceRiskSettings | None = None,
) -> dict:
    """
    Evaluate all active medallions / primary drivers (status_id = 0) against live
    5-minute pos_mirror data to flag medallions at risk of carrying a negative
    balance into next Monday.

    Uses bulk queries only (O(1) SQL round-trips, zero N+1).
    """
    from apps.sms.models import SmsMessageLog
    from apps.sms.services import clean_phone

    cfg = settings_obj if settings_obj is not None else BalanceRiskSettings.get_solo()
    today_ny = as_of or eastern_today()
    days_elapsed = today_ny.weekday() + 1  # Mon=1 .. Sun=7
    week_pct_elapsed = int(round((days_elapsed / 7) * 100))
    weekday_label = WEEKDAY_SHORT_NAMES[today_ny.weekday()]
    week_monday = get_current_week_monday(today_ny)
    next_monday = week_monday + timedelta(days=7)

    min_shortfall = Decimal(cfg.min_shortfall_threshold or ZERO).quantize(Decimal("0.01"))
    high_pace_pct = int(cfg.high_risk_pace_pct or 60)
    watch_pace_pct = max(high_pace_pct, int(cfg.watch_pace_pct or 85))
    include_savings = bool(cfg.include_savings_presets)
    excluded_leases = cfg.excluded_lease_type_set

    mirror_error = ""

    # 1. Active medallions (bulk)
    active_meds: dict[str, PosMedallion] = {}
    try:
        for med in PosMedallion.objects.active().order_by("medallion_no", "-taxi_id"):
            med_key = (med.medallion_no or "").strip().upper()
            if med_key and med_key not in active_meds:
                active_meds[med_key] = med
    except DatabaseError as exc:
        mirror_error = str(exc)

    # 2. Primary active drivers (status_id = 0) mapped to active medallions (bulk)
    primary_drivers: list[PosDriver] = []
    try:
        qs = PosDriver.objects.filter(status_id=0).order_by("medallion_no", "-driver_id")
        seen_med_keys: set[str] = set()
        for drv in qs:
            med_key = (drv.medallion_no or "").strip().upper()
            if not med_key:
                continue
            if active_meds and med_key not in active_meds:
                continue
            if med_key in seen_med_keys:
                continue
            seen_med_keys.add(med_key)
            primary_drivers.append(drv)
    except DatabaseError as exc:
        mirror_error = mirror_error or str(exc)

    driver_ids = [d.driver_id for d in primary_drivers]
    hacks = {
        normalize_hack(d.hack_license)
        for d in primary_drivers
        if normalize_hack(d.hack_license)
    }

    # 3. Active non-deleted, non-paused presets for those drivers (bulk)
    presets_by_driver: dict[int, list[PosDriverPreset]] = defaultdict(list)
    if driver_ids:
        try:
            for preset in (
                PosDriverPreset.objects.filter(driver_id__in=driver_ids)
                .exclude(deleted=True)
                .exclude(pause=True)
                .order_by("expense_type_id", "driver_preset_id")
            ):
                if preset.date_to is not None and preset.date_to.date() < today_ny:
                    continue
                if preset.date_from is not None and preset.date_from.date() > next_monday:
                    continue
                presets_by_driver[preset.driver_id].append(preset)
        except DatabaseError:
            pass

    # 4. Live Open CC + Installments Remaining (bulk)
    metrics_by_hack: dict[str, tuple[Decimal, Decimal]] = {}
    metrics_by_med: dict[str, tuple[Decimal, Decimal]] = {}
    try:
        for m in PosDriverLiveMetric.objects.all():
            pair = (
                Decimal(m.open_cc or 0).quantize(Decimal("0.01")),
                Decimal(m.installments_remaining or 0).quantize(Decimal("0.01")),
            )
            hk = normalize_hack(m.hack_license)
            if hk:
                metrics_by_hack[hk] = pair
            mk = (m.medallion_no or "").strip().upper()
            if mk and mk not in metrics_by_med:
                metrics_by_med[mk] = pair
    except DatabaseError:
        pass

    # 5. Live negative balances from PosDriverBalance (bulk)
    live_neg_by_hack: dict[str, Decimal] = {}
    live_neg_by_med: dict[str, Decimal] = {}
    try:
        for bal in PosDriverBalance.objects.all():
            val = Decimal(bal.balance or 0).quantize(Decimal("0.01"))
            hk = normalize_hack(bal.hack_license)
            if hk and (hk not in live_neg_by_hack or val < live_neg_by_hack[hk]):
                live_neg_by_hack[hk] = val
            mk = (bal.medallion_no or "").strip().upper()
            if mk and (mk not in live_neg_by_med or val < live_neg_by_med[mk]):
                live_neg_by_med[mk] = val
    except DatabaseError:
        pass

    # 6. Live Savings Balance (bulk)
    savings_by_hack: dict[str, Decimal] = {}
    if hacks:
        try:
            for agg in (
                PosSavingsTransaction.objects.exclude(hack_license__isnull=True)
                .annotate(norm_hack=Upper(Trim("hack_license")))
                .filter(norm_hack__in=hacks)
                .values("norm_hack")
                .annotate(total=Sum("amount"))
            ):
                savings_by_hack[agg["norm_hack"]] = Decimal(agg["total"] or 0).quantize(
                    Decimal("0.01")
                )
        except DatabaseError:
            pass

    # 7. Current-week frozen Monday sheet status (bulk)
    current_sheet_entry_by_hack: dict[str, WeeklyBalanceEntry] = {}
    current_sheet = WeeklyBalanceSheet.objects.filter(week_date=week_monday).first()
    if current_sheet is not None:
        for entry in WeeklyBalanceEntry.objects.filter(sheet=current_sheet):
            hk = normalize_hack(entry.hack_license)
            if hk:
                current_sheet_entry_by_hack[hk] = entry

    # 8. Current-week SMS history (bulk)
    sms_by_med: dict[str, dict] = {}
    sms_by_hack: dict[str, dict] = {}
    sms_by_phone: dict[str, dict] = {}
    week_start_dt = datetime(
        week_monday.year, week_monday.month, week_monday.day, tzinfo=EASTERN_TZ
    )
    try:
        for log_row in (
            SmsMessageLog.objects.filter(
                status=SmsMessageLog.Status.SENT,
                created_at__gte=week_start_dt,
            )
            .values("medallion_no", "hack_license", "phone", "created_at", "label")
            .order_by("-created_at")
        ):
            ts = log_row["created_at"]
            lbl = (log_row["label"] or "").strip()
            mk = (log_row["medallion_no"] or "").strip().upper()
            hk = normalize_hack(log_row["hack_license"])
            ph = clean_phone(log_row["phone"])

            for target_map, key in ((sms_by_med, mk), (sms_by_hack, hk), (sms_by_phone, ph)):
                if not key:
                    continue
                if key not in target_map:
                    target_map[key] = {"last_sent_at": ts, "count": 1, "label": lbl}
                else:
                    target_map[key]["count"] += 1
    except DatabaseError:
        pass

    rows: list[dict] = []
    for drv in primary_drivers:
        med_key = (drv.medallion_no or "").strip().upper()
        norm_hack = normalize_hack(drv.hack_license)
        lease_type_raw = (drv.lease_type_txt or "").strip()
        lease_type_code = normalize_lease_type(lease_type_raw)

        # Exclude lease types configured by Admin from being evaluated as at-risk
        is_excluded_lease = lease_type_code in excluded_leases

        driver_presets = presets_by_driver.get(drv.driver_id, [])
        lease_weekly = ZERO
        other_presets_weekly = ZERO
        has_active_lease_preset = False
        preset_breakdown: list[str] = []

        for p in driver_presets:
            if p.expense_type_id == SAVINGS_EXPENSE_TYPE_ID and not include_savings:
                continue
            wk_amt = _normalize_preset_to_weekly(p)
            if p.expense_type_id == MEDALLION_LEASE_EXPENSE_TYPE_ID:
                has_active_lease_preset = True
                lease_weekly += wk_amt
            else:
                other_presets_weekly += wk_amt
            if wk_amt != ZERO:
                exp_label = (p.expense_type or f"Expense #{p.expense_type_id}").strip()
                preset_breakdown.append(f"{exp_label}: {format_currency(wk_amt)}")

        expected_weekly = max(ZERO, (lease_weekly + other_presets_weekly).quantize(Decimal("0.01")))

        open_cc, installments_rem = metrics_by_hack.get(
            norm_hack, metrics_by_med.get(med_key, (ZERO, ZERO))
        )

        if norm_hack in live_neg_by_hack:
            live_balance = live_neg_by_hack[norm_hack]
        elif med_key in live_neg_by_med:
            live_balance = live_neg_by_med[med_key]
        elif drv.balance is not None:
            live_balance = Decimal(drv.balance).quantize(Decimal("0.01"))
        else:
            live_balance = ZERO

        current_owed = abs(live_balance) if live_balance < ZERO else ZERO
        current_credit = live_balance if live_balance > ZERO else ZERO
        projected_net = (open_cc + live_balance - expected_weekly).quantize(Decimal("0.01"))
        shortfall = abs(projected_net) if projected_net < ZERO else ZERO

        expected_cc_by_today = (
            (expected_weekly * Decimal(days_elapsed) / Decimal(7))
            + current_owed
            - current_credit
        ).quantize(Decimal("0.01"))
        if expected_cc_by_today < ZERO:
            expected_cc_by_today = ZERO

        if expected_cc_by_today > ZERO:
            pace_pct = min(999, int(round((open_cc / expected_cc_by_today) * 100)))
        else:
            pace_pct = 100

        unpaid_not_covered = current_owed > ZERO and open_cc < current_owed
        zero_cc_midweek = (
            days_elapsed >= 3
            and expected_weekly > ZERO
            and open_cc <= ZERO
            and projected_net < ZERO
        )

        risk_reasons: list[str] = []
        if is_excluded_lease:
            risk_tier = "on_track"
            risk_reasons.append(f"Excluded lease type ({lease_type_code})")
        elif not has_active_lease_preset and expected_weekly == ZERO and current_owed == ZERO:
            risk_tier = "no_preset"
            risk_reasons.append("No active lease preset")
        elif (
            unpaid_not_covered
            or zero_cc_midweek
            or (shortfall >= min_shortfall and pace_pct < high_pace_pct)
        ):
            risk_tier = "high"
            if unpaid_not_covered:
                risk_reasons.append(
                    f"Carryover balance ({format_currency(live_balance)}) not covered by CC"
                )
            if zero_cc_midweek:
                risk_reasons.append(f"$0 Open CC (Day {days_elapsed}/7)")
            if shortfall >= min_shortfall and pace_pct < high_pace_pct:
                risk_reasons.append(f"Pace {pace_pct}% (< {high_pace_pct}%)")
        elif shortfall >= min_shortfall and pace_pct < watch_pace_pct:
            risk_tier = "watch"
            risk_reasons.append(f"Pace {pace_pct}% (< {watch_pace_pct}%)")
            risk_reasons.append(f"Short {format_currency(shortfall)}")
        else:
            risk_tier = "on_track"
            if projected_net >= ZERO:
                risk_reasons.append("CC covers weekly due")
            else:
                risk_reasons.append(f"On pace ({pace_pct}%)")

        is_flagged = risk_tier in ("high", "watch")
        row_bg_class, badge_class, risk_label = _get_at_risk_row_styles(risk_tier)

        first_name = (drv.first_name or "").strip()
        full_name = (drv.full_name or (drv.nickname or "").strip() or "Unnamed Driver").strip()
        short_name = first_name or full_name.split()[0] or "Driver"
        raw_phone = (drv.cell_phone or "").strip()
        phone_e164 = clean_phone(raw_phone)

        sheet_entry = current_sheet_entry_by_hack.get(norm_hack)
        sms_info = (
            sms_by_med.get(med_key)
            or sms_by_hack.get(norm_hack)
            or (sms_by_phone.get(phone_e164) if phone_e164 else None)
        )
        last_sms_dt = sms_info["last_sent_at"] if sms_info else None
        last_sms_display = ""
        if last_sms_dt is not None:
            et_dt = to_eastern(last_sms_dt)
            if et_dt is not None:
                hour_12 = et_dt.hour % 12 or 12
                last_sms_display = (
                    f"{et_dt.strftime('%a')} {hour_12}:{et_dt.strftime('%M %p')}"
                )

        savings_balance = savings_by_hack.get(norm_hack, ZERO)
        rows.append(
            {
                "medallion_no": med_key,
                "driver_name": full_name,
                "first_name": short_name,
                "hack_license": norm_hack,
                "lease_type": lease_type_raw or lease_type_code,
                "lease_type_code": lease_type_code,
                "is_excluded_lease": is_excluded_lease,
                "phone": phone_e164,
                "raw_phone": raw_phone,
                "has_phone": bool(phone_e164),
                "live_balance": live_balance,
                "live_balance_formatted": format_currency(live_balance),
                "current_owed": current_owed,
                "lease_weekly": lease_weekly.quantize(Decimal("0.01")),
                "other_presets_weekly": other_presets_weekly.quantize(Decimal("0.01")),
                "expected_weekly": expected_weekly,
                "expected_weekly_formatted": format_currency(expected_weekly),
                "has_active_lease_preset": has_active_lease_preset,
                "preset_breakdown": preset_breakdown,
                "preset_breakdown_title": " | ".join(preset_breakdown) if preset_breakdown else "No active presets",
                "open_cc": open_cc,
                "open_cc_formatted": format_currency(open_cc),
                "expected_cc_by_today": expected_cc_by_today,
                "expected_cc_by_today_formatted": format_currency(expected_cc_by_today),
                "pace_pct": pace_pct,
                "projected_net": projected_net,
                "projected_net_formatted": format_currency(projected_net),
                "shortfall": shortfall,
                "shortfall_formatted": format_currency(shortfall),
                "installments_remaining": installments_rem,
                "installments_remaining_formatted": format_currency(installments_rem),
                "savings_balance": savings_balance,
                "savings_balance_formatted": format_currency(savings_balance),
                "risk_tier": risk_tier,
                "risk_label": risk_label,
                "risk_reasons": risk_reasons,
                "risk_reason_summary": " · ".join(risk_reasons),
                "is_flagged": is_flagged,
                "row_bg_class": row_bg_class,
                "badge_class": badge_class,
                "current_week_status": (
                    sheet_entry.get_payment_status_display() if sheet_entry else ""
                ),
                "current_week_status_code": (
                    sheet_entry.payment_status if sheet_entry else ""
                ),
                "last_sms_sent_at": last_sms_dt,
                "last_sms_display": last_sms_display,
                "sms_sent_this_week_count": sms_info["count"] if sms_info else 0,
            }
        )

    tier_rank = {"high": 0, "watch": 1, "no_preset": 2, "on_track": 3}
    rows.sort(
        key=lambda r: (
            tier_rank.get(r["risk_tier"], 9),
            -r["shortfall"],
            r["pace_pct"],
            r["medallion_no"],
        )
    )

    kpis = compute_at_risk_kpis(rows)
    return {
        "as_of": today_ny,
        "days_elapsed": days_elapsed,
        "week_pct_elapsed": week_pct_elapsed,
        "weekday_label": weekday_label,
        "week_monday": week_monday,
        "next_monday": next_monday,
        "settings": cfg,
        "mirror_error": mirror_error,
        "all_rows": rows,
        "kpis": kpis,
    }


def compute_at_risk_kpis(rows: list[dict]) -> dict:
    total_active = len(rows)
    high_rows = [r for r in rows if r["risk_tier"] == "high"]
    watch_rows = [r for r in rows if r["risk_tier"] == "watch"]
    flagged_rows = high_rows + watch_rows
    on_track_count = sum(1 for r in rows if r["risk_tier"] == "on_track")
    no_preset_count = sum(1 for r in rows if r["risk_tier"] == "no_preset")
    flagged_shortfall_total = sum(
        (r["shortfall"] for r in flagged_rows), ZERO
    ).quantize(Decimal("0.01"))
    flagged_with_phone = sum(1 for r in flagged_rows if r["has_phone"])
    flagged_missing_phone = len(flagged_rows) - flagged_with_phone
    sms_sent_flagged_count = sum(
        1 for r in flagged_rows if r["sms_sent_this_week_count"] > 0
    )

    return {
        "total_active": total_active,
        "flagged_count": len(flagged_rows),
        "high_risk_count": len(high_rows),
        "watch_count": len(watch_rows),
        "on_track_count": on_track_count,
        "no_preset_count": no_preset_count,
        "flagged_shortfall_total": flagged_shortfall_total,
        "flagged_shortfall_formatted": format_currency(flagged_shortfall_total),
        "flagged_with_phone": flagged_with_phone,
        "flagged_missing_phone": flagged_missing_phone,
        "sms_sent_flagged_count": sms_sent_flagged_count,
    }


def filter_at_risk_rows(
    rows: list[dict],
    *,
    query: str = "",
    tier: str = "flagged",
    lease_type: str = "",
    min_shortfall: Decimal | None = None,
) -> list[dict]:
    filtered = list(rows)

    tier_norm = (tier or "flagged").strip().lower()
    if tier_norm == "flagged":
        filtered = [r for r in filtered if r["is_flagged"]]
    elif tier_norm in ("high", "watch", "on_track", "no_preset"):
        filtered = [r for r in filtered if r["risk_tier"] == tier_norm]

    lt = (lease_type or "").strip().upper()
    if lt and lt in LEASE_TYPE_FILTER_CHOICES:
        filtered = [r for r in filtered if r["lease_type_code"] == lt]

    if min_shortfall is not None and min_shortfall > ZERO:
        filtered = [r for r in filtered if r["shortfall"] >= min_shortfall]

    q = (query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in (r["medallion_no"] or "").lower()
            or q in (r["driver_name"] or "").lower()
            or q in (r["hack_license"] or "").lower()
            or q in (r["phone"] or "").lower()
            or q in (r["risk_reason_summary"] or "").lower()
        ]

    return filtered


def render_at_risk_sms_template(template: str, row: dict) -> str:
    """
    Replace At-Risk SMS merge tags cleanly:
    {NAME}, {DRIVER_NAME}, {FULL_NAME}, {MEDALLION}, {HACK},
    {OPEN_CC}, {WEEKLY_CHARGES}, {CURRENT_BALANCE}, {SHORTFALL}.
    """
    mapping = {
        "NAME": (row.get("first_name") or row.get("driver_name") or "Driver").strip() or "Driver",
        "DRIVER_NAME": (row.get("driver_name") or "Driver").strip() or "Driver",
        "FULL_NAME": (row.get("driver_name") or "Driver").strip() or "Driver",
        "MEDALLION": (row.get("medallion_no") or "").strip(),
        "HACK": (row.get("hack_license") or "").strip(),
        "OPEN_CC": row.get("open_cc_formatted") or format_currency(row.get("open_cc")),
        "WEEKLY_CHARGES": (
            row.get("expected_weekly_formatted")
            or format_currency(row.get("expected_weekly"))
        ),
        "CURRENT_BALANCE": (
            row.get("live_balance_formatted")
            or format_currency(row.get("live_balance"))
        ),
        "SHORTFALL": row.get("shortfall_formatted") or format_currency(row.get("shortfall")),
    }

    def _sub(match: re.Match) -> str:
        return mapping[match.group(1).upper()]

    return _AT_RISK_MERGE_RE.sub(_sub, template or "")


def enqueue_at_risk_sms_batch(
    *,
    medallions: list[str],
    message_template: str,
    actor=None,
    as_of: date | None = None,
) -> dict:
    """
    Queue an SmsBatchJob + SmsBatchRecipient rows for selected At-Risk medallions so
    fleet2-sms-worker sends them with full guardrails (atomic claiming, GSM-7, 24h dedup,
    segment caps, DNM auto-unblock, and SmsMessageLog audit trail).
    """
    from apps.sms.models import (
        MAX_SMS_LENGTH,
        JustCallSettings,
        SmsBatchJob,
        SmsBatchRecipient,
    )
    from apps.sms.services import (
        compute_sms_body_hash,
        estimate_sms_segments,
        sanitize_sms_gsm7,
    )

    cleaned_template = sanitize_sms_gsm7(message_template).strip()
    if not cleaned_template:
        return {"ok": False, "error": "SMS message body cannot be empty."}
    if len(cleaned_template) > MAX_SMS_LENGTH:
        return {
            "ok": False,
            "error": f"SMS message exceeds the {MAX_SMS_LENGTH} character limit.",
        }

    requested_meds = list(
        dict.fromkeys(
            (m or "").strip().upper()
            for m in (medallions or [])
            if (m or "").strip()
        )
    )
    if not requested_meds:
        return {"ok": False, "error": "Select at least one medallion to text."}

    jc_cfg = JustCallSettings.get_solo()
    if not jc_cfg.is_enabled:
        return {
            "ok": False,
            "error": "JustCall SMS dispatch is currently disabled in Admin Settings.",
        }
    if not jc_cfg.is_configured:
        return {
            "ok": False,
            "error": "JustCall API credentials or From Number are not configured.",
        }

    data = get_at_risk_medallions_data(as_of=as_of)
    rows_by_med = {r["medallion_no"]: r for r in data["all_rows"]}

    sendable: list[dict] = []
    missing_phone_meds: list[str] = []
    unmatched_meds: list[str] = []
    seen_phones: set[str] = set()
    collapsed_duplicate_phones = 0
    total_est_segments = 0

    for med in requested_meds:
        row = rows_by_med.get(med)
        if row is None:
            unmatched_meds.append(med)
            continue
        if not row["has_phone"]:
            missing_phone_meds.append(med)
            continue
        phone = row["phone"]
        if phone in seen_phones:
            collapsed_duplicate_phones += 1
            continue
        seen_phones.add(phone)

        rendered = sanitize_sms_gsm7(
            render_at_risk_sms_template(cleaned_template, row)
        ).strip()[:MAX_SMS_LENGTH]
        if not rendered:
            continue
        seg_info = estimate_sms_segments(rendered, has_mms=False)
        segs = seg_info["segments"] or 1
        total_est_segments += segs
        sendable.append(
            {
                "medallion_no": row["medallion_no"],
                "hack_license": row["hack_license"],
                "driver_name": row["driver_name"],
                "phone": phone,
                "rendered_body": rendered,
                "body_hash": compute_sms_body_hash(rendered),
                "segment_count": segs,
            }
        )

    if not sendable:
        detail_parts: list[str] = []
        if missing_phone_meds:
            detail_parts.append(
                f"missing valid cell phone on {len(missing_phone_meds)} medallion(s): "
                + ", ".join(missing_phone_meds[:10])
            )
        if unmatched_meds:
            detail_parts.append(
                f"{len(unmatched_meds)} medallion(s) not found in active fleet"
            )
        reason = "; ".join(detail_parts) or "no valid recipients"
        return {"ok": False, "error": f"No SMS queued ({reason})."}

    max_per_job = int(jc_cfg.max_segments_per_job or 1200)
    if total_est_segments > max_per_job:
        return {
            "ok": False,
            "error": (
                f"Batch requires ~{total_est_segments} segments, exceeding the "
                f"per-job cap of {max_per_job}. Shorten the message or send a smaller selection."
            ),
        }

    today_ny = data["as_of"]
    label = f"At-Risk Balance Warning ({today_ny.isoformat()})"

    with transaction.atomic():
        job = SmsBatchJob.objects.create(
            label=label[:150],
            source=SmsBatchJob.Source.BATCH,
            message_template=cleaned_template,
            dedupe_by_phone=True,
            refresh_recipients_at_send=False,
            audience_spec={
                "mode": "medallions",
                "medallions": [item["medallion_no"] for item in sendable],
                "origin": "balances_at_risk",
            },
            status=SmsBatchJob.Status.QUEUED,
            total_count=len(sendable),
            estimated_segments=total_est_segments,
            created_by=actor,
        )
        SmsBatchRecipient.objects.bulk_create(
            [
                SmsBatchRecipient(
                    job=job,
                    medallion_no=item["medallion_no"],
                    hack_license=item["hack_license"],
                    driver_name=item["driver_name"],
                    phone=item["phone"],
                    rendered_body=item["rendered_body"],
                    body_hash=item["body_hash"],
                    segment_count=item["segment_count"],
                )
                for item in sendable
            ]
        )
        AuditLog.objects.create(
            actor=actor,
            module="balances",
            record_id=str(job.pk),
            action="AT_RISK_SMS_QUEUED",
            diff_json={
                "sms_job_id": job.pk,
                "label": label,
                "recipients_count": len(sendable),
                "estimated_segments": total_est_segments,
                "medallions": [item["medallion_no"] for item in sendable],
                "skipped_missing_phone": missing_phone_meds,
                "collapsed_duplicate_phones": collapsed_duplicate_phones,
            },
        )

    return {
        "ok": True,
        "job": job,
        "queued_count": len(sendable),
        "estimated_segments": total_est_segments,
        "missing_phone_meds": missing_phone_meds,
        "unmatched_meds": unmatched_meds,
        "collapsed_duplicate_phones": collapsed_duplicate_phones,
    }
