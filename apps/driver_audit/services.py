from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from apps.pos_mirror.models import PosDriver, PosDriverPreset

MEDALLION_LEASE_EXPENSE_TYPE_ID = 1
ACTIVE_DRIVER_STATUS_IDS = (0, 1)
LEASE_TYPE_FILTER_CHOICES = ("DOV", "WKLY", "MANAGER", "MOD")
ISSUE_FILTER_CHOICES = ("all", "missing", "paused")


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR) on string cells."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def normalize_lease_type(raw_txt: str | None) -> str:
    """Normalize Bekman's lease_type_txt into standard buckets (DOV, WKLY, MANAGER, MOD)."""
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


def _format_currency(amount: Decimal | None) -> str:
    if amount is None:
        return "$0.00"
    val = Decimal(amount)
    if val < 0:
        return f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


def _format_preset_charge(preset: PosDriverPreset) -> tuple[str, str, str]:
    per_type = (preset.per_type or "").strip()
    amount_formatted = _format_currency(preset.amount)
    charge_display = f"{amount_formatted} / {per_type}" if per_type else amount_formatted
    return amount_formatted, per_type, charge_display


def _pick_primary_preset(presets: list[PosDriverPreset]) -> PosDriverPreset:
    return max(
        presets,
        key=lambda p: (
            p.date_from.date() if p.date_from is not None else date.min,
            p.driver_preset_id,
        ),
    )


def _driver_base_row(driver: PosDriver) -> dict:
    driver_name = (
        driver.full_name
        or (driver.nickname or "").strip()
        or "Unnamed Driver"
    )
    medallion_no = (driver.medallion_no or "").strip()
    hack_license = (driver.hack_license or "").strip()
    lease_type_raw = (driver.lease_type_txt or "").strip()
    lease_type_code = normalize_lease_type(lease_type_raw)
    lease_type_display = lease_type_raw or lease_type_code
    status_label = "Primary" if driver.status_id == 0 else "Secondary"

    return {
        "driver_name": driver_name,
        "first_name": (driver.first_name or "").strip(),
        "last_name": (driver.last_name or "").strip(),
        "driver_status_label": status_label,
        "hack_license": hack_license,
        "medallion_no": medallion_no,
        "lease_type": lease_type_display,
        "lease_type_code": lease_type_code,
        "date_hire": driver.date_hire,
    }


def get_driver_lease_audit(as_of: date | None = None) -> dict:
    """
    Read-only Bekman's Driver Lease & Preset Audit:
    1. Missing Medallion Lease: checks every primary active driver (status_id = 0)
       for an active, unpaused, non-deleted MEDALLION LEASE preset (expense_type_id = 1).
    2. Paused Presets (All Types): flags every non-deleted paused preset
       (pos_driver_presets.pause = True) of ANY expense_type_id (including negative
       discounts) belonging to active primary or secondary drivers (status_id IN (0, 1)).

    Flags ONLY preset-level pauses (pos_driver_presets.pause = True) — never pos_drivers.pause.
    """
    today = as_of or timezone.localdate()

    active_drivers = list(
        PosDriver.objects.filter(status_id__in=ACTIVE_DRIVER_STATUS_IDS)
    )
    drivers_by_id = {d.driver_id: d for d in active_drivers}
    primary_drivers = [d for d in active_drivers if d.status_id == 0]

    presets_by_driver: dict[int, list[PosDriverPreset]] = defaultdict(list)
    if drivers_by_id:
        all_presets = PosDriverPreset.objects.filter(
            driver_id__in=drivers_by_id.keys(),
        ).order_by("driver_preset_id")
        for preset in all_presets:
            presets_by_driver[preset.driver_id].append(preset)

    missing_drivers: list[dict] = []
    covered_drivers: list[dict] = []
    lease_type_counts: Counter[str] = Counter()

    # 1. Audit Medallion Lease coverage for Primary Active Drivers (status_id = 0)
    for driver in primary_drivers:
        driver_presets = presets_by_driver.get(driver.driver_id, [])
        lease_presets = [
            p for p in driver_presets if p.expense_type_id == MEDALLION_LEASE_EXPENSE_TYPE_ID
        ]

        active_leases: list[PosDriverPreset] = []
        paused_leases: list[PosDriverPreset] = []
        expired_or_deleted_leases: list[PosDriverPreset] = []

        for preset in lease_presets:
            is_deleted = bool(preset.deleted)
            is_paused = bool(preset.pause)
            is_expired = preset.date_to is not None and preset.date_to.date() < today
            if not is_deleted and not is_paused and not is_expired:
                active_leases.append(preset)
            elif not is_deleted and is_paused:
                paused_leases.append(preset)
            else:
                expired_or_deleted_leases.append(preset)

        base_row = _driver_base_row(driver)
        lease_type_counts[base_row["lease_type_code"]] += 1

        if active_leases:
            primary_lease = _pick_primary_preset(active_leases)
            amount_formatted, per_type, lease_charge_display = _format_preset_charge(primary_lease)
            covered_drivers.append(
                {
                    **base_row,
                    "flag_category": "covered",
                    "preset_type": (primary_lease.expense_type or "MEDALLION LEASE").strip(),
                    "amount": primary_lease.amount,
                    "amount_formatted": amount_formatted,
                    "per_type": per_type,
                    "lease_charge_display": lease_charge_display,
                    "date_from": primary_lease.date_from,
                    "active_lease_count": len(active_leases),
                }
            )
        elif paused_leases:
            primary_paused = _pick_primary_preset(paused_leases)
            amount_formatted, per_type, lease_charge_display = _format_preset_charge(primary_paused)
            missing_drivers.append(
                {
                    **base_row,
                    "flag_category": "missing",
                    "issue_category_label": "Missing Lease",
                    "issue_reason": "Medallion Lease Preset Paused",
                    "severity": "red",
                    "is_medallion_lease": True,
                    "has_paused_medallion_lease": True,
                    "preset_type": (primary_paused.expense_type or "MEDALLION LEASE").strip(),
                    "amount": primary_paused.amount,
                    "amount_formatted": amount_formatted,
                    "per_type": per_type,
                    "lease_charge_display": lease_charge_display,
                    "preset_note": (primary_paused.note or "").strip(),
                }
            )
        else:
            if any(not bool(p.deleted) for p in expired_or_deleted_leases):
                issue_reason = "Lease Preset Expired"
            elif any(bool(p.deleted) for p in expired_or_deleted_leases):
                issue_reason = "Lease Preset Deleted"
            else:
                issue_reason = "No Medallion Lease Preset"

            missing_drivers.append(
                {
                    **base_row,
                    "flag_category": "missing",
                    "issue_category_label": "Missing Lease",
                    "issue_reason": issue_reason,
                    "severity": "red",
                    "is_medallion_lease": True,
                    "has_paused_medallion_lease": False,
                    "preset_type": "",
                    "amount": None,
                    "amount_formatted": "",
                    "per_type": "",
                    "lease_charge_display": "None",
                    "preset_note": "",
                }
            )

    # 2. Audit ALL Paused Presets (any expense_type_id, any amount) for Active Drivers (status_id IN (0, 1))
    paused_presets: list[dict] = []
    paused_driver_ids: set[int] = set()

    for driver in active_drivers:
        driver_presets = presets_by_driver.get(driver.driver_id, [])
        base_row = None
        for preset in driver_presets:
            if bool(preset.deleted) or not bool(preset.pause):
                continue
            if base_row is None:
                base_row = _driver_base_row(driver)
            paused_driver_ids.add(driver.driver_id)

            is_medallion_lease = preset.expense_type_id == MEDALLION_LEASE_EXPENSE_TYPE_ID
            amount_formatted, per_type, charge_display = _format_preset_charge(preset)
            preset_type = (preset.expense_type or "").strip() or f"Expense #{preset.expense_type_id}"

            paused_presets.append(
                {
                    **base_row,
                    "flag_category": "paused",
                    "issue_category_label": "Paused Preset",
                    "issue_reason": (
                        "Lease Preset Paused" if is_medallion_lease else "Paused Preset"
                    ),
                    "severity": "red" if is_medallion_lease else "amber",
                    "is_medallion_lease": is_medallion_lease,
                    "preset_type": preset_type,
                    "amount": preset.amount,
                    "amount_formatted": amount_formatted,
                    "per_type": per_type,
                    "lease_charge_display": charge_display,
                    "preset_note": (preset.note or "").strip(),
                }
            )

    def _row_sort_key(item: dict):
        med = item["medallion_no"]
        return (
            0 if item.get("severity") == "red" else 1,
            0 if item.get("flag_category") == "missing" else 1,
            med == "",
            med.upper(),
            item["last_name"].lower(),
            item["first_name"].lower(),
            (item.get("preset_type") or "").lower(),
        )

    def _covered_sort_key(item: dict):
        med = item["medallion_no"]
        return (
            med == "",
            med.upper(),
            item["last_name"].lower(),
            item["first_name"].lower(),
        )

    missing_drivers.sort(key=_row_sort_key)
    paused_presets.sort(key=_row_sort_key)
    covered_drivers.sort(key=_covered_sort_key)

    # Deduplicate combined flagged list: exclude missing_drivers rows already represented
    # as red "Lease Preset Paused" rows in paused_presets so no paused Medallion Lease is doubled.
    non_paused_missing = [
        row for row in missing_drivers if not row.get("has_paused_medallion_lease")
    ]
    flagged_items = sorted(non_paused_missing + paused_presets, key=_row_sort_key)

    total_primary = len(primary_drivers)
    missing_count = len(missing_drivers)
    paused_presets_count = len(paused_presets)
    paused_drivers_count = len(paused_driver_ids)
    flagged_count = len(flagged_items)
    covered_count = len(covered_drivers)
    coverage_pct = round((covered_count / total_primary) * 100) if total_primary else 100

    lease_type_breakdown = {
        key: lease_type_counts.get(key, 0) for key in LEASE_TYPE_FILTER_CHOICES
    }

    return {
        "flagged_items": flagged_items,
        "flagged_drivers": flagged_items,
        "missing_drivers": missing_drivers,
        "paused_presets": paused_presets,
        "paused_drivers": paused_presets,
        "covered_drivers": covered_drivers,
        "total_primary": total_primary,
        "flagged_count": flagged_count,
        "missing_count": missing_count,
        "paused_presets_count": paused_presets_count,
        "paused_drivers_count": paused_drivers_count,
        "paused_count": paused_presets_count,
        "covered_count": covered_count,
        "coverage_pct": coverage_pct,
        "lease_type_breakdown": lease_type_breakdown,
    }


def filter_audit_rows(
    rows: list[dict],
    *,
    query: str = "",
    lease_type: str = "",
    issue: str = "",
) -> list[dict]:
    """Filter driver audit rows by issue category, lease type, and search query."""
    filtered = rows

    issue_norm = (issue or "").strip().lower()
    if issue_norm in ("missing", "paused"):
        filtered = [r for r in filtered if r.get("flag_category") == issue_norm]

    lt = (lease_type or "").strip().upper()
    if lt and lt in LEASE_TYPE_FILTER_CHOICES:
        filtered = [r for r in filtered if r["lease_type_code"] == lt]

    q = (query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in r["driver_name"].lower()
            or q in r["hack_license"].lower()
            or q in r["medallion_no"].lower()
            or q in (r.get("preset_type") or "").lower()
            or q in (r.get("preset_note") or "").lower()
        ]
    return filtered
