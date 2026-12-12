from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Trim, Upper

from apps.pos_mirror.models import PosDriver, PosDriverPreset, PosSavingsTransaction

SAVINGS_EXPENSE_TYPE_ID = 1101
ACTIVE_SAVINGS_DRIVER_STATUS_IDS = (0, 1)
BALANCE_FILTER_CHOICES = ("nonzero", "positive", "negative", "has_preset", "all")

ZERO = Decimal("0.00")


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR) on text cells."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def normalize_hack_license(raw: str | None) -> str:
    return (raw or "").strip().upper()


def format_currency(amount: Decimal | None) -> str:
    val = Decimal(amount) if amount is not None else ZERO
    if val < ZERO:
        return f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


def format_driver_status(status_id: int | None) -> tuple[str, str]:
    """Return (human_label, code) for Bekman's pos_drivers.status_id."""
    if status_id == 0:
        return "Active Primary", "primary"
    if status_id == 1:
        return "Secondary", "secondary"
    if status_id is None:
        return "Unknown", "unknown"
    return "Archived", "archived"


def normalize_to_weekly_amount(amount: Decimal | None, per_type: str | None) -> Decimal:
    """Normalize a savings preset amount into a weekly equivalent."""
    val = Decimal(amount) if amount is not None else ZERO
    if val <= ZERO:
        return ZERO
    pt = (per_type or "").strip().upper()
    if pt in ("DAILY", "DAY") or "DAILY" in pt:
        weekly = val * Decimal("7")
    elif "BI" in pt and "WEEK" in pt:
        weekly = val / Decimal("2")
    elif "MONTH" in pt:
        weekly = (val * Decimal("12")) / Decimal("52")
    else:
        weekly = val
    return weekly.quantize(Decimal("0.01"))


def _driver_priority(driver: PosDriver) -> tuple[int, int]:
    """Prefer Active Primary (0), then Secondary (1), then highest driver_id."""
    if driver.status_id == 0:
        rank = 0
    elif driver.status_id == 1:
        rank = 1
    else:
        rank = 2
    return (rank, -driver.driver_id)


def _build_driver_maps() -> tuple[dict[int, PosDriver], dict[str, PosDriver]]:
    """Load PosDriver rows indexed by driver_id and normalized hack_license."""
    by_id: dict[int, PosDriver] = {}
    by_hack: dict[str, PosDriver] = {}
    for driver in PosDriver.objects.all():
        by_id[driver.driver_id] = driver
        hack = normalize_hack_license(driver.hack_license)
        if not hack:
            continue
        existing = by_hack.get(hack)
        if existing is None or _driver_priority(driver) < _driver_priority(existing):
            by_hack[hack] = driver
    return by_id, by_hack


def _driver_display_name(driver: PosDriver | None, fallback_name: str | None = None) -> str:
    if driver is not None:
        name = driver.full_name or (driver.nickname or "").strip()
        if name:
            return name
    cleaned_fallback = " ".join((fallback_name or "").split())
    return cleaned_fallback or "Unnamed Driver"


def _query_active_savings_presets(
    drivers_by_id: dict[int, PosDriver],
) -> tuple[list[dict], dict[str, dict], int, Decimal]:
    """
    Query active savings presets (expense_type_id=1101, not paused, not deleted)
    joined to PosDriver where status_id IN (0, 1).
    """
    eligible_driver_ids = [
        d_id
        for d_id, drv in drivers_by_id.items()
        if drv.status_id in ACTIVE_SAVINGS_DRIVER_STATUS_IDS
    ]
    if not eligible_driver_ids:
        return [], {}, 0, ZERO

    raw_presets = (
        PosDriverPreset.objects.filter(
            expense_type_id=SAVINGS_EXPENSE_TYPE_ID,
            driver_id__in=eligible_driver_ids,
        )
        .filter(Q(pause=False) | Q(pause__isnull=True))
        .filter(Q(deleted=False) | Q(deleted__isnull=True))
        .order_by("driver_preset_id")
    )

    active_presets: list[dict] = []
    preset_totals_by_hack: dict[str, Decimal] = defaultdict(lambda: ZERO)
    preset_notes_by_hack: dict[str, list[str]] = defaultdict(list)
    preset_driver_ids_with_amount: set[int] = set()
    weekly_incoming = ZERO

    for preset in raw_presets:
        driver = drivers_by_id.get(preset.driver_id)
        if driver is None:
            continue
        amount = Decimal(preset.amount or 0).quantize(Decimal("0.01"))
        weekly_amount = normalize_to_weekly_amount(amount, preset.per_type)
        hack = normalize_hack_license(driver.hack_license)
        status_label, status_code = format_driver_status(driver.status_id)
        driver_name = _driver_display_name(driver)
        medallion_no = (driver.medallion_no or "").strip()
        per_type = (preset.per_type or "").strip() or "WEEKLY"
        note = (preset.note or "").strip()

        if amount > ZERO:
            preset_driver_ids_with_amount.add(driver.driver_id)
            weekly_incoming += weekly_amount
            if hack:
                preset_totals_by_hack[hack] += weekly_amount
                if note:
                    preset_notes_by_hack[hack].append(note)

        active_presets.append(
            {
                "driver_name": driver_name,
                "hack_license": hack,
                "medallion_no": medallion_no,
                "status_label": status_label,
                "status_code": status_code,
                "amount": amount,
                "amount_formatted": format_currency(amount),
                "weekly_amount": weekly_amount,
                "weekly_amount_formatted": format_currency(weekly_amount),
                "per_type": per_type,
                "note": note,
            }
        )

    active_presets.sort(
        key=lambda row: (
            -row["weekly_amount"],
            row["driver_name"].lower(),
            row["hack_license"],
        )
    )

    preset_by_hack: dict[str, dict] = {}
    for hack, total_weekly in preset_totals_by_hack.items():
        preset_by_hack[hack] = {
            "weekly_amount": total_weekly.quantize(Decimal("0.01")),
            "weekly_amount_formatted": format_currency(total_weekly),
            "note": "; ".join(preset_notes_by_hack.get(hack, [])),
        }

    return (
        active_presets,
        preset_by_hack,
        len(preset_driver_ids_with_amount),
        weekly_incoming.quantize(Decimal("0.01")),
    )


def get_driver_savings_summary() -> dict:
    """
    Compute read-only Driver Savings executive KPIs, balances grouped by normalized
    hack_license, negative savings alerts, and active savings presets.
    """
    drivers_by_id, drivers_by_hack = _build_driver_maps()
    (
        active_presets,
        preset_by_hack,
        drivers_with_presets,
        weekly_incoming,
    ) = _query_active_savings_presets(drivers_by_id)

    tx_aggregates = (
        PosSavingsTransaction.objects.exclude(hack_license__isnull=True)
        .annotate(norm_hack=Upper(Trim("hack_license")))
        .exclude(norm_hack="")
        .values("norm_hack")
        .annotate(
            balance=Sum("amount"),
            tx_count=Count("id"),
            last_tx_date=Max("transaction_date"),
            tx_driver_name=Max("driver_name"),
        )
    )

    rows_by_hack: dict[str, dict] = {}
    for agg in tx_aggregates:
        hack = agg["norm_hack"]
        balance = Decimal(agg["balance"] or 0).quantize(Decimal("0.01"))
        driver = drivers_by_hack.get(hack)
        status_label, status_code = format_driver_status(
            driver.status_id if driver is not None else None
        )
        preset_info = preset_by_hack.get(hack)
        rows_by_hack[hack] = {
            "hack_license": hack,
            "driver_name": _driver_display_name(driver, agg.get("tx_driver_name")),
            "medallion_no": (driver.medallion_no or "").strip() if driver else "",
            "status_label": status_label,
            "status_code": status_code,
            "balance": balance,
            "balance_formatted": format_currency(balance),
            "tx_count": int(agg["tx_count"] or 0),
            "last_tx_date": agg["last_tx_date"],
            "has_preset": preset_info is not None,
            "active_preset_amount": preset_info["weekly_amount"] if preset_info else None,
            "active_preset_display": (
                f"{preset_info['weekly_amount_formatted']} / wk" if preset_info else ""
            ),
        }

    # Include active-preset drivers with $0.00 balance and no transactions yet so
    # the "Has Preset" filter on All Balances reflects every enrolled driver.
    for hack, preset_info in preset_by_hack.items():
        if hack in rows_by_hack:
            continue
        driver = drivers_by_hack.get(hack)
        status_label, status_code = format_driver_status(
            driver.status_id if driver is not None else None
        )
        rows_by_hack[hack] = {
            "hack_license": hack,
            "driver_name": _driver_display_name(driver),
            "medallion_no": (driver.medallion_no or "").strip() if driver else "",
            "status_label": status_label,
            "status_code": status_code,
            "balance": ZERO,
            "balance_formatted": format_currency(ZERO),
            "tx_count": 0,
            "last_tx_date": None,
            "has_preset": True,
            "active_preset_amount": preset_info["weekly_amount"],
            "active_preset_display": f"{preset_info['weekly_amount_formatted']} / wk",
        }

    all_balances = list(rows_by_hack.values())
    all_balances.sort(
        key=lambda row: (
            -row["balance"],
            row["driver_name"].lower(),
            row["hack_license"],
        )
    )

    negative_drivers = [row for row in all_balances if row["balance"] < ZERO]
    negative_drivers.sort(
        key=lambda row: (
            row["balance"],  # most negative first
            row["driver_name"].lower(),
            row["hack_license"],
        )
    )

    positive_drivers = [row for row in all_balances if row["balance"] > ZERO]
    drivers_with_savings = len(positive_drivers)
    total_balance = sum((row["balance"] for row in positive_drivers), ZERO).quantize(
        Decimal("0.01")
    )
    negative_exposure = sum((row["balance"] for row in negative_drivers), ZERO).quantize(
        Decimal("0.01")
    )
    net_total_balance = (total_balance + negative_exposure).quantize(Decimal("0.01"))
    avg_savings_balance = (
        (total_balance / Decimal(drivers_with_savings)).quantize(Decimal("0.01"))
        if drivers_with_savings > 0
        else ZERO
    )

    return {
        "negative_drivers": negative_drivers,
        "all_balances": all_balances,
        "active_presets": active_presets,
        "negative_count": len(negative_drivers),
        "negative_exposure": negative_exposure,
        "negative_exposure_formatted": format_currency(negative_exposure),
        "negative_exposure_abs_formatted": format_currency(abs(negative_exposure)),
        "drivers_with_presets": drivers_with_presets,
        "weekly_incoming": weekly_incoming,
        "weekly_incoming_formatted": format_currency(weekly_incoming),
        "drivers_with_savings": drivers_with_savings,
        "total_balance": total_balance,
        "total_balance_formatted": format_currency(total_balance),
        "net_total_balance": net_total_balance,
        "net_total_balance_formatted": format_currency(net_total_balance),
        "has_net_difference": net_total_balance != total_balance,
        "avg_savings_balance": avg_savings_balance,
        "avg_savings_balance_formatted": format_currency(avg_savings_balance),
        "total_accounts_count": len(all_balances),
        "nonzero_count": sum(1 for row in all_balances if row["balance"] != ZERO),
        "preset_rows_count": len(active_presets),
    }


def filter_balance_rows(
    rows: list[dict],
    *,
    query: str = "",
    balance_filter: str = "nonzero",
) -> list[dict]:
    """Filter savings balance rows by balance bucket and search query."""
    f = (balance_filter or "nonzero").strip().lower()
    if f == "nonzero":
        filtered = [r for r in rows if r["balance"] != ZERO]
    elif f == "positive":
        filtered = [r for r in rows if r["balance"] > ZERO]
    elif f == "negative":
        filtered = [r for r in rows if r["balance"] < ZERO]
    elif f == "has_preset":
        filtered = [r for r in rows if r["has_preset"]]
    else:
        filtered = list(rows)

    q = (query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in r["driver_name"].lower()
            or q in r["hack_license"].lower()
            or q in r["medallion_no"].lower()
        ]
    return filtered


def filter_preset_rows(rows: list[dict], *, query: str = "") -> list[dict]:
    """Filter active savings preset rows by search query."""
    q = (query or "").strip().lower()
    if not q:
        return list(rows)
    return [
        r
        for r in rows
        if q in r["driver_name"].lower()
        or q in r["hack_license"].lower()
        or q in r["medallion_no"].lower()
        or q in r["note"].lower()
    ]


def parse_optional_date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def get_hack_savings_ledger(
    hack_license: str,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict:
    """
    Build the full chronological savings ledger with computed running balance for a
    single hack license, enriched with current PosDriver profile and active savings preset.
    """
    norm_hack = normalize_hack_license(hack_license)

    # Find matching driver (preferring Active Primary -> Secondary -> highest driver_id)
    matching_drivers = list(
        PosDriver.objects.exclude(hack_license__isnull=True)
        .annotate(norm_hack=Upper(Trim("hack_license")))
        .filter(norm_hack=norm_hack)
    )
    driver = min(matching_drivers, key=_driver_priority) if matching_drivers else None

    # Active savings preset for any matching active/secondary driver record
    active_preset = None
    active_driver_ids = [
        d.driver_id for d in matching_drivers if d.status_id in ACTIVE_SAVINGS_DRIVER_STATUS_IDS
    ]
    if active_driver_ids:
        preset_rows = list(
            PosDriverPreset.objects.filter(
                expense_type_id=SAVINGS_EXPENSE_TYPE_ID,
                driver_id__in=active_driver_ids,
            )
            .filter(Q(pause=False) | Q(pause__isnull=True))
            .filter(Q(deleted=False) | Q(deleted__isnull=True))
            .order_by("driver_preset_id")
        )
        weekly_total = ZERO
        notes: list[str] = []
        per_types: list[str] = []
        for p in preset_rows:
            amt = Decimal(p.amount or 0).quantize(Decimal("0.01"))
            if amt > ZERO:
                weekly_total += normalize_to_weekly_amount(amt, p.per_type)
                pt = (p.per_type or "").strip() or "WEEKLY"
                if pt not in per_types:
                    per_types.append(pt)
                if p.note and p.note.strip():
                    notes.append(p.note.strip())
        if weekly_total > ZERO:
            active_preset = {
                "weekly_amount": weekly_total.quantize(Decimal("0.01")),
                "weekly_amount_formatted": format_currency(weekly_total),
                "per_type": ", ".join(per_types) or "WEEKLY",
                "note": "; ".join(notes),
            }

    all_tx = list(
        PosSavingsTransaction.objects.exclude(hack_license__isnull=True)
        .annotate(norm_hack=Upper(Trim("hack_license")))
        .filter(norm_hack=norm_hack)
        .order_by("transaction_date", "id")
    )

    running = ZERO
    opening_balance = ZERO
    filtered_transactions: list[dict] = []
    period_deposits = ZERO
    period_withdrawals = ZERO
    fallback_tx_name: str | None = None

    for tx in all_tx:
        if tx.driver_name and tx.driver_name.strip():
            fallback_tx_name = tx.driver_name.strip()
        amt = Decimal(tx.amount or 0).quantize(Decimal("0.01"))
        tx_date = tx.transaction_date.date() if tx.transaction_date else None

        before_range = date_from is not None and tx_date is not None and tx_date < date_from
        after_range = date_to is not None and tx_date is not None and tx_date > date_to

        running = (running + amt).quantize(Decimal("0.01"))

        if before_range:
            opening_balance = running
            continue
        if after_range:
            continue

        if amt > ZERO:
            period_deposits += amt
        elif amt < ZERO:
            period_withdrawals += amt

        filtered_transactions.append(
            {
                "transaction_date": tx.transaction_date,
                "receipt_id": (tx.receipt_id or "").strip(),
                "amount": amt,
                "amount_formatted": format_currency(amt),
                "is_deposit": amt > ZERO,
                "is_withdrawal": amt < ZERO,
                "tx_type": "Deposit" if amt >= ZERO else "Withdrawal",
                "running_balance": running,
                "running_balance_formatted": format_currency(running),
            }
        )

    current_balance = running
    closing_balance = (
        filtered_transactions[-1]["running_balance"]
        if filtered_transactions
        else opening_balance
    )
    status_label, status_code = format_driver_status(
        driver.status_id if driver is not None else None
    )

    return {
        "found": driver is not None or len(all_tx) > 0,
        "hack_license": norm_hack,
        "driver_name": _driver_display_name(driver, fallback_tx_name),
        "medallion_no": (driver.medallion_no or "").strip() if driver else "",
        "status_label": status_label,
        "status_code": status_code,
        "active_preset": active_preset,
        "transactions": filtered_transactions,
        "total_tx_count": len(all_tx),
        "filtered_tx_count": len(filtered_transactions),
        "date_from": date_from,
        "date_to": date_to,
        "is_date_filtered": date_from is not None or date_to is not None,
        "opening_balance": opening_balance,
        "opening_balance_formatted": format_currency(opening_balance),
        "period_deposits": period_deposits.quantize(Decimal("0.01")),
        "period_deposits_formatted": format_currency(period_deposits),
        "period_withdrawals": period_withdrawals.quantize(Decimal("0.01")),
        "period_withdrawals_formatted": format_currency(period_withdrawals),
        "closing_balance": closing_balance,
        "closing_balance_formatted": format_currency(closing_balance),
        "current_balance": current_balance,
        "current_balance_formatted": format_currency(current_balance),
    }
