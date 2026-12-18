from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.db.models.functions import Trim, Upper
from django.utils import timezone

from apps.balances.models import (
    WeeklyBalanceEntry,
    WeeklyBalanceSheet,
    format_week_title,
)
from apps.core.context_processors import SYNC_FRESHNESS_THRESHOLD_MINUTES
from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverBalance,
    PosDriverLiveMetric,
    PosSavingsTransaction,
    PosSyncHeartbeat,
)

ZERO = Decimal("0.00")
LEASE_TYPE_FILTER_CHOICES = ("DOV", "WKLY", "MANAGER", "MOD")
STATUS_FILTER_CHOICES = ("all", "open", "paid_full", "cc_covering", "not_covered")
MIN_OWED_PRESETS = (Decimal("150.00"), Decimal("300.00"), Decimal("500.00"))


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
