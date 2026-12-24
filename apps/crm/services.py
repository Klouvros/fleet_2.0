"""
CRM Services:
  1. Live NYC Open Data TLC License lookup (jb3k-j3gp) with 24h caching & graceful fallback
  2. Combined Driver lookup (Bekman's PosDriver + CrmContact + NYC TLC + Insurance Not-Approved)
  3. Live Medallion lookup (PosMedallion + PosDriverLeaseCard)
  4. Version-cached paginated board builders (Returns & Inventory, Opportunities,
     Insurance Handoff, Contacts) under CACHE_NS_CRM (600s TTL)
  5. Lightweight /ops/ dashboard scorecard summary
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from requests.adapters import HTTPAdapter

from apps.core.cache_utils import CACHE_NS_CRM, cached_call, invalidate_crm_cache
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
    is_case_confirmed_return,
    is_case_in_inventory,
    is_case_insurance_handoff,
    normalize_crm_hack,
    normalize_crm_medallion,
)
from apps.insurance.models import LiabilityPolicy, MedallionInsuranceLink
from apps.insurance.services import get_not_approved_driver_alert
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion

NYC_TLC_API_URL = "https://data.cityofnewyork.us/resource/jb3k-j3gp.json"
TLC_CACHE_TTL = 86400  # 24 hours
CRM_BOARD_CACHE_TTL = 600  # 10 minutes


def _parse_iso_date_prefix(raw: str | None) -> date | None:
    text = str(raw or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


# ============================================================================
# 1. Live NYC Open Data TLC License Check (jb3k-j3gp) + Batched Auto Sync
# ============================================================================


def _parse_tlc_api_row(row: dict, *, today: date | None = None) -> dict:
    """Normalize a single Socrata jb3k-j3gp payload row into standard TLC lookup fields."""
    today = today or eastern_today()
    raw_name = str(row.get("name") or "").strip()
    if "," in raw_name:
        parts = [p.strip() for p in raw_name.split(",") if p.strip()]
        tlc_name = f"{parts[1]} {parts[0]}".strip() if len(parts) >= 2 else raw_name
    else:
        tlc_name = raw_name

    exp_raw = str(row.get("expiration_date") or "").strip()
    exp_date = _parse_iso_date_prefix(exp_raw)
    exp_iso = exp_date.isoformat() if exp_date else None

    upd_raw = str(row.get("last_date_updated") or row.get("last_updated_date") or "").strip()
    upd_date = _parse_iso_date_prefix(upd_raw)
    upd_iso = upd_date.isoformat() if upd_date else (upd_raw[:10] if upd_raw else None)

    is_active = bool(exp_date >= today) if exp_date else True
    return {
        "found": True,
        "active": is_active,
        "tlc_name": tlc_name,
        "expiration_date": exp_iso,
        "last_updated": upd_iso,
        "error": None,
    }


def _persist_tlc_result(hk: str, result: dict, *, now: datetime | None = None) -> bool:
    """
    Persist a verified TLC result into CrmTlcStatus (and matching CrmContact).
    Never overwrites an existing valid status with an API error.
    Returns True if status or expiration_date changed (or row newly created).
    """
    if not hk or result.get("error"):
        return False

    check_ts = now or timezone.now()
    if result.get("found"):
        new_status = (
            CrmTlcStatus.Status.ACTIVE if result.get("active") else CrmTlcStatus.Status.EXPIRED
        )
    else:
        new_status = CrmTlcStatus.Status.NOT_FOUND

    exp_date = _parse_iso_date_prefix(result.get("expiration_date"))
    upd_date = _parse_iso_date_prefix(result.get("last_updated"))
    tlc_name = str(result.get("tlc_name") or "").strip()[:150]

    existing = CrmTlcStatus.objects.filter(hack_license=hk).first()
    changed = existing is None or (
        existing.status != new_status or existing.expiration_date != exp_date
    )

    CrmTlcStatus.objects.update_or_create(
        hack_license=hk,
        defaults={
            "status": new_status,
            "tlc_name": tlc_name,
            "expiration_date": exp_date,
            "source_last_updated": upd_date,
            "checked_at": check_ts,
            "error_message": "",
        },
    )

    contact = CrmContact.objects.filter(hack_license=hk).first()
    if contact is not None:
        update_fields = ["tlc_last_checked_at", "updated_at"]
        contact.tlc_last_checked_at = check_ts
        if exp_date is not None and contact.tlc_expiration_date != exp_date:
            contact.tlc_expiration_date = exp_date
            update_fields.append("tlc_expiration_date")
        contact.save(update_fields=update_fields)

    return changed


def _bulk_persist_tlc_batch(
    batch_results: list[tuple[str, dict]],
    existing_map: dict[str, tuple[str, date | None, datetime | None]],
    *,
    now: datetime,
) -> int:
    """
    Persist a batch of verified TLC results in <= 3 SQL queries total (1 bulk upsert on
    CrmTlcStatus + up to 2 queries to sync matching CrmContacts), without flooding Django cache.
    Updates `existing_map` in place and returns count of rows with changed status/expiration.
    """
    if not batch_results:
        return 0

    status_objs: list[CrmTlcStatus] = []
    exp_by_hack: dict[str, date | None] = {}
    batch_hacks: list[str] = []
    changed_cnt = 0

    for hk, res in batch_results:
        if not hk or res.get("error"):
            continue
        if res.get("found"):
            new_status = (
                CrmTlcStatus.Status.ACTIVE if res.get("active") else CrmTlcStatus.Status.EXPIRED
            )
        else:
            new_status = CrmTlcStatus.Status.NOT_FOUND

        exp_date = _parse_iso_date_prefix(res.get("expiration_date"))
        upd_date = _parse_iso_date_prefix(res.get("last_updated"))
        tlc_name = str(res.get("tlc_name") or "").strip()[:150]

        prev = existing_map.get(hk)
        if prev is None or prev[0] != new_status or prev[1] != exp_date:
            changed_cnt += 1

        status_objs.append(
            CrmTlcStatus(
                hack_license=hk,
                status=new_status,
                tlc_name=tlc_name,
                expiration_date=exp_date,
                source_last_updated=upd_date,
                checked_at=now,
                error_message="",
            )
        )
        exp_by_hack[hk] = exp_date
        batch_hacks.append(hk)
        existing_map[hk] = (new_status, exp_date, now)

    if not status_objs:
        return 0

    CrmTlcStatus.objects.bulk_create(
        status_objs,
        update_conflicts=True,
        unique_fields=["hack_license"],
        update_fields=[
            "status",
            "tlc_name",
            "expiration_date",
            "source_last_updated",
            "checked_at",
            "error_message",
        ],
    )

    contacts = list(CrmContact.objects.filter(hack_license__in=batch_hacks))
    if contacts:
        for contact in contacts:
            contact.tlc_last_checked_at = now
            contact.updated_at = now
            exp_date = exp_by_hack.get(contact.hack_license)
            if exp_date is not None and contact.tlc_expiration_date != exp_date:
                contact.tlc_expiration_date = exp_date
        CrmContact.objects.bulk_update(
            contacts,
            ["tlc_last_checked_at", "tlc_expiration_date", "updated_at"],
        )

    return changed_cnt


def lookup_tlc_license(
    hack_license: str,
    *,
    force_refresh: bool = False,
    persist: bool = True,
) -> dict:
    """
    Query NYC Open Data TLC Active Drivers dataset (`jb3k-j3gp`) for `hack_license`.
    Checks 24h FileBasedCache/LocMemCache first, then fresh DB `CrmTlcStatus` (24h),
    then live NYC Open Data API with graceful fallback.
    """
    hk = normalize_crm_hack(hack_license)
    if not hk:
        return {
            "found": False,
            "active": False,
            "tlc_name": "",
            "expiration_date": None,
            "last_updated": None,
            "error": "Enter a TLC hack license number.",
        }

    cfg = CrmSettings.get_solo()
    if not cfg.tlc_api_enabled:
        return {
            "found": False,
            "active": False,
            "tlc_name": "",
            "expiration_date": None,
            "last_updated": None,
            "error": "TLC API lookup is disabled in CRM Settings.",
        }

    cache_key = f"fleet2:crm:tlc:{hk}"
    if not force_refresh:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

        stale_cutoff = timezone.now() - timedelta(seconds=TLC_CACHE_TTL)
        try:
            db_row = CrmTlcStatus.objects.filter(hack_license=hk).first()
        except DatabaseError:
            db_row = None
        if (
            db_row is not None
            and db_row.status != CrmTlcStatus.Status.ERROR
            and db_row.checked_at is not None
            and db_row.checked_at >= stale_cutoff
        ):
            found = db_row.status in (
                CrmTlcStatus.Status.ACTIVE,
                CrmTlcStatus.Status.EXPIRED,
            )
            result = {
                "found": found,
                "active": bool(
                    db_row.status == CrmTlcStatus.Status.ACTIVE
                    and (db_row.expiration_date is None or db_row.expiration_date >= eastern_today())
                ),
                "tlc_name": db_row.tlc_name,
                "expiration_date": (
                    db_row.expiration_date.isoformat() if db_row.expiration_date else None
                ),
                "last_updated": (
                    db_row.source_last_updated.isoformat() if db_row.source_last_updated else None
                ),
                "error": None,
            }
            try:
                cache.set(cache_key, result, timeout=TLC_CACHE_TTL)
            except Exception:  # noqa: BLE001
                pass
            return result

    headers = {"Accept": "application/json"}
    if cfg.tlc_api_app_token:
        headers["X-App-Token"] = cfg.tlc_api_app_token.strip()

    try:
        resp = requests.get(
            NYC_TLC_API_URL,
            params={
                "license_number": hk,
                "$select": "license_number,name,expiration_date,last_updated_date",
                "$limit": 1,
            },
            headers=headers,
            timeout=(4, 8),
        )
        if resp.status_code != 200:
            return {
                "found": False,
                "active": False,
                "tlc_name": "",
                "expiration_date": None,
                "last_updated": None,
                "error": "API unavailable",
            }
        payload = resp.json()
        if not isinstance(payload, list):
            return {
                "found": False,
                "active": False,
                "tlc_name": "",
                "expiration_date": None,
                "last_updated": None,
                "error": "API unavailable",
            }
    except Exception:  # noqa: BLE001
        return {
            "found": False,
            "active": False,
            "tlc_name": "",
            "expiration_date": None,
            "last_updated": None,
            "error": "API unavailable",
        }

    if not payload:
        result = {
            "found": False,
            "active": False,
            "tlc_name": "",
            "expiration_date": None,
            "last_updated": None,
            "error": None,
        }
    else:
        row = payload[0] if isinstance(payload[0], dict) else {}
        result = _parse_tlc_api_row(row)

    try:
        cache.set(cache_key, result, timeout=TLC_CACHE_TTL)
    except Exception:  # noqa: BLE001
        pass

    if persist:
        try:
            if _persist_tlc_result(hk, result):
                invalidate_crm_cache()
        except DatabaseError:
            pass

    return result


def sync_crm_tlc_statuses(
    *,
    stale_hours: int = 24,
    batch_size: int = 200,
    max_batches_per_run: int = 5,
    workers: int = 4,
    force: bool = False,
    hacks: list[str] | None = None,
    dry_run: bool = False,
    progress_callback=None,
) -> dict:
    """
    Batch-verify directory hack licenses against NYC Open Data (`jb3k-j3gp`) using
    pooled HTTP keep-alive connections, `$select` projection, concurrent waves, and
    bulk DB upserts (<= 3 SQL queries per batch, zero FileBasedCache flooding).
    Prioritizes unchecked hacks first, then oldest stale checks (> stale_hours).
    Never overwrites existing verified records when the API fails or times out.
    """
    cfg = CrmSettings.get_solo()
    if not cfg.tlc_api_enabled:
        return {
            "skipped": True,
            "reason": "TLC API lookup is disabled in CRM Settings.",
            "checked": 0,
            "active": 0,
            "expired": 0,
            "not_found": 0,
            "changed": 0,
            "remaining": 0,
            "errors": [],
        }

    target_set: set[str] = set()
    if hacks is not None:
        for raw_hk in hacks:
            hk = normalize_crm_hack(raw_hk)
            if hk:
                target_set.add(hk)
    else:
        for raw_hk in CrmContact.objects.values_list("hack_license", flat=True):
            hk = normalize_crm_hack(raw_hk)
            if hk and not hk.startswith("PENDING"):
                target_set.add(hk)
        for raw_hk in CrmOpportunity.objects.exclude(driver_hack="").values_list(
            "driver_hack", flat=True
        ):
            hk = normalize_crm_hack(raw_hk)
            if hk:
                target_set.add(hk)
        pos_hacks = _safe_mirror_fetch(
            lambda: list(
                PosDriver.objects.exclude(hack_license__isnull=True)
                .exclude(hack_license="")
                .values_list("hack_license", flat=True)
            ),
            [],
        )
        for raw_hk in pos_hacks:
            hk = normalize_crm_hack(raw_hk)
            if hk:
                target_set.add(hk)

    if not target_set:
        return {
            "skipped": False,
            "total_hacks": 0,
            "stale_count": 0,
            "batches_planned": 0,
            "checked": 0,
            "active": 0,
            "expired": 0,
            "not_found": 0,
            "changed": 0,
            "remaining": 0,
            "errors": [],
        }

    now = timezone.now()
    stale_cutoff = now - timedelta(hours=max(1, int(stale_hours)))
    existing_map: dict[str, tuple[str, date | None, datetime | None]] = {
        hk: (st, exp_dt, chk)
        for hk, st, exp_dt, chk in CrmTlcStatus.objects.filter(
            hack_license__in=target_set
        ).values_list("hack_license", "status", "expiration_date", "checked_at")
    }

    unchecked: list[str] = []
    stale: list[tuple[datetime, str]] = []
    for hk in sorted(target_set):
        if force:
            unchecked.append(hk)
            continue
        rec = existing_map.get(hk)
        if rec is None:
            unchecked.append(hk)
        else:
            st, _exp_dt, chk = rec
            if st == CrmTlcStatus.Status.ERROR or chk is None or chk < stale_cutoff:
                stale.append((chk or datetime(2000, 1, 1, tzinfo=EASTERN_TZ), hk))

    stale.sort(key=lambda item: item[0])
    due_hacks = unchecked + [hk for _, hk in stale]
    eff_batch_size = max(1, min(int(batch_size or 200), 250))
    all_batches = [
        due_hacks[i : i + eff_batch_size] for i in range(0, len(due_hacks), eff_batch_size)
    ]
    if max_batches_per_run and max_batches_per_run > 0:
        batches_to_run = all_batches[: int(max_batches_per_run)]
    else:
        batches_to_run = all_batches

    if dry_run:
        return {
            "skipped": False,
            "total_hacks": len(target_set),
            "stale_count": len(due_hacks),
            "batches_planned": len(batches_to_run),
            "checked": 0,
            "active": 0,
            "expired": 0,
            "not_found": 0,
            "changed": 0,
            "remaining": len(due_hacks),
            "errors": [],
        }

    eff_workers = max(1, min(int(workers or 4), 6))
    today = eastern_today()
    checked = 0
    active_cnt = 0
    expired_cnt = 0
    not_found_cnt = 0
    changed_cnt = 0
    errors: list[str] = []

    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=eff_workers, pool_maxsize=eff_workers)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"Accept": "application/json"})
    if cfg.tlc_api_app_token:
        session.headers["X-App-Token"] = cfg.tlc_api_app_token.strip()

    def _fetch_batch(
        batch_idx: int, batch: list[str]
    ) -> tuple[int, list[str], dict[str, dict] | None, str | None, bool]:
        in_clause = ",".join(f"'{hk}'" for hk in batch)
        try:
            resp = session.get(
                NYC_TLC_API_URL,
                params={
                    "$select": "license_number,name,expiration_date,last_updated_date",
                    "$where": f"license_number in ({in_clause})",
                    "$limit": max(500, len(batch) * 2),
                },
                timeout=(5, 12),
            )
            if resp.status_code == 429 or resp.status_code >= 500:
                return (
                    batch_idx,
                    batch,
                    None,
                    f"Batch {batch_idx + 1}: HTTP {resp.status_code} (rate limited/server error)",
                    True,
                )
            if resp.status_code != 200:
                return batch_idx, batch, None, f"Batch {batch_idx + 1}: HTTP {resp.status_code}", False
            payload = resp.json()
            if not isinstance(payload, list):
                return (
                    batch_idx,
                    batch,
                    None,
                    f"Batch {batch_idx + 1}: unexpected JSON payload",
                    False,
                )
        except Exception as exc:  # noqa: BLE001
            return batch_idx, batch, None, f"Batch {batch_idx + 1}: {exc}", False

        found_by_hack: dict[str, dict] = {}
        for row in payload:
            if not isinstance(row, dict):
                continue
            row_hk = normalize_crm_hack(row.get("license_number"))
            if not row_hk:
                continue
            parsed = _parse_tlc_api_row(row, today=today)
            prev = found_by_hack.get(row_hk)
            if prev is None or (parsed["active"] and not prev["active"]):
                found_by_hack[row_hk] = parsed
        return batch_idx, batch, found_by_hack, None, False

    consecutive_failures = 0
    aborted = False
    empty_res = {
        "found": False,
        "active": False,
        "tlc_name": "",
        "expiration_date": None,
        "last_updated": None,
        "error": None,
    }

    try:
        for wave_start in range(0, len(batches_to_run), eff_workers):
            wave = [
                (wave_start + offset, b)
                for offset, b in enumerate(batches_to_run[wave_start : wave_start + eff_workers])
            ]
            wave_t0 = time.monotonic()
            if eff_workers > 1 and len(wave) > 1:
                with ThreadPoolExecutor(max_workers=eff_workers) as executor:
                    wave_results = list(
                        executor.map(lambda item: _fetch_batch(item[0], item[1]), wave)
                    )
            else:
                wave_results = [_fetch_batch(idx, b) for idx, b in wave]

            for _batch_idx, batch, found_by_hack, err_msg, is_circuit_trip in wave_results:
                if err_msg or found_by_hack is None:
                    errors.append(err_msg or "Batch failed")
                    consecutive_failures += 1
                    if is_circuit_trip or consecutive_failures >= 2:
                        aborted = True
                    continue

                consecutive_failures = 0
                batch_pairs: list[tuple[str, dict]] = []
                for hk in batch:
                    res = found_by_hack.get(hk, empty_res)
                    checked += 1
                    if res["found"]:
                        if res["active"]:
                            active_cnt += 1
                        else:
                            expired_cnt += 1
                    else:
                        not_found_cnt += 1
                    batch_pairs.append((hk, res))

                try:
                    changed_cnt += _bulk_persist_tlc_batch(
                        batch_pairs, existing_map, now=now
                    )
                except DatabaseError as exc:
                    errors.append(f"Batch {_batch_idx + 1} DB write: {exc}")

            if progress_callback is not None:
                wave_end_idx = min(wave_start + len(wave), len(batches_to_run))
                progress_callback(
                    wave_end_idx,
                    len(batches_to_run),
                    checked,
                    active_cnt,
                    expired_cnt,
                    not_found_cnt,
                    time.monotonic() - wave_t0,
                )

            if aborted:
                break
    finally:
        session.close()

    if changed_cnt > 0:
        invalidate_crm_cache()

    remaining_after = max(0, len(due_hacks) - checked)
    return {
        "skipped": False,
        "total_hacks": len(target_set),
        "stale_count": len(due_hacks),
        "batches_planned": len(batches_to_run),
        "checked": checked,
        "active": active_cnt,
        "expired": expired_cnt,
        "not_found": not_found_cnt,
        "changed": changed_cnt,
        "remaining": remaining_after,
        "errors": errors,
    }


# ============================================================================
# 2. Combined Driver Lookup & Medallion Lookup APIs
# ============================================================================

def _safe_mirror_fetch(fn, default):
    """Execute a read-only pos_mirror query with safe savepoint handling in atomic blocks."""
    try:
        if connection.in_atomic_block:
            with transaction.atomic():
                return fn()
        return fn()
    except DatabaseError:
        return default


def lookup_driver_combined(
    hack_license: str,
    *,
    include_tlc: bool = True,
    force_tlc: bool = False,
) -> dict:
    """
    Combine Bekman's PosDriver/LeaseCard + CrmContact + NYC TLC API + Insurance Not-Approved
    alert into a single JSON-serializable payload for CRM forms and Contacts tab.
    """
    hk = normalize_crm_hack(hack_license)
    if not hk:
        return {
            "hack": "",
            "bekmans": {"found": False},
            "crm_contact": {"found": False},
            "tlc": {
                "found": False,
                "active": False,
                "tlc_name": "",
                "expiration_date": None,
                "last_updated": None,
                "error": "Enter a hack license.",
            },
            "not_approved": None,
            "resolved": {"driver_name": "", "phone": "", "email": "", "medallion_no": ""},
        }

    # 1. Bekman's PosDriver + PosDriverLeaseCard
    def _fetch_bekmans():
        drv = (
            PosDriver.objects.filter(hack_license__iexact=hk)
            .order_by("status_id", "-driver_id")
            .first()
        )
        lc = (
            PosDriverLeaseCard.objects.filter(hack_license__iexact=hk)
            .order_by("status_id", "-card_dated")
            .first()
        )
        return drv, lc

    drv, lc = _safe_mirror_fetch(_fetch_bekmans, (None, None))
    bekmans: dict = {"found": False}
    if drv is not None or lc is not None:
        drv_name = (drv.full_name or drv.nickname or "").strip() if drv else ""
        if not drv_name and lc and lc.driver_name:
            drv_name = lc.driver_name.strip()
        med_no = normalize_crm_medallion(
            (lc.medallion_no if lc and lc.medallion_no else "")
            or (drv.medallion_no if drv and drv.medallion_no else "")
        )
        bekmans = {
            "found": True,
            "name": drv_name,
            "first_name": (drv.first_name or "").strip() if drv else "",
            "last_name": (drv.last_name or "").strip() if drv else "",
            "phone": ((drv.cell_phone or drv.home_phone or "").strip()) if drv else "",
            "email": (drv.email or "").strip() if drv else "",
            "medallion_no": med_no,
            "lease_type": (drv.lease_type_txt or "").strip() if drv else "",
            "status_id": drv.status_id if drv else (lc.status_id if lc else None),
            "is_active": bool(lc is not None or (drv is not None and drv.status_id in (0, 1))),
        }

    # 2. CrmContact fallback
    contact = CrmContact.objects.filter(hack_license=hk).first()
    crm_contact: dict = {"found": False}
    if contact is not None:
        crm_contact = {
            "found": True,
            "id": contact.pk,
            "name": contact.full_name,
            "first_name": contact.first_name,
            "last_name": contact.last_name,
            "phone": contact.phone,
            "email": contact.email,
            "lead_source": contact.lead_source,
            "contact_owner": contact.contact_owner,
            "tlc_expiration_date": (
                contact.tlc_expiration_date.isoformat() if contact.tlc_expiration_date else None
            ),
            "notes": contact.notes,
        }

    # 3. NYC Open Data TLC Check
    tlc = (
        lookup_tlc_license(hk, force_refresh=force_tlc)
        if include_tlc
        else {
            "found": False,
            "active": False,
            "tlc_name": "",
            "expiration_date": None,
            "last_updated": None,
            "error": None,
        }
    )

    # 4. Insurance Not Approved red-flag check
    raw_alert = get_not_approved_driver_alert(hk)
    not_approved = None
    if raw_alert:
        not_approved = {
            **raw_alert,
            "declined_date": (
                raw_alert["declined_date"].isoformat()
                if raw_alert.get("declined_date")
                else None
            ),
        }

    resolved_name = (
        bekmans.get("name")
        or crm_contact.get("name")
        or tlc.get("tlc_name")
        or ""
    )
    resolved_phone = bekmans.get("phone") or crm_contact.get("phone") or ""
    resolved_email = bekmans.get("email") or crm_contact.get("email") or ""
    resolved_med = bekmans.get("medallion_no") or ""

    return {
        "hack": hk,
        "bekmans": bekmans,
        "crm_contact": crm_contact,
        "tlc": tlc,
        "not_approved": not_approved,
        "resolved": {
            "driver_name": resolved_name,
            "phone": resolved_phone,
            "email": resolved_email,
            "medallion_no": resolved_med,
        },
    }


def lookup_medallion_details(medallion_no: str) -> dict:
    """
    Lookup live Bekman's vehicle & currently driving driver metadata for `medallion_no`.
    """
    med = normalize_crm_medallion(medallion_no)
    if not med:
        return {"found": False, "medallion_no": ""}

    def _fetch_med():
        pm = (
            PosMedallion.objects.filter(medallion_no__iexact=med)
            .order_by("status_id", "-taxi_id")
            .first()
        )
        lc = (
            PosDriverLeaseCard.objects.filter(medallion_no__iexact=med)
            .order_by("status_id", "-card_dated")
            .first()
        )
        drv = (
            PosDriver.objects.filter(medallion_no__iexact=med, status_id__in=[0, 1])
            .order_by("status_id", "-driver_id")
            .first()
        )
        return pm, lc, drv

    pm, lc, drv = _safe_mirror_fetch(_fetch_med, (None, None, None))
    if pm is None and lc is None and drv is None:
        return {"found": False, "medallion_no": med}

    raw_year = (pm.make_year or "").strip() if pm else ""
    veh_year = int(raw_year) if raw_year.isdigit() else None
    maker = (pm.maker or "").strip() if pm else ""
    model = (pm.model or "").strip() if pm else ""
    full_model = " ".join(p for p in (maker, model) if p).strip()

    cur_hack = normalize_crm_hack(
        (lc.hack_license if lc and lc.hack_license else "")
        or (drv.hack_license if drv and drv.hack_license else "")
    )
    cur_name = (
        (lc.driver_name or "").strip()
        if (lc and lc.driver_name)
        else ((drv.full_name or drv.nickname or "").strip() if drv else "")
    )

    return {
        "found": True,
        "medallion_no": med,
        "vehicle_year": veh_year,
        "vehicle_model": full_model,
        "make": maker,
        "model": model,
        "plate": (pm.plate or "").strip() if pm else "",
        "lease_type": (drv.lease_type_txt or "").strip() if drv else "",
        "current_driver_hack": cur_hack,
        "current_driver_name": cur_name,
        "ins_policy": (pm.ins_policy or "").strip() if pm else "",
        "status": (pm.status or "").strip() if pm else "",
    }


# ============================================================================
# 3. Version-Cached CRM Boards (Cases, Opportunities, Insurance Handoff, Contacts)
# ============================================================================

def get_dropdown_choices(category: str, *, include_current: str = "") -> list[tuple[str, str]]:
    """Return active CrmDropdownOption choices for forms, preserving any legacy current value."""
    labels = CrmDropdownOption.get_active_labels(category)
    cur = (include_current or "").strip()
    if cur and cur not in labels:
        labels = [cur, *labels]
    return [(lbl, lbl) for lbl in labels]


def _crm_return_group_info(marked: str | None) -> tuple[int, str]:
    """Return canonical display order rank and section label for CRM case marked status."""
    raw = (marked or "").strip()
    low = raw.lower()
    if low == "inventory":
        return 0, "Inventory"
    if low == "unavailable":
        return 1, "Unavailable"
    if low == "medallion returned":
        return 2, "Medallion Returned"
    if low == "new":
        return 3, "New"
    if low == "scheduled":
        return 4, "Scheduled"
    return 5, raw or "Other"


def _build_cases_board_base(today: date) -> dict:
    cfg = CrmSettings.get_solo()
    alert_days = int(cfg.inventory_alert_days or 14)
    cases = list(
        CrmCase.objects.select_related("validated_by", "insurance_validated_by").order_by(
            "-date_added", "-id"
        )
    )

    kpis = {
        "total_count": len(cases),
        "in_inventory_count": 0,
        "stale_inventory_count": 0,
        "scheduled_returns_count": 0,
        "available_count": 0,
        "reserved_count": 0,
        "unvalidated_count": 0,
        "avg_days_in_inventory": 0,
        "inventory_alert_days": alert_days,
    }
    inv_days_list: list[int] = []
    rows: list[dict] = []

    for c in cases:
        marked_low = (c.marked or "").strip().lower()
        up_low = (c.upcoming_status or "").strip().lower()
        in_inv = c.is_in_inventory
        is_confirmed_ret = c.is_confirmed_return
        days_inv = (
            max(0, ((c.lease_date or today) - c.return_date).days)
            if c.return_date is not None
            else None
        )
        is_stale = bool(in_inv and days_inv is not None and days_inv >= alert_days)
        is_sched = bool(marked_low == "scheduled" and c.return_date is None and c.lease_date is None)
        is_avail = bool((in_inv or is_sched) and up_low == "available" and c.lease_date is None)
        is_res = bool((in_inv or is_sched) and up_low == "reserved" and c.lease_date is None)
        grp_rank, grp_label = _crm_return_group_info(c.marked)

        if in_inv:
            kpis["in_inventory_count"] += 1
            if days_inv is not None:
                inv_days_list.append(days_inv)
        if is_stale:
            kpis["stale_inventory_count"] += 1
        if is_sched:
            kpis["scheduled_returns_count"] += 1
        if is_avail:
            kpis["available_count"] += 1
        if is_res:
            kpis["reserved_count"] += 1
        if is_confirmed_ret and not c.validated:
            kpis["unvalidated_count"] += 1

        rows.append(
            {
                "id": c.pk,
                "date_added": c.date_added,
                "medallion_no": c.medallion_no,
                "driver_hack": c.driver_hack,
                "contact_name": c.contact_name,
                "scheduled_return_date": c.scheduled_return_date,
                "return_reason": c.return_reason,
                "note": c.note,
                "vehicle_year": c.vehicle_year,
                "vehicle_model": c.vehicle_model,
                "marked": c.marked,
                "return_group_rank": grp_rank,
                "return_group": grp_label,
                "return_date": c.return_date,
                "return_datetime": c.return_datetime,
                "validated": c.validated,
                "validated_at": c.validated_at,
                "validated_by": c.validated_by.username if c.validated_by else "",
                "insurance_validated": c.insurance_validated,
                "is_confirmed_return": is_confirmed_ret,
                "upcoming_status": c.upcoming_status,
                "lease_date": c.lease_date,
                "upcoming_hack": c.upcoming_hack,
                "owner": c.owner,
                "days_in_inventory": days_inv,
                "is_in_inventory": in_inv,
                "is_stale_inventory": is_stale,
                "is_scheduled": is_sched,
                "is_available": is_avail,
                "is_reserved": is_res,
            }
        )

    if inv_days_list:
        kpis["avg_days_in_inventory"] = round(sum(inv_days_list) / len(inv_days_list))

    return {"rows": rows, "kpis": kpis, "inventory_alert_days": alert_days}


def build_cases_board(*, filter_mode: str = "inventory", query: str = "", as_of: date | None = None) -> dict:
    today = as_of or eastern_today()
    base = cached_call(
        CACHE_NS_CRM,
        f"cases_board:{today.isoformat()}",
        lambda: _build_cases_board_base(today),
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "inventory").strip().lower()
    if mode == "scheduled":
        filtered = [r for r in rows if r["is_scheduled"]]
    elif mode == "available":
        filtered = [r for r in rows if r["is_available"]]
    elif mode == "reserved":
        filtered = [r for r in rows if r["is_reserved"]]
    else:
        mode = "inventory"
        filtered = [r for r in rows if r["is_in_inventory"]]

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["contact_name"].lower()
            or q_low in r["upcoming_hack"].lower()
            or q_low in r["vehicle_model"].lower()
            or q_low in r["return_reason"].lower()
            or q_low in r["note"].lower()
            or q_low in r["owner"].lower()
        ]

    group_counts: dict[str, int] = {}
    for r in filtered:
        grp = r["return_group"]
        group_counts[grp] = group_counts.get(grp, 0) + 1

    rows_with_counts = [
        dict(r, return_group_count=group_counts[r["return_group"]])
        for r in filtered
    ]
    if mode in ("inventory", "available", "reserved"):
        rows_with_counts.sort(
            key=lambda r: (
                r["return_group_rank"],
                r["days_in_inventory"] is None,
                r["days_in_inventory"] or 0,
                -r["id"],
            )
        )

    return {
        "rows": rows_with_counts,
        "kpis": base["kpis"],
        "group_counts": group_counts,
        "filter_mode": mode,
        "inventory_alert_days": base["inventory_alert_days"],
    }


def _build_opportunities_board_base(today: date) -> dict:
    opps = list(
        CrmOpportunity.objects.select_related(
            "validated_by", "insurance_validated_by"
        ).order_by("-created_datetime", "-id")
    )
    kpis = {
        "total_count": len(opps),
        "open_count": 0,
        "follow_up_due_count": 0,
        "closed_won_count": 0,
        "closed_lost_count": 0,
        "unvalidated_count": 0,
    }
    rows: list[dict] = []
    for o in opps:
        is_open = o.is_open_pipeline
        is_won = o.is_closed_won
        is_lost = o.is_closed_lost
        is_fu_due = bool(is_open and o.follow_up_date is not None and o.follow_up_date <= today)

        if is_open:
            kpis["open_count"] += 1
        if is_fu_due:
            kpis["follow_up_due_count"] += 1
        if is_won:
            kpis["closed_won_count"] += 1
        if is_lost:
            kpis["closed_lost_count"] += 1
        if is_won and not o.validated:
            kpis["unvalidated_count"] += 1

        rows.append(
            {
                "id": o.pk,
                "created_datetime": o.created_datetime,
                "driver_hack": o.driver_hack,
                "driver_name": o.driver_name,
                "email": o.email,
                "phone": o.phone,
                "source": o.source,
                "model_looking_for": o.model_looking_for,
                "lease_looking_for": o.lease_looking_for,
                "quoted_amount": o.quoted_amount,
                "stage": o.stage,
                "lost_reason": o.lost_reason,
                "note": o.note,
                "follow_up_date": o.follow_up_date,
                "follow_up_notes": o.follow_up_notes,
                "owner": o.owner,
                "validated": o.validated,
                "validated_at": o.validated_at,
                "validated_by": o.validated_by.username if o.validated_by else "",
                "insurance_validated": o.insurance_validated,
                "close_date": o.close_date,
                "medallion_no": o.medallion_no,
                "lease_type": o.lease_type,
                "vehicle_model": o.vehicle_model,
                "vehicle_year": o.vehicle_year,
                "lease_amount": o.lease_amount,
                "is_open": is_open,
                "is_closed_won": is_won,
                "is_closed_lost": is_lost,
                "is_follow_up_due": is_fu_due,
            }
        )
    return {"rows": rows, "kpis": kpis}


def build_opportunities_board(
    *, filter_mode: str = "open", query: str = "", as_of: date | None = None
) -> dict:
    today = as_of or eastern_today()
    base = cached_call(
        CACHE_NS_CRM,
        f"opportunities_board:{today.isoformat()}",
        lambda: _build_opportunities_board_base(today),
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "open").strip().lower()
    if mode == "open":
        filtered = [r for r in rows if r["is_open"]]
    elif mode == "follow_up_due":
        filtered = [r for r in rows if r["is_follow_up_due"]]
    elif mode == "closed_won":
        filtered = [r for r in rows if r["is_closed_won"]]
    elif mode == "closed_lost":
        filtered = [r for r in rows if r["is_closed_lost"]]
    elif mode == "unvalidated":
        filtered = [r for r in rows if r["is_closed_won"] and not r["validated"]]
    else:
        mode = "all"
        filtered = rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["driver_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["phone"].lower()
            or q_low in r["email"].lower()
            or q_low in r["source"].lower()
            or q_low in r["model_looking_for"].lower()
            or q_low in r["note"].lower()
            or q_low in r["owner"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": base["kpis"],
        "filter_mode": mode,
    }


def _build_liability_policy_map(medallions: set[str]) -> dict[str, str]:
    """
    Bulk-resolve Liability Policy # per normalized medallion:
      1. PosMedallion.ins_policy (live Bekman's mirror, active status_id=0 prioritized)
      2. LiabilityPolicy.policy_number (is_active=True)
      3. MedallionInsuranceLink.liability_policy_no
    """
    if not medallions:
        return {}

    policy_by_med: dict[str, str] = {}

    def _fetch_pos_policies():
        return list(
            PosMedallion.objects.exclude(ins_policy__isnull=True)
            .exclude(ins_policy="")
            .order_by("status_id", "-taxi_id")
            .values_list("medallion_no", "ins_policy")
        )

    for raw_med, raw_pol in _safe_mirror_fetch(_fetch_pos_policies, []):
        med = normalize_crm_medallion(raw_med)
        pol = (raw_pol or "").strip().upper()
        if med and pol and med in medallions and med not in policy_by_med:
            policy_by_med[med] = pol

    missing = medallions - set(policy_by_med.keys())
    if missing:
        for raw_med, raw_pol in (
            LiabilityPolicy.objects.filter(is_active=True)
            .exclude(medallion_no="")
            .exclude(policy_number="")
            .values_list("medallion_no", "policy_number")
        ):
            med = normalize_crm_medallion(raw_med)
            pol = (raw_pol or "").strip().upper()
            if med and pol and med in missing and med not in policy_by_med:
                policy_by_med[med] = pol

    missing = medallions - set(policy_by_med.keys())
    if missing:
        for raw_med, raw_pol in (
            MedallionInsuranceLink.objects.exclude(liability_policy_no="")
            .values_list("medallion_no", "liability_policy_no")
        ):
            med = normalize_crm_medallion(raw_med)
            pol = (raw_pol or "").strip().upper()
            if med and pol and med in missing and med not in policy_by_med:
                policy_by_med[med] = pol

    return policy_by_med


def _build_insurance_handoff_base() -> dict:
    won_opps = list(
        CrmOpportunity.objects.filter(stage__iexact="Closed Won").select_related(
            "validated_by", "insurance_validated_by"
        )
    )
    raw_cases = list(
        CrmCase.objects.filter(
            Q(marked__iexact="Inventory")
            | Q(marked__iexact="Medallion Returned")
            | Q(marked__iexact="Medallion Returned to Owner")
            | (
                (Q(marked__iexact="New") | Q(marked__iexact="Unavailable"))
                & (~Q(driver_hack="") | ~Q(contact_name=""))
            )
            | (
                ~Q(marked__iexact="New")
                & ~Q(marked__iexact="Unavailable")
                & Q(return_date__isnull=False)
            )
        ).select_related("validated_by", "insurance_validated_by")
    )
    handoff_cases = [c for c in raw_cases if c.is_insurance_handoff_candidate]

    medallions = {
        m
        for m in [*(o.medallion_no for o in won_opps), *(c.medallion_no for c in handoff_cases)]
        if m
    }
    policy_by_med = _build_liability_policy_map(medallions)

    items: list[dict] = []
    pending_opps = 0
    pending_cases = 0
    validated_count = 0

    for o in won_opps:
        ev_date = o.close_date or (
            o.created_datetime.astimezone(EASTERN_TZ).date() if o.created_datetime else date(2000, 1, 1)
        )
        if o.insurance_validated:
            validated_count += 1
        else:
            pending_opps += 1
        items.append(
            {
                "kind": "opportunity",
                "id": o.pk,
                "action_label": "Add Primary (Closed Won)",
                "event_date": ev_date,
                "medallion_no": o.medallion_no,
                "policy_number": policy_by_med.get(o.medallion_no, ""),
                "driver_hack": o.driver_hack,
                "driver_name": o.driver_name,
                "vehicle_label": " ".join(
                    p for p in (str(o.vehicle_year or "").strip(), o.vehicle_model) if p
                ).strip(),
                "lease_or_reason": o.lease_type or o.lease_looking_for or "",
                "status_detail": o.stage,
                "owner": o.owner,
                "validated": o.validated,
                "validated_by": o.validated_by.username if o.validated_by else "",
                "insurance_validated": o.insurance_validated,
                "insurance_validated_at": o.insurance_validated_at,
                "insurance_validated_by": (
                    o.insurance_validated_by.username if o.insurance_validated_by else ""
                ),
                "edit_url": reverse("crm:opportunity_edit", kwargs={"pk": o.pk}),
            }
        )

    for c in handoff_cases:
        ev_date = c.return_date or c.date_added or date(2000, 1, 1)
        if c.insurance_validated:
            validated_count += 1
        else:
            pending_cases += 1
        items.append(
            {
                "kind": "case",
                "id": c.pk,
                "action_label": f"Remove Primary ({c.marked})",
                "event_date": ev_date,
                "medallion_no": c.medallion_no,
                "policy_number": policy_by_med.get(c.medallion_no, ""),
                "driver_hack": c.driver_hack,
                "driver_name": c.contact_name,
                "vehicle_label": " ".join(
                    p for p in (str(c.vehicle_year or "").strip(), c.vehicle_model) if p
                ).strip(),
                "lease_or_reason": c.return_reason,
                "status_detail": f"{c.marked} · {c.upcoming_status}",
                "owner": c.owner,
                "validated": c.validated,
                "validated_by": c.validated_by.username if c.validated_by else "",
                "insurance_validated": c.insurance_validated,
                "insurance_validated_at": c.insurance_validated_at,
                "insurance_validated_by": (
                    c.insurance_validated_by.username if c.insurance_validated_by else ""
                ),
                "edit_url": reverse("crm:case_edit", kwargs={"pk": c.pk}),
            }
        )

    items.sort(key=lambda r: (r["event_date"] or date(1970, 1, 1), r["id"]), reverse=True)
    pending_total = pending_opps + pending_cases
    return {
        "rows": items,
        "kpis": {
            "total_count": len(items),
            "pending_count": pending_total,
            "validated_count": validated_count,
            "pending_opps_count": pending_opps,
            "pending_cases_count": pending_cases,
        },
    }


def build_insurance_handoff_board(*, filter_mode: str = "pending", query: str = "") -> dict:
    base = cached_call(
        CACHE_NS_CRM,
        "insurance_handoff_board",
        _build_insurance_handoff_base,
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "pending").strip().lower()
    if mode == "pending":
        filtered = [r for r in rows if not r["insurance_validated"]]
    elif mode == "validated":
        filtered = [r for r in rows if r["insurance_validated"]]
    else:
        mode = "all"
        filtered = rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["policy_number"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["driver_name"].lower()
            or q_low in r["action_label"].lower()
            or q_low in r["owner"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": base["kpis"],
        "filter_mode": mode,
    }


def _build_price_management_base() -> dict:
    """
    Build Closed Won transaction ledger for manager price/terms validation.
    Cached under CACHE_NS_CRM (600s TTL).
    """
    opps = list(
        CrmOpportunity.objects.filter(stage__iexact="Closed Won")
        .select_related("validated_by", "insurance_validated_by")
        .order_by("-close_date", "-created_datetime", "-id")
    )
    rows: list[dict] = []
    pending_count = 0
    validated_count = 0
    with_concessions_count = 0

    for o in opps:
        has_concession = bool(
            (o.discount_amount is not None and o.discount_amount > 0)
            or (o.discount_term or "").strip()
            or (o.discount_notes or "").strip()
            or (o.starting_days_free is not None and o.starting_days_free > 0)
            or (o.starting_discount is not None and o.starting_discount > 0)
        )
        if o.validated:
            validated_count += 1
        else:
            pending_count += 1
        if has_concession:
            with_concessions_count += 1

        vehicle_label = " ".join(
            p for p in (str(o.vehicle_year or "").strip(), o.vehicle_model) if p
        ).strip()
        rows.append(
            {
                "id": o.pk,
                "close_date": o.close_date,
                "created_datetime": o.created_datetime,
                "driver_hack": o.driver_hack,
                "driver_name": o.driver_name,
                "phone": o.phone,
                "email": o.email,
                "source": o.source,
                "owner": o.owner,
                "medallion_no": o.medallion_no,
                "lease_type": o.lease_type,
                "vehicle_year": o.vehicle_year,
                "vehicle_model": o.vehicle_model,
                "vehicle_label": vehicle_label,
                "quoted_amount": o.quoted_amount,
                "lease_amount": o.lease_amount,
                "deposit": o.deposit,
                "deposit_weekly": o.deposit_weekly,
                "deposit_weeks": o.deposit_weeks,
                "deposit_notes": o.deposit_notes,
                "discount_amount": o.discount_amount,
                "discount_term": o.discount_term,
                "discount_notes": o.discount_notes,
                "starting_days_free": o.starting_days_free,
                "starting_discount": o.starting_discount,
                "note": o.note,
                "has_concession": has_concession,
                "validated": o.validated,
                "validated_at": o.validated_at,
                "validated_by": o.validated_by.username if o.validated_by else "",
                "insurance_validated": o.insurance_validated,
                "insurance_validated_at": o.insurance_validated_at,
                "insurance_validated_by": (
                    o.insurance_validated_by.username if o.insurance_validated_by else ""
                ),
            }
        )

    return {
        "rows": rows,
        "kpis": {
            "total_count": len(rows),
            "pending_count": pending_count,
            "validated_count": validated_count,
            "with_concessions_count": with_concessions_count,
        },
    }


def build_price_management_board(*, filter_mode: str = "pending", query: str = "") -> dict:
    base = cached_call(
        CACHE_NS_CRM,
        "price_management_board",
        _build_price_management_base,
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "pending").strip().lower()
    if mode == "pending":
        filtered = [r for r in rows if not r["validated"]]
    elif mode == "validated":
        filtered = [r for r in rows if r["validated"]]
    else:
        mode = "all"
        filtered = rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["driver_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["phone"].lower()
            or q_low in r["email"].lower()
            or q_low in r["lease_type"].lower()
            or q_low in r["vehicle_model"].lower()
            or q_low in r["source"].lower()
            or q_low in r["owner"].lower()
            or q_low in r["deposit_notes"].lower()
            or q_low in r["discount_term"].lower()
            or q_low in r["discount_notes"].lower()
            or q_low in r["note"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": base["kpis"],
        "filter_mode": mode,
    }


def _build_return_history_base(today: date) -> dict:
    """
    Build confirmed vehicle return ledger for manager return validation.
    Cached under CACHE_NS_CRM (600s TTL).
    """
    cfg = CrmSettings.get_solo()
    alert_days = int(cfg.inventory_alert_days or 14)
    cases = list(
        CrmCase.objects.filter(
            Q(return_date__isnull=False)
            | Q(marked__iexact="Inventory")
            | Q(marked__iexact="Medallion Returned")
            | Q(marked__iexact="Medallion Returned to Owner")
            | Q(marked__iexact="New")
            | Q(marked__iexact="Unavailable")
        )
        .select_related("validated_by", "insurance_validated_by")
        .order_by("-return_date", "-date_added", "-id")
    )

    rows: list[dict] = []
    pending_count = 0
    validated_count = 0
    inv_days_list: list[int] = []

    for c in cases:
        days_inv = (
            max(0, ((c.lease_date or today) - c.return_date).days)
            if c.return_date is not None
            else None
        )
        in_inv = c.is_in_inventory
        is_stale = bool(in_inv and days_inv is not None and days_inv >= alert_days)
        if days_inv is not None:
            inv_days_list.append(days_inv)
        if c.validated:
            validated_count += 1
        else:
            pending_count += 1

        vehicle_label = " ".join(
            p for p in (str(c.vehicle_year or "").strip(), c.vehicle_model) if p
        ).strip()
        rows.append(
            {
                "id": c.pk,
                "date_added": c.date_added,
                "medallion_no": c.medallion_no,
                "vehicle_year": c.vehicle_year,
                "vehicle_model": c.vehicle_model,
                "vehicle_label": vehicle_label,
                "driver_hack": c.driver_hack,
                "contact_name": c.contact_name,
                "scheduled_return_date": c.scheduled_return_date,
                "return_date": c.return_date,
                "return_datetime": c.return_datetime,
                "return_reason": c.return_reason,
                "marked": c.marked,
                "days_in_inventory": days_inv,
                "is_in_inventory": in_inv,
                "is_stale_inventory": is_stale,
                "upcoming_status": c.upcoming_status,
                "upcoming_hack": c.upcoming_hack,
                "lease_date": c.lease_date,
                "owner": c.owner,
                "note": c.note,
                "validated": c.validated,
                "validated_at": c.validated_at,
                "validated_by": c.validated_by.username if c.validated_by else "",
                "insurance_validated": c.insurance_validated,
                "insurance_validated_at": c.insurance_validated_at,
                "insurance_validated_by": (
                    c.insurance_validated_by.username if c.insurance_validated_by else ""
                ),
            }
        )

    avg_days = round(sum(inv_days_list) / len(inv_days_list)) if inv_days_list else 0
    return {
        "rows": rows,
        "kpis": {
            "total_count": len(rows),
            "pending_count": pending_count,
            "validated_count": validated_count,
            "avg_days_in_inventory": avg_days,
            "inventory_alert_days": alert_days,
        },
    }


def build_return_history_board(
    *, filter_mode: str = "pending", query: str = "", as_of: date | None = None
) -> dict:
    today = as_of or eastern_today()
    base = cached_call(
        CACHE_NS_CRM,
        f"return_history_board:{today.isoformat()}",
        lambda: _build_return_history_base(today),
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "pending").strip().lower()
    if mode == "pending":
        filtered = [r for r in rows if not r["validated"]]
    elif mode == "validated":
        filtered = [r for r in rows if r["validated"]]
    else:
        mode = "all"
        filtered = rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["contact_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["upcoming_hack"].lower()
            or q_low in r["vehicle_model"].lower()
            or q_low in r["return_reason"].lower()
            or q_low in r["marked"].lower()
            or q_low in r["upcoming_status"].lower()
            or q_low in r["owner"].lower()
            or q_low in r["note"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": base["kpis"],
        "filter_mode": mode,
    }


def _build_contacts_board_base(today: date | None = None) -> dict:
    """
    Build unified deduplicated contacts directory combining CrmContact + PosDriver +
    PosDriverLeaseCard + CrmTlcStatus using lightweight values_list() queries (zero N+1,
    cached 600s under CACHE_NS_CRM).
    """
    today = today or eastern_today()
    by_hack: dict[str, dict] = {}

    for (
        cid,
        hk_raw,
        fn,
        ln,
        email,
        phone,
        lead_src,
        owner,
        tlc_exp,
        notes,
    ) in CrmContact.objects.all().values_list(
        "id",
        "hack_license",
        "first_name",
        "last_name",
        "email",
        "phone",
        "lead_source",
        "contact_owner",
        "tlc_expiration_date",
        "notes",
    ):
        hk = normalize_crm_hack(hk_raw)
        if not hk:
            continue
        full_name = " ".join(p for p in ((fn or "").strip(), (ln or "").strip()) if p).strip()
        by_hack[hk] = {
            "crm_contact_id": cid,
            "hack_license": hk,
            "name": full_name,
            "phone": (phone or "").strip(),
            "email": (email or "").strip(),
            "lead_source": (lead_src or "").strip(),
            "contact_owner": (owner or "").strip(),
            "tlc_expiration_date": tlc_exp,
            "notes": (notes or "").strip(),
            "medallion_no": "",
            "lease_type": "",
            "is_active_fleet": False,
            "source_badge": "CRM Contact",
        }

    def _fetch_pos_drivers_and_cards():
        drv_rows = list(
            PosDriver.objects.exclude(hack_license__isnull=True)
            .exclude(hack_license="")
            .order_by("status_id", "-driver_id")
            .values_list(
                "hack_license",
                "first_name",
                "last_name",
                "nickname",
                "cell_phone",
                "home_phone",
                "email",
                "medallion_no",
                "lease_type_txt",
                "status_id",
                "tlc_exp",
            )
        )
        lc_rows = list(
            PosDriverLeaseCard.objects.exclude(hack_license__isnull=True)
            .exclude(hack_license="")
            .order_by("status_id", "-card_dated")
            .values_list("hack_license", "medallion_no", "driver_name", "status_id")
        )
        return drv_rows, lc_rows

    pos_rows, lease_card_rows = _safe_mirror_fetch(_fetch_pos_drivers_and_cards, ([], []))

    active_lc_by_hack: dict[str, tuple[str, str]] = {}
    for hk_raw, med_raw, drv_name, lc_status_id in lease_card_rows:
        if lc_status_id not in (None, 0, 1):
            continue
        hk = normalize_crm_hack(hk_raw)
        if hk and hk not in active_lc_by_hack:
            active_lc_by_hack[hk] = (
                normalize_crm_medallion(med_raw),
                (drv_name or "").strip(),
            )

    seen_pos: set[str] = set()
    for (
        hk_raw,
        fn,
        ln,
        nick,
        cell,
        home,
        email,
        med_raw,
        lt_txt,
        status_id,
        tlc_exp_dt,
    ) in pos_rows:
        hk = normalize_crm_hack(hk_raw)
        if not hk or hk in seen_pos:
            continue
        seen_pos.add(hk)
        pos_name = " ".join(p for p in ((fn or "").strip(), (ln or "").strip()) if p).strip() or (
            nick or ""
        ).strip()
        pos_phone = (cell or home or "").strip()
        pos_email = (email or "").strip()
        med = normalize_crm_medallion(med_raw)
        lc_info = active_lc_by_hack.get(hk)
        if not med and lc_info:
            med = lc_info[0]
        is_act = bool(status_id in (0, 1) or lc_info is not None)
        pos_tlc_date = tlc_exp_dt.date() if isinstance(tlc_exp_dt, datetime) else tlc_exp_dt

        existing = by_hack.get(hk)
        if existing is None:
            by_hack[hk] = {
                "crm_contact_id": None,
                "hack_license": hk,
                "name": pos_name,
                "phone": pos_phone,
                "email": pos_email,
                "lead_source": "",
                "contact_owner": "QML Fleet",
                "tlc_expiration_date": pos_tlc_date,
                "notes": "",
                "medallion_no": med,
                "lease_type": (lt_txt or "").strip(),
                "is_active_fleet": is_act,
                "source_badge": "Bekman's Active" if is_act else "Bekman's",
            }
        else:
            if not existing["name"]:
                existing["name"] = pos_name
            if not existing["phone"]:
                existing["phone"] = pos_phone
            if not existing["email"]:
                existing["email"] = pos_email
            if not existing["tlc_expiration_date"] and pos_tlc_date:
                existing["tlc_expiration_date"] = pos_tlc_date
            existing["medallion_no"] = med
            existing["lease_type"] = (lt_txt or "").strip()
            existing["is_active_fleet"] = is_act
            existing["source_badge"] = "Bekman's Active + CRM" if is_act else "Bekman's + CRM"

    # Also ensure any active lease card driver without a PosDriver row is marked active fleet
    for hk, (lc_med, lc_name) in active_lc_by_hack.items():
        existing = by_hack.get(hk)
        if existing is None:
            by_hack[hk] = {
                "crm_contact_id": None,
                "hack_license": hk,
                "name": lc_name,
                "phone": "",
                "email": "",
                "lead_source": "",
                "contact_owner": "QML Fleet",
                "tlc_expiration_date": None,
                "notes": "",
                "medallion_no": lc_med,
                "lease_type": "",
                "is_active_fleet": True,
                "source_badge": "Bekman's Active",
            }
        else:
            existing["is_active_fleet"] = True
            if not existing["medallion_no"] and lc_med:
                existing["medallion_no"] = lc_med
            if not existing["name"] and lc_name:
                existing["name"] = lc_name
            existing["source_badge"] = (
                "Bekman's Active + CRM" if existing["crm_contact_id"] else "Bekman's Active"
            )

    tlc_by_hack: dict[str, tuple[str, date | None, datetime | None, str]] = {}
    tlc_last_sync_at: datetime | None = None
    for hk_raw, tlc_st, tlc_exp_dt, chk_at, tlc_nm in CrmTlcStatus.objects.all().values_list(
        "hack_license", "status", "expiration_date", "checked_at", "tlc_name"
    ):
        hk = normalize_crm_hack(hk_raw)
        if not hk:
            continue
        tlc_by_hack[hk] = (tlc_st, tlc_exp_dt, chk_at, tlc_nm)
        if chk_at and (tlc_last_sync_at is None or chk_at > tlc_last_sync_at):
            tlc_last_sync_at = chk_at

    for hk, row in by_hack.items():
        tlc_rec = tlc_by_hack.get(hk)
        if tlc_rec is None:
            row["tlc_status"] = "PENDING"
            row["is_tlc_active"] = False
            row["tlc_checked_at"] = None
        else:
            raw_st, exp_dt, chk_at, tlc_nm = tlc_rec
            eff_st = raw_st
            if raw_st == CrmTlcStatus.Status.ACTIVE and exp_dt is not None and exp_dt < today:
                eff_st = CrmTlcStatus.Status.EXPIRED
            row["tlc_status"] = eff_st
            row["is_tlc_active"] = bool(eff_st == CrmTlcStatus.Status.ACTIVE)
            row["tlc_checked_at"] = chk_at
            if exp_dt is not None:
                row["tlc_expiration_date"] = exp_dt
            if not row["name"] and tlc_nm:
                row["name"] = tlc_nm
        row["is_prospect"] = bool((not row["is_active_fleet"]) and row["is_tlc_active"])

    rows = sorted(
        by_hack.values(),
        key=lambda r: (
            0 if r["is_active_fleet"] else 1,
            0 if r["is_prospect"] else 1,
            0 if r["crm_contact_id"] else 1,
            (r["name"] or r["hack_license"]).lower(),
        ),
    )

    kpis = {
        "total_count": len(rows),
        "active_fleet_count": sum(1 for r in rows if r["is_active_fleet"]),
        "crm_prospects_count": sum(1 for r in rows if r["is_prospect"]),
        "tlc_checked_count": sum(1 for r in rows if r["tlc_status"] != "PENDING"),
        "tlc_last_sync_at": tlc_last_sync_at,
    }
    return {"rows": rows, "kpis": kpis}


def build_contacts_board(
    *, filter_mode: str = "all", query: str = "", as_of: date | None = None
) -> dict:
    today = as_of or eastern_today()
    base = cached_call(
        CACHE_NS_CRM,
        f"contacts_board:{today.isoformat()}",
        lambda: _build_contacts_board_base(today),
        timeout=CRM_BOARD_CACHE_TTL,
    )
    rows = base["rows"]
    mode = (filter_mode or "all").strip().lower()
    if mode == "active_fleet":
        filtered = [r for r in rows if r["is_active_fleet"]]
    elif mode == "prospects":
        filtered = [r for r in rows if r["is_prospect"]]
    else:
        mode = "all"
        filtered = rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["hack_license"].lower()
            or q_low in r["name"].lower()
            or q_low in r["phone"].lower()
            or q_low in r["email"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["lead_source"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": base["kpis"],
        "filter_mode": mode,
    }


# ============================================================================
# 4. Lightweight /ops/ Scorecard Summary (Read-Only Aggregates)
# ============================================================================

def get_crm_ops_scorecard_summary(as_of: date | None = None) -> dict:
    """
    Lightweight read-only counts for /ops/ scorecard (gated behind has_module_access('crm')).
    Uses at most 3 lightweight queries (Settings threshold, Cases values_list, single Opps aggregate).
    """
    today = as_of or eastern_today()
    try:
        raw_alert = CrmSettings.objects.values_list("inventory_alert_days", flat=True).first()
        alert_days = int(raw_alert or 14)

        in_inventory = 0
        stale_inventory = 0
        scheduled_returns = 0
        pending_return_validation = 0
        pending_case_ins = 0
        for (
            marked,
            up_status,
            ret_dt,
            lease_dt,
            val,
            ins_val,
            drv_hack,
            contact_nm,
        ) in CrmCase.objects.values_list(
            "marked",
            "upcoming_status",
            "return_date",
            "lease_date",
            "validated",
            "insurance_validated",
            "driver_hack",
            "contact_name",
        ):
            m_low = (marked or "").strip().lower()
            is_inv = is_case_in_inventory(marked, up_status, lease_dt)
            if is_inv:
                in_inventory += 1
                if ret_dt is not None and (today - ret_dt).days >= alert_days:
                    stale_inventory += 1
            if m_low == "scheduled" and ret_dt is None and lease_dt is None:
                scheduled_returns += 1
            if is_case_confirmed_return(marked, ret_dt) and not val:
                pending_return_validation += 1
            if is_case_insurance_handoff(marked, ret_dt, drv_hack, contact_nm) and not ins_val:
                pending_case_ins += 1

        opp_agg = CrmOpportunity.objects.aggregate(
            overdue_fu=Count(
                "id",
                filter=(
                    ~Q(stage__iexact="Closed Won")
                    & ~Q(stage__iexact="Closed Lost")
                    & Q(follow_up_date__isnull=False, follow_up_date__lte=today)
                ),
            ),
            pending_price_val=Count(
                "id",
                filter=Q(stage__iexact="Closed Won", validated=False),
            ),
            pending_ins=Count(
                "id",
                filter=Q(stage__iexact="Closed Won", insurance_validated=False),
            ),
        )
        overdue_follow_ups = int(opp_agg.get("overdue_fu") or 0)
        pending_price_val = int(opp_agg.get("pending_price_val") or 0)
        pending_validations = pending_price_val + pending_return_validation
        pending_opp_ins = int(opp_agg.get("pending_ins") or 0)
        pending_ins_total = pending_opp_ins + pending_case_ins

        return {
            "in_inventory_count": in_inventory,
            "stale_inventory_count": stale_inventory,
            "scheduled_returns_count": scheduled_returns,
            "overdue_follow_ups_count": overdue_follow_ups,
            "pending_price_validation_count": pending_price_val,
            "pending_return_validation_count": pending_return_validation,
            "pending_validations_count": pending_validations,
            "pending_insurance_opps_count": pending_opp_ins,
            "pending_insurance_cases_count": pending_case_ins,
            "pending_insurance_handoff_count": pending_ins_total,
            "total_attention_count": (
                in_inventory
                + scheduled_returns
                + overdue_follow_ups
                + pending_validations
                + pending_ins_total
            ),
        }
    except DatabaseError:
        return {
            "in_inventory_count": 0,
            "stale_inventory_count": 0,
            "scheduled_returns_count": 0,
            "overdue_follow_ups_count": 0,
            "pending_price_validation_count": 0,
            "pending_return_validation_count": 0,
            "pending_validations_count": 0,
            "pending_insurance_opps_count": 0,
            "pending_insurance_cases_count": 0,
            "pending_insurance_handoff_count": 0,
            "total_attention_count": 0,
        }


def get_crm_purge_counts() -> dict[str, int]:
    """Return live row counts of CRM tables eligible for pre-transition purge."""
    return {
        "cases": CrmCase.objects.count(),
        "opportunities": CrmOpportunity.objects.count(),
        "contacts": CrmContact.objects.count(),
        "tlc_statuses": CrmTlcStatus.objects.count(),
    }


def purge_crm_data(*, clear_tlc_cache: bool = False, actor=None) -> dict[str, int]:
    """
    Atomically purge CRM operational data (CrmCase, CrmOpportunity, CrmContact)
    while preserving CrmSettings, CrmDropdownOption, CrmInventoryReportEmailConfig/Log,
    and (by default) CrmTlcStatus lookup cache.
    """
    from apps.core.cache_utils import invalidate_crm_cache
    from apps.core.models import AuditLog

    with transaction.atomic():
        counts = get_crm_purge_counts()
        deleted = {
            "cases": counts["cases"],
            "opportunities": counts["opportunities"],
            "contacts": counts["contacts"],
            "tlc_statuses": counts["tlc_statuses"] if clear_tlc_cache else 0,
        }
        CrmCase.objects.all().delete()
        CrmOpportunity.objects.all().delete()
        CrmContact.objects.all().delete()
        if clear_tlc_cache:
            CrmTlcStatus.objects.all().delete()
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id="purge_all",
            action="CRM_DATA_PURGED",
            diff_json={"deleted": deleted, "clear_tlc_cache": clear_tlc_cache},
        )
    invalidate_crm_cache()
    return deleted
