"""Fleet Inspections (TLC Inspection, Mile Run, State Inspection) compliance service."""

from __future__ import annotations

from datetime import date, datetime

from django.db.models import Q, Subquery

from apps.core.cache_utils import CACHE_NS_OPS_DASHBOARD, cached_call
from apps.core.models import DashboardSettings
from apps.core.modules import get_user_module_keys
from apps.core.permissions import ADMIN_GROUP_NAME
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.crm.models import CrmContact
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion
from apps.sms.services import clean_email, clean_phone

INSPECTION_OPS_MODULE_KEYS = frozenset(
    {"check_ins", "driver_requests", "hack_ups", "crm", "sms", "insurance_ops"}
)


def user_can_view_inspections(user) -> bool:
    """True for Superuser, Admin group, or any staff user with operational module access."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if user.groups.filter(name=ADMIN_GROUP_NAME).exists():
        return True
    allowed = get_user_module_keys(user)
    return bool(allowed & INSPECTION_OPS_MODULE_KEYS)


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
                "total_any_missing": 0,
            },
            "rows": [],
        }

    # Query 2: Active driver assignments from Lease Cards
    lc_by_med: dict[str, dict] = {}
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
        if hk:
            all_hacks.add(hk)
        if mkey and mkey not in lc_by_med:
            lc_by_med[mkey] = {
                "hack_license": hk,
                "driver_name": (lc["driver_name"] or "").strip(),
            }

    # Query 3: Driver contact enrichment + PosDriver fallback when Lease Cards aren't present
    drv_by_hack: dict[str, dict] = {}
    drv_by_med: dict[str, dict] = {}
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
        }
        if hk and hk not in drv_by_hack:
            drv_by_hack[hk] = info
        if mkey and d["status_id"] in (0, 1) and mkey not in drv_by_med:
            drv_by_med[mkey] = info

    summary = {
        "active_medallions": len(med_keys),
        "tlc": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "mile_run": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "state": {"overdue": 0, "due_soon": 0, "ok": 0, "missing": 0},
        "total_any_overdue": 0,
        "total_any_due_soon": 0,
        "total_any_missing": 0,
    }
    rows: list[dict] = []

    for mkey in sorted(med_keys):
        m = meds_by_no[mkey]
        lc_info = lc_by_med.get(mkey)
        drv_info = None
        if lc_info and lc_info["hack_license"]:
            drv_info = drv_by_hack.get(lc_info["hack_license"])
        if drv_info is None:
            drv_info = drv_by_med.get(mkey)

        driver_name = (
            (drv_info["driver_name"] if drv_info else "")
            or (lc_info["driver_name"] if lc_info else "")
            or (m["man_driver"] or "").strip()
        )
        hack_license = (
            (lc_info["hack_license"] if lc_info else "")
            or (drv_info["hack_license"] if drv_info else "")
        )
        driver_phone = drv_info["phone"] if drv_info else ""
        driver_email = drv_info["email"] if drv_info else ""

        tlc_dt = m["tlc_inspection_date"] or _safe_valid_date(m["tlc_inspection"])
        mile_dt = m["mile_run_date"] or _safe_valid_date(m["mile_run"])
        state_dt = m["state_inspection_date"] or _safe_valid_date(m["state_inspection"])

        tlc_info = _classify_date(tlc_dt, today_ny, warn_days["tlc"])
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
                "tlc": tlc_info,
                "mile_run": mile_info,
                "state": state_info,
                "tlc_date": tlc_info["date"],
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


def _compute_missing_driver_contacts_report() -> dict:
    # Query 1: Active driver assignments joined to active medallions via Subquery
    active_meds_sq = PosMedallion.objects.filter(status__iexact="ACTIVE").values(
        "medallion_no"
    )
    by_hack: dict[str, dict] = {}
    for lc in (
        PosDriverLeaseCard.objects.filter(
            Q(status_id__in=[0, 1]) | Q(status_id__isnull=True),
            medallion_no__in=Subquery(active_meds_sq),
        )
        .order_by("medallion_no", "status_id", "id")
        .values("medallion_no", "hack_license", "driver_name")
    ):
        med = (lc["medallion_no"] or "").strip().upper()
        hack = (lc["hack_license"] or "").strip().upper()
        if not hack or not med:
            continue
        entry = by_hack.setdefault(
            hack,
            {
                "hack_license": hack,
                "medallions": [],
                "medallions_set": set(),
                "lc_driver_name": "",
            },
        )
        if med not in entry["medallions_set"]:
            entry["medallions_set"].add(med)
            entry["medallions"].append(med)
        if not entry["lc_driver_name"] and (lc["driver_name"] or "").strip():
            entry["lc_driver_name"] = (lc["driver_name"] or "").strip()

    if not by_hack:
        return {
            "active_drivers_checked": 0,
            "total_flagged_drivers": 0,
            "missing_phone_count": 0,
            "missing_email_count": 0,
            "missing_both_count": 0,
            "rows": [],
        }

    active_hacks = sorted(by_hack.keys())

    # Query 3: Bekman's driver contact info & lease types
    pos_drv_map: dict[str, dict] = {}
    for d in (
        PosDriver.objects.filter(hack_license__in=active_hacks)
        .order_by("status_id", "-driver_id")
        .values(
            "hack_license",
            "first_name",
            "middle_initial",
            "last_name",
            "cell_phone",
            "email",
            "lease_type_txt",
            "status_id",
        )
    ):
        hk = (d["hack_license"] or "").strip().upper()
        if not hk:
            continue
        lt = (d["lease_type_txt"] or "").strip()
        full_name = " ".join(
            p.strip()
            for p in (d["first_name"], d["middle_initial"], d["last_name"])
            if p and p.strip()
        )
        if hk not in pos_drv_map:
            pos_drv_map[hk] = {
                "driver_name": full_name,
                "phone_raw": (d["cell_phone"] or "").strip(),
                "email_raw": (d["email"] or "").strip(),
                "lease_types": [lt] if lt else [],
            }
        else:
            existing = pos_drv_map[hk]
            if not existing["driver_name"] and full_name:
                existing["driver_name"] = full_name
            if not existing["phone_raw"] and (d["cell_phone"] or "").strip():
                existing["phone_raw"] = (d["cell_phone"] or "").strip()
            if not existing["email_raw"] and (d["email"] or "").strip():
                existing["email_raw"] = (d["email"] or "").strip()
            if lt and lt not in existing["lease_types"]:
                existing["lease_types"].append(lt)

    # Query 4: Informational CRM fallback lookup
    crm_map: dict[str, dict] = {}
    for c in CrmContact.objects.filter(hack_license__in=active_hacks).values(
        "hack_license", "phone", "email"
    ):
        hk = (c["hack_license"] or "").strip().upper()
        if hk:
            crm_map[hk] = {
                "phone": clean_phone(c["phone"]),
                "email": clean_email(c["email"]),
            }

    missing_phone_count = 0
    missing_email_count = 0
    missing_both_count = 0
    rows: list[dict] = []

    for hk in active_hacks:
        lc_entry = by_hack[hk]
        drv = pos_drv_map.get(hk, {})
        crm = crm_map.get(hk, {})

        driver_name = drv.get("driver_name") or lc_entry["lc_driver_name"] or hk
        phone_raw = drv.get("phone_raw", "")
        email_raw = drv.get("email_raw", "")

        valid_phone = clean_phone(phone_raw)
        valid_email = clean_email(email_raw)

        missing_phone = not bool(valid_phone)
        missing_email = not bool(valid_email)
        missing_both = missing_phone and missing_email

        if not (missing_phone or missing_email):
            continue

        if missing_phone:
            missing_phone_count += 1
        if missing_email:
            missing_email_count += 1
        if missing_both:
            missing_both_count += 1

        meds_sorted = sorted(lc_entry["medallions"])
        lease_types = drv.get("lease_types", [])
        crm_phone_fb = crm.get("phone", "") if missing_phone else ""
        crm_email_fb = crm.get("email", "") if missing_email else ""

        rows.append(
            {
                "hack_license": hk,
                "driver_name": driver_name,
                "medallions": meds_sorted,
                "medallions_display": ", ".join(meds_sorted),
                "lease_types": lease_types,
                "lease_types_display": ", ".join(lease_types) if lease_types else "—",
                "phone_raw": phone_raw,
                "email_raw": email_raw,
                "missing_phone": missing_phone,
                "missing_email": missing_email,
                "missing_both": missing_both,
                "phone_status_sort": "0_MISSING" if missing_phone else "1_VALID",
                "email_status_sort": "0_MISSING" if missing_email else "1_VALID",
                "crm_phone_fallback": crm_phone_fb,
                "crm_email_fallback": crm_email_fb,
            }
        )

    rows.sort(
        key=lambda r: (
            0 if r["missing_both"] else 1,
            0 if r["missing_phone"] else 1,
            r["driver_name"].lower(),
            r["hack_license"],
        )
    )

    return {
        "active_drivers_checked": len(active_hacks),
        "total_flagged_drivers": len(rows),
        "missing_phone_count": missing_phone_count,
        "missing_email_count": missing_email_count,
        "missing_both_count": missing_both_count,
        "rows": rows,
    }


def build_missing_driver_contacts_report(*, bypass_cache: bool = False) -> dict:
    """
    Return fleet report of active Bekman's drivers missing a valid phone number or email.
    Version-cached in CACHE_NS_OPS_DASHBOARD unless bypass_cache=True.
    """
    if bypass_cache:
        return _compute_missing_driver_contacts_report()
    return cached_call(
        CACHE_NS_OPS_DASHBOARD,
        "missing_driver_contacts",
        _compute_missing_driver_contacts_report,
        timeout=300,
    )
