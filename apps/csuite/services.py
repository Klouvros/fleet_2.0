"""C-Suite Financials calculation & master model aggregation engine."""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import DatabaseError, connection, transaction

from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.core.cache_utils import (
    CACHE_NS_CSUITE,
    cached_call,
    invalidate_csuite_cache,
)
from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.csuite.finance_math import (
    TWO_PLACES,
    datedif_months,
    edate,
    excel_fv_raw,
    excel_pmt,
    excel_pmt_raw,
    excel_pv,
    excel_pv_raw,
)
from apps.csuite.models import (
    BeneficialOwnerGroup,
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    PartnerGroup,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    detect_wav_vehicle,
    infer_partner_group,
    normalize_beneficial_owner_key,
)
from apps.pos_mirror.models import PosMedallion
from apps.tif.models import TifEnrollment, TifSettings
from apps.tif.services import compute_tif_forecast, is_wav_model

ZERO = Decimal("0.00")
TWELVE = Decimal("12")
FIFTY_TWO = Decimal("52")
HUNDRED = Decimal("100")

OFFICE_INSURANCE_KEYWORDS = (
    "office",
    "staff",
    "admin",
    "building",
    "general liability",
    "commercial",
    "garage",
)


def is_office_insurance_line(account: str, category: str = "", description: str = "") -> bool:
    """
    Return True when a C-Suite RecurringLineItem represents Office/Overhead insurance
    (e.g. Liability Insurance - Office, Workers Comp - Office) rather than Fleet/Driver insurance.
    Office/Overhead lines must ALWAYS remain manually entered and never link to live Driver Insurance feeds.
    """
    if (category or "").strip().lower() == "overhead":
        return True
    haystack = f"{account or ''} {description or ''}".strip().lower()
    return any(kw in haystack for kw in OFFICE_INSURANCE_KEYWORDS)


def is_fleet_liability_account(account: str, category: str = "", description: str = "") -> bool:
    """Return True strictly for Fleet/Driver Liability Insurance budget lines (never Office/Overhead)."""
    if is_office_insurance_line(account, category, description):
        return False
    acct_lower = (account or "").strip().lower()
    return acct_lower == "insurance: liability" or (
        "insurance" in acct_lower and "liability" in acct_lower
    )


def is_fleet_workers_comp_account(account: str, category: str = "", description: str = "") -> bool:
    """Return True strictly for Fleet/Driver Workers' Comp budget lines (never Office/Overhead)."""
    if is_office_insurance_line(account, category, description):
        return False
    acct_lower = (account or "").strip().lower()
    return acct_lower in (
        "insurance: workers comp",
        "insurance: workers' comp",
        "workers comp",
    ) or ("workers comp" in acct_lower and "insurance" in acct_lower)


def is_add_back_category(category: str) -> bool:
    """Return True for Run-Rate P&L 'Add Backs' category (case/hyphen-insensitive)."""
    norm = re.sub(r"[^a-z0-9]+", "", (category or "").strip().lower())
    return norm in ("addback", "addbacks")


def is_operating_loan_line(account: str = "", category: str = "", calc_mode: str = "") -> bool:
    """
    Return True when a loan line represents QML operating debt service (Vehicle Loans or SBA Loans)
    rather than executive owners' personal Medallion Loans.
    """
    cat_norm = re.sub(r"\s+", " ", (category or "").strip().lower())
    if cat_norm in ("operating debt service", "operating loans", "operating debt"):
        return True
    if calc_mode in (
        RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS,
        RecurringLineItem.CalcMode.LINKED_SBA_LOAN,
    ):
        return True
    if cat_norm == "loans":
        acct_low = (account or "").strip().lower()
        return any(kw in acct_low for kw in ("vehicle loan", "car loan", "sba"))
    return False


def classify_budget_bucket(category: str, calc_mode: str = "", account: str = "") -> str:
    """
    Assign each RecurringLineItem to a single, mutually-exclusive P&L bucket.
    `Add Backs` always takes precedence over `calc_mode` so moved lines can never be double-counted.
    """
    if is_add_back_category(category):
        return "add_backs"
    cat_norm = re.sub(r"\s+", " ", (category or "").strip().lower())
    if cat_norm in ("executive distributions", "exec distributions"):
        return "exec_distributions"
    if cat_norm in (
        "excess medallion lease over base",
        "excess lease",
        "insider lease",
        "insider lease payments",
    ):
        return "excess_lease"
    if cat_norm in ("self insurance claims", "self insurance"):
        return "self_insurance"
    if cat_norm in ("operating debt service", "operating loans", "operating debt"):
        return "operating_loans"
    if cat_norm in ("owner medallion loans", "medallion loans", "personal medallion loans"):
        return "medallion_loans"
    if cat_norm == "loans":
        return (
            "operating_loans"
            if is_operating_loan_line(account=account, category=category, calc_mode=calc_mode)
            else "medallion_loans"
        )
    if cat_norm == "overhead":
        return "overhead"
    if cat_norm in ("medallion expense", "medallion expenses"):
        return "medallion_expense"
    if cat_norm == "medallion income":
        return (
            "lease_income"
            if calc_mode == RecurringLineItem.CalcMode.LINKED_LEASE_INCOME
            else "other_income"
        )
    if cat_norm == "curb":
        return "curb"
    if cat_norm == "inventory":
        return "inventory"
    if calc_mode == RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE:
        return "excess_lease"
    return "other"


def _q2(val: Decimal | float | int) -> Decimal:
    if not isinstance(val, Decimal):
        val = Decimal(str(val))
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _load_pos_vin_to_medallion() -> dict[str, str]:
    """Defensively map normalized VIN -> medallion_no from pos_mirror.pos_medallions."""
    mapping: dict[str, str] = {}
    try:
        with transaction.atomic():
            rows = list(
                PosMedallion.objects.exclude(vin__isnull=True).exclude(vin="").values_list(
                    "vin", "medallion_no", "status_id", "status"
                )
            )
    except DatabaseError:
        return mapping
    # Prefer active medallions over inactive when duplicate VINs exist
    ordered = sorted(
        rows,
        key=lambda r: (
            0 if (r[2] == 0 or (r[3] or "").strip().upper() == "ACTIVE") else 1,
            r[1] or "",
        ),
    )
    for vin, med, _, _ in ordered:
        norm_vin = (vin or "").strip().upper()
        norm_med = (med or "").strip().upper()
        if norm_vin and norm_med and norm_vin not in mapping:
            mapping[norm_vin] = norm_med
    return mapping


def compute_medallion_loan_snapshot(loan: MedallionLoan, as_of: date | None = None) -> dict:
    """Compute exact live balance, balloon, payments left, and upcoming P&I for one MedallionLoan."""
    today = as_of or eastern_today()
    maturity = loan.maturity_date or (
        edate(loan.origination_date, loan.term_length)
        if loan.origination_date and loan.term_length
        else None
    )

    if loan.term_length > 0 and maturity and today < maturity:
        payments_left = datedif_months(today, maturity) + 1
    else:
        payments_left = 0

    rate = Decimal(loan.note_a_interest_rate or Decimal("0"))
    monthly_rate = float(rate) / 12.0
    pmt = Decimal(loan.monthly_payment or ZERO)

    if loan.term_length > 0:
        note_a_balloon_raw = excel_fv_raw(
            monthly_rate,
            loan.term_length + 1,
            pmt,
            loan.initial_note,
        )
    else:
        note_a_balloon_raw = 0.0
    note_a_balloon = _q2(note_a_balloon_raw)

    if loan.manual_balance_override is not None:
        current_balance_raw = Decimal(loan.manual_balance_override)
        current_balance = _q2(current_balance_raw)
    elif loan.term_length > 0 and payments_left > 0:
        current_balance_raw = Decimal(
            str(excel_pv_raw(monthly_rate, payments_left, pmt, note_a_balloon_raw))
        )
        current_balance = _q2(current_balance_raw)
    else:
        current_balance_raw = ZERO
        current_balance = ZERO

    daily_interest = (current_balance * rate) / Decimal("365")
    next_payment_date = (
        edate(maturity, -payments_left + 1) if maturity and payments_left > 0 else None
    )
    last_payment_date = (
        edate(maturity, -payments_left) if maturity and payments_left > 0 else None
    )
    if payments_left >= 1 and next_payment_date and last_payment_date:
        days = (next_payment_date - last_payment_date).days
        upcoming_interest = _q2(-daily_interest * Decimal(days))
    else:
        days = 0
        upcoming_interest = ZERO

    upcoming_principal = _q2(pmt - upcoming_interest) if payments_left >= 1 else ZERO
    total_balloon = _q2(
        note_a_balloon
        + Decimal(loan.note_b_balloon or ZERO)
        + Decimal(loan.accrued_interest or ZERO)
        + Decimal(loan.principal_transfer or ZERO)
    )
    maturing_soon = bool(
        maturity and today <= maturity <= (today + timedelta(days=90))
    )

    return {
        "obj": loan,
        "id": loan.pk,
        "medallion_no": loan.medallion_no,
        "company": loan.company,
        "lender": loan.lender,
        "loan_number": loan.loan_number,
        "term_length": loan.term_length,
        "origination_date": loan.origination_date,
        "maturity_date": maturity,
        "payments_left": payments_left,
        "monthly_payment": _q2(pmt),
        "rate": rate,
        "rate_pct": _q2(rate * HUNDRED),
        "initial_note": _q2(loan.initial_note),
        "note_a_balloon": note_a_balloon,
        "total_balloon": total_balloon,
        "current_balance": current_balance,
        "_raw_balance": current_balance_raw,
        "daily_interest": daily_interest,
        "next_payment_date": next_payment_date,
        "last_payment_date": last_payment_date,
        "days_in_period": days,
        "upcoming_interest": upcoming_interest,
        "upcoming_principal": upcoming_principal,
        "has_manual_override": loan.manual_balance_override is not None,
        "maturing_soon": maturing_soon,
    }


def compute_vehicle_loan_snapshot(
    loan: VehicleLoan,
    *,
    vin_to_medallion: dict[str, str] | None = None,
    as_of: date | None = None,
) -> dict:
    """Compute live payment, balance, payments left, and live medallion for one VehicleLoan."""
    today = as_of or eastern_today()
    maturity = loan.maturity_date or (
        edate(loan.origination_date, loan.term_length)
        if loan.origination_date and loan.term_length
        else None
    )

    rate = Decimal(loan.interest_rate or Decimal("0"))
    monthly_rate = float(rate) / 12.0

    if loan.manual_payment_override is not None:
        monthly_payment_raw = Decimal(loan.manual_payment_override)
        monthly_payment = _q2(monthly_payment_raw)
    elif loan.term_length > 0 and loan.loan_amount:
        monthly_payment_raw = Decimal(
            str(excel_pmt_raw(monthly_rate, loan.term_length, loan.loan_amount, 0.0))
        )
        monthly_payment = _q2(monthly_payment_raw)
    else:
        monthly_payment_raw = ZERO
        monthly_payment = ZERO

    if loan.term_length > 0 and maturity and today < maturity:
        payments_left = datedif_months(today, maturity) + 1
    else:
        payments_left = 0

    if loan.manual_balance_override is not None:
        current_balance_raw = Decimal(loan.manual_balance_override)
        current_balance = _q2(current_balance_raw)
    elif payments_left > 0:
        current_balance_raw = Decimal(
            str(excel_pv_raw(monthly_rate, payments_left, float(monthly_payment_raw), 0.0))
        )
        current_balance = _q2(current_balance_raw)
    else:
        current_balance_raw = ZERO
        current_balance = ZERO

    pos_med = (vin_to_medallion or {}).get(loan.vin.upper(), "")
    resolved_medallion = pos_med or loan.medallion_override or "Unassigned"
    maturing_soon = bool(
        maturity and today <= maturity <= (today + timedelta(days=90))
    )

    return {
        "obj": loan,
        "id": loan.pk,
        "vin": loan.vin,
        "medallion_no": resolved_medallion,
        "medallion_from_pos": bool(pos_med),
        "vehicle_year": loan.vehicle_year,
        "make": loan.make,
        "model": loan.model,
        "is_wav": loan.is_wav,
        "holding_corp": loan.holding_corp,
        "lender": loan.lender,
        "loan_number": loan.loan_number,
        "purchase_price": _q2(loan.purchase_price),
        "loan_amount": _q2(loan.loan_amount),
        "down_payment": _q2(loan.down_payment),
        "term_length": loan.term_length,
        "origination_date": loan.origination_date,
        "maturity_date": maturity,
        "payments_left": payments_left,
        "monthly_payment": monthly_payment,
        "_raw_monthly_payment": monthly_payment_raw,
        "rate": rate,
        "rate_pct": _q2(rate * HUNDRED),
        "current_balance": current_balance,
        "_raw_balance": current_balance_raw,
        "has_manual_override": (
            loan.manual_balance_override is not None
            or loan.manual_payment_override is not None
        ),
        "maturing_soon": maturing_soon,
    }


def compute_sba_loan_snapshot(loan: SbaLoan, as_of: date | None = None) -> dict:
    """Compute live balance and payments left for one SbaLoan."""
    today = as_of or eastern_today()
    maturity = loan.maturity_date or (
        edate(loan.origination_date, loan.term_length)
        if loan.origination_date and loan.term_length
        else None
    )
    if loan.term_length > 0 and maturity and today < maturity:
        payments_left = datedif_months(today, maturity) + 1
    else:
        payments_left = 0

    rate = Decimal(loan.interest_rate or Decimal("0"))
    monthly_rate = float(rate) / 12.0
    pmt = _q2(loan.monthly_payment)

    if loan.manual_balance_override is not None:
        current_balance_raw = Decimal(loan.manual_balance_override)
        current_balance = _q2(current_balance_raw)
    elif payments_left > 0:
        current_balance_raw = Decimal(
            str(excel_pv_raw(monthly_rate, payments_left, pmt, loan.balloon))
        )
        current_balance = _q2(current_balance_raw)
    else:
        current_balance_raw = ZERO
        current_balance = ZERO

    maturing_soon = bool(
        maturity and today <= maturity <= (today + timedelta(days=90))
    )
    return {
        "obj": loan,
        "id": loan.pk,
        "company": loan.company,
        "lender": loan.lender,
        "loan_number": loan.loan_number,
        "note_a": _q2(loan.note_a),
        "term_length": loan.term_length,
        "origination_date": loan.origination_date,
        "maturity_date": maturity,
        "payments_left": payments_left,
        "monthly_payment": pmt,
        "rate": rate,
        "rate_pct": _q2(rate * HUNDRED),
        "balloon": _q2(loan.balloon),
        "current_balance": current_balance,
        "_raw_balance": current_balance_raw,
        "has_manual_override": loan.manual_balance_override is not None,
        "maturing_soon": maturing_soon,
    }


def compute_medallion_lease_breakdown(
    *,
    monthly_distribution: Decimal,
    loan_payment: Decimal,
    base_lease_rate: Decimal,
    exclude_from_excess: bool = False,
) -> dict:
    """
    Base-Lease-anchored per-medallion waterfall (Option A):
    - Total cash outflow per medallion = max(dist, |loan|).
    - Unless excluded (manual `exclude_from_excess` or 100% Public), each medallion's
      Operating Net Profit lease charge is anchored at `base_lease_rate` ($600/mo):
        * loan_base_portion  = -min(|loan|, base)
        * loan_over_base     = -max(0, |loan| - base)
        * base_lease_cash    = -max(0, min(dist, base) - |loan|)
        * excess_lease_cash  = -max(0, dist - max(base, |loan|))
    - When excluded, 100% of cash outflow is Operating Lease Cost with $0 excess/add-back:
        * loan_base_portion  = -|loan|
        * loan_over_base     = 0
        * base_lease_cash    = -max(0, dist - |loan|)
        * excess_lease_cash  = 0
    """
    dist_val = max(ZERO, Decimal(monthly_distribution or ZERO))
    loan_abs = abs(Decimal(loan_payment or ZERO))
    base_val = max(ZERO, Decimal(base_lease_rate or ZERO))
    cash_outflow = max(dist_val, loan_abs)

    if exclude_from_excess:
        loan_base = -loan_abs
        loan_over_base = ZERO
        base_lease_cash = -max(ZERO, dist_val - loan_abs)
        excess_lease_cash = ZERO
    else:
        loan_base = -min(loan_abs, base_val)
        loan_over_base = -max(ZERO, loan_abs - base_val)
        base_lease_cash = -max(ZERO, min(dist_val, base_val) - loan_abs)
        excess_lease_cash = -max(ZERO, dist_val - max(base_val, loan_abs))

    return {
        "cash_outflow_monthly": _q2(cash_outflow),
        "loan_payment_monthly": _q2(-loan_abs),
        "loan_base_portion_monthly": _q2(loan_base),
        "loan_over_base_monthly": _q2(loan_over_base),
        "base_lease_cash_monthly": _q2(base_lease_cash),
        "excess_lease_cash_monthly": _q2(excess_lease_cash),
        "over_reg": _q2(-excess_lease_cash),
        "total_over_base_monthly": _q2(-(excess_lease_cash + loan_over_base)),
        "operating_lease_cost_monthly": _q2(loan_base + base_lease_cash),
    }


def compute_distribution_over_reg(
    *,
    monthly_distribution: Decimal,
    lender: str = "",
    loan_payment: Decimal = ZERO,
    base_lease_rate: Decimal = Decimal("600.00"),
    exclude_from_excess: bool = False,
) -> Decimal:
    """Return positive monthly Excess Lease (`over_reg`) for a single medallion."""
    del lender
    return compute_medallion_lease_breakdown(
        monthly_distribution=monthly_distribution,
        loan_payment=loan_payment,
        base_lease_rate=base_lease_rate,
        exclude_from_excess=exclude_from_excess,
    )["over_reg"]


def _get_live_tif_annual_estimate(year: int) -> Decimal:
    """Defensively read live total_tif_income_estimate from apps/tif/."""
    try:
        forecast = compute_tif_forecast(year=year)
        return _q2(forecast.get("total_tif_income_estimate", ZERO))
    except Exception:
        return ZERO


def compute_csuite_snapshot(
    as_of: date | None = None,
    *,
    use_live_baselines: bool | None = None,
) -> dict:
    """
    Master dependency-ordered financial model evaluator for C-Suite Financials:
    1. Loans (Medallion, Vehicle, SBA) + Lender summaries
    2. Distributions & Ownership Cap Table + Excess/Base Lease
    3. Growth Financials & 3-Year Car Loan Sizing
    4. Recurring Run-Rate P&L (2-pass for PCT_OF_ACCOUNT)
    5. Executive Summary, Net Profit Margin vs Goal Band & Per-Medallion Health

    Version-cached for 600s in namespace `csuite`.
    """
    today = as_of or eastern_today()
    mode_key = "auto" if use_live_baselines is None else ("live" if use_live_baselines else "manual")
    return cached_call(
        CACHE_NS_CSUITE,
        f"snapshot:{today.isoformat()}:{mode_key}",
        lambda: _compute_csuite_snapshot_uncached(as_of=today, use_live_baselines=use_live_baselines),
        timeout=600,
    )


def _compute_csuite_snapshot_uncached(
    as_of: date | None = None,
    *,
    use_live_baselines: bool | None = None,
) -> dict:
    today = as_of or eastern_today()
    cfg = CsuiteSettings.get_solo()

    # Resolve trailing weekly baselines (Live Week XX vs. Manual CsuiteSettings)
    want_live = (
        bool(cfg.use_live_weekly_baselines)
        if use_live_baselines is None
        else bool(use_live_baselines)
    )
    live_bl = None
    if want_live:
        from apps.csuite.weekly_services import get_latest_live_weekly_baselines

        live_bl = get_latest_live_weekly_baselines(as_of=today)

    if live_bl is not None:
        eff_avg_lease_weekly = Decimal(live_bl["average_lease_weekly"])
        eff_inventory_rate = Decimal(live_bl["inventory_rate"])
        eff_cc_per_med_6wk_avg = Decimal(live_bl["cc_per_med_6wk_avg"])
        eff_cc_processing_rate = Decimal(live_bl["cc_processing_rate"])
        eff_medallions_1_year_ago = int(live_bl["medallions_1_year_ago"])
        baseline_info = {
            "mode": "LIVE",
            "label": f"Live Week {live_bl['week_number']} Baselines",
            "week_number": live_bl["week_number"],
            "week_end": live_bl["week_end"],
            "source": live_bl["source"],
            "average_lease_weekly": eff_avg_lease_weekly,
            "inventory_rate": eff_inventory_rate,
            "cc_per_med_6wk_avg": eff_cc_per_med_6wk_avg,
            "cc_processing_rate": eff_cc_processing_rate,
            "medallions_1_year_ago": eff_medallions_1_year_ago,
        }
    else:
        eff_avg_lease_weekly = Decimal(cfg.average_lease_weekly)
        eff_inventory_rate = Decimal(cfg.inventory_rate)
        eff_cc_per_med_6wk_avg = Decimal(cfg.cc_per_med_6wk_avg)
        eff_cc_processing_rate = Decimal(cfg.cc_processing_rate)
        eff_medallions_1_year_ago = int(cfg.medallions_1_year_ago)
        baseline_info = {
            "mode": "MANUAL",
            "label": "Manual Baselines",
            "week_number": None,
            "week_end": None,
            "source": "MANUAL",
            "average_lease_weekly": eff_avg_lease_weekly,
            "inventory_rate": eff_inventory_rate,
            "cc_per_med_6wk_avg": eff_cc_per_med_6wk_avg,
            "cc_processing_rate": eff_cc_processing_rate,
            "medallions_1_year_ago": eff_medallions_1_year_ago,
        }

    # ------------------------------------------------------------------
    # 1. Loans
    # ------------------------------------------------------------------
    med_loans = list(MedallionLoan.objects.filter(is_active=True))
    med_loan_rows = [compute_medallion_loan_snapshot(l, as_of=today) for l in med_loans]

    veh_loans = list(VehicleLoan.objects.filter(is_active=True))
    vin_to_med = _load_pos_vin_to_medallion() if veh_loans else {}
    veh_loan_rows = [
        compute_vehicle_loan_snapshot(l, vin_to_medallion=vin_to_med, as_of=today)
        for l in veh_loans
    ]

    sba_loans = list(SbaLoan.objects.filter(is_active=True))
    sba_loan_rows = [compute_sba_loan_snapshot(l, as_of=today) for l in sba_loans]

    med_lender_map: dict[str, dict] = {}
    med_loan_by_medallion: dict[str, dict] = {}
    for row in med_loan_rows:
        lender_key = row["lender"] or "Other"
        bucket = med_lender_map.setdefault(
            lender_key,
            {
                "lender": lender_key,
                "count": 0,
                "balance": ZERO,
                "monthly_payment": ZERO,
                "maturing_soon_count": 0,
            },
        )
        bucket["count"] += 1
        bucket["balance"] = _q2(bucket["balance"] + row["current_balance"])
        bucket["monthly_payment"] = _q2(bucket["monthly_payment"] + row["monthly_payment"])
        if row["maturing_soon"]:
            bucket["maturing_soon_count"] += 1

        med = row["medallion_no"]
        if med not in med_loan_by_medallion:
            med_loan_by_medallion[med] = {
                "lender": row["lender"],
                "monthly_payment": row["monthly_payment"],
                "balance": row["current_balance"],
            }
        else:
            med_loan_by_medallion[med]["monthly_payment"] = _q2(
                med_loan_by_medallion[med]["monthly_payment"] + row["monthly_payment"]
            )
            med_loan_by_medallion[med]["balance"] = _q2(
                med_loan_by_medallion[med]["balance"] + row["current_balance"]
            )

    med_lender_summaries = sorted(med_lender_map.values(), key=lambda x: x["lender"])
    med_lender_pmt_by_lower = {
        k.strip().lower(): v["monthly_payment"] for k, v in med_lender_map.items()
    }

    total_med_loan_balance_raw = sum((r["_raw_balance"] for r in med_loan_rows), ZERO)
    total_med_loan_balance = _q2(total_med_loan_balance_raw)
    total_med_loan_monthly = _q2(sum((r["monthly_payment"] for r in med_loan_rows), ZERO))
    total_veh_loan_balance_raw = sum((r["_raw_balance"] for r in veh_loan_rows), ZERO)
    total_veh_loan_balance = _q2(total_veh_loan_balance_raw)
    total_veh_loan_monthly_raw = sum((r["_raw_monthly_payment"] for r in veh_loan_rows), ZERO)
    total_veh_loan_monthly = _q2(total_veh_loan_monthly_raw)
    total_sba_loan_balance_raw = sum((r["_raw_balance"] for r in sba_loan_rows), ZERO)
    total_sba_loan_balance = _q2(total_sba_loan_balance_raw)
    total_sba_loan_monthly = _q2(sum((r["monthly_payment"] for r in sba_loan_rows), ZERO))

    operating_debt_balance = _q2(total_veh_loan_balance_raw + total_sba_loan_balance_raw)
    operating_debt_monthly = _q2(total_veh_loan_monthly_raw + total_sba_loan_monthly)
    operating_debt_count = len(veh_loan_rows) + len(sba_loan_rows)

    total_debt_balance = _q2(
        total_med_loan_balance_raw + total_veh_loan_balance_raw + total_sba_loan_balance_raw
    )
    total_debt_monthly = _q2(
        total_med_loan_monthly + total_veh_loan_monthly_raw + total_sba_loan_monthly
    )

    veh_lender_map: dict[str, dict] = {}
    for row in veh_loan_rows:
        lk = row["lender"] or "Other"
        b = veh_lender_map.setdefault(
            lk, {"lender": lk, "count": 0, "balance": ZERO, "monthly_payment": ZERO}
        )
        b["count"] += 1
        b["balance"] = _q2(b["balance"] + row["current_balance"])
        b["monthly_payment"] = _q2(b["monthly_payment"] + row["monthly_payment"])
    veh_lender_summaries = sorted(veh_lender_map.values(), key=lambda x: x["lender"])

    # ------------------------------------------------------------------
    # 2. Distributions & Ownership Cap Table
    # ------------------------------------------------------------------
    base_lease = Decimal(cfg.base_lease_rate_monthly or Decimal("600.00"))
    ownership_qs = list(MedallionOwnership.objects.all())
    owners_by_med: dict[str, list[str]] = defaultdict(list)
    for own in ownership_qs:
        owners_by_med[own.medallion_no].append(own.owner or "")
    all_public_meds = {
        med
        for med, owners in owners_by_med.items()
        if owners and all(o.strip().lower() == "public" for o in owners)
    }

    active_dists = list(MedallionDistribution.objects.filter(is_active=True))
    dist_by_med: dict[str, dict] = {}
    dist_rows: list[dict] = []

    for dist in active_dists:
        loan_info = med_loan_by_medallion.get(dist.medallion_no)
        resolved_lender = dist.lender_override or (loan_info["lender"] if loan_info else "")
        loan_pmt = loan_info["monthly_payment"] if loan_info else ZERO
        is_all_public = dist.medallion_no in all_public_meds
        effective_excluded = bool(dist.exclude_from_excess or is_all_public)
        breakdown = compute_medallion_lease_breakdown(
            monthly_distribution=dist.monthly_distribution,
            loan_payment=loan_pmt,
            base_lease_rate=base_lease,
            exclude_from_excess=effective_excluded,
        )
        row = {
            "obj": dist,
            "id": dist.pk,
            "medallion_no": dist.medallion_no,
            "corporation": dist.corporation,
            "monthly_distribution": _q2(dist.monthly_distribution),
            "lender": resolved_lender,
            "lender_override": dist.lender_override,
            "loan_payment": loan_pmt,
            "over_reg": breakdown["over_reg"],
            "exclude_from_excess": bool(dist.exclude_from_excess),
            "is_all_public": is_all_public,
            "is_excluded": effective_excluded,
            "cash_outflow_monthly": breakdown["cash_outflow_monthly"],
            "loan_base_portion_monthly": breakdown["loan_base_portion_monthly"],
            "loan_over_base_monthly": breakdown["loan_over_base_monthly"],
            "base_lease_cash_monthly": breakdown["base_lease_cash_monthly"],
            "excess_lease_cash_monthly": breakdown["excess_lease_cash_monthly"],
            "total_over_base_monthly": breakdown["total_over_base_monthly"],
            "operating_lease_cost_monthly": breakdown["operating_lease_cost_monthly"],
            "notes": dist.notes,
        }
        dist_rows.append(row)
        dist_by_med[dist.medallion_no] = row

    current_cars = len(dist_rows)
    loaned_active_medallion_count = sum(1 for r in dist_rows if r["loan_payment"] != ZERO)
    total_dist_monthly = _q2(sum((r["monthly_distribution"] for r in dist_rows), ZERO))
    total_cash_outflow_monthly = _q2(sum((r["cash_outflow_monthly"] for r in dist_rows), ZERO))
    total_over_reg_monthly = _q2(sum((r["over_reg"] for r in dist_rows), ZERO))
    excess_lease_monthly = _q2(sum((r["excess_lease_cash_monthly"] for r in dist_rows), ZERO))
    base_lease_third_party_monthly = _q2(
        sum((r["base_lease_cash_monthly"] for r in dist_rows), ZERO)
    )
    total_loan_base_portion_monthly = _q2(
        sum((r["loan_base_portion_monthly"] for r in dist_rows), ZERO)
    )
    total_active_loan_over_base_monthly = _q2(
        sum((r["loan_over_base_monthly"] for r in dist_rows), ZERO)
    )
    total_active_loan_monthly = _q2(
        sum((r["loan_payment"] for r in dist_rows), ZERO)
    )
    total_operating_lease_cost_monthly = _q2(
        sum((r["operating_lease_cost_monthly"] for r in dist_rows), ZERO)
    )
    excluded_count = sum(1 for r in dist_rows if r["is_excluded"])
    active_dist_meds = set(dist_by_med.keys())
    departed_loan_monthly = _q2(
        sum(
            (r["monthly_payment"] for r in med_loan_rows if r["medallion_no"] not in active_dist_meds),
            ZERO,
        )
    )

    ownership_rows: list[dict] = []
    cap_table_map: dict[str, dict] = {}

    for own in ownership_qs:
        drow = dist_by_med.get(own.medallion_no)
        med_dist = drow["monthly_distribution"] if drow else ZERO
        share_monthly = _q2(med_dist * Decimal(own.shares))
        share_yearly = _q2(share_monthly * TWELVE)
        ownership_rows.append(
            {
                "obj": own,
                "id": own.pk,
                "medallion_no": own.medallion_no,
                "corporation": own.corporation or (drow["corporation"] if drow else ""),
                "owner": own.owner,
                "shares": own.shares,
                "beneficial_owner": own.beneficial_owner,
                "monthly_share": share_monthly,
                "yearly_share": share_yearly,
                "note": own.note,
            }
        )
        owner_key = own.owner or "Unassigned"
        bucket = cap_table_map.setdefault(
            owner_key,
            {
                "owner": owner_key,
                "is_public": owner_key.strip().lower() == "public",
                "medallions": Decimal("0.0000"),
                "monthly": ZERO,
                "yearly": ZERO,
            },
        )
        bucket["medallions"] += Decimal(own.shares)
        bucket["monthly"] = _q2(bucket["monthly"] + share_monthly)
        bucket["yearly"] = _q2(bucket["yearly"] + share_yearly)

    total_cap_medallions = sum(
        (b["medallions"] for b in cap_table_map.values()), Decimal("0")
    )
    cap_table_rows: list[dict] = []
    for b in cap_table_map.values():
        meds = b["medallions"]
        per_med = _q2(b["monthly"] / meds) if meds > 0 else ZERO
        fleet_pct = (
            _q2((meds / total_cap_medallions) * HUNDRED)
            if total_cap_medallions > 0
            else ZERO
        )
        cap_table_rows.append(
            {
                "owner": b["owner"],
                "is_public": b["is_public"],
                "medallions": meds.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
                "monthly": b["monthly"],
                "yearly": b["yearly"],
                "per_medallion_monthly": per_med,
                "fleet_pct": fleet_pct,
            }
        )
    # Sort: Executive owners by medallions desc, then Public at bottom (or by medallions desc)
    cap_table_rows.sort(key=lambda r: (1 if r["is_public"] else 0, -r["medallions"], r["owner"]))

    public_row = next((r for r in cap_table_rows if r["is_public"]), None)
    public_monthly = public_row["monthly"] if public_row else ZERO
    exec_rows = [r for r in cap_table_rows if not r["is_public"]]
    exec_meds = sum((r["medallions"] for r in exec_rows), ZERO)
    exec_monthly = _q2(sum((r["monthly"] for r in exec_rows), ZERO))
    exec_yearly = _q2(sum((r["yearly"] for r in exec_rows), ZERO))
    exec_market_value = _q2(exec_meds * Decimal(cfg.medallion_market_value))
    exec_lease_rate = _q2(exec_monthly / exec_meds) if exec_meds > 0 else ZERO
    exec_ror_pct = (
        _q2((exec_yearly / exec_market_value) * HUNDRED)
        if exec_market_value > 0
        else ZERO
    )
    exec_fleet_pct = (
        _q2((exec_meds / Decimal(current_cars)) * HUNDRED)
        if current_cars > 0
        else ZERO
    )
    loan_per_exec_med = (
        _q2(total_med_loan_balance / exec_meds) if exec_meds > 0 else ZERO
    )

    # ------------------------------------------------------------------
    # 3. Growth Financials
    # ------------------------------------------------------------------
    growth_rate = Decimal(cfg.target_growth_rate_pct) / HUNDRED
    target_cars = int(Decimal(current_cars) * (Decimal("1") + growth_rate))
    inventory_cars = int(Decimal(current_cars) * eff_inventory_rate)
    cars_running = max(0, current_cars - inventory_cars)

    wav_weight = Decimal(cfg.wav_weight_pct) / HUNDRED
    avg_car_cost = _q2(
        Decimal(cfg.wav_cost) * wav_weight
        + Decimal(cfg.hybrid_cost) * (Decimal("1") - wav_weight)
    )
    ret_years = Decimal(cfg.retirement_years)
    cars_retiring_raw = (Decimal(current_cars) / ret_years) if ret_years > 0 else ZERO
    cars_retiring = cars_retiring_raw.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    cars_to_grow = max(0, target_cars - current_cars)
    yearly_cost_to_grow_raw = avg_car_cost * (cars_retiring_raw + Decimal(cars_to_grow))
    yearly_cost_to_grow = _q2(yearly_cost_to_grow_raw)
    cost_left_to_grow = _q2(avg_car_cost * Decimal(cars_to_grow))
    future_cars_annual = _q2(
        -yearly_cost_to_grow_raw * (Decimal(cfg.future_cars_down_pct) / HUNDRED)
    )

    car_loan_value = _q2(avg_car_cost * (Decimal(cfg.car_loan_ltv_pct) / HUNDRED))
    car_loan_monthly_rate = float(cfg.car_loan_interest_rate_pct) / 100.0 / 12.0
    car_loan_ppm = (
        excel_pmt(car_loan_monthly_rate, cfg.car_loan_term_months, car_loan_value, 0.0)
        if cfg.car_loan_term_months > 0
        else ZERO
    )
    car_loan_ppy = _q2(car_loan_ppm * TWELVE)

    # ------------------------------------------------------------------
    # 4. Recurring Run-Rate P&L (2-pass evaluation)
    # ------------------------------------------------------------------
    active_lines = list(RecurringLineItem.objects.filter(is_active=True))
    live_tif_annual = (
        _get_live_tif_annual_estimate(today.year)
        if cfg.link_live_tif_forecast
        else None
    )

    live_liability_monthly_net: Decimal | None = None
    live_wc_annual: Decimal | None = None
    if cfg.link_live_liability_insurance or cfg.link_live_workers_comp:
        try:
            from apps.insurance.services import compute_liability_summary, compute_wc_summary

            if cfg.link_live_liability_insurance:
                with transaction.atomic():
                    liab_sum = compute_liability_summary()
                if liab_sum.get("active_count", 0) > 0:
                    live_liability_monthly_net = Decimal(liab_sum["monthly_net_per_car"])
            if cfg.link_live_workers_comp:
                with transaction.atomic():
                    wc_sum = compute_wc_summary()
                if wc_sum.get("active_count", 0) > 0:
                    live_wc_annual = Decimal(wc_sum["total_wc_annual"])
        except Exception:  # noqa: BLE001
            pass

    computed_by_account: dict[str, dict] = {}
    deferred_pct_lines: list[RecurringLineItem] = []

    def _eval_base_line(item: RecurringLineItem) -> dict:
        mode = item.calc_mode
        office_ins = is_office_insurance_line(item.account, item.category, item.description)
        per_car = ZERO
        raw_monthly = ZERO
        raw_annual = ZERO

        is_liab_line = (
            not office_ins
            and mode == RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE
        )
        is_wc_line = (
            not office_ins
            and mode == RecurringLineItem.CalcMode.LINKED_WORKERS_COMP
        )

        if is_liab_line:
            if cfg.link_live_liability_insurance and live_liability_monthly_net is not None:
                per_car = -abs(live_liability_monthly_net)
                raw_monthly = per_car * Decimal(current_cars)
                raw_annual = raw_monthly * TWELVE
            elif Decimal(item.per_car_amount or ZERO) != ZERO:
                per_car = Decimal(item.per_car_amount)
                raw_monthly = per_car * Decimal(current_cars)
                raw_annual = raw_monthly * TWELVE
            else:
                raw_monthly = Decimal(item.monthly_amount)
                raw_annual = raw_monthly * TWELVE
        elif is_wc_line:
            if cfg.link_live_workers_comp and live_wc_annual is not None:
                raw_annual = -abs(live_wc_annual)
                raw_monthly = raw_annual / TWELVE
            elif Decimal(item.annual_amount or ZERO) != ZERO:
                raw_annual = Decimal(item.annual_amount)
                raw_monthly = raw_annual / TWELVE
            else:
                raw_monthly = Decimal(item.monthly_amount)
                raw_annual = raw_monthly * TWELVE
        elif mode in (
            RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE,
            RecurringLineItem.CalcMode.LINKED_WORKERS_COMP,
        ):
            # Defensive guard: an unmigrated Office/Overhead row marked LINKED_* must still stay manual.
            if Decimal(item.monthly_amount or ZERO) != ZERO:
                raw_monthly = Decimal(item.monthly_amount)
                raw_annual = raw_monthly * TWELVE
            else:
                raw_annual = Decimal(item.annual_amount)
                raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.FIXED_MONTHLY:
            raw_monthly = Decimal(item.monthly_amount)
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.FIXED_ANNUAL:
            raw_annual = Decimal(item.annual_amount)
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.FIXED_WEEKLY:
            raw_annual = Decimal(item.weekly_amount) * FIFTY_TWO
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.PER_CURRENT_CAR:
            per_car = Decimal(item.per_car_amount)
            raw_monthly = per_car * Decimal(current_cars)
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.PER_RUNNING_CAR:
            per_car = Decimal(item.per_car_amount)
            raw_monthly = per_car * Decimal(cars_running)
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_LEASE_INCOME:
            per_car = (eff_avg_lease_weekly * FIFTY_TWO) / TWELVE
            raw_annual = eff_avg_lease_weekly * FIFTY_TWO * Decimal(current_cars)
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_INVENTORY_LOSS:
            per_car = -(eff_avg_lease_weekly * FIFTY_TWO) / TWELVE
            raw_annual = -(eff_avg_lease_weekly * FIFTY_TWO) * Decimal(inventory_cars)
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_TIF:
            raw_annual = (
                Decimal(live_tif_annual)
                if (cfg.link_live_tif_forecast and live_tif_annual is not None)
                else Decimal(item.annual_amount)
            )
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER:
            lk = (item.linked_lender or "").strip().lower()
            raw_monthly = med_lender_pmt_by_lower.get(lk, ZERO)
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS:
            raw_monthly = total_veh_loan_monthly_raw
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_SBA_LOAN:
            raw_monthly = total_sba_loan_monthly
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE:
            raw_monthly = excess_lease_monthly
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_BASE_LEASE:
            raw_monthly = base_lease_third_party_monthly
            raw_annual = raw_monthly * TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_CC_PROCESSING:
            per_car = (
                eff_cc_per_med_6wk_avg
                * (FIFTY_TWO / TWELVE)
                * eff_cc_processing_rate
            )
            raw_annual = (
                eff_cc_per_med_6wk_avg
                * FIFTY_TWO
                * eff_cc_processing_rate
                * Decimal(cars_running)
            )
            raw_monthly = raw_annual / TWELVE
        elif mode == RecurringLineItem.CalcMode.LINKED_FUTURE_CARS:
            raw_annual = future_cars_annual
            raw_monthly = raw_annual / TWELVE

        if is_add_back_category(item.category):
            if raw_annual > ZERO:
                raw_monthly = -raw_monthly
                raw_annual = -raw_annual
            if per_car > ZERO:
                per_car = -per_car

        monthly = _q2(raw_monthly)
        annual = _q2(raw_annual)
        display_per_car = (
            _q2(per_car)
            if per_car != ZERO
            else (_q2(raw_monthly / Decimal(current_cars)) if current_cars > 0 else ZERO)
        )
        return {
            "obj": item,
            "id": item.pk,
            "sort_order": item.sort_order,
            "account": item.account,
            "description": item.description,
            "category": item.category,
            "occurrence": item.occurrence,
            "calc_mode": mode,
            "calc_mode_label": item.get_calc_mode_display(),
            "per_car": display_per_car,
            "_raw_per_car": per_car,
            "_raw_monthly": raw_monthly,
            "monthly": monthly,
            "annual": annual,
            "note": item.note,
            "linked_lender": item.linked_lender,
            "reference_account": item.reference_account,
            "percent_factor": item.percent_factor,
            "partner_group": item.partner_group or PartnerGroup.UNASSIGNED,
            "partner_group_label": item.get_partner_group_display(),
            "beneficial_owner": item.beneficial_owner or "",
        }

    for item in active_lines:
        if item.calc_mode == RecurringLineItem.CalcMode.PCT_OF_ACCOUNT:
            deferred_pct_lines.append(item)
        else:
            row = _eval_base_line(item)
            computed_by_account[item.account.strip().lower()] = row

    for item in deferred_pct_lines:
        ref = computed_by_account.get((item.reference_account or "").strip().lower())
        factor = Decimal(item.percent_factor or Decimal("0"))
        if ref is not None:
            # Per-car percentage reference (e.g. Parts Rebates: B6 = B61 * -0.167, C6 = B6 * current_cars)
            # vs monthly percentage reference (e.g. Claims Paid out To Drivers: C8 = -C5 * 0.15)
            use_per_car_ref = (
                ref["_raw_per_car"] != ZERO
                and (
                    Decimal(item.per_car_amount or ZERO) != ZERO
                    or (item.reference_account or "").strip().lower() == "parts"
                )
            )
            if use_per_car_ref:
                per_car = ref["_raw_per_car"] * factor
                raw_monthly = per_car * Decimal(current_cars)
                raw_annual = raw_monthly * TWELVE
                if is_add_back_category(item.category) and raw_monthly > ZERO:
                    per_car = -per_car
                    raw_monthly = -raw_monthly
                    raw_annual = -raw_annual
                display_per_car = _q2(per_car)
            else:
                raw_monthly = ref["_raw_monthly"] * factor
                raw_annual = raw_monthly * TWELVE
                if is_add_back_category(item.category) and raw_monthly > ZERO:
                    raw_monthly = -raw_monthly
                    raw_annual = -raw_annual
                display_per_car = (
                    _q2(raw_monthly / Decimal(current_cars)) if current_cars > 0 else ZERO
                )
            monthly = _q2(raw_monthly)
            annual = _q2(raw_annual)
        else:
            raw_monthly = ZERO
            monthly = ZERO
            annual = ZERO
            display_per_car = ZERO

        computed_by_account[item.account.strip().lower()] = {
            "obj": item,
            "id": item.pk,
            "sort_order": item.sort_order,
            "account": item.account,
            "description": item.description,
            "category": item.category,
            "occurrence": item.occurrence,
            "calc_mode": item.calc_mode,
            "calc_mode_label": item.get_calc_mode_display(),
            "per_car": display_per_car,
            "_raw_per_car": ZERO,
            "_raw_monthly": raw_monthly,
            "monthly": monthly,
            "annual": annual,
            "note": item.note,
            "linked_lender": item.linked_lender,
            "reference_account": item.reference_account,
            "percent_factor": item.percent_factor,
            "partner_group": item.partner_group or PartnerGroup.UNASSIGNED,
            "partner_group_label": item.get_partner_group_display(),
            "beneficial_owner": item.beneficial_owner or "",
        }

    budget_rows = sorted(
        computed_by_account.values(), key=lambda r: (r["sort_order"], r["account"])
    )

    gross_income_yearly = _q2(sum((r["annual"] for r in budget_rows if r["annual"] > ZERO), ZERO))
    total_expenses_yearly = _q2(sum((r["annual"] for r in budget_rows if r["annual"] < ZERO), ZERO))
    excess_cash_flow_yearly = _q2(gross_income_yearly + total_expenses_yearly)

    category_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in budget_rows:
        row["bucket"] = classify_budget_bucket(row["category"], row["calc_mode"], row["account"])
        row["pct_of_gross"] = (
            _q2((row["annual"] / gross_income_yearly) * HUNDRED)
            if gross_income_yearly > ZERO
            else ZERO
        )
        row["per_medallion_annual"] = (
            _q2(row["annual"] / Decimal(current_cars)) if current_cars > 0 else ZERO
        )
        category_totals[row["category"]] = _q2(category_totals[row["category"]] + row["annual"])

    exec_distributions_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["bucket"] == "exec_distributions"), ZERO)
    )
    excess_lease_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["bucket"] == "excess_lease"), ZERO)
    )
    overhead_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["bucket"] == "overhead"), ZERO)
    )
    add_back_rows = [r for r in budget_rows if r["bucket"] == "add_backs"]
    add_backs_annual = _q2(sum((r["annual"] for r in add_back_rows), ZERO))
    add_backs_profit_add = _q2(-add_backs_annual)
    operating_loans_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["bucket"] == "operating_loans"), ZERO)
    )
    medallion_loans_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["bucket"] == "medallion_loans"), ZERO)
    )
    loans_category_annual = _q2(operating_loans_annual + medallion_loans_annual)
    matched_loan_lines_annual = _q2(
        sum(
            (
                r["annual"]
                for r in budget_rows
                if r["bucket"] in ("operating_loans", "medallion_loans")
                or r["calc_mode"]
                in (
                    RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS,
                    RecurringLineItem.CalcMode.LINKED_SBA_LOAN,
                    RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER,
                )
            ),
            ZERO,
        )
    )
    loans_live_annual = _q2(total_debt_monthly * TWELVE)
    loan_pnl_variance_annual = _q2(matched_loan_lines_annual - loans_live_annual)

    # Economic separation: charge only Base Lease ($600/mo) per active non-excluded loaned
    # medallion (or full loan when excluded) to Operating Net Profit; any excess personal
    # Medallion Loan payment (plus 100% of departed medallion loans) is added back.
    if medallion_loans_annual < ZERO:
        live_loan_base_annual = _q2(total_loan_base_portion_monthly * TWELVE)
        medallion_loan_base_lease_annual = max(medallion_loans_annual, live_loan_base_annual)
        medallion_loan_over_base_annual = _q2(
            medallion_loans_annual - medallion_loan_base_lease_annual
        )
    else:
        medallion_loan_base_lease_annual = ZERO
        medallion_loan_over_base_annual = ZERO
    medallion_loan_over_base_profit_add = _q2(-medallion_loan_over_base_annual)

    # ------------------------------------------------------------------
    # 5. Executive Summary & Per-Medallion Health
    # ------------------------------------------------------------------
    current_net_profit = _q2(
        excess_cash_flow_yearly
        - exec_distributions_annual
        - excess_lease_annual
        - add_backs_annual
        - medallion_loan_over_base_annual
    )
    current_margin_pct = (
        _q2((current_net_profit / gross_income_yearly) * HUNDRED)
        if gross_income_yearly > ZERO
        else ZERO
    )
    goal_low_pct = Decimal(cfg.goal_margin_low_pct)
    goal_high_pct = Decimal(cfg.goal_margin_high_pct)
    goal_avg_pct = _q2((goal_low_pct + goal_high_pct) / Decimal("2"))

    goal_low_income = _q2(gross_income_yearly * (goal_low_pct / HUNDRED))
    goal_high_income = _q2(gross_income_yearly * (goal_high_pct / HUNDRED))
    goal_avg_income = _q2(gross_income_yearly * (goal_avg_pct / HUNDRED))

    total_add_backs_outflow_yearly = _q2(
        exec_distributions_annual
        + excess_lease_annual
        + add_backs_annual
        + medallion_loan_over_base_annual
    )
    gross_income_per_car = (
        _q2(gross_income_yearly / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    overhead_per_car = (
        _q2(overhead_annual / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    running_costs_yearly = _q2(
        total_expenses_yearly - overhead_annual - total_add_backs_outflow_yearly
    )
    running_costs_per_car = (
        _q2(running_costs_yearly / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    net_income_per_car = (
        _q2(current_net_profit / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    add_backs_per_car = (
        _q2(total_add_backs_outflow_yearly / Decimal(current_cars))
        if current_cars > 0
        else ZERO
    )
    fcf_per_car = (
        _q2(excess_cash_flow_yearly / Decimal(current_cars))
        if current_cars > 0
        else ZERO
    )

    # Business / Medallion Health (Monthly per medallion)
    gross_profit_per_medallion_mo = (
        _q2((current_net_profit / TWELVE) / Decimal(current_cars) + base_lease)
        if current_cars > 0
        else ZERO
    )
    net_profit_per_medallion_mo = (
        _q2((current_net_profit / TWELVE) / Decimal(current_cars))
        if current_cars > 0
        else ZERO
    )

    margin_progress_pct = max(
        0,
        min(
            100,
            int(
                (current_margin_pct / goal_high_pct * HUNDRED)
                if goal_high_pct > ZERO
                else 0
            ),
        ),
    )

    return {
        "as_of": today,
        "settings": cfg,
        "baselines": baseline_info,
        "loans": {
            "medallion_rows": med_loan_rows,
            "vehicle_rows": veh_loan_rows,
            "sba_rows": sba_loan_rows,
            "medallion_lender_summaries": med_lender_summaries,
            "vehicle_lender_summaries": veh_lender_summaries,
            "medallion_count": len(med_loan_rows),
            "vehicle_count": len(veh_loan_rows),
            "sba_count": len(sba_loan_rows),
            "total_medallion_balance": total_med_loan_balance,
            "total_medallion_monthly": total_med_loan_monthly,
            "total_vehicle_balance": total_veh_loan_balance,
            "total_vehicle_monthly": total_veh_loan_monthly,
            "total_sba_balance": total_sba_loan_balance,
            "total_sba_monthly": total_sba_loan_monthly,
            "operating_debt_count": operating_debt_count,
            "operating_debt_balance": operating_debt_balance,
            "operating_debt_monthly": operating_debt_monthly,
            "total_debt_balance": total_debt_balance,
            "total_debt_monthly": total_debt_monthly,
        },
        "distributions": {
            "rows": dist_rows,
            "count": len(dist_rows),
            "total_monthly": total_dist_monthly,
            "total_cash_outflow_monthly": total_cash_outflow_monthly,
            "total_over_reg_monthly": total_over_reg_monthly,
            "excess_lease_monthly": excess_lease_monthly,
            "base_lease_third_party_monthly": base_lease_third_party_monthly,
            "total_loan_base_portion_monthly": total_loan_base_portion_monthly,
            "total_active_loan_over_base_monthly": total_active_loan_over_base_monthly,
            "total_active_loan_monthly": total_active_loan_monthly,
            "total_operating_lease_cost_monthly": total_operating_lease_cost_monthly,
            "departed_loan_monthly": departed_loan_monthly,
            "excluded_count": excluded_count,
            "base_lease_rate_monthly": base_lease,
        },
        "ownership": {
            "rows": ownership_rows,
            "count": len(ownership_rows),
            "cap_table": cap_table_rows,
            "public_monthly": public_monthly,
            "exec_medallions": exec_meds,
            "exec_monthly": exec_monthly,
            "exec_yearly": exec_yearly,
            "exec_market_value": exec_market_value,
            "exec_lease_rate": exec_lease_rate,
            "exec_ror_pct": exec_ror_pct,
            "exec_fleet_pct": exec_fleet_pct,
            "loan_per_exec_med": loan_per_exec_med,
        },
        "growth": {
            "current_cars": current_cars,
            "target_cars": target_cars,
            "inventory_cars": inventory_cars,
            "cars_running": cars_running,
            "avg_car_cost": avg_car_cost,
            "cars_retiring": cars_retiring,
            "cars_to_grow": cars_to_grow,
            "yearly_cost_to_grow": yearly_cost_to_grow,
            "cost_left_to_grow": cost_left_to_grow,
            "future_cars_annual": future_cars_annual,
            "car_loan_value": car_loan_value,
            "car_loan_ppm": car_loan_ppm,
            "car_loan_ppy": car_loan_ppy,
            "gross_income_per_car": gross_income_per_car,
            "running_costs_per_car": running_costs_per_car,
            "overhead_per_car": overhead_per_car,
            "net_income_per_car": net_income_per_car,
            "add_backs_per_car": add_backs_per_car,
            "fcf_per_car": fcf_per_car,
        },
        "budget": {
            "rows": budget_rows,
            "count": len(budget_rows),
            "category_totals": dict(category_totals),
            "gross_income_yearly": gross_income_yearly,
            "total_expenses_yearly": total_expenses_yearly,
            "excess_cash_flow_yearly": excess_cash_flow_yearly,
            "exec_distributions_annual": exec_distributions_annual,
            "excess_lease_annual": excess_lease_annual,
            "overhead_annual": overhead_annual,
            "add_back_rows": add_back_rows,
            "add_backs_annual": add_backs_annual,
            "add_backs_profit_add": add_backs_profit_add,
            "add_backs_count": len(add_back_rows),
            "operating_loans_annual": operating_loans_annual,
            "medallion_loans_annual": medallion_loans_annual,
            "loans_category_annual": loans_category_annual,
            "loaned_active_medallion_count": loaned_active_medallion_count,
            "medallion_loan_base_lease_annual": medallion_loan_base_lease_annual,
            "medallion_loan_over_base_annual": medallion_loan_over_base_annual,
            "medallion_loan_over_base_profit_add": medallion_loan_over_base_profit_add,
            "loan_pnl_variance_annual": loan_pnl_variance_annual,
            "has_loan_pnl_variance": abs(loan_pnl_variance_annual) > Decimal("1.00"),
            "live_tif_annual": live_tif_annual,
            "live_liability_monthly_net": live_liability_monthly_net,
            "live_wc_annual": live_wc_annual,
        },
        "summary": {
            "gross_income_yearly": gross_income_yearly,
            "total_expenses_yearly": total_expenses_yearly,
            "excess_cash_flow_yearly": excess_cash_flow_yearly,
            "current_net_profit": current_net_profit,
            "current_margin_pct": current_margin_pct,
            "goal_low_pct": goal_low_pct,
            "goal_high_pct": goal_high_pct,
            "goal_avg_pct": goal_avg_pct,
            "goal_low_income": goal_low_income,
            "goal_high_income": goal_high_income,
            "goal_avg_income": goal_avg_income,
            "margin_progress_pct": margin_progress_pct,
            "base_lease_rate_monthly": base_lease,
            "gross_profit_per_medallion_mo": gross_profit_per_medallion_mo,
            "net_profit_per_medallion_mo": net_profit_per_medallion_mo,
        },
    }


# ============================================================================
# Part 2: Live Bekman's Asset Lookup & Excel-Identical Loan Preview
# ============================================================================

def _parse_dec_input(val, default: Decimal = ZERO) -> Decimal:
    if val is None or val == "":
        return default
    if isinstance(val, Decimal):
        return val
    text = str(val).strip().replace("$", "").replace(",", "").replace("%", "")
    if not text:
        return default
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return default


def _parse_opt_dec(val) -> Decimal | None:
    if val is None or str(val).strip() == "":
        return None
    text = str(val).strip().replace("$", "").replace(",", "").replace("%", "")
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _parse_int_input(val, default: int = 0) -> int:
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _parse_iso_date_input(val) -> date | None:
    if isinstance(val, date):
        return val
    text = (str(val or "")).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def lookup_bekmans_asset(*, vin: str = "", medallion: str = "") -> dict:
    """
    Live read-only lookup against pos_mirror.pos_medallions + ops MedallionDistribution/Loan
    for spreadsheet-grade loan form autofill.
    """
    vin_clean = (vin or "").strip().upper()
    med_clean = (medallion or "").strip().upper()
    tif_cfg = TifSettings.get_solo()

    def _is_wav(maker: str, model: str, flag: bool | None = None) -> bool:
        return bool(
            flag
            or is_wav_model(f"{maker or ''} {model or ''}", settings_obj=tif_cfg)
            or detect_wav_vehicle(maker or "", model or "")
        )

    def _pick_best_pm(qs_list: list[PosMedallion]) -> PosMedallion | None:
        if not qs_list:
            return None
        qs_list.sort(key=lambda m: (0 if m.is_active else 1, -(m.taxi_id or 0)))
        return qs_list[0]

    pm: PosMedallion | None = None
    if vin_clean:
        try:
            with transaction.atomic():
                matches = list(PosMedallion.objects.filter(vin__iexact=vin_clean))
            pm = _pick_best_pm(matches)
        except DatabaseError:
            pm = None
        if pm is None:
            return {"found": False, "vin": vin_clean}
        yr = _parse_int_input(pm.make_year, 0) or None
        make = (pm.maker or "").strip()
        model = (pm.model or "").strip()
        owner_name = (pm.owner_name or "").strip()
        med_no = (pm.medallion_no or "").strip().upper()
        dist = MedallionDistribution.objects.filter(medallion_no=med_no).first() if med_no else None
        return {
            "found": True,
            "medallion_no": med_no,
            "plate": (pm.plate or "").strip(),
            "vin": (pm.vin or vin_clean).strip().upper(),
            "vehicle_year": yr,
            "make": make,
            "model": model,
            "is_wav": _is_wav(make, model, pm.wav_accessible),
            "owner_name": owner_name,
            "company": (dist.corporation if dist and dist.corporation else owner_name),
            "status": (pm.status or "").strip(),
        }

    if med_clean:
        try:
            with transaction.atomic():
                matches = list(PosMedallion.objects.filter(medallion_no__iexact=med_clean))
            pm = _pick_best_pm(matches)
        except DatabaseError:
            pm = None
        dist = MedallionDistribution.objects.filter(medallion_no=med_clean).first()
        existing_loan = MedallionLoan.objects.filter(medallion_no=med_clean, is_active=True).first()
        if pm is None and dist is None and existing_loan is None:
            return {"found": False, "medallion_no": med_clean}
        make = (pm.maker or "").strip() if pm else ""
        model = (pm.model or "").strip() if pm else ""
        owner_name = (pm.owner_name or "").strip() if pm else ""
        company = (
            (dist.corporation if dist and dist.corporation else "")
            or owner_name
            or (existing_loan.company if existing_loan else "")
        )
        return {
            "found": True,
            "medallion_no": med_clean,
            "company": company,
            "owner_name": owner_name,
            "vin": (pm.vin or "").strip().upper() if pm else "",
            "plate": (pm.plate or "").strip() if pm else "",
            "vehicle_year": (_parse_int_input(pm.make_year, 0) or None) if pm else None,
            "make": make,
            "model": model,
            "is_wav": _is_wav(make, model, pm.wav_accessible) if pm else False,
            "monthly_distribution": f"{dist.monthly_distribution:.2f}" if dist else "",
            "existing_lender": (
                (dist.lender_override if dist and dist.lender_override else "")
                or (existing_loan.lender if existing_loan else "")
            ),
            "status": (pm.status or "").strip() if pm else "",
        }

    return {"found": False}


def compute_loan_preview(
    loan_type: str,
    params: dict,
    *,
    as_of: date | None = None,
) -> dict:
    """
    Server-side Excel-identical loan formula preview for Medallion, Vehicle, and SBA forms.
    All interest rates in `params` are interpreted as percentages (e.g. '10.5' -> 10.5% -> 0.105).
    """
    today = as_of or eastern_today()
    cfg = CsuiteSettings.get_solo()
    kind = (loan_type or "medallion").strip().lower()

    term = max(0, _parse_int_input(params.get("term_length"), 0))
    orig_dt = _parse_iso_date_input(params.get("origination_date"))
    mat_dt = _parse_iso_date_input(params.get("maturity_date"))
    if mat_dt is None and orig_dt and term > 0:
        mat_dt = edate(orig_dt, term)

    if term > 0 and mat_dt and today < mat_dt:
        payments_left = datedif_months(today, mat_dt) + 1
    else:
        payments_left = 0

    payment_number = (
        max(1, term - payments_left + 1)
        if (term > 0 and payments_left > 0)
        else term
    )

    next_payment_date = (
        edate(mat_dt, -payments_left + 1) if (mat_dt and payments_left > 0) else None
    )
    last_payment_date = (
        edate(mat_dt, -payments_left) if (mat_dt and payments_left > 0) else None
    )
    days = (
        (next_payment_date - last_payment_date).days
        if (payments_left >= 1 and next_payment_date and last_payment_date)
        else 0
    )

    loan_amount = ZERO
    down_payment = ZERO
    monthly_payment = ZERO
    current_balance = ZERO
    note_a_balloon = ZERO
    total_balloon = ZERO
    rate_dec = Decimal("0.00000")
    is_wav = False

    if kind == "vehicle":
        if term == 0:
            term = cfg.car_loan_term_months or 36
            if mat_dt is None and orig_dt:
                mat_dt = edate(orig_dt, term)
                if today < mat_dt:
                    payments_left = datedif_months(today, mat_dt) + 1
                    payment_number = max(1, term - payments_left + 1)
                    next_payment_date = edate(mat_dt, -payments_left + 1)
                    last_payment_date = edate(mat_dt, -payments_left)
                    days = (next_payment_date - last_payment_date).days

        price = _parse_dec_input(params.get("purchase_price"), ZERO)
        fee = _parse_dec_input(params.get("fee_collected"), ZERO)
        custom_flag = str(params.get("custom_loan_amount") or "").strip().lower() in ("1", "true", "on", "yes")
        opt_loan_amt = _parse_opt_dec(params.get("loan_amount"))
        if custom_flag and opt_loan_amt is not None and opt_loan_amt > ZERO:
            loan_amount = _q2(opt_loan_amt)
        else:
            ltv = Decimal(cfg.car_loan_ltv_pct) / HUNDRED
            loan_amount = _q2(price * ltv + fee)

        opt_down = _parse_opt_dec(params.get("down_payment"))
        down_payment = _q2(opt_down) if (custom_flag and opt_down is not None) else _q2(price - loan_amount)

        raw_rate_pct = _parse_opt_dec(params.get("interest_rate"))
        rate_pct = raw_rate_pct if raw_rate_pct is not None else Decimal(cfg.car_loan_interest_rate_pct)
        rate_dec = (rate_pct / HUNDRED).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
        monthly_rate = float(rate_dec) / 12.0

        manual_pmt = _parse_opt_dec(params.get("manual_payment_override"))
        if manual_pmt is not None:
            pmt_raw = -abs(manual_pmt)
            monthly_payment = _q2(pmt_raw)
        elif term > 0 and loan_amount > ZERO:
            pmt_raw = Decimal(str(excel_pmt_raw(monthly_rate, term, loan_amount, 0.0)))
            monthly_payment = _q2(pmt_raw)
        else:
            pmt_raw = ZERO
            monthly_payment = ZERO

        manual_bal = _parse_opt_dec(params.get("manual_balance_override"))
        if manual_bal is not None:
            current_balance = _q2(manual_bal)
        elif payments_left > 0:
            current_balance = _q2(excel_pv_raw(monthly_rate, payments_left, float(pmt_raw), 0.0))
        else:
            current_balance = ZERO

        is_wav = detect_wav_vehicle(str(params.get("make") or ""), str(params.get("model") or ""))

    elif kind == "sba":
        note_a = _parse_dec_input(params.get("note_a"), ZERO)
        balloon = _parse_dec_input(params.get("balloon"), ZERO)
        rate_pct = _parse_dec_input(params.get("interest_rate"), Decimal("3.00"))
        rate_dec = (rate_pct / HUNDRED).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
        monthly_rate = float(rate_dec) / 12.0

        raw_pmt = _parse_dec_input(params.get("monthly_payment"), ZERO)
        monthly_payment = _q2(-abs(raw_pmt)) if raw_pmt != ZERO else ZERO

        manual_bal = _parse_opt_dec(params.get("manual_balance_override"))
        if manual_bal is not None:
            current_balance = _q2(manual_bal)
        elif payments_left > 0:
            current_balance = _q2(excel_pv_raw(monthly_rate, payments_left, monthly_payment, balloon))
        else:
            current_balance = ZERO

        loan_amount = _q2(note_a)
        note_a_balloon = _q2(balloon)
        total_balloon = _q2(balloon)

    else:  # medallion
        initial_note = _parse_dec_input(params.get("initial_note"), ZERO)
        note_b_balloon = _parse_dec_input(params.get("note_b_balloon"), ZERO)
        accrued_interest = _parse_dec_input(params.get("accrued_interest"), ZERO)
        principal_transfer = _parse_dec_input(params.get("principal_transfer"), ZERO)
        rate_pct = _parse_dec_input(params.get("note_a_interest_rate"), ZERO)
        rate_dec = (rate_pct / HUNDRED).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
        monthly_rate = float(rate_dec) / 12.0

        raw_pmt = _parse_dec_input(params.get("monthly_payment"), ZERO)
        monthly_payment = _q2(-abs(raw_pmt)) if raw_pmt != ZERO else ZERO

        if term > 0:
            note_a_balloon_raw = excel_fv_raw(monthly_rate, term + 1, monthly_payment, initial_note)
        else:
            note_a_balloon_raw = 0.0
        note_a_balloon = _q2(note_a_balloon_raw)

        manual_bal = _parse_opt_dec(params.get("manual_balance_override"))
        if manual_bal is not None:
            current_balance = _q2(manual_bal)
        elif term > 0 and payments_left > 0:
            current_balance = _q2(
                excel_pv_raw(monthly_rate, payments_left, monthly_payment, note_a_balloon_raw)
            )
        else:
            current_balance = ZERO

        loan_amount = _q2(initial_note)
        total_balloon = _q2(note_a_balloon + note_b_balloon + accrued_interest + principal_transfer)

    daily_interest = ((current_balance * rate_dec) / Decimal("365")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    upcoming_interest = (
        _q2(-((current_balance * rate_dec) / Decimal("365")) * Decimal(days))
        if (payments_left >= 1 and days > 0)
        else ZERO
    )
    upcoming_principal = _q2(monthly_payment - upcoming_interest) if payments_left >= 1 else ZERO

    return {
        "loan_type": kind,
        "maturity_date": mat_dt.isoformat() if mat_dt else "",
        "loan_amount": f"{loan_amount:.2f}",
        "down_payment": f"{down_payment:.2f}",
        "monthly_payment": f"{monthly_payment:.2f}",
        "payments_left": payments_left,
        "payment_number": payment_number,
        "current_balance": f"{current_balance:.2f}",
        "next_payment_date": next_payment_date.isoformat() if next_payment_date else "",
        "last_payment_date": last_payment_date.isoformat() if last_payment_date else "",
        "days": days,
        "daily_interest": f"{daily_interest:.2f}",
        "upcoming_interest": f"{upcoming_interest:.2f}",
        "upcoming_principal": f"{upcoming_principal:.2f}",
        "note_a_balloon": f"{note_a_balloon:.2f}",
        "total_balloon": f"{total_balloon:.2f}",
        "is_wav": is_wav,
    }


# ============================================================================
# Part 3: Fleet-Wide Bekman's -> C-Suite Medallion Sync & Reconciliation
# ============================================================================

def sync_csuite_medallions_from_bekmans(*, actor=None) -> dict:
    """
    Synchronize MedallionDistribution automatically with active pos_mirror.pos_medallions.
    - Empty-mirror guard: aborts cleanly without deactivating rows if 0 ACTIVE PosMedallions exist.
    - New active medallions -> create MedallionDistribution(monthly_distribution=0, is_active=True, needs_setup=True).
    - Returning inactive medallions -> reactivate (is_active=True, needs_setup=True).
    - Departed medallions -> mark is_active=False (NEVER delete distributions, ownerships, or loans).
    - Existing active medallions -> backfill blank corporation from owner_name only.
    """
    try:
        with transaction.atomic():
            has_active = PosMedallion.objects.filter(status__iexact="ACTIVE").exists()
    except DatabaseError:
        return {
            "skipped": True,
            "reason": "Bekman's pos_medallions mirror is unavailable.",
            "active_count": 0,
            "created_count": 0,
            "reactivated_count": 0,
            "deactivated_count": 0,
            "updated_count": 0,
        }

    if not has_active:
        return {
            "skipped": True,
            "reason": "Empty pos_medallions mirror (0 ACTIVE medallions).",
            "active_count": 0,
            "created_count": 0,
            "reactivated_count": 0,
            "deactivated_count": 0,
            "updated_count": 0,
        }

    active_pos_map: dict[str, PosMedallion] = {}
    with transaction.atomic():
        for pm in PosMedallion.objects.filter(status__iexact="ACTIVE").order_by("medallion_no", "-taxi_id"):
            med_key = (pm.medallion_no or "").strip().upper()
            if med_key and med_key not in active_pos_map:
                active_pos_map[med_key] = pm

    existing_by_med: dict[str, MedallionDistribution] = {
        d.medallion_no.upper(): d for d in MedallionDistribution.objects.all()
    }

    created_count = 0
    reactivated_count = 0
    deactivated_count = 0
    updated_count = 0

    with transaction.atomic():
        for med_no, pm in active_pos_map.items():
            owner_corp = (pm.owner_name or "").strip()[:150]
            dist = existing_by_med.get(med_no)
            if dist is None:
                dist = MedallionDistribution.objects.create(
                    medallion_no=med_no,
                    corporation=owner_corp,
                    monthly_distribution=ZERO,
                    is_active=True,
                    needs_setup=True,
                    updated_by=actor,
                )
                AuditLog.objects.create(
                    actor=actor,
                    module="csuite",
                    record_id=str(dist.pk),
                    action="CSUITE_MEDALLION_AUTO_ADDED",
                    diff_json={"medallion_no": med_no, "corporation": owner_corp},
                )
                created_count += 1
            elif not dist.is_active:
                dist.is_active = True
                dist.needs_setup = True
                if not dist.corporation and owner_corp:
                    dist.corporation = owner_corp
                if actor is not None:
                    dist.updated_by = actor
                dist.save(update_fields=["is_active", "needs_setup", "corporation", "updated_by", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    module="csuite",
                    record_id=str(dist.pk),
                    action="CSUITE_MEDALLION_REACTIVATED",
                    diff_json={"medallion_no": med_no, "corporation": dist.corporation},
                )
                reactivated_count += 1
            else:
                if not dist.corporation and owner_corp:
                    dist.corporation = owner_corp
                    if actor is not None:
                        dist.updated_by = actor
                    dist.save(update_fields=["corporation", "updated_by", "updated_at"])
                    updated_count += 1

        for med_no, dist in existing_by_med.items():
            if dist.is_active and med_no not in active_pos_map:
                dist.is_active = False
                if actor is not None:
                    dist.updated_by = actor
                dist.save(update_fields=["is_active", "updated_by", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    module="csuite",
                    record_id=str(dist.pk),
                    action="CSUITE_MEDALLION_AUTO_DEACTIVATED",
                    diff_json={"medallion_no": med_no, "is_active": {"old": True, "new": False}},
                )
                deactivated_count += 1

    if created_count + reactivated_count + deactivated_count + updated_count > 0:
        invalidate_csuite_cache()

    return {
        "skipped": False,
        "reason": "",
        "active_count": len(active_pos_map),
        "created_count": created_count,
        "reactivated_count": reactivated_count,
        "deactivated_count": deactivated_count,
        "updated_count": updated_count,
    }


def safe_sync_csuite_medallions_from_bekmans(*, actor=None) -> dict:
    """Safe wrapper ensuring Bekman's medallion sync never throws a 500 on /ops/ or C-Suite."""
    try:
        return sync_csuite_medallions_from_bekmans(actor=actor)
    except Exception as exc:  # noqa: BLE001
        return {
            "skipped": True,
            "reason": str(exc)[:200],
            "active_count": 0,
            "created_count": 0,
            "reactivated_count": 0,
            "deactivated_count": 0,
            "updated_count": 0,
        }


def _build_medallion_reconciliation_matrix_base(
    today: date,
    snapshot: dict | None = None,
) -> dict:
    """Uncached builder for the full Fleet Medallions reconciliation dataset."""
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    tif_cfg = TifSettings.get_solo()

    active_pos_by_med: dict[str, PosMedallion] = {}
    all_pos_by_med: dict[str, PosMedallion] = {}
    active_vins: set[str] = set()
    try:
        with transaction.atomic():
            all_pms = list(PosMedallion.objects.all().order_by("medallion_no", "-taxi_id"))
        for pm in all_pms:
            m_key = (pm.medallion_no or "").strip().upper()
            if not m_key:
                continue
            is_act = (pm.status or "").strip().upper() == "ACTIVE"
            if is_act:
                if m_key not in active_pos_by_med:
                    active_pos_by_med[m_key] = pm
                if pm.vin:
                    active_vins.add(pm.vin.strip().upper())
            if m_key not in all_pos_by_med or is_act:
                all_pos_by_med[m_key] = pm
    except DatabaseError:
        pass

    dist_by_med: dict[str, MedallionDistribution] = {
        d.medallion_no.upper(): d for d in MedallionDistribution.objects.all()
    }

    own_by_med: dict[str, list[MedallionOwnership]] = defaultdict(list)
    for o in MedallionOwnership.objects.all().order_by("medallion_no", "-shares", "owner"):
        own_by_med[o.medallion_no.upper()].append(o)

    tif_by_med: dict[str, TifEnrollment] = {}
    for enr in TifEnrollment.objects.exclude(status=TifEnrollment.Status.REMOVED).order_by(
        "-initial_hack_up_date", "-id"
    ):
        m_key = enr.medallion_no.upper()
        if m_key not in tif_by_med:
            tif_by_med[m_key] = enr

    med_loans_by_med: dict[str, list[dict]] = defaultdict(list)
    for ml in snap["loans"]["medallion_rows"]:
        med_loans_by_med[ml["medallion_no"].upper()].append(ml)

    veh_loans_by_med: dict[str, list[dict]] = defaultdict(list)
    veh_loans_by_vin: dict[str, list[dict]] = defaultdict(list)
    unassigned_vehicle_loans: list[dict] = []
    for vl in snap["loans"]["vehicle_rows"]:
        v_clean = (vl["vin"] or "").strip().upper()
        m_clean = (vl["medallion_no"] or "").strip().upper()
        if v_clean:
            veh_loans_by_vin[v_clean].append(vl)
        if m_clean and m_clean != "UNASSIGNED":
            veh_loans_by_med[m_clean].append(vl)
        if active_vins and v_clean and v_clean not in active_vins:
            unassigned_vehicle_loans.append(vl)

    # Contracts bulk lookup by pos_owner_id
    contract_by_owner: dict[int, OwnerContract] = {}
    for c in OwnerContract.objects.all().order_by("pos_owner_id", "-effective_date", "-id"):
        if c.pos_owner_id not in contract_by_owner or c.status == OwnerContract.Status.EXECUTED:
            contract_by_owner[c.pos_owner_id] = c
    exempt_owner_ids = set(OwnerContractExemption.objects.values_list("pos_owner_id", flat=True))

    # Insurance bulk lookup (Liability & Workers' Comp) when Insurance module policies are loaded
    liab_by_med: dict[str, object] = {}
    liab_by_derived: dict[str, object] = {}
    wc_by_policy: dict[str, object] = {}
    ins_link_by_med: dict[str, object] = {}
    wc_driver_hacks_by_med: dict[str, set[str]] = defaultdict(set)
    wc_lease_type_by_med: dict[str, str] = {}
    has_loaded_liab = False
    has_loaded_wc = False
    evaluate_wc_fn = None
    get_hereford_badge_fn = None
    try:
        from apps.insurance.models import (
            LiabilityPolicy,
            MedallionInsuranceLink,
            WorkersCompPolicy,
            get_liability_status_badge as get_hereford_badge_fn,
            normalize_derived_policy,
            normalize_lease_type,
        )
        from apps.insurance.services import evaluate_wc_compliance as evaluate_wc_fn
        from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard

        with transaction.atomic():
            for lp in LiabilityPolicy.objects.filter(is_active=True):
                has_loaded_liab = True
                liab_by_derived[lp.derived_policy.upper()] = lp
                if lp.medallion_no:
                    liab_by_med[lp.medallion_no.upper()] = lp
            for wp in WorkersCompPolicy.objects.filter(is_active=True):
                has_loaded_wc = True
                wc_by_policy[wp.policy_number.upper()] = wp
            for lnk in MedallionInsuranceLink.objects.all():
                ins_link_by_med[lnk.medallion_no.upper()] = lnk
            for m_no, hk in PosDriverLeaseCard.objects.values_list("medallion_no", "hack_license"):
                mk = (m_no or "").strip().upper()
                if mk:
                    wc_driver_hacks_by_med[mk].add((hk or "").strip().upper() or f"_IDX_{len(wc_driver_hacks_by_med[mk])}")
            for m_no, hk, lt_txt in (
                PosDriver.objects.filter(status_id__in=(0, 1))
                .order_by("status_id", "-driver_id")
                .values_list("medallion_no", "hack_license", "lease_type_txt")
            ):
                mk = (m_no or "").strip().upper()
                if not mk:
                    continue
                if mk not in wc_driver_hacks_by_med:
                    wc_driver_hacks_by_med[mk].add((hk or "").strip().upper() or f"_IDX_{len(wc_driver_hacks_by_med[mk])}")
                if mk not in wc_lease_type_by_med and lt_txt:
                    wc_lease_type_by_med[mk] = normalize_lease_type(lt_txt)
    except Exception:  # noqa: BLE001
        normalize_derived_policy = lambda s: (s or "").strip().upper()[:10]  # noqa: E731
        normalize_lease_type = lambda s: (s or "").strip().upper()[:30]  # noqa: E731

    # Anchor universe: active Bekman's medallions + departed medallions with open loans or open TIF
    departed_with_open: set[str] = set()
    for m_key in set(med_loans_by_med.keys()) | set(veh_loans_by_med.keys()) | set(tif_by_med.keys()):
        if m_key not in active_pos_by_med:
            has_open_tif = bool(
                m_key in tif_by_med
                and not tif_by_med[m_key].is_owner_direct_override
                and tif_by_med[m_key].status
                in (
                    TifEnrollment.Status.PENDING_APP,
                    TifEnrollment.Status.APP_SENT,
                    TifEnrollment.Status.ACTIVE,
                )
            )
            if m_key in med_loans_by_med or m_key in veh_loans_by_med or has_open_tif:
                departed_with_open.add(m_key)

    anchor_meds = sorted(set(active_pos_by_med.keys()) | departed_with_open)

    all_rows: list[dict] = []
    counts = {
        "active_bekmans": len(active_pos_by_med),
        "distributions_synced": 0,
        "ownership_complete": 0,
        "wavs_active": 0,
        "wavs_tracked_in_tif": 0,
        "dist_needs_setup": 0,
        "missing_ownership": 0,
        "bad_ownership_shares": 0,
        "tif_missing_wav": 0,
        "tif_needs_hack_up_date": 0,
        "departed_open_records": 0,
        "missing_liability_policy": 0,
        "missing_wc_policy": 0,
        "wc_exemption_violation": 0,
        "wc_exempt_approved": 0,
        "has_loaded_insurance": bool(has_loaded_liab or has_loaded_wc),
        "unassigned_vehicle_loans": len(unassigned_vehicle_loans),
        "rows_with_gaps": 0,
    }

    for med in anchor_meds:
        pm = active_pos_by_med.get(med) or all_pos_by_med.get(med)
        is_active_pos = med in active_pos_by_med
        dist = dist_by_med.get(med)
        owns = own_by_med.get(med, [])
        total_shares = sum((Decimal(o.shares) for o in owns), Decimal("0.0000"))
        tif_enr = tif_by_med.get(med)

        pm_vin = (pm.vin or "").strip().upper() if pm else ""
        pm_plate = (pm.plate or "").strip() if pm else ""
        pm_year = (pm.make_year or "").strip() if pm else ""
        pm_maker = (pm.maker or "").strip() if pm else ""
        pm_model = (pm.model or "").strip() if pm else ""
        vehicle_label = " ".join(p for p in (pm_year, pm_maker, pm_model) if p)
        is_wav = bool(
            pm
            and (
                is_wav_model(f"{pm_maker} {pm_model}", settings_obj=tif_cfg)
                or detect_wav_vehicle(pm_maker, pm_model)
            )
        )

        m_loans = med_loans_by_med.get(med, [])
        v_loans = veh_loans_by_vin.get(pm_vin, []) if pm_vin else veh_loans_by_med.get(med, [])
        if not v_loans and not is_active_pos:
            v_loans = veh_loans_by_med.get(med, [])

        contract = contract_by_owner.get(pm.owner_id) if (pm and pm.owner_id) else None
        is_contract_exempt = bool(pm and pm.owner_id in exempt_owner_ids)

        # Resolve Insurance policies (prefer live Bekman's pos_medallions -> fallback to MedallionInsuranceLink)
        ins_link = ins_link_by_med.get(med)
        pm_liab_pol = normalize_derived_policy(pm.ins_policy) if (pm and pm.ins_policy) else ""
        link_liab_pol = (ins_link.liability_policy_no or "").upper() if ins_link else ""
        resolved_liab_pol = (
            liab_by_derived.get(pm_liab_pol)
            or liab_by_derived.get(link_liab_pol)
            or liab_by_med.get(med)
        )
        pm_wc_pol = (pm.wcomp_policy or "").strip().upper() if (pm and pm.wcomp_policy) else ""
        link_wc_pol = (ins_link.wc_policy_no or "").strip().upper() if ins_link else ""
        resolved_wc_pol = wc_by_policy.get(pm_wc_pol) or wc_by_policy.get(link_wc_pol)

        missing_liability_policy = bool(is_active_pos and has_loaded_liab and resolved_liab_pol is None)
        eff_lt = wc_lease_type_by_med.get(med) or (normalize_lease_type(ins_link.lease_type) if ins_link else "")
        wc_drv_count = len(wc_driver_hacks_by_med.get(med, set()))
        wc_exempt_approved = bool(ins_link and ins_link.wc_exempt_approved)
        if evaluate_wc_fn is not None:
            wc_comp = evaluate_wc_fn(
                has_wc_policy=(resolved_wc_pol is not None),
                lease_type=eff_lt,
                active_driver_count=wc_drv_count,
                wc_exempt_approved=wc_exempt_approved,
            )
            wc_exempt_ok = bool(wc_comp["status"] == "EXEMPT_APPROVED")
            wc_exemption_violation = bool(is_active_pos and wc_comp["is_violation"])
            missing_wc_policy = bool(is_active_pos and has_loaded_wc and wc_comp["is_missing"])
        else:
            wc_exempt_ok = False
            wc_exemption_violation = False
            missing_wc_policy = bool(is_active_pos and has_loaded_wc and resolved_wc_pol is None)

        # Gap flags
        dist_needs_setup = bool(is_active_pos and (dist is None or not dist.is_active or dist.needs_setup))
        missing_ownership = bool(is_active_pos and len(owns) == 0)
        bad_ownership_shares = bool(
            is_active_pos
            and len(owns) > 0
            and abs(total_shares - Decimal("1.0000")) > Decimal("0.005")
        )
        tif_missing_wav = bool(is_active_pos and is_wav and tif_enr is None)
        tif_needs_hack_up_date = bool(
            is_active_pos
            and is_wav
            and tif_enr is not None
            and not tif_enr.is_owner_direct_override
            and tif_enr.status
            not in (
                TifEnrollment.Status.OWNER_DIRECT,
                TifEnrollment.Status.EXPIRED,
                TifEnrollment.Status.REMOVED,
            )
            and tif_enr.initial_hack_up_date is None
        )
        has_open_tif = bool(
            tif_enr is not None
            and not tif_enr.is_owner_direct_override
            and tif_enr.status
            in (
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            )
        )
        departed_open_records = bool(
            (not is_active_pos) and (bool(m_loans) or bool(v_loans) or has_open_tif)
        )

        gap_labels: list[str] = []
        if dist_needs_setup:
            gap_labels.append("Dist Needs Setup")
        if missing_ownership:
            gap_labels.append("Missing Ownership")
        if bad_ownership_shares:
            gap_labels.append(f"Shares {total_shares * HUNDRED:.1f}%")
        if tif_missing_wav:
            gap_labels.append("WAV Missing TIF")
        if tif_needs_hack_up_date:
            gap_labels.append("TIF Needs Hack-Up Date")
        if departed_open_records:
            gap_labels.append("Departed w/ Open Records")
        if missing_liability_policy:
            gap_labels.append("Missing Liability Policy")
        if wc_exemption_violation:
            gap_labels.append("WC Exemption Violated")
        elif missing_wc_policy:
            gap_labels.append("Missing WC Policy")

        has_any_gap = bool(gap_labels)

        if is_active_pos:
            if not dist_needs_setup:
                counts["distributions_synced"] += 1
            if not missing_ownership and not bad_ownership_shares:
                counts["ownership_complete"] += 1
            if is_wav:
                counts["wavs_active"] += 1
                if tif_enr is not None:
                    counts["wavs_tracked_in_tif"] += 1

        if dist_needs_setup:
            counts["dist_needs_setup"] += 1
        if missing_ownership:
            counts["missing_ownership"] += 1
        if bad_ownership_shares:
            counts["bad_ownership_shares"] += 1
        if tif_missing_wav:
            counts["tif_missing_wav"] += 1
        if tif_needs_hack_up_date:
            counts["tif_needs_hack_up_date"] += 1
        if departed_open_records:
            counts["departed_open_records"] += 1
        if missing_liability_policy:
            counts["missing_liability_policy"] += 1
        if wc_exemption_violation:
            counts["wc_exemption_violation"] += 1
        if wc_exempt_ok and is_active_pos:
            counts["wc_exempt_approved"] += 1
        if missing_wc_policy:
            counts["missing_wc_policy"] += 1
        if has_any_gap:
            counts["rows_with_gaps"] += 1

        all_rows.append(
            {
                "medallion_no": med,
                "is_active_pos": is_active_pos,
                "pos_status": (pm.status or "").strip() if pm else "DEPARTED",
                "vin": pm_vin,
                "plate": pm_plate,
                "vehicle_label": vehicle_label,
                "is_wav": is_wav,
                "owner_name": (pm.owner_name or "").strip() if pm else (dist.corporation if dist else ""),
                "owner_id": pm.owner_id if pm else None,
                "distribution": dist,
                "ownerships": owns,
                "total_shares": total_shares,
                "total_shares_pct": _q2(total_shares * HUNDRED),
                "tif_enrollment": tif_enr,
                "medallion_loans": m_loans,
                "vehicle_loans": v_loans,
                "contract": contract,
                "is_contract_exempt": is_contract_exempt,
                "liability_policy": resolved_liab_pol,
                "liability_status_badge": (
                    get_hereford_badge_fn(resolved_liab_pol.status)
                    if (resolved_liab_pol is not None and get_hereford_badge_fn is not None)
                    else None
                ),
                "liability_premium_pending": bool(
                    resolved_liab_pol is not None and resolved_liab_pol.annual_premium is None
                ),
                "wc_policy": resolved_wc_pol,
                "wc_exempt_ok": wc_exempt_ok,
                "wc_exemption_violation": wc_exemption_violation,
                "missing_liability_policy": missing_liability_policy,
                "missing_wc_policy": missing_wc_policy,
                "dist_needs_setup": dist_needs_setup,
                "missing_ownership": missing_ownership,
                "bad_ownership_shares": bad_ownership_shares,
                "tif_missing_wav": tif_missing_wav,
                "tif_needs_hack_up_date": tif_needs_hack_up_date,
                "departed_open_records": departed_open_records,
                "gap_labels": gap_labels,
                "has_any_gap": has_any_gap,
            }
        )

    counts["total_gaps"] = (
        counts["dist_needs_setup"]
        + counts["missing_ownership"]
        + counts["bad_ownership_shares"]
        + counts["tif_missing_wav"]
        + counts["departed_open_records"]
        + counts["missing_liability_policy"]
        + counts["missing_wc_policy"]
    )
    counts["ownership_gaps"] = counts["missing_ownership"] + counts["bad_ownership_shares"]
    counts["tif_gaps"] = counts["tif_missing_wav"] + counts["tif_needs_hack_up_date"]

    return {
        "all_rows": all_rows,
        "counts": counts,
        "unassigned_vehicle_loans": unassigned_vehicle_loans,
    }


def build_medallion_reconciliation_matrix(
    *,
    filter_mode: str = "all",
    query: str = "",
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Fleet-wide Medallion Tie-In & Reconciliation matrix joining Bekman's PosMedallion
    against Distributions, Ownership, TIF Enrollments, Medallion/Vehicle Loans, and Owner Contracts
    in bulk (zero N+1 queries). Unfiltered base dataset is version-cached for 600s under `csuite`;
    `filter_mode` and `query` slice cleanly in memory.
    """
    today = as_of or eastern_today()
    base = cached_call(
        CACHE_NS_CSUITE,
        f"medallion_matrix:{today.isoformat()}",
        lambda: _build_medallion_reconciliation_matrix_base(today, snapshot=snapshot),
        timeout=600,
    )
    all_rows = base["all_rows"]
    counts = base["counts"]
    unassigned_vehicle_loans = base["unassigned_vehicle_loans"]

    mode = (filter_mode or "all").strip().lower()
    if mode == "gaps":
        filtered = [r for r in all_rows if r["has_any_gap"]]
    elif mode == "dist_setup":
        filtered = [r for r in all_rows if r["dist_needs_setup"]]
    elif mode == "ownership":
        filtered = [r for r in all_rows if r["missing_ownership"] or r["bad_ownership_shares"]]
    elif mode == "tif":
        filtered = [r for r in all_rows if r["tif_missing_wav"] or r["tif_needs_hack_up_date"]]
    elif mode == "departed":
        filtered = [r for r in all_rows if r["departed_open_records"]]
    else:
        filtered = [r for r in all_rows if r["is_active_pos"]]

    q_lower = (query or "").strip().lower()
    if q_lower:
        filtered = [
            r
            for r in filtered
            if q_lower in r["medallion_no"].lower()
            or q_lower in r["vin"].lower()
            or q_lower in r["owner_name"].lower()
            or q_lower in (r["distribution"].corporation.lower() if r["distribution"] else "")
            or any(q_lower in o.owner.lower() for o in r["ownerships"])
        ]

    return {
        "rows": filtered,
        "counts": counts,
        "unassigned_vehicle_loans": unassigned_vehicle_loans,
        "filter_mode": mode,
    }


def get_csuite_medallion_ops_scorecard_summary() -> dict:
    """
    Lightweight Finance-gated /ops/ scorecard summary for C-Suite Medallion Sync.
    Read-only (no write-side sync on GET) and avoids running full loan amortization
    or compute_csuite_snapshot().
    """
    try:
        tif_cfg = TifSettings.get_solo()
        active_pos_by_med: dict[str, tuple[str, str, str, str]] = {}
        vin_to_med: dict[str, str] = {}
        vin_is_active: dict[str, bool] = {}

        def _fetch_pos_meds():
            return list(
                PosMedallion.objects.all()
                .order_by("medallion_no", "-taxi_id")
                .values_list(
                    "medallion_no",
                    "vin",
                    "status_id",
                    "status",
                    "maker",
                    "model",
                    "ins_policy",
                    "wcomp_policy",
                )
            )

        try:
            if connection.in_atomic_block:
                with transaction.atomic():
                    pos_rows = _fetch_pos_meds()
            else:
                pos_rows = _fetch_pos_meds()
        except DatabaseError:
            pos_rows = []

        for med_no, vin, status_id, status_txt, maker, model, ins_pol, wc_pol in pos_rows:
            m_key = (med_no or "").strip().upper()
            st_upper = (status_txt or "").strip().upper()
            is_act_row = st_upper == "ACTIVE"
            if is_act_row and m_key and m_key not in active_pos_by_med:
                active_pos_by_med[m_key] = (
                    (maker or "").strip(),
                    (model or "").strip(),
                    (ins_pol or "").strip(),
                    (wc_pol or "").strip().upper(),
                )
            v_key = (vin or "").strip().upper()
            if v_key and m_key:
                row_active = bool(status_id == 0 or is_act_row)
                if v_key not in vin_to_med or (row_active and not vin_is_active.get(v_key, False)):
                    vin_to_med[v_key] = m_key
                    vin_is_active[v_key] = row_active

        dist_map = {
            (m or "").upper(): (is_act, needs_set)
            for m, is_act, needs_set in MedallionDistribution.objects.values_list(
                "medallion_no", "is_active", "needs_setup"
            )
        }

        own_shares: dict[str, Decimal] = defaultdict(lambda: Decimal("0.0000"))
        own_counts: dict[str, int] = defaultdict(int)
        for m, sh in MedallionOwnership.objects.values_list("medallion_no", "shares"):
            mk = (m or "").upper()
            own_shares[mk] += Decimal(sh or 0)
            own_counts[mk] += 1

        tif_non_removed: dict[str, tuple[str, bool]] = {}
        for m, st, od in (
            TifEnrollment.objects.exclude(status=TifEnrollment.Status.REMOVED)
            .order_by("-initial_hack_up_date", "-id")
            .values_list("medallion_no", "status", "is_owner_direct_override")
        ):
            mk = (m or "").upper()
            if mk not in tif_non_removed:
                tif_non_removed[mk] = (st, bool(od))

        active_med_loan_meds = {
            (m or "").strip().upper()
            for m in MedallionLoan.objects.filter(is_active=True).values_list("medallion_no", flat=True)
            if m
        }
        active_veh_loan_meds: set[str] = set()
        for vin, med_ov in VehicleLoan.objects.filter(is_active=True).values_list(
            "vin", "medallion_override"
        ):
            m_clean = (med_ov or "").strip().upper() or vin_to_med.get((vin or "").strip().upper(), "")
            if m_clean and m_clean != "UNASSIGNED":
                active_veh_loan_meds.add(m_clean)

        # Insurance policy coverage counts (when loaded)
        liab_meds: set[str] = set()
        liab_derived: set[str] = set()
        wc_policies: set[str] = set()
        ins_links: dict[str, tuple[str, str, bool, str]] = {}
        wc_drv_hacks: dict[str, set[str]] = defaultdict(set)
        wc_lt_map: dict[str, str] = {}
        has_loaded_liab = False
        has_loaded_wc = False
        evaluate_wc_score = None
        try:
            from apps.insurance.models import (
                LiabilityPolicy,
                MedallionInsuranceLink,
                WorkersCompPolicy,
                normalize_derived_policy,
                normalize_lease_type as norm_lt_fn,
            )
            from apps.insurance.services import evaluate_wc_compliance as evaluate_wc_score
            from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard

            for dp, lm in LiabilityPolicy.objects.filter(is_active=True).values_list(
                "derived_policy", "medallion_no"
            ):
                has_loaded_liab = True
                if dp:
                    liab_derived.add(dp.upper())
                if lm:
                    liab_meds.add(lm.upper())
            for wp in WorkersCompPolicy.objects.filter(is_active=True).values_list(
                "policy_number", flat=True
            ):
                has_loaded_wc = True
                if wp:
                    wc_policies.add(wp.upper())
            for lm, lp_no, wp_no, ex_app, lnk_lt in MedallionInsuranceLink.objects.values_list(
                "medallion_no", "liability_policy_no", "wc_policy_no", "wc_exempt_approved", "lease_type"
            ):
                if lm:
                    ins_links[lm.upper()] = (
                        (lp_no or "").strip().upper(),
                        (wp_no or "").strip().upper(),
                        bool(ex_app),
                        norm_lt_fn(lnk_lt),
                    )
            if has_loaded_wc and any(v[2] for v in ins_links.values()):
                for m_no, hk in PosDriverLeaseCard.objects.values_list("medallion_no", "hack_license"):
                    mk = (m_no or "").strip().upper()
                    if mk:
                        wc_drv_hacks[mk].add((hk or "").strip().upper() or f"_IDX_{len(wc_drv_hacks[mk])}")
                for m_no, hk, lt_txt in (
                    PosDriver.objects.filter(status_id__in=(0, 1))
                    .order_by("status_id", "-driver_id")
                    .values_list("medallion_no", "hack_license", "lease_type_txt")
                ):
                    mk = (m_no or "").strip().upper()
                    if not mk:
                        continue
                    if mk not in wc_drv_hacks:
                        wc_drv_hacks[mk].add((hk or "").strip().upper() or f"_IDX_{len(wc_drv_hacks[mk])}")
                    if mk not in wc_lt_map and lt_txt:
                        wc_lt_map[mk] = norm_lt_fn(lt_txt)
        except Exception:  # noqa: BLE001
            normalize_derived_policy = lambda s: (s or "").strip().upper()[:10]  # noqa: E731

        dist_needs_setup = 0
        missing_ownership = 0
        bad_ownership_shares = 0
        tif_missing_wav = 0
        missing_liability_policy = 0
        missing_wc_policy = 0

        for med, (maker, model, ins_pol, wc_pol) in active_pos_by_med.items():
            d_info = dist_map.get(med)
            if d_info is None or not d_info[0] or d_info[1]:
                dist_needs_setup += 1
            ocnt = own_counts.get(med, 0)
            if ocnt == 0:
                missing_ownership += 1
            elif abs(own_shares[med] - Decimal("1.0000")) > Decimal("0.005"):
                bad_ownership_shares += 1
            if is_wav_model(f"{maker} {model}", settings_obj=tif_cfg) or detect_wav_vehicle(maker, model):
                if med not in tif_non_removed:
                    tif_missing_wav += 1
            if has_loaded_liab:
                pm_liab = normalize_derived_policy(ins_pol) if ins_pol else ""
                lnk_liab = ins_links.get(med, ("", "", False, ""))[0]
                if not (
                    (pm_liab and pm_liab in liab_derived)
                    or (lnk_liab and lnk_liab in liab_derived)
                    or med in liab_meds
                ):
                    missing_liability_policy += 1
            if has_loaded_wc:
                lnk_info = ins_links.get(med, ("", "", False, ""))
                lnk_wc = lnk_info[1]
                has_wc_pol = bool((wc_pol and wc_pol in wc_policies) or (lnk_wc and lnk_wc in wc_policies))
                if evaluate_wc_score is not None:
                    comp = evaluate_wc_score(
                        has_wc_policy=has_wc_pol,
                        lease_type=wc_lt_map.get(med) or lnk_info[3],
                        active_driver_count=len(wc_drv_hacks.get(med, set())),
                        wc_exempt_approved=lnk_info[2],
                    )
                    if comp["is_missing"]:
                        missing_wc_policy += 1
                elif not has_wc_pol:
                    missing_wc_policy += 1

        open_tif_statuses = {
            TifEnrollment.Status.PENDING_APP,
            TifEnrollment.Status.APP_SENT,
            TifEnrollment.Status.ACTIVE,
        }
        departed_open_records = 0
        for mk in active_med_loan_meds | active_veh_loan_meds | set(tif_non_removed.keys()):
            if mk in active_pos_by_med:
                continue
            tif_info = tif_non_removed.get(mk)
            has_open_tif = bool(tif_info and not tif_info[1] and tif_info[0] in open_tif_statuses)
            if mk in active_med_loan_meds or mk in active_veh_loan_meds or has_open_tif:
                departed_open_records += 1

        total_gaps = (
            dist_needs_setup
            + missing_ownership
            + bad_ownership_shares
            + tif_missing_wav
            + departed_open_records
            + missing_liability_policy
            + missing_wc_policy
        )
        return {
            "total_gaps": total_gaps,
            "dist_needs_setup": dist_needs_setup,
            "missing_ownership": missing_ownership,
            "bad_ownership_shares": bad_ownership_shares,
            "tif_missing_wav": tif_missing_wav,
            "departed_open_records": departed_open_records,
            "is_critical": bool(missing_ownership > 0 or departed_open_records > 0),
        }
    except Exception:  # noqa: BLE001
        return {
            "total_gaps": 0,
            "dist_needs_setup": 0,
            "missing_ownership": 0,
            "bad_ownership_shares": 0,
            "tif_missing_wav": 0,
            "departed_open_records": 0,
            "is_critical": False,
        }


# ============================================================================
# Part 4: Net Profit Flow Visualization (Beneficial Owner & Partner Groups)
# ============================================================================

PROFIT_FLOW_PERIODS = {
    "annual": ("Annual", Decimal("1")),
    "monthly": ("Monthly", TWELVE),
    "weekly": ("Weekly", FIFTY_TWO),
}

_PARTNER_GROUP_LABELS = dict(PartnerGroup.choices)
_PARTNER_GROUP_ORDER = {
    PartnerGroup.MESSADOS: 0,
    PartnerGroup.GEORGITON: 1,
    PartnerGroup.SHARED_50_50: 2,
    PartnerGroup.PUBLIC: 3,
    PartnerGroup.OTHER: 4,
    PartnerGroup.UNASSIGNED: 5,
}


def _scale_amount(val: Decimal, divisor: Decimal) -> Decimal:
    if divisor == Decimal("1"):
        return _q2(val)
    return _q2(val / divisor)


def _split_amount_across_shares(
    total_amount: Decimal,
    entries: list[tuple[str, Decimal]],
) -> tuple[list[tuple[str, Decimal]], Decimal, bool]:
    """
    Split `total_amount` across `(key, raw_share)` ownership entries.
    - If `sum(shares) < 1.0`, the remaining `(1 - sum)` is returned as `unassigned_amount`.
    - If `sum(shares) > 1.0`, shares are normalized proportionally and `over_allocated=True`.
    - Adjusts the largest share by any +/-$0.01 rounding delta so parts sum exactly to `total_amount`.
    """
    if total_amount == ZERO:
        return [(k, ZERO) for k, _ in entries], ZERO, False
    if not entries:
        return [], _q2(total_amount), False

    positive_entries = [(k, max(Decimal("0"), Decimal(sh or 0))) for k, sh in entries]
    share_sum = sum((sh for _, sh in positive_entries), Decimal("0"))
    if share_sum <= Decimal("0"):
        return [], _q2(total_amount), False

    over_allocated = share_sum > Decimal("1.0001")
    denom = share_sum if over_allocated else Decimal("1")

    allocated: list[tuple[str, Decimal]] = []
    allocated_sum = ZERO
    for key, sh in positive_entries:
        part = _q2(total_amount * (sh / denom))
        allocated.append((key, part))
        allocated_sum = _q2(allocated_sum + part)

    if over_allocated or abs(share_sum - Decimal("1")) <= Decimal("0.0005"):
        unassigned = ZERO
        delta = _q2(total_amount - allocated_sum)
        if delta != ZERO and allocated:
            max_idx = max(range(len(allocated)), key=lambda i: abs(allocated[i][1]))
            k_max, v_max = allocated[max_idx]
            allocated[max_idx] = (k_max, _q2(v_max + delta))
    else:
        unassigned = _q2(total_amount - allocated_sum)

    return allocated, unassigned, over_allocated


def _build_profit_flow_sankey(
    *,
    channels: list[dict],
    channel_to_dest: dict[str, dict[str, Decimal]],
    net_profit: Decimal,
    total_distributed: Decimal,
    retained_fcf: Decimal,
    divisor: Decimal,
) -> dict:
    """
    Build server-side SVG Sankey coordinates (viewBox 0 0 920 330) showing:
    Left (Net Profit Pool) -> Middle (5 Profit Channels) -> Right (Partner / Destination Buckets).
    Pure inline SVG, zero JS/CDN dependencies.
    """
    width = 920
    height = 330
    top_pad = 18.0
    bottom_pad = 18.0
    usable_h = height - top_pad - bottom_pad
    gap = 12.0

    # Only positive flows are drawn as bands; deficits are surfaced via clear callout badges.
    pos_channels = [c for c in channels if c["amount_annual"] > ZERO]
    total_flow_annual = sum((c["amount_annual"] for c in pos_channels), ZERO)
    if total_flow_annual <= ZERO:
        return {
            "has_flow": False,
            "width": width,
            "height": height,
            "left_node": None,
            "middle_nodes": [],
            "right_nodes": [],
            "left_links": [],
            "right_links": [],
            "is_over_distributed": retained_fcf < ZERO,
            "deficit_display": _scale_amount(abs(retained_fcf), divisor) if retained_fcf < ZERO else ZERO,
        }

    dest_specs = [
        ("MESSADOS", "Messados", "#0284c7", "#e0f2fe", "#0369a1"),
        ("GEORGITON", "Georgiton", "#059669", "#d1fae5", "#047857"),
        ("PUBLIC", "Public / 3rd Party", "#64748b", "#f1f5f9", "#475569"),
        ("RETAINED", "Retained in QML", "#475569", "#e2e8f0", "#334155"),
        ("OTHER", "Other", "#7c3aed", "#ede9fe", "#6d28d9"),
        ("UNASSIGNED", "Unassigned", "#e11d48", "#ffe4e6", "#be123c"),
    ]

    dest_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for ch in pos_channels:
        ck = ch["key"]
        for dk, amt in channel_to_dest.get(ck, {}).items():
            if amt > ZERO:
                dest_totals[dk] = _q2(dest_totals[dk] + amt)

    active_dests = [spec for spec in dest_specs if dest_totals.get(spec[0], ZERO) > ZERO]

    def _layout_column(items: list[tuple[str, str, Decimal, str, str, str]], x: float, w: float) -> list[dict]:
        n = len(items)
        total_v = sum((float(it[2]) for it in items), 0.0)
        if n == 0 or total_v <= 0:
            return []
        min_h = 26.0
        avail = max(40.0, usable_h - gap * max(0, n - 1))
        raw_heights = [max(min_h, (float(it[2]) / total_v) * avail) for it in items]
        sum_h = sum(raw_heights)
        scale = avail / sum_h if sum_h > avail else 1.0
        heights = [h * scale for h in raw_heights]
        total_block = sum(heights) + gap * max(0, n - 1)
        y_cursor = top_pad + max(0.0, (usable_h - total_block) / 2.0)

        nodes = []
        for idx, (key, label, amt_ann, color, bg, text_color) in enumerate(items):
            h = heights[idx]
            pct = _q2((amt_ann / total_flow_annual) * HUNDRED) if total_flow_annual > ZERO else ZERO
            nodes.append(
                {
                    "key": key,
                    "label": label,
                    "amount_annual": amt_ann,
                    "amount_display": _scale_amount(amt_ann, divisor),
                    "pct": pct,
                    "x": round(x, 1),
                    "y": round(y_cursor, 1),
                    "w": round(w, 1),
                    "h": round(h, 1),
                    "mid_y": round(y_cursor + h / 2.0, 1),
                    "label_x": round(x + 12.0, 1),
                    "label_x_compact": round(x + 10.0, 1),
                    "title_y": round(y_cursor + h / 2.0 - 4.0, 1),
                    "value_y": round(y_cursor + h / 2.0 + 11.0, 1),
                    "single_y": round(y_cursor + h / 2.0 + 4.0, 1),
                    "color": color,
                    "bg": bg,
                    "text_color": text_color,
                    "_out_cursor": y_cursor,
                    "_in_cursor": y_cursor,
                }
            )
            y_cursor += h + gap
        return nodes

    left_label = (
        "Distributed Pool"
        if retained_fcf < ZERO
        else "Current Net Profit"
    )
    left_nodes = _layout_column(
        [("POOL", left_label, total_flow_annual, "#0f172a", "#f8fafc", "#0f172a")],
        x=16.0,
        w=185.0,
    )
    mid_nodes = _layout_column(
        [
            (c["key"], c["label"], c["amount_annual"], c["color"], c["bg"], c["text_color"])
            for c in pos_channels
        ],
        x=360.0,
        w=200.0,
    )
    right_nodes = _layout_column(
        [
            (dk, lbl, dest_totals[dk], col, bg, tcol)
            for dk, lbl, col, bg, tcol in active_dests
        ],
        x=715.0,
        w=190.0,
    )

    def _ribbon_path(x0: float, y0_top: float, y0_bot: float, x1: float, y1_top: float, y1_bot: float) -> str:
        cx = (x0 + x1) / 2.0
        return (
            f"M {x0:.1f} {y0_top:.1f} "
            f"C {cx:.1f} {y0_top:.1f}, {cx:.1f} {y1_top:.1f}, {x1:.1f} {y1_top:.1f} "
            f"L {x1:.1f} {y1_bot:.1f} "
            f"C {cx:.1f} {y1_bot:.1f}, {cx:.1f} {y0_bot:.1f}, {x0:.1f} {y0_bot:.1f} Z"
        )

    left_node = left_nodes[0]
    mid_by_key = {n["key"]: n for n in mid_nodes}
    right_by_key = {n["key"]: n for n in right_nodes}

    left_links = []
    for mn in mid_nodes:
        frac = float(mn["amount_annual"]) / float(total_flow_annual)
        band_h = frac * left_node["h"]
        y0_top = left_node["_out_cursor"]
        y0_bot = y0_top + band_h
        left_node["_out_cursor"] = y0_bot
        left_links.append(
            {
                "from_label": left_node["label"],
                "to_label": mn["label"],
                "amount_display": mn["amount_display"],
                "pct": mn["pct"],
                "color": mn["color"],
                "path": _ribbon_path(
                    left_node["x"] + left_node["w"],
                    y0_top,
                    y0_bot,
                    mn["x"],
                    mn["y"],
                    mn["y"] + mn["h"],
                ),
            }
        )

    right_links = []
    for mn in mid_nodes:
        ck = mn["key"]
        ch_total = float(mn["amount_annual"])
        if ch_total <= 0:
            continue
        for rn in right_nodes:
            dk = rn["key"]
            amt_ann = channel_to_dest.get(ck, {}).get(dk, ZERO)
            if amt_ann <= ZERO:
                continue
            src_h = (float(amt_ann) / ch_total) * mn["h"]
            dst_total = float(rn["amount_annual"])
            dst_h = (float(amt_ann) / dst_total) * rn["h"] if dst_total > 0 else 0.0
            y0_top = mn["_out_cursor"]
            y0_bot = y0_top + src_h
            mn["_out_cursor"] = y0_bot
            y1_top = rn["_in_cursor"]
            y1_bot = y1_top + dst_h
            rn["_in_cursor"] = y1_bot
            right_links.append(
                {
                    "from_label": mn["label"],
                    "to_label": rn["label"],
                    "amount_display": _scale_amount(amt_ann, divisor),
                    "pct": _q2((amt_ann / total_flow_annual) * HUNDRED),
                    "color": rn["color"],
                    "path": _ribbon_path(
                        mn["x"] + mn["w"],
                        y0_top,
                        y0_bot,
                        rn["x"],
                        y1_top,
                        y1_bot,
                    ),
                }
            )

    return {
        "has_flow": True,
        "width": width,
        "height": height,
        "left_node": left_node,
        "middle_nodes": mid_nodes,
        "right_nodes": right_nodes,
        "left_links": left_links,
        "right_links": right_links,
        "is_over_distributed": retained_fcf < ZERO,
        "deficit_display": _scale_amount(abs(retained_fcf), divisor) if retained_fcf < ZERO else ZERO,
        "net_profit_display": _scale_amount(net_profit, divisor),
        "total_distributed_display": _scale_amount(total_distributed, divisor),
    }


def compute_profit_flow_breakdown(
    snapshot: dict | None = None,
    *,
    period: str = "annual",
    as_of: date | None = None,
) -> dict:
    """
    Reconcile 100.00% of C-Suite Run-Rate `Current Net Profit` by:
      1. Channel (Excess Lease > Base, Medallion Loans > Base, Exec Distributions,
         Add-Backs, Retained / Excess Free Cash Flow)
      2. Beneficial Owner (e.g., Messados, Messados Family, Georgiton, Georgiton Family, Public)
      3. Partner Group (Messados vs. Georgiton 50/50 parity, variance, and equalization)

    Base Lease ($600/mo operating portion) is tracked strictly as a memo column and never
    added to Net Profit Flow totals.
    """
    period_key = (period or "annual").strip().lower()
    if period_key not in PROFIT_FLOW_PERIODS:
        period_key = "annual"
    period_label, divisor = PROFIT_FLOW_PERIODS[period_key]

    if snapshot is None:
        today = as_of or eastern_today()
        return cached_call(
            CACHE_NS_CSUITE,
            f"profit_flow:{today.isoformat()}:auto:{period_key}",
            lambda: _compute_profit_flow_from_snapshot(
                compute_csuite_snapshot(as_of=today),
                period_key=period_key,
                period_label=period_label,
                divisor=divisor,
            ),
            timeout=600,
        )

    snap_date = snapshot.get("as_of") or as_of or eastern_today()
    snap_mode = (snapshot.get("baselines") or {}).get("mode", "auto")
    return cached_call(
        CACHE_NS_CSUITE,
        f"profit_flow:{snap_date.isoformat()}:{snap_mode}:{period_key}",
        lambda: _compute_profit_flow_from_snapshot(
            snapshot,
            period_key=period_key,
            period_label=period_label,
            divisor=divisor,
        ),
        timeout=600,
    )


def _compute_profit_flow_from_snapshot(
    snapshot: dict,
    *,
    period_key: str,
    period_label: str,
    divisor: Decimal,
) -> dict:
    explicit_groups: dict[str, BeneficialOwnerGroup] = {
        obj.normalized_name: obj for obj in BeneficialOwnerGroup.objects.all()
    }

    def _resolve_owner(raw_label: str) -> tuple[str, str, str, str]:
        """Return (norm_key, display_name, partner_group, source)."""
        cleaned = re.sub(r"\s+", " ", (raw_label or "").strip())
        if not cleaned:
            return ("__unassigned__", "Unassigned / Missing Ownership", PartnerGroup.UNASSIGNED, "SYSTEM")
        norm = normalize_beneficial_owner_key(cleaned)
        explicit = explicit_groups.get(norm)
        if explicit is not None:
            return (norm, explicit.display_name or cleaned, explicit.partner_group, "EXPLICIT")
        inferred = infer_partner_group(cleaned)
        if inferred != PartnerGroup.UNASSIGNED:
            return (norm, cleaned, inferred, "AUTO")
        return (norm, cleaned, PartnerGroup.UNASSIGNED, "UNMAPPED")

    # Group MedallionOwnership rows by medallion_no
    own_by_med: dict[str, list[dict]] = defaultdict(list)
    for o_row in snapshot["ownership"]["rows"]:
        med_no = (o_row["medallion_no"] or "").strip().upper()
        if not med_no:
            continue
        bo_label = (o_row.get("beneficial_owner") or "").strip() or (o_row.get("owner") or "").strip()
        norm_key, disp_name, pg, src = _resolve_owner(bo_label)
        own_by_med[med_no].append(
            {
                "medallion_no": med_no,
                "owner": o_row.get("owner") or "",
                "beneficial_owner_raw": o_row.get("beneficial_owner") or "",
                "norm_key": norm_key,
                "display_name": disp_name,
                "partner_group": pg,
                "mapping_source": src,
                "shares": Decimal(o_row.get("shares") or ZERO),
            }
        )

    # Accumulators per Beneficial Owner (keyed by norm_key)
    bo_buckets: dict[str, dict] = {}

    def _get_bo_bucket(norm_key: str, display_name: str, partner_group: str, source: str) -> dict:
        b = bo_buckets.get(norm_key)
        if b is None:
            b = {
                "norm_key": norm_key,
                "beneficial_owner": display_name,
                "partner_group": partner_group,
                "partner_group_label": _PARTNER_GROUP_LABELS.get(partner_group, partner_group),
                "mapping_source": source,
                "is_system": norm_key.startswith("__"),
                "medallions": Decimal("0.0000"),
                "excess_lease_annual": ZERO,
                "loan_over_base_annual": ZERO,
                "exec_dist_annual": ZERO,
                "add_backs_annual": ZERO,
                "base_lease_memo_annual": ZERO,
                "medallion_items": [],
                "budget_items": [],
            }
            bo_buckets[norm_key] = b
        return b

    # Track channel -> destination_bucket (MESSADOS, GEORGITON, PUBLIC, OTHER, UNASSIGNED, RETAINED)
    channel_to_dest: dict[str, dict[str, Decimal]] = {
        "excess_lease": defaultdict(lambda: ZERO),
        "loan_over_base": defaultdict(lambda: ZERO),
        "exec_dist": defaultdict(lambda: ZERO),
        "add_backs": defaultdict(lambda: ZERO),
        "retained": defaultdict(lambda: ZERO),
    }

    def _add_to_partner_dest(channel_key: str, partner_group: str, amount_annual: Decimal) -> None:
        if amount_annual == ZERO:
            return
        if partner_group == PartnerGroup.SHARED_50_50:
            half_m = _q2(amount_annual / Decimal("2"))
            half_g = _q2(amount_annual - half_m)
            channel_to_dest[channel_key][PartnerGroup.MESSADOS] = _q2(
                channel_to_dest[channel_key][PartnerGroup.MESSADOS] + half_m
            )
            channel_to_dest[channel_key][PartnerGroup.GEORGITON] = _q2(
                channel_to_dest[channel_key][PartnerGroup.GEORGITON] + half_g
            )
        else:
            channel_to_dest[channel_key][partner_group] = _q2(
                channel_to_dest[channel_key][partner_group] + amount_annual
            )

    # Also track Base Lease memo by Partner Group (splitting SHARED_50_50 evenly)
    base_lease_memo_by_group: dict[str, Decimal] = defaultdict(lambda: ZERO)
    medallions_by_group: dict[str, Decimal] = defaultdict(lambda: Decimal("0.0000"))

    def _add_memo_and_meds(partner_group: str, base_memo_ann: Decimal, med_shares: Decimal) -> None:
        if partner_group == PartnerGroup.SHARED_50_50:
            hm = _q2(base_memo_ann / Decimal("2"))
            hg = _q2(base_memo_ann - hm)
            base_lease_memo_by_group[PartnerGroup.MESSADOS] = _q2(
                base_lease_memo_by_group[PartnerGroup.MESSADOS] + hm
            )
            base_lease_memo_by_group[PartnerGroup.GEORGITON] = _q2(
                base_lease_memo_by_group[PartnerGroup.GEORGITON] + hg
            )
            ms_half = med_shares / Decimal("2")
            medallions_by_group[PartnerGroup.MESSADOS] += ms_half
            medallions_by_group[PartnerGroup.GEORGITON] += med_shares - ms_half
        else:
            base_lease_memo_by_group[partner_group] = _q2(
                base_lease_memo_by_group[partner_group] + base_memo_ann
            )
            medallions_by_group[partner_group] += med_shares

    # Inspect active budget lines to detect linked vs manual excess lease, exec dist, add backs
    budget_rows = snapshot["budget"]["rows"]
    linked_excess_lines = [
        r
        for r in budget_rows
        if r["calc_mode"] == RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE
        and r["bucket"] in ("excess_lease", "add_backs")
    ]
    has_linked_excess_in_pnl = bool(linked_excess_lines)
    linked_excess_pnl_annual = _q2(
        sum((-r["annual"] for r in linked_excess_lines), ZERO)
    )

    manual_excess_lines = [
        r
        for r in budget_rows
        if r["bucket"] == "excess_lease"
        and r["calc_mode"] != RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE
    ]
    exec_dist_lines = [r for r in budget_rows if r["bucket"] == "exec_distributions"]
    add_back_lines = [
        r
        for r in budget_rows
        if r["bucket"] == "add_backs"
        and r["calc_mode"] != RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE
    ]

    over_allocated_medallions: list[str] = []
    missing_ownership_medallions: list[str] = []

    # ------------------------------------------------------------------
    # Channel 1 (Active Medallions Excess Lease) & Channel 2 (Active Loans > Base)
    # + Memo (Base Lease)
    # ------------------------------------------------------------------
    dist_rows = snapshot["distributions"]["rows"]
    active_dist_meds: set[str] = set()
    attributed_excess_total = ZERO
    attributed_loan_over_base_total = ZERO

    target_loan_over_base_annual = _q2(
        snapshot["budget"].get("medallion_loan_over_base_profit_add", ZERO)
    )
    has_loan_over_base_in_pnl = target_loan_over_base_annual > ZERO

    for drow in dist_rows:
        med_no = drow["medallion_no"]
        active_dist_meds.add(med_no)
        med_excess_ann = (
            _q2(-drow["excess_lease_cash_monthly"] * TWELVE)
            if has_linked_excess_in_pnl
            else ZERO
        )
        med_loan_over_ann = (
            _q2(-drow["loan_over_base_monthly"] * TWELVE)
            if has_loan_over_base_in_pnl
            else ZERO
        )
        med_base_memo_ann = _q2(-drow["operating_lease_cost_monthly"] * TWELVE)

        entries_raw = own_by_med.get(med_no, [])
        if not entries_raw:
            if med_excess_ann != ZERO or med_loan_over_ann != ZERO or med_base_memo_ann != ZERO:
                missing_ownership_medallions.append(med_no)
            b_un = _get_bo_bucket(
                "__unassigned__",
                "Unassigned / Missing Ownership",
                PartnerGroup.UNASSIGNED,
                "SYSTEM",
            )
            b_un["excess_lease_annual"] = _q2(b_un["excess_lease_annual"] + med_excess_ann)
            b_un["loan_over_base_annual"] = _q2(b_un["loan_over_base_annual"] + med_loan_over_ann)
            b_un["base_lease_memo_annual"] = _q2(b_un["base_lease_memo_annual"] + med_base_memo_ann)
            b_un["medallions"] += Decimal("1.0000")
            if med_excess_ann != ZERO or med_loan_over_ann != ZERO or med_base_memo_ann != ZERO:
                b_un["medallion_items"].append(
                    {
                        "medallion_no": med_no,
                        "corporation": drow["corporation"],
                        "owner": "(Missing Ownership)",
                        "shares": Decimal("1.0000"),
                        "monthly_distribution": drow["monthly_distribution"],
                        "loan_payment": drow["loan_payment"],
                        "excess_lease_annual": med_excess_ann,
                        "loan_over_base_annual": med_loan_over_ann,
                        "base_lease_memo_annual": med_base_memo_ann,
                        "is_departed": False,
                    }
                )
            _add_to_partner_dest("excess_lease", PartnerGroup.UNASSIGNED, med_excess_ann)
            _add_to_partner_dest("loan_over_base", PartnerGroup.UNASSIGNED, med_loan_over_ann)
            _add_memo_and_meds(PartnerGroup.UNASSIGNED, med_base_memo_ann, Decimal("1.0000"))
            attributed_excess_total = _q2(attributed_excess_total + med_excess_ann)
            attributed_loan_over_base_total = _q2(attributed_loan_over_base_total + med_loan_over_ann)
            continue

        share_pairs = [(str(idx), e["shares"]) for idx, e in enumerate(entries_raw)]
        exc_parts, exc_un, over_alloc = _split_amount_across_shares(med_excess_ann, share_pairs)
        ln_parts, ln_un, _ = _split_amount_across_shares(med_loan_over_ann, share_pairs)
        base_parts, base_un, _ = _split_amount_across_shares(med_base_memo_ann, share_pairs)
        if over_alloc:
            over_allocated_medallions.append(med_no)

        share_sum = sum((e["shares"] for e in entries_raw), Decimal("0"))
        norm_denom = share_sum if over_alloc and share_sum > ZERO else Decimal("1")

        for idx, entry in enumerate(entries_raw):
            exc_amt = exc_parts[idx][1]
            ln_amt = ln_parts[idx][1]
            bm_amt = base_parts[idx][1]
            eff_share = (entry["shares"] / norm_denom).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )

            b = _get_bo_bucket(
                entry["norm_key"],
                entry["display_name"],
                entry["partner_group"],
                entry["mapping_source"],
            )
            b["medallions"] += eff_share
            b["excess_lease_annual"] = _q2(b["excess_lease_annual"] + exc_amt)
            b["loan_over_base_annual"] = _q2(b["loan_over_base_annual"] + ln_amt)
            b["base_lease_memo_annual"] = _q2(b["base_lease_memo_annual"] + bm_amt)
            b["medallion_items"].append(
                {
                    "medallion_no": med_no,
                    "corporation": drow["corporation"],
                    "owner": entry["owner"],
                    "shares": eff_share,
                    "monthly_distribution": drow["monthly_distribution"],
                    "loan_payment": drow["loan_payment"],
                    "excess_lease_annual": exc_amt,
                    "loan_over_base_annual": ln_amt,
                    "base_lease_memo_annual": bm_amt,
                    "is_departed": False,
                }
            )
            _add_to_partner_dest("excess_lease", entry["partner_group"], exc_amt)
            _add_to_partner_dest("loan_over_base", entry["partner_group"], ln_amt)
            _add_memo_and_meds(entry["partner_group"], bm_amt, eff_share)

        if exc_un != ZERO or ln_un != ZERO or base_un != ZERO:
            rem_share = max(Decimal("0.0000"), Decimal("1.0000") - share_sum)
            b_un = _get_bo_bucket(
                "__unassigned__",
                "Unassigned / Missing Ownership",
                PartnerGroup.UNASSIGNED,
                "SYSTEM",
            )
            b_un["medallions"] += rem_share
            b_un["excess_lease_annual"] = _q2(b_un["excess_lease_annual"] + exc_un)
            b_un["loan_over_base_annual"] = _q2(b_un["loan_over_base_annual"] + ln_un)
            b_un["base_lease_memo_annual"] = _q2(b_un["base_lease_memo_annual"] + base_un)
            b_un["medallion_items"].append(
                {
                    "medallion_no": med_no,
                    "corporation": drow["corporation"],
                    "owner": "(Unallocated Share)",
                    "shares": rem_share,
                    "monthly_distribution": drow["monthly_distribution"],
                    "loan_payment": drow["loan_payment"],
                    "excess_lease_annual": exc_un,
                    "loan_over_base_annual": ln_un,
                    "base_lease_memo_annual": base_un,
                    "is_departed": False,
                }
            )
            _add_to_partner_dest("excess_lease", PartnerGroup.UNASSIGNED, exc_un)
            _add_to_partner_dest("loan_over_base", PartnerGroup.UNASSIGNED, ln_un)
            _add_memo_and_meds(PartnerGroup.UNASSIGNED, base_un, rem_share)

        attributed_excess_total = _q2(attributed_excess_total + med_excess_ann)
        attributed_loan_over_base_total = _q2(attributed_loan_over_base_total + med_loan_over_ann)

    # Guard against any edge-case linked excess rounding/multi-line delta
    if has_linked_excess_in_pnl:
        linked_exc_delta = _q2(linked_excess_pnl_annual - attributed_excess_total)
        if linked_exc_delta != ZERO:
            b_var = _get_bo_bucket(
                "__unassigned__",
                "Unassigned / Missing Ownership",
                PartnerGroup.UNASSIGNED,
                "SYSTEM",
            )
            b_var["excess_lease_annual"] = _q2(b_var["excess_lease_annual"] + linked_exc_delta)
            _add_to_partner_dest("excess_lease", PartnerGroup.UNASSIGNED, linked_exc_delta)

    # ------------------------------------------------------------------
    # Channel 2b: Departed Medallion Loans + P&L Loan Reconciliation Residual
    # ------------------------------------------------------------------
    if has_loan_over_base_in_pnl:
        departed_by_med: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for mloan in snapshot["loans"]["medallion_rows"]:
            mno = (mloan["medallion_no"] or "").strip().upper()
            if mno and mno not in active_dist_meds:
                departed_by_med[mno] = _q2(
                    departed_by_med[mno] + abs(Decimal(mloan["monthly_payment"] or ZERO)) * TWELVE
                )
        for mno, dep_ann in departed_by_med.items():
            if dep_ann == ZERO:
                continue
            entries_raw = own_by_med.get(mno, [])
            if not entries_raw:
                b_un = _get_bo_bucket(
                    "__unassigned__",
                    "Unassigned / Missing Ownership",
                    PartnerGroup.UNASSIGNED,
                    "SYSTEM",
                )
                b_un["loan_over_base_annual"] = _q2(b_un["loan_over_base_annual"] + dep_ann)
                b_un["medallion_items"].append(
                    {
                        "medallion_no": mno,
                        "corporation": "(Departed)",
                        "owner": "(Missing Ownership)",
                        "shares": Decimal("1.0000"),
                        "monthly_distribution": ZERO,
                        "loan_payment": _q2(-dep_ann / TWELVE),
                        "excess_lease_annual": ZERO,
                        "loan_over_base_annual": dep_ann,
                        "base_lease_memo_annual": ZERO,
                        "is_departed": True,
                    }
                )
                _add_to_partner_dest("loan_over_base", PartnerGroup.UNASSIGNED, dep_ann)
            else:
                share_pairs = [(str(idx), e["shares"]) for idx, e in enumerate(entries_raw)]
                ln_parts, ln_un, _ = _split_amount_across_shares(dep_ann, share_pairs)
                for idx, entry in enumerate(entries_raw):
                    amt = ln_parts[idx][1]
                    b = _get_bo_bucket(
                        entry["norm_key"],
                        entry["display_name"],
                        entry["partner_group"],
                        entry["mapping_source"],
                    )
                    b["loan_over_base_annual"] = _q2(b["loan_over_base_annual"] + amt)
                    b["medallion_items"].append(
                        {
                            "medallion_no": mno,
                            "corporation": "(Departed)",
                            "owner": entry["owner"],
                            "shares": entry["shares"],
                            "monthly_distribution": ZERO,
                            "loan_payment": _q2(-dep_ann / TWELVE),
                            "excess_lease_annual": ZERO,
                            "loan_over_base_annual": amt,
                            "base_lease_memo_annual": ZERO,
                            "is_departed": True,
                        }
                    )
                    _add_to_partner_dest("loan_over_base", entry["partner_group"], amt)
                if ln_un != ZERO:
                    b_un = _get_bo_bucket(
                        "__unassigned__",
                        "Unassigned / Missing Ownership",
                        PartnerGroup.UNASSIGNED,
                        "SYSTEM",
                    )
                    b_un["loan_over_base_annual"] = _q2(b_un["loan_over_base_annual"] + ln_un)
                    _add_to_partner_dest("loan_over_base", PartnerGroup.UNASSIGNED, ln_un)
            attributed_loan_over_base_total = _q2(attributed_loan_over_base_total + dep_ann)

    loan_over_base_residual = _q2(target_loan_over_base_annual - attributed_loan_over_base_total)
    if loan_over_base_residual != ZERO:
        b_res = _get_bo_bucket(
            "__loan_variance__",
            "Loan Schedule vs. P&L Variance",
            PartnerGroup.UNASSIGNED,
            "SYSTEM",
        )
        b_res["loan_over_base_annual"] = _q2(
            b_res["loan_over_base_annual"] + loan_over_base_residual
        )
        _add_to_partner_dest("loan_over_base", PartnerGroup.UNASSIGNED, loan_over_base_residual)

    # ------------------------------------------------------------------
    # Channel 1b (Manual Excess), Channel 3 (Exec Distributions), Channel 4 (Add-Backs)
    # ------------------------------------------------------------------
    untagged_budget_lines: list[dict] = []
    all_taggable_budget_lines: list[dict] = []

    def _attribute_budget_line(brow: dict, channel_key: str, bo_field: str) -> None:
        amt_ann = _q2(-brow["annual"])
        pg = brow.get("partner_group") or PartnerGroup.UNASSIGNED
        bo_raw = (brow.get("beneficial_owner") or "").strip()

        # If partner_group is UNASSIGNED but beneficial_owner was entered, resolve via owner mapper
        if pg == PartnerGroup.UNASSIGNED and bo_raw:
            _, disp, resolved_pg, src = _resolve_owner(bo_raw)
            pg = resolved_pg
            bo_norm = normalize_beneficial_owner_key(disp)
            bo_disp = disp
            bo_src = src
        elif bo_raw:
            bo_norm = normalize_beneficial_owner_key(bo_raw)
            explicit = explicit_groups.get(bo_norm)
            bo_disp = explicit.display_name if explicit else bo_raw
            bo_src = "EXPLICIT"
        elif pg == PartnerGroup.SHARED_50_50:
            bo_norm = "__shared_50_50__"
            bo_disp = "50/50 Shared (P&L Lines)"
            bo_src = "EXPLICIT"
        elif pg == PartnerGroup.MESSADOS:
            bo_norm = normalize_beneficial_owner_key("Messados")
            bo_disp = (
                explicit_groups[bo_norm].display_name
                if bo_norm in explicit_groups
                else "Messados"
            )
            bo_src = "EXPLICIT"
        elif pg == PartnerGroup.GEORGITON:
            bo_norm = normalize_beneficial_owner_key("Georgiton")
            bo_disp = (
                explicit_groups[bo_norm].display_name
                if bo_norm in explicit_groups
                else "Georgiton"
            )
            bo_src = "EXPLICIT"
        elif pg == PartnerGroup.PUBLIC:
            bo_norm = normalize_beneficial_owner_key("Public")
            bo_disp = "Public"
            bo_src = "EXPLICIT"
        elif pg == PartnerGroup.OTHER:
            bo_norm = "__other_pnl__"
            bo_disp = "Other (P&L Lines)"
            bo_src = "EXPLICIT"
        else:
            bo_norm = "__unassigned_pnl__"
            bo_disp = "Unassigned P&L Lines"
            bo_src = "UNMAPPED"

        line_meta = {
            "id": brow["id"],
            "account": brow["account"],
            "category": brow["category"],
            "channel_key": channel_key,
            "amount_annual": amt_ann,
            "amount_display": _scale_amount(amt_ann, divisor),
            "partner_group": pg,
            "partner_group_label": _PARTNER_GROUP_LABELS.get(pg, pg),
            "beneficial_owner": bo_raw,
            "suggested_group": infer_partner_group(f"{brow['account']} {brow.get('description', '')}"),
        }
        all_taggable_budget_lines.append(line_meta)
        if pg == PartnerGroup.UNASSIGNED:
            untagged_budget_lines.append(line_meta)

        if bo_norm in bo_buckets and bo_buckets[bo_norm]["partner_group"] != pg:
            bo_norm = f"{bo_norm}::{pg}"
            bo_disp = f"{bo_disp} ({_PARTNER_GROUP_LABELS.get(pg, pg)})"
        b = _get_bo_bucket(bo_norm, bo_disp, pg, bo_src)
        b[bo_field] = _q2(b[bo_field] + amt_ann)
        b["budget_items"].append(line_meta)
        _add_to_partner_dest(channel_key, pg, amt_ann)

    for brow in manual_excess_lines:
        _attribute_budget_line(brow, "excess_lease", "excess_lease_annual")
    for brow in exec_dist_lines:
        _attribute_budget_line(brow, "exec_dist", "exec_dist_annual")
    for brow in add_back_lines:
        _attribute_budget_line(brow, "add_backs", "add_backs_annual")

    # ------------------------------------------------------------------
    # Channel 5: Retained in Business / Excess Free Cash Flow
    # ------------------------------------------------------------------
    retained_annual = _q2(snapshot["summary"]["excess_cash_flow_yearly"])
    if retained_annual > ZERO:
        channel_to_dest["retained"]["RETAINED"] = retained_annual

    # Channel totals (annual)
    ch_excess_total = _q2(sum(channel_to_dest["excess_lease"].values(), ZERO))
    ch_loan_total = _q2(sum(channel_to_dest["loan_over_base"].values(), ZERO))
    ch_exec_total = _q2(sum(channel_to_dest["exec_dist"].values(), ZERO))
    ch_add_back_total = _q2(sum(channel_to_dest["add_backs"].values(), ZERO))
    total_distributed_annual = _q2(
        ch_excess_total + ch_loan_total + ch_exec_total + ch_add_back_total
    )
    current_net_profit_annual = _q2(snapshot["summary"]["current_net_profit"])
    reconciliation_diff_annual = _q2(
        current_net_profit_annual - (total_distributed_annual + retained_annual)
    )

    channels = [
        {
            "key": "excess_lease",
            "label": "Excess Medallion Lease (> Base)",
            "short_label": "Excess Lease",
            "amount_annual": ch_excess_total,
            "amount_display": _scale_amount(ch_excess_total, divisor),
            "color": "#d97706",
            "bg": "#fef3c7",
            "text_color": "#92400e",
            "messados_annual": _q2(channel_to_dest["excess_lease"].get(PartnerGroup.MESSADOS, ZERO)),
            "georgiton_annual": _q2(channel_to_dest["excess_lease"].get(PartnerGroup.GEORGITON, ZERO)),
            "public_annual": _q2(channel_to_dest["excess_lease"].get(PartnerGroup.PUBLIC, ZERO)),
            "other_annual": _q2(channel_to_dest["excess_lease"].get(PartnerGroup.OTHER, ZERO)),
            "unassigned_annual": _q2(channel_to_dest["excess_lease"].get(PartnerGroup.UNASSIGNED, ZERO)),
        },
        {
            "key": "loan_over_base",
            "label": "Medallion Loans (> Base)",
            "short_label": "Med Loans > Base",
            "amount_annual": ch_loan_total,
            "amount_display": _scale_amount(ch_loan_total, divisor),
            "color": "#4f46e5",
            "bg": "#e0e7ff",
            "text_color": "#3730a3",
            "messados_annual": _q2(channel_to_dest["loan_over_base"].get(PartnerGroup.MESSADOS, ZERO)),
            "georgiton_annual": _q2(channel_to_dest["loan_over_base"].get(PartnerGroup.GEORGITON, ZERO)),
            "public_annual": _q2(channel_to_dest["loan_over_base"].get(PartnerGroup.PUBLIC, ZERO)),
            "other_annual": _q2(channel_to_dest["loan_over_base"].get(PartnerGroup.OTHER, ZERO)),
            "unassigned_annual": _q2(channel_to_dest["loan_over_base"].get(PartnerGroup.UNASSIGNED, ZERO)),
        },
        {
            "key": "exec_dist",
            "label": "Executive Distributions",
            "short_label": "Exec Distributions",
            "amount_annual": ch_exec_total,
            "amount_display": _scale_amount(ch_exec_total, divisor),
            "color": "#059669",
            "bg": "#d1fae5",
            "text_color": "#065f46",
            "messados_annual": _q2(channel_to_dest["exec_dist"].get(PartnerGroup.MESSADOS, ZERO)),
            "georgiton_annual": _q2(channel_to_dest["exec_dist"].get(PartnerGroup.GEORGITON, ZERO)),
            "public_annual": _q2(channel_to_dest["exec_dist"].get(PartnerGroup.PUBLIC, ZERO)),
            "other_annual": _q2(channel_to_dest["exec_dist"].get(PartnerGroup.OTHER, ZERO)),
            "unassigned_annual": _q2(channel_to_dest["exec_dist"].get(PartnerGroup.UNASSIGNED, ZERO)),
        },
        {
            "key": "add_backs",
            "label": "Add-Backs (Payroll & Perks)",
            "short_label": "Add-Backs",
            "amount_annual": ch_add_back_total,
            "amount_display": _scale_amount(ch_add_back_total, divisor),
            "color": "#7c3aed",
            "bg": "#ede9fe",
            "text_color": "#5b21b6",
            "messados_annual": _q2(channel_to_dest["add_backs"].get(PartnerGroup.MESSADOS, ZERO)),
            "georgiton_annual": _q2(channel_to_dest["add_backs"].get(PartnerGroup.GEORGITON, ZERO)),
            "public_annual": _q2(channel_to_dest["add_backs"].get(PartnerGroup.PUBLIC, ZERO)),
            "other_annual": _q2(channel_to_dest["add_backs"].get(PartnerGroup.OTHER, ZERO)),
            "unassigned_annual": _q2(channel_to_dest["add_backs"].get(PartnerGroup.UNASSIGNED, ZERO)),
        },
        {
            "key": "retained",
            "label": "Retained Free Cash Flow" if retained_annual >= ZERO else "Over-Distributed Deficit",
            "short_label": "Retained FCF" if retained_annual >= ZERO else "Deficit",
            "amount_annual": retained_annual,
            "amount_display": _scale_amount(retained_annual, divisor),
            "color": "#475569",
            "bg": "#f1f5f9",
            "text_color": "#334155",
            "messados_annual": ZERO,
            "georgiton_annual": ZERO,
            "public_annual": ZERO,
            "other_annual": ZERO,
            "unassigned_annual": ZERO,
        },
    ]

    # Enrich each channel with display values & Messados vs Georgiton channel skew
    for ch in channels:
        ch["messados_display"] = _scale_amount(ch["messados_annual"], divisor)
        ch["georgiton_display"] = _scale_amount(ch["georgiton_annual"], divisor)
        ch["public_display"] = _scale_amount(ch["public_annual"], divisor)
        ch["other_display"] = _scale_amount(ch["other_annual"], divisor)
        ch["unassigned_display"] = _scale_amount(ch["unassigned_annual"], divisor)
        pair_tot = _q2(ch["messados_annual"] + ch["georgiton_annual"])
        ch["partner_pair_annual"] = pair_tot
        ch["partner_pair_display"] = _scale_amount(pair_tot, divisor)
        if pair_tot > ZERO:
            ch["messados_pct"] = _q2((ch["messados_annual"] / pair_tot) * HUNDRED)
            ch["georgiton_pct"] = _q2(HUNDRED - ch["messados_pct"])
        else:
            ch["messados_pct"] = ZERO
            ch["georgiton_pct"] = ZERO
        ch["gap_annual"] = _q2(ch["messados_annual"] - ch["georgiton_annual"])
        ch["gap_display"] = _scale_amount(ch["gap_annual"], divisor)
        ch["pct_of_net_profit"] = (
            _q2((ch["amount_annual"] / current_net_profit_annual) * HUNDRED)
            if current_net_profit_annual > ZERO
            else ZERO
        )

    # ------------------------------------------------------------------
    # Partner Group Totals & 50/50 Parity Calculation
    # ------------------------------------------------------------------
    def _dest_sum(dk: str) -> Decimal:
        return _q2(
            sum(
                (channel_to_dest[ck].get(dk, ZERO) for ck in ("excess_lease", "loan_over_base", "exec_dist", "add_backs")),
                ZERO,
            )
        )

    messados_total_ann = _dest_sum(PartnerGroup.MESSADOS)
    georgiton_total_ann = _dest_sum(PartnerGroup.GEORGITON)
    public_total_ann = _dest_sum(PartnerGroup.PUBLIC)
    other_total_ann = _dest_sum(PartnerGroup.OTHER)
    unassigned_total_ann = _dest_sum(PartnerGroup.UNASSIGNED)

    partner_allocated_ann = _q2(messados_total_ann + georgiton_total_ann)
    target_50_50_ann = _q2(partner_allocated_ann / Decimal("2"))
    messados_var_ann = _q2(messados_total_ann - target_50_50_ann)
    georgiton_var_ann = _q2(georgiton_total_ann - target_50_50_ann)
    gap_m_minus_g_ann = _q2(messados_total_ann - georgiton_total_ann)
    equalization_transfer_ann = abs(messados_var_ann)

    if partner_allocated_ann > ZERO:
        messados_pct = _q2((messados_total_ann / partner_allocated_ann) * HUNDRED)
        georgiton_pct = _q2(HUNDRED - messados_pct)
    else:
        messados_pct = Decimal("50.00")
        georgiton_pct = Decimal("50.00")

    if gap_m_minus_g_ann > Decimal("0.50"):
        leading_group = "Messados"
        trailing_group = "Georgiton"
    elif gap_m_minus_g_ann < Decimal("-0.50"):
        leading_group = "Georgiton"
        trailing_group = "Messados"
    else:
        leading_group = "Even"
        trailing_group = "Even"

    def _build_group_summary(pg_key: str, label: str, total_ann: Decimal, pct_of_pair: Decimal | None, var_ann: Decimal | None) -> dict:
        meds = medallions_by_group.get(pg_key, Decimal("0.0000")).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        base_memo_ann = _q2(base_lease_memo_by_group.get(pg_key, ZERO))
        exc_ann = _q2(channel_to_dest["excess_lease"].get(pg_key, ZERO))
        ln_ann = _q2(channel_to_dest["loan_over_base"].get(pg_key, ZERO))
        ed_ann = _q2(channel_to_dest["exec_dist"].get(pg_key, ZERO))
        ab_ann = _q2(channel_to_dest["add_backs"].get(pg_key, ZERO))
        return {
            "key": pg_key,
            "label": label,
            "medallions": meds,
            "excess_lease_annual": exc_ann,
            "loan_over_base_annual": ln_ann,
            "exec_dist_annual": ed_ann,
            "add_backs_annual": ab_ann,
            "total_annual": total_ann,
            "base_lease_memo_annual": base_memo_ann,
            "excess_lease_display": _scale_amount(exc_ann, divisor),
            "loan_over_base_display": _scale_amount(ln_ann, divisor),
            "exec_dist_display": _scale_amount(ed_ann, divisor),
            "add_backs_display": _scale_amount(ab_ann, divisor),
            "total_display": _scale_amount(total_ann, divisor),
            "base_lease_memo_display": _scale_amount(base_memo_ann, divisor),
            "pct_of_partner_split": pct_of_pair,
            "pct_of_net_profit": (
                _q2((total_ann / current_net_profit_annual) * HUNDRED)
                if current_net_profit_annual > ZERO
                else ZERO
            ),
            "variance_annual": var_ann,
            "variance_display": _scale_amount(var_ann, divisor) if var_ann is not None else None,
            "per_medallion_monthly": (
                _q2((total_ann / TWELVE) / meds) if meds > ZERO else ZERO
            ),
        }

    messados_card = _build_group_summary(
        PartnerGroup.MESSADOS, "Messados", messados_total_ann, messados_pct, messados_var_ann
    )
    georgiton_card = _build_group_summary(
        PartnerGroup.GEORGITON, "Georgiton", georgiton_total_ann, georgiton_pct, georgiton_var_ann
    )
    public_card = _build_group_summary(
        PartnerGroup.PUBLIC, "Public / 3rd Party", public_total_ann, None, None
    )
    other_card = _build_group_summary(
        PartnerGroup.OTHER, "Other", other_total_ann, None, None
    )
    unassigned_card = _build_group_summary(
        PartnerGroup.UNASSIGNED, "Unassigned", unassigned_total_ann, None, None
    )

    # ------------------------------------------------------------------
    # Beneficial Owner Rows & Unmapped Owners List
    # ------------------------------------------------------------------
    beneficial_owner_rows: list[dict] = []
    unmapped_owners: list[dict] = []

    for b in bo_buckets.values():
        tot_ann = _q2(
            b["excess_lease_annual"]
            + b["loan_over_base_annual"]
            + b["exec_dist_annual"]
            + b["add_backs_annual"]
        )
        meds_q2 = b["medallions"].quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        pct_np = (
            _q2((tot_ann / current_net_profit_annual) * HUNDRED)
            if current_net_profit_annual > ZERO
            else ZERO
        )
        pct_pair = (
            _q2((tot_ann / partner_allocated_ann) * HUNDRED)
            if (
                partner_allocated_ann > ZERO
                and b["partner_group"]
                in (PartnerGroup.MESSADOS, PartnerGroup.GEORGITON, PartnerGroup.SHARED_50_50)
            )
            else None
        )
        med_items = sorted(
            b["medallion_items"],
            key=lambda m: (
                -(abs(m["excess_lease_annual"]) + abs(m["loan_over_base_annual"])),
                m["medallion_no"],
            ),
        )
        for mi in med_items:
            mi["excess_lease_display"] = _scale_amount(mi["excess_lease_annual"], divisor)
            mi["loan_over_base_display"] = _scale_amount(mi["loan_over_base_annual"], divisor)
            mi["base_lease_memo_display"] = _scale_amount(mi["base_lease_memo_annual"], divisor)
            mi["total_profit_annual"] = _q2(mi["excess_lease_annual"] + mi["loan_over_base_annual"])
            mi["total_profit_display"] = _scale_amount(mi["total_profit_annual"], divisor)

        row_dict = {
            "norm_key": b["norm_key"],
            "beneficial_owner": b["beneficial_owner"],
            "partner_group": b["partner_group"],
            "partner_group_label": b["partner_group_label"],
            "mapping_source": b["mapping_source"],
            "is_system": b["is_system"],
            "medallions": meds_q2,
            "excess_lease_annual": b["excess_lease_annual"],
            "loan_over_base_annual": b["loan_over_base_annual"],
            "exec_dist_annual": b["exec_dist_annual"],
            "add_backs_annual": b["add_backs_annual"],
            "total_annual": tot_ann,
            "base_lease_memo_annual": b["base_lease_memo_annual"],
            "excess_lease_display": _scale_amount(b["excess_lease_annual"], divisor),
            "loan_over_base_display": _scale_amount(b["loan_over_base_annual"], divisor),
            "exec_dist_display": _scale_amount(b["exec_dist_annual"], divisor),
            "add_backs_display": _scale_amount(b["add_backs_annual"], divisor),
            "total_display": _scale_amount(tot_ann, divisor),
            "base_lease_memo_display": _scale_amount(b["base_lease_memo_annual"], divisor),
            "pct_of_net_profit": pct_np,
            "pct_of_partner_split": pct_pair,
            "medallion_items": med_items,
            "medallion_count": len(med_items),
            "budget_items": b["budget_items"],
            "budget_count": len(b["budget_items"]),
        }
        beneficial_owner_rows.append(row_dict)

        if not b["is_system"] and b["partner_group"] == PartnerGroup.UNASSIGNED:
            unmapped_owners.append(row_dict)

    beneficial_owner_rows.sort(
        key=lambda r: (
            _PARTNER_GROUP_ORDER.get(r["partner_group"], 99),
            -r["total_annual"],
            r["beneficial_owner"].lower(),
        )
    )
    unmapped_owners.sort(key=lambda r: (-abs(r["total_annual"]), r["beneficial_owner"].lower()))
    untagged_budget_lines.sort(key=lambda r: (-abs(r["amount_annual"]), r["account"].lower()))

    sankey = _build_profit_flow_sankey(
        channels=channels,
        channel_to_dest=channel_to_dest,
        net_profit=current_net_profit_annual,
        total_distributed=total_distributed_annual,
        retained_fcf=retained_annual,
        divisor=divisor,
    )

    total_base_lease_memo_ann = _q2(
        sum((r["base_lease_memo_annual"] for r in beneficial_owner_rows), ZERO)
    )

    return {
        "period": period_key,
        "period_label": period_label,
        "divisor": divisor,
        "current_net_profit_annual": current_net_profit_annual,
        "current_net_profit_display": _scale_amount(current_net_profit_annual, divisor),
        "total_distributed_annual": total_distributed_annual,
        "total_distributed_display": _scale_amount(total_distributed_annual, divisor),
        "retained_annual": retained_annual,
        "retained_display": _scale_amount(retained_annual, divisor),
        "is_over_distributed": retained_annual < ZERO,
        "reconciliation_diff_annual": reconciliation_diff_annual,
        "is_reconciled": abs(reconciliation_diff_annual) <= Decimal("0.01"),
        "total_base_lease_memo_annual": total_base_lease_memo_ann,
        "total_base_lease_memo_display": _scale_amount(total_base_lease_memo_ann, divisor),
        "partner_allocated_annual": partner_allocated_ann,
        "partner_allocated_display": _scale_amount(partner_allocated_ann, divisor),
        "target_50_50_annual": target_50_50_ann,
        "target_50_50_display": _scale_amount(target_50_50_ann, divisor),
        "gap_m_minus_g_annual": gap_m_minus_g_ann,
        "gap_m_minus_g_display": _scale_amount(gap_m_minus_g_ann, divisor),
        "gap_abs_display": _scale_amount(abs(gap_m_minus_g_ann), divisor),
        "equalization_transfer_annual": equalization_transfer_ann,
        "equalization_transfer_display": _scale_amount(equalization_transfer_ann, divisor),
        "leading_group": leading_group,
        "trailing_group": trailing_group,
        "messados": messados_card,
        "georgiton": georgiton_card,
        "public": public_card,
        "other": other_card,
        "unassigned": unassigned_card,
        "channels": channels,
        "distributed_channels": [c for c in channels if c["key"] != "retained"],
        "beneficial_owners": beneficial_owner_rows,
        "unmapped_owners": unmapped_owners,
        "untagged_budget_lines": untagged_budget_lines,
        "all_taggable_budget_lines": all_taggable_budget_lines,
        "has_unmapped": bool(unmapped_owners or untagged_budget_lines),
        "over_allocated_medallions": sorted(set(over_allocated_medallions)),
        "missing_ownership_medallions": sorted(set(missing_ownership_medallions)),
        "sankey": sankey,
        "partner_group_choices": list(PartnerGroup.choices),
    }
