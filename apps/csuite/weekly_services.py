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
from django.utils import timezone

from apps.core.cache_utils import CACHE_NS_CSUITE, cached_call, invalidate_csuite_cache
from apps.core.models import AuditLog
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
    WeeklyMedallionPnlSnapshot,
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


def _reconcile_weekly_breakdown(
    items: list[dict], amount_key: str, target_total: Decimal
) -> list[dict]:
    """Adjust the largest line item by any +/-$0.01 rounding delta so lines sum to target_total."""
    if not items:
        return items
    current_sum = _q2(sum((it[amount_key] for it in items), ZERO))
    delta = _q2(target_total - current_sum)
    if delta != ZERO:
        largest = max(items, key=lambda it: abs(it[amount_key]))
        largest[amount_key] = _q2(largest[amount_key] + delta)
    return items


def _extract_run_rate_weekly_lines(snapshot: dict) -> dict:
    """Derive weekly run-rate P&L line components from a Phase 1 snapshot."""
    from apps.csuite.services import classify_budget_bucket

    budget_rows = snapshot["budget"]["rows"]

    def _bucket(r: dict) -> str:
        return r.get("bucket") or classify_budget_bucket(
            r.get("category", ""), r.get("calc_mode", ""), r.get("account", "")
        )

    other_income_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "other_income"),
        ZERO,
    )
    medallion_expenses_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "medallion_expense"),
        ZERO,
    )
    overhead_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "overhead"),
        ZERO,
    )
    operating_loans_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "operating_loans"),
        ZERO,
    )
    operating_loans_weekly = _q2(operating_loans_annual / FIFTY_TWO)
    operating_loans_breakdown = _reconcile_weekly_breakdown(
        [
            {
                "label": r["account"],
                "weekly_payment": _q2(r["annual"] / FIFTY_TWO),
                "loan_group": "operating",
            }
            for r in budget_rows
            if _bucket(r) == "operating_loans"
        ],
        "weekly_payment",
        operating_loans_weekly,
    )
    medallion_loans_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "medallion_loans"),
        ZERO,
    )
    medallion_loans_weekly = _q2(medallion_loans_annual / FIFTY_TWO)
    medallion_loans_breakdown = _reconcile_weekly_breakdown(
        [
            {
                "label": r["account"],
                "weekly_payment": _q2(r["annual"] / FIFTY_TWO),
                "loan_group": "medallion",
            }
            for r in budget_rows
            if _bucket(r) == "medallion_loans"
        ],
        "weekly_payment",
        medallion_loans_weekly,
    )
    loans_weekly = _q2(operating_loans_weekly + medallion_loans_weekly)
    loans_breakdown = operating_loans_breakdown + medallion_loans_breakdown
    medallion_loan_over_base_weekly = _q2(
        snapshot["budget"].get("medallion_loan_over_base_annual", ZERO) / FIFTY_TWO
    )
    self_insurance_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "self_insurance"),
        ZERO,
    )
    insider_lease_annual = snapshot["budget"]["excess_lease_annual"]
    exec_distributions_annual = snapshot["budget"]["exec_distributions_annual"]
    curb_category_annual = sum(
        (r["annual"] for r in budget_rows if _bucket(r) == "curb"),
        ZERO,
    )
    add_backs_annual = snapshot["budget"]["add_backs_annual"]
    add_backs_weekly = _q2(add_backs_annual / FIFTY_TWO)
    add_backs_breakdown = _reconcile_weekly_breakdown(
        [
            {"account": r["account"], "weekly_amount": _q2(r["annual"] / FIFTY_TWO)}
            for r in snapshot["budget"]["add_back_rows"]
        ],
        "weekly_amount",
        add_backs_weekly,
    )

    return {
        "current_medallions": snapshot["growth"]["current_cars"],
        "other_income_weekly": _q2(other_income_annual / FIFTY_TWO),
        "medallion_expenses_weekly": _q2(medallion_expenses_annual / FIFTY_TWO),
        "overhead_weekly": _q2(overhead_annual / FIFTY_TWO),
        "operating_loans_weekly": operating_loans_weekly,
        "operating_loans_breakdown": operating_loans_breakdown,
        "medallion_loans_weekly": medallion_loans_weekly,
        "medallion_loans_breakdown": medallion_loans_breakdown,
        "loans_weekly": loans_weekly,
        "loans_breakdown": loans_breakdown,
        "medallion_loan_over_base_weekly": medallion_loan_over_base_weekly,
        "self_insurance_weekly": _q2(self_insurance_annual / FIFTY_TWO),
        "insider_lease_weekly": _q2(insider_lease_annual / FIFTY_TWO),
        "exec_distributions_weekly": _q2(exec_distributions_annual / FIFTY_TWO),
        "curb_category_weekly": _q2(curb_category_annual / FIFTY_TWO),
        "add_backs_weekly": add_backs_weekly,
        "add_backs_breakdown": add_backs_breakdown,
    }


def _compute_weekly_rows_core(
    *,
    as_of: date,
    cfg: CsuiteSettings,
    run_rate_weekly: dict,
    include_live_only_fallback: bool = True,
    ignore_locked_week_ends: set[date] | None = None,
) -> list[dict]:
    """
    Core chronological builder for all completed and in-progress weeks (LOCKED / ARCHIVE / LIVE),
    computing rolling 6-week trailing averages, 25-week average cash flow,
    YTD net cash flow, and 52-week prior fleet count.
    Locked weeks (`hist.is_locked=True`) always render from their frozen snapshot and never
    recalculate from today's live variables.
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
        # Never overwrite a complete workbook-archived week with a truncated mid-week receipt window
        # (e.g., when --receipt-days 14 starts on a Thursday, leaving the oldest synced week partial).
        is_truncated_edge_week = bool(
            hist is not None
            and hist.source == WeeklyFinancialHistory.Source.WORKBOOK
            and hist.meds_paid_out > 0
            and min_receipt_date is not None
            and min_receipt_date > w_start
        )
        has_live_receipts = bool(rec and rec["meds_paid_out"] > 0 and not is_truncated_edge_week)
        use_locked_snapshot = bool(
            hist is not None
            and hist.is_locked
            and hist.meds_paid_out > 0
            and (not ignore_locked_week_ends or w_end not in ignore_locked_week_ends)
        )

        if use_locked_snapshot and hist is not None:
            source = (
                "LOCKED"
                if hist.source == WeeklyFinancialHistory.Source.SNAPSHOT
                else "ARCHIVE"
            )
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
            if hist.operating_loans is not None or hist.medallion_loans is not None:
                operating_loans = _q2(hist.operating_loans or ZERO)
                medallion_loans = _q2(hist.medallion_loans or ZERO)
                has_loan_split = True
            else:
                operating_loans = ZERO
                medallion_loans = loans
                has_loan_split = False
            medallion_loan_over_base_wk = (
                _q2(hist.medallion_loan_over_base_weekly)
                if hist.medallion_loan_over_base_weekly is not None
                else ZERO
            )
            self_insurance = _q2(hist.self_insurance)
            insider_lease = _q2(hist.insider_lease_payments)
            cash_flow = _q2(hist.cash_flow)
            if hist.add_backs_weekly is not None:
                add_backs_wk = _q2(hist.add_backs_weekly)
                legacy_exec_payroll_wk = ZERO
                has_add_backs_snapshot = True
            else:
                add_backs_wk = ZERO
                legacy_exec_payroll_wk = (
                    _q2(hist.exec_payroll_weekly)
                    if hist.exec_payroll_weekly is not None
                    else ZERO
                )
                has_add_backs_snapshot = False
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
                + add_backs_wk
            )
            if hist.exec_distributions is not None:
                exec_dist = _q2(hist.exec_distributions)
            else:
                inferred_exec = _q2(cash_flow - subtotal_no_exec)
                exec_dist = inferred_exec if abs(inferred_exec) > Decimal("1.00") else ZERO
            actual_lease_charged = _q4(hist.actual_lease_charged)
            cc_rate = _q10(hist.cc_rate)
            current_medallions = hist.current_medallions or meds_paid
            avg_total_fares = _q4(hist.avg_total_fares or ZERO)
            govt_fees_per_med = _q4(hist.govt_fees_per_med or ZERO)
            lease_income = _q2(actual_lease_charged * Decimal(meds_paid))
            week_number = hist.week_number
            is_locked = True
            lock_source = hist.source
            locked_at = hist.locked_at
            report_snapshot_json = hist.report_snapshot_json or {}
            can_relock = bool(has_live_receipts and w_end < as_of)
            can_lock = False
            pending_lock = False
            curb_window_day_count = 0
        elif has_live_receipts and rec is not None:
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
            operating_loans = run_rate_weekly["operating_loans_weekly"]
            medallion_loans = run_rate_weekly["medallion_loans_weekly"]
            loans = _q2(operating_loans + medallion_loans)
            has_loan_split = True
            medallion_loan_over_base_wk = run_rate_weekly["medallion_loan_over_base_weekly"]
            self_insurance = run_rate_weekly["self_insurance_weekly"]
            insider_lease = run_rate_weekly["insider_lease_weekly"]
            exec_dist = run_rate_weekly["exec_distributions_weekly"]
            curb_cat_wk = run_rate_weekly["curb_category_weekly"]
            add_backs_wk = run_rate_weekly["add_backs_weekly"]
            legacy_exec_payroll_wk = ZERO
            has_add_backs_snapshot = True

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
                + add_backs_wk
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
            is_locked = False
            lock_source = ""
            locked_at = None
            report_snapshot_json = {}
            can_relock = False
            can_lock = bool(w_end < as_of)
            pending_lock = bool(w_end < as_of)
            curb_window_day_count = win_2d["day_count"]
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
            if hist.operating_loans is not None or hist.medallion_loans is not None:
                operating_loans = _q2(hist.operating_loans or ZERO)
                medallion_loans = _q2(hist.medallion_loans or ZERO)
                has_loan_split = True
            else:
                operating_loans = ZERO
                medallion_loans = loans
                has_loan_split = False
            medallion_loan_over_base_wk = (
                _q2(hist.medallion_loan_over_base_weekly)
                if hist.medallion_loan_over_base_weekly is not None
                else ZERO
            )
            self_insurance = _q2(hist.self_insurance)
            insider_lease = _q2(hist.insider_lease_payments)
            cash_flow = _q2(hist.cash_flow)
            if hist.add_backs_weekly is not None:
                add_backs_wk = _q2(hist.add_backs_weekly)
                legacy_exec_payroll_wk = ZERO
                has_add_backs_snapshot = True
            else:
                add_backs_wk = ZERO
                legacy_exec_payroll_wk = (
                    _q2(hist.exec_payroll_weekly)
                    if hist.exec_payroll_weekly is not None
                    else ZERO
                )
                has_add_backs_snapshot = False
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
                + add_backs_wk
            )
            if hist.exec_distributions is not None:
                exec_dist = _q2(hist.exec_distributions)
            else:
                inferred_exec = _q2(cash_flow - subtotal_no_exec)
                exec_dist = inferred_exec if abs(inferred_exec) > Decimal("1.00") else ZERO
            actual_lease_charged = _q4(hist.actual_lease_charged)
            cc_rate = _q10(hist.cc_rate)
            current_medallions = hist.current_medallions or meds_paid
            avg_total_fares = _q4(hist.avg_total_fares or ZERO)
            govt_fees_per_med = _q4(hist.govt_fees_per_med or ZERO)
            lease_income = _q2(actual_lease_charged * Decimal(meds_paid))
            week_number = hist.week_number
            is_locked = False
            lock_source = hist.source
            locked_at = hist.locked_at
            report_snapshot_json = hist.report_snapshot_json or {}
            can_relock = False
            can_lock = False
            pending_lock = bool(w_end < as_of)
            curb_window_day_count = 0
        else:
            continue

        total_medallion_income = _q2(curb_net + other_income + reimbursements + ez_pass + tickets)
        total_operating_expenses = _q2(medallion_expenses + overhead)
        gross_income = _q2(total_medallion_income + total_operating_expenses)
        total_other = _q2(self_insurance + insider_lease + exec_dist + add_backs_wk)
        add_backs_profit_add = (
            _q2(-add_backs_wk) if has_add_backs_snapshot else legacy_exec_payroll_wk
        )
        net_profit = _q2(
            cash_flow
            - insider_lease
            - exec_dist
            + add_backs_profit_add
            - medallion_loan_over_base_wk
        )
        ez_pass_and_tickets = _q2(ez_pass + tickets)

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
        if meds_1yr_ago is None and is_locked:
            snap_1yr = (report_snapshot_json.get("growth_panel") or {}).get("medallions_1_year_ago")
            if snap_1yr:
                meds_1yr_ago = int(snap_1yr)
        if meds_1yr_ago is None:
            meds_1yr_ago = cfg.medallions_1_year_ago

        row = {
            "week_number": week_number,
            "week_start": w_start,
            "week_end": w_end,
            "year": w_end.year,
            "source": source,
            "lock_source": lock_source,
            "is_locked": is_locked,
            "locked_at": locked_at,
            "can_lock": can_lock,
            "can_relock": can_relock,
            "pending_lock": pending_lock,
            "curb_window_day_count": curb_window_day_count,
            "report_snapshot_json": report_snapshot_json,
            "curb_net": curb_net,
            "total_curb": total_curb,
            "other_income": other_income,
            "reimbursements": reimbursements,
            "ez_pass": ez_pass,
            "tickets": tickets,
            "ez_pass_and_tickets": ez_pass_and_tickets,
            "total_medallion_income": total_medallion_income,
            "medallion_expenses": medallion_expenses,
            "overhead": overhead,
            "total_operating_expenses": total_operating_expenses,
            "gross_income": gross_income,
            "loans": loans,
            "operating_loans": operating_loans,
            "medallion_loans": medallion_loans,
            "has_loan_split": has_loan_split,
            "medallion_loan_over_base_weekly": medallion_loan_over_base_wk,
            "self_insurance": self_insurance,
            "insider_lease_payments": insider_lease,
            "exec_distributions": exec_dist,
            "add_backs_weekly": add_backs_wk,
            "add_backs_profit_add": add_backs_profit_add,
            "has_add_backs_snapshot": has_add_backs_snapshot,
            "total_other": total_other,
            "cash_flow": cash_flow,
            "exec_payroll_weekly": legacy_exec_payroll_wk,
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
        r["average_inventory_of_fleet"] = _q10(
            sum((x["inventory_rate_of_fleet"] for x in win_trailing), ZERO) / n_tr
        )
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
    from apps.csuite.services import compute_csuite_snapshot, is_operating_loan_line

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
        "locked_week_count": sum(1 for r in all_rows if r["source"] == "LOCKED"),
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


def _build_available_weeks_list(all_rows: list[dict]) -> list[dict]:
    """Build descending week selector options shared by Weekly Report and Driver Health."""
    return [
        {
            "week_end": r["week_end"],
            "week_start": r["week_start"],
            "week_number": r["week_number"],
            "year": r["year"],
            "source": r["source"],
            "is_in_progress": r["is_in_progress"],
            "is_locked": r["is_locked"],
            "pending_lock": r["pending_lock"],
        }
        for r in reversed(all_rows)
    ]


def _build_report_snapshot_payload(
    week_row: dict,
    snap: dict,
    run_rate_weekly: dict | None = None,
) -> dict:
    """Build compact JSON-serializable Weekly Report snapshot payload for a locked week."""
    rr = run_rate_weekly if run_rate_weekly is not None else _extract_run_rate_weekly_lines(snap)
    operating_loan_breakdown: list[dict] = [
        {"label": item["label"], "weekly_payment": str(item["weekly_payment"])}
        for item in rr["operating_loans_breakdown"]
    ]
    medallion_loan_breakdown: list[dict] = [
        {"label": item["label"], "weekly_payment": str(item["weekly_payment"])}
        for item in rr["medallion_loans_breakdown"]
    ]
    loan_breakdown: list[dict] = [
        {"label": item["label"], "weekly_payment": str(item["weekly_payment"])}
        for item in rr["loans_breakdown"]
    ]
    add_backs_breakdown: list[dict] = [
        {"account": item["account"], "weekly_amount": str(item["weekly_amount"])}
        for item in rr["add_backs_breakdown"]
    ]

    cur_meds = int(week_row["current_medallions"] or snap["growth"]["current_cars"] or 0)
    meds_1yr = int(week_row["medallions_1_year_ago"] or snap["settings"].medallions_1_year_ago or 0)
    fcf_yr = Decimal(snap["summary"]["excess_cash_flow_yearly"])
    np_yr = Decimal(snap["summary"]["current_net_profit"])
    gross_yr = Decimal(snap["summary"]["gross_income_yearly"])

    return {
        "operating_loan_breakdown": operating_loan_breakdown,
        "medallion_loan_breakdown": medallion_loan_breakdown,
        "loan_breakdown": loan_breakdown,
        "medallion_loan_over_base_weekly": str(_q2(week_row.get("medallion_loan_over_base_weekly", ZERO))),
        "add_backs_breakdown": add_backs_breakdown,
        "growth_panel": {
            "medallions_1_year_ago": meds_1yr,
            "current_medallions": cur_meds,
            "target_growth_pct": str(snap["settings"].target_growth_rate_pct),
            "cars_target": int(snap["growth"]["target_cars"]),
        },
        "forward": {
            "fcf_week": str(_q2(fcf_yr / FIFTY_TWO)),
            "fcf_month": str(_q2(fcf_yr / TWELVE)),
            "fcf_year": str(_q2(fcf_yr)),
            "fcf_pct": str(_q2((fcf_yr / gross_yr) * HUNDRED) if gross_yr > ZERO else ZERO),
            "np_week": str(_q2(np_yr / FIFTY_TWO)),
            "np_month": str(_q2(np_yr / TWELVE)),
            "np_year": str(_q2(np_yr)),
            "np_pct": str(_q2((np_yr / gross_yr) * HUNDRED) if gross_yr > ZERO else ZERO),
        },
    }


def _serialize_medallion_pnl_rows(rows: list[dict]) -> list[dict]:
    """Serialize live Per-Medallion P&L rows into JSON-safe dicts."""
    decimal_keys = (
        "cc_card_amount",
        "payment_amount",
        "ez_pass_amount",
        "ticket_amount",
        "savings_amount",
        "cc_processing",
        "car_payment",
        "medallion_lease",
        "grand_total",
    )
    serialized: list[dict] = []
    for r in rows:
        item = {
            "medallion_no": r["medallion_no"],
            "lender": r["lender"],
            "owners": r["owners"],
            "has_receipts": bool(r["has_receipts"]),
            "receipt_count": int(r["receipt_count"]),
        }
        for k in decimal_keys:
            item[k] = str(_q2(r[k]))
        serialized.append(item)
    return serialized


def _deserialize_medallion_pnl_rows(raw_rows: list[dict]) -> list[dict]:
    """Restore Decimal values on frozen Per-Medallion P&L rows."""
    decimal_keys = (
        "cc_card_amount",
        "payment_amount",
        "ez_pass_amount",
        "ticket_amount",
        "savings_amount",
        "cc_processing",
        "car_payment",
        "medallion_lease",
        "grand_total",
    )
    restored: list[dict] = []
    for r in raw_rows:
        item = {
            "medallion_no": r.get("medallion_no", ""),
            "lender": r.get("lender", ""),
            "owners": r.get("owners", ""),
            "has_receipts": bool(r.get("has_receipts", False)),
            "receipt_count": int(r.get("receipt_count", 0)),
        }
        for k in decimal_keys:
            item[k] = _q2(r.get(k, ZERO))
        restored.append(item)
    return restored


def build_weekly_report_context(
    *,
    week_end: date | None = None,
    as_of: date | None = None,
    snapshot: dict | None = None,
) -> dict:
    """
    Build the Executive Weekly Report (`WeeklyInfo2` replacement) for a chosen week.
    Locked weeks read strictly from frozen `WeeklyFinancialHistory` + `report_snapshot_json`.
    """
    from apps.csuite.services import compute_csuite_snapshot, is_operating_loan_line

    today = as_of or eastern_today()
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    series = build_weekly_series(as_of=today, snapshot=snap)
    all_rows = series["all_rows"]
    week = _select_week(all_rows, week_end)
    available_weeks = _build_available_weeks_list(all_rows)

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

    operating_loan_rows: list[dict] = []
    medallion_loan_rows: list[dict] = []
    loan_rows: list[dict] = []
    loans_breakdown_archived = False
    has_loan_split = False
    snap_json = week.get("report_snapshot_json") or {}
    run_rate_wk = None if week["is_locked"] else _extract_run_rate_weekly_lines(snap)

    op_items: list[dict] = []
    med_items: list[dict] = []
    if week["is_locked"]:
        if (
            "operating_loan_breakdown" in snap_json
            or "medallion_loan_breakdown" in snap_json
        ):
            op_items = list(snap_json.get("operating_loan_breakdown") or [])
            med_items = list(snap_json.get("medallion_loan_breakdown") or [])
            has_loan_split = True
        elif snap_json.get("loan_breakdown"):
            for item in snap_json.get("loan_breakdown") or []:
                if is_operating_loan_line(account=item.get("label", ""), category="Loans"):
                    op_items.append(item)
                else:
                    med_items.append(item)
            has_loan_split = True
        else:
            loans_breakdown_archived = True
            has_loan_split = False
    else:
        rr_op = run_rate_wk["operating_loans_breakdown"]
        rr_med = run_rate_wk["medallion_loans_breakdown"]
        rr_loans_sum = _q2(
            sum((item["weekly_payment"] for item in rr_op), ZERO)
            + sum((item["weekly_payment"] for item in rr_med), ZERO)
        )
        if week["source"] == "ARCHIVE" and not week["has_loan_split"] and rr_loans_sum != week["loans"]:
            loans_breakdown_archived = True
            has_loan_split = False
        else:
            op_items = rr_op
            med_items = rr_med
            has_loan_split = True

    if has_loan_split:
        for item in op_items:
            operating_loan_rows.append(_pnl_row(item["label"], _q2(item["weekly_payment"])))
        op_total = _q2(sum((r["total"] for r in operating_loan_rows), ZERO))
        operating_loan_rows.append(
            _pnl_row("Total Operating Debt Service", op_total, is_subtotal=True)
        )

        for item in med_items:
            medallion_loan_rows.append(_pnl_row(item["label"], _q2(item["weekly_payment"])))
        med_total = _q2(sum((r["total"] for r in medallion_loan_rows), ZERO))
        medallion_loan_rows.append(
            _pnl_row("Total Owner Medallion Loans", med_total, is_subtotal=True)
        )

        for item in op_items + med_items:
            loan_rows.append(_pnl_row(item["label"], _q2(item["weekly_payment"])))
        loan_rows.append(_pnl_row("Total Loans", week["loans"], is_subtotal=True))
    else:
        loan_rows.append(_pnl_row("Total Loans", week["loans"], is_subtotal=True))

    frozen_add_backs = snap_json.get("add_backs_breakdown") or []
    if week["is_locked"] and frozen_add_backs:
        add_back_items = [
            (item["account"], _q2(item["weekly_amount"])) for item in frozen_add_backs
        ]
    elif (
        not week["is_locked"]
        and week["has_add_backs_snapshot"]
        and run_rate_wk["add_backs_breakdown"]
    ):
        add_back_items = [
            (item["account"], _q2(item["weekly_amount"]))
            for item in run_rate_wk["add_backs_breakdown"]
        ]
    else:
        add_back_items = []

    other_rows = [
        _pnl_row("Self Insurance Claims", week["self_insurance"]),
    ]
    if week["insider_lease_payments"] != ZERO:
        other_rows.append(
            _pnl_row("Insider Lease Payments", week["insider_lease_payments"])
        )
    if week["exec_distributions"] != ZERO:
        other_rows.append(
            _pnl_row("Executive Distributions", week["exec_distributions"])
        )
    if week["has_add_backs_snapshot"] and week["add_backs_weekly"] != ZERO:
        if add_back_items:
            for acct, amt in add_back_items:
                other_rows.append(_pnl_row(acct, amt))
        else:
            other_rows.append(_pnl_row("Add-Backs", week["add_backs_weekly"]))
    other_rows.extend(
        [
            _pnl_row("Total Other", week["total_other"], is_subtotal=True),
            _pnl_row("Free Cash Flow", week["cash_flow"], is_subtotal=True, is_highlight=True),
        ]
    )

    net_profit_rows = [
        _pnl_row("Free Cash Flow", week["cash_flow"]),
    ]
    if week["insider_lease_payments"] != ZERO:
        net_profit_rows.append(
            _pnl_row("Insider Lease Payments", _q2(-week["insider_lease_payments"]))
        )
    med_loan_over_base_wk = week.get("medallion_loan_over_base_weekly", ZERO)
    if med_loan_over_base_wk != ZERO:
        net_profit_rows.append(
            _pnl_row(
                "Owner Medallion Loans (Net of Base Lease)",
                _q2(-med_loan_over_base_wk),
            )
        )
    if week["exec_distributions"] != ZERO:
        net_profit_rows.append(
            _pnl_row("Executive Distributions", _q2(-week["exec_distributions"]))
        )
    if add_back_items:
        for acct, amt in add_back_items:
            net_profit_rows.append(_pnl_row(f"Add-Back: {acct}", _q2(-amt)))
    elif week["has_add_backs_snapshot"]:
        if week["add_backs_profit_add"] != ZERO:
            net_profit_rows.append(_pnl_row("Add-Backs", week["add_backs_profit_add"]))
    else:
        if week["exec_payroll_weekly"] != ZERO:
            net_profit_rows.append(
                _pnl_row("Executive Payroll (Legacy)", week["exec_payroll_weekly"])
            )
    net_profit_rows.append(
        _pnl_row("Total Net Profit", week["net_profit"], is_subtotal=True, is_highlight=True)
    )

    # Comparative Performance (This Week vs 6-Week Avg)
    if week["is_locked"]:
        cur_meds = week["current_medallions"]
    else:
        cur_meds = week["current_medallions"] or snap["growth"]["current_cars"]
    this_wk_running = min(week["meds_paid_out"], cur_meds) if cur_meds > 0 else week["meds_paid_out"]
    this_wk_inv_pct = _q2(week["inventory_rate_of_fleet"] * HUNDRED)
    avg6_inv_pct = _q2(week["average_inventory_of_fleet"] * HUNDRED)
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
    if week["is_locked"]:
        gp = snap_json.get("growth_panel") or {}
        gp_cur_meds = int(gp.get("current_medallions") or cur_meds or 0)
        meds_1yr = int(gp.get("medallions_1_year_ago") or week["medallions_1_year_ago"] or 0)
        target_growth_pct = (
            Decimal(str(gp["target_growth_pct"]))
            if gp.get("target_growth_pct") is not None
            else None
        )
        cars_target = int(gp["cars_target"]) if gp.get("cars_target") is not None else None
    else:
        gp_cur_meds = cur_meds
        meds_1yr = week["medallions_1_year_ago"] or snap["settings"].medallions_1_year_ago
        target_growth_pct = snap["settings"].target_growth_rate_pct
        cars_target = snap["growth"]["target_cars"]

    growth_traj_pct = (
        _q2(((Decimal(gp_cur_meds) - Decimal(meds_1yr)) / Decimal(meds_1yr)) * HUNDRED)
        if meds_1yr > 0
        else ZERO
    )
    cars_trajectory = int(Decimal(gp_cur_meds) * (ONE + (growth_traj_pct / HUNDRED)))
    growth_panel = {
        "medallions_1_year_ago": meds_1yr,
        "current_medallions": gp_cur_meds,
        "target_growth_pct": target_growth_pct,
        "trajectory_growth_pct": growth_traj_pct,
        "cars_target": cars_target,
        "cars_trajectory": cars_trajectory,
    }

    # Forward-Looking FCF & Net Profit (Week / Month / Year)
    if week["is_locked"]:
        fwd_raw = snap_json.get("forward") or {}
        if fwd_raw:
            has_forward = True
            forward = {
                k: _q2(fwd_raw[k])
                for k in (
                    "fcf_week",
                    "fcf_month",
                    "fcf_year",
                    "fcf_pct",
                    "np_week",
                    "np_month",
                    "np_year",
                    "np_pct",
                )
            }
        else:
            has_forward = False
            forward = None
    else:
        has_forward = True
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
        "operating_loan_rows": operating_loan_rows,
        "medallion_loan_rows": medallion_loan_rows,
        "has_loan_split": has_loan_split,
        "loan_rows": loan_rows,
        "loans_breakdown_archived": loans_breakdown_archived,
        "other_rows": other_rows,
        "net_profit_rows": net_profit_rows,
        "comparative": comparative,
        "growth_panel": growth_panel,
        "forward": forward,
        "has_forward": has_forward,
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
    from apps.csuite.services import compute_csuite_snapshot, is_operating_loan_line

    today = as_of or eastern_today()
    snap = snapshot or compute_csuite_snapshot(as_of=today)
    series = build_weekly_series(as_of=today, snapshot=snap)
    all_rows = series["all_rows"]
    week = _select_week(all_rows, week_end)
    available_weeks = _build_available_weeks_list(all_rows)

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
            "govt_fees_tolls_tickets": _q2(govt_fees + ez_pass + tickets),
            "has_weekly_fares": bool(w.get("avg_total_fares", ZERO) > ZERO),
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


def _compute_live_per_medallion_all_rows(
    week_end: date,
    today: date,
    snap: dict,
) -> tuple[list[dict], Decimal, bool]:
    """
    Compute live Per-Medallion Weekly P&L rows (unfiltered) from `PosReceiptSummary`
    joined with live `VehicleLoan`, `MedallionDistribution`, `MedallionOwnership`,
    and Curb processing rate.
    """
    cfg = snap["settings"]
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

    # Distribution (medallion lease / actual cash outflow) & lender per medallion
    dist_by_med: dict[str, dict] = {
        r["medallion_no"]: r for r in snap["distributions"]["rows"]
    }
    med_loan_pmt_by_med: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for mrow in snap["loans"]["medallion_rows"]:
        med = (mrow["medallion_no"] or "").strip().upper()
        if med:
            med_loan_pmt_by_med[med] = _q2(
                med_loan_pmt_by_med[med] + Decimal(mrow["monthly_payment"])
            )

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
        if dist is not None:
            medallion_lease = _q2(
                -(Decimal(dist["cash_outflow_monthly"]) * TWELVE) / FIFTY_TWO
            )
        elif med_loan_pmt_by_med.get(med, ZERO) != ZERO:
            medallion_lease = _q2(
                (Decimal(med_loan_pmt_by_med[med]) * TWELVE) / FIFTY_TWO
            )
        else:
            medallion_lease = ZERO
        # V_RECEIPT.PAYMENT is natively negative for payouts to drivers, so add `pmt_amt`
        # and subtract EZ-Pass, Tickets, and Savings deductions cleanly.
        grand_total = _q2(
            cc_amt + pmt_amt - ez_amt - tix_amt - sav_amt + cc_processing + car_payment + medallion_lease
        )

        med_lender = (dist["lender"] if dist else "") or ""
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

    return all_rows, cc_rate, bool(receipt_agg)


def compute_per_medallion_weekly_pnl(
    *,
    week_end: date | None = None,
    filter_mode: str = "all",
    lender: str = "",
    query: str = "",
    as_of: date | None = None,
    snapshot: dict | None = None,
    ignore_snapshot: bool = False,
) -> dict:
    """
    Per-Medallion Weekly P&L (`Pivot Table 77` replacement).
    Locked weeks read strictly from `WeeklyMedallionPnlSnapshot`; unlocked/current weeks
    compute live from `PosReceiptSummary` joined with `VehicleLoan`, `MedallionDistribution`,
    `MedallionOwnership`, and weekly CC processing rate.
    """
    from apps.csuite.services import compute_csuite_snapshot, is_operating_loan_line

    today = as_of or eastern_today()

    # Determine available weeks from both PosReceiptSummary and locked snapshots
    receipt_week_ends: list[date] = []
    try:
        with transaction.atomic():
            distinct_dates = list(
                PosReceiptSummary.objects.values_list("receipt_date", flat=True).distinct()
            )
        receipt_week_ends = sorted({week_bounds_for_date(d)[1] for d in distinct_dates if d}, reverse=True)
    except DatabaseError:
        receipt_week_ends = []

    receipt_week_set = set(receipt_week_ends)
    locked_snapshot_ends = set(
        WeeklyMedallionPnlSnapshot.objects.filter(
            weekly_history__is_locked=True
        ).values_list("week_end", flat=True)
    )
    all_available_ends = sorted(receipt_week_set | locked_snapshot_ends, reverse=True)

    if week_end is None:
        if all_available_ends:
            # Prefer latest completed week (week_end < today) if present, else latest available
            completed_ends = [we for we in all_available_ends if we < today]
            week_end = completed_ends[0] if completed_ends else all_available_ends[0]
        else:
            _, cur_end = week_bounds_for_date(today)
            week_end = cur_end - timedelta(days=7)

    week_start = week_end - timedelta(days=6)

    is_locked = False
    locked_at = None
    can_lock = False
    can_relock = False

    if not ignore_snapshot and week_end in locked_snapshot_ends:
        mp_snap = (
            WeeklyMedallionPnlSnapshot.objects.select_related("weekly_history")
            .get(week_end=week_end)
        )
        all_rows = _deserialize_medallion_pnl_rows(mp_snap.rows_json)
        cc_rate = Decimal(mp_snap.cc_rate)
        has_receipt_data = any(r["has_receipts"] for r in all_rows)
        is_locked = True
        locked_at = mp_snap.weekly_history.locked_at
        can_relock = bool(week_end in receipt_week_set and week_end < today)
    else:
        snap = snapshot or compute_csuite_snapshot(as_of=today)
        all_rows, cc_rate, has_receipt_data = _compute_live_per_medallion_all_rows(
            week_end, today, snap
        )
        can_lock = bool(week_end < today and has_receipt_data)

    lenders_set: set[str] = {r["lender"] for r in all_rows if r.get("lender")}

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
        filtered = [r for r in filtered if r["has_receipts"]] if has_receipt_data else filtered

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
        "is_locked": is_locked,
        "locked_at": locked_at,
        "is_in_progress": week_end >= today,
        "can_lock": can_lock,
        "can_relock": can_relock,
        "available_weeks": [
            {
                "week_start": we - timedelta(days=6),
                "week_end": we,
                "week_number": we.isocalendar()[1],
                "is_locked": we in locked_snapshot_ends,
                "is_in_progress": we >= today,
            }
            for we in all_available_ends
        ],
        "has_receipt_data": has_receipt_data,
        "cc_rate": cc_rate,
        "cc_rate_pct": _q2(cc_rate * HUNDRED),
        "rows": filtered,
        "totals": totals,
        "summary_counts": summary_counts,
        "lenders": sorted(lenders_set),
        "filter_mode": mode,
        "lender_filter": lender_clean,
    }


def lock_week(
    week_end: date,
    *,
    actor=None,
    force_refresh: bool = False,
    as_of: date | None = None,
    require_curb: bool = False,
) -> dict:
    """
    Freeze a completed week (`week_end < eastern_today()`) into `WeeklyFinancialHistory`
    (`source=SNAPSHOT`, `is_locked=True`) and `WeeklyMedallionPnlSnapshot`.
    """
    from apps.csuite.services import compute_csuite_snapshot, is_operating_loan_line

    today = as_of or eastern_today()
    if week_end >= today:
        return {
            "locked": False,
            "reason": "Cannot lock the current in-progress week.",
        }

    existing = WeeklyFinancialHistory.objects.filter(week_end=week_end).first()
    if existing is not None and existing.is_locked and not force_refresh:
        return {
            "locked": False,
            "already_locked": True,
            "reason": "Week is already locked.",
        }

    snap = compute_csuite_snapshot(as_of=today)
    cfg = snap["settings"]
    run_rate_wk = _extract_run_rate_weekly_lines(snap)
    rows = _compute_weekly_rows_core(
        as_of=today,
        cfg=cfg,
        run_rate_weekly=run_rate_wk,
        ignore_locked_week_ends={week_end} if force_refresh else None,
    )
    row = next((r for r in rows if r["week_end"] == week_end), None)
    if row is None or row["source"] != "LIVE" or row["meds_paid_out"] <= 0:
        return {
            "locked": False,
            "reason": "No live Bekman's receipt summaries found for this week.",
        }
    if require_curb and row.get("curb_window_day_count", 0) <= 0:
        return {
            "locked": False,
            "skipped_curb": True,
            "reason": "Waiting on Curb settlement data for this week.",
        }

    all_mp_rows, mp_cc_rate, _ = _compute_live_per_medallion_all_rows(week_end, today, snap)
    report_snap = _build_report_snapshot_payload(row, snap, run_rate_weekly=run_rate_wk)
    now_ts = timezone.now()

    before_totals = None
    if existing is not None:
        before_totals = {
            "source": existing.source,
            "is_locked": existing.is_locked,
            "curb_net": str(existing.curb_net),
            "cash_flow": str(existing.cash_flow),
            "meds_paid_out": existing.meds_paid_out,
        }

    with transaction.atomic():
        hist_obj, _ = WeeklyFinancialHistory.objects.update_or_create(
            week_end=week_end,
            defaults={
                "week_start": row["week_start"],
                "week_number": row["week_number"],
                "curb_net": row["curb_net"],
                "total_curb": row["total_curb"],
                "other_income": row["other_income"],
                "reimbursements": row["reimbursements"],
                "ez_pass": row["ez_pass"],
                "tickets": row["tickets"],
                "medallion_expenses": row["medallion_expenses"],
                "overhead": row["overhead"],
                "loans": row["loans"],
                "operating_loans": row["operating_loans"],
                "medallion_loans": row["medallion_loans"],
                "medallion_loan_over_base_weekly": row["medallion_loan_over_base_weekly"],
                "self_insurance": row["self_insurance"],
                "insider_lease_payments": row["insider_lease_payments"],
                "exec_distributions": row["exec_distributions"],
                "exec_payroll_weekly": None,
                "add_backs_weekly": row["add_backs_weekly"],
                "cash_flow": row["cash_flow"],
                "meds_paid_out": row["meds_paid_out"],
                "actual_lease_charged": row["actual_lease_charged"],
                "cc_rate": row["cc_rate"],
                "current_medallions": row["current_medallions"],
                "avg_total_fares": row["avg_total_fares"],
                "govt_fees_per_med": row["govt_fees_per_med"],
                "source": WeeklyFinancialHistory.Source.SNAPSHOT,
                "is_locked": True,
                "locked_at": now_ts,
                "locked_by": actor,
                "report_snapshot_json": report_snap,
            },
        )
        WeeklyMedallionPnlSnapshot.objects.update_or_create(
            week_end=week_end,
            defaults={
                "weekly_history": hist_obj,
                "cc_rate": mp_cc_rate,
                "medallion_count": len(all_mp_rows),
                "rows_json": _serialize_medallion_pnl_rows(all_mp_rows),
            },
        )
        AuditLog.objects.create(
            actor=actor,
            module="csuite",
            record_id=f"week_{week_end.isoformat()}",
            action="CSUITE_WEEK_RELOCKED" if force_refresh else "CSUITE_WEEK_LOCKED",
            diff_json={
                "week_end": week_end.isoformat(),
                "week_number": int(hist_obj.week_number),
                "curb_net": str(hist_obj.curb_net),
                "cash_flow": str(hist_obj.cash_flow),
                "net_profit": str(row["net_profit"]),
                "meds_paid_out": int(hist_obj.meds_paid_out),
                "medallion_pnl_count": len(all_mp_rows),
                "before": before_totals,
            },
        )

    invalidate_csuite_cache()
    return {
        "locked": True,
        "week_end": week_end,
        "week_number": hist_obj.week_number,
        "meds_paid_out": hist_obj.meds_paid_out,
        "cash_flow": hist_obj.cash_flow,
    }


def lock_completed_csuite_weeks(
    *,
    as_of: date | None = None,
    actor=None,
    require_curb: bool = True,
    dry_run: bool = False,
) -> dict:
    """
    Automatically lock any completed unlocked weeks (`week_end < eastern_today()`)
    chronologically once receipts (and Curb settlements if `require_curb=True`) exist.
    Fast-paths in <3ms when no unlocked completed weeks exist.
    """
    today = as_of or eastern_today()
    receipts_by_week, min_receipt_date, _ = _load_mirror_weekly_data(True)
    if not receipts_by_week:
        return {"locked_weeks": [], "skipped_weeks": [], "candidate_weeks": []}

    locked_ends = set(
        WeeklyFinancialHistory.objects.filter(is_locked=True).values_list(
            "week_end", flat=True
        )
    )
    candidates = sorted(
        we
        for we, rec in receipts_by_week.items()
        if we < today
        and we not in locked_ends
        and rec["meds_paid_out"] > 0
    )
    if not candidates:
        return {"locked_weeks": [], "skipped_weeks": [], "candidate_weeks": []}

    if dry_run:
        eligible: list[date] = []
        skipped: list[dict] = []
        if require_curb:
            min_prev = min(candidates) - timedelta(days=13)
            max_prev = max(candidates) - timedelta(days=7)
            curb_by_date = _load_curb_by_date(start_date=min_prev, end_date=max_prev + timedelta(days=2))
            for we in candidates:
                ws = we - timedelta(days=6)
                win_2d = _sum_curb_window(curb_by_date, ws - timedelta(days=5), we - timedelta(days=5))
                if win_2d["day_count"] > 0:
                    eligible.append(we)
                else:
                    skipped.append({"week_end": we, "reason": "Waiting on Curb settlement data."})
        else:
            eligible = candidates
        return {"locked_weeks": [], "skipped_weeks": skipped, "candidate_weeks": eligible}

    locked_weeks: list[dict] = []
    skipped_weeks: list[dict] = []
    for we in candidates:
        res = lock_week(
            we,
            actor=actor,
            force_refresh=False,
            as_of=today,
            require_curb=require_curb,
        )
        if res.get("locked"):
            locked_weeks.append(res)
        else:
            skipped_weeks.append({"week_end": we, "reason": res.get("reason", "Skipped")})

    return {
        "locked_weeks": locked_weeks,
        "skipped_weeks": skipped_weeks,
        "candidate_weeks": candidates,
    }


def safe_lock_completed_csuite_weeks(
    *,
    as_of: date | None = None,
    actor=None,
    require_curb: bool = True,
) -> dict:
    """Defensive wrapper around `lock_completed_csuite_weeks` safe inside or outside atomic blocks."""
    try:
        if connection.in_atomic_block:
            with transaction.atomic():
                return lock_completed_csuite_weeks(
                    as_of=as_of, actor=actor, require_curb=require_curb
                )
        return lock_completed_csuite_weeks(
            as_of=as_of, actor=actor, require_curb=require_curb
        )
    except DatabaseError:
        return {"locked_weeks": [], "skipped_weeks": [], "candidate_weeks": []}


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
