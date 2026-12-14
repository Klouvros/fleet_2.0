"""C-Suite Financials calculation & master model aggregation engine."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import DatabaseError

from apps.core.time_utils import eastern_today
from apps.csuite.finance_math import (
    TWO_PLACES,
    datedif_months,
    edate,
    excel_fv_raw,
    excel_pmt,
    excel_pv,
    excel_pv_raw,
)
from apps.csuite.models import (
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
)
from apps.pos_mirror.models import PosMedallion
from apps.tif.services import compute_tif_forecast

ZERO = Decimal("0.00")
TWELVE = Decimal("12")
FIFTY_TWO = Decimal("52")
HUNDRED = Decimal("100")


def _q2(val: Decimal | float | int) -> Decimal:
    if not isinstance(val, Decimal):
        val = Decimal(str(val))
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _load_pos_vin_to_medallion() -> dict[str, str]:
    """Defensively map normalized VIN -> medallion_no from pos_mirror.pos_medallions."""
    mapping: dict[str, str] = {}
    try:
        rows = PosMedallion.objects.exclude(vin__isnull=True).exclude(vin="").values_list(
            "vin", "medallion_no", "status_id", "status"
        )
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
    except DatabaseError:
        pass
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
        current_balance = _q2(loan.manual_balance_override)
    elif loan.term_length > 0 and payments_left > 0:
        current_balance = _q2(
            excel_pv_raw(monthly_rate, payments_left, pmt, note_a_balloon_raw)
        )
    else:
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
        monthly_payment = _q2(loan.manual_payment_override)
    elif loan.term_length > 0 and loan.loan_amount:
        monthly_payment = excel_pmt(monthly_rate, loan.term_length, loan.loan_amount, 0.0)
    else:
        monthly_payment = ZERO

    if loan.term_length > 0 and maturity and today < maturity:
        payments_left = datedif_months(today, maturity) + 1
    else:
        payments_left = 0

    if loan.manual_balance_override is not None:
        current_balance = _q2(loan.manual_balance_override)
    elif payments_left > 0:
        current_balance = excel_pv(monthly_rate, payments_left, monthly_payment, 0.0)
    else:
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
        "rate": rate,
        "rate_pct": _q2(rate * HUNDRED),
        "current_balance": current_balance,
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
        current_balance = _q2(loan.manual_balance_override)
    elif payments_left > 0:
        current_balance = excel_pv(monthly_rate, payments_left, pmt, loan.balloon)
    else:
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
        "has_manual_override": loan.manual_balance_override is not None,
        "maturing_soon": maturing_soon,
    }


def compute_distribution_over_reg(
    *,
    monthly_distribution: Decimal,
    lender: str,
    loan_payment: Decimal,
    base_lease_rate: Decimal,
) -> Decimal:
    """
    Exact workbook Distributions!F2 formula:
    - If lender == "" and monthly_distribution > base_lease: monthly_distribution - base_lease
    - Else if loan_payment == 0: monthly_distribution - base_lease
    - Else: monthly_distribution + loan_payment (loan_payment is negative)
    """
    dist_val = Decimal(monthly_distribution or ZERO)
    pmt_val = Decimal(loan_payment or ZERO)
    base_val = Decimal(base_lease_rate or ZERO)
    clean_lender = (lender or "").strip()

    if clean_lender == "" and dist_val > base_val:
        return _q2(dist_val - base_val)
    if pmt_val == ZERO:
        return _q2(dist_val - base_val)
    return _q2(dist_val + pmt_val)


def _get_live_tif_annual_estimate(year: int) -> Decimal:
    """Defensively read live total_tif_income_estimate from apps/tif/."""
    try:
        forecast = compute_tif_forecast(year=year)
        return _q2(forecast.get("total_tif_income_estimate", ZERO))
    except Exception:
        return ZERO


def compute_csuite_snapshot(as_of: date | None = None) -> dict:
    """
    Master dependency-ordered financial model evaluator for C-Suite Financials Phase 1:
    1. Loans (Medallion, Vehicle, SBA) + Lender summaries
    2. Distributions & Ownership Cap Table + Excess/Base Lease
    3. Growth Financials & 3-Year Car Loan Sizing
    4. Recurring Run-Rate P&L (2-pass for PCT_OF_ACCOUNT)
    5. Executive Summary, Net Profit Margin vs Goal Band & Per-Medallion Health
    """
    today = as_of or eastern_today()
    cfg = CsuiteSettings.get_solo()

    # ------------------------------------------------------------------
    # 1. Loans
    # ------------------------------------------------------------------
    med_loans = list(MedallionLoan.objects.filter(is_active=True))
    med_loan_rows = [compute_medallion_loan_snapshot(l, as_of=today) for l in med_loans]

    vin_to_med = _load_pos_vin_to_medallion()
    veh_loans = list(VehicleLoan.objects.filter(is_active=True))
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

    total_med_loan_balance = _q2(sum((r["current_balance"] for r in med_loan_rows), ZERO))
    total_med_loan_monthly = _q2(sum((r["monthly_payment"] for r in med_loan_rows), ZERO))
    total_veh_loan_balance = _q2(sum((r["current_balance"] for r in veh_loan_rows), ZERO))
    total_veh_loan_monthly = _q2(sum((r["monthly_payment"] for r in veh_loan_rows), ZERO))
    total_sba_loan_balance = _q2(sum((r["current_balance"] for r in sba_loan_rows), ZERO))
    total_sba_loan_monthly = _q2(sum((r["monthly_payment"] for r in sba_loan_rows), ZERO))

    total_debt_balance = _q2(
        total_med_loan_balance + total_veh_loan_balance + total_sba_loan_balance
    )
    total_debt_monthly = _q2(
        total_med_loan_monthly + total_veh_loan_monthly + total_sba_loan_monthly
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
    active_dists = list(MedallionDistribution.objects.filter(is_active=True))
    dist_by_med: dict[str, dict] = {}
    dist_rows: list[dict] = []

    for dist in active_dists:
        loan_info = med_loan_by_medallion.get(dist.medallion_no)
        resolved_lender = dist.lender_override or (loan_info["lender"] if loan_info else "")
        loan_pmt = loan_info["monthly_payment"] if loan_info else ZERO
        over_reg = compute_distribution_over_reg(
            monthly_distribution=dist.monthly_distribution,
            lender=resolved_lender,
            loan_payment=loan_pmt,
            base_lease_rate=base_lease,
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
            "over_reg": over_reg,
            "notes": dist.notes,
        }
        dist_rows.append(row)
        dist_by_med[dist.medallion_no] = row

    current_cars = len(dist_rows)
    total_dist_monthly = _q2(sum((r["monthly_distribution"] for r in dist_rows), ZERO))
    total_over_reg_monthly = _q2(sum((r["over_reg"] for r in dist_rows), ZERO))

    ownership_qs = list(MedallionOwnership.objects.all())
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

    excess_lease_monthly = _q2(-total_over_reg_monthly)
    # Exact workbook formula:
    # -public_monthly + ((-(total_dist - public_monthly + total_med_loan_pmt)) - excess_lease_monthly)
    base_lease_third_party_monthly = _q2(
        -public_monthly
        + (
            -(total_dist_monthly - public_monthly + total_med_loan_monthly)
            - excess_lease_monthly
        )
    )

    # ------------------------------------------------------------------
    # 3. Growth Financials
    # ------------------------------------------------------------------
    growth_rate = Decimal(cfg.target_growth_rate_pct) / HUNDRED
    target_cars = int(Decimal(current_cars) * (Decimal("1") + growth_rate))
    inventory_cars = int(Decimal(current_cars) * Decimal(cfg.inventory_rate))
    cars_running = max(0, current_cars - inventory_cars)

    wav_weight = Decimal(cfg.wav_weight_pct) / HUNDRED
    avg_car_cost = _q2(
        Decimal(cfg.wav_cost) * wav_weight
        + Decimal(cfg.hybrid_cost) * (Decimal("1") - wav_weight)
    )
    ret_years = Decimal(cfg.retirement_years)
    cars_retiring = (
        (Decimal(current_cars) / ret_years).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if ret_years > 0
        else ZERO
    )
    cars_to_grow = max(0, target_cars - current_cars)
    yearly_cost_to_grow = _q2(avg_car_cost * (cars_retiring + Decimal(cars_to_grow)))
    cost_left_to_grow = _q2(avg_car_cost * Decimal(cars_to_grow))
    future_cars_annual = _q2(
        -yearly_cost_to_grow * (Decimal(cfg.future_cars_down_pct) / HUNDRED)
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

    computed_by_account: dict[str, dict] = {}
    deferred_pct_lines: list[RecurringLineItem] = []

    def _eval_base_line(item: RecurringLineItem) -> dict:
        mode = item.calc_mode
        per_car = ZERO
        monthly = ZERO
        annual = ZERO

        if mode == RecurringLineItem.CalcMode.FIXED_MONTHLY:
            monthly = _q2(item.monthly_amount)
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.FIXED_ANNUAL:
            annual = _q2(item.annual_amount)
            monthly = _q2(annual / TWELVE)
        elif mode == RecurringLineItem.CalcMode.FIXED_WEEKLY:
            annual = _q2(Decimal(item.weekly_amount) * FIFTY_TWO)
            monthly = _q2(annual / TWELVE)
        elif mode == RecurringLineItem.CalcMode.PER_CURRENT_CAR:
            per_car = Decimal(item.per_car_amount)
            monthly = _q2(per_car * Decimal(current_cars))
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.PER_RUNNING_CAR:
            per_car = Decimal(item.per_car_amount)
            monthly = _q2(per_car * Decimal(cars_running))
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_LEASE_INCOME:
            per_car = (Decimal(cfg.average_lease_weekly) * FIFTY_TWO) / TWELVE
            monthly = _q2(per_car * Decimal(current_cars))
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_INVENTORY_LOSS:
            per_car = -(Decimal(cfg.average_lease_weekly) * FIFTY_TWO) / TWELVE
            monthly = _q2(per_car * Decimal(inventory_cars))
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_TIF:
            annual = (
                live_tif_annual
                if (cfg.link_live_tif_forecast and live_tif_annual is not None)
                else _q2(item.annual_amount)
            )
            monthly = _q2(annual / TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER:
            lk = (item.linked_lender or "").strip().lower()
            monthly = med_lender_pmt_by_lower.get(lk, ZERO)
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS:
            monthly = total_veh_loan_monthly
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_SBA_LOAN:
            monthly = total_sba_loan_monthly
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE:
            monthly = excess_lease_monthly
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_BASE_LEASE:
            monthly = base_lease_third_party_monthly
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_CC_PROCESSING:
            per_car = (
                Decimal(cfg.cc_per_med_6wk_avg)
                * (FIFTY_TWO / TWELVE)
                * Decimal(cfg.cc_processing_rate)
            )
            monthly = _q2(per_car * Decimal(cars_running))
            annual = _q2(monthly * TWELVE)
        elif mode == RecurringLineItem.CalcMode.LINKED_FUTURE_CARS:
            annual = future_cars_annual
            monthly = _q2(annual / TWELVE)

        display_per_car = (
            _q2(per_car)
            if per_car != ZERO
            else (_q2(monthly / Decimal(current_cars)) if current_cars > 0 else ZERO)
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
            "monthly": monthly,
            "annual": annual,
            "note": item.note,
            "linked_lender": item.linked_lender,
            "reference_account": item.reference_account,
            "percent_factor": item.percent_factor,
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
            raw_ref_per_car = ref["_raw_per_car"]
            if raw_ref_per_car != ZERO:
                per_car = raw_ref_per_car * factor
                monthly = _q2(per_car * Decimal(current_cars))
                annual = _q2(monthly * TWELVE)
                display_per_car = _q2(per_car)
            else:
                monthly = _q2(ref["monthly"] * factor)
                annual = _q2(monthly * TWELVE)
                display_per_car = (
                    _q2(monthly / Decimal(current_cars)) if current_cars > 0 else ZERO
                )
        else:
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
            "monthly": monthly,
            "annual": annual,
            "note": item.note,
            "linked_lender": item.linked_lender,
            "reference_account": item.reference_account,
            "percent_factor": item.percent_factor,
        }

    budget_rows = sorted(
        computed_by_account.values(), key=lambda r: (r["sort_order"], r["account"])
    )

    gross_income_yearly = _q2(sum((r["annual"] for r in budget_rows if r["annual"] > ZERO), ZERO))
    total_expenses_yearly = _q2(sum((r["annual"] for r in budget_rows if r["annual"] < ZERO), ZERO))
    excess_cash_flow_yearly = _q2(gross_income_yearly + total_expenses_yearly)

    category_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in budget_rows:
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
        sum(
            (
                r["annual"]
                for r in budget_rows
                if r["category"] == "Executive Distributions"
            ),
            ZERO,
        )
    )
    excess_lease_annual = _q2(
        sum(
            (
                r["annual"]
                for r in budget_rows
                if r["category"] == "Excess Medallion Lease over Base"
                or r["calc_mode"] == RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE
            ),
            ZERO,
        )
    )
    overhead_annual = _q2(
        sum((r["annual"] for r in budget_rows if r["category"] == "Overhead"), ZERO)
    )

    # ------------------------------------------------------------------
    # 5. Executive Summary & Per-Medallion Health
    # ------------------------------------------------------------------
    exec_payroll_annual = _q2(cfg.exec_payroll_annual)
    current_net_profit = _q2(
        excess_cash_flow_yearly
        - exec_distributions_annual
        - excess_lease_annual
        + exec_payroll_annual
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

    gross_income_per_car = (
        _q2(gross_income_yearly / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    overhead_per_car = (
        _q2(overhead_annual / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    running_costs_yearly = _q2(total_expenses_yearly - overhead_annual)
    running_costs_per_car = (
        _q2(running_costs_yearly / Decimal(current_cars)) if current_cars > 0 else ZERO
    )
    net_income_per_car = (
        _q2(current_net_profit / Decimal(current_cars)) if current_cars > 0 else ZERO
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
            "total_debt_balance": total_debt_balance,
            "total_debt_monthly": total_debt_monthly,
        },
        "distributions": {
            "rows": dist_rows,
            "count": len(dist_rows),
            "total_monthly": total_dist_monthly,
            "total_over_reg_monthly": total_over_reg_monthly,
            "excess_lease_monthly": excess_lease_monthly,
            "base_lease_third_party_monthly": base_lease_third_party_monthly,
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
            "live_tif_annual": live_tif_annual,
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
