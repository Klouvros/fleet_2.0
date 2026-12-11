from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from apps.pos_mirror.models import PosDriver, PosDriverPreset

MEDALLION_LEASE_EXPENSE_TYPE_ID = 1
LEASE_TYPE_FILTER_CHOICES = ("DOV", "WKLY", "MANAGER", "MOD")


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
    return f"${amount:,.2f}"


def get_driver_lease_audit(as_of: date | None = None) -> dict:
    """
    Audit all primary active Bekman's drivers (pos_drivers.status_id = 0) against
    MEDALLION LEASE presets (pos_driver_presets.expense_type_id = 1).

    Read-only against pos_mirror. No exemptions allowed.
    Returns 1-to-1 consistent lists and summary counts for /ops/driver-audit/ and /ops/.
    """
    today = as_of or timezone.localdate()

    primary_drivers = list(PosDriver.objects.primary_active())
    driver_ids = [d.driver_id for d in primary_drivers]

    presets_by_driver: dict[int, list[PosDriverPreset]] = defaultdict(list)
    if driver_ids:
        lease_presets = PosDriverPreset.objects.filter(
            expense_type_id=MEDALLION_LEASE_EXPENSE_TYPE_ID,
            driver_id__in=driver_ids,
        ).order_by("driver_preset_id")
        for preset in lease_presets:
            presets_by_driver[preset.driver_id].append(preset)

    missing_drivers: list[dict] = []
    covered_drivers: list[dict] = []
    lease_type_counts: Counter[str] = Counter()

    for driver in primary_drivers:
        driver_presets = presets_by_driver.get(driver.driver_id, [])
        active_leases: list[PosDriverPreset] = []
        inactive_leases: list[PosDriverPreset] = []

        for preset in driver_presets:
            is_deleted = bool(preset.deleted)
            is_paused = bool(preset.pause)
            is_expired = preset.date_to is not None and preset.date_to.date() < today
            if not is_deleted and not is_paused and not is_expired:
                active_leases.append(preset)
            else:
                inactive_leases.append(preset)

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
        is_driver_paused = driver.pause == 1

        lease_type_counts[lease_type_code] += 1

        base_row = {
            "driver_name": driver_name,
            "first_name": (driver.first_name or "").strip(),
            "last_name": (driver.last_name or "").strip(),
            "hack_license": hack_license,
            "medallion_no": medallion_no,
            "lease_type": lease_type_display,
            "lease_type_code": lease_type_code,
            "date_hire": driver.date_hire,
            "is_driver_paused": is_driver_paused,
        }

        if not active_leases:
            if not inactive_leases:
                issue_reason = "No Medallion Lease Preset"
            else:
                non_deleted = [p for p in inactive_leases if not bool(p.deleted)]
                if any(bool(p.pause) for p in non_deleted):
                    issue_reason = "Lease Preset Paused"
                elif any(p.date_to is not None and p.date_to.date() < today for p in non_deleted):
                    issue_reason = "Lease Preset Expired"
                elif any(bool(p.pause) for p in inactive_leases):
                    issue_reason = "Lease Preset Paused"
                elif any(p.date_to is not None and p.date_to.date() < today for p in inactive_leases):
                    issue_reason = "Lease Preset Expired"
                else:
                    issue_reason = "Lease Preset Deleted"

            missing_drivers.append(
                {
                    **base_row,
                    "issue_reason": issue_reason,
                }
            )
        else:
            primary_lease = max(
                active_leases,
                key=lambda p: (
                    p.date_from.date() if p.date_from is not None else date.min,
                    p.driver_preset_id,
                ),
            )
            per_type = (primary_lease.per_type or "").strip()
            amount_formatted = _format_currency(primary_lease.amount)
            lease_charge_display = (
                f"{amount_formatted} / {per_type}" if per_type else amount_formatted
            )

            covered_drivers.append(
                {
                    **base_row,
                    "amount": primary_lease.amount,
                    "amount_formatted": amount_formatted,
                    "per_type": per_type,
                    "lease_charge_display": lease_charge_display,
                    "date_from": primary_lease.date_from,
                    "active_lease_count": len(active_leases),
                }
            )

    def _sort_key(item: dict):
        med = item["medallion_no"]
        return (
            med == "",
            med.upper(),
            item["last_name"].lower(),
            item["first_name"].lower(),
        )

    missing_drivers.sort(key=_sort_key)
    covered_drivers.sort(key=_sort_key)

    total_primary = len(primary_drivers)
    missing_count = len(missing_drivers)
    covered_count = len(covered_drivers)
    coverage_pct = round((covered_count / total_primary) * 100) if total_primary else 100

    lease_type_breakdown = {
        key: lease_type_counts.get(key, 0) for key in LEASE_TYPE_FILTER_CHOICES
    }

    return {
        "missing_drivers": missing_drivers,
        "covered_drivers": covered_drivers,
        "total_primary": total_primary,
        "missing_count": missing_count,
        "covered_count": covered_count,
        "coverage_pct": coverage_pct,
        "lease_type_breakdown": lease_type_breakdown,
    }


def filter_audit_rows(
    rows: list[dict],
    *,
    query: str = "",
    lease_type: str = "",
) -> list[dict]:
    """Filter driver audit rows by search query (name, hack license, medallion) and lease type."""
    filtered = rows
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
        ]
    return filtered
