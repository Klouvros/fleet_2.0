"""Penny-exact Weekly Statement reconciliation & Primary/Secondary payload builder."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.core.cache_utils import invalidate_statements_cache
from apps.core.time_utils import EASTERN_TZ, format_est_datetime, to_eastern
from apps.pos_mirror.models import (
    PosDriver,
    PosExpType,
    PosMedallion,
    PosReceipt,
    PosReceiptBalance,
    PosReceiptCcTran,
    PosReceiptDetail,
    PosReceiptDriverPayment,
    PosReceiptEzpass,
    PosReceiptLoan,
    PosReceiptTicket,
    PosReceiptTripSummary,
)
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
TOLERANCE = Decimal("0.01")

CC_EARNINGS_EXPTYPE = 1093
EZPASS_EXPTYPE = 5
TICKET_EXPTYPE = 67

# Standardized NYC TLC / NY Tax Law labels for Tax & Surcharge expense types and trip summary columns
TAX_SUMMARY_FIELDS: tuple[tuple[str, str], ...] = (
    ("mta_tax", "MTA State Surcharge"),
    ("imp_surcharge", "Taxi Improvement Fund (TIF)"),
    ("congestion_surcharge", "NYS Congestion Surcharge"),
    ("crz_fee", "Congestion Relief Zone (CBDT)"),
    ("airport_fee", "Airport Access Fee"),
)

# Common Bekman's tax/surcharge EXPTYPE keywords -> standardized NYC TLC names
TAX_KEYWORD_LABELS: tuple[tuple[str, str], ...] = (
    ("mta", "MTA State Surcharge"),
    ("imptax", "Taxi Improvement Fund (TIF)"),
    ("imp", "Taxi Improvement Fund (TIF)"),
    ("tif", "Taxi Improvement Fund (TIF)"),
    ("improvement", "Taxi Improvement Fund (TIF)"),
    ("cbdt", "Congestion Relief Zone (CBDT)"),
    ("crz", "Congestion Relief Zone (CBDT)"),
    ("congrelief", "Congestion Relief Zone (CBDT)"),
    ("congestion relief", "Congestion Relief Zone (CBDT)"),
    ("congestion", "NYS Congestion Surcharge"),
    ("health", "NYS Congestion Surcharge"),
    ("airport", "Airport Access Fee"),
    ("tax", "NYC TLC Tax / Surcharge"),
)


def _q2(val: Any) -> Decimal:
    if val is None or val == "":
        return ZERO
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"))
    return Decimal(str(val)).quantize(Decimal("0.01"))


def _fmt_currency(val: Decimal, *, show_plus: bool = False) -> str:
    dec = _q2(val)
    if dec < ZERO:
        return f"-${abs(dec):,.2f}"
    if show_plus and dec > ZERO:
        return f"+${dec:,.2f}"
    return f"${dec:,.2f}"


def _format_clean_date(val: date | datetime | None) -> str:
    """Format a date/datetime as clean 'Mar 31, 2027' (never '12:00:00 AM')."""
    if val is None:
        return "—"
    if isinstance(val, datetime):
        et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = et.date() if et else val.date()
    else:
        d = val
    if d.year < 1950 or d.year > 2099:
        return "—"
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _format_short_datetime(val: datetime | None) -> str:
    """Format Eastern date + 12h time compactly (e.g. 'Dec 22 · 2:15 PM')."""
    if val is None:
        return "—"
    et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
    if et is None or et.year < 1950 or et.year > 2099:
        return "—"
    if et.hour == 0 and et.minute == 0 and et.second == 0:
        return f"{et.strftime('%b')} {et.day}"
    hour12 = et.hour % 12 or 12
    return f"{et.strftime('%b')} {et.day} · {hour12}:{et.strftime('%M %p')}"


def _format_short_date(val: date | datetime | None) -> str:
    if val is None:
        return "—"
    if isinstance(val, datetime):
        et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = et.date() if et else val.date()
    else:
        d = val
    if d.year < 1950 or d.year > 2099:
        return "—"
    return f"{d.strftime('%b')} {d.day}"


def parse_email_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    valid: list[str] = []
    for token in re.split(r"[,;\r\n]+", str(raw)):
        addr = token.strip()
        if not addr:
            continue
        try:
            validate_email(addr)
        except ValidationError:
            continue
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            valid.append(addr)
    return valid


def _clean_valid_email(raw: str | None) -> str:
    if not raw:
        return ""
    for token in re.split(r"[,;\s]+", str(raw).strip()):
        addr = token.strip()
        if not addr:
            continue
        try:
            validate_email(addr)
            return addr
        except ValidationError:
            continue
    return ""


def is_activity_payment_row(dp: PosReceiptDriverPayment) -> bool:
    """Activity rows carry actual earnings/charges (credit != 0 or debit != 0)."""
    return _q2(dp.credit) != ZERO or _q2(dp.debit) != ZERO


def is_clearing_payment_row(dp: PosReceiptDriverPayment) -> bool:
    """Clearing rows settle the receipt balance (payment != 0 and empty note)."""
    return (
        _q2(dp.credit) == ZERO
        and _q2(dp.debit) == ZERO
        and _q2(dp.payment) != ZERO
        and not (dp.note or "").strip()
    )


def is_curb_credit_or_adjustment(cc: PosReceiptCcTran | None) -> bool:
    """
    Classify a CC row as Curb Credit / Adjustment when:
    - Missing CC child row (`cc is None`), OR
    - `cctype_id == 10`, OR
    - `app_code` starts with `cur` (case-insensitive), OR
    - `cr_number` starts with `x` (case-insensitive).
    """
    if cc is None:
        return True
    if cc.cctype_id == 10:
        return True
    if (cc.app_code or "").strip().lower().startswith("cur"):
        return True
    if (cc.cr_number or "").strip().lower().startswith("x"):
        return True
    return False


def _cc_effective_amount(cc: PosReceiptCcTran) -> Decimal:
    paid = _q2(cc.dr_paid_amount)
    if paid != ZERO:
        return paid
    return _q2(cc.amount)


def _is_tax_exptype(exp_id: int, exptype_map: dict[int, PosExpType]) -> bool:
    meta = exptype_map.get(exp_id)
    if meta is None:
        return False
    if meta.receipt in (1, 2, 3, 4, 5):
        name_low = (meta.expense_type or "").lower()
        if any(kw in name_low for kw in ("tax", "mta", "imp", "tif", "cong", "crz", "cbdt", "airport", "surcharge", "health")):
            return True
    name_low = (meta.expense_type or "").lower()
    return any(
        kw in name_low
        for kw in (
            "mta",
            "imptax",
            "tif",
            "improvement",
            "congestion",
            "cbdt",
            "crz",
            "airport fee",
            "airport access",
            "surcharge",
            "ny state tax",
            "tlc tax",
        )
    )


def _standardize_tax_label(raw_name: str) -> str:
    low = (raw_name or "").strip().lower()
    for kw, label in TAX_KEYWORD_LABELS:
        if kw in low:
            return label
    return (raw_name or "Taxes & Surcharges").strip()


def _is_ezpass_exptype(exp_id: int, exptype_map: dict[int, PosExpType]) -> bool:
    if exp_id == EZPASS_EXPTYPE:
        return True
    meta = exptype_map.get(exp_id)
    if meta and ("ezpass" in (meta.expense_type or "").lower() or "e-zpass" in (meta.expense_type or "").lower()):
        return True
    return False


def _is_ticket_exptype(exp_id: int, exptype_map: dict[int, PosExpType]) -> bool:
    if exp_id == TICKET_EXPTYPE:
        return True
    meta = exptype_map.get(exp_id)
    if meta and "ticket" in (meta.expense_type or "").lower():
        return True
    return False


def _driver_display_name(driver: PosDriver | None, driver_id: int) -> str:
    if driver is not None:
        name = driver.full_name or (driver.nickname or "").strip()
        if name:
            return name
    if driver_id:
        return f"Driver #{driver_id}"
    return "Unassigned"


def _fetch_previous_balance_for_receipt(receipt: PosReceipt) -> Decimal:
    """
    Fetch the immediately preceding receipt's ending BALANCE strictly partitioned
    by (taxi_id, driver_id) so a driver switching medallions never inherits
    another medallion's balance.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT balance
            FROM pos_mirror.pos_receipts
            WHERE taxi_id = %s
              AND driver_id = %s
              AND (
                  receipt_date < %s
                  OR (receipt_date = %s AND receipt_id < %s)
              )
            ORDER BY receipt_date DESC, receipt_id DESC
            LIMIT 1
            """,
            [
                receipt.taxi_id,
                receipt.driver_id,
                receipt.receipt_date,
                receipt.receipt_date,
                receipt.receipt_id,
            ],
        )
        row = cur.fetchone()
    return _q2(row[0]) if row and row[0] is not None else ZERO


def _fetch_all_previous_balances(receipt_ids: list[int] | None = None) -> dict[int, Decimal]:
    """
    Compute previous_balance for every non-boundary receipt in 1 SQL window query
    partitioned by (taxi_id, driver_id), including is_boundary_only prior rows.
    """
    sql = """
        WITH ranked AS (
            SELECT
                receipt_id,
                is_boundary_only,
                COALESCE(
                    LAG(balance) OVER (
                        PARTITION BY taxi_id, driver_id
                        ORDER BY receipt_date ASC, receipt_id ASC
                    ),
                    0.00
                ) AS prev_balance
            FROM pos_mirror.pos_receipts
        )
        SELECT receipt_id, prev_balance
        FROM ranked
        WHERE is_boundary_only = FALSE
    """
    params: list[Any] = []
    if receipt_ids:
        sql += " AND receipt_id = ANY(%s)"
        params.append(list(receipt_ids))

    result: dict[int, Decimal] = {}
    with connection.cursor() as cur:
        cur.execute(sql, params)
        for rid, prev_bal in cur.fetchall():
            result[int(rid)] = _q2(prev_bal)
    return result


def _load_receipt_bundle(receipt_id: int) -> dict[str, Any] | None:
    """Load all mirrored rows for a single receipt in a compact, fixed query set."""
    receipt = PosReceipt.objects.filter(receipt_id=receipt_id).first()
    if receipt is None:
        return None

    exptypes = {et.expense_type_id: et for et in PosExpType.objects.all()}
    dps = list(
        PosReceiptDriverPayment.objects.filter(receipt_id=receipt_id).order_by("dr_payment_id")
    )
    cc_trans = list(
        PosReceiptCcTran.objects.filter(receipt_id=receipt_id).order_by("tr_date", "cc_dr_tran_id")
    )
    trip_summaries = list(
        PosReceiptTripSummary.objects.filter(receipt_id=receipt_id).order_by("dr_payment_id", "driver_id")
    )
    ezpass_rows = list(
        PosReceiptEzpass.objects.filter(receipt_id=receipt_id).order_by("tran_date", "ezpass_tran_id")
    )
    ticket_rows = list(
        PosReceiptTicket.objects.filter(receipt_id=receipt_id).order_by("ticket_date", "ticket_id")
    )
    details = list(
        PosReceiptDetail.objects.filter(receipt_id=receipt_id).order_by("receipt_payment_id")
    )
    loans = list(
        PosReceiptLoan.objects.filter(receipt_id=receipt_id).order_by("receipt_loan_id")
    )
    balances = list(
        PosReceiptBalance.objects.filter(receipt_id=receipt_id).order_by("receipt_bal_id")
    )

    driver_ids: set[int] = {receipt.driver_id} if receipt.driver_id else set()
    for dp in dps:
        if dp.driver_id:
            driver_ids.add(dp.driver_id)
    for cc in cc_trans:
        if cc.driver_id:
            driver_ids.add(cc.driver_id)
    for ts in trip_summaries:
        if ts.driver_id:
            driver_ids.add(ts.driver_id)
    for ez in ezpass_rows:
        if ez.driver_id:
            driver_ids.add(ez.driver_id)
    for tk in ticket_rows:
        if tk.driver_id:
            driver_ids.add(tk.driver_id)

    drivers_by_id = {
        d.driver_id: d
        for d in PosDriver.objects.filter(driver_id__in=driver_ids)
    } if driver_ids else {}

    medallion = (
        PosMedallion.objects.filter(taxi_id=receipt.taxi_id).first()
        if receipt.taxi_id
        else None
    )
    if medallion is None and receipt.driver_id in drivers_by_id:
        drv_med = (drivers_by_id[receipt.driver_id].medallion_no or "").strip().upper()
        if drv_med:
            medallion = PosMedallion.objects.filter(medallion_no__iexact=drv_med).order_by("status_id", "-taxi_id").first()

    prev_balance = _fetch_previous_balance_for_receipt(receipt)

    return {
        "receipt": receipt,
        "medallion": medallion,
        "exptypes": exptypes,
        "driver_payments": dps,
        "cc_trans": cc_trans,
        "trip_summaries": trip_summaries,
        "ezpass": ezpass_rows,
        "tickets": ticket_rows,
        "details": details,
        "loans": loans,
        "balances": balances,
        "drivers_by_id": drivers_by_id,
        "previous_balance": prev_balance,
    }


def _analyze_receipt_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """
    Core deterministic reconciliation & attribution engine.
    - Separates Activity rows (`credit != 0 or debit != 0`) vs Clearing rows.
    - Anchors CC earnings on `DRIVERPAYMENT (EXPTYPE = 1093)` LEFT JOIN `CC_DR_TRAN`.
    - Attributes driver via `COALESCE(NULLIF(cc.driver_id, 0), dp.driver_id)` (NEVER filters `dr_prof_lic == '0'`).
    - Evaluates Equations (1) and (2) within $0.01.
    """
    receipt: PosReceipt = bundle["receipt"]
    exptypes: dict[int, PosExpType] = bundle["exptypes"]
    dps: list[PosReceiptDriverPayment] = bundle["driver_payments"]
    cc_trans: list[PosReceiptCcTran] = bundle["cc_trans"]
    trip_summaries: list[PosReceiptTripSummary] = bundle["trip_summaries"]
    ezpass_rows: list[PosReceiptEzpass] = bundle["ezpass"]
    ticket_rows: list[PosReceiptTicket] = bundle["tickets"]
    drivers_by_id: dict[int, PosDriver] = bundle["drivers_by_id"]
    prev_balance: Decimal = _q2(bundle["previous_balance"])

    primary_driver_id = int(receipt.driver_id or 0)
    activity_rows = [dp for dp in dps if is_activity_payment_row(dp)]
    clearing_rows = [dp for dp in dps if is_clearing_payment_row(dp)]

    # Group CC transactions by dr_payment_id
    cc_by_drp: dict[int, list[PosReceiptCcTran]] = defaultdict(list)
    for cc in cc_trans:
        cc_by_drp[int(cc.dr_payment_id)].append(cc)

    # Anchor CC earnings strictly on DRIVERPAYMENT (EXPTYPE = 1093) LEFT JOIN CC_DR_TRAN
    cc_dp_rows = [dp for dp in activity_rows if int(dp.exptype) == CC_EARNINGS_EXPTYPE]
    dp_cc_earnings_sum = sum(
        (_q2(dp.credit) - _q2(dp.debit) for dp in cc_dp_rows),
        ZERO,
    ).quantize(Decimal("0.01"))

    cc_trip_items: list[dict[str, Any]] = []
    curb_credit_items: list[dict[str, Any]] = []

    for dp in cc_dp_rows:
        matched_ccs = cc_by_drp.get(int(dp.dr_payment_id), [])
        if not matched_ccs:
            amt = (_q2(dp.credit) - _q2(dp.debit)).quantize(Decimal("0.01"))
            eff_drv = int(dp.driver_id or primary_driver_id)
            curb_credit_items.append(
                {
                    "dr_payment_id": dp.dr_payment_id,
                    "cc_dr_tran_id": None,
                    "driver_id": eff_drv,
                    "date": dp.dr_payment_date,
                    "date_display": _format_short_datetime(dp.dr_payment_date),
                    "ref_num": f"DP-{dp.dr_payment_id}",
                    "note": (dp.note or "Curb Credit / Adjustment").strip(),
                    "amount": amt,
                    "amount_display": _fmt_currency(amt),
                    "source_tag": "Curb Credit",
                }
            )
            continue

        for cc in matched_ccs:
            eff_drv = int(cc.driver_id) if cc.driver_id else int(dp.driver_id or primary_driver_id)
            amt = _cc_effective_amount(cc)
            if is_curb_credit_or_adjustment(cc):
                ref_num = (cc.trip_num or cc.cr_number or f"CC-{cc.cc_dr_tran_id}").strip()
                note = (cc.note or cc.ehail_name or dp.note or "Curb Credit / Adjustment").strip()
                curb_credit_items.append(
                    {
                        "dr_payment_id": dp.dr_payment_id,
                        "cc_dr_tran_id": cc.cc_dr_tran_id,
                        "driver_id": eff_drv,
                        "date": cc.tr_date or dp.dr_payment_date,
                        "date_display": _format_short_datetime(cc.tr_date or dp.dr_payment_date),
                        "ref_num": ref_num,
                        "note": note,
                        "amount": amt,
                        "amount_display": _fmt_currency(amt),
                        "source_tag": "Curb Credit",
                    }
                )
            else:
                trip_ref = (cc.trip_num or cc.cr_number or str(cc.cc_dr_tran_id)).strip()
                cc_trip_items.append(
                    {
                        "dr_payment_id": dp.dr_payment_id,
                        "cc_dr_tran_id": cc.cc_dr_tran_id,
                        "driver_id": eff_drv,
                        "date": cc.tr_date or dp.dr_payment_date,
                        "date_display": _format_short_datetime(cc.tr_date or dp.dr_payment_date),
                        "trip_num": trip_ref,
                        "card_ref": (cc.cr_number or "").strip(),
                        "ehail_name": (cc.ehail_name or "").strip(),
                        "amount": amt,
                        "amount_display": _fmt_currency(amt),
                        "tolls": _q2(cc.tolls),
                        "tax": _q2(cc.tax),
                        "comm": _q2(cc.comm),
                    }
                )

    cc_trips_total = sum((item["amount"] for item in cc_trip_items), ZERO).quantize(Decimal("0.01"))
    curb_credits_total = sum((item["amount"] for item in curb_credit_items), ZERO).quantize(Decimal("0.01"))
    cc_combined_total = (cc_trips_total + curb_credits_total).quantize(Decimal("0.01"))

    # Equation (1): CC Trips + Curb Credits == SUM(DRIVERPAYMENT EXPTYPE=1093 CREDIT - DEBIT)
    eq1_diff = (cc_combined_total - dp_cc_earnings_sum).quantize(Decimal("0.01"))

    # Equation (2): Previous Balance + SUM(Activity DEBIT - CREDIT) == RECEIPT.PAYMENT + RECEIPT.BALANCE
    activity_net_debit = sum(
        (_q2(dp.debit) - _q2(dp.credit) for dp in activity_rows),
        ZERO,
    ).quantize(Decimal("0.01"))
    eq2_lhs = (prev_balance + activity_net_debit).quantize(Decimal("0.01"))
    eq2_rhs = (_q2(receipt.payment) + _q2(receipt.balance)).quantize(Decimal("0.01"))
    eq2_diff = (eq2_lhs - eq2_rhs).quantize(Decimal("0.01"))

    notes: list[str] = []
    if abs(eq1_diff) > TOLERANCE:
        notes.append(
            f"CC Earnings mismatch: CC Trips ({_fmt_currency(cc_trips_total)}) + "
            f"Curb Credits ({_fmt_currency(curb_credits_total)}) = {_fmt_currency(cc_combined_total)} "
            f"vs DRIVERPAYMENT 1093 ({_fmt_currency(dp_cc_earnings_sum)}), diff {_fmt_currency(eq1_diff)}."
        )
    if abs(eq2_diff) > TOLERANCE:
        notes.append(
            f"Settlement balance mismatch: Prev Bal ({_fmt_currency(prev_balance)}) + "
            f"Activity Net ({_fmt_currency(activity_net_debit)}) = {_fmt_currency(eq2_lhs)} "
            f"vs Payment ({_fmt_currency(receipt.payment)}) + Ending Bal ({_fmt_currency(receipt.balance)}) = {_fmt_currency(eq2_rhs)}, "
            f"diff {_fmt_currency(eq2_diff)}."
        )

    reconciliation_status = (
        StatementRecord.ReconciliationStatus.MISMATCH_HELD
        if notes
        else StatementRecord.ReconciliationStatus.MATCHED
    )
    reconciliation_diff = (
        eq2_diff if abs(eq2_diff) >= abs(eq1_diff) else eq1_diff
    ).quantize(Decimal("0.01"))

    # Total non-CC charges (positive = debit charged to medallion, negative = non-CC credit)
    non_cc_activity_rows = [dp for dp in activity_rows if int(dp.exptype) != CC_EARNINGS_EXPTYPE]
    total_charges = sum(
        (_q2(dp.debit) - _q2(dp.credit) for dp in non_cc_activity_rows),
        ZERO,
    ).quantize(Decimal("0.01"))

    # Period start / end from trip_summaries or CC transactions
    period_dates: list[date] = []
    for ts in trip_summaries:
        for dt_val in (ts.min_pick_time, ts.max_drop_time):
            if dt_val:
                et = to_eastern(dt_val) if dt_val.tzinfo else dt_val.replace(tzinfo=EASTERN_TZ)
                if et and 2000 <= et.year <= 2099:
                    period_dates.append(et.date())
    if not period_dates:
        for item in cc_trip_items + curb_credit_items:
            dt_val = item.get("date")
            if dt_val:
                et = to_eastern(dt_val) if dt_val.tzinfo else dt_val.replace(tzinfo=EASTERN_TZ)
                if et and 2000 <= et.year <= 2099:
                    period_dates.append(et.date())

    period_start = min(period_dates) if period_dates else None
    period_end = max(period_dates) if period_dates else None

    # Identify all drivers participating on this receipt (Primary + any Secondary with activity)
    active_driver_ids: set[int] = set()
    if primary_driver_id:
        active_driver_ids.add(primary_driver_id)
    for item in cc_trip_items:
        if item["driver_id"]:
            active_driver_ids.add(int(item["driver_id"]))
    for item in curb_credit_items:
        if item["driver_id"]:
            active_driver_ids.add(int(item["driver_id"]))
    for ts in trip_summaries:
        if ts.driver_id and (
            ts.total_trip_count > 0
            or _q2(ts.cash_total) != ZERO
            or _q2(ts.mta_tax) != ZERO
            or _q2(ts.imp_surcharge) != ZERO
            or _q2(ts.congestion_surcharge) != ZERO
            or _q2(ts.crz_fee) != ZERO
            or _q2(ts.airport_fee) != ZERO
        ):
            active_driver_ids.add(int(ts.driver_id))
    for ez in ezpass_rows:
        if ez.driver_id:
            active_driver_ids.add(int(ez.driver_id))
    for tk in ticket_rows:
        if tk.driver_id:
            active_driver_ids.add(int(tk.driver_id))
    for dp in non_cc_activity_rows:
        if dp.driver_id and _is_tax_exptype(int(dp.exptype), exptypes):
            active_driver_ids.add(int(dp.driver_id))

    secondary_driver_ids = sorted(did for did in active_driver_ids if did != primary_driver_id and did > 0)

    return {
        "receipt": receipt,
        "primary_driver_id": primary_driver_id,
        "secondary_driver_ids": secondary_driver_ids,
        "driver_count": max(1, (1 if primary_driver_id else 0) + len(secondary_driver_ids)),
        "activity_rows": activity_rows,
        "clearing_rows": clearing_rows,
        "non_cc_activity_rows": non_cc_activity_rows,
        "cc_trip_items": cc_trip_items,
        "curb_credit_items": curb_credit_items,
        "cc_trips_total": cc_trips_total,
        "curb_credits_total": curb_credits_total,
        "cc_earnings_total": dp_cc_earnings_sum,
        "total_charges": total_charges,
        "previous_balance": prev_balance,
        "payment_amount": _q2(receipt.payment),
        "ending_balance": _q2(receipt.balance),
        "net_payout_or_due": (-_q2(receipt.payment) if _q2(receipt.payment) < ZERO else -_q2(receipt.balance)).quantize(Decimal("0.01")),
        "period_start": period_start,
        "period_end": period_end,
        "reconciliation_status": reconciliation_status,
        "reconciliation_diff": reconciliation_diff,
        "reconciliation_notes": " ".join(notes),
        "drivers_by_id": drivers_by_id,
    }


def _collect_driver_tax_breakdown(
    *,
    trip_summaries: list[PosReceiptTripSummary],
    tax_dps: list[PosReceiptDriverPayment],
    exptypes: dict[int, PosExpType],
    primary_driver_id: int,
    drivers_by_id: dict[int, PosDriver],
) -> tuple[dict[int, dict[str, Decimal]], Decimal]:
    """
    Build per-driver tax & surcharge breakdowns using standardized NYC TLC labels.
    Prefers `pos_receipt_trip_summary` per-driver columns when non-zero; falls back
    to `DRIVERPAYMENT` tax rows so receipts without TRIPDATA rows still report exact taxes.
    """
    hack_to_drv: dict[str, int] = {}
    for did, drv in drivers_by_id.items():
        hk = (drv.hack_license or "").strip().upper()
        if hk:
            hack_to_drv[hk] = did

    by_driver: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    summary_total = ZERO

    for ts in trip_summaries:
        did = int(ts.driver_id) if ts.driver_id else hack_to_drv.get((ts.driver_lic or "").strip().upper(), primary_driver_id)
        for field_name, label in TAX_SUMMARY_FIELDS:
            val = _q2(getattr(ts, field_name, ZERO))
            if val != ZERO:
                by_driver[did][label] = (by_driver[did][label] + val).quantize(Decimal("0.01"))
                summary_total = (summary_total + val).quantize(Decimal("0.01"))

    dp_tax_total = sum((_q2(dp.debit) - _q2(dp.credit) for dp in tax_dps), ZERO).quantize(Decimal("0.01"))

    if summary_total == ZERO and dp_tax_total != ZERO:
        for dp in tax_dps:
            did = int(dp.driver_id) if dp.driver_id else primary_driver_id
            amt = (_q2(dp.debit) - _q2(dp.credit)).quantize(Decimal("0.01"))
            if amt == ZERO:
                continue
            meta = exptypes.get(int(dp.exptype))
            raw_label = (meta.expense_type if meta else "") or (dp.note or "")
            label = _standardize_tax_label(raw_label)
            by_driver[did][label] = (by_driver[did][label] + amt).quantize(Decimal("0.01"))
        return by_driver, dp_tax_total

    # If both exist and trip_summary covers part of dp_tax_total, keep exact dp_tax_total reconciled
    return by_driver, (summary_total if dp_tax_total == ZERO else dp_tax_total)


def _collect_driver_cash_summary(
    *,
    trip_summaries: list[PosReceiptTripSummary],
    primary_driver_id: int,
    drivers_by_id: dict[int, PosDriver],
) -> dict[int, dict[str, Any]]:
    hack_to_drv: dict[str, int] = {}
    for did, drv in drivers_by_id.items():
        hk = (drv.hack_license or "").strip().upper()
        if hk:
            hack_to_drv[hk] = did

    out: dict[int, dict[str, Any]] = defaultdict(
        lambda: {"cash_trips": 0, "cash_total": ZERO, "total_trips": 0}
    )
    for ts in trip_summaries:
        did = int(ts.driver_id) if ts.driver_id else hack_to_drv.get((ts.driver_lic or "").strip().upper(), primary_driver_id)
        out[did]["cash_trips"] += int(ts.cash_trip_count or 0)
        out[did]["cash_total"] = (out[did]["cash_total"] + _q2(ts.cash_total)).quantize(Decimal("0.01"))
        out[did]["total_trips"] += int(ts.total_trip_count or 0)
    return out


def build_statement_payload(
    receipt_id: int,
    driver_id: int | None = None,
    role: str = StatementDelivery.RecipientRole.PRIMARY,
) -> dict[str, Any] | None:
    """
    Build a strictly scoped JSON-serializable payload for Typst PDF compilation and email summaries.
    - `PRIMARY`: Full medallion settlement bridge, all-drivers rollup, lease/garage/loans/other,
      Curb credits, taxes, matched + UNASSIGNED tolls/tickets, compliance dates.
    - `SECONDARY`: Strictly `driver_id`'s own CC trips, Curb credits, informational cash,
      own taxes, own matched tolls, and own matched tickets -> Net Driver Credit Card Earnings.
      Contains ZERO lease charges, repairs, loans, deposits, medallion balance, ACH payout,
      UNASSIGNED tolls/tickets, or other drivers' PII/earnings.
    """
    bundle = _load_receipt_bundle(receipt_id)
    if bundle is None:
        return None

    analysis = _analyze_receipt_bundle(bundle)
    receipt: PosReceipt = bundle["receipt"]
    medallion: PosMedallion | None = bundle["medallion"]
    exptypes: dict[int, PosExpType] = bundle["exptypes"]
    drivers_by_id: dict[int, PosDriver] = bundle["drivers_by_id"]
    details: list[PosReceiptDetail] = bundle["details"]
    loans: list[PosReceiptLoan] = bundle["loans"]
    ezpass_rows: list[PosReceiptEzpass] = bundle["ezpass"]
    ticket_rows: list[PosReceiptTicket] = bundle["tickets"]
    trip_summaries: list[PosReceiptTripSummary] = bundle["trip_summaries"]

    norm_role = (role or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    primary_driver_id = analysis["primary_driver_id"]
    target_driver_id = int(driver_id) if driver_id else primary_driver_id
    target_driver = drivers_by_id.get(target_driver_id)

    med_no = (
        (medallion.medallion_no or "").strip().upper()
        if medallion
        else (
            (drivers_by_id.get(primary_driver_id).medallion_no or "").strip().upper()
            if primary_driver_id in drivers_by_id
            else ""
        )
    )
    plate = (medallion.plate or "").strip().upper() if medallion else ""
    vehicle_desc = (
        " ".join(
            p.strip()
            for p in (
                medallion.make_year or "",
                medallion.maker or "",
                medallion.model or "",
            )
            if p and p.strip()
        )
        if medallion
        else ""
    )

    period_label = (
        f"{_format_clean_date(analysis['period_start'])} – {_format_clean_date(analysis['period_end'])}"
        if analysis["period_start"] and analysis["period_end"]
        else _format_clean_date(receipt.receipt_day)
    )

    tax_dps = [dp for dp in analysis["non_cc_activity_rows"] if _is_tax_exptype(int(dp.exptype), exptypes)]
    tax_by_driver, total_taxes_amount = _collect_driver_tax_breakdown(
        trip_summaries=trip_summaries,
        tax_dps=tax_dps,
        exptypes=exptypes,
        primary_driver_id=primary_driver_id,
        drivers_by_id=drivers_by_id,
    )
    cash_by_driver = _collect_driver_cash_summary(
        trip_summaries=trip_summaries,
        primary_driver_id=primary_driver_id,
        drivers_by_id=drivers_by_id,
    )

    # =========================================================================
    # SECONDARY PAYLOAD — STRICT ALLOWLIST ISOLATION (ZERO MEDALLION / OTHER DRIVER DATA)
    # =========================================================================
    if norm_role == StatementDelivery.RecipientRole.SECONDARY:
        own_cc_trips = [t for t in analysis["cc_trip_items"] if int(t["driver_id"]) == target_driver_id]
        own_curb_credits = [c for c in analysis["curb_credit_items"] if int(c["driver_id"]) == target_driver_id]
        own_cc_trips_total = sum((t["amount"] for t in own_cc_trips), ZERO).quantize(Decimal("0.01"))
        own_curb_total = sum((c["amount"] for c in own_curb_credits), ZERO).quantize(Decimal("0.01"))
        own_cc_earnings = (own_cc_trips_total + own_curb_total).quantize(Decimal("0.01"))

        own_tax_map = tax_by_driver.get(target_driver_id, {})
        own_tax_rows = [
            {
                "label": label,
                "amount": str(_q2(amt)),
                "amount_display": _fmt_currency(_q2(amt)),
            }
            for label, amt in own_tax_map.items()
            if _q2(amt) != ZERO
        ]
        own_taxes_total = sum((_q2(amt) for amt in own_tax_map.values()), ZERO).quantize(Decimal("0.01"))

        # Strictly matched tolls/tickets belonging ONLY to target_driver_id (never driver_id == 0 / UNASSIGNED)
        own_ezpass = [
            {
                "date_display": _format_short_datetime(ez.tran_date),
                "plaza": (ez.exit_plaza or ez.exit_lane or "Toll Crossing").strip(),
                "lane": (ez.exit_lane or "").strip(),
                "tag": (ez.tag or "").strip(),
                "amount": str(_q2(ez.toll)),
                "amount_display": _fmt_currency(_q2(ez.toll)),
            }
            for ez in ezpass_rows
            if int(ez.driver_id or 0) == target_driver_id and target_driver_id > 0
        ]
        own_ezpass_total = sum((_q2(ez.toll) for ez in ezpass_rows if int(ez.driver_id or 0) == target_driver_id and target_driver_id > 0), ZERO).quantize(Decimal("0.01"))

        own_tickets = [
            {
                "date_display": _format_clean_date(tk.ticket_date),
                "ticket_num": (tk.ticket_num or "—").strip(),
                "reason": (tk.ticket_reason or tk.note or "Violation / Ticket").strip(),
                "note": (tk.note or "").strip(),
                "amount": str(_q2(tk.amount)),
                "amount_display": _fmt_currency(_q2(tk.amount)),
            }
            for tk in ticket_rows
            if int(tk.driver_id or 0) == target_driver_id and target_driver_id > 0
        ]
        own_tickets_total = sum((_q2(tk.amount) for tk in ticket_rows if int(tk.driver_id or 0) == target_driver_id and target_driver_id > 0), ZERO).quantize(Decimal("0.01"))

        own_cash = cash_by_driver.get(target_driver_id, {"cash_trips": 0, "cash_total": ZERO, "total_trips": 0})
        net_driver_cc_earnings = (own_cc_earnings - own_taxes_total - own_ezpass_total - own_tickets_total).quantize(Decimal("0.01"))

        return {
            "role": "SECONDARY",
            "statement_number": str(receipt.receipt_id),
            "receipt_id": int(receipt.receipt_id),
            "receipt_date_display": _format_clean_date(receipt.receipt_day),
            "period_label": period_label,
            "medallion_no": med_no,
            "plate": plate,
            "driver": {
                "driver_id": target_driver_id,
                "name": _driver_display_name(target_driver, target_driver_id),
                "hack_license": (target_driver.hack_license or "").strip().upper() if target_driver else "",
                "tlc_exp": _format_clean_date(target_driver.tlc_exp if target_driver else None),
                "dmv_exp": _format_clean_date(target_driver.dmv_exp if target_driver else None),
            },
            "hero": {
                "label": "Net Driver Credit Card Earnings",
                "amount": str(net_driver_cc_earnings),
                "amount_display": _fmt_currency(net_driver_cc_earnings),
                "tone": "emerald" if net_driver_cc_earnings >= ZERO else "red",
                "subtitle": "Driver-only credit card earnings less your taxes, surcharges, and matched tolls/tickets.",
            },
            "summary": {
                "cc_trips_count": len(own_cc_trips),
                "cc_trips_total": str(own_cc_trips_total),
                "cc_trips_total_display": _fmt_currency(own_cc_trips_total),
                "curb_credits_count": len(own_curb_credits),
                "curb_credits_total": str(own_curb_total),
                "curb_credits_total_display": _fmt_currency(own_curb_total),
                "cc_earnings_total": str(own_cc_earnings),
                "cc_earnings_total_display": _fmt_currency(own_cc_earnings),
                "taxes_total": str(own_taxes_total),
                "taxes_total_display": _fmt_currency(own_taxes_total),
                "ezpass_total": str(own_ezpass_total),
                "ezpass_total_display": _fmt_currency(own_ezpass_total),
                "tickets_total": str(own_tickets_total),
                "tickets_total_display": _fmt_currency(own_tickets_total),
                "deductions_total": str((own_taxes_total + own_ezpass_total + own_tickets_total).quantize(Decimal("0.01"))),
                "deductions_total_display": _fmt_currency(own_taxes_total + own_ezpass_total + own_tickets_total),
                "net_driver_cc_earnings": str(net_driver_cc_earnings),
                "net_driver_cc_earnings_display": _fmt_currency(net_driver_cc_earnings),
                "cash_trips_count": int(own_cash["cash_trips"]),
                "cash_total": str(_q2(own_cash["cash_total"])),
                "cash_total_display": _fmt_currency(_q2(own_cash["cash_total"])),
                "cash_note": "Kept by Driver — Not Settled by QML",
            },
            "curb_credits": [
                {
                    "date_display": c["date_display"],
                    "ref_num": c["ref_num"],
                    "note": c["note"],
                    "amount": str(c["amount"]),
                    "amount_display": c["amount_display"],
                    "source_tag": c["source_tag"],
                }
                for c in own_curb_credits
            ],
            "taxes": own_tax_rows,
            "ezpass": own_ezpass,
            "tickets": own_tickets,
            "cc_trips": [
                {
                    "date_display": t["date_display"],
                    "trip_num": t["trip_num"],
                    "amount": str(t["amount"]),
                    "amount_display": t["amount_display"],
                }
                for t in own_cc_trips
            ],
            "generated_est": format_est_datetime(timezone.now()),
        }

    # =========================================================================
    # PRIMARY PAYLOAD — FULL MEDALLION SETTLEMENT BRIDGE
    # =========================================================================
    # ACH / Payment settlement metadata from pos_receipt_details
    settlement_details: list[dict[str, Any]] = []
    ach_batch_num = ""
    ach_date_label = ""
    payment_method_label = "ACH Direct Deposit"
    for d in details:
        ptype = (d.payment_type_name or "Settlement").strip()
        if d.dc_batch and not ach_batch_num:
            ach_batch_num = d.dc_batch.strip()
            ach_date_label = _format_clean_date(d.ach_batch_date) if d.ach_batch_date else "Scheduled"
            payment_method_label = ptype or "ACH Direct Deposit"
        elif d.check_num and not ach_batch_num:
            payment_method_label = f"{ptype} #{d.check_num}"
        settlement_details.append(
            {
                "payment_type": ptype,
                "amount": str(_q2(d.amount)),
                "amount_display": _fmt_currency(_q2(d.amount)),
                "dc_batch": (d.dc_batch or "").strip(),
                "ach_date_display": _format_clean_date(d.ach_batch_date) if d.ach_batch_date else ("Scheduled" if d.dc_batch else "—"),
                "ach_status": (d.ach_status or "").strip(),
                "check_num": (d.check_num or "").strip(),
                "memo": (d.memo or "").strip(),
            }
        )

    payment_val = analysis["payment_amount"]
    ending_bal = analysis["ending_balance"]
    prev_bal = analysis["previous_balance"]

    if payment_val < ZERO:
        payout_amt = abs(payment_val)
        hero_label = f"Amount Paid to You ({'ACH' if ach_batch_num or 'ach' in payment_method_label.lower() else payment_method_label})"
        hero_amount_display = _fmt_currency(payout_amt, show_plus=True)
        hero_tone = "emerald"
        hero_subtitle = (
            f"ACH Batch #{ach_batch_num} · {ach_date_label}"
            if ach_batch_num
            else f"{payment_method_label} · Settlement completed"
        )
    elif ending_bal > ZERO:
        hero_label = "Balance Due to QML"
        hero_amount_display = _fmt_currency(-ending_bal)
        hero_tone = "red"
        hero_subtitle = (
            f"Payment received: {_fmt_currency(payment_val)} · Remaining balance due"
            if payment_val > ZERO
            else "Carry-forward balance due to Queens Medallion Leasing"
        )
    elif payment_val > ZERO:
        hero_label = f"Amount Paid to QML ({payment_method_label})"
        hero_amount_display = _fmt_currency(payment_val)
        hero_tone = "slate"
        hero_subtitle = "Settled in full · Ending balance $0.00"
    else:
        hero_label = "Statement Settled"
        hero_amount_display = "$0.00"
        hero_tone = "slate"
        hero_subtitle = "No payout or balance due for this period"

    # Categorize non-CC activity lines cleanly using pos_exptypes.receipt + ord_med_lease
    leasing_items: list[tuple[tuple, dict[str, Any]]] = []
    garage_items: list[dict[str, Any]] = []
    loan_deposit_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []

    loans_by_exptype: dict[int, PosReceiptLoan] = {
        int(ln.expense_type_id): ln for ln in loans
    }

    for dp in analysis["non_cc_activity_rows"]:
        exp_id = int(dp.exptype)
        if _is_tax_exptype(exp_id, exptypes) or _is_ezpass_exptype(exp_id, exptypes) or _is_ticket_exptype(exp_id, exptypes):
            continue
        amt = (_q2(dp.debit) - _q2(dp.credit)).quantize(Decimal("0.01"))
        if amt == ZERO:
            continue
        meta = exptypes.get(exp_id)
        exp_name = (meta.expense_type if meta and meta.expense_type else f"Expense #{exp_id}").strip()
        receipt_grp = meta.receipt if meta else None
        item_dict = {
            "exptype": exp_id,
            "label": exp_name,
            "note": (dp.note or "").strip(),
            "date_display": _format_short_date(dp.dr_payment_date),
            "amount": str(amt),
            "amount_display": _fmt_currency(amt),
        }
        if receipt_grp == 7 or exp_id == 1:
            sort_key = (
                meta.ord_med_lease if (meta and meta.ord_med_lease is not None) else 9999,
                meta.ord if (meta and meta.ord is not None) else 9999,
                exp_id,
            )
            leasing_items.append((sort_key, item_dict))
        elif receipt_grp == 6:
            garage_items.append(item_dict)
        elif receipt_grp in (8, 9, 10, 12):
            ln = loans_by_exptype.get(exp_id)
            if ln is not None:
                item_dict["total_amount_display"] = _fmt_currency(_q2(ln.total_amount))
                item_dict["amount_left_display"] = _fmt_currency(_q2(ln.amount_left))
            loan_deposit_items.append(item_dict)
        else:
            other_items.append(item_dict)

    leasing_items.sort(key=lambda pair: pair[0])
    leasing_list = [pair[1] for pair in leasing_items]

    # Add any receipt_loans rows that did not have a matching activity line (for remaining balance visibility)
    seen_loan_exps = {item["exptype"] for item in loan_deposit_items}
    for ln in loans:
        if int(ln.expense_type_id) not in seen_loan_exps and _q2(ln.amount_left) != ZERO:
            meta = exptypes.get(int(ln.expense_type_id))
            loan_deposit_items.append(
                {
                    "exptype": int(ln.expense_type_id),
                    "label": (meta.expense_type if meta and meta.expense_type else f"Loan #{ln.expense_type_id}").strip(),
                    "note": (ln.note or "Active balance").strip(),
                    "date_display": _format_short_date(ln.date_from),
                    "amount": str(_q2(ln.amount)),
                    "amount_display": _fmt_currency(_q2(ln.amount)),
                    "total_amount_display": _fmt_currency(_q2(ln.total_amount)),
                    "amount_left_display": _fmt_currency(_q2(ln.amount_left)),
                }
            )

    leasing_total = sum((_q2(x["amount"]) for x in leasing_list), ZERO).quantize(Decimal("0.01"))
    garage_total = sum((_q2(x["amount"]) for x in garage_items), ZERO).quantize(Decimal("0.01"))
    loans_total = sum((_q2(x["amount"]) for x in loan_deposit_items if x["exptype"] in seen_loan_exps), ZERO).quantize(Decimal("0.01"))
    other_total = sum((_q2(x["amount"]) for x in other_items), ZERO).quantize(Decimal("0.01"))

    # E-ZPass (Matched + UNASSIGNED inline)
    ezpass_items: list[dict[str, Any]] = []
    for ez in ezpass_rows:
        did = int(ez.driver_id or 0)
        drv = drivers_by_id.get(did) if did else None
        is_unassigned = did == 0
        ezpass_items.append(
            {
                "date_display": _format_short_datetime(ez.tran_date),
                "driver_name": "UNASSIGNED" if is_unassigned else _driver_display_name(drv, did),
                "is_unassigned": is_unassigned,
                "plaza": (ez.exit_plaza or ez.exit_lane or "Toll Crossing").strip(),
                "tag": (ez.tag or "").strip(),
                "amount": str(_q2(ez.toll)),
                "amount_display": _fmt_currency(_q2(ez.toll)),
            }
        )
    ezpass_total = sum((_q2(ez.toll) for ez in ezpass_rows), ZERO).quantize(Decimal("0.01"))
    if ezpass_total == ZERO:
        ezpass_total = sum(
            (_q2(dp.debit) - _q2(dp.credit) for dp in analysis["non_cc_activity_rows"] if _is_ezpass_exptype(int(dp.exptype), exptypes)),
            ZERO,
        ).quantize(Decimal("0.01"))

    # Tickets (Matched + UNASSIGNED inline)
    ticket_items: list[dict[str, Any]] = []
    for tk in ticket_rows:
        did = int(tk.driver_id or 0)
        drv = drivers_by_id.get(did) if did else None
        is_unassigned = did == 0
        ticket_items.append(
            {
                "date_display": _format_clean_date(tk.ticket_date),
                "driver_name": "UNASSIGNED" if is_unassigned else _driver_display_name(drv, did),
                "is_unassigned": is_unassigned,
                "ticket_num": (tk.ticket_num or "—").strip(),
                "reason": (tk.ticket_reason or tk.note or "Ticket").strip(),
                "note": (tk.note or "").strip(),
                "amount": str(_q2(tk.amount)),
                "amount_display": _fmt_currency(_q2(tk.amount)),
            }
        )
    tickets_total = sum((_q2(tk.amount) for tk in ticket_rows), ZERO).quantize(Decimal("0.01"))
    if tickets_total == ZERO:
        tickets_total = sum(
            (_q2(dp.debit) - _q2(dp.credit) for dp in analysis["non_cc_activity_rows"] if _is_ticket_exptype(int(dp.exptype), exptypes)),
            ZERO,
        ).quantize(Decimal("0.01"))

    # All-Drivers Rollup Table
    ordered_driver_ids = ([primary_driver_id] if primary_driver_id else []) + analysis["secondary_driver_ids"]
    driver_rollup: list[dict[str, Any]] = []
    taxes_by_driver_rows: list[dict[str, Any]] = []

    for did in ordered_driver_ids:
        drv = drivers_by_id.get(did)
        d_name = _driver_display_name(drv, did)
        d_hack = (drv.hack_license or "").strip().upper() if drv else ""
        d_role = "Primary" if did == primary_driver_id else "Secondary"

        d_cc_trips = [t for t in analysis["cc_trip_items"] if int(t["driver_id"]) == did]
        d_curb = [c for c in analysis["curb_credit_items"] if int(c["driver_id"]) == did]
        d_cc_amt = sum((t["amount"] for t in d_cc_trips), ZERO).quantize(Decimal("0.01"))
        d_curb_amt = sum((c["amount"] for c in d_curb), ZERO).quantize(Decimal("0.01"))
        d_cc_total = (d_cc_amt + d_curb_amt).quantize(Decimal("0.01"))

        d_tax_map = tax_by_driver.get(did, {})
        d_tax_total = sum((_q2(v) for v in d_tax_map.values()), ZERO).quantize(Decimal("0.01"))
        d_ez_total = sum((_q2(ez.toll) for ez in ezpass_rows if int(ez.driver_id or 0) == did), ZERO).quantize(Decimal("0.01"))
        d_tk_total = sum((_q2(tk.amount) for tk in ticket_rows if int(tk.driver_id or 0) == did), ZERO).quantize(Decimal("0.01"))
        d_cash = cash_by_driver.get(did, {"cash_trips": 0, "cash_total": ZERO, "total_trips": 0})
        d_net = (d_cc_total - d_tax_total - d_ez_total - d_tk_total).quantize(Decimal("0.01"))

        driver_rollup.append(
            {
                "driver_id": did,
                "name": d_name,
                "hack_license": d_hack,
                "role": d_role,
                "cc_trips_count": len(d_cc_trips),
                "cc_trips_display": _fmt_currency(d_cc_amt),
                "curb_credits_display": _fmt_currency(d_curb_amt),
                "cc_total_display": _fmt_currency(d_cc_total),
                "taxes_display": _fmt_currency(d_tax_total),
                "tolls_tickets_display": _fmt_currency(d_ez_total + d_tk_total),
                "cash_trips": int(d_cash["cash_trips"]),
                "cash_total_display": _fmt_currency(_q2(d_cash["cash_total"])),
                "net_display": _fmt_currency(d_net),
            }
        )

        if d_tax_map:
            taxes_by_driver_rows.append(
                {
                    "driver_name": d_name,
                    "hack_license": d_hack,
                    "role": d_role,
                    "items": [
                        {
                            "label": lbl,
                            "amount": str(_q2(amt)),
                            "amount_display": _fmt_currency(_q2(amt)),
                        }
                        for lbl, amt in d_tax_map.items()
                        if _q2(amt) != ZERO
                    ],
                    "subtotal_display": _fmt_currency(d_tax_total),
                }
            )

    primary_driver = drivers_by_id.get(primary_driver_id)
    compliance = {
        "driver_tlc_exp": _format_clean_date(primary_driver.tlc_exp if primary_driver else None),
        "driver_dmv_exp": _format_clean_date(primary_driver.dmv_exp if primary_driver else None),
        "med_tlc_insp": _format_clean_date(
            (medallion.tlc_inspection_date or medallion.tlc_inspection) if medallion else None
        ),
        "med_mile_run": _format_clean_date(
            (medallion.mile_run_date or medallion.mile_run) if medallion else None
        ),
        "med_state_insp": _format_clean_date(
            (medallion.state_inspection_date or medallion.state_inspection) if medallion else None
        ),
    }

    return {
        "role": "PRIMARY",
        "statement_number": str(receipt.receipt_id),
        "receipt_id": int(receipt.receipt_id),
        "receipt_date_display": _format_clean_date(receipt.receipt_day),
        "period_label": period_label,
        "medallion_no": med_no,
        "plate": plate,
        "vehicle_desc": vehicle_desc,
        "driver": {
            "driver_id": primary_driver_id,
            "name": _driver_display_name(primary_driver, primary_driver_id),
            "hack_license": (primary_driver.hack_license or "").strip().upper() if primary_driver else "",
            "lease_type": (primary_driver.lease_type_txt or "").strip() if primary_driver else "",
        },
        "compliance": compliance,
        "reconciliation": {
            "status": analysis["reconciliation_status"],
            "diff": str(analysis["reconciliation_diff"]),
            "notes": analysis["reconciliation_notes"],
        },
        "hero": {
            "label": hero_label,
            "amount_display": hero_amount_display,
            "tone": hero_tone,
            "subtitle": hero_subtitle,
            "ach_batch": ach_batch_num,
            "ach_date": ach_date_label,
        },
        "bridge": {
            "cc_trips_count": len(analysis["cc_trip_items"]),
            "cc_trips_total": str(analysis["cc_trips_total"]),
            "cc_trips_total_display": _fmt_currency(analysis["cc_trips_total"]),
            "curb_credits_count": len(analysis["curb_credit_items"]),
            "curb_credits_total": str(analysis["curb_credits_total"]),
            "curb_credits_total_display": _fmt_currency(analysis["curb_credits_total"]),
            "cc_earnings_total": str(analysis["cc_earnings_total"]),
            "cc_earnings_total_display": _fmt_currency(analysis["cc_earnings_total"]),
            "taxes_total_display": _fmt_currency(total_taxes_amount),
            "leasing_total_display": _fmt_currency(leasing_total),
            "garage_total_display": _fmt_currency(garage_total),
            "loans_total_display": _fmt_currency(loans_total),
            "other_total_display": _fmt_currency(other_total),
            "ezpass_total_display": _fmt_currency(ezpass_total),
            "tickets_total_display": _fmt_currency(tickets_total),
            "total_charges": str(analysis["total_charges"]),
            "total_charges_display": _fmt_currency(analysis["total_charges"]),
            "previous_balance": str(prev_bal),
            "previous_balance_display": _fmt_currency(prev_bal),
            "payment_amount": str(payment_val),
            "payment_amount_display": _fmt_currency(payment_val),
            "ending_balance": str(ending_bal),
            "ending_balance_display": _fmt_currency(ending_bal),
        },
        "settlement_details": settlement_details,
        "driver_rollup": driver_rollup,
        "curb_credits": [
            {
                "date_display": c["date_display"],
                "driver_name": _driver_display_name(drivers_by_id.get(c["driver_id"]), c["driver_id"]),
                "ref_num": c["ref_num"],
                "note": c["note"],
                "amount": str(c["amount"]),
                "amount_display": c["amount_display"],
                "source_tag": c["source_tag"],
            }
            for c in analysis["curb_credit_items"]
        ],
        "taxes_by_driver": taxes_by_driver_rows,
        "taxes_total_display": _fmt_currency(total_taxes_amount),
        "leasing_items": leasing_list,
        "leasing_total_display": _fmt_currency(leasing_total),
        "garage_items": garage_items,
        "garage_total_display": _fmt_currency(garage_total),
        "loan_deposit_items": loan_deposit_items,
        "loans_total_display": _fmt_currency(loans_total),
        "other_items": other_items,
        "other_total_display": _fmt_currency(other_total),
        "ezpass": ezpass_items,
        "ezpass_total_display": _fmt_currency(ezpass_total),
        "tickets": ticket_items,
        "tickets_total_display": _fmt_currency(tickets_total),
        "cc_trips": [
            {
                "date_display": t["date_display"],
                "driver_name": _driver_display_name(drivers_by_id.get(t["driver_id"]), t["driver_id"]),
                "trip_num": t["trip_num"],
                "amount": str(t["amount"]),
                "amount_display": t["amount_display"],
            }
            for t in analysis["cc_trip_items"]
        ],
        "secondary_driver_ids": analysis["secondary_driver_ids"],
        "generated_est": format_est_datetime(timezone.now()),
    }


def _send_mismatch_alert_email(records: list[StatementRecord], cfg: StatementSettings) -> int:
    """Send 1 consolidated deduplicated mismatch alert via SmtpSettings (kosta@qmltaxi.com)."""
    if not records:
        return 0
    recipients = parse_email_list(cfg.mismatch_alert_recipients)
    if not recipients:
        return 0

    from apps.notifications.models import SmtpSettings
    from apps.notifications.services import send_configured_email

    smtp_cfg = SmtpSettings.get_solo()
    if not smtp_cfg.master_enabled or not smtp_cfg.is_configured:
        return 0

    subject = (
        f"[Fleet 2.0 Statements] {len(records)} Statement Reconciliation "
        f"Mismatch{'es' if len(records) != 1 else ''} Held"
    )
    lines = [
        "The following Weekly Statements failed penny-exact reconciliation and are HELD from auto-send:",
        "",
    ]
    rows_html = []
    for rec in records:
        lines.append(
            f"  - Receipt #{rec.receipt_id} | {rec.medallion_no or 'N/A'} | {rec.receipt_date} | "
            f"Diff: {_fmt_currency(rec.reconciliation_diff)} | {rec.reconciliation_notes}"
        )
        rows_html.append(
            "<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;font-family:monospace;font-weight:700;'>#{rec.receipt_id}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;font-family:monospace;'>{rec.medallion_no or '—'}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{rec.receipt_date}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;color:#b91c1c;font-weight:700;'>{_fmt_currency(rec.reconciliation_diff)}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;font-size:12px;color:#475569;'>{rec.reconciliation_notes}</td>"
            "</tr>"
        )
    text_body = "\n".join(lines)
    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;max-width:760px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 8px;color:#991b1b;'>Weekly Statement Reconciliation Mismatch Held</h2>"
        "<p style='margin:0 0 14px;font-size:13px;color:#475569;'>"
        "Auto-send has been blocked for the statement(s) below. Inspect Bekman's receipt entries before manual release."
        "</p>"
        "<table style='width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e2e8f0;'>"
        "<thead><tr style='background:#f8fafc;text-align:left;color:#475569;'>"
        "<th style='padding:8px;border-bottom:1px solid #e2e8f0;'>Receipt</th>"
        "<th style='padding:8px;border-bottom:1px solid #e2e8f0;'>Medallion</th>"
        "<th style='padding:8px;border-bottom:1px solid #e2e8f0;'>Date</th>"
        "<th style='padding:8px;border-bottom:1px solid #e2e8f0;'>Diff</th>"
        "<th style='padding:8px;border-bottom:1px solid #e2e8f0;'>Details</th>"
        "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table></body></html>"
    )
    try:
        send_configured_email(
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            recipients=recipients,
            smtp_config=smtp_cfg,
        )
        return len(records)
    except Exception:  # noqa: BLE001
        logger.exception("Failed sending statement mismatch alert email.")
        return 0


def reconcile_statements(
    *,
    receipt_ids: list[int] | None = None,
    send_mismatch_alerts: bool = True,
) -> dict[str, Any]:
    """
    Reconcile mirrored non-boundary `pos_receipts` into `StatementRecord` rows.
    Hooked into `sync_mirror_downstream`. Gracefully skips if mirror tables are not yet provisioned.
    """
    try:
        qs = PosReceipt.objects.filter(is_boundary_only=False).order_by("receipt_day", "receipt_id")
        if receipt_ids:
            qs = qs.filter(receipt_id__in=receipt_ids)
        receipts = list(qs)
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:120]}

    if not receipts:
        return {
            "skipped": False,
            "processed": 0,
            "created": 0,
            "updated": 0,
            "matched": 0,
            "held": 0,
            "alerts_sent": 0,
        }

    target_rids = [int(r.receipt_id) for r in receipts]
    prev_bal_map = _fetch_all_previous_balances(target_rids)
    exptypes = {et.expense_type_id: et for et in PosExpType.objects.all()}

    dps_by_rid: dict[int, list[PosReceiptDriverPayment]] = defaultdict(list)
    for dp in PosReceiptDriverPayment.objects.filter(receipt_id__in=target_rids).order_by("dr_payment_id"):
        dps_by_rid[int(dp.receipt_id)].append(dp)

    cc_by_rid: dict[int, list[PosReceiptCcTran]] = defaultdict(list)
    for cc in PosReceiptCcTran.objects.filter(receipt_id__in=target_rids).order_by("tr_date", "cc_dr_tran_id"):
        cc_by_rid[int(cc.receipt_id)].append(cc)

    trips_by_rid: dict[int, list[PosReceiptTripSummary]] = defaultdict(list)
    for ts in PosReceiptTripSummary.objects.filter(receipt_id__in=target_rids):
        trips_by_rid[int(ts.receipt_id)].append(ts)

    ez_by_rid: dict[int, list[PosReceiptEzpass]] = defaultdict(list)
    for ez in PosReceiptEzpass.objects.filter(receipt_id__in=target_rids):
        ez_by_rid[int(ez.receipt_id)].append(ez)

    tk_by_rid: dict[int, list[PosReceiptTicket]] = defaultdict(list)
    for tk in PosReceiptTicket.objects.filter(receipt_id__in=target_rids):
        tk_by_rid[int(tk.receipt_id)].append(tk)

    # Bulk-load involved drivers & medallions
    all_driver_ids: set[int] = set()
    all_taxi_ids: set[int] = set()
    for r in receipts:
        if r.driver_id:
            all_driver_ids.add(int(r.driver_id))
        if r.taxi_id:
            all_taxi_ids.add(int(r.taxi_id))
    for rid in target_rids:
        for dp in dps_by_rid[rid]:
            if dp.driver_id:
                all_driver_ids.add(int(dp.driver_id))
        for cc in cc_by_rid[rid]:
            if cc.driver_id:
                all_driver_ids.add(int(cc.driver_id))

    drivers_by_id = (
        {d.driver_id: d for d in PosDriver.objects.filter(driver_id__in=all_driver_ids)}
        if all_driver_ids
        else {}
    )
    meds_by_taxi = (
        {m.taxi_id: m for m in PosMedallion.objects.filter(taxi_id__in=all_taxi_ids)}
        if all_taxi_ids
        else {}
    )
    existing_records = {
        rec.receipt_id: rec
        for rec in StatementRecord.objects.filter(receipt_id__in=target_rids)
    }

    created = 0
    updated = 0
    matched = 0
    held = 0
    newly_held: list[StatementRecord] = []
    now = timezone.now()

    with transaction.atomic():
        for r in receipts:
            rid = int(r.receipt_id)
            med = meds_by_taxi.get(int(r.taxi_id)) if r.taxi_id else None
            primary_drv = drivers_by_id.get(int(r.driver_id)) if r.driver_id else None
            med_no = (
                (med.medallion_no or "").strip().upper()
                if med
                else ((primary_drv.medallion_no or "").strip().upper() if primary_drv else "")
            )

            bundle = {
                "receipt": r,
                "medallion": med,
                "exptypes": exptypes,
                "driver_payments": dps_by_rid[rid],
                "cc_trans": cc_by_rid[rid],
                "trip_summaries": trips_by_rid[rid],
                "ezpass": ez_by_rid[rid],
                "tickets": tk_by_rid[rid],
                "details": [],
                "loans": [],
                "balances": [],
                "drivers_by_id": drivers_by_id,
                "previous_balance": prev_bal_map.get(rid, ZERO),
            }
            analysis = _analyze_receipt_bundle(bundle)

            is_held = analysis["reconciliation_status"] == StatementRecord.ReconciliationStatus.MISMATCH_HELD
            if is_held:
                held += 1
            else:
                matched += 1

            defaults = {
                "medallion_no": med_no,
                "taxi_id": r.taxi_id or None,
                "primary_driver_id": analysis["primary_driver_id"],
                "primary_driver_name": _driver_display_name(primary_drv, analysis["primary_driver_id"]),
                "primary_driver_hack": (primary_drv.hack_license or "").strip().upper() if primary_drv else "",
                "receipt_date": r.receipt_day,
                "period_start": analysis["period_start"],
                "period_end": analysis["period_end"],
                "previous_balance": analysis["previous_balance"],
                "cc_trips_total": analysis["cc_trips_total"],
                "curb_credits_total": analysis["curb_credits_total"],
                "cc_earnings_total": analysis["cc_earnings_total"],
                "total_charges": analysis["total_charges"],
                "net_payout_or_due": analysis["net_payout_or_due"],
                "payment_amount": analysis["payment_amount"],
                "ending_balance": analysis["ending_balance"],
                "reconciliation_status": analysis["reconciliation_status"],
                "reconciliation_diff": analysis["reconciliation_diff"],
                "reconciliation_notes": analysis["reconciliation_notes"],
                "driver_count": analysis["driver_count"],
            }

            existing = existing_records.get(rid)
            if existing is None:
                rec = StatementRecord.objects.create(receipt_id=rid, **defaults)
                created += 1
                if is_held:
                    newly_held.append(rec)
            else:
                changed_fields = []
                for fname, new_val in defaults.items():
                    if getattr(existing, fname) != new_val:
                        setattr(existing, fname, new_val)
                        changed_fields.append(fname)
                if not is_held and existing.mismatch_alert_sent_at is not None:
                    existing.mismatch_alert_sent_at = None
                    changed_fields.append("mismatch_alert_sent_at")
                if changed_fields:
                    changed_fields.append("reconciled_at")
                    existing.save(update_fields=changed_fields)
                    updated += 1
                if is_held and existing.mismatch_alert_sent_at is None:
                    newly_held.append(existing)

    alerts_sent = 0
    if send_mismatch_alerts and newly_held:
        cfg = StatementSettings.get_solo()
        alerts_sent = _send_mismatch_alert_email(newly_held, cfg)
        if alerts_sent > 0:
            StatementRecord.objects.filter(
                pk__in=[r.pk for r in newly_held]
            ).update(mismatch_alert_sent_at=now)

    if created > 0 or updated > 0:
        invalidate_statements_cache()

    return {
        "skipped": False,
        "processed": len(receipts),
        "created": created,
        "updated": updated,
        "matched": matched,
        "held": held,
        "alerts_sent": alerts_sent,
    }


def list_statement_participants(receipt_id: int) -> list[dict[str, Any]]:
    """Return Primary + Secondary driver recipients (with resolved email) for a receipt."""
    bundle = _load_receipt_bundle(receipt_id)
    if bundle is None:
        return []
    analysis = _analyze_receipt_bundle(bundle)
    drivers_by_id: dict[int, PosDriver] = bundle["drivers_by_id"]

    participants: list[dict[str, Any]] = []
    primary_id = analysis["primary_driver_id"]
    if primary_id:
        drv = drivers_by_id.get(primary_id)
        participants.append(
            {
                "driver_id": primary_id,
                "driver_name": _driver_display_name(drv, primary_id),
                "driver_hack": (drv.hack_license or "").strip().upper() if drv else "",
                "recipient_role": StatementDelivery.RecipientRole.PRIMARY,
                "email": _clean_valid_email(drv.email if drv else ""),
            }
        )

    for sec_id in analysis["secondary_driver_ids"]:
        drv = drivers_by_id.get(sec_id)
        participants.append(
            {
                "driver_id": sec_id,
                "driver_name": _driver_display_name(drv, sec_id),
                "driver_hack": (drv.hack_license or "").strip().upper() if drv else "",
                "recipient_role": StatementDelivery.RecipientRole.SECONDARY,
                "email": _clean_valid_email(drv.email if drv else ""),
            }
        )
    return participants
