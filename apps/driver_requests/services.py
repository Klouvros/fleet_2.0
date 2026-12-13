import re
from collections import defaultdict

from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from apps.core.models import AuditLog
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
        | Q(ins_done=False)
    )


def completed_requests_q() -> Q:
    """Filter matching completed non-cancelled requests with all 4 fulfillment steps checked."""
    return Q(
        is_cancelled=False,
        bekmans_done=True,
        curb_done=True,
        charged_done=True,
        ins_done=True,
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


def _bulk_active_drivers_by_medallion(medallions: set[str]) -> tuple[dict[str, set[str]], dict[str, int]]:
    """
    Bulk-load active PosDriver rows (status_id IN (0, 1)) for all medallions in a single query.
    Returns (active_hacks_by_med, active_count_by_med).
    """
    active_hacks_by_med: dict[str, set[str]] = defaultdict(set)
    active_count_by_med: dict[str, int] = defaultdict(int)
    if not medallions:
        return active_hacks_by_med, active_count_by_med

    med_q = Q()
    for med in medallions:
        med_q |= Q(medallion_no__iexact=med)

    active_rows = list(
        PosDriver.objects.filter(status_id__in=[0, 1])
        .filter(med_q)
        .only("medallion_no", "hack_license", "status_id")
    )
    for drv in active_rows:
        med_key = (drv.medallion_no or "").strip().upper()
        if not med_key:
            continue
        active_count_by_med[med_key] += 1
        hack_key = (drv.hack_license or "").strip().upper()
        if hack_key:
            active_hacks_by_med[med_key].add(hack_key)

    return active_hacks_by_med, active_count_by_med


def reconcile_open_driver_requests(request_ids: list[int] | None = None) -> dict:
    """
    Auto-reconcile open (non-cancelled, completed_at IS NULL) DriverChangeRequest rows
    against live pos_mirror.pos_drivers (status_id IN (0, 1)):
    - Aborts safely with {"skipped": True} if pos_drivers has 0 active rows (empty mirror guard).
    - Reconciles auto_lrc_count from live_count + pending_adds - pending_removes.
    - Reconciles bekmans_done ONLY when bekmans_override is None.
    - Auto-stamps completed_at when all 4 steps are True.
    - Completed requests (completed_at IS NOT NULL) are frozen and never modified.
    """
    if not PosDriver.objects.filter(status_id__in=[0, 1]).exists():
        return {"skipped": True, "checked": 0, "updated": 0, "auto_completed": 0}

    open_qs = DriverChangeRequest.objects.filter(
        is_cancelled=False,
        completed_at__isnull=True,
    ).prefetch_related("items")
    if request_ids is not None:
        open_qs = open_qs.filter(pk__in=request_ids)

    open_requests = list(open_qs)
    if not open_requests:
        return {"skipped": False, "checked": 0, "updated": 0, "auto_completed": 0}

    medallions = {
        (req.medallion_no or "").strip().upper()
        for req in open_requests
        if (req.medallion_no or "").strip()
    }
    active_hacks_by_med, _ = _bulk_active_drivers_by_medallion(medallions)

    now = timezone.now()
    updated_count = 0
    auto_completed_count = 0

    for req in open_requests:
        med_key = (req.medallion_no or "").strip().upper()
        active_hacks = active_hacks_by_med.get(med_key, set())
        items = list(req.items.all())

        synced_flags = []
        pending_adds = 0
        pending_removes = 0
        for item in items:
            hack = (item.hack_license or "").strip().upper()
            if item.action == DriverChangeItem.Action.ADD:
                is_synced = bool(hack and hack in active_hacks)
                if not is_synced:
                    pending_adds += 1
            else:
                is_synced = bool(hack and hack not in active_hacks)
                if not is_synced:
                    pending_removes += 1
            synced_flags.append(is_synced)

        all_items_synced = bool(items) and all(synced_flags)
        live_count = len(active_hacks)
        reconciled_lrc = max(0, live_count + pending_adds - pending_removes)

        dirty_fields: list[str] = []
        audit_entries: list[tuple[str, dict]] = []

        if req.auto_lrc_count != reconciled_lrc:
            req.auto_lrc_count = reconciled_lrc
            dirty_fields.append("auto_lrc_count")

        if req.bekmans_override is None:
            if all_items_synced and not req.bekmans_done:
                req.bekmans_done = True
                req.bekmans_done_at = now
                req.bekmans_done_by = None
                dirty_fields.extend(["bekmans_done", "bekmans_done_at", "bekmans_done_by"])
                audit_entries.append(
                    (
                        "DRIVER_REQUEST_BEKMANS_AUTO_RECONCILED",
                        {
                            "medallion_no": req.medallion_no,
                            "live_bekmans_count": live_count,
                            "auto_lrc_count": req.auto_lrc_count,
                        },
                    )
                )
            elif not all_items_synced and req.bekmans_done:
                req.bekmans_done = False
                req.bekmans_done_at = None
                req.bekmans_done_by = None
                dirty_fields.extend(["bekmans_done", "bekmans_done_at", "bekmans_done_by"])
                audit_entries.append(
                    (
                        "DRIVER_REQUEST_BEKMANS_RECONCILE_REVERTED",
                        {
                            "medallion_no": req.medallion_no,
                            "live_bekmans_count": live_count,
                            "auto_lrc_count": req.auto_lrc_count,
                        },
                    )
                )

        if req.is_completed and req.completed_at is None:
            req.completed_at = now
            dirty_fields.append("completed_at")
            auto_completed_count += 1
            audit_entries.append(
                (
                    "DRIVER_REQUEST_AUTO_COMPLETED",
                    {
                        "medallion_no": req.medallion_no,
                        "bekmans_status_mode": req.bekmans_status_mode,
                    },
                )
            )

        if dirty_fields:
            dirty_fields.append("updated_at")
            req.save(update_fields=list(dict.fromkeys(dirty_fields)))
            updated_count += 1
            for action_name, diff_payload in audit_entries:
                AuditLog.objects.create(
                    actor=None,
                    module="driver_requests",
                    record_id=str(req.pk),
                    action=action_name,
                    diff_json=diff_payload,
                )

    return {
        "skipped": False,
        "checked": len(open_requests),
        "updated": updated_count,
        "auto_completed": auto_completed_count,
    }


def safe_reconcile_open_driver_requests(request_ids: list[int] | None = None) -> dict:
    """Safely run Bekman's reconciliation without throwing 500 if mirror table is unavailable."""
    try:
        return reconcile_open_driver_requests(request_ids=request_ids)
    except DatabaseError:
        return {"skipped": True, "checked": 0, "updated": 0, "auto_completed": 0}


def enrich_requests_with_live_bekmans(requests_list: list[DriverChangeRequest]) -> list[DriverChangeRequest]:
    """
    Bulk-load active PosDriver rows (status_id IN (0, 1)) for all medallions in requests_list
    (zero N+1 queries) and attach live Bekman's reconciliation attributes for UI display.
    """
    if not requests_list:
        return requests_list

    medallions = {
        (req.medallion_no or "").strip().upper()
        for req in requests_list
        if (req.medallion_no or "").strip()
    }
    try:
        active_hacks_by_med, active_count_by_med = _bulk_active_drivers_by_medallion(medallions)
    except DatabaseError:
        active_hacks_by_med, active_count_by_med = {}, {}

    for req in requests_list:
        med_key = (req.medallion_no or "").strip().upper()
        med_hacks = active_hacks_by_med.get(med_key, set())
        req.live_bekmans_driver_count = active_count_by_med.get(med_key, 0)

        items = list(req.items.all())
        pending_descriptions: list[str] = []
        for item in items:
            item_hack = (item.hack_license or "").strip().upper()
            if item.action == DriverChangeItem.Action.ADD:
                item.live_bekmans_synced = bool(item_hack and item_hack in med_hacks)
                if not item.live_bekmans_synced and item_hack:
                    pending_descriptions.append(f"+ADD {item_hack}")
            else:
                item.live_bekmans_synced = bool(item_hack and item_hack not in med_hacks)
                if not item.live_bekmans_synced and item_hack:
                    pending_descriptions.append(f"-REM {item_hack}")

        req.ordered_items = items
        req.all_items_synced_in_bekmans = bool(items) and all(
            item.live_bekmans_synced for item in items
        )
        req.pending_bekmans_summary = (
            "Pending in Bekman's: " + ", ".join(pending_descriptions)
            if pending_descriptions
            else "All requested drivers match Bekman's"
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
    pending_ins_charged_count = open_qs.filter(
        Q(ins_done=False) | Q(charged_done=False)
    ).count()
    completed_count = DriverChangeRequest.objects.filter(completed_requests_q()).count()
    cancelled_count = DriverChangeRequest.objects.filter(is_cancelled=True).count()

    return {
        "open_count": open_count,
        "urgent_open_count": urgent_open_count,
        "pending_bekmans_curb_count": pending_bekmans_curb_count,
        "pending_ins_charged_count": pending_ins_charged_count,
        "completed_count": completed_count,
        "cancelled_count": cancelled_count,
    }
