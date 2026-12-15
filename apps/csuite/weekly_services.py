"""
C-Suite Financials Phase 2 — Live Weekly P&L, Executive Weekly Report,
Driver Health, and Per-Medallion Weekly P&L calculation engine.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Min, Q, Sum
from django.db.models.functions import Trim, TruncWeek, Upper

from apps.core.cache_utils import CACHE_NS_CSUITE, cached_call
from apps.core.time_utils import eastern_today
from apps.csuite.finance_math import TWO_PLACES
from apps.csuite.models import (
    CsuiteSettings,
    CurbChargeback,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionOwnership,
    RecurringLineItem,
    WeeklyFinancialHistory,
)
from apps.pos_mirror.models import PosReceiptSummary, PosWeeklyFare

ZERO = Decimal("0.00")
ONE = Decimal("1")
TWELVE = Decimal("12")
FIFTY_TWO = Decimal("52")
HUNDRED = Decimal("100")
RATE_Q = Decimal("0.0000000001")
FOUR_PLACES = Decimal("0.0001")


def _q2(val: Decimal | float | int) -> Decimal:
    if not isinstance(val, Decimal):
        val = Decimal(str(val))
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _q4(val: Decimal | float | int) -> Decimal:
    if not isinstance(val, Decimal):
        val = Decimal(str(val))
    return val.quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


def _q10(val: Decimal | float | int) -> Decimal:
    if not isinstance(val, Decimal):
        val = Decimal(str(val))
    return val.quantize(RATE_Q, rounding=ROUND_HALF_UP)


def week_bounds_for_date(d: date) -> tuple[date, date]:
    """Return Monday..Sunday bounds containing `d`."""
    monday = d - timedelta(days=d.weekday())
    return monday, monday + timedelta(days=6)


def _query_receipts_by_week_raw() -> tuple[dict[date, dict], date | None]:
    """Execute the single PostgreSQL GROUP BY TruncWeek query on PosReceiptSummary."""
    buckets: dict[date, dict] = {}
    min_receipt_date: date | None = None
    rows = list(
        PosReceiptSummary.objects.filter(receipt_date__isnull=False)
        .annotate(week_start=TruncWeek("receipt_date"))
        .values("week_start")
        .annotate(
            payment_sum=Sum("payment_amount"),
            cc_card_sum=Sum("cc_card_amount"),
            lease_sum=Sum("medallion_lease_amount"),
            ez_pass_sum=Sum("ez_pass_amount"),
            ticket_sum=Sum("ticket_amount"),
            savings_sum=Sum("savings_amount"),
            meds_paid_out=Count(
                Upper(Trim("medallion_no")),
                distinct=True,
                filter=~Q(medallion_no=""),
            ),
            receipt_count=Count("receipt_id"),
            min_date=Min("receipt_date"),
        )
    )
    for item in rows:
        raw_ws = item["week_start"]
        if raw_ws is None:
            continue
        w_start = raw_ws.date() if hasattr(raw_ws, "date") else raw_ws
        w_end = w_start + timedelta(days=6)
        m_dt = item["min_date"]
        if m_dt is not None and (min_receipt_date is None or m_dt < min_receipt_date):
            min_receipt_date = m_dt
        buckets[w_end] = {
            "week_start": w_start,
            "week_end": w_end,
            "payment_sum": Decimal(item["payment_sum"] or ZERO),
            "cc_card_sum": Decimal(item["cc_card_sum"] or ZERO),
            "lease_sum": Decimal(item["lease_sum"] or ZERO),
            "ez_pass_sum": Decimal(item["ez_pass_sum"] or ZERO),
            "ticket_sum": Decimal(item["ticket_sum"] or ZERO),
            "savings_sum": Decimal(item["savings_sum"] or ZERO),
            "meds_paid_out": int(item["meds_paid_out"] or 0),
            "receipt_count": int(item["receipt_count"] or 0),
        }
    return buckets, min_receipt_date


def _safe_load_receipts_by_week() -> tuple[dict[date, dict], date | None]:
    """
    Aggregate PosReceiptSummary rows into Monday..Sunday weekly buckets keyed by `week_end`
    in 1 single PostgreSQL GROUP BY query (instead of streaming all raw receipt rows into Python),
    plus `min_receipt_date` so partial mid-week cutoff edges never overwrite archived weeks.
    Defensively returns `({}, None)` if pos_mirror.pos_receipt_summaries does not exist yet.
    """
    try:
        if connection.in_atomic_block:
            with transaction.atomic():
                return _query_receipts_by_week_raw()
        return _query_receipts_by_week_raw()
    except DatabaseError:
        return {}, None


def _query_weekly_fares_raw() -> dict[date, Decimal]:
    """Execute the single query loading PosWeeklyFare keyed by `week_end` -> `avg_total_fares`."""
    mapping: dict[date, Decimal] = {}
    fare_rows = list(
        PosWeeklyFare.objects.all().values_list(
            "week_end", "avg_total_fares", "total_amount", "medallions_running"
        )
    )
    for row in fare_rows:
        w_end, avg_f, tot_amt, meds = row
        if w_end is None:
            continue
        if avg_f is not None and Decimal(avg_f) > ZERO:
            mapping[w_end] = Decimal(avg_f)
        elif meds and meds > 0 and tot_amt is not None:
            mapping[w_end] = Decimal(tot_amt) / Decimal(meds)
    return mapping


def _safe_load_weekly_fares() -> dict[date, Decimal]:
    """Load `PosWeeklyFare` keyed by `week_end` -> `avg_total_fares`."""
    try:
        if connection.in_atomic_block:
            with transaction.atomic():
                return _query_weekly_fares_raw()
        return _query_weekly_fares_raw()
    except DatabaseError:
        return {}


def _load_mirror_weekly_data(
    include_receipts: bool,
) -> tuple[dict[date, dict], date | None, dict[date, Decimal]]:
    """
    Load PosReceiptSummary weekly buckets and PosWeeklyFare map using at most 1 savepoint
    when inside a transaction block (0 savepoints in production autocommit), while still
    falling back gracefully if either mirror table does not exist yet.
    """
    if not connection.in_atomic_block:
        receipts, min_dt = _safe_load_receipts_by_week() if include_receipts else ({}, None)
        fares = _safe_load_weekly_fares()
        return receipts, min_dt, fares

    try:
        with transaction.atomic():
            receipts, min_dt = _query_receipts_by_week_raw() if include_receipts else ({}, None)
            fares = _query_weekly_fares_raw()
            return receipts, min_dt, fares
    except DatabaseError:
        receipts, min_dt = _safe_load_receipts_by_week() if include_receipts else ({}, None)
        fares = _safe_load_weekly_fares()
        return receipts, min_dt, fares


def _load_curb_by_date(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[date, dict]:
    """Aggregate CurbSettlementDay rows by `receipt_date` in 1 query, tracking daily processing rates."""
    qs = CurbSettlementDay.objects.all()
    if start_date is not None:
        qs = qs.filter(receipt_date__gte=start_date)
    if end_date is not None:
        qs = qs.filter(receipt_date__lte=end_date)
    by_date: dict[date, dict] = {}
    for row in qs.values(
        "receipt_date",
        "sub_total",
        "processing_fees",
        "deductions",
        "service_fee",
        "disbursement_fee",
        "chargebacks",
        "total",
        "processing_rate",
    ):
        d = row["receipt_date"]
        if d is None:
            continue
        b = by_date.get(d)
        if b is None:
            b = {
                "sub_total": ZERO,
                "processing_fees": ZERO,
                "deductions": ZERO,
                "service_fee": ZERO,
                "disbursement_fee": ZERO,
                "chargebacks": ZERO,
                "total": ZERO,
                "rates": [],
            }
            by_date[d] = b
        for k in (
            "sub_total",
            "processing_fees",
            "deductions",
            "service_fee",
            "disbursement_fee",
            "chargebacks",
            "total",
        ):
            b[k] += Decimal(row[k] or ZERO)
        raw_rate = Decimal(row["processing_rate"] or ZERO)
        if raw_rate != ZERO:
            b["rates"].append(raw_rate)
    return by_date


def _sum_curb_window(curb_by_date: dict[date, dict], start_date: date, end_date: date) -> dict:
    """Sum Curb settlement metrics and collect daily processing rates across inclusive `[start_date, end_date]`."""
    totals: dict = {
        "sub_total": ZERO,
        "processing_fees": ZERO,
        "deductions": ZERO,
        "service_fee": ZERO,
        "disbursement_fee": ZERO,
        "chargebacks": ZERO,
        "total": ZERO,
        "rates": [],
        "day_count": 0,
    }
    cur = start_date
    while cur <= end_date:
        day_row = curb_by_date.get(cur)
        if day_row is not None:
            for k in (
                "sub_total",
                "processing_fees",
                "deductions",
                "service_fee",
                "disbursement_fee",
                "chargebacks",
                "total",
            ):
                totals[k] += day_row[k]
            totals["rates"].extend(day_row["rates"])
            totals["day_count"] += 1
        cur += timedelta(days=1)
    return totals


def _avg_window_rate(win: dict) -> Decimal | None:
    """Average non-zero daily processing_rate values in a Curb window, falling back to fee/subtotal."""
    rates = win.get("rates") or []
    if rates:
        return _q10(sum(rates, ZERO) / Decimal(len(rates)))
    if win["sub_total"] != ZERO:
        return _q10(win["processing_fees"] / win["sub_total"])
    return None


def _extract_run_rate_weekly_lines(snapshot: dict) -> dict:
    """Derive weekly run-rate P&L line components from a Phase 1 snapshot."""
    cfg = snapshot["settings"]
    budget_rows = snapshot["budget"]["rows"]
    cat_totals = snapshot["budget"]["category_totals"]

    other_income_annual = sum(
        (
            r["annual"]
            for r in budget_rows
            if r["category"] == "Medallion Income"
            and r["calc_mode"] != RecurringLineItem.CalcMode.LINKED_LEASE_INCOME
        ),
        ZERO,
    )
    medallion_expenses_annual = cat_totals.get("Medallion Expense", ZERO)
    overhead_annual = cat_totals.get("Overhead", ZERO)
    loans_annual = cat_totals.get("Loans", ZERO)
    self_insurance_annual = sum(
        (
            r["annual"]
            for r in budget_rows
            if (r["category"] or "").strip().lower() in ("self insurance claims", "self insurance")
        ),
        ZERO,
    )
    insider_lease_annual = snapshot["budget"]["excess_lease_annual"]
    exec_distributions_annual = snapshot["budget"]["exec_distributions_annual"]
    curb_category_annual = cat_totals.get("Curb", ZERO)
    exec_payroll_annual = Decimal(cfg.exec_payroll_annual or ZERO)

    return {
        "current_medallions": snapshot["growth"]["current_cars"],
        "other_income_weekly": _q2(other_income_annual / FIFTY_TWO),
        "medallion_expenses_weekly": _q2(medallion_expenses_annual / FIFTY_TWO),
        "overhead_weekly": _q2(overhead_annual / FIFTY_TWO),
        "loans_weekly": _q2(loans_annual / FIFTY_TWO),
        "self_insurance_weekly": _q2(self_insurance_annual / FIFTY_TWO),
        "insider_lease_weekly": _q2(insider_lease_annual / FIFTY_TWO),
        "exec_distributions_weekly": _q2(exec_distributions_annual / FIFTY_TWO),
        "curb_category_weekly": _q2(curb_category_annual / FIFTY_TWO),
        "exec_payroll_weekly": _q2(exec_payroll_annual / FIFTY_TWO),
    }


def _compute_weekly_rows_core(
    *,
    as_of: date,
    cfg: CsuiteSettings,
    run_rate_weekly: dict,
    include_live_only_fallback: bool = True,
) -> list[dict]:
    """
    Core chronological builder for all completed weeks (ARCHIVE + LIVE),
    computing rolling 6-week trailing averages, 25-week average cash flow,
    YTD net cash flow, and 52-week prior fleet count.
    """
    history_by_end = {
        h.week_end: h for h in WeeklyFinancialHistory.objects.all().order_by("week_end")
    }
    receipts_by_week, min_receipt_date, fares_by_week = _load_mirror_weekly_data(
        include_live_only_fallback
    )
    if receipts_by_week:
        live_min_start = min(b["week_start"] for b in receipts_by_week.values()) - timedelta(days=7)
        live_max_end = max(receipts_by_week.keys())
        curb_by_date = _load_curb_by_date(start_date=live_min_start, end_date=live_max_end)
    else:
        curb_by_date = {}

    all_week_ends = sorted(set(history_by_end.keys()) | set(receipts_by_week.keys()))
    if not all_week_ends:
        return []

    rows: list[dict] = []
    by_week_end: dict[date, dict] = {}
    ytd_by_year: dict[int, Decimal] = defaultdict(lambda: ZERO)

    for w_end in all_week_ends:
        w_start = w_end - timedelta(days=6)
        hist = history_by_end.get(w_end)
        rec = receipts_by_week.get(w_end)
        # Never overwrite a complete archived week with a truncated mid-week receipt window
        # (e.g., when --receipt-days 14 starts on a Thursday, leaving the oldest synced week partial).
        is_truncated_edge_week = bool(
            hist is not None
            and hist.meds_paid_out > 0
            and min_receipt_date is not None
            and min_receipt_date > w_start
        )
        has_live_receipts = bool(rec and rec["meds_paid_out"] > 0 and not is_truncated_edge_week)

        if has_live_receipts:
            source = "LIVE"
            meds_paid = rec["meds_paid_out"]
            # V_RECEIPT.PAYMENT is natively negative for payouts to drivers (matching workbook Payments!K)
            reimbursements = _q2(rec["payment_sum"])
            ez_pass = _q2(-rec["ez_pass_sum"])
            tickets = _q2(-rec["ticket_sum"])
            lease_income = _q2(rec["lease_sum"])

            # Exact workbook Weekly row `r` Curb settlement windows anchored to prior week
            # (prev_start = w_start - 7d, prev_end = w_end - 7d):
            prev_start = w_start - timedelta(days=7)
            prev_end = w_end - timedelta(days=7)
            # +2d from prior week -> [w_start - 5d, w_end - 5d] -> curb_net & total_curb
            win_2d = _sum_curb_window(curb_by_date, prev_start + timedelta(days=2), prev_end + timedelta(days=2))
            # +1d from prior week -> [w_start - 6d, w_end - 6d] -> govt_fees_total (deductions)
            win_1d = _sum_curb_window(curb_by_date, prev_start + timedelta(days=1), prev_end + timedelta(days=1))
            # 0d from prior week -> [w_start - 7d, w_end - 7d] -> average processing_rate
            win_0d = _sum_curb_window(curb_by_date, prev_start, prev_end)

            curb_net = _q2(win_2d["total"])
            total_curb = _q2(win_2d["sub_total"])
            govt_fees_total = _q2(win_1d["deductions"])
            govt_fees_per_med = _q4(govt_fees_total / Decimal(meds_paid))

            avg_rate_0d = _avg_window_rate(win_0d)
            avg_rate_2d = _avg_window_rate(win_2d)
            if avg_rate_0d is not None:
                cc_rate = avg_rate_0d
            elif avg_rate_2d is not None:
                cc_rate = avg_rate_2d
            else:
                cc_rate = Decimal(cfg.cc_processing_rate or ZERO)

            other_income = run_rate_weekly["other_income_weekly"]
            medallion_expenses = run_rate_weekly["medallion_expenses_weekly"]
            overhead = run_rate_weekly["overhead_weekly"]
            loans = run_rate_weekly["loans_weekly"]
            self_insurance = run_rate_weekly["self_insurance_weekly"]
            insider_lease = run_rate_weekly["insider_lease_weekly"]
            exec_dist = run_rate_weekly["exec_distributions_weekly"]
            curb_cat_wk = run_rate_weekly["curb_category_weekly"]

            # Actual Lease Charged = (Curb Net + Reimbursements + EZPass + Tickets - Curb Category Weekly) / Meds Paid Out
            # If Curb category weekly is 0 (e.g., synthetic dataset without recurring Curb line),
            # add back actual Curb processing fees from the +2d window cleanly.
            cc_fee_offset = curb_cat_wk if curb_cat_wk != ZERO else win_2d["processing_fees"]
            actual_lease_charged = _q4(
                (curb_net + reimbursements + ez_pass + tickets - cc_fee_offset)
                / Decimal(meds_paid)
            )

            cash_flow = _q2(
                curb_net
                + other_income
                + reimbursements
                + ez_pass
                + tickets
                + medallion_expenses
                + overhead
                + loans
                + self_insurance
                + insider_lease
                + exec_dist
            )

            # Preserve historical current_medallions from WeeklyFinancialHistory when available
            current_medallions = (
                hist.current_medallions
                if (hist is not None and hist.current_medallions > 0)
                else (run_rate_weekly["current_medallions"] or meds_paid)
            )
            # Prior completed week fare lookup (prev_end = w_end - 7 days)
            avg_total_fares = fares_by_week.get(prev_end)
            if avg_total_fares is None:
                avg_total_fares = fares_by_week.get(w_end)
            if avg_total_fares is None and hist is not None and hist.avg_total_fares and hist.avg_total_fares > ZERO:
                avg_total_fares = Decimal(hist.avg_total_fares)
            avg_total_fares = _q4(avg_total_fares or ZERO)
            week_number = w_end.isocalendar()[1]
        elif hist is not None and hist.meds_paid_out > 0:
            source = "ARCHIVE"
            meds_paid = hist.meds_paid_out
            curb_net = _q2(hist.curb_net)
            total_curb = _q2(hist.total_curb)
            other_income = _q2(hist.other_income)
            reimbursements = _q2(hist.reimbursements)
            ez_pass = _q2(hist.ez_pass)
            tickets = _q2(hist.tickets)
            medallion_expenses = _q2(hist.medallion_expenses)
            overhead = _q2(hist.overhead)
            loans = _q2(hist.loans)
            self_insurance = _q2(hist.self_insurance)
            insider_lease = _q2(hist.insider_lease_payments)
            cash_flow = _q2(hist.cash_flow)
            # Infer exec_dist from cash_flow delta or use run_rate_weekly
            subtotal_no_exec = _q2(
                curb_net
                + other_income
                + reimbursements
                + ez_pass
                + tickets
                + medallion_expenses
                + overhead
                + loans
                + self_insurance
                + insider_lease
            )
            inferred_exec = _q2(cash_flow - subtotal_no_exec)
            exec_dist = (
                inferred_exec
                if abs(inferred_exec) > Decimal("1.00")
                else run_rate_weekly["exec_distributions_weekly"]
            )
            actual_lease_charged = _q4(hist.actual_lease_charged)
            cc_rate = _q10(hist.cc_rate)
            current_medallions = hist.current_medallions or meds_paid
            avg_total_fares = _q4(hist.avg_total_fares or ZERO)
            govt_fees_per_med = _q4(hist.govt_fees_per_med or ZERO)
            lease_income = _q2(actual_lease_charged * Decimal(meds_paid))
            week_number = hist.week_number
        else:
            continue

        total_medallion_income = _q2(curb_net + other_income + reimbursements + ez_pass + tickets)
        total_operating_expenses = _q2(medallion_expenses + overhead)
        gross_income = _q2(total_medallion_income + total_operating_expenses)
        total_other = _q2(self_insurance + insider_lease + exec_dist)
        exec_payroll_wk = run_rate_weekly["exec_payroll_weekly"]
        net_profit = _q2(cash_flow - insider_lease - exec_dist + exec_payroll_wk)

        cc_per_med = _q4(total_curb / Decimal(meds_paid)) if meds_paid > 0 else ZERO
        inv_gap = max(0, current_medallions - meds_paid)
        inventory_rate = _q10(Decimal(inv_gap) / Decimal(meds_paid)) if meds_paid > 0 else ZERO
        inventory_rate_of_fleet = (
            _q10(Decimal(inv_gap) / Decimal(current_medallions))
            if current_medallions > 0
            else ZERO
        )

        avg_ez_pass = _q4(ez_pass / Decimal(meds_paid))
        avg_tickets = _q4(tickets / Decimal(meds_paid))
        avg_driver_net_cc = _q4(-reimbursements / Decimal(meds_paid))
        if avg_total_fares > ZERO:
            avg_driver_net_income = _q4(
                avg_total_fares - actual_lease_charged + govt_fees_per_med + avg_ez_pass + avg_tickets
            )
            avg_net_cash = _q4(avg_driver_net_income - avg_driver_net_cc)
        else:
            avg_driver_net_income = ZERO
            avg_net_cash = ZERO

        # YTD cumulative Cash Flow (resets Jan 1 of week_end.year)
        ytd_by_year[w_end.year] = _q2(ytd_by_year[w_end.year] + cash_flow)
        net_cash_flow_ytd = ytd_by_year[w_end.year]

        # 52-week prior medallions lookup (within +/- 4 days)
        target_1yr = w_end - timedelta(days=364)
        meds_1yr_ago = None
        for offset in (0, -1, 1, -2, 2, -3, 3, -4, 4):
            cand = by_week_end.get(target_1yr + timedelta(days=offset))
            if cand is not None:
                meds_1yr_ago = cand["current_medallions"]
                break
        if meds_1yr_ago is None:
            meds_1yr_ago = cfg.medallions_1_year_ago

        row = {
            "week_number": week_number,
            "week_start": w_start,
            "week_end": w_end,
            "year": w_end.year,
            "source": source,
            "curb_net": curb_net,
            "total_curb": total_curb,
            "other_income": other_income,
            "reimbursements": reimbursements,
            "ez_pass": ez_pass,
            "tickets": tickets,
            "total_medallion_income": total_medallion_income,
            "medallion_expenses": medallion_expenses,
            "overhead": overhead,
            "total_operating_expenses": total_operating_expenses,
            "gross_income": gross_income,
            "loans": loans,
            "self_insurance": self_insurance,
            "insider_lease_payments": insider_lease,
            "exec_distributions": exec_dist,
            "total_other": total_other,
            "cash_flow": cash_flow,
            "exec_payroll_weekly": exec_payroll_wk,
            "net_profit": net_profit,
            "meds_paid_out": meds_paid,
            "current_medallions": current_medallions,
            "medallions_1_year_ago": meds_1yr_ago,
            "actual_lease_charged": actual_lease_charged,
            "lease_income": lease_income,
            "cc_per_med": cc_per_med,
            "cc_rate": cc_rate,
            "inventory_rate": inventory_rate,
            "inventory_rate_of_fleet": inventory_rate_of_fleet,
            "avg_ez_pass": avg_ez_pass,
            "avg_tickets": avg_tickets,
            "avg_driver_net_cc": avg_driver_net_cc,
            "avg_driver_net_income": avg_driver_net_income,
            "avg_net_cash": avg_net_cash,
            "avg_total_fares": avg_total_fares,
            "govt_fees_per_med": govt_fees_per_med,
            "net_cash_flow_ytd": net_cash_flow_ytd,
            "is_in_progress": w_end >= as_of,
        }
        rows.append(row)
        by_week_end[w_end] = row

    # Compute rolling windows chronologically:
    # Matches workbook `Weekly!R/S/W/AC` exact inclusive `row-6:row` (7 completed weeks where meds_paid_out > 0)
    # and `Weekly!Q` 25-week cash flow average.
    for idx, r in enumerate(rows):
        if r["is_in_progress"]:
            prior_completed = [x for x in rows[:idx] if not x["is_in_progress"] and x["meds_paid_out"] > 0]
            win_trailing = prior_completed[-7:] if prior_completed else [r]
            win25 = prior_completed[-25:] if prior_completed else [r]
        else:
            win_trailing = [
                x for x in rows[max(0, idx - 6) : idx + 1] if x["meds_paid_out"] > 0 and not x["is_in_progress"]
            ] or [r]
            win25 = [
                x for x in rows[max(0, idx - 24) : idx + 1] if x["meds_paid_out"] > 0 and not x["is_in_progress"]
            ] or [r]
        n_tr = Decimal(len(win_trailing))
        n25 = Decimal(len(win25))
        r["average_lease"] = _q4(sum((x["actual_lease_charged"] for x in win_trailing), ZERO) / n_tr)
        r["avg_cars_running"] = _q2(sum((Decimal(x["meds_paid_out"]) for x in win_trailing), ZERO) / n_tr)
        r["cc_med_avg"] = _q4(sum((x["cc_per_med"] for x in win_trailing), ZERO) / n_tr)
        r["average_inventory"] = _q10(sum((x["inventory_rate"] for x in win_trailing), ZERO) / n_tr)
        r["average_cash_flow"] = _q2(sum((x["cash_flow"] for x in win25), ZERO) / n25)

    return rows


def get_latest_live_weekly_baselines(as_of: date | None = None) -> dict | None:
    """
    Compute the latest completed week's 6-week trailing baselines for CsuiteSettings
    without circular recursion into `compute_csuite_snapshot()`.
    Returns `None` if neither WeeklyFinancialHistory nor PosReceiptSummary has completed data.
    """
    today = as_of or eastern_today()
    # Wrap result in a dict so None results are also cleanly cached without repeated DB queries
    wrapped = cached_call(
        CACHE_NS_CSUITE,
        f"live_baselines:{today.isoformat()}",
        lambda: {"value": _compute_latest_live_weekly_baselines_uncached(today)},
        timeout=600,
    )
    return wrapped["value"]


def _compute_latest_live_weekly_baselines_uncached(today: date) -> dict | None:
    from apps.csuite.services import compute_csuite_snapshot

    has_history = WeeklyFinancialHistory.objects.exists()
    has_receipts = False
    try:
        with transaction.atomic():
            has_receipts = PosReceiptSummary.objects.exists()
    except DatabaseError:
        has_receipts = False

    if not has_history and not has_receipts:
        return None

    base_snapshot = compute_csuite_snapshot(as_of=today, use_live_baselines=False)
    cfg = base_snapshot["settings"]
    run_rate_wk = _extract_run_rate_weekly_lines(base_snapshot)
    rows = _compute_weekly_rows_core(as_of=today, cfg=cfg, run_rate_weekly=run_rate_wk)
    completed = [r for r in rows if not r["is_in_progress"]] or rows
    if not completed:
        return None

    latest = completed[-1]
    if latest["average_lease"] <= Decimal("100") or latest["cc_med_avg"] <= ZERO:
        return None
    return {
        "week_number": latest["week_number"],
        "week_end": latest["week_end"],
        "source": latest["source"],
        "average_lease_weekly": latest["average_lease"],
        "inventory_rate": latest["average_inventory"],
        "cc_per_med_6wk_avg": latest["cc_med_avg"],
        "cc_processing_rate": latest["cc_rate"],
        "medallions_1_year_ago": latest["medallions_1_year_ago"],
    }


def build_weekly_series(
    *,
    year: int | None = None,
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Build the complete weekly P&L series (ARCHIVE + LIVE) plus year selector metadata.
    Version-cached for 600s in namespace `csuite`.
    """
    from apps.csuite.services import compute_csuite_snapshot

    today = as_of or eastern_today()

    def _compute_all_rows() -> list[dict]:
        snap = snapshot or compute_csuite_snapshot(as_of=today)
        cfg = snap["settings"]
        run_rate_wk = _extract_run_rate_weekly_lines(snap)
        return _compute_weekly_rows_core(as_of=today, cfg=cfg, run_rate_weekly=run_rate_wk)

    all_rows = cached_call(
        CACHE_NS_CSUITE,
        f"weekly_rows:{today.isoformat()}",
        _compute_all_rows,
        timeout=600,
    )

    available_years = sorted({r["year"] for r in all_rows}, reverse=True)
    selected_year = year if (year in available_years) else (available_years[0] if available_years else today.year)
    filtered_rows = [r for r in all_rows if r["year"] == selected_year] if year else all_rows

    completed = [r for r in all_rows if not r["is_in_progress"]] or all_rows
    latest = completed[-1] if completed else None

    return {
        "all_rows": all_rows,
        "rows_desc": list(reversed(filtered_rows)),
        "available_years": available_years,
        "selected_year": selected_year if year else None,
        "latest": latest,
        "live_week_count": sum(1 for r in all_rows if r["source"] == "LIVE"),
        "archive_week_count": sum(1 for r in all_rows if r["source"] == "ARCHIVE"),
    }


def _select_week(all_rows: list[dict], week_end: date | None) -> dict | None:
    if not all_rows:
        return None
    if week_end is not None:
        for r in all_rows:
            if r["week_end"] == week_end:
                return r
    completed = [r for r in all_rows if not r["is_in_progress"]] or all_rows
    return completed[-1]


def build_weekly_report_context(
    *,
    week_end: date | None = None,
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Build the Executive Weekly Report (`WeeklyInfo2` replacement) for a chosen week.
    """
    from apps.csuite.services import compute_csuite_snapshot

    today = as_of or eastern_today()
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    series = build_weekly_series(as_of=today, snapshot=snap)
    all_rows = series["all_rows"]
    week = _select_week(all_rows, week_end)

    available_weeks = [
        {
            "week_end": r["week_end"],
            "week_start": r["week_start"],
            "week_number": r["week_number"],
            "year": r["year"],
            "source": r["source"],
            "is_in_progress": r["is_in_progress"],
        }
        for r in reversed(all_rows)
    ]

    if week is None:
        return {
            "has_data": False,
            "week": None,
            "available_weeks": available_weeks,
        }

    meds = Decimal(week["meds_paid_out"]) if week["meds_paid_out"] > 0 else ONE
    total_med_inc = week["total_medallion_income"]
    gross_cc_and_other = _q2(week["curb_net"] + week["other_income"])

    def _pnl_row(label: str, total: Decimal, *, denom: Decimal | None = None, is_subtotal: bool = False, is_highlight: bool = False) -> dict:
        per_med = _q2(total / meds)
        base = denom if denom is not None else total_med_inc
        pct = _q2((total / base) * HUNDRED) if base and base != ZERO else ZERO
        return {
            "label": label,
            "total": _q2(total),
            "per_med": per_med,
            "pct": pct,
            "is_subtotal": is_subtotal,
            "is_highlight": is_highlight,
        }

    income_rows = [
        _pnl_row("Credit Card Income", week["curb_net"], denom=gross_cc_and_other),
        _pnl_row("Other Income", week["other_income"], denom=gross_cc_and_other),
        _pnl_row("Driver Reimbursements", week["reimbursements"], denom=gross_cc_and_other),
        _pnl_row("EZ-Pass", week["ez_pass"], denom=gross_cc_and_other),
        _pnl_row("Tickets", week["tickets"], denom=gross_cc_and_other),
        _pnl_row("Total Medallion Income", total_med_inc, denom=gross_cc_and_other, is_subtotal=True),
    ]

    expense_rows = [
        _pnl_row("Medallion Expenses", week["medallion_expenses"]),
        _pnl_row("Overhead", week["overhead"]),
        _pnl_row("Total Expenses", week["total_operating_expenses"], is_subtotal=True),
        _pnl_row("Gross Income", week["gross_income"], is_subtotal=True, is_highlight=True),
    ]

    # Dynamic Loans Breakdown matching WeeklyInfo2 (Medallion lenders + SBA + Car Loans)
    loan_rows = []
    lender_weekly_total = ZERO
    for lsum in snap["loans"]["medallion_lender_summaries"]:
        wk_pmt = _q2((lsum["monthly_payment"] * TWELVE) / FIFTY_TWO)
        lender_weekly_total = _q2(lender_weekly_total + wk_pmt)
        loan_rows.append(_pnl_row(lsum["lender"], wk_pmt))
    sba_wk = _q2((snap["loans"]["total_sba_monthly"] * TWELVE) / FIFTY_TWO)
    car_wk = _q2((snap["loans"]["total_vehicle_monthly"] * TWELVE) / FIFTY_TWO)
    loan_rows.append(_pnl_row("SBA", sba_wk))
    loan_rows.append(_pnl_row("Car Loans", car_wk))
    loans_breakdown_total = _q2(lender_weekly_total + sba_wk + car_wk)
    # Use the week's recorded loans total for archive weeks so FCF reconciles cleanly
    loans_display_total = week["loans"] if week["source"] == "ARCHIVE" else loans_breakdown_total
    loan_rows.append(_pnl_row("Total Loans", loans_display_total, is_subtotal=True))

    other_rows = [
        _pnl_row("Self Insurance Claims", week["self_insurance"]),
        _pnl_row("Insider Lease Payments", week["insider_lease_payments"]),
        _pnl_row("Executive Distributions", week["exec_distributions"]),
        _pnl_row("Total Other", week["total_other"], is_subtotal=True),
        _pnl_row("Free Cash Flow", week["cash_flow"], is_subtotal=True, is_highlight=True),
    ]

    net_profit_rows = [
        _pnl_row("Insider Lease Payments", _q2(-week["insider_lease_payments"])),
        _pnl_row("Executive Payroll", week["exec_payroll_weekly"]),
        _pnl_row("Free Cash Flow", week["cash_flow"]),
        _pnl_row("Executive Distributions", _q2(-week["exec_distributions"])),
        _pnl_row("Total Net Profit", week["net_profit"], is_subtotal=True, is_highlight=True),
    ]

    # Comparative Performance (This Week vs 6-Week Avg)
    cur_meds = week["current_medallions"] or snap["growth"]["current_cars"]
    this_wk_running = min(week["meds_paid_out"], cur_meds) if cur_meds > 0 else week["meds_paid_out"]
    this_wk_inv_pct = _q2(week["inventory_rate_of_fleet"] * HUNDRED)
    avg6_inv_pct = _q2(week["average_inventory"] * HUNDRED)
    comparative = {
        "running_avg6": week["avg_cars_running"],
        "running_this_week": Decimal(this_wk_running),
        "running_diff": _q2(Decimal(this_wk_running) - week["avg_cars_running"]),
        "inv_avg6_pct": avg6_inv_pct,
        "inv_this_week_pct": this_wk_inv_pct,
        # Positive = lower inventory than 6-week avg (better)
        "inv_diff_pct": _q2(avg6_inv_pct - this_wk_inv_pct),
        "lease_avg6": _q2(week["average_lease"]),
        "lease_this_week": _q2(week["actual_lease_charged"]),
        "lease_diff": _q2(week["actual_lease_charged"] - week["average_lease"]),
    }

    # Growth Trajectory vs Target
    meds_1yr = week["medallions_1_year_ago"] or snap["settings"].medallions_1_year_ago
    growth_traj_pct = (
        _q2(((Decimal(cur_meds) - Decimal(meds_1yr)) / Decimal(meds_1yr)) * HUNDRED)
        if meds_1yr > 0
        else ZERO
    )
    cars_trajectory = int(Decimal(cur_meds) * (ONE + (growth_traj_pct / HUNDRED)))
    growth_panel = {
        "medallions_1_year_ago": meds_1yr,
        "current_medallions": cur_meds,
        "target_growth_pct": snap["settings"].target_growth_rate_pct,
        "trajectory_growth_pct": growth_traj_pct,
        "cars_target": snap["growth"]["target_cars"],
        "cars_trajectory": cars_trajectory,
    }

    # Forward-Looking FCF & Net Profit (Week / Month / Year)
    fcf_yr = snap["summary"]["excess_cash_flow_yearly"]
    np_yr = snap["summary"]["current_net_profit"]
    gross_yr = snap["summary"]["gross_income_yearly"]
    forward = {
        "fcf_week": _q2(fcf_yr / FIFTY_TWO),
        "fcf_month": _q2(fcf_yr / TWELVE),
        "fcf_year": fcf_yr,
        "fcf_pct": _q2((fcf_yr / gross_yr) * HUNDRED) if gross_yr > ZERO else ZERO,
        "np_week": _q2(np_yr / FIFTY_TWO),
        "np_month": _q2(np_yr / TWELVE),
        "np_year": np_yr,
        "np_pct": _q2((np_yr / gross_yr) * HUNDRED) if gross_yr > ZERO else ZERO,
    }

    return {
        "has_data": True,
        "week": week,
        "available_weeks": available_weeks,
        "income_rows": income_rows,
        "expense_rows": expense_rows,
        "loan_rows": loan_rows,
        "other_rows": other_rows,
        "net_profit_rows": net_profit_rows,
        "comparative": comparative,
        "growth_panel": growth_panel,
        "forward": forward,
        "cc_rate_pct": _q2(week["cc_rate"] * HUNDRED),
    }


def build_driver_health_context(
    *,
    week_end: date | None = None,
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Build the Driver Financial Health waterfall (`DriverWeeklyInfo` replacement)
    plus a 6-week trailing trend table.
    """
    from apps.csuite.services import compute_csuite_snapshot

    today = as_of or eastern_today()
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    series = build_weekly_series(as_of=today, snapshot=snap)
    all_rows = series["all_rows"]
    week = _select_week(all_rows, week_end)

    available_weeks = [
        {
            "week_end": r["week_end"],
            "week_start": r["week_start"],
            "week_number": r["week_number"],
            "year": r["year"],
            "source": r["source"],
            "is_in_progress": r["is_in_progress"],
        }
        for r in reversed(all_rows)
    ]

    if week is None:
        return {
            "has_data": False,
            "week": None,
            "available_weeks": available_weeks,
            "waterfall": [],
            "trend_rows": [],
        }

    def _compute_driver_metrics(w: dict) -> dict:
        cc = _q2(w["cc_per_med"])
        cash = _q2(w["avg_net_cash"])
        total_fares = _q2(cc + cash)
        lease_cost = _q2(-w["actual_lease_charged"])
        govt_fees = _q2(w["govt_fees_per_med"])
        ez_pass = _q2(w["avg_ez_pass"])
        tickets = _q2(w["avg_tickets"])
        driver_net = _q2(total_fares + lease_cost + govt_fees + ez_pass + tickets)
        denom = total_fares if total_fares != ZERO else ONE
        return {
            "week_end": w["week_end"],
            "week_number": w["week_number"],
            "source": w["source"],
            "meds_paid_out": w["meds_paid_out"],
            "credit_cards": cc,
            "credit_cards_pct": _q2((cc / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "cash": cash,
            "cash_pct": _q2((cash / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "total_fares": total_fares,
            "lease_cost": lease_cost,
            "lease_cost_pct": _q2((lease_cost / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "govt_fees": govt_fees,
            "govt_fees_pct": _q2((govt_fees / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "ez_pass": ez_pass,
            "ez_pass_pct": _q2((ez_pass / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "tickets": tickets,
            "tickets_pct": _q2((tickets / denom) * HUNDRED) if total_fares != ZERO else ZERO,
            "driver_net": driver_net,
            "driver_net_pct": _q2((driver_net / denom) * HUNDRED) if total_fares != ZERO else ZERO,
        }

    m = _compute_driver_metrics(week)
    waterfall = [
        {"label": "Credit Cards", "amount": m["credit_cards"], "pct": m["credit_cards_pct"], "kind": "income"},
        {"label": "Cash (Estimated Net Cash)", "amount": m["cash"], "pct": m["cash_pct"], "kind": "income"},
        {"label": "Total Fares", "amount": m["total_fares"], "pct": Decimal("100.00") if m["total_fares"] else ZERO, "kind": "subtotal"},
        {"label": "Lease Cost", "amount": m["lease_cost"], "pct": m["lease_cost_pct"], "kind": "deduction"},
        {"label": "Government Fees (MTA / Improvement / Congestion)", "amount": m["govt_fees"], "pct": m["govt_fees_pct"], "kind": "deduction"},
        {"label": "EZ-Pass", "amount": m["ez_pass"], "pct": m["ez_pass_pct"], "kind": "deduction"},
        {"label": "Tickets", "amount": m["tickets"], "pct": m["tickets_pct"], "kind": "deduction"},
        {"label": "Average Driver Net Take-Home", "amount": m["driver_net"], "pct": m["driver_net_pct"], "kind": "net"},
    ]

    # Build 6-week trailing trend ending at selected week
    sel_idx = next((i for i, r in enumerate(all_rows) if r["week_end"] == week["week_end"]), len(all_rows) - 1)
    trend_slice = all_rows[max(0, sel_idx - 5) : sel_idx + 1]
    trend_rows = [_compute_driver_metrics(w) for w in reversed(trend_slice)]

    return {
        "has_data": True,
        "week": week,
        "metrics": m,
        "waterfall": waterfall,
        "trend_rows": trend_rows,
        "available_weeks": available_weeks,
    }


def compute_per_medallion_weekly_pnl(
    *,
    week_end: date | None = None,
    filter_mode: str = "all",
    lender: str = "",
    query: str = "",
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Live Per-Medallion Weekly P&L (`Pivot Table 77` replacement) built from
    `PosReceiptSummary` joined with `VehicleLoan`, `MedallionDistribution`,
    `MedallionOwnership`, and weekly CC processing rate.
    """
    from apps.csuite.services import compute_csuite_snapshot

    today = as_of or eastern_today()
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    cfg = snap["settings"]

    # Determine available weeks that have PosReceiptSummary data
    receipt_week_ends: list[date] = []
    try:
        with transaction.atomic():
            distinct_dates = list(
                PosReceiptSummary.objects.values_list("receipt_date", flat=True).distinct()
            )
        receipt_week_ends = sorted({week_bounds_for_date(d)[1] for d in distinct_dates if d}, reverse=True)
    except DatabaseError:
        receipt_week_ends = []

    if week_end is None:
        if receipt_week_ends:
            # Prefer latest completed week (week_end < today) if present, else latest available
            completed_ends = [we for we in receipt_week_ends if we < today]
            week_end = completed_ends[0] if completed_ends else receipt_week_ends[0]
        else:
            _, cur_end = week_bounds_for_date(today)
            week_end = cur_end - timedelta(days=7)

    week_start = week_end - timedelta(days=6)

    # Resolve CC rate for that week anchored to prior week [week_start - 7d .. week_end - 7d]
    prev_start = week_start - timedelta(days=7)
    prev_end = week_end - timedelta(days=7)
    curb_by_date = _load_curb_by_date(
        start_date=prev_start,
        end_date=prev_end + timedelta(days=2),
    )
    win_0d = _sum_curb_window(curb_by_date, prev_start, prev_end)
    win_2d = _sum_curb_window(curb_by_date, prev_start + timedelta(days=2), prev_end + timedelta(days=2))
    avg_rate_0d = _avg_window_rate(win_0d)
    avg_rate_2d = _avg_window_rate(win_2d)
    if avg_rate_0d is not None:
        cc_rate = avg_rate_0d
    elif avg_rate_2d is not None:
        cc_rate = avg_rate_2d
    else:
        cc_rate = Decimal(cfg.cc_processing_rate or ZERO)

    # Car loan weekly payment per medallion
    car_pmt_by_med: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for vrow in snap["loans"]["vehicle_rows"]:
        med = (vrow["medallion_no"] or "").strip().upper()
        if med and med != "UNASSIGNED":
            car_pmt_by_med[med] = _q2(
                car_pmt_by_med[med] + (Decimal(vrow["monthly_payment"]) * TWELVE) / FIFTY_TWO
            )

    # Distribution (medallion lease) & lender per medallion
    dist_by_med: dict[str, dict] = {
        r["medallion_no"]: r for r in snap["distributions"]["rows"]
    }

    # Owners lookup per medallion
    owners_by_med: dict[str, list[str]] = defaultdict(list)
    for own in MedallionOwnership.objects.all().values_list("medallion_no", "owner"):
        m_no = (own[0] or "").strip().upper()
        o_name = (own[1] or "").strip()
        if m_no and o_name and o_name not in owners_by_med[m_no]:
            owners_by_med[m_no].append(o_name)

    # Aggregate PosReceiptSummary for the selected week
    receipt_agg: dict[str, dict] = {}
    try:
        with transaction.atomic():
            qs = list(
                PosReceiptSummary.objects.filter(
                    receipt_date__gte=week_start,
                    receipt_date__lte=week_end,
                )
                .exclude(medallion_no="")
                .values("medallion_no")
                .annotate(
                    cc_card_amount=Sum("cc_card_amount"),
                    payment_amount=Sum("payment_amount"),
                    ez_pass_amount=Sum("ez_pass_amount"),
                    ticket_amount=Sum("ticket_amount"),
                    savings_amount=Sum("savings_amount"),
                    medallion_lease_collected=Sum("medallion_lease_amount"),
                    receipt_count=Count("receipt_id"),
                )
            )
        for item in qs:
            m_no = (item["medallion_no"] or "").strip().upper()
            if not m_no:
                continue
            receipt_agg[m_no] = {
                "cc_card_amount": _q2(item["cc_card_amount"] or ZERO),
                "payment_amount": _q2(item["payment_amount"] or ZERO),
                "ez_pass_amount": _q2(item["ez_pass_amount"] or ZERO),
                "ticket_amount": _q2(item["ticket_amount"] or ZERO),
                "savings_amount": _q2(item["savings_amount"] or ZERO),
                "receipt_count": item["receipt_count"] or 0,
            }
    except DatabaseError:
        receipt_agg = {}

    # Universe of medallions: union of receipts in week + active distributions
    all_meds = sorted(set(receipt_agg.keys()) | set(dist_by_med.keys()))
    all_rows: list[dict] = []
    lenders_set: set[str] = set()

    for med in all_meds:
        rec = receipt_agg.get(med)
        dist = dist_by_med.get(med)
        has_receipts = rec is not None and rec["receipt_count"] > 0

        cc_amt = rec["cc_card_amount"] if rec else ZERO
        pmt_amt = rec["payment_amount"] if rec else ZERO
        ez_amt = rec["ez_pass_amount"] if rec else ZERO
        tix_amt = rec["ticket_amount"] if rec else ZERO
        sav_amt = rec["savings_amount"] if rec else ZERO
        rec_cnt = rec["receipt_count"] if rec else 0

        cc_processing = _q2(cc_amt * cc_rate)
        car_payment = car_pmt_by_med.get(med, ZERO)
        medallion_lease = (
            _q2(-(Decimal(dist["monthly_distribution"]) * TWELVE) / FIFTY_TWO)
            if dist is not None
            else ZERO
        )
        # V_RECEIPT.PAYMENT is natively negative for payouts to drivers, so add `pmt_amt`
        # and subtract EZ-Pass, Tickets, and Savings deductions cleanly.
        grand_total = _q2(
            cc_amt + pmt_amt - ez_amt - tix_amt - sav_amt + cc_processing + car_payment + medallion_lease
        )

        med_lender = (dist["lender"] if dist else "") or ""
        if med_lender:
            lenders_set.add(med_lender)
        owners_str = ", ".join(owners_by_med.get(med, []))

        all_rows.append(
            {
                "medallion_no": med,
                "lender": med_lender,
                "owners": owners_str,
                "has_receipts": has_receipts,
                "receipt_count": rec_cnt,
                "cc_card_amount": cc_amt,
                "payment_amount": pmt_amt,
                "ez_pass_amount": ez_amt,
                "ticket_amount": tix_amt,
                "savings_amount": sav_amt,
                "cc_processing": cc_processing,
                "car_payment": car_payment,
                "medallion_lease": medallion_lease,
                "grand_total": grand_total,
            }
        )

    # Summary counts before user filters
    summary_counts = {
        "total_medallions": len(all_rows),
        "with_receipts": sum(1 for r in all_rows if r["has_receipts"]),
        "no_receipts": sum(1 for r in all_rows if not r["has_receipts"]),
        "negative_count": sum(1 for r in all_rows if r["has_receipts"] and r["grand_total"] < ZERO),
    }

    # Apply filters
    mode = (filter_mode or "all").strip().lower()
    filtered = all_rows
    if mode == "negative":
        filtered = [r for r in filtered if r["has_receipts"] and r["grand_total"] < ZERO]
        filtered.sort(key=lambda r: r["grand_total"])
    elif mode == "top":
        filtered = [r for r in filtered if r["has_receipts"]]
        filtered.sort(key=lambda r: -r["grand_total"])
    elif mode == "no_receipts":
        filtered = [r for r in filtered if not r["has_receipts"]]
    else:
        # Default "all": show medallions with receipts first or sorted by medallion
        filtered = [r for r in filtered if r["has_receipts"]] if receipt_agg else filtered

    lender_clean = (lender or "").strip()
    if lender_clean:
        filtered = [r for r in filtered if r["lender"] == lender_clean]

    q_lower = (query or "").strip().lower()
    if q_lower:
        filtered = [
            r
            for r in filtered
            if q_lower in r["medallion_no"].lower()
            or q_lower in r["lender"].lower()
            or q_lower in r["owners"].lower()
        ]

    totals = {
        "cc_card_amount": _q2(sum((r["cc_card_amount"] for r in filtered), ZERO)),
        "payment_amount": _q2(sum((r["payment_amount"] for r in filtered), ZERO)),
        "ez_pass_amount": _q2(sum((r["ez_pass_amount"] for r in filtered), ZERO)),
        "ticket_amount": _q2(sum((r["ticket_amount"] for r in filtered), ZERO)),
        "savings_amount": _q2(sum((r["savings_amount"] for r in filtered), ZERO)),
        "cc_processing": _q2(sum((r["cc_processing"] for r in filtered), ZERO)),
        "car_payment": _q2(sum((r["car_payment"] for r in filtered), ZERO)),
        "medallion_lease": _q2(sum((r["medallion_lease"] for r in filtered), ZERO)),
        "grand_total": _q2(sum((r["grand_total"] for r in filtered), ZERO)),
    }

    return {
        "week_start": week_start,
        "week_end": week_end,
        "week_number": week_end.isocalendar()[1],
        "available_weeks": [
            {"week_start": we - timedelta(days=6), "week_end": we, "week_number": we.isocalendar()[1]}
            for we in receipt_week_ends
        ],
        "has_receipt_data": bool(receipt_agg),
        "cc_rate": cc_rate,
        "cc_rate_pct": _q2(cc_rate * HUNDRED),
        "rows": filtered,
        "totals": totals,
        "summary_counts": summary_counts,
        "lenders": sorted(lenders_set),
        "filter_mode": mode,
        "lender_filter": lender_clean,
    }


def get_curb_settlements_and_chargebacks(*, limit: int = 120) -> dict:
    """Load recent daily Curb settlements and chargeback alerts for the Weekly P&L tab."""
    settlements = list(CurbSettlementDay.objects.all().order_by("-receipt_date")[:limit])
    chargebacks = list(CurbChargeback.objects.all().order_by("-chargeback_date")[:limit])
    latest_api_sync = (
        CurbSettlementDay.objects.filter(source=CurbSettlementDay.Source.CURB_API)
        .order_by("-synced_at")
        .values_list("synced_at", flat=True)
        .first()
    )
    return {
        "settlements": settlements,
        "chargebacks": chargebacks,
        "settlement_count": CurbSettlementDay.objects.count(),
        "chargeback_count": CurbChargeback.objects.count(),
        "latest_api_sync": latest_api_sync,
    }
