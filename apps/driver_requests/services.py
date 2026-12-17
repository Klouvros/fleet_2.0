import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.cache_utils import invalidate_crm_cache
from apps.core.models import AuditLog
from apps.driver_requests.curb import fetch_cab_drivers_from_curb, normalize_curb_hack
from apps.driver_requests.models import (
    CurbApiSettings,
    CurbFleetReconciliation,
    CurbFleetSyncRun,
    DriverChangeItem,
    DriverChangeRequest,
)
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion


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


def _rate_card_role_label(status_id: int | None) -> str:
    if status_id == 0:
        return "Primary"
    if status_id == 1:
        return "Secondary"
    return f"Status {status_id}" if status_id is not None else "Driver"


def _hack_matches_rate_card(item_hack: str, exact_hacks: set[str], base_hacks: set[str]) -> bool:
    """Match a driver's hack license against rate card rows by exact normalized string or numeric base."""
    normalized = (item_hack or "").strip().upper()
    if not normalized:
        return False
    if normalized in exact_hacks:
        return True
    base = normalize_curb_hack(normalized)
    return bool(base and base in base_hacks)


def lookup_medallion_drivers(medallion_no: str) -> dict:
    """
    Read-only lookup against pos_mirror.pos_medallions and pos_mirror.pos_driver_lease_cards
    (Bekman's Lease Rate Card). Never exposes raw driver_id or owner_id.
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

    try:
        lease_card_rows = list(
            PosDriverLeaseCard.objects.filter(medallion_no__iexact=med).order_by(
                "status_id", "driver_name", "hack_license"
            )
        )
    except DatabaseError:
        lease_card_rows = []

    drivers = []
    for row in lease_card_rows:
        display_name = (row.driver_name or "").strip() or "Unnamed Driver"
        drivers.append(
            {
                "driver_name": display_name,
                "full_name": display_name,
                "hack_license": (row.hack_license or "").strip().upper(),
                "dr_lic": (row.dr_lic or "").strip(),
                "card_dated": row.card_dated,
                "role_label": _rate_card_role_label(row.status_id),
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


def _bulk_rate_card_drivers_by_medallion(
    medallions: set[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """
    Bulk-load PosDriverLeaseCard rows for all requested medallions in a single query.
    Returns (exact_hacks_by_med, base_hacks_by_med).
    """
    exact_hacks_by_med: dict[str, set[str]] = defaultdict(set)
    base_hacks_by_med: dict[str, set[str]] = defaultdict(set)
    if not medallions:
        return exact_hacks_by_med, base_hacks_by_med

    med_q = Q()
    for med in medallions:
        med_q |= Q(medallion_no__iexact=med)

    rows = list(
        PosDriverLeaseCard.objects.filter(med_q).only("medallion_no", "hack_license")
    )
    for row in rows:
        med_key = (row.medallion_no or "").strip().upper()
        if not med_key:
            continue
        hack_key = (row.hack_license or "").strip().upper()
        if hack_key:
            exact_hacks_by_med[med_key].add(hack_key)
            base_key = normalize_curb_hack(hack_key)
            if base_key:
                base_hacks_by_med[med_key].add(base_key)

    return exact_hacks_by_med, base_hacks_by_med


def reconcile_open_driver_requests(request_ids: list[int] | None = None) -> dict:
    """
    Auto-reconcile open (non-cancelled, completed_at IS NULL, bekmans_override IS NULL)
    DriverChangeRequest rows against pos_mirror.pos_driver_lease_cards (Bekman's Rate Card):
    - Wraps mirror access defensively so an uninitialized table never raises 500.
    - Aborts safely with {"skipped": True} if pos_driver_lease_cards has 0 rows.
    - ADD: synced if item.hack_license is present on medallion's Rate Card (exact or numeric base).
    - REMOVE: synced if item.hack_license is NOT present on medallion's Rate Card.
    - Flips bekmans_done, writes AuditLog, and auto-stamps completed_at if all 4 steps are True.
    """
    try:
        if not PosDriverLeaseCard.objects.exists():
            return {
                "skipped": True,
                "checked": 0,
                "updated": 0,
                "synced": 0,
                "reverted": 0,
                "auto_completed": 0,
            }
    except DatabaseError:
        return {
            "skipped": True,
            "checked": 0,
            "updated": 0,
            "synced": 0,
            "reverted": 0,
            "auto_completed": 0,
        }

    open_qs = DriverChangeRequest.objects.filter(
        is_cancelled=False,
        completed_at__isnull=True,
        bekmans_override__isnull=True,
    ).prefetch_related("items")
    if request_ids is not None:
        open_qs = open_qs.filter(pk__in=request_ids)

    open_requests = list(open_qs)
    if not open_requests:
        return {
            "skipped": False,
            "checked": 0,
            "updated": 0,
            "synced": 0,
            "reverted": 0,
            "auto_completed": 0,
        }

    medallions = {
        (req.medallion_no or "").strip().upper()
        for req in open_requests
        if (req.medallion_no or "").strip()
    }
    try:
        exact_hacks_by_med, base_hacks_by_med = _bulk_rate_card_drivers_by_medallion(medallions)
    except DatabaseError:
        return {
            "skipped": True,
            "checked": 0,
            "updated": 0,
            "synced": 0,
            "reverted": 0,
            "auto_completed": 0,
        }

    now = timezone.now()
    updated_count = 0
    synced_count = 0
    reverted_count = 0
    auto_completed_count = 0
    crm_dirty = False

    for req in open_requests:
        med_key = (req.medallion_no or "").strip().upper()
        exact_hacks = exact_hacks_by_med.get(med_key, set())
        base_hacks = base_hacks_by_med.get(med_key, set())
        items = list(req.items.all())

        synced_flags = []
        for item in items:
            hack = (item.hack_license or "").strip().upper()
            if not hack:
                synced_flags.append(False)
                continue
            present = _hack_matches_rate_card(hack, exact_hacks, base_hacks)
            if item.action == DriverChangeItem.Action.ADD:
                synced_flags.append(present)
            else:
                synced_flags.append(not present)

        all_items_synced = bool(items) and all(synced_flags)

        dirty_fields: list[str] = []
        audit_entries: list[tuple[str, dict]] = []

        if all_items_synced and not req.bekmans_done:
            req.bekmans_done = True
            req.bekmans_done_at = now
            req.bekmans_done_by = None
            dirty_fields.extend(["bekmans_done", "bekmans_done_at", "bekmans_done_by"])
            synced_count += 1
            audit_entries.append(
                (
                    "DRIVER_REQUEST_BEKMANS_AUTO_RECONCILED",
                    {
                        "medallion_no": req.medallion_no,
                        "rate_card_drivers": sorted(exact_hacks),
                    },
                )
            )
        elif not all_items_synced and req.bekmans_done:
            req.bekmans_done = False
            req.bekmans_done_at = None
            req.bekmans_done_by = None
            dirty_fields.extend(["bekmans_done", "bekmans_done_at", "bekmans_done_by"])
            reverted_count += 1
            audit_entries.append(
                (
                    "DRIVER_REQUEST_BEKMANS_RECONCILE_REVERTED",
                    {
                        "medallion_no": req.medallion_no,
                        "rate_card_drivers": sorted(exact_hacks),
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
                        "curb_status_mode": req.curb_status_mode,
                    },
                )
            )

        if dirty_fields:
            dirty_fields.append("updated_at")
            req.save(update_fields=list(dict.fromkeys(dirty_fields)))
            updated_count += 1
            if req.crm_opportunity_id or req.crm_case_id:
                crm_dirty = True
            for action_name, diff_payload in audit_entries:
                AuditLog.objects.create(
                    actor=None,
                    module="driver_requests",
                    record_id=str(req.pk),
                    action=action_name,
                    diff_json=diff_payload,
                )

    if crm_dirty:
        invalidate_crm_cache()

    return {
        "skipped": False,
        "checked": len(open_requests),
        "updated": updated_count,
        "synced": synced_count,
        "reverted": reverted_count,
        "auto_completed": auto_completed_count,
    }


def safe_reconcile_open_driver_requests(request_ids: list[int] | None = None) -> dict:
    """Safely run Bekman's Rate Card reconciliation without throwing 500 if mirror table is unavailable."""
    try:
        return reconcile_open_driver_requests(request_ids=request_ids)
    except DatabaseError:
        return {
            "skipped": True,
            "checked": 0,
            "updated": 0,
            "synced": 0,
            "reverted": 0,
            "auto_completed": 0,
        }


def reconcile_curb_for_open_requests(
    request_ids: list[int] | None = None,
    actor=None,
) -> dict:
    """
    Auto-reconcile open (non-cancelled, completed_at IS NULL, curb_override IS NULL)
    DriverChangeRequest rows against the Curb Taxitronic SOAP Read_CabDrivers API.
    - Deduplicates unique medallion_no values so each medallion is queried ONCE per run.
    - On Curb error (e.g. ERROR CAB NUMBER or timeout): records curb_last_checked_at and
      curb_last_error ONLY; NEVER modifies curb_done.
    - On success: updates curb_last_checked_at, curb_last_drivers, clears curb_last_error,
      flips curb_done accordingly, writes AuditLog on state change, and auto-stamps
      completed_at if all 4 steps are now True.
    """
    config = CurbApiSettings.get_solo()
    if not config.is_enabled:
        return {
            "skipped": True,
            "reason": "Curb API sync is disabled in Settings.",
            "checked_medallions": 0,
            "checked_requests": 0,
            "synced": 0,
            "reverted": 0,
            "errors": 0,
            "auto_completed": 0,
        }
    if not config.is_configured:
        return {
            "skipped": True,
            "reason": "Curb API credentials are not configured in Settings -> Curb API.",
            "checked_medallions": 0,
            "checked_requests": 0,
            "synced": 0,
            "reverted": 0,
            "errors": 0,
            "auto_completed": 0,
        }

    open_qs = DriverChangeRequest.objects.filter(
        is_cancelled=False,
        completed_at__isnull=True,
        curb_override__isnull=True,
    ).prefetch_related("items")
    if request_ids is not None:
        open_qs = open_qs.filter(pk__in=request_ids)

    open_requests = list(open_qs)
    if not open_requests:
        return {
            "skipped": False,
            "reason": "",
            "checked_medallions": 0,
            "checked_requests": 0,
            "synced": 0,
            "reverted": 0,
            "errors": 0,
            "auto_completed": 0,
        }

    unique_medallions = sorted(
        {
            (req.medallion_no or "").strip().upper()
            for req in open_requests
            if (req.medallion_no or "").strip()
        }
    )

    curb_results: dict[str, dict] = {}
    for med in unique_medallions:
        curb_results[med] = fetch_cab_drivers_from_curb(med, settings_obj=config)

    synced_count = 0
    reverted_count = 0
    error_count = 0
    auto_completed_count = 0
    crm_dirty = False
    now = timezone.now()

    for req in open_requests:
        med_key = (req.medallion_no or "").strip().upper()
        result = curb_results.get(med_key)
        if result is None:
            continue

        if not result["ok"]:
            req.curb_last_checked_at = now
            req.curb_last_error = (result.get("error") or "Curb lookup failed")[:200]
            req.save(update_fields=["curb_last_checked_at", "curb_last_error", "updated_at"])
            error_count += 1
            continue

        curb_drivers: set[str] = result["drivers"]
        drivers_csv = ",".join(sorted(curb_drivers))[:255]

        req.curb_last_checked_at = now
        req.curb_last_error = ""
        req.curb_last_drivers = drivers_csv
        dirty_fields = ["curb_last_checked_at", "curb_last_error", "curb_last_drivers"]
        audit_entries: list[tuple[str, dict]] = []

        items = list(req.items.all())
        synced_flags = []
        for item in items:
            norm_hack = normalize_curb_hack(item.hack_license)
            if not norm_hack:
                synced_flags.append(False)
                continue
            if item.action == DriverChangeItem.Action.ADD:
                synced_flags.append(norm_hack in curb_drivers)
            else:
                synced_flags.append(norm_hack not in curb_drivers)

        all_items_synced = bool(items) and all(synced_flags)

        if all_items_synced and not req.curb_done:
            req.curb_done = True
            req.curb_done_at = now
            req.curb_done_by = None
            dirty_fields.extend(["curb_done", "curb_done_at", "curb_done_by"])
            synced_count += 1
            audit_entries.append(
                (
                    "DRIVER_REQUEST_CURB_AUTO_RECONCILED",
                    {
                        "medallion_no": req.medallion_no,
                        "curb_drivers": sorted(curb_drivers),
                    },
                )
            )
        elif not all_items_synced and req.curb_done:
            req.curb_done = False
            req.curb_done_at = None
            req.curb_done_by = None
            dirty_fields.extend(["curb_done", "curb_done_at", "curb_done_by"])
            reverted_count += 1
            audit_entries.append(
                (
                    "DRIVER_REQUEST_CURB_RECONCILE_REVERTED",
                    {
                        "medallion_no": req.medallion_no,
                        "curb_drivers": sorted(curb_drivers),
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
                        "curb_status_mode": req.curb_status_mode,
                    },
                )
            )

        dirty_fields.append("updated_at")
        req.save(update_fields=list(dict.fromkeys(dirty_fields)))
        if audit_entries and (req.crm_opportunity_id or req.crm_case_id):
            crm_dirty = True
        for action_name, diff_payload in audit_entries:
            AuditLog.objects.create(
                actor=actor,
                module="driver_requests",
                record_id=str(req.pk),
                action=action_name,
                diff_json=diff_payload,
            )

    if crm_dirty:
        invalidate_crm_cache()

    return {
        "skipped": False,
        "reason": "",
        "checked_medallions": len(unique_medallions),
        "checked_requests": len(open_requests),
        "synced": synced_count,
        "reverted": reverted_count,
        "errors": error_count,
        "auto_completed": auto_completed_count,
    }


def enrich_requests_with_live_bekmans(
    requests_list: list[DriverChangeRequest],
) -> list[DriverChangeRequest]:
    """
    Bulk-load PosDriverLeaseCard rows for all medallions in requests_list (zero N+1 queries)
    and attach live Bekman's Rate Card reconciliation attributes for UI display.
    """
    if not requests_list:
        return requests_list

    medallions = {
        (req.medallion_no or "").strip().upper()
        for req in requests_list
        if (req.medallion_no or "").strip()
    }
    try:
        exact_hacks_by_med, base_hacks_by_med = _bulk_rate_card_drivers_by_medallion(medallions)
    except DatabaseError:
        exact_hacks_by_med, base_hacks_by_med = {}, {}

    from apps.insurance.services import get_not_approved_alerts_map

    all_hacks = [
        (item.hack_license or "").strip().upper()
        for req in requests_list
        for item in req.items.all()
        if (item.hack_license or "").strip()
    ]
    not_approved_map = get_not_approved_alerts_map(all_hacks)

    for req in requests_list:
        med_key = (req.medallion_no or "").strip().upper()
        exact_hacks = exact_hacks_by_med.get(med_key, set())
        base_hacks = base_hacks_by_med.get(med_key, set())

        items = list(req.items.all())
        pending_descriptions: list[str] = []
        for item in items:
            item_hack = (item.hack_license or "").strip().upper()
            item.not_approved_alert = (
                not_approved_map.get(item_hack)
                if item.action == DriverChangeItem.Action.ADD and item_hack
                else None
            )
            present = _hack_matches_rate_card(item_hack, exact_hacks, base_hacks)
            if item.action == DriverChangeItem.Action.ADD:
                item.live_bekmans_synced = bool(item_hack and present)
                if not item.live_bekmans_synced and item_hack:
                    pending_descriptions.append(f"+ADD {item_hack}")
            else:
                item.live_bekmans_synced = bool(item_hack and not present)
                if not item.live_bekmans_synced and item_hack:
                    pending_descriptions.append(f"-REM {item_hack}")

        req.ordered_items = items
        req.all_items_synced_in_bekmans = bool(items) and all(
            item.live_bekmans_synced for item in items
        )
        req.pending_bekmans_summary = (
            "Pending on Bekman's Rate Card: " + ", ".join(pending_descriptions)
            if pending_descriptions
            else "All requested drivers match Bekman's Rate Card"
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


# ============================================================================
# Fleet-Wide Curb vs. Bekman's Rate Card Reconciliation Engine
# ============================================================================

def _build_rate_card_and_driver_maps() -> tuple[dict[str, list[dict]], dict[str, str], set[str]]:
    """
    Bulk-load read-only pos_mirror snapshots for fleet-wide Curb vs. Bekman's reconciliation:
    - rate_card_by_med: {MEDALLION: [{"hack": norm, "raw_hack": raw, "name": name}, ...]}
    - hack_to_name: {norm_hack: driver_name} (from PosDriver, prioritizing status_id IN (0, 1))
    - active_medallions: union of medallions in PosDriverLeaseCard and active PosMedallion rows.
    Never exposes raw driver_id or owner_id.
    """
    rate_card_by_med: dict[str, list[dict]] = defaultdict(list)
    seen_med_hacks: dict[str, set[str]] = defaultdict(set)

    rc_rows = (
        PosDriverLeaseCard.objects.all()
        .only("medallion_no", "hack_license", "driver_name", "status_id")
        .order_by("medallion_no", "status_id", "driver_name", "hack_license")
    )
    for row in rc_rows:
        med = (row.medallion_no or "").strip().upper()
        raw_hack = (row.hack_license or "").strip().upper()
        norm_hack = normalize_curb_hack(raw_hack)
        if not med or not norm_hack:
            continue
        if norm_hack in seen_med_hacks[med]:
            continue
        seen_med_hacks[med].add(norm_hack)
        rate_card_by_med[med].append(
            {
                "hack": norm_hack,
                "raw_hack": raw_hack,
                "name": (row.driver_name or "").strip(),
            }
        )

    for med in rate_card_by_med:
        rate_card_by_med[med].sort(key=lambda item: item["hack"])

    # Bulk-load PosDriver hack -> readable name mapping (active status_id 0/1 prioritized)
    drivers_by_norm_hack: dict[str, list[PosDriver]] = defaultdict(list)
    for drv in PosDriver.objects.only(
        "driver_id",
        "first_name",
        "middle_initial",
        "last_name",
        "nickname",
        "hack_license",
        "status_id",
        "date_hire",
    ):
        norm_hack = normalize_curb_hack(drv.hack_license or "")
        if norm_hack:
            drivers_by_norm_hack[norm_hack].append(drv)

    hack_to_name: dict[str, str] = {}
    for norm_hack, candidates in drivers_by_norm_hack.items():
        candidates.sort(key=_driver_priority_key)
        best = candidates[0]
        name = (best.full_name or "").strip() or (best.nickname or "").strip()
        if name:
            hack_to_name[norm_hack] = name

    active_meds: set[str] = set(rate_card_by_med.keys())
    for raw_med in PosMedallion.objects.active().values_list("medallion_no", flat=True):
        med = (raw_med or "").strip().upper()
        if med:
            active_meds.add(med)

    return dict(rate_card_by_med), hack_to_name, active_meds


def reconcile_fleet_curb(
    medallions: list[str] | set[str] | None = None,
    run_scope: str = CurbFleetSyncRun.RunScope.FULL,
    max_workers: int = 6,
    actor=None,
) -> dict:
    """
    Compare active Bekman's Rate Card drivers against live Curb SOAP Read_CabDrivers
    across the fleet (or a subset of medallions) and persist CurbFleetReconciliation rows.
    """
    scope = (run_scope or CurbFleetSyncRun.RunScope.FULL).strip().upper()
    if scope not in (
        CurbFleetSyncRun.RunScope.FULL,
        CurbFleetSyncRun.RunScope.MISMATCHES,
        CurbFleetSyncRun.RunScope.SINGLE,
    ):
        scope = CurbFleetSyncRun.RunScope.FULL

    log_run = scope in (CurbFleetSyncRun.RunScope.FULL, CurbFleetSyncRun.RunScope.MISMATCHES)
    started_at = timezone.now()
    t0 = time.monotonic()

    # 1. Config Guard
    config = CurbApiSettings.get_solo()
    if not config.is_enabled or not config.is_configured:
        reason = (
            "Curb API sync is disabled in Settings."
            if not config.is_enabled
            else "Curb API credentials are not configured in Settings -> Curb API."
        )
        duration = round(time.monotonic() - t0, 2)
        if log_run:
            CurbFleetSyncRun.objects.create(
                finished_at=timezone.now(),
                run_scope=scope,
                status=CurbFleetSyncRun.Status.SKIPPED,
                duration_seconds=duration,
                notes=reason[:255],
            )
        return {
            "skipped": True,
            "reason": reason,
            "scope": scope,
            "checked": 0,
            "matched": 0,
            "mismatches": 0,
            "errors": 0,
            "duration_seconds": duration,
        }

    # 2. Empty-Mirror Guard
    try:
        has_lease_cards = PosDriverLeaseCard.objects.exists()
    except DatabaseError:
        has_lease_cards = False

    if not has_lease_cards:
        reason = "Empty pos_driver_lease_cards mirror"
        duration = round(time.monotonic() - t0, 2)
        if log_run:
            CurbFleetSyncRun.objects.create(
                finished_at=timezone.now(),
                run_scope=scope,
                status=CurbFleetSyncRun.Status.SKIPPED,
                duration_seconds=duration,
                notes=reason,
            )
        return {
            "skipped": True,
            "reason": reason,
            "scope": scope,
            "checked": 0,
            "matched": 0,
            "mismatches": 0,
            "errors": 0,
            "duration_seconds": duration,
        }

    # 3. Build read-only maps and target list
    rate_card_by_med, hack_to_name, active_medallions = _build_rate_card_and_driver_maps()
    existing_by_med: dict[str, CurbFleetReconciliation] = {
        row.medallion_no: row for row in CurbFleetReconciliation.objects.all()
    }

    if medallions is not None:
        targets = sorted(
            {(m or "").strip().upper() for m in medallions if (m or "").strip()}
        )
    elif scope == CurbFleetSyncRun.RunScope.MISMATCHES:
        targets = sorted(
            med
            for med, row in existing_by_med.items()
            if row.is_in_active_scope
            and not row.is_excluded
            and row.status
            in (
                CurbFleetReconciliation.Status.MISMATCH,
                CurbFleetReconciliation.Status.CURB_ERROR,
            )
        )
    else:
        excluded_meds = {med for med, row in existing_by_med.items() if row.is_excluded}
        targets = sorted(active_medallions - excluded_meds)

    # 4. Query Curb concurrently (HTTP-only in worker threads; settings_obj already loaded)
    curb_results: dict[str, dict] = {}
    if targets:
        worker_count = 1 if len(targets) <= 1 else max(1, int(max_workers or 1))
        if worker_count == 1:
            for med in targets:
                curb_results[med] = fetch_cab_drivers_from_curb(med, settings_obj=config)
        else:
            def _query_one(med_code: str) -> tuple[str, dict]:
                return med_code, fetch_cab_drivers_from_curb(med_code, settings_obj=config)

            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                for med_code, res in executor.map(_query_one, targets):
                    curb_results[med_code] = res

    # 5. Evaluate diffs and persist inside a single transaction
    now = timezone.now()
    matched_count = 0
    mismatch_count = 0
    error_count = 0
    to_create: list[CurbFleetReconciliation] = []
    to_update: list[CurbFleetReconciliation] = []

    for med in targets:
        res = curb_results[med]
        rc_list = rate_card_by_med.get(med, [])
        rc_by_hack = {item["hack"]: item for item in rc_list}
        rc_set = set(rc_by_hack.keys())
        existing = existing_by_med.get(med)
        in_active = med in active_medallions

        if not res["ok"]:
            new_status = CurbFleetReconciliation.Status.CURB_ERROR
            new_mismatch_type = CurbFleetReconciliation.MismatchType.NONE
            new_curb_drivers: list[dict] = []
            new_in_curb_only: list[dict] = []
            new_in_bekmans_only: list[dict] = []
            new_curb_error = (res.get("error") or "Curb lookup failed")[:200]
            new_first_mismatched_at = (
                existing.first_mismatched_at if existing is not None else None
            )
            error_count += 1
        else:
            curb_set: set[str] = res["drivers"]
            new_curb_drivers = [
                {"hack": h, "name": hack_to_name.get(h, "")} for h in sorted(curb_set)
            ]
            in_curb_only_hacks = sorted(curb_set - rc_set)
            in_bekmans_only_hacks = sorted(rc_set - curb_set)

            new_in_curb_only = [
                {"hack": h, "name": hack_to_name.get(h, "")} for h in in_curb_only_hacks
            ]
            new_in_bekmans_only = [
                {
                    "hack": h,
                    "raw_hack": rc_by_hack[h]["raw_hack"],
                    "name": rc_by_hack[h]["name"] or hack_to_name.get(h, ""),
                }
                for h in in_bekmans_only_hacks
            ]
            new_curb_error = ""

            if not new_in_curb_only and not new_in_bekmans_only:
                new_status = CurbFleetReconciliation.Status.MATCHED
                new_mismatch_type = CurbFleetReconciliation.MismatchType.NONE
                new_first_mismatched_at = None
                matched_count += 1
            else:
                new_status = CurbFleetReconciliation.Status.MISMATCH
                if new_in_curb_only and new_in_bekmans_only:
                    new_mismatch_type = CurbFleetReconciliation.MismatchType.BOTH
                elif new_in_curb_only:
                    new_mismatch_type = CurbFleetReconciliation.MismatchType.IN_CURB_ONLY
                else:
                    new_mismatch_type = CurbFleetReconciliation.MismatchType.IN_BEKMANS_ONLY
                new_first_mismatched_at = (
                    existing.first_mismatched_at
                    if existing is not None and existing.first_mismatched_at is not None
                    else now
                )
                mismatch_count += 1

        if existing is None:
            to_create.append(
                CurbFleetReconciliation(
                    medallion_no=med,
                    is_in_active_scope=in_active,
                    status=new_status,
                    mismatch_type=new_mismatch_type,
                    rate_card_drivers=rc_list,
                    curb_drivers=new_curb_drivers,
                    in_curb_only=new_in_curb_only,
                    in_bekmans_only=new_in_bekmans_only,
                    curb_error=new_curb_error,
                    last_checked_at=now,
                    first_mismatched_at=new_first_mismatched_at,
                )
            )
        else:
            existing.is_in_active_scope = in_active
            existing.status = new_status
            existing.mismatch_type = new_mismatch_type
            existing.rate_card_drivers = rc_list
            existing.curb_drivers = new_curb_drivers
            existing.in_curb_only = new_in_curb_only
            existing.in_bekmans_only = new_in_bekmans_only
            existing.curb_error = new_curb_error
            existing.last_checked_at = now
            existing.first_mismatched_at = new_first_mismatched_at
            existing.updated_at = now
            to_update.append(existing)

    duration = round(time.monotonic() - t0, 2)

    with transaction.atomic():
        if scope == CurbFleetSyncRun.RunScope.FULL and medallions is None:
            # Mark rows no longer in active Bekman's scope as out-of-scope (preserving exclusions)
            CurbFleetReconciliation.objects.exclude(
                medallion_no__in=active_medallions
            ).filter(is_in_active_scope=True).update(
                is_in_active_scope=False, updated_at=now
            )
            # Ensure active excluded rows keep is_in_active_scope=True
            CurbFleetReconciliation.objects.filter(
                medallion_no__in=active_medallions,
                is_excluded=True,
                is_in_active_scope=False,
            ).update(is_in_active_scope=True, updated_at=now)

        if to_create:
            CurbFleetReconciliation.objects.bulk_create(to_create)

        if to_update:
            CurbFleetReconciliation.objects.bulk_update(
                to_update,
                [
                    "is_in_active_scope",
                    "status",
                    "mismatch_type",
                    "rate_card_drivers",
                    "curb_drivers",
                    "in_curb_only",
                    "in_bekmans_only",
                    "curb_error",
                    "last_checked_at",
                    "first_mismatched_at",
                    "updated_at",
                ],
            )

        if log_run:
            run_obj = CurbFleetSyncRun.objects.create(
                finished_at=timezone.now(),
                run_scope=scope,
                status=CurbFleetSyncRun.Status.SUCCESS,
                total_medallions=len(targets),
                matched_count=matched_count,
                mismatch_count=mismatch_count,
                error_count=error_count,
                duration_seconds=duration,
                notes=f"Triggered by {actor.username}" if actor else "",
            )
            CurbFleetSyncRun.objects.filter(pk=run_obj.pk).update(started_at=started_at)

    return {
        "skipped": False,
        "reason": "",
        "scope": scope,
        "checked": len(targets),
        "matched": matched_count,
        "mismatches": mismatch_count,
        "errors": error_count,
        "duration_seconds": duration,
    }


def get_curb_reconciliation_summary() -> dict:
    """
    Defensively compute fleet Curb vs. Bekman's reconciliation KPIs, open-request dedup map,
    and latest FULL sync run metadata for the module tab and /ops/ scorecard.
    """
    empty = {
        "total_mismatches": 0,
        "unaddressed_mismatch_count": 0,
        "in_curb_only_count": 0,
        "in_bekmans_only_count": 0,
        "both_count": 0,
        "matched_count": 0,
        "curb_error_count": 0,
        "excluded_count": 0,
        "open_request_medallions": {},
        "latest_full_run": None,
    }
    try:
        active_rows = list(
            CurbFleetReconciliation.objects.filter(
                is_in_active_scope=True,
                is_excluded=False,
            ).only("medallion_no", "status", "mismatch_type")
        )
        excluded_count = CurbFleetReconciliation.objects.filter(is_excluded=True).count()
        latest_full_run = (
            CurbFleetSyncRun.objects.filter(run_scope=CurbFleetSyncRun.RunScope.FULL)
            .order_by("-started_at")
            .first()
        )
        open_request_medallions: dict[str, int] = {}
        for med, req_pk in (
            DriverChangeRequest.objects.filter(
                is_cancelled=False,
                completed_at__isnull=True,
            )
            .order_by("created_at", "id")
            .values_list("medallion_no", "pk")
        ):
            med_key = (med or "").strip().upper()
            if med_key and med_key not in open_request_medallions:
                open_request_medallions[med_key] = req_pk
    except DatabaseError:
        return empty

    total_mismatches = 0
    unaddressed_mismatch_count = 0
    in_curb_only_count = 0
    in_bekmans_only_count = 0
    both_count = 0
    matched_count = 0
    curb_error_count = 0

    for row in active_rows:
        if row.status == CurbFleetReconciliation.Status.MATCHED:
            matched_count += 1
        elif row.status == CurbFleetReconciliation.Status.CURB_ERROR:
            curb_error_count += 1
        elif row.status == CurbFleetReconciliation.Status.MISMATCH:
            total_mismatches += 1
            if row.medallion_no not in open_request_medallions:
                unaddressed_mismatch_count += 1
            if row.mismatch_type == CurbFleetReconciliation.MismatchType.BOTH:
                both_count += 1
                in_curb_only_count += 1
                in_bekmans_only_count += 1
            elif row.mismatch_type == CurbFleetReconciliation.MismatchType.IN_CURB_ONLY:
                in_curb_only_count += 1
            elif row.mismatch_type == CurbFleetReconciliation.MismatchType.IN_BEKMANS_ONLY:
                in_bekmans_only_count += 1

    return {
        "total_mismatches": total_mismatches,
        "unaddressed_mismatch_count": unaddressed_mismatch_count,
        "in_curb_only_count": in_curb_only_count,
        "in_bekmans_only_count": in_bekmans_only_count,
        "both_count": both_count,
        "matched_count": matched_count,
        "curb_error_count": curb_error_count,
        "excluded_count": excluded_count,
        "open_request_medallions": open_request_medallions,
        "latest_full_run": latest_full_run,
    }


# ============================================================================
# CRM Handoff Integration (Primary Driver Add/Remove & Insurance Sync)
# ============================================================================

def get_active_crm_driver_request(
    *,
    opportunity=None,
    case=None,
) -> DriverChangeRequest | None:
    """Return latest non-cancelled DriverChangeRequest linked to a CRM opportunity or case."""
    if opportunity is not None:
        return (
            DriverChangeRequest.objects.filter(
                crm_opportunity=opportunity,
                is_cancelled=False,
            )
            .order_by("-created_at", "-id")
            .first()
        )
    if case is not None:
        return (
            DriverChangeRequest.objects.filter(
                crm_case=case,
                is_cancelled=False,
            )
            .order_by("-created_at", "-id")
            .first()
        )
    return None


def ensure_crm_primary_driver_request(
    *,
    opportunity=None,
    case=None,
    actor=None,
    force_even_if_validated: bool = False,
) -> tuple[DriverChangeRequest | None, bool]:
    """
    Idempotently create a Primary DriverChangeRequest for a CRM Closed Won opportunity
    (Add Primary) or Confirmed Return case (Remove Primary).
    Returns (request_obj, created_bool).
    """
    if opportunity is not None and case is not None:
        raise ValueError("Pass either opportunity or case, not both.")

    if opportunity is not None:
        med = (opportunity.medallion_no or "").strip().upper()
        hack = (opportunity.driver_hack or "").strip().upper()
        if not opportunity.is_closed_won or not med or not hack:
            return None, False
        if not force_even_if_validated and opportunity.insurance_validated:
            return None, False
        existing = get_active_crm_driver_request(opportunity=opportunity)
        if existing is not None:
            return existing, False

        item_kwargs = build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.ADD,
            hack_license=hack,
            sort_order=0,
            fallback_name=opportunity.driver_name,
        )
        with transaction.atomic():
            req_obj = DriverChangeRequest.objects.create(
                medallion_no=med,
                is_primary_driver=True,
                crm_opportunity=opportunity,
                add_timing=DriverChangeRequest.AddTiming.EARLIEST,
                mvr_payment_status="",
                notes=f"CRM Closed Won (Primary) — Opp #{opportunity.pk}",
                submitted_by=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
            )
            DriverChangeItem.objects.create(request=req_obj, **item_kwargs)
            req_obj.recalculate_auto_counts(save=True)
            AuditLog.objects.create(
                actor=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                module="driver_requests",
                record_id=str(req_obj.pk),
                action="DRIVER_REQUEST_CREATED_FROM_CRM",
                diff_json={
                    "kind": "opportunity",
                    "crm_id": opportunity.pk,
                    "medallion_no": req_obj.medallion_no,
                    "hack_license": item_kwargs["hack_license"],
                    "is_primary_driver": True,
                },
            )
        safe_reconcile_open_driver_requests([req_obj.pk])
        req_obj.refresh_from_db()
        invalidate_crm_cache()
        return req_obj, True

    if case is not None:
        med = (case.medallion_no or "").strip().upper()
        hack = (case.driver_hack or "").strip().upper()
        if not case.is_confirmed_return or not med or not hack:
            return None, False
        if not force_even_if_validated and case.insurance_validated:
            return None, False
        existing = get_active_crm_driver_request(case=case)
        if existing is not None:
            return existing, False

        item_kwargs = build_item_snapshot_kwargs(
            action=DriverChangeItem.Action.REMOVE,
            hack_license=hack,
            sort_order=0,
            fallback_name=case.contact_name,
        )
        with transaction.atomic():
            req_obj = DriverChangeRequest.objects.create(
                medallion_no=med,
                is_primary_driver=True,
                crm_case=case,
                remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
                mvr_payment_status=DriverChangeRequest.MvrPaymentStatus.NO_CHARGE,
                notes=f"CRM Return (Primary) — Case #{case.pk}",
                submitted_by=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
            )
            DriverChangeItem.objects.create(request=req_obj, **item_kwargs)
            req_obj.recalculate_auto_counts(save=True)
            AuditLog.objects.create(
                actor=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                module="driver_requests",
                record_id=str(req_obj.pk),
                action="DRIVER_REQUEST_CREATED_FROM_CRM",
                diff_json={
                    "kind": "case",
                    "crm_id": case.pk,
                    "medallion_no": req_obj.medallion_no,
                    "hack_license": item_kwargs["hack_license"],
                    "is_primary_driver": True,
                },
            )
        safe_reconcile_open_driver_requests([req_obj.pk])
        req_obj.refresh_from_db()
        invalidate_crm_cache()
        return req_obj, True

    return None, False


def sync_crm_insurance_from_driver_request(req_obj: DriverChangeRequest, *, actor=None) -> None:
    """
    Propagate DriverChangeRequest.ins_done state onto its linked CrmOpportunity or CrmCase.
    """
    if not req_obj.crm_opportunity_id and not req_obj.crm_case_id:
        return

    from apps.crm.models import CrmCase, CrmOpportunity

    actor_user = actor if (actor and getattr(actor, "is_authenticated", False)) else None
    if req_obj.crm_opportunity_id:
        opp = (
            CrmOpportunity.objects.select_for_update()
            .filter(pk=req_obj.crm_opportunity_id)
            .first()
        )
        if opp is not None and opp.insurance_validated != req_obj.ins_done:
            opp.insurance_validated = bool(req_obj.ins_done)
            opp.insurance_validated_at = req_obj.ins_done_at if req_obj.ins_done else None
            opp.insurance_validated_by = (
                (req_obj.ins_done_by or actor_user) if req_obj.ins_done else None
            )
            opp.updated_by = actor_user
            opp.save(
                update_fields=[
                    "insurance_validated",
                    "insurance_validated_at",
                    "insurance_validated_by",
                    "updated_by",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=actor_user,
                module="crm",
                record_id=str(opp.pk),
                action="CRM_OPPORTUNITY_INSURANCE_SYNCED_FROM_DR",
                diff_json={
                    "driver_request_id": req_obj.pk,
                    "medallion_no": opp.medallion_no,
                    "insurance_validated": opp.insurance_validated,
                },
            )

    if req_obj.crm_case_id:
        case = (
            CrmCase.objects.select_for_update()
            .filter(pk=req_obj.crm_case_id)
            .first()
        )
        if case is not None and case.insurance_validated != req_obj.ins_done:
            case.insurance_validated = bool(req_obj.ins_done)
            case.insurance_validated_at = req_obj.ins_done_at if req_obj.ins_done else None
            case.insurance_validated_by = (
                (req_obj.ins_done_by or actor_user) if req_obj.ins_done else None
            )
            case.updated_by = actor_user
            case.save(
                update_fields=[
                    "insurance_validated",
                    "insurance_validated_at",
                    "insurance_validated_by",
                    "updated_by",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=actor_user,
                module="crm",
                record_id=str(case.pk),
                action="CRM_CASE_INSURANCE_SYNCED_FROM_DR",
                diff_json={
                    "driver_request_id": req_obj.pk,
                    "medallion_no": case.medallion_no,
                    "insurance_validated": case.insurance_validated,
                },
            )

    invalidate_crm_cache()


def sync_driver_request_ins_from_crm(
    *,
    opportunity=None,
    case=None,
    ins_done: bool,
    actor=None,
) -> tuple[DriverChangeRequest | None, bool]:
    """
    Propagate CRM insurance_validated state onto an active linked DriverChangeRequest.
    Returns (req_obj_or_none, reopened_bool).
    """
    req_obj = get_active_crm_driver_request(opportunity=opportunity, case=case)
    if req_obj is None:
        return None, False

    if req_obj.ins_done == bool(ins_done):
        return req_obj, False

    actor_user = actor if (actor and getattr(actor, "is_authenticated", False)) else None
    now = timezone.now()
    req_obj.ins_done = bool(ins_done)
    req_obj.ins_done_at = now if ins_done else None
    req_obj.ins_done_by = actor_user if ins_done else None

    reopened = False
    if req_obj.is_completed:
        if req_obj.completed_at is None:
            req_obj.completed_at = now
    else:
        if req_obj.completed_at is not None:
            req_obj.completed_at = None
            reopened = True

    req_obj.save(
        update_fields=[
            "ins_done",
            "ins_done_at",
            "ins_done_by",
            "completed_at",
            "updated_at",
        ]
    )
    AuditLog.objects.create(
        actor=actor_user,
        module="driver_requests",
        record_id=str(req_obj.pk),
        action="DRIVER_REQUEST_INS_SYNCED_FROM_CRM",
        diff_json={
            "medallion_no": req_obj.medallion_no,
            "ins_done": req_obj.ins_done,
            "is_completed": req_obj.is_completed,
            "reopened": reopened,
        },
    )
    return req_obj, reopened
