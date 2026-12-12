import re
from collections import defaultdict

from django.db.models import Q

from apps.driver_requests.models import DriverChangeItem, DriverChangeRequest
from apps.pos_mirror.models import PosDriver, PosMedallion


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection on CSV exports."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def open_requests_q() -> Q:
    """Filter matching open non-cancelled requests with at least 1 unchecked fulfillment step."""
    return Q(is_cancelled=False) & (
        Q(bekmans_done=False)
        | Q(curb_done=False)
        | Q(charged_done=False)
        | Q(hic_done=False)
    )


def completed_requests_q() -> Q:
    """Filter matching completed non-cancelled requests with all 4 fulfillment steps checked."""
    return Q(
        is_cancelled=False,
        bekmans_done=True,
        curb_done=True,
        charged_done=True,
        hic_done=True,
    )


def _driver_priority_key(driver: PosDriver) -> tuple:
    if driver.status_id == 0:
        rank = 0
    elif driver.status_id == 1:
        rank = 1
    else:
        rank = 2
    hire_ts = driver.date_hire.timestamp() if driver.date_hire else -1e15
    return (rank, -hire_ts, -driver.driver_id)


def lookup_medallion_drivers(medallion_no: str) -> dict:
    """
    Read-only lookup against pos_mirror.pos_medallions and pos_mirror.pos_drivers.
    Never exposes raw driver_id or owner_id.
    """
    med = (medallion_no or "").strip().upper()
    if not med:
        return {
            "found": False,
            "is_active_medallion": False,
            "medallion_no": "",
            "active_count": 0,
            "drivers": [],
        }

    active_med_exists = PosMedallion.objects.active().filter(
        medallion_no__iexact=med
    ).exists()
    any_med_exists = active_med_exists or PosMedallion.objects.filter(
        medallion_no__iexact=med
    ).exists()

    active_drivers_qs = (
        PosDriver.objects.filter(
            medallion_no__iexact=med,
            status_id__in=[0, 1],
        )
        .order_by("status_id", "last_name", "first_name")
    )

    drivers = []
    for drv in active_drivers_qs:
        full_name = (drv.full_name or "").strip() or (drv.nickname or "").strip() or "Unnamed Driver"
        drivers.append(
            {
                "full_name": full_name,
                "hack_license": (drv.hack_license or "").strip().upper(),
                "role_label": "Primary" if drv.status_id == 0 else "Secondary",
                "lease_type": (drv.lease_type_txt or "").strip(),
            }
        )

    return {
        "found": bool(any_med_exists or drivers),
        "is_active_medallion": bool(active_med_exists),
        "medallion_no": med,
        "active_count": len(drivers),
        "drivers": drivers,
    }


def lookup_driver_profile(hack_license: str) -> dict:
    """
    Read-only lookup against pos_mirror.pos_drivers by hack license.
    Prioritizes status_id=0 (Primary) > status_id=1 (Secondary) > inactive.
    Never exposes raw driver_id.
    """
    raw = (hack_license or "").strip()
    if not raw:
        return {
            "has_bekmans_profile": False,
            "hack_license": "",
            "full_name": "",
            "status_label": "",
            "current_medallion": "",
            "lease_type": "",
        }

    compact = re.sub(r"[\s\-]+", "", raw)
    query = Q(hack_license__iexact=raw)
    if compact and compact.lower() != raw.lower():
        query |= Q(hack_license__iexact=compact)

    matches = list(PosDriver.objects.filter(query))
    if not matches:
        return {
            "has_bekmans_profile": False,
            "hack_license": raw.upper(),
            "full_name": "",
            "status_label": "New Driver — Not in Bekman's Yet",
            "current_medallion": "",
            "lease_type": "",
        }

    matches.sort(key=_driver_priority_key)
    best = matches[0]
    if best.status_id == 0:
        status_label = "Active Primary"
    elif best.status_id == 1:
        status_label = "Active Secondary"
    else:
        status_label = "Former / Inactive"

    return {
        "has_bekmans_profile": True,
        "hack_license": (best.hack_license or raw).strip().upper(),
        "full_name": (best.full_name or "").strip() or (best.nickname or "").strip(),
        "status_label": status_label,
        "current_medallion": (best.medallion_no or "").strip().upper(),
        "lease_type": (best.lease_type_txt or "").strip(),
    }


def build_item_snapshot_kwargs(
    *,
    action: str,
    hack_license: str,
    sort_order: int,
    fallback_name: str = "",
) -> dict:
    profile = lookup_driver_profile(hack_license)
    name = profile["full_name"] or (fallback_name or "").strip()
    return {
        "action": action,
        "hack_license": profile["hack_license"] or (hack_license or "").strip().upper(),
        "driver_name_snapshot": name,
        "has_bekmans_profile_snapshot": bool(profile["has_bekmans_profile"]),
        "current_medallion_snapshot": profile["current_medallion"],
        "sort_order": sort_order,
    }


def enrich_requests_with_live_bekmans(requests_list: list[DriverChangeRequest]) -> list[DriverChangeRequest]:
    """
    Bulk-load active PosDriver rows (status_id IN (0, 1)) for all medallions and hack licenses
    in requests_list (zero N+1 queries) and attach live Bekman's reconciliation flags.
    """
    if not requests_list:
        return requests_list

    medallions = {
        (req.medallion_no or "").strip().upper()
        for req in requests_list
        if (req.medallion_no or "").strip()
    }
    if not medallions:
        return requests_list

    med_q = Q()
    for med in medallions:
        med_q |= Q(medallion_no__iexact=med)

    active_rows = list(
        PosDriver.objects.filter(status_id__in=[0, 1])
        .filter(med_q)
        .only("medallion_no", "hack_license", "status_id")
    )

    active_hacks_by_med: dict[str, set[str]] = defaultdict(set)
    active_count_by_med: dict[str, int] = defaultdict(int)
    for drv in active_rows:
        med_key = (drv.medallion_no or "").strip().upper()
        if not med_key:
            continue
        active_count_by_med[med_key] += 1
        hack_key = (drv.hack_license or "").strip().upper()
        if hack_key:
            active_hacks_by_med[med_key].add(hack_key)

    for req in requests_list:
        med_key = (req.medallion_no or "").strip().upper()
        med_hacks = active_hacks_by_med.get(med_key, set())
        req.live_bekmans_driver_count = active_count_by_med.get(med_key, 0)

        items = list(req.items.all())
        for item in items:
            item_hack = (item.hack_license or "").strip().upper()
            if item.action == DriverChangeItem.Action.ADD:
                item.live_bekmans_synced = bool(item_hack and item_hack in med_hacks)
            else:
                item.live_bekmans_synced = bool(item_hack and item_hack not in med_hacks)
        req.ordered_items = items
        req.all_items_synced_in_bekmans = bool(items) and all(
            item.live_bekmans_synced for item in items
        )

    return requests_list


def get_driver_requests_kpis() -> dict:
    """Compute live KPI counts for /ops/add-remove-drivers/ and /ops/ scorecard."""
    open_qs = DriverChangeRequest.objects.filter(open_requests_q())
    open_count = open_qs.count()
    urgent_open_count = open_qs.filter(
        add_timing=DriverChangeRequest.AddTiming.URGENT
    ).count()
    pending_bekmans_curb_count = open_qs.filter(
        Q(bekmans_done=False) | Q(curb_done=False)
    ).count()
    pending_hic_charged_count = open_qs.filter(
        Q(hic_done=False) | Q(charged_done=False)
    ).count()
    completed_count = DriverChangeRequest.objects.filter(completed_requests_q()).count()
    cancelled_count = DriverChangeRequest.objects.filter(is_cancelled=True).count()

    return {
        "open_count": open_count,
        "urgent_open_count": urgent_open_count,
        "pending_bekmans_curb_count": pending_bekmans_curb_count,
        "pending_hic_charged_count": pending_hic_charged_count,
        "completed_count": completed_count,
        "cancelled_count": cancelled_count,
    }
