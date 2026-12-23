"""
Workers' Comp Batch Invoice Planner & Formatted XLSX Exporter.

Handles:
1. Auto-resolving medallion numbers from Bekman's pos_medallions, MedallionInsuranceLink,
   and unique Bekman's owner_name fallback (while protecting E-medallions like 1E25).
2. Semi-monthly pay date generation (15th & last day of month) and greedy batch packing
   against `active_non_fixed_wc_annual / 24` (or an editable target override).
3. Separating Fixed Weekly schedules (e.g., Elenitsa $10,000/wk), ASAP/Overdue/Pending-Cancel
   items, and Excluded/Non-QML items (e.g., SEPTU or manually removed policies).
4. Formatted `.xlsx` Batch Invoice export matching the QML transformed workbook layout
   with explicit `@` text formatting on the Medallion column.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import io
import re

from django.db import DatabaseError, transaction
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from apps.core.cache_utils import invalidate_insurance_cache
from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.insurance.models import (
    InsuranceSettings,
    MedallionInsuranceLink,
    WcPaymentBatch,
    WorkersCompDueItem,
    WorkersCompPolicy,
    normalize_medallion_excel,
)
from apps.pos_mirror.models import PosMedallion

ZERO = Decimal("0.00")
TWO_PLACES = Decimal("0.01")
DEFAULT_FALLBACK_BATCH_TARGET = Decimal("26000.00")
DEFAULT_ELENITSA_WEEKLY_AMOUNT = Decimal("10000.00")
BATCH_TOLERANCE_LOW = Decimal("0.95")
BATCH_TOLERANCE_HIGH = Decimal("1.05")


def is_default_fixed_weekly_policy(policy_number: str | None, insured_name: str | None) -> bool:
    """Identify master policies paid on a separate fixed weekly schedule by default (Elenitsa)."""
    pol = (policy_number or "").strip().upper()
    ins = (insured_name or "").strip().upper()
    return pol == "203WC09583" or "ELENITSA" in ins

_CORP_SUFFIX_RE = re.compile(
    r"\b(?:INC|INCORPORATED|LLC|L\.L\.C|CORP|CORPORATION|CO|LTD|LIMITED)\b\.?",
    re.IGNORECASE,
)


def _q2(val) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def normalize_owner_exact(raw: str | None) -> str:
    text = re.sub(r"[^A-Z0-9]+", " ", (raw or "").upper()).strip()
    return re.sub(r"\s+", " ", text)


def normalize_owner_core(raw: str | None) -> str:
    stripped = _CORP_SUFFIX_RE.sub("", (raw or "").upper())
    return normalize_owner_exact(stripped)


def build_wc_medallion_lookup_maps() -> dict:
    """
    Bulk-load active Bekman's medallions and MedallionInsuranceLink rows to resolve
    WC policy numbers / insured names to medallions in O(1) without N+1 queries.
    """
    meds_by_pos_wc: dict[str, list[str]] = defaultdict(list)
    meds_by_link_wc: dict[str, list[str]] = defaultdict(list)
    meds_by_owner_exact: dict[str, list[str]] = defaultdict(list)
    meds_by_owner_core: dict[str, list[str]] = defaultdict(list)
    seen_pos: set[tuple[str, str]] = set()

    try:
        with transaction.atomic():
            active_meds = list(
                PosMedallion.objects.active()
                .order_by("medallion_no", "-taxi_id")
                .values_list("medallion_no", "wcomp_policy", "owner_name")
            )
        for raw_med, raw_wc, raw_owner in active_meds:
            med = normalize_medallion_excel(raw_med)
            if not med:
                continue
            wc = (raw_wc or "").strip().upper()
            if wc and (wc, med) not in seen_pos:
                seen_pos.add((wc, med))
                meds_by_pos_wc[wc].append(med)
            o_exact = normalize_owner_exact(raw_owner)
            if o_exact and med not in meds_by_owner_exact[o_exact]:
                meds_by_owner_exact[o_exact].append(med)
            o_core = normalize_owner_core(raw_owner)
            if o_core and med not in meds_by_owner_core[o_core]:
                meds_by_owner_core[o_core].append(med)
    except DatabaseError:
        pass

    for raw_med, raw_wc in MedallionInsuranceLink.objects.exclude(wc_policy_no="").values_list(
        "medallion_no", "wc_policy_no"
    ):
        med = normalize_medallion_excel(raw_med)
        wc = (raw_wc or "").strip().upper()
        if med and wc and med not in meds_by_link_wc[wc]:
            meds_by_link_wc[wc].append(med)

    return {
        "meds_by_pos_wc": dict(meds_by_pos_wc),
        "meds_by_link_wc": dict(meds_by_link_wc),
        "meds_by_owner_exact": dict(meds_by_owner_exact),
        "meds_by_owner_core": dict(meds_by_owner_core),
    }


def _format_med_list(meds: list[str]) -> str:
    if not meds:
        return ""
    uniq = sorted(set(meds))
    if len(uniq) == 1:
        return uniq[0]
    label = f"{uniq[0]} (+{len(uniq) - 1})"
    return label[:20]


def resolve_wc_medallion(
    policy_number: str,
    insured_name: str,
    uploaded_medallion: str | None,
    lookup_maps: dict,
) -> tuple[str, str]:
    """
    Resolve a WC Due row's medallion label and match source.
    Priority:
      1. Uploaded sheet medallion (if explicitly present)
      2. Active Bekman's PosMedallion.wcomp_policy
      3. MedallionInsuranceLink.wc_policy_no
      4. Active Bekman's PosMedallion.owner_name exact/core match
      5. Blank (flagged as Unmatched for manual assignment or removal)
    """
    cleaned_upload = normalize_medallion_excel(uploaded_medallion)
    if cleaned_upload:
        return cleaned_upload, WorkersCompDueItem.MedallionMatchSource.UPLOAD

    pol = (policy_number or "").strip().upper()
    if pol:
        pos_meds = lookup_maps.get("meds_by_pos_wc", {}).get(pol, [])
        if pos_meds:
            return _format_med_list(pos_meds), WorkersCompDueItem.MedallionMatchSource.BEKMANS_POLICY
        link_meds = lookup_maps.get("meds_by_link_wc", {}).get(pol, [])
        if link_meds:
            return _format_med_list(link_meds), WorkersCompDueItem.MedallionMatchSource.LINK_POLICY

    o_exact = normalize_owner_exact(insured_name)
    if o_exact:
        exact_meds = lookup_maps.get("meds_by_owner_exact", {}).get(o_exact, [])
        if exact_meds:
            return _format_med_list(exact_meds), WorkersCompDueItem.MedallionMatchSource.BEKMANS_OWNER

    o_core = normalize_owner_core(insured_name)
    if o_core and len(o_core) >= 4:
        core_meds = lookup_maps.get("meds_by_owner_core", {}).get(o_core, [])
        if len(core_meds) == 1:
            return core_meds[0], WorkersCompDueItem.MedallionMatchSource.BEKMANS_OWNER

    return "", WorkersCompDueItem.MedallionMatchSource.NONE


def next_semi_monthly_date(anchor: date) -> date:
    """Return the first 15th or last-day-of-month date strictly >= anchor."""
    last_day = calendar.monthrange(anchor.year, anchor.month)[1]
    fifteenth = date(anchor.year, anchor.month, 15)
    month_end = date(anchor.year, anchor.month, last_day)
    if anchor <= fifteenth:
        return fifteenth
    if anchor <= month_end:
        return month_end
    # Next month 15th
    if anchor.month == 12:
        return date(anchor.year + 1, 1, 15)
    return date(anchor.year, anchor.month + 1, 15)


def advance_semi_monthly_date(current: date) -> date:
    """Advance from a pay date to the next semi-monthly slot (15th <-> month-end)."""
    last_day = calendar.monthrange(current.year, current.month)[1]
    if current.day < 15:
        return date(current.year, current.month, 15)
    if current.day < last_day:
        return date(current.year, current.month, last_day)
    if current.month == 12:
        return date(current.year + 1, 1, 15)
    return date(current.year, current.month + 1, 15)


def generate_semi_monthly_pay_dates(start_date: date, count: int = 24) -> list[date]:
    """Generate `count` semi-monthly pay dates starting on `start_date` (15th / month-end)."""
    if count <= 0:
        return []
    dates: list[date] = [start_date]
    cur = start_date
    for _ in range(count - 1):
        cur = advance_semi_monthly_date(cur)
        dates.append(cur)
    return dates


def compute_wc_batch_target(
    cfg: InsuranceSettings | None = None,
    *,
    policies: list[WorkersCompPolicy] | None = None,
) -> dict:
    """
    Compute the default target dollar cap per semi-monthly WC batch:
      active_semi_monthly_pool_annual / wc_annual_payment_splits (default 24).
    """
    settings_obj = cfg or InsuranceSettings.get_solo()
    excluded_cos = settings_obj.get_wc_excluded_managing_cos()
    splits = max(1, int(settings_obj.wc_annual_payment_splits or 24))
    pol_list = (
        policies
        if policies is not None
        else list(WorkersCompPolicy.objects.filter(is_active=True))
    )

    pool_annual = ZERO
    fixed_weekly_annual = ZERO
    excluded_annual = ZERO
    total_active_annual = ZERO
    pool_count = 0
    fixed_count = 0

    for p in pol_list:
        prem = _q2(p.annual_premium)
        total_active_annual += prem
        mco = (p.managing_co or "").strip().upper()
        if (
            p.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.EXCLUDED
            or (mco and mco in excluded_cos)
        ):
            excluded_annual += prem
        elif (
            p.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
            or is_default_fixed_weekly_policy(p.policy_number, p.insured_name)
        ):
            fixed_weekly_annual += prem
            fixed_count += 1
        else:
            pool_annual += prem
            pool_count += 1

    total_active_annual = _q2(total_active_annual)
    pool_annual = _q2(pool_annual)
    fixed_weekly_annual = _q2(fixed_weekly_annual)
    calculated_target = (
        _q2(pool_annual / Decimal(splits)) if pool_annual > ZERO else DEFAULT_FALLBACK_BATCH_TARGET
    )
    override_val = (
        _q2(settings_obj.wc_batch_target_override)
        if settings_obj.wc_batch_target_override
        else None
    )
    effective_target = override_val or calculated_target
    target_low = _q2(effective_target * BATCH_TOLERANCE_LOW)
    target_high = _q2(effective_target * BATCH_TOLERANCE_HIGH)

    return {
        "splits": splits,
        "total_active_annual": total_active_annual,
        "pool_annual": pool_annual,
        "pool_policy_count": pool_count,
        "fixed_weekly_annual": fixed_weekly_annual,
        "fixed_weekly_policy_count": fixed_count,
        "excluded_annual": _q2(excluded_annual),
        "calculated_target": calculated_target,
        "override_target": override_val,
        "effective_target": effective_target,
        "target_low": target_low,
        "target_high": target_high,
        "excluded_managing_cos": sorted(excluded_cos),
    }


def _resolve_item_schedule_bucket(
    *,
    policy_number: str,
    managing_co: str,
    insured_name: str,
    is_excluded_flag: bool,
    excluded_reason: str,
    policies_by_num: dict[str, WorkersCompPolicy],
    excluded_cos: set[str],
) -> tuple[str, str]:
    """
    Classify a WC due item into: ('EXCLUDED', reason), ('FIXED_WEEKLY', ''), or ('POOL', '').
    """
    if is_excluded_flag:
        return "EXCLUDED", excluded_reason or "Manually excluded"
    mco = (managing_co or "").strip().upper()
    if mco and mco in excluded_cos:
        return "EXCLUDED", f"Non-QML ManagCo ({mco})"
    pol = policies_by_num.get((policy_number or "").strip().upper())
    if pol is not None:
        if pol.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.EXCLUDED:
            return "EXCLUDED", "Policy marked Excluded / Not QML"
        if (
            pol.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
            or is_default_fixed_weekly_policy(pol.policy_number, pol.insured_name)
        ):
            return "FIXED_WEEKLY", ""
    elif is_default_fixed_weekly_policy(policy_number, insured_name):
        return "FIXED_WEEKLY", ""
    return "POOL", ""


def _pick_batch_prefix(
    items: list[dict],
    target: Decimal,
    *,
    max_ratio: Decimal = BATCH_TOLERANCE_HIGH,
) -> int:
    """
    Choose the prefix length k (1 <= k <= len(items)) in strict due-date order whose sum
    is closest to `target` while staying <= `target * max_ratio` (default +5%).
    If the very first item exceeds `high`, returns 1 so packing never stalls.
    """
    if not items:
        return 0
    high = _q2(target * max_ratio)
    running = ZERO
    best_k = 1
    best_dist: Decimal | None = None

    for idx, entry in enumerate(items, start=1):
        amt = _q2(entry.get("pay_amount", entry.get("asof_due_amt", ZERO)))
        running += amt
        if idx == 1 and running > high:
            return 1
        if running > high:
            break
        dist = abs(running - target)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_k = idx
    return best_k


def _pick_balanced_half_prefix(items: list[dict]) -> int:
    """Split items into 2 balanced consecutive halves closest to total / 2 (preserving due-date order)."""
    if len(items) <= 1:
        return len(items)
    total = _q2(sum((_q2(e.get("pay_amount", e.get("asof_due_amt", ZERO))) for e in items), ZERO))
    half = _q2(total / Decimal("2"))
    running = ZERO
    best_k = 1
    best_dist: Decimal | None = None
    for idx in range(1, len(items)):
        amt = _q2(items[idx - 1].get("pay_amount", items[idx - 1].get("asof_due_amt", ZERO)))
        running += amt
        dist = abs(running - half)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_k = idx
    return best_k


def plan_wc_due_batches(
    entries: list[dict],
    *,
    policies_by_num: dict[str, WorkersCompPolicy],
    cfg: InsuranceSettings | None = None,
    start_pay_date: date | None = None,
    target_override: Decimal | None = None,
    as_of: date | None = None,
) -> dict:
    """
    Pure batch planner used for both Dry-Run Previews and live Draft Batch generation.

    Each entry dict expects:
      policy_number, managing_co, insured_name, asof_due_amt, pay_amount (Decimal),
      effective_due_date (date|None), can_date (date|None), can_pend (str),
      is_excluded (bool), excluded_reason (str), medallion_no (str), ref (optional ORM obj).
    """
    today = as_of or eastern_today()
    settings_obj = cfg or InsuranceSettings.get_solo()
    excluded_cos = settings_obj.get_wc_excluded_managing_cos()
    target_info = compute_wc_batch_target(
        settings_obj, policies=list(policies_by_num.values())
    )
    target_cap = _q2(target_override) if target_override and target_override > ZERO else target_info["effective_target"]
    first_pay_date = start_pay_date or next_semi_monthly_date(today)

    asap_items: list[dict] = []
    pool_items: list[dict] = []
    fixed_weekly_items: list[dict] = []
    excluded_items: list[dict] = []

    for entry in entries:
        bucket, reason = _resolve_item_schedule_bucket(
            policy_number=entry["policy_number"],
            managing_co=entry.get("managing_co", ""),
            insured_name=entry.get("insured_name", ""),
            is_excluded_flag=bool(entry.get("is_excluded")),
            excluded_reason=entry.get("excluded_reason", ""),
            policies_by_num=policies_by_num,
            excluded_cos=excluded_cos,
        )
        if bucket == "EXCLUDED":
            entry_copy = dict(entry)
            entry_copy["computed_excluded_reason"] = reason
            excluded_items.append(entry_copy)
            continue
        if bucket == "FIXED_WEEKLY":
            pol = policies_by_num.get(entry["policy_number"].upper())
            wk_amt = (
                _q2(pol.fixed_payment_amount)
                if (pol and pol.fixed_payment_amount and pol.fixed_payment_amount > ZERO)
                else DEFAULT_ELENITSA_WEEKLY_AMOUNT
            )
            entry_copy = dict(entry)
            entry_copy["fixed_payment_amount"] = wk_amt
            fixed_weekly_items.append(entry_copy)
            continue

        eff_due = entry.get("effective_due_date")
        has_cancel = bool(entry.get("can_date") or (entry.get("can_pend") or "").strip())
        if has_cancel or (eff_due is not None and eff_due <= today):
            asap_items.append(entry)
        else:
            pool_items.append(entry)

    # Sort ASAP by cancel date then effective due date
    asap_items.sort(
        key=lambda e: (
            0 if (e.get("can_date") or (e.get("can_pend") or "").strip()) else 1,
            e.get("can_date") or date(2099, 12, 31),
            e.get("effective_due_date") or date(2099, 12, 31),
            e["policy_number"],
        )
    )

    # Sort regular pool items strictly by effective_due_date ascending (matching Sheet1)
    pool_items.sort(
        key=lambda e: (
            e.get("effective_due_date") or date(2099, 12, 31),
            e["policy_number"],
        )
    )

    scheduled_batches: list[dict] = []
    deferred_items: list[dict] = []
    if pool_items:
        pay_dates = generate_semi_monthly_pay_dates(first_pay_date, 2)
        low_cap = _q2(target_cap * BATCH_TOLERANCE_LOW)
        high_cap = _q2(target_cap * BATCH_TOLERANCE_HIGH)
        total_pool_due = _q2(
            sum((_q2(e.get("pay_amount", e.get("asof_due_amt", ZERO))) for e in pool_items), ZERO)
        )

        if total_pool_due <= high_cap:
            # Fits inside a single batch within +5%
            scheduled_batches.append(
                _finalize_scheduled_batch(1, pay_dates[0], target_cap, pool_items)
            )
        elif total_pool_due < (low_cap * Decimal("2")):
            # Light cycle: split cleanly into 2 equal halves in due-date order
            k1 = _pick_balanced_half_prefix(pool_items)
            b1_items = pool_items[:k1]
            b2_items = pool_items[k1:]
            scheduled_batches.append(
                _finalize_scheduled_batch(1, pay_dates[0], target_cap, b1_items)
            )
            if b2_items:
                scheduled_batches.append(
                    _finalize_scheduled_batch(2, pay_dates[1], target_cap, b2_items)
                )
        else:
            # Standard Hereford cycle: strictly 2 equal batches within ±5% of target_cap,
            # with remaining later-due items held in Deferred / Next Cycle.
            k1 = _pick_batch_prefix(pool_items, target_cap)
            b1_items = pool_items[:k1]
            rem1 = pool_items[k1:]
            scheduled_batches.append(
                _finalize_scheduled_batch(1, pay_dates[0], target_cap, b1_items)
            )
            if rem1:
                k2 = _pick_batch_prefix(rem1, target_cap)
                b2_items = rem1[:k2]
                deferred_items = rem1[k2:]
                scheduled_batches.append(
                    _finalize_scheduled_batch(2, pay_dates[1], target_cap, b2_items)
                )

    return {
        "target_cap": target_cap,
        "target_low": _q2(target_cap * BATCH_TOLERANCE_LOW),
        "target_high": _q2(target_cap * BATCH_TOLERANCE_HIGH),
        "target_info": target_info,
        "first_pay_date": first_pay_date,
        "asap_items": asap_items,
        "asap_total": _q2(sum((_q2(e.get("pay_amount", e["asof_due_amt"])) for e in asap_items), ZERO)),
        "scheduled_batches": scheduled_batches,
        "deferred_items": deferred_items,
        "deferred_total": _q2(sum((_q2(e.get("pay_amount", e["asof_due_amt"])) for e in deferred_items), ZERO)),
        "fixed_weekly_items": fixed_weekly_items,
        "fixed_weekly_total_asof": _q2(sum((_q2(e["asof_due_amt"]) for e in fixed_weekly_items), ZERO)),
        "excluded_items": excluded_items,
        "excluded_total_asof": _q2(sum((_q2(e["asof_due_amt"]) for e in excluded_items), ZERO)),
    }


def _finalize_scheduled_batch(
    number: int,
    pay_date: date,
    target_cap: Decimal,
    items: list[dict],
) -> dict:
    total = _q2(sum((_q2(e.get("pay_amount", e["asof_due_amt"])) for e in items), ZERO))
    late_count = sum(
        1
        for e in items
        if e.get("effective_due_date") is not None and pay_date > e["effective_due_date"]
    )
    unmatched_count = sum(1 for e in items if not (e.get("medallion_no") or "").strip())
    low_cap = _q2(target_cap * BATCH_TOLERANCE_LOW)
    high_cap = _q2(target_cap * BATCH_TOLERANCE_HIGH)
    pct_of_target = (
        round(float((total / target_cap) * Decimal("100")), 1)
        if target_cap > ZERO
        else 100.0
    )
    variance_pct = round(pct_of_target - 100.0, 1)
    within_tolerance = bool(low_cap <= total <= high_cap) if target_cap > ZERO else True
    return {
        "number": number,
        "name": f"Batch {number} — {pay_date.strftime('%b %d, %Y')}",
        "pay_date": pay_date,
        "target_amount": target_cap,
        "items": items,
        "total": total,
        "pct_of_target": pct_of_target,
        "variance_pct": variance_pct,
        "within_tolerance": within_tolerance,
        "late_risk_count": late_count,
        "unmatched_count": unmatched_count,
    }


def rebuild_draft_wc_batches(
    *,
    start_pay_date: date | None = None,
    target_override: Decimal | None = None,
    actor=None,
    as_of: date | None = None,
    write_audit: bool = True,
) -> dict:
    """
    Atomically rebuild all DRAFT WcPaymentBatch groupings from unresolved WorkersCompDueItem rows.
    Preserves PAID batches and resolved items untouched.
    """
    today = as_of or eastern_today()
    cfg = InsuranceSettings.get_solo()
    policies_by_num = {
        p.policy_number.upper(): p for p in WorkersCompPolicy.objects.filter(is_active=True)
    }

    with transaction.atomic():
        open_items = list(
            WorkersCompDueItem.objects.filter(is_resolved=False).select_related("batch")
        )
        asof_dates = [it.asof_date for it in open_items if it.asof_date]
        latest_asof = max(asof_dates) if asof_dates else None

        entries = [
            {
                "ref": it,
                "policy_number": it.policy_number,
                "managing_co": it.managing_co,
                "insured_name": it.insured_name,
                "asof_due_amt": _q2(it.asof_due_amt),
                "pay_amount": _q2(it.effective_pay_amount),
                "effective_due_date": it.due_date_override or it.get_computed_due_date(as_of=today),
                "can_date": it.can_date,
                "can_pend": it.can_pend,
                "is_excluded": it.is_excluded,
                "excluded_reason": it.excluded_reason,
                "medallion_no": it.medallion_no,
            }
            for it in open_items
        ]

        plan = plan_wc_due_batches(
            entries,
            policies_by_num=policies_by_num,
            cfg=cfg,
            start_pay_date=start_pay_date,
            target_override=target_override,
            as_of=today,
        )

        # Detach open items and remove stale DRAFT batches (keep PAID batches intact)
        WorkersCompDueItem.objects.filter(is_resolved=False).update(batch=None)
        WcPaymentBatch.objects.filter(status=WcPaymentBatch.Status.DRAFT).delete()

        sort_idx = 10
        created_batches: list[WcPaymentBatch] = []

        if plan["asap_items"]:
            asap_batch = WcPaymentBatch.objects.create(
                name="ASAP / Overdue",
                batch_type=WcPaymentBatch.BatchType.ASAP,
                pay_date=today,
                target_amount=None,
                asof_date=latest_asof,
                status=WcPaymentBatch.Status.DRAFT,
                sort_order=sort_idx,
                created_by=actor,
            )
            sort_idx += 10
            created_batches.append(asap_batch)
            WorkersCompDueItem.objects.filter(
                pk__in=[e["ref"].pk for e in plan["asap_items"]]
            ).update(batch=asap_batch, is_excluded=False)

        for sb in plan["scheduled_batches"]:
            batch_obj = WcPaymentBatch.objects.create(
                name=sb["name"],
                batch_type=WcPaymentBatch.BatchType.SCHEDULED,
                pay_date=sb["pay_date"],
                target_amount=sb["target_amount"],
                asof_date=latest_asof,
                status=WcPaymentBatch.Status.DRAFT,
                sort_order=sort_idx,
                created_by=actor,
            )
            sort_idx += 10
            created_batches.append(batch_obj)
            WorkersCompDueItem.objects.filter(
                pk__in=[e["ref"].pk for e in sb["items"]]
            ).update(batch=batch_obj, is_excluded=False)

        if plan["deferred_items"]:
            def_batch = WcPaymentBatch.objects.create(
                name="Deferred / Next Cycle",
                batch_type=WcPaymentBatch.BatchType.DEFERRED,
                pay_date=None,
                target_amount=None,
                asof_date=latest_asof,
                status=WcPaymentBatch.Status.DRAFT,
                sort_order=800,
                created_by=actor,
            )
            created_batches.append(def_batch)
            WorkersCompDueItem.objects.filter(
                pk__in=[e["ref"].pk for e in plan["deferred_items"]]
            ).update(batch=def_batch, is_excluded=False)

        if plan["fixed_weekly_items"]:
            fixed_batch = WcPaymentBatch.objects.create(
                name="Fixed Weekly Schedule",
                batch_type=WcPaymentBatch.BatchType.FIXED_WEEKLY,
                pay_date=None,
                target_amount=None,
                asof_date=latest_asof,
                status=WcPaymentBatch.Status.DRAFT,
                sort_order=900,
                created_by=actor,
            )
            created_batches.append(fixed_batch)
            WorkersCompDueItem.objects.filter(
                pk__in=[e["ref"].pk for e in plan["fixed_weekly_items"]]
            ).update(batch=fixed_batch, is_excluded=False)

        if plan["excluded_items"]:
            excl_batch = WcPaymentBatch.objects.create(
                name="Excluded / Non-QML",
                batch_type=WcPaymentBatch.BatchType.EXCLUDED,
                pay_date=None,
                target_amount=None,
                asof_date=latest_asof,
                status=WcPaymentBatch.Status.DRAFT,
                sort_order=990,
                created_by=actor,
            )
            created_batches.append(excl_batch)
            for e in plan["excluded_items"]:
                it = e["ref"]
                reason = e.get("computed_excluded_reason") or it.excluded_reason
                WorkersCompDueItem.objects.filter(pk=it.pk).update(
                    batch=excl_batch,
                    is_excluded=True,
                    excluded_reason=reason[:160],
                )

        if write_audit:
            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="wc_payment_batches",
                action="INSURANCE_WC_BATCHES_REBUILT",
                diff_json={
                    "target_cap": str(plan["target_cap"]),
                    "first_pay_date": plan["first_pay_date"].isoformat(),
                    "asap_count": len(plan["asap_items"]),
                    "scheduled_batch_count": len(plan["scheduled_batches"]),
                    "deferred_count": len(plan["deferred_items"]),
                    "fixed_weekly_count": len(plan["fixed_weekly_items"]),
                    "excluded_count": len(plan["excluded_items"]),
                },
            )

    invalidate_insurance_cache()
    return {
        "plan": plan,
        "batches_created": len(created_batches),
    }


def build_wc_batch_invoice_xlsx(wc_batch_board: dict) -> bytes:
    """
    Generate a clean, ready-to-use Excel workbook matching the QML transformed Sheet1 layout:
      - Sheet 1 (`Batch Invoice Schedule`): ASAP + Semi-Monthly Scheduled batches with bold
        subtotals, payment dates, Excel Due Date formulas, and `@` TEXT-formatted Medallions
        (preventing Excel scientific notation like 1.00E+25).
      - Sheet 2 (`Fixed Weekly Schedule`): Weekly recurring policies (e.g. Elenitsa $10k/wk).
      - Sheet 3 (`Excluded & Non-QML`): Manually removed or excluded-ManagCo policies.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Batch Invoice Schedule"

    headers = [
        "BROKER",
        "ManagCo",
        "POLICY",
        "EFF_Date",
        "INSURED_NAME",
        "PAY_PLAN",
        "POL_ANNUAL",
        "PAID_AMT",
        "ASOF_DUE_AMT",
        "PolTotalDue",
        "CAN_DATE",
        "CAN_REASON",
        "CAN_PEND",
        "LastInst_DueDt",
        "NextInst_DueDt",
        "ASOF_DATE",
        "Medallion",
        "Due Date",
        "Payment Batch",
    ]

    hdr_fill = PatternFill("solid", fgColor="C0C0C0")
    due_hdr_fill = PatternFill("solid", fgColor="B7B7B7")
    subtotal_fill = PatternFill("solid", fgColor="E2E8F0")
    cancel_fill = PatternFill("solid", fgColor="FFFF00")
    bold_font = Font(bold=True, size=10)
    thin_side = Side(style="thin", color="CBD5E1")
    top_border = Border(top=thin_side, bottom=Side(style="double", color="475569"))

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = bold_font
        cell.fill = due_hdr_fill if col_idx in (18, 19) else hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    row_num = 2

    def _write_batch_block(batch_label: str, pay_date_val, items: list[dict], is_asap: bool = False):
        nonlocal row_num
        if not items:
            return
        start_row = row_num
        for row in items:
            obj: WorkersCompDueItem = row["obj"]
            due_formula_or_val = (
                obj.due_date_override
                if obj.due_date_override is not None
                else f"=IF(D{row_num}>TODAY(),D{row_num}-1,((H{row_num}/G{row_num})*-365)+D{row_num}-15)"
            )
            values = [
                obj.broker,
                obj.managing_co,
                obj.policy_number,
                obj.eff_date,
                obj.insured_name,
                obj.pay_plan,
                float(obj.pol_annual),
                float(obj.paid_amt),
                float(row["effective_pay_amount"]),
                float(obj.pol_total_due),
                obj.can_date,
                obj.can_reason,
                obj.can_pend,
                obj.last_inst_due_dt,
                obj.next_inst_due_dt,
                obj.asof_date,
                str(row["medallion_no"] or ""),
                due_formula_or_val,
                "ASAP" if is_asap else (pay_date_val.strftime("%m/%d/%Y") if pay_date_val else batch_label),
            ]
            for c_idx, val in enumerate(values, start=1):
                cell = ws.cell(row=row_num, column=c_idx, value=val)
                if c_idx in (4, 11, 14, 15, 16, 18):
                    cell.number_format = "M/D/YYYY"
                elif c_idx in (7, 8, 9, 10):
                    cell.number_format = "#,##0.00"
                elif c_idx == 17:
                    # Force explicit TEXT format so Excel NEVER converts 1E25 -> 1.00E+25
                    cell.number_format = "@"
            if obj.can_date or (obj.can_pend or "").strip():
                for c_idx in (9, 11, 12, 13):
                    ws.cell(row=row_num, column=c_idx).fill = cancel_fill
            row_num += 1

        end_row = row_num - 1
        sum_cell = ws.cell(row=row_num, column=9, value=f"=SUM(I{start_row}:I{end_row})")
        sum_cell.font = bold_font
        sum_cell.number_format = "#,##0.00"
        sum_cell.fill = subtotal_fill
        sum_cell.border = top_border

        date_cell = ws.cell(
            row=row_num,
            column=10,
            value="ASAP" if is_asap else (pay_date_val if pay_date_val else batch_label),
        )
        date_cell.font = bold_font
        date_cell.fill = subtotal_fill
        date_cell.border = top_border
        if not is_asap and isinstance(pay_date_val, date):
            date_cell.number_format = "M/D/YYYY"

        cnt_cell = ws.cell(row=row_num, column=5, value=f"{batch_label} ({len(items)} policies)")
        cnt_cell.font = bold_font
        cnt_cell.fill = subtotal_fill
        row_num += 3  # Leave 2 blank visual separator rows between batches

    for b in wc_batch_board.get("asap_batches", []):
        _write_batch_block(b["name"], b["pay_date"], b["items"], is_asap=True)
    for b in wc_batch_board.get("scheduled_batches", []):
        _write_batch_block(b["name"], b["pay_date"], b["items"], is_asap=False)

    col_widths = [10, 10, 14, 12, 28, 10, 13, 13, 14, 14, 12, 12, 10, 14, 14, 12, 14, 13, 18]
    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    # Sheet 2: Fixed Weekly Schedule (e.g., Elenitsa $10k/wk)
    ws_fixed = wb.create_sheet(title="Fixed Weekly Schedule")
    fixed_headers = [
        "POLICY",
        "ManagCo",
        "INSURED_NAME",
        "EFF_Date",
        "POL_ANNUAL",
        "PAID_AMT",
        "ASOF_DUE_AMT",
        "PolTotalDue",
        "Weekly Payment",
        "Est. Weeks Remaining",
        "Medallion",
    ]
    ws_fixed.append(fixed_headers)
    for c_idx in range(1, len(fixed_headers) + 1):
        cell = ws_fixed.cell(row=1, column=c_idx)
        cell.font = bold_font
        cell.fill = hdr_fill
    for r_idx, row in enumerate(wc_batch_board.get("fixed_weekly_items", []), start=2):
        obj: WorkersCompDueItem = row["obj"]
        wk_amt = float(row.get("fixed_payment_amount") or DEFAULT_ELENITSA_WEEKLY_AMOUNT)
        vals = [
            obj.policy_number,
            obj.managing_co,
            obj.insured_name,
            obj.eff_date,
            float(obj.pol_annual),
            float(obj.paid_amt),
            float(obj.asof_due_amt),
            float(obj.pol_total_due),
            wk_amt,
            round(float(obj.pol_total_due) / wk_amt, 1) if wk_amt > 0 and obj.pol_total_due > ZERO else 0,
            str(row["medallion_no"] or ""),
        ]
        for c_idx, val in enumerate(vals, start=1):
            cell = ws_fixed.cell(row=r_idx, column=c_idx, value=val)
            if c_idx == 4:
                cell.number_format = "M/D/YYYY"
            elif c_idx in (5, 6, 7, 8, 9):
                cell.number_format = "#,##0.00"
            elif c_idx == 11:
                cell.number_format = "@"
    for idx, w in enumerate([14, 10, 28, 12, 14, 14, 14, 14, 15, 20, 14], start=1):
        ws_fixed.column_dimensions[get_column_letter(idx)].width = w

    # Sheet 3: Deferred — Next Cycle (overflow beyond Batch 1 & Batch 2)
    ws_def = wb.create_sheet(title="Deferred - Next Cycle")
    ws_def.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws_def.cell(row=1, column=col_idx)
        cell.font = bold_font
        cell.fill = due_hdr_fill if col_idx in (18, 19) else hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws_def.freeze_panes = "A2"
    for r_idx, row in enumerate(wc_batch_board.get("deferred_items", []), start=2):
        obj: WorkersCompDueItem = row["obj"]
        due_formula_or_val = (
            obj.due_date_override
            if obj.due_date_override is not None
            else f"=IF(D{r_idx}>TODAY(),D{r_idx}-1,((H{r_idx}/G{r_idx})*-365)+D{r_idx}-15)"
        )
        vals = [
            obj.broker,
            obj.managing_co,
            obj.policy_number,
            obj.eff_date,
            obj.insured_name,
            obj.pay_plan,
            float(obj.pol_annual),
            float(obj.paid_amt),
            float(row["effective_pay_amount"]),
            float(obj.pol_total_due),
            obj.can_date,
            obj.can_reason,
            obj.can_pend,
            obj.last_inst_due_dt,
            obj.next_inst_due_dt,
            obj.asof_date,
            str(row["medallion_no"] or ""),
            due_formula_or_val,
            "Deferred (Next Cycle)",
        ]
        for c_idx, val in enumerate(vals, start=1):
            cell = ws_def.cell(row=r_idx, column=c_idx, value=val)
            if c_idx in (4, 11, 14, 15, 16, 18):
                cell.number_format = "M/D/YYYY"
            elif c_idx in (7, 8, 9, 10):
                cell.number_format = "#,##0.00"
            elif c_idx == 17:
                cell.number_format = "@"
    for idx, width in enumerate(col_widths, start=1):
        ws_def.column_dimensions[get_column_letter(idx)].width = width

    # Sheet 4: Excluded / Non-QML
    ws_ex = wb.create_sheet(title="Excluded & Non-QML")
    ex_headers = [
        "POLICY",
        "ManagCo",
        "INSURED_NAME",
        "EFF_Date",
        "ASOF_DUE_AMT",
        "PolTotalDue",
        "Medallion",
        "Exclusion Reason",
    ]
    ws_ex.append(ex_headers)
    for c_idx in range(1, len(ex_headers) + 1):
        cell = ws_ex.cell(row=1, column=c_idx)
        cell.font = bold_font
        cell.fill = hdr_fill
    for r_idx, row in enumerate(wc_batch_board.get("excluded_items", []), start=2):
        obj: WorkersCompDueItem = row["obj"]
        vals = [
            obj.policy_number,
            obj.managing_co,
            obj.insured_name,
            obj.eff_date,
            float(obj.asof_due_amt),
            float(obj.pol_total_due),
            str(row["medallion_no"] or ""),
            obj.excluded_reason or "Excluded",
        ]
        for c_idx, val in enumerate(vals, start=1):
            cell = ws_ex.cell(row=r_idx, column=c_idx, value=val)
            if c_idx == 4:
                cell.number_format = "M/D/YYYY"
            elif c_idx in (5, 6):
                cell.number_format = "#,##0.00"
            elif c_idx == 7:
                cell.number_format = "@"
    for idx, w in enumerate([14, 10, 28, 12, 14, 14, 14, 28], start=1):
        ws_ex.column_dimensions[get_column_letter(idx)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
