import re
from collections import defaultdict

from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from apps.core.models import AuditLog
from apps.driver_requests.curb import fetch_cab_drivers_from_curb, normalize_curb_hack
from apps.driver_requests.models import (
    CurbApiSettings,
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
        for action_name, diff_payload in audit_entries:
            AuditLog.objects.create(
                actor=actor,
                module="driver_requests",
                record_id=str(req.pk),
                action=action_name,
                diff_json=diff_payload,
            )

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

    for req in requests_list:
        med_key = (req.medallion_no or "").strip().upper()
        exact_hacks = exact_hacks_by_med.get(med_key, set())
        base_hacks = base_hacks_by_med.get(med_key, set())

        items = list(req.items.all())
        pending_descriptions: list[str] = []
        for item in items:
            item_hack = (item.hack_license or "").strip().upper()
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
