from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from apps.pos_mirror.models import PosDriver, PosDriverPreset

MEDALLION_LEASE_EXPENSE_TYPE_ID = 1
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
    return f"${amount:,.2f}"


def _format_lease_charge(preset: PosDriverPreset) -> tuple[str, str, str]:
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


def get_driver_lease_audit(as_of: date | None = None) -> dict:
    """
    Audit all primary active Bekman's drivers (pos_drivers.status_id = 0) strictly by
    their MEDALLION LEASE presets (pos_driver_presets.expense_type_id = 1).

    Flags ONLY preset-level pauses (pos_driver_presets.pause = True) — never pos_drivers.pause.
    Read-only against pos_mirror. No exemptions allowed.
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
    paused_drivers: list[dict] = []
    covered_drivers: list[dict] = []
    lease_type_counts: Counter[str] = Counter()

    for driver in primary_drivers:
        driver_presets = presets_by_driver.get(driver.driver_id, [])
        active_leases: list[PosDriverPreset] = []
        paused_leases: list[PosDriverPreset] = []
        expired_or_deleted_leases: list[PosDriverPreset] = []

        for preset in driver_presets:
            is_deleted = bool(preset.deleted)
            is_paused = bool(preset.pause)
            is_expired = preset.date_to is not None and preset.date_to.date() < today
            if not is_deleted and not is_paused and not is_expired:
                active_leases.append(preset)
            elif not is_deleted and is_paused:
                paused_leases.append(preset)
            else:
                expired_or_deleted_leases.append(preset)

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
        }

        if active_leases:
            primary_lease = _pick_primary_preset(active_leases)
            amount_formatted, per_type, lease_charge_display = _format_lease_charge(primary_lease)
            covered_drivers.append(
                {
                    **base_row,
                    "flag_category": "covered",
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
            amount_formatted, per_type, lease_charge_display = _format_lease_charge(primary_paused)
            paused_drivers.append(
                {
                    **base_row,
                    "flag_category": "paused",
                    "issue_category_label": "Paused Preset",
                    "issue_reason": "Lease Preset Paused",
                    "severity": "amber",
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
                    "amount": None,
                    "amount_formatted": "",
                    "per_type": "",
                    "lease_charge_display": "None",
                    "preset_note": "",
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
    paused_drivers.sort(key=_sort_key)
    covered_drivers.sort(key=_sort_key)
    flagged_drivers = missing_drivers + paused_drivers

    total_primary = len(primary_drivers)
    missing_count = len(missing_drivers)
    paused_count = len(paused_drivers)
    flagged_count = missing_count + paused_count
    covered_count = len(covered_drivers)
    coverage_pct = round((covered_count / total_primary) * 100) if total_primary else 100

    lease_type_breakdown = {
        key: lease_type_counts.get(key, 0) for key in LEASE_TYPE_FILTER_CHOICES
    }

    return {
        "flagged_drivers": flagged_drivers,
        "missing_drivers": missing_drivers,
        "paused_drivers": paused_drivers,
        "covered_drivers": covered_drivers,
        "total_primary": total_primary,
        "flagged_count": flagged_count,
        "missing_count": missing_count,
        "paused_count": paused_count,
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
        ]
    return filtered
