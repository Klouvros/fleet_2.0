"""Fleet Inspections (TLC Inspection, Mile Run, State Inspection) compliance service."""

from __future__ import annotations

from datetime import date, datetime

from django.db.models import Q

from apps.core.cache_utils import CACHE_NS_OPS_DASHBOARD, cached_call
from apps.core.models import DashboardSettings
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion


def _safe_valid_date(val) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        converted = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = converted.date() if converted else val.date()
    elif isinstance(val, date):
        d = val
    else:
        return None
    if d.year < 2000 or d.year > 2099:
        return None
    return d


def _format_eastern_time(val) -> str:
    """Return Eastern Time clock display (e.g. '9:30 AM ET') if val is a datetime with non-midnight time."""
    if not isinstance(val, datetime):
        return ""
    dt_ny = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
    if dt_ny is None:
        return ""
    if dt_ny.year < 2000 or dt_ny.year > 2099:
        return ""
    if dt_ny.hour == 0 and dt_ny.minute == 0:
        return ""
    hour_12 = dt_ny.hour % 12 or 12
    return f"{hour_12}:{dt_ny.strftime('%M %p')} ET"


def _classify_date(target: date | None, today_ny: date, warn_days: int) -> dict:
    if target is None:
        return {
            "date": None,
            "status": "MISSING",
            "status_label": "Missing Date",
            "delta": None,
            "days_overdue": 0,
            "days_until_due": None,
        }
    delta = (target - today_ny).days
    if delta < 0:
        return {
            "date": target,
            "status": "OVERDUE",
            "status_label": f"Overdue ({abs(delta)}d)",
            "delta": delta,
            "days_overdue": abs(delta),
            "days_until_due": None,
        }
    if delta <= warn_days:
        return {
            "date": target,
            "status": "DUE_SOON",
            "status_label": "Due Today" if delta == 0 else f"Due in {delta}d",
            "delta": delta,
            "days_overdue": 0,
            "days_until_due": delta,
        }
    return {
        "date": target,
        "status": "OK",
        "status_label": f"OK ({delta}d)",
        "delta": delta,
        "days_overdue": 0,
        "days_until_due": delta,
    }


def _role_label(status_id: int | None) -> str:
    if status_id == 0:
        return "Primary"
    if status_id == 1:
        return "Secondary"
    return "Driver"


def _compute_fleet_inspection_compliance(today_ny: date) -> dict:
    cfg = DashboardSettings.get_cached_values()
    warn_days = {
        "tlc": int(cfg.get("tlc_inspection_warn_days") or 14),
        "mile_run": int(cfg.get("mile_run_warn_days") or 14),
        "state": int(cfg.get("state_inspection_warn_days") or 30),
    }

    # Query 1: Active medallions in Bekman's mirror
    raw_meds = list(
        PosMedallion.objects.active()
        .order_by("medallion_no", "-taxi_id")
        .values(
            "taxi_id",
            "medallion_no",
            "plate",
            "vin",
            "make_year",
            "maker",
            "model",
            "man_driver",
            "tlc_inspection_date",
            "mile_run_date",
            "state_inspection_date",
            "tlc_inspection",
            "mile_run",
            "state_inspection",
        )
    )
    meds_by_no: dict[str, dict] = {}
    for m in raw_meds:
        key = (m["medallion_no"] or "").strip().upper()
        if key and key not in meds_by_no:
            meds_by_no[key] = m

    med_keys = list(meds_by_no.keys())
    if not med_keys:
        return {
            "as_of": today_ny,
            "warn_days": warn_days,
            "summary": {
                "active_medallions": 0,
                "tlc": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
                "mile_run": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
                "state": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
                "total_any_overdue": 0,
                "total_any_due_soon": 0,
                "total_any_7d": 0,
                "total_any_14d": 0,
                "total_any_30d": 0,
                "total_any_missing": 0,
            },
            "rows": [],
        }

    # Query 2: Active driver assignments from Lease Cards (Primary + Secondary)
    lc_by_med: dict[str, list[dict]] = {}
    lc_seen_keys: dict[str, set[str]] = {}
    all_hacks: set[str] = set()
    for lc in (
        PosDriverLeaseCard.objects.filter(
            status_id__in=[0, 1],
            medallion_no__in=med_keys,
        )
        .order_by("medallion_no", "status_id", "id")
        .values("medallion_no", "hack_license", "driver_name", "status_id")
    ):
        mkey = (lc["medallion_no"] or "").strip().upper()
        hk = (lc["hack_license"] or "").strip().upper()
        dname = (lc["driver_name"] or "").strip()
        if hk:
            all_hacks.add(hk)
        if not mkey:
            continue
        dedup_key = hk or dname.lower()
        if not dedup_key:
            continue
        seen = lc_seen_keys.setdefault(mkey, set())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        lc_by_med.setdefault(mkey, []).append(
            {
                "hack_license": hk,
                "driver_name": dname,
                "status_id": lc["status_id"],
            }
        )

    # Query 3: Driver contact enrichment + PosDriver fallback when Lease Cards aren't present
    drv_by_hack: dict[str, dict] = {}
    drv_by_med: dict[str, list[dict]] = {}
    drv_med_seen: dict[str, set[str]] = {}
    drv_filter = Q(status_id__in=[0, 1], medallion_no__in=med_keys)
    if all_hacks:
        drv_filter = drv_filter | Q(hack_license__in=list(all_hacks))

    for d in (
        PosDriver.objects.filter(drv_filter)
        .order_by("status_id", "-driver_id")
        .values(
            "hack_license",
            "medallion_no",
            "first_name",
            "last_name",
            "cell_phone",
            "email",
            "status_id",
        )
    ):
        hk = (d["hack_license"] or "").strip().upper()
        mkey = (d["medallion_no"] or "").strip().upper()
        full_name = " ".join(p for p in (d["first_name"], d["last_name"]) if p).strip()
        info = {
            "hack_license": hk,
            "driver_name": full_name,
            "phone": (d["cell_phone"] or "").strip(),
            "email": (d["email"] or "").strip(),
            "status_id": d["status_id"],
        }
        if hk and hk not in drv_by_hack:
            drv_by_hack[hk] = info
        if mkey and d["status_id"] in (0, 1):
            dedup_key = hk or full_name.lower()
            if dedup_key:
                seen = drv_med_seen.setdefault(mkey, set())
                if dedup_key not in seen:
                    seen.add(dedup_key)
                    drv_by_med.setdefault(mkey, []).append(info)

    summary = {
        "active_medallions": len(med_keys),
        "tlc": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "mile_run": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "state": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "total_any_overdue": 0,
        "total_any_due_soon": 0,
        "total_any_7d": 0,
        "total_any_14d": 0,
        "total_any_30d": 0,
        "total_any_missing": 0,
    }
    rows: list[dict] = []

    for mkey in sorted(med_keys):
        m = meds_by_no[mkey]
        med_drivers: list[dict] = []
        seen_drv_keys: set[str] = set()

        for lc_item in lc_by_med.get(mkey, []):
            hk = lc_item["hack_license"]
            drv_info = drv_by_hack.get(hk) if hk else None
            name = (
                (drv_info["driver_name"] if drv_info else "")
                or lc_item["driver_name"]
            ).strip()
            dedup_key = hk or name.lower()
            if not dedup_key or dedup_key in seen_drv_keys:
                continue
            seen_drv_keys.add(dedup_key)
            sid = lc_item["status_id"]
            if sid is None and drv_info is not None:
                sid = drv_info["status_id"]
            med_drivers.append(
                {
                    "driver_name": name,
                    "hack_license": hk,
                    "phone": drv_info["phone"] if drv_info else "",
                    "email": drv_info["email"] if drv_info else "",
                    "status_id": sid,
                    "role_label": _role_label(sid),
                }
            )

        for drv_info in drv_by_med.get(mkey, []):
            hk = drv_info["hack_license"]
            name = drv_info["driver_name"]
            dedup_key = hk or name.lower()
            if not dedup_key or dedup_key in seen_drv_keys:
                continue
            seen_drv_keys.add(dedup_key)
            sid = drv_info["status_id"]
            med_drivers.append(
                {
                    "driver_name": name,
                    "hack_license": hk,
                    "phone": drv_info["phone"],
                    "email": drv_info["email"],
                    "status_id": sid,
                    "role_label": _role_label(sid),
                }
            )

        med_drivers.sort(
            key=lambda d: (
                0 if d["status_id"] == 0 else (1 if d["status_id"] == 1 else 2),
                d["driver_name"].lower(),
                d["hack_license"],
            )
        )

        primary_drv = med_drivers[0] if med_drivers else None
        driver_name = (
            (primary_drv["driver_name"] if primary_drv else "")
            or (m["man_driver"] or "").strip()
        )
        hack_license = primary_drv["hack_license"] if primary_drv else ""
        driver_phone = primary_drv["phone"] if primary_drv else ""
        driver_email = primary_drv["email"] if primary_drv else ""
        secondary_drivers = med_drivers[1:]

        tlc_dt = m["tlc_inspection_date"] or _safe_valid_date(m["tlc_inspection"])
        mile_dt = m["mile_run_date"] or _safe_valid_date(m["mile_run"])
        state_dt = m["state_inspection_date"] or _safe_valid_date(m["state_inspection"])
        tlc_time_display = _format_eastern_time(m["tlc_inspection"])

        tlc_info = _classify_date(tlc_dt, today_ny, warn_days["tlc"])
        tlc_info["time_display"] = tlc_time_display
        mile_info = _classify_date(mile_dt, today_ny, warn_days["mile_run"])
        state_info = _classify_date(state_dt, today_ny, warn_days["state"])

        summary["tlc"][tlc_info["status"].lower()] += 1
        summary["mile_run"][mile_info["status"].lower()] += 1
        summary["state"][state_info["status"].lower()] += 1

        statuses = (tlc_info["status"], mile_info["status"], state_info["status"])
        any_overdue = "OVERDUE" in statuses
        any_due_soon = "DUE_SOON" in statuses
        any_missing = "MISSING" in statuses
        if any_overdue:
            summary["total_any_overdue"] += 1
        if any_due_soon:
            summary["total_any_due_soon"] += 1
        if any_missing:
            summary["total_any_missing"] += 1

        deltas = [d for d in (tlc_info["delta"], mile_info["delta"], state_info["delta"]) if d is not None]
        if any(0 <= d <= 7 for d in deltas):
            summary["total_any_7d"] += 1
        if any(0 <= d <= 14 for d in deltas):
            summary["total_any_14d"] += 1
        if any(0 <= d <= 30 for d in deltas):
            summary["total_any_30d"] += 1

        worst_delta = min(deltas) if deltas else None
        max_days_overdue = max(
            tlc_info["days_overdue"], mile_info["days_overdue"], state_info["days_overdue"]
        )

        vehicle_desc = " ".join(
            p for p in (m["make_year"], m["maker"], m["model"]) if p
        ).strip()

        rows.append(
            {
                "medallion_no": mkey,
                "plate": (m["plate"] or "").strip(),
                "vin": (m["vin"] or "").strip(),
                "vehicle_desc": vehicle_desc,
                "driver_name": driver_name,
                "hack_license": hack_license,
                "driver_phone": driver_phone,
                "driver_email": driver_email,
                "drivers": med_drivers,
                "secondary_drivers": secondary_drivers,
                "tlc": tlc_info,
                "mile_run": mile_info,
                "state": state_info,
                "tlc_date": tlc_info["date"],
                "tlc_time_display": tlc_time_display,
                "mile_run_date": mile_info["date"],
                "state_date": state_info["date"],
                "tlc_status": tlc_info["status"],
                "mile_run_status": mile_info["status"],
                "state_status": state_info["status"],
                "any_overdue": any_overdue,
                "any_due_soon": any_due_soon,
                "any_missing": any_missing,
                "worst_delta": worst_delta,
                "max_days_overdue": max_days_overdue,
            }
        )

    return {
        "as_of": today_ny,
        "warn_days": warn_days,
        "summary": summary,
        "rows": rows,
    }


def get_fleet_inspection_compliance(*, as_of: date | None = None) -> dict:
    """
    Return fleet inspection compliance summary and per-medallion rows.
    Version-cached in CACHE_NS_OPS_DASHBOARD when as_of is None.
    """
    if as_of is not None:
        return _compute_fleet_inspection_compliance(as_of)

    today_ny = eastern_today()
    cfg = DashboardSettings.get_cached_values()
    cache_key = (
        f"inspections:{today_ny.isoformat()}"
        f":{cfg.get('tlc_inspection_warn_days', 14)}"
        f":{cfg.get('mile_run_warn_days', 14)}"
        f":{cfg.get('state_inspection_warn_days', 30)}"
    )
    return cached_call(
        CACHE_NS_OPS_DASHBOARD,
        cache_key,
        lambda: _compute_fleet_inspection_compliance(today_ny),
        timeout=300,
    )
