from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from django.db import DatabaseError, transaction

from apps.core.time_utils import eastern_today
from apps.insurance.models import (
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    WorkersCompDueItem,
    WorkersCompPolicy,
    normalize_derived_policy,
    normalize_lease_type,
)
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverLeaseCard,
    PosDriverPreset,
    PosMedallion,
)

ZERO = Decimal("0.00")
TWELVE = Decimal("12")
FIFTY_TWO = Decimal("52")
HUNDRED = Decimal("100")
TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")


def _q2(val) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _q4(val) -> Decimal:
    return Decimal(val or ZERO).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


# ============================================================================
# 1. Bekman's Lease-Note Surcharge Parser
# ============================================================================

# Ordered regex patterns capturing dollar amounts tied to real fleet surcharge phrasings
# (including common typos like SURCAHRGE / SURCHAGE).
_SURCHARGE_PATTERNS = (
    # e.g. "INCLUDES $35 MANAGER INSURANCE SURCHARGE", "$50 PROBATION SURCAHRGE", "$50 INSURANCE SURCHARGE"
    re.compile(
        r"(?:INCLUDES\s+)?(?P<amt>\$\s*\d+(?:\.\d{1,2})?)\s*(?:/\s*WK|WK|WEEKLY)?\s*"
        r"(?:[A-Z0-9+/&-]+\s+){0,4}?(?:SURC[AH]{1,3}R?G\w*|EXTRA\s+INS\w*|INSURANCE\s+SUR\w*)",
        re.IGNORECASE,
    ),
    # e.g. "INCLUDES $30 INSURANCE FOR PROBATION", "INCLUDES $35 MANAGER INSURANCE"
    re.compile(
        r"INCLUDES\s+(?P<amt>\$\s*\d+(?:\.\d{1,2})?)\s*(?:[A-Z0-9+/&-]+\s+){0,3}?(?:INSURANCE|PROBATION|MANAGER|SURC\w*)",
        re.IGNORECASE,
    ),
    # e.g. "EXTRA INSURANCE FOR INEXP $50", "SURCHARGE FOR ACCIDENT $40", "2 OR 3 DRIVER $50", "PKD $50"
    re.compile(
        r"(?:EXTRA\s+INSURANCE|INSURANCE\s+SUR\w*|SURC[AH]{1,3}R?G\w*|2\s*OR\s*3\s*DRIV\w*|2\+\s*DRIV\w*|MULTI[- ]?DRIV\w*|PKD|BKD)"
        r"[^$\n;,.]{0,45}?(?P<amt>\$\s*\d+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
)


def parse_bekmans_surcharge_note(note_text: str | None) -> dict:
    """
    Extract all weekly surcharge dollar amounts from Bekman's lease/driver notes.
    Deduplicates by exact `$amount` character position so stacked surcharges
    (e.g. "$35 Manager Insurance Surcharge + $50 Probation Surcahrge") sum cleanly
    without double-counting any single amount.
    """
    text = (note_text or "").strip()
    if not text or "$" not in text:
        return {
            "detected": False,
            "total_weekly": ZERO,
            "amounts": [],
            "matched_snippets": [],
        }

    found_by_pos: dict[int, tuple[Decimal, str]] = {}
    for pattern in _SURCHARGE_PATTERNS:
        for match in pattern.finditer(text):
            amt_start = match.start("amt")
            if amt_start in found_by_pos:
                continue
            raw_num = match.group("amt").replace("$", "").strip()
            try:
                val = _q2(Decimal(raw_num))
            except (InvalidOperation, ValueError):
                continue
            if val <= ZERO or val > Decimal("2000.00"):
                continue
            snippet = " ".join(match.group(0).split())[:100]
            found_by_pos[amt_start] = (val, snippet)

    ordered = [found_by_pos[pos] for pos in sorted(found_by_pos.keys())]
    amounts = [item[0] for item in ordered]
    snippets = [item[1] for item in ordered]
    total = _q2(sum(amounts, ZERO))
    return {
        "detected": bool(amounts),
        "total_weekly": total,
        "amounts": amounts,
        "matched_snippets": snippets,
    }


# ============================================================================
# 2. Live Bekman's + Fallback MedallionInsuranceLink Loader (Zero N+1)
# ============================================================================

def _norm_hack(raw: str | None) -> str:
    return (raw or "").strip().upper()


def _load_bekmans_insurance_maps() -> dict:
    """
    Bulk-load active Bekman's medallions, drivers, lease cards, active lease preset notes,
    and MedallionInsuranceLink fallback records inside safe savepoints.
    """
    active_pos_meds: dict[str, PosMedallion] = {}
    all_pos_meds: dict[str, PosMedallion] = {}
    drivers_by_med: dict[str, list[dict]] = defaultdict(list)
    active_meds_by_hack: dict[str, set[str]] = defaultdict(set)
    lease_type_by_med: dict[str, str] = {}
    notes_by_med: dict[str, list[str]] = defaultdict(list)

    try:
        with transaction.atomic():
            pms = list(PosMedallion.objects.all().order_by("medallion_no", "-taxi_id"))
        for pm in pms:
            med = (pm.medallion_no or "").strip().upper()
            if not med:
                continue
            is_act = pm.is_active
            if is_act and med not in active_pos_meds:
                active_pos_meds[med] = pm
            if med not in all_pos_meds or is_act:
                all_pos_meds[med] = pm
    except DatabaseError:
        pass

    CANONICAL_LEASE_TYPES = frozenset({"DOV", "WKLY", "MANAGER", "MOD"})
    driver_by_hack: dict[str, PosDriver] = {}
    driver_by_id: dict[int, PosDriver] = {}
    try:
        with transaction.atomic():
            active_drivers = list(
                PosDriver.objects.filter(status_id__in=(0, 1)).order_by("status_id", "driver_id")
            )
        for drv in active_drivers:
            driver_by_id[drv.driver_id] = drv
            hk = _norm_hack(drv.hack_license)
            if hk and hk not in driver_by_hack:
                driver_by_hack[hk] = drv
            med = (drv.medallion_no or "").strip().upper()
            if med:
                if drv.lease_type_txt:
                    cand_lt = normalize_lease_type(drv.lease_type_txt)
                    existing_lt = lease_type_by_med.get(med, "")
                    if not existing_lt or (
                        cand_lt in CANONICAL_LEASE_TYPES and existing_lt not in CANONICAL_LEASE_TYPES
                    ):
                        lease_type_by_med[med] = cand_lt
                if drv.pos_note and drv.pos_note.strip():
                    notes_by_med[med].append(drv.pos_note.strip())
    except DatabaseError:
        pass

    # Active lease preset notes (expense_type_id=1 MEDALLION LEASE or any active note mentioning surcharge)
    try:
        if driver_by_id:
            with transaction.atomic():
                presets = list(
                    PosDriverPreset.objects.filter(driver_id__in=driver_by_id.keys())
                    .exclude(deleted=True)
                    .exclude(pause=True)
                )
            for p in presets:
                if not p.note or not p.note.strip():
                    continue
                drv = driver_by_id.get(p.driver_id)
                med = (drv.medallion_no or "").strip().upper() if drv else ""
                if med:
                    notes_by_med[med].append(p.note.strip())
    except DatabaseError:
        pass

    # Primary source of truth for currently driving drivers: pos_driver_lease_cards
    seen_med_hack: set[tuple[str, str]] = set()
    try:
        with transaction.atomic():
            lease_cards = list(PosDriverLeaseCard.objects.all().order_by("medallion_no", "status_id", "driver_name"))
        for lc in lease_cards:
            med = (lc.medallion_no or "").strip().upper()
            hk = _norm_hack(lc.hack_license)
            if not med:
                continue
            key = (med, hk)
            if key in seen_med_hack:
                continue
            seen_med_hack.add(key)
            drv = driver_by_hack.get(hk)
            if drv and drv.lease_type_txt and med not in lease_type_by_med:
                lease_type_by_med[med] = normalize_lease_type(drv.lease_type_txt)
            if drv and drv.pos_note and drv.pos_note.strip():
                notes_by_med[med].append(drv.pos_note.strip())
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": (lc.driver_name or (drv.full_name if drv else "") or "").strip(),
                    "role": lc.role_label,
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)
    except DatabaseError:
        pass

    # Fallback: if lease_cards didn't populate a medallion's drivers, use active pos_drivers on that medallion
    for drv in driver_by_id.values():
        med = (drv.medallion_no or "").strip().upper()
        hk = _norm_hack(drv.hack_license)
        if not med:
            continue
        if (med, hk) in seen_med_hack:
            continue
        if not drivers_by_med.get(med):
            seen_med_hack.add((med, hk))
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": drv.full_name or drv.nickname or hk,
                    "role": "Primary" if drv.status_id == 0 else "Secondary",
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)

    # Also append medallion pos_note if it carries surcharge hints
    for med, pm in active_pos_meds.items():
        if pm.pos_note and pm.pos_note.strip():
            notes_by_med[med].append(pm.pos_note.strip())

    # Load MedallionInsuranceLink fallback map
    link_by_med: dict[str, MedallionInsuranceLink] = {
        lnk.medallion_no.upper(): lnk for lnk in MedallionInsuranceLink.objects.all()
    }
    for med, lnk in link_by_med.items():
        if not lease_type_by_med.get(med) and lnk.lease_type:
            lease_type_by_med[med] = normalize_lease_type(lnk.lease_type)
        if lnk.bekmans_lease_note and lnk.bekmans_lease_note.strip():
            existing_text = " | ".join(notes_by_med.get(med, []))
            if not existing_text or not parse_bekmans_surcharge_note(existing_text)["detected"]:
                notes_by_med[med].append(lnk.bekmans_lease_note.strip())
        if not drivers_by_med.get(med) and (lnk.bekmans_primary_driver_name or lnk.bekmans_primary_hack):
            hk = _norm_hack(lnk.bekmans_primary_hack)
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": lnk.bekmans_primary_driver_name or hk,
                    "role": "Primary",
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)

    # Deduplicate notes per medallion preserving order
    combined_note_by_med: dict[str, str] = {}
    for med, parts in notes_by_med.items():
        deduped = list(dict.fromkeys(p for p in parts if p))
        combined_note_by_med[med] = " | ".join(deduped)

    # Map live derived liability policy & WC policy candidate lists per medallion
    # (prefer Bekman's pos_medallions first, then MedallionInsuranceLink fallback)
    liab_policy_candidates_by_med: dict[str, list[str]] = {}
    liab_policy_no_by_med: dict[str, str] = {}
    med_by_derived_liab: dict[str, str] = {}
    wc_policy_candidates_by_med: dict[str, list[str]] = {}
    wc_policy_no_by_med: dict[str, str] = {}

    universe_meds = sorted(set(active_pos_meds.keys()) | set(link_by_med.keys()))
    for med in universe_meds:
        pm = active_pos_meds.get(med)
        lnk = link_by_med.get(med)
        pm_liab = normalize_derived_policy(pm.ins_policy) if (pm and pm.ins_policy) else ""
        lnk_liab = normalize_derived_policy(lnk.liability_policy_no) if (lnk and lnk.liability_policy_no) else ""
        liab_cands = list(dict.fromkeys(c for c in (pm_liab, lnk_liab) if c))
        if liab_cands:
            liab_policy_candidates_by_med[med] = liab_cands
            liab_policy_no_by_med[med] = liab_cands[0]
            for c in liab_cands:
                med_by_derived_liab.setdefault(c, med)

        pm_wc = (pm.wcomp_policy or "").strip().upper() if (pm and pm.wcomp_policy) else ""
        lnk_wc = (lnk.wc_policy_no or "").strip().upper() if (lnk and lnk.wc_policy_no) else ""
        wc_cands = list(dict.fromkeys(c for c in (pm_wc, lnk_wc) if c))
        if wc_cands:
            wc_policy_candidates_by_med[med] = wc_cands
            wc_policy_no_by_med[med] = wc_cands[0]

    return {
        "active_pos_meds": active_pos_meds,
        "all_pos_meds": all_pos_meds,
        "link_by_med": link_by_med,
        "drivers_by_med": drivers_by_med,
        "active_meds_by_hack": active_meds_by_hack,
        "lease_type_by_med": lease_type_by_med,
        "combined_note_by_med": combined_note_by_med,
        "liab_policy_no_by_med": liab_policy_no_by_med,
        "liab_policy_candidates_by_med": liab_policy_candidates_by_med,
        "med_by_derived_liab": med_by_derived_liab,
        "wc_policy_no_by_med": wc_policy_no_by_med,
        "wc_policy_candidates_by_med": wc_policy_candidates_by_med,
    }


# ============================================================================
# 3. Liability Financials Summary (Finance-Gated)
# ============================================================================

def compute_liability_summary(
    cfg: InsuranceSettings | None = None,
    *,
    lease_type_filter: str = "",
    flag_filter: str = "",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Compute fleet Liability Insurance totals, commission-adjusted net per-car monthly cost
    (for C-Suite Run-Rate P&L), per-policy carrier surcharge vs. billed QML surcharges,
    and active fleet coverage gaps.
    """
    settings_obj = cfg or InsuranceSettings.get_solo()
    maps = bekmans_maps or _load_bekmans_insurance_maps()

    # Pre-aggregate active MedallionSurcharge weekly amounts per medallion
    billed_weekly_by_med: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for sc in MedallionSurcharge.objects.filter(status=MedallionSurcharge.Status.ACTIVE):
        billed_weekly_by_med[sc.medallion_no.upper()] += Decimal(sc.weekly_amount or ZERO)

    active_policies = list(LiabilityPolicy.objects.filter(is_active=True))
    med_by_derived = maps["med_by_derived_liab"]
    lt_by_med = maps["lease_type_by_med"]

    rows: list[dict] = []
    total_annual = ZERO
    total_carrier_surcharge_annual = ZERO
    total_unrecovered_surcharge_annual = ZERO
    surcharged_count = 0
    under_billed_count = 0
    covered_meds: set[str] = set()
    covered_derived: set[str] = set()

    for pol in active_policies:
        derived = pol.derived_policy.upper()
        covered_derived.add(derived)
        resolved_med = med_by_derived.get(derived) or pol.medallion_no.upper()
        if resolved_med:
            covered_meds.add(resolved_med)
        resolved_lt = pol.lease_type or (lt_by_med.get(resolved_med, "") if resolved_med else "")
        regular_rate = pol.resolve_regular_rate(settings_obj, lease_type_override=resolved_lt)
        premium = _q2(pol.annual_premium)
        carrier_surcharge_annual = _q2(premium - regular_rate)
        carrier_surcharge_weekly = (
            _q2(carrier_surcharge_annual / FIFTY_TWO) if carrier_surcharge_annual > ZERO else ZERO
        )

        billed_wk = _q2(billed_weekly_by_med.get(resolved_med, ZERO)) if resolved_med else ZERO
        billed_yr = _q2(billed_wk * FIFTY_TWO)
        gap_annual = _q2(carrier_surcharge_annual - billed_yr) if carrier_surcharge_annual > ZERO else ZERO
        is_surcharged = carrier_surcharge_annual > Decimal("100.00")
        is_under_billed = bool(carrier_surcharge_annual > billed_yr + Decimal("52.00"))

        total_annual += premium
        if carrier_surcharge_annual > ZERO:
            total_carrier_surcharge_annual += carrier_surcharge_annual
        if is_surcharged:
            surcharged_count += 1
        if is_under_billed:
            under_billed_count += 1
            total_unrecovered_surcharge_annual += max(ZERO, gap_annual)

        rows.append(
            {
                "obj": pol,
                "id": pol.pk,
                "derived_policy": derived,
                "policy_number": pol.policy_number,
                "medallion_no": resolved_med,
                "insured_name": pol.insured_name,
                "lease_type": resolved_lt,
                "effective_date": pol.effective_date,
                "annual_premium": premium,
                "regular_rate": regular_rate,
                "carrier_surcharge_annual": carrier_surcharge_annual,
                "carrier_surcharge_weekly": carrier_surcharge_weekly,
                "billed_weekly": billed_wk,
                "billed_annual": billed_yr,
                "gap_annual": gap_annual,
                "is_surcharged": is_surcharged,
                "is_under_billed": is_under_billed,
                "statement_as_of": pol.statement_as_of,
                "notes": pol.notes,
            }
        )

    active_count = len(active_policies)
    total_annual = _q2(total_annual)
    net_factor = settings_obj.net_factor
    if active_count > 0:
        raw_avg_annual = total_annual / Decimal(active_count)
        avg_annual_premium = _q2(raw_avg_annual)
        avg_monthly_gross = _q2(raw_avg_annual / TWELVE)
        avg_annual_net = _q2(raw_avg_annual * net_factor)
        monthly_net_per_car = _q4((raw_avg_annual * net_factor) / TWELVE)
        total_annual_net = _q2(total_annual * net_factor)
    else:
        avg_annual_premium = ZERO
        avg_monthly_gross = ZERO
        avg_annual_net = ZERO
        monthly_net_per_car = Decimal("0.0000")
        total_annual_net = ZERO

    # Identify active fleet medallions missing a Liability policy
    fleet_meds = sorted(maps["active_pos_meds"].keys() or maps["link_by_med"].keys())
    missing_liability_meds: list[str] = []
    for med in fleet_meds:
        pol_cands = maps.get("liab_policy_candidates_by_med", {}).get(med, [])
        if med not in covered_meds and not any(c in covered_derived for c in pol_cands):
            missing_liability_meds.append(med)

    # Apply UI filters
    filtered = rows
    lt_f = normalize_lease_type(lease_type_filter) if lease_type_filter else ""
    if lt_f:
        filtered = [r for r in filtered if r["lease_type"] == lt_f]
    ff = (flag_filter or "").strip().lower()
    if ff == "surcharged":
        filtered = [r for r in filtered if r["is_surcharged"]]
    elif ff == "under_billed":
        filtered = [r for r in filtered if r["is_under_billed"]]
    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["derived_policy"].lower()
            or q_low in r["policy_number"].lower()
            or q_low in r["insured_name"].lower()
        ]

    return {
        "active_count": active_count,
        "total_annual_premium": total_annual,
        "total_annual_net": total_annual_net,
        "avg_annual_premium": avg_annual_premium,
        "avg_monthly_gross": avg_monthly_gross,
        "broker_commission_pct": Decimal(settings_obj.broker_commission_pct),
        "net_factor": net_factor,
        "avg_annual_net": avg_annual_net,
        "monthly_net_per_car": monthly_net_per_car,
        "surcharged_count": surcharged_count,
        "under_billed_count": under_billed_count,
        "total_carrier_surcharge_annual": _q2(total_carrier_surcharge_annual),
        "total_unrecovered_surcharge_annual": _q2(total_unrecovered_surcharge_annual),
        "missing_liability_medallions": missing_liability_meds,
        "missing_liability_count": len(missing_liability_meds),
        "rows": filtered,
        "all_rows_count": active_count,
    }


# ============================================================================
# 4. Workers' Comp Summary & Due Tracker (Finance-Gated)
# ============================================================================

def compute_wc_summary(
    *,
    filter_mode: str = "all",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Compute active Workers' Comp policies, per-medallion cost allocation, active fleet
    medallions missing a WC policy, and open WC Due / Pending Cancellations.
    """
    maps = bekmans_maps or _load_bekmans_insurance_maps()
    active_policies = list(WorkersCompPolicy.objects.filter(is_active=True))
    wc_policy_by_num = {p.policy_number.upper(): p for p in active_policies}

    # Anchor fleet medallions: active PosMedallion rows (or MedallionInsuranceLink if mirror empty)
    fleet_meds = sorted(maps["active_pos_meds"].keys() or maps["link_by_med"].keys())
    meds_by_wc_pol: dict[str, list[str]] = defaultdict(list)
    resolved_wc_pol_no_by_med: dict[str, str] = {}
    allocation_rows: list[dict] = []
    missing_wc_meds: list[str] = []

    for med in fleet_meds:
        wc_cands = maps.get("wc_policy_candidates_by_med", {}).get(med, [])
        wc_pol = None
        matched_pol_no = ""
        for cand in wc_cands:
            if cand in wc_policy_by_num:
                wc_pol = wc_policy_by_num[cand]
                matched_pol_no = cand
                break
        if wc_pol is not None:
            resolved_wc_pol_no_by_med[med] = matched_pol_no
            meds_by_wc_pol[wc_pol.policy_number.upper()].append(med)
        else:
            resolved_wc_pol_no_by_med[med] = wc_cands[0] if wc_cands else ""
            missing_wc_meds.append(med)

    policy_rows: list[dict] = []
    total_wc_annual = ZERO
    price_per_med_by_pol: dict[str, Decimal] = {}

    for pol in active_policies:
        pnum = pol.policy_number.upper()
        linked_meds = meds_by_wc_pol.get(pnum, [])
        med_count = len(linked_meds) or (pol.medallion_count_override or 0)
        prem = _q2(pol.annual_premium)
        total_wc_annual += prem
        price_per_med = _q2(prem / Decimal(med_count)) if med_count > 0 else ZERO
        price_per_med_by_pol[pnum] = price_per_med
        policy_rows.append(
            {
                "obj": pol,
                "id": pol.pk,
                "policy_number": pnum,
                "insured_name": pol.insured_name,
                "pay_plan": pol.pay_plan,
                "annual_premium": prem,
                "linked_medallion_count": med_count,
                "linked_medallions": linked_meds,
                "price_per_medallion": price_per_med,
                "notes": pol.notes,
            }
        )

    for med in fleet_meds:
        pol_no = resolved_wc_pol_no_by_med.get(med, "")
        wc_pol = wc_policy_by_num.get(pol_no) if pol_no else None
        pm = maps["active_pos_meds"].get(med)
        allocation_rows.append(
            {
                "medallion_no": med,
                "owner_name": (pm.owner_name or "").strip() if pm else "",
                "lease_type": maps["lease_type_by_med"].get(med, ""),
                "wc_policy_no": pol_no,
                "wc_policy": wc_pol,
                "insured_name": wc_pol.insured_name if wc_pol else "",
                "price_per_medallion": price_per_med_by_pol.get(pol_no, ZERO) if wc_pol else ZERO,
                "is_missing": wc_pol is None,
            }
        )

    total_wc_annual = _q2(total_wc_annual)
    linked_medallions_count = sum(len(v) for v in meds_by_wc_pol.values())
    if linked_medallions_count == 0:
        linked_medallions_count = sum(r["linked_medallion_count"] for r in policy_rows)

    avg_per_med_annual = (
        _q2(total_wc_annual / Decimal(linked_medallions_count))
        if linked_medallions_count > 0
        else ZERO
    )
    avg_per_med_monthly = _q2(avg_per_med_annual / TWELVE) if avg_per_med_annual > ZERO else ZERO

    # Open WC Due & Cancellations
    open_due_qs = list(WorkersCompDueItem.objects.filter(is_resolved=False))
    resolved_due_count = WorkersCompDueItem.objects.filter(is_resolved=True).count()
    due_rows: list[dict] = []
    total_asof_due = ZERO
    pending_cancellations_count = 0

    for item in open_due_qs:
        total_asof_due += _q2(item.asof_due_amt)
        has_cancel = bool(item.can_date or (item.can_pend or "").strip())
        if has_cancel:
            pending_cancellations_count += 1
        linked_med = item.medallion_no
        if not linked_med:
            meds_on_pol = meds_by_wc_pol.get(item.policy_number.upper(), [])
            if len(meds_on_pol) == 1:
                linked_med = meds_on_pol[0]
            elif len(meds_on_pol) > 1:
                linked_med = f"{meds_on_pol[0]} (+{len(meds_on_pol) - 1})"
        due_rows.append(
            {
                "obj": item,
                "id": item.pk,
                "policy_number": item.policy_number,
                "medallion_no": linked_med,
                "insured_name": item.insured_name,
                "pay_plan": item.pay_plan,
                "eff_date": item.eff_date,
                "pol_annual": _q2(item.pol_annual),
                "paid_amt": _q2(item.paid_amt),
                "asof_due_amt": _q2(item.asof_due_amt),
                "pol_total_due": _q2(item.pol_total_due),
                "can_date": item.can_date,
                "can_reason": item.can_reason,
                "can_pend": item.can_pend,
                "has_cancel": has_cancel,
                "last_inst_due_dt": item.last_inst_due_dt,
                "next_inst_due_dt": item.next_inst_due_dt,
                "computed_due_date": item.computed_due_date,
                "asof_date": item.asof_date,
            }
        )

    due_rows.sort(
        key=lambda r: (
            0 if r["has_cancel"] else 1,
            r["can_date"] or date(2099, 12, 31),
            r["computed_due_date"] or date(2099, 12, 31),
            r["policy_number"],
        )
    )

    # Apply UI filters to policies, allocations, and due items
    q_low = (query or "").strip().lower()
    filtered_policies = policy_rows
    filtered_allocations = allocation_rows
    filtered_due = due_rows

    if (filter_mode or "").strip().lower() == "missing_wc":
        filtered_allocations = [r for r in filtered_allocations if r["is_missing"]]

    if q_low:
        filtered_policies = [
            r
            for r in filtered_policies
            if q_low in r["policy_number"].lower()
            or q_low in r["insured_name"].lower()
            or any(q_low in m.lower() for m in r["linked_medallions"])
        ]
        filtered_allocations = [
            r
            for r in filtered_allocations
            if q_low in r["medallion_no"].lower()
            or q_low in r["wc_policy_no"].lower()
            or q_low in r["owner_name"].lower()
            or q_low in r["insured_name"].lower()
        ]
        filtered_due = [
            r
            for r in filtered_due
            if q_low in r["policy_number"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["insured_name"].lower()
            or q_low in r["can_reason"].lower()
        ]

    return {
        "active_count": len(active_policies),
        "total_wc_annual": total_wc_annual,
        "linked_medallions_count": linked_medallions_count,
        "fleet_medallions_count": len(fleet_meds),
        "missing_wc_medallions": missing_wc_meds,
        "missing_wc_count": len(missing_wc_meds),
        "avg_per_medallion_annual": avg_per_med_annual,
        "avg_per_medallion_monthly": avg_per_med_monthly,
        "open_due_count": len(open_due_qs),
        "resolved_due_count": resolved_due_count,
        "total_asof_due": _q2(total_asof_due),
        "pending_cancellations_count": pending_cancellations_count,
        "policy_rows": filtered_policies,
        "allocation_rows": filtered_allocations,
        "due_rows": filtered_due,
    }


# ============================================================================
# 5. Medallion-First Surcharges Board (Operations-Safe — Zero Finance Secrets)
# ============================================================================

def build_surcharge_medallion_board(
    *,
    filter_mode: str = "all",
    query: str = "",
    as_of: date | None = None,
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Build the Medallion-First Surcharges board for /ops/insurance/.
    NOTE: Strictly omits broker commission %, total fleet liability spend, and WC spend.
    """
    today = as_of or eastern_today()
    exp_cutoff = today + timedelta(days=30)
    settings_obj = InsuranceSettings.get_solo()
    maps = bekmans_maps or _load_bekmans_insurance_maps()

    # Load all surcharges grouped by medallion
    active_sc_by_med: dict[str, list[MedallionSurcharge]] = defaultdict(list)
    ended_sc_by_med: dict[str, list[MedallionSurcharge]] = defaultdict(list)
    for sc in MedallionSurcharge.objects.all().order_by("medallion_no", "-created_at"):
        m_key = sc.medallion_no.upper()
        if sc.status == MedallionSurcharge.Status.ACTIVE:
            active_sc_by_med[m_key].append(sc)
        else:
            ended_sc_by_med[m_key].append(sc)

    # Map active liability policies cleanly (carrier surcharge ONLY — never expose fleet financials)
    liab_by_derived: dict[str, LiabilityPolicy] = {}
    liab_by_med: dict[str, LiabilityPolicy] = {}
    for lp in LiabilityPolicy.objects.filter(is_active=True):
        liab_by_derived[lp.derived_policy.upper()] = lp
        if lp.medallion_no:
            liab_by_med[lp.medallion_no.upper()] = lp

    active_pos_meds = maps["active_pos_meds"]
    link_by_med = maps["link_by_med"]
    base_universe = set(active_pos_meds.keys()) if active_pos_meds else set(link_by_med.keys())
    universe = sorted(base_universe | set(active_sc_by_med.keys()))

    active_meds_by_hack = maps["active_meds_by_hack"]
    drivers_by_med = maps["drivers_by_med"]
    lt_by_med = maps["lease_type_by_med"]
    note_by_med = maps["combined_note_by_med"]
    liab_pol_no_by_med = maps["liab_policy_no_by_med"]

    all_rows: list[dict] = []
    kpis = {
        "active_fleet": len(base_universe),
        "carrier_surcharged": 0,
        "qml_surcharged": 0,
        "under_charged_count": 0,
        "under_charged_gap_annual": ZERO,
        "should_not_count": 0,
        "bekmans_mismatch_count": 0,
        "driver_switched_count": 0,
        "expiring_soon_count": 0,
    }

    for med in universe:
        is_active_med = med in base_universe
        lease_type = lt_by_med.get(med, "")
        drivers = drivers_by_med.get(med, [])
        current_hacks_on_med = {d["hack"] for d in drivers if d.get("hack")}

        pol_cands = maps.get("liab_policy_candidates_by_med", {}).get(med, [])
        liab_pol = None
        for cand in pol_cands:
            if cand in liab_by_derived:
                liab_pol = liab_by_derived[cand]
                break
        if liab_pol is None:
            liab_pol = liab_by_med.get(med)
        if liab_pol is not None:
            canonical_lts = ("DOV", "WKLY", "MANAGER", "MOD")
            eff_lt = (
                lease_type
                if lease_type in canonical_lts
                else (liab_pol.lease_type or lease_type)
            )
            regular_rate = liab_pol.resolve_regular_rate(settings_obj, lease_type_override=eff_lt)
            carrier_surcharge_annual = max(ZERO, _q2(Decimal(liab_pol.annual_premium) - regular_rate))
        else:
            eff_lt = lease_type
            regular_rate = settings_obj.get_regular_rate_for_lease_type(eff_lt)
            carrier_surcharge_annual = ZERO
        carrier_surcharge_weekly = (
            _q2(carrier_surcharge_annual / FIFTY_TWO) if carrier_surcharge_annual > ZERO else ZERO
        )

        active_scs = active_sc_by_med.get(med, [])
        ended_scs = ended_sc_by_med.get(med, [])
        qml_weekly = _q2(sum((Decimal(s.weekly_amount or ZERO) for s in active_scs), ZERO))
        qml_annual = _q2(qml_weekly * FIFTY_TWO)

        # Pending carrier quote extra (if a surcharge carries is_new_quote_pending & new_quote_annual)
        pending_quote_extra_annual = ZERO
        has_pending_quote = False
        for s in active_scs:
            if s.is_new_quote_pending:
                has_pending_quote = True
                if s.new_quote_annual is not None:
                    quote_extra = max(ZERO, _q2(Decimal(s.new_quote_annual) - regular_rate))
                    if quote_extra > pending_quote_extra_annual:
                        pending_quote_extra_annual = quote_extra
        pending_quote_extra_weekly = (
            _q2(pending_quote_extra_annual / FIFTY_TWO) if pending_quote_extra_annual > ZERO else ZERO
        )

        raw_note = note_by_med.get(med, "")
        parsed_note = parse_bekmans_surcharge_note(raw_note)
        bekmans_weekly = parsed_note["total_weekly"]

        # Cross-check status between Fleet 2.0 active surcharges and Bekman's lease note
        if qml_weekly > ZERO and bekmans_weekly > ZERO:
            if abs(qml_weekly - bekmans_weekly) <= Decimal("1.00"):
                cross_check_status = "MATCHED"
            else:
                cross_check_status = "AMOUNT_MISMATCH"
        elif qml_weekly > ZERO and bekmans_weekly == ZERO:
            cross_check_status = "MISSING_IN_BEKMANS"
        elif qml_weekly == ZERO and bekmans_weekly > ZERO:
            cross_check_status = "UNLOGGED_IN_FLEET2"
        else:
            cross_check_status = "NONE"

        # Exception flags
        effective_carrier_annual = max(carrier_surcharge_annual, pending_quote_extra_annual)
        under_charged = bool(effective_carrier_annual > qml_annual + Decimal("52.00"))
        under_charged_gap = max(ZERO, _q2(effective_carrier_annual - qml_annual)) if under_charged else ZERO

        all_reason_codes = {code for s in active_scs for code in (s.reason_codes or [])}
        has_non_carrier_reason = bool(all_reason_codes & {"MANAGER", "MULTI_DRIVER", "NO_WC"})
        all_past_expiration = bool(
            active_scs and all(s.expiration_date is not None and s.expiration_date < today for s in active_scs)
        )
        should_not_be_surcharged = bool(
            (qml_weekly > ZERO or bekmans_weekly > ZERO)
            and (
                (
                    carrier_surcharge_annual <= Decimal("100.00")
                    and not has_pending_quote
                    and not has_non_carrier_reason
                )
                or all_past_expiration
            )
        )
        bekmans_mismatch = cross_check_status in (
            "MISSING_IN_BEKMANS",
            "AMOUNT_MISMATCH",
            "UNLOGGED_IN_FLEET2",
        )

        # Driver switched or left fleet check (only for driver-tagged surcharges)
        driver_switch_alerts: list[str] = []
        for s in active_scs:
            hk = _norm_hack(s.driver_hack)
            if not hk:
                continue
            if hk not in current_hacks_on_med:
                other_meds = sorted(active_meds_by_hack.get(hk, set()) - {med})
                who = s.driver_name or hk
                if other_meds:
                    driver_switch_alerts.append(f"{who} switched to {', '.join(other_meds)}")
                else:
                    driver_switch_alerts.append(f"{who} no longer on medallion (left fleet)")
        driver_switched_or_left = bool(driver_switch_alerts)

        expiring_soon = any(
            s.expiration_date is not None and s.expiration_date <= exp_cutoff
            for s in active_scs
        )
        earliest_expiration = min(
            (s.expiration_date for s in active_scs if s.expiration_date is not None),
            default=None,
        )

        # Roll up KPIs
        if carrier_surcharge_annual > Decimal("100.00"):
            kpis["carrier_surcharged"] += 1
        if qml_weekly > ZERO:
            kpis["qml_surcharged"] += 1
        if under_charged:
            kpis["under_charged_count"] += 1
            kpis["under_charged_gap_annual"] = _q2(kpis["under_charged_gap_annual"] + under_charged_gap)
        if should_not_be_surcharged:
            kpis["should_not_count"] += 1
        if bekmans_mismatch:
            kpis["bekmans_mismatch_count"] += 1
        if driver_switched_or_left:
            kpis["driver_switched_count"] += 1
        if expiring_soon:
            kpis["expiring_soon_count"] += 1

        all_rows.append(
            {
                "medallion_no": med,
                "is_active_med": is_active_med,
                "lease_type": eff_lt,
                "drivers": drivers,
                "carrier_surcharge_annual": carrier_surcharge_annual,
                "carrier_surcharge_weekly": carrier_surcharge_weekly,
                "has_pending_quote": has_pending_quote,
                "pending_quote_extra_annual": pending_quote_extra_annual,
                "pending_quote_extra_weekly": pending_quote_extra_weekly,
                "active_surcharges": active_scs,
                "ended_surcharges": ended_scs,
                "qml_weekly": qml_weekly,
                "qml_annual": qml_annual,
                "raw_bekmans_note": raw_note,
                "parsed_bekmans_note": parsed_note,
                "bekmans_weekly": bekmans_weekly,
                "cross_check_status": cross_check_status,
                "under_charged": under_charged,
                "under_charged_gap": under_charged_gap,
                "should_not_be_surcharged": should_not_be_surcharged,
                "bekmans_mismatch": bekmans_mismatch,
                "driver_switched_or_left": driver_switched_or_left,
                "driver_switch_alerts": driver_switch_alerts,
                "expiring_soon": expiring_soon,
                "earliest_expiration": earliest_expiration,
                "reason_labels": sorted({lbl for s in active_scs for lbl in s.reason_labels}),
            }
        )

    mode = (filter_mode or "all").strip().lower()
    if mode == "active":
        filtered = [r for r in all_rows if r["qml_weekly"] > ZERO]
    elif mode == "under_charged":
        filtered = [r for r in all_rows if r["under_charged"]]
    elif mode == "should_not":
        filtered = [r for r in all_rows if r["should_not_be_surcharged"]]
    elif mode == "bekmans_mismatch":
        filtered = [r for r in all_rows if r["bekmans_mismatch"]]
    elif mode == "driver_switched":
        filtered = [r for r in all_rows if r["driver_switched_or_left"]]
    elif mode == "expiring":
        filtered = [r for r in all_rows if r["expiring_soon"]]
    else:
        filtered = all_rows

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["lease_type"].lower()
            or q_low in r["raw_bekmans_note"].lower()
            or any(q_low in (d["name"].lower() + " " + d["hack"].lower()) for d in r["drivers"])
            or any(
                q_low in (
                    (s.driver_name or "").lower()
                    + " "
                    + (s.driver_hack or "").lower()
                    + " "
                    + (s.reason_detail or "").lower()
                    + " "
                    + " ".join(s.reason_labels).lower()
                )
                for s in r["active_surcharges"]
            )
        ]

    return {
        "rows": filtered,
        "kpis": kpis,
        "filter_mode": mode,
        "today": today,
    }


def get_medallion_drawer_context(medallion_no: str) -> dict:
    """Return focused medallion surcharge detail for the slide-over drawer/modal."""
    med = (medallion_no or "").strip().upper()
    board = build_surcharge_medallion_board(filter_mode="all", query=med)
    row = next((r for r in board["rows"] if r["medallion_no"] == med), None)
    if row is None:
        # Ad-hoc medallion not currently in active universe
        active_scs = list(
            MedallionSurcharge.objects.filter(
                medallion_no=med, status=MedallionSurcharge.Status.ACTIVE
            )
        )
        ended_scs = list(
            MedallionSurcharge.objects.filter(
                medallion_no=med, status=MedallionSurcharge.Status.ENDED
            )
        )
        row = {
            "medallion_no": med,
            "is_active_med": False,
            "lease_type": "",
            "drivers": [],
            "carrier_surcharge_annual": ZERO,
            "carrier_surcharge_weekly": ZERO,
            "has_pending_quote": False,
            "pending_quote_extra_annual": ZERO,
            "pending_quote_extra_weekly": ZERO,
            "active_surcharges": active_scs,
            "ended_surcharges": ended_scs,
            "qml_weekly": _q2(sum((Decimal(s.weekly_amount or ZERO) for s in active_scs), ZERO)),
            "qml_annual": _q2(sum((Decimal(s.weekly_amount or ZERO) for s in active_scs), ZERO) * FIFTY_TWO),
            "raw_bekmans_note": "",
            "parsed_bekmans_note": parse_bekmans_surcharge_note(""),
            "bekmans_weekly": ZERO,
            "cross_check_status": "NONE",
            "under_charged": False,
            "under_charged_gap": ZERO,
            "should_not_be_surcharged": False,
            "bekmans_mismatch": False,
            "driver_switched_or_left": False,
            "driver_switch_alerts": [],
            "expiring_soon": False,
            "earliest_expiration": None,
            "reason_labels": [],
        }
    return {
        "row": row,
        "reason_choices": MedallionSurcharge.REASON_CHOICES,
        "today_iso": eastern_today().isoformat(),
    }
