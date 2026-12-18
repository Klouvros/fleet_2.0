"""Core operational dashboard services (Missing Driver Contacts & access helpers)."""

from __future__ import annotations

from django.db.models import Q, Subquery

from apps.core.cache_utils import CACHE_NS_OPS_DASHBOARD, cached_call
from apps.core.modules import get_user_module_keys, has_module_access
from apps.core.permissions import ADMIN_GROUP_NAME
from apps.crm.models import CrmContact
from apps.inspections.services import get_fleet_inspection_compliance
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion
from apps.sms.services import clean_email, clean_phone

OPS_CONTACT_ALERT_MODULE_KEYS = frozenset(
    {
        "check_ins",
        "driver_requests",
        "hack_ups",
        "crm",
        "sms",
        "insurance_ops",
        "inspections",
    }
)
INSPECTION_OPS_MODULE_KEYS = OPS_CONTACT_ALERT_MODULE_KEYS


def user_can_view_inspections(user) -> bool:
    """True if user has access to the Inspections & Mile Runs module."""
    return has_module_access(user, "inspections")


def user_can_view_ops_contact_alerts(user) -> bool:
    """True for Superuser, Admin group, or any staff user with operational module access."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if user.groups.filter(name=ADMIN_GROUP_NAME).exists():
        return True
    allowed = get_user_module_keys(user)
    return bool(allowed & OPS_CONTACT_ALERT_MODULE_KEYS)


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
