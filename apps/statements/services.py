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
from django.db.models import Q
from django.db.models.functions import Trim, Upper
from django.utils import timezone

from apps.core.cache_utils import invalidate_statements_cache
from apps.core.time_utils import EASTERN_TZ, format_est_datetime, to_eastern
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverPreset,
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
    PosSavingsTransaction,
)
from apps.savings.services import (
    ACTIVE_SAVINGS_DRIVER_STATUS_IDS,
    SAVINGS_EXPENSE_TYPE_ID,
    normalize_to_weekly_amount,
)
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
TOLERANCE = Decimal("0.01")

CC_EARNINGS_EXPTYPE = 1093
EZPASS_EXPTYPE = 5
TICKET_EXPTYPE = 67
QML_SUPPORT_CONTACT = "Office (718) 784-9292 · Text (917) 310-0331"

# Explicit Bekman's statutory tax/surcharge EXPTYPE IDs -> Trip Summary column bucket
TAX_BUCKET_BY_EXPTYPE: dict[int, str] = {
    9: "mta_tax",
    86: "imp_surcharge",
    1092: "congestion_surcharge",
    1098: "crz_fee",
    1102: "airport_fee",
}
TAX_EXPTYPE_IDS = frozenset(TAX_BUCKET_BY_EXPTYPE.keys())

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
        dec = val.quantize(Decimal("0.01"))
    else:
        dec = Decimal(str(val)).quantize(Decimal("0.01"))
    # Eliminate negative zero (-0.00) everywhere
    return ZERO if dec == ZERO else dec


def _fmt_currency(val: Decimal, *, show_plus: bool = False) -> str:
    dec = _q2(val)
    if dec == ZERO:
        return "$0.00"
    if dec < ZERO:
        return f"-${abs(dec):,.2f}"
    if show_plus:
        return f"+${dec:,.2f}"
    return f"${dec:,.2f}"


def _fmt_bridge_charge(charge_amt: Decimal) -> tuple[str, str]:
    """
    Format a QML-perspective charge (`debit - credit`) in driver-perspective:
    - Exact zero -> ("$0.00", "slate") (never "-$0.00")
    - Positive charge/deduction -> ("-$X.XX", "slate")
    - Negative charge (credit/reimbursement) -> ("+$X.XX", "emerald") (never "--$X.XX")
    """
    dec = _q2(charge_amt)
    if dec == ZERO:
        return "$0.00", "slate"
    if dec > ZERO:
        return f"-${dec:,.2f}", "slate"
    return f"+${abs(dec):,.2f}", "emerald"


def _fmt_driver_signed(val: Decimal) -> tuple[str, str]:
    """Format a driver-perspective signed amount (+ = favorable emerald, - = owed red, 0 = $0.00)."""
    dec = _q2(val)
    if dec == ZERO:
        return "$0.00", "slate"
    if dec > ZERO:
        return f"+${dec:,.2f}", "emerald"
    return f"-${abs(dec):,.2f}", "red"


def _to_valid_date(val: date | datetime | None) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = et.date() if et else val.date()
    else:
        d = val
    if d.year < 1950 or d.year > 2099:
        return None
    return d


def _evaluate_compliance_date(
    val: date | datetime | None,
    as_of_date: date | None,
) -> dict[str, Any]:
    """Compare a compliance date against `receipt_date` -> EXPIRED (<0d), DUE SOON (0..30d), or OK."""
    d = _to_valid_date(val)
    if d is None:
        return {
            "date_display": "—",
            "status": "NONE",
            "badge": "",
            "days_left": None,
        }
    date_disp = f"{d.strftime('%b')} {d.day}, {d.year}"
    if as_of_date is None:
        return {
            "date_display": date_disp,
            "status": "OK",
            "badge": "",
            "days_left": None,
        }
    delta = (d - as_of_date).days
    if delta < 0:
        return {
            "date_display": date_disp,
            "status": "EXPIRED",
            "badge": "EXPIRED",
            "days_left": delta,
        }
    if delta <= 30:
        return {
            "date_display": date_disp,
            "status": "DUE_SOON",
            "badge": "DUE SOON",
            "days_left": delta,
        }
    return {
        "date_display": date_disp,
        "status": "OK",
        "badge": "",
        "days_left": delta,
    }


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


def is_curb_source(cc: PosReceiptCcTran | None) -> bool:
    """Tag a CC_DR_TRAN trip as Curb (Way2Ride / cur000 / cctype 10) vs regular Meter."""
    if cc is None:
        return False
    if cc.cctype_id == 10:
        return True
    if (cc.app_code or "").strip().lower().startswith("cur"):
        return True
    if (cc.cr_number or "").strip().lower().startswith("x"):
        return True
    if getattr(cc, "ehail", False):
        return True
    ehail_low = (cc.ehail_name or "").strip().lower()
    if "curb" in ehail_low or "way2ride" in ehail_low:
        return True
    return False


def is_curb_credit_or_adjustment(cc: PosReceiptCcTran | None) -> bool:
    """Only treat EXPTYPE=1093 rows with NO CC_DR_TRAN child (`cc is None`) as inline CC Adjustments."""
    return cc is None


def _cc_effective_amount(cc: PosReceiptCcTran) -> Decimal:
    paid = _q2(cc.dr_paid_amount)
    if paid != ZERO:
        return paid
    return _q2(cc.amount)


def _is_tax_exptype(exp_id: int, exptype_map: dict[int, PosExpType]) -> bool:
    if exp_id in TAX_EXPTYPE_IDS:
        return True
    meta = exptype_map.get(exp_id)
    if meta is None:
        return False
    name_low = (meta.expense_type or "").lower()
    if meta.receipt in (1, 2, 3, 4, 5):
        if any(kw in name_low for kw in ("tax", "mta", "imp", "tif", "cong", "crz", "cbdt", "airport", "surcharge", "health")):
            return True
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


def _map_tax_bucket(exp_id: int, exptype_map: dict[int, PosExpType], fallback_note: str = "") -> str | None:
    """Map a Bekman's tax EXPTYPE to one of the 5 statutory Trip Summary fee columns."""
    if exp_id in TAX_BUCKET_BY_EXPTYPE:
        return TAX_BUCKET_BY_EXPTYPE[exp_id]
    meta = exptype_map.get(exp_id)
    text = f"{meta.expense_type if meta else ''} {fallback_note or ''}".strip().lower()
    if "mta" in text:
        return "mta_tax"
    if any(k in text for k in ("imptax", "imp", "tif", "improvement")):
        return "imp_surcharge"
    if any(k in text for k in ("cbdt", "crz", "congrelief", "congestion relief")):
        return "crz_fee"
    if "congestion" in text or "health" in text:
        return "congestion_surcharge"
    if "airport" in text:
        return "airport_fee"
    return None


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


def _fetch_previous_balance_for_receipt(receipt: PosReceipt) -> dict[str, Any]:
    """
    Fetch the immediately preceding receipt's (receipt_id, receipt_day, balance)
    strictly partitioned by (taxi_id, driver_id) so a driver switching medallions
    never inherits another medallion's balance.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT receipt_id, receipt_day, balance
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
    if not row:
        return {"receipt_id": None, "receipt_day": None, "balance": ZERO}
    return {
        "receipt_id": int(row[0]) if row[0] is not None else None,
        "receipt_day": row[1],
        "balance": _q2(row[2]),
    }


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

    prev_info = _fetch_previous_balance_for_receipt(receipt)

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
        "previous_balance": prev_info["balance"],
        "prev_receipt_id": prev_info["receipt_id"],
        "prev_receipt_day": prev_info["receipt_day"],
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
            # Inline CC Adjustment ONLY when EXPTYPE=1093 has no CC_DR_TRAN child row at all
            amt = _q2(_q2(dp.credit) - _q2(dp.debit))
            eff_drv = int(dp.driver_id or primary_driver_id)
            curb_credit_items.append(
                {
                    "dr_payment_id": dp.dr_payment_id,
                    "cc_dr_tran_id": None,
                    "driver_id": eff_drv,
                    "date": dp.dr_payment_date,
                    "date_display": _format_short_datetime(dp.dr_payment_date),
                    "trip_num": f"DP-{dp.dr_payment_id}",
                    "ref_num": f"DP-{dp.dr_payment_id}",
                    "note": (dp.note or "CC Adjustment").strip(),
                    "amount": amt,
                    "amount_display": _fmt_currency(amt),
                    "source": "CC Adj",
                    "source_tag": "CC Adj",
                }
            )
            continue

        for cc in matched_ccs:
            eff_drv = int(cc.driver_id) if cc.driver_id else int(dp.driver_id or primary_driver_id)
            amt = _cc_effective_amount(cc)
            trip_ref = (cc.trip_num or cc.cr_number or str(cc.cc_dr_tran_id)).strip()
            source_label = "Curb" if is_curb_source(cc) else "Meter"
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
                    "source": source_label,
                    "amount": amt,
                    "amount_display": _fmt_currency(amt),
                    "tolls": _q2(cc.tolls),
                    "tax": _q2(cc.tax),
                    "comm": _q2(cc.comm),
                }
            )

    # Sort unified CC trips chronologically (preserving stable order by cc_dr_tran_id)
    cc_trip_items.sort(
        key=lambda item: (
            item["date"].timestamp() if isinstance(item.get("date"), datetime) else 0.0,
            int(item.get("cc_dr_tran_id") or 0),
        )
    )

    cc_trips_total = _q2(sum((item["amount"] for item in cc_trip_items), ZERO))
    curb_credits_total = _q2(sum((item["amount"] for item in curb_credit_items), ZERO))
    cc_combined_total = _q2(cc_trips_total + curb_credits_total)

    # Equation (1): Unified CC Trips (+ inline CC Adjustments if cc is None) == SUM(DRIVERPAYMENT EXPTYPE=1093 CREDIT - DEBIT)
    eq1_diff = _q2(cc_combined_total - dp_cc_earnings_sum)

    # Equation (2): Bekman's RECEIPT.BALANCE is driver-perspective (<0 owed to QML, >0 credit held for driver),
    # while DRIVERPAYMENT (DEBIT - CREDIT) and RECEIPT.PAYMENT are QML-receivable perspective.
    # Convert balances to QML-owed perspective before reconciling:
    prev_owed = _q2(-prev_balance)
    end_owed = _q2(-_q2(receipt.balance))
    activity_net_debit = _q2(
        sum((_q2(dp.debit) - _q2(dp.credit) for dp in activity_rows), ZERO)
    )
    eq2_lhs = _q2(prev_owed + activity_net_debit)
    eq2_rhs = _q2(_q2(receipt.payment) + end_owed)
    eq2_diff = _q2(eq2_lhs - eq2_rhs)

    notes: list[str] = []
    if abs(eq1_diff) > TOLERANCE:
        notes.append(
            f"CC Earnings mismatch: CC Trips ({_fmt_currency(cc_trips_total)}) + "
            f"CC Adjustments ({_fmt_currency(curb_credits_total)}) = {_fmt_currency(cc_combined_total)} "
            f"vs DRIVERPAYMENT 1093 ({_fmt_currency(dp_cc_earnings_sum)}), diff {_fmt_currency(eq1_diff)}."
        )
    if abs(eq2_diff) > TOLERANCE:
        notes.append(
            f"Settlement balance mismatch: Prev Owed ({_fmt_currency(prev_owed)}) + "
            f"Activity Net ({_fmt_currency(activity_net_debit)}) = {_fmt_currency(eq2_lhs)} "
            f"vs Payment ({_fmt_currency(receipt.payment)}) + Ending Owed ({_fmt_currency(end_owed)}) = {_fmt_currency(eq2_rhs)}, "
            f"diff {_fmt_currency(eq2_diff)}."
        )

    reconciliation_status = (
        StatementRecord.ReconciliationStatus.MISMATCH_HELD
        if notes
        else StatementRecord.ReconciliationStatus.MATCHED
    )
    reconciliation_diff = _q2(
        eq2_diff if abs(eq2_diff) >= abs(eq1_diff) else eq1_diff
    )

    # Total non-CC charges (positive = debit charged to medallion, negative = non-CC credit)
    non_cc_activity_rows = [dp for dp in activity_rows if int(dp.exptype) != CC_EARNINGS_EXPTYPE]
    total_charges = _q2(
        sum((_q2(dp.debit) - _q2(dp.credit) for dp in non_cc_activity_rows), ZERO)
    )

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

    payment_dec = _q2(receipt.payment)
    ending_dec = _q2(receipt.balance)
    if ending_dec != ZERO:
        net_payout_or_due = ending_dec
    elif payment_dec != ZERO:
        net_payout_or_due = _q2(-payment_dec)
    else:
        net_payout_or_due = ZERO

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
        "payment_amount": payment_dec,
        "ending_balance": ending_dec,
        "net_payout_or_due": net_payout_or_due,
        "period_start": period_start,
        "period_end": period_end,
        "reconciliation_status": reconciliation_status,
        "reconciliation_diff": reconciliation_diff,
        "reconciliation_notes": " ".join(notes),
        "drivers_by_id": drivers_by_id,
    }


def _build_trip_fee_breakdown(
    *,
    ordered_driver_ids: list[int],
    primary_driver_id: int,
    drivers_by_id: dict[int, PosDriver],
    cc_trip_items: list[dict[str, Any]],
    curb_credit_items: list[dict[str, Any]],
    trip_summaries: list[PosReceiptTripSummary],
    tax_dps: list[PosReceiptDriverPayment],
    exptypes: dict[int, PosExpType],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[int, dict[str, Any]], Decimal]:
    """
    Build the unified per-driver Trip & Statutory Fee Breakdown table and Medallion Total footer.
    Guarantees that Medallion Total `total_fees` reconciles penny-for-penny with billed
    `DRIVERPAYMENT` taxes (adding an `Adjustment / Unassigned` row if `pos_receipt_trip_summary`
    ever differs by rounding or unassigned trips).
    """
    hack_to_drv: dict[str, int] = {}
    for did, drv in drivers_by_id.items():
        hk = (drv.hack_license or "").strip().upper()
        if hk:
            hack_to_drv[hk] = did

    def _empty_stats() -> dict[str, Any]:
        return {
            "trips": 0,
            "cash_trips": 0,
            "cc_amt": ZERO,
            "cash": ZERO,
            "mta_tax": ZERO,
            "imp_surcharge": ZERO,
            "congestion_surcharge": ZERO,
            "crz_fee": ZERO,
            "airport_fee": ZERO,
            "other_fees": ZERO,
        }

    stats_by_drv: dict[int, dict[str, Any]] = defaultdict(_empty_stats)

    # Aggregate CC amounts & counts per driver
    cc_count_by_drv: dict[int, int] = defaultdict(int)
    for item in cc_trip_items:
        did = int(item["driver_id"] or primary_driver_id)
        cc_count_by_drv[did] += 1
        stats_by_drv[did]["cc_amt"] = _q2(stats_by_drv[did]["cc_amt"] + _q2(item["amount"]))
    for item in curb_credit_items:
        did = int(item["driver_id"] or primary_driver_id)
        stats_by_drv[did]["cc_amt"] = _q2(stats_by_drv[did]["cc_amt"] + _q2(item["amount"]))

    # Aggregate pos_receipt_trip_summary columns per driver
    ts_fee_total = ZERO
    for ts in trip_summaries:
        did = int(ts.driver_id) if ts.driver_id else hack_to_drv.get((ts.driver_lic or "").strip().upper(), primary_driver_id)
        st = stats_by_drv[did]
        st["trips"] += int(ts.total_trip_count or 0)
        st["cash_trips"] += int(ts.cash_trip_count or 0)
        st["cash"] = _q2(st["cash"] + _q2(ts.cash_total))
        for field_name, _lbl in TAX_SUMMARY_FIELDS:
            val = _q2(getattr(ts, field_name, ZERO))
            if val != ZERO:
                st[field_name] = _q2(st[field_name] + val)
                ts_fee_total = _q2(ts_fee_total + val)

    # Billed DRIVERPAYMENT tax total + per-bucket breakdown for fallback or adjustment row
    dp_tax_total = _q2(sum((_q2(dp.debit) - _q2(dp.credit) for dp in tax_dps), ZERO))
    dp_buckets_total: dict[str, Decimal] = {f: ZERO for f, _ in TAX_SUMMARY_FIELDS}
    dp_unbucketed_total = ZERO
    for dp in tax_dps:
        amt = _q2(_q2(dp.debit) - _q2(dp.credit))
        if amt == ZERO:
            continue
        bucket = _map_tax_bucket(int(dp.exptype), exptypes, dp.note or "")
        if bucket:
            dp_buckets_total[bucket] = _q2(dp_buckets_total[bucket] + amt)
        else:
            dp_unbucketed_total = _q2(dp_unbucketed_total + amt)

    # If TRIPDATA summary had zero fees while DRIVERPAYMENT had billed taxes, attribute DP taxes per driver
    if ts_fee_total == ZERO and dp_tax_total != ZERO:
        for dp in tax_dps:
            amt = _q2(_q2(dp.debit) - _q2(dp.credit))
            if amt == ZERO:
                continue
            did = int(dp.driver_id) if dp.driver_id else primary_driver_id
            bucket = _map_tax_bucket(int(dp.exptype), exptypes, dp.note or "")
            if bucket:
                stats_by_drv[did][bucket] = _q2(stats_by_drv[did][bucket] + amt)
            else:
                stats_by_drv[did]["other_fees"] = _q2(stats_by_drv[did]["other_fees"] + amt)

    def _format_row(
        *,
        driver_id: int | None,
        driver_name: str,
        hack_license: str,
        role: str,
        st: dict[str, Any],
        is_adjustment: bool = False,
    ) -> dict[str, Any]:
        trips_val = st["trips"]
        if not is_adjustment and trips_val == 0 and driver_id is not None:
            trips_val = cc_count_by_drv.get(driver_id, 0) + st["cash_trips"]
        row_fees = _q2(
            st["mta_tax"]
            + st["imp_surcharge"]
            + st["congestion_surcharge"]
            + st["crz_fee"]
            + st["airport_fee"]
            + st["other_fees"]
        )
        return {
            "driver_id": driver_id,
            "driver_name": driver_name,
            "hack_license": hack_license,
            "role": role,
            "is_adjustment": is_adjustment,
            "trips": int(trips_val),
            "cash_trips": int(st["cash_trips"]),
            "cc_amt": st["cc_amt"],
            "cc_amt_display": _fmt_currency(st["cc_amt"]),
            "cash": st["cash"],
            "cash_display": _fmt_currency(st["cash"]),
            "mta": st["mta_tax"],
            "mta_display": _fmt_currency(st["mta_tax"]),
            "imp": st["imp_surcharge"],
            "imp_display": _fmt_currency(st["imp_surcharge"]),
            "cong": st["congestion_surcharge"],
            "cong_display": _fmt_currency(st["congestion_surcharge"]),
            "crz": st["crz_fee"],
            "crz_display": _fmt_currency(st["crz_fee"]),
            "air": st["airport_fee"],
            "air_display": _fmt_currency(st["airport_fee"]),
            "total_fees": row_fees,
            "total_fees_display": _fmt_currency(row_fees),
        }

    rows: list[dict[str, Any]] = []
    by_driver_formatted: dict[int, dict[str, Any]] = {}

    for did in ordered_driver_ids:
        drv = drivers_by_id.get(did)
        d_name = _driver_display_name(drv, did)
        d_hack = (drv.hack_license or "").strip().upper() if drv else ""
        d_role = "Primary" if did == primary_driver_id else "Secondary"
        st = stats_by_drv[did]
        formatted = _format_row(
            driver_id=did,
            driver_name=d_name,
            hack_license=d_hack,
            role=d_role,
            st=st,
        )
        by_driver_formatted[did] = formatted
        rows.append(formatted)

    # Check if summed driver fees match billed DRIVERPAYMENT taxes; if not, append Adjustment / Unassigned row
    sum_mta = _q2(sum((r["mta"] for r in rows), ZERO))
    sum_imp = _q2(sum((r["imp"] for r in rows), ZERO))
    sum_cong = _q2(sum((r["cong"] for r in rows), ZERO))
    sum_crz = _q2(sum((r["crz"] for r in rows), ZERO))
    sum_air = _q2(sum((r["air"] for r in rows), ZERO))
    sum_fees = _q2(sum((r["total_fees"] for r in rows), ZERO))

    target_taxes = dp_tax_total if dp_tax_total != ZERO else sum_fees
    fee_delta = _q2(target_taxes - sum_fees)
    if fee_delta != ZERO:
        adj_st = _empty_stats()
        bucketed_dp_sum = _q2(sum(dp_buckets_total.values(), ZERO))
        if dp_unbucketed_total == ZERO and bucketed_dp_sum == dp_tax_total:
            adj_st["mta_tax"] = _q2(dp_buckets_total["mta_tax"] - sum_mta)
            adj_st["imp_surcharge"] = _q2(dp_buckets_total["imp_surcharge"] - sum_imp)
            adj_st["congestion_surcharge"] = _q2(dp_buckets_total["congestion_surcharge"] - sum_cong)
            adj_st["crz_fee"] = _q2(dp_buckets_total["crz_fee"] - sum_crz)
            adj_st["airport_fee"] = _q2(dp_buckets_total["airport_fee"] - sum_air)
            bucket_delta_sum = _q2(
                adj_st["mta_tax"]
                + adj_st["imp_surcharge"]
                + adj_st["congestion_surcharge"]
                + adj_st["crz_fee"]
                + adj_st["airport_fee"]
            )
            adj_st["other_fees"] = _q2(fee_delta - bucket_delta_sum)
        else:
            adj_st["other_fees"] = fee_delta
        rows.append(
            _format_row(
                driver_id=None,
                driver_name="Adjustment / Unassigned",
                hack_license="",
                role="Adjustment",
                st=adj_st,
                is_adjustment=True,
            )
        )

    tot_trips = sum(r["trips"] for r in rows)
    tot_cc = _q2(sum((r["cc_amt"] for r in rows), ZERO))
    tot_cash = _q2(sum((r["cash"] for r in rows), ZERO))
    tot_mta = _q2(sum((r["mta"] for r in rows), ZERO))
    tot_imp = _q2(sum((r["imp"] for r in rows), ZERO))
    tot_cong = _q2(sum((r["cong"] for r in rows), ZERO))
    tot_crz = _q2(sum((r["crz"] for r in rows), ZERO))
    tot_air = _q2(sum((r["air"] for r in rows), ZERO))
    tot_fees = _q2(sum((r["total_fees"] for r in rows), ZERO))

    totals = {
        "trips": tot_trips,
        "cc_amt": str(tot_cc),
        "cc_amt_display": _fmt_currency(tot_cc),
        "cash": str(tot_cash),
        "cash_display": _fmt_currency(tot_cash),
        "mta": str(tot_mta),
        "mta_display": _fmt_currency(tot_mta),
        "imp": str(tot_imp),
        "imp_display": _fmt_currency(tot_imp),
        "cong": str(tot_cong),
        "cong_display": _fmt_currency(tot_cong),
        "crz": str(tot_crz),
        "crz_display": _fmt_currency(tot_crz),
        "air": str(tot_air),
        "air_display": _fmt_currency(tot_air),
        "total_fees": str(tot_fees),
        "total_fees_display": _fmt_currency(tot_fees),
        "has_activity": bool(
            tot_trips > 0 or tot_cc != ZERO or tot_cash != ZERO or tot_fees != ZERO
        ),
    }

    # Convert Decimal values inside rows to JSON-safe strings for payload serialization
    serialized_rows: list[dict[str, Any]] = []
    for r in rows:
        serialized_rows.append(
            {
                "driver_id": r["driver_id"],
                "driver_name": r["driver_name"],
                "hack_license": r["hack_license"],
                "role": r["role"],
                "is_adjustment": r["is_adjustment"],
                "trips": r["trips"],
                "cash_trips": r["cash_trips"],
                "cc_amt": str(r["cc_amt"]),
                "cc_amt_display": r["cc_amt_display"],
                "cash": str(r["cash"]),
                "cash_display": r["cash_display"],
                "mta": str(r["mta"]),
                "mta_display": r["mta_display"],
                "imp": str(r["imp"]),
                "imp_display": r["imp_display"],
                "cong": str(r["cong"]),
                "cong_display": r["cong_display"],
                "crz": str(r["crz"]),
                "crz_display": r["crz_display"],
                "air": str(r["air"]),
                "air_display": r["air_display"],
                "total_fees": str(r["total_fees"]),
                "total_fees_display": r["total_fees_display"],
            }
        )

    return serialized_rows, totals, by_driver_formatted, target_taxes


def _build_primary_savings_summary(
    *,
    primary_driver: PosDriver | None,
    primary_driver_id: int,
    receipt: PosReceipt,
    period_start: date | None,
) -> dict[str, Any] | None:
    """
    Historically accurate Primary-only Savings Account Summary as of `receipt.receipt_day`.
    Queries `pos_mirror.pos_savings_transactions` (and active EXPTYPE=1101 preset) strictly
    inside single-statement `build_statement_payload(role=PRIMARY)` — NEVER in list views
    and NEVER in Secondary statements. Gracefully returns None if no savings account exists
    or if a DatabaseError occurs.
    """
    as_of_date = receipt.receipt_day
    norm_hack = (primary_driver.hack_license or "").strip().upper() if primary_driver else ""
    if not norm_hack and not primary_driver_id:
        return None

    try:
        if norm_hack:
            tx_qs = (
                PosSavingsTransaction.objects.exclude(hack_license__isnull=True)
                .annotate(norm_hack=Upper(Trim("hack_license")))
                .filter(norm_hack=norm_hack)
                .order_by("transaction_date", "id")
            )
            eligible_driver_ids = list(
                PosDriver.objects.exclude(hack_license__isnull=True)
                .annotate(norm_hack=Upper(Trim("hack_license")))
                .filter(norm_hack=norm_hack, status_id__in=ACTIVE_SAVINGS_DRIVER_STATUS_IDS)
                .values_list("driver_id", flat=True)
            )
            if primary_driver_id and primary_driver_id not in eligible_driver_ids:
                eligible_driver_ids.append(primary_driver_id)
        else:
            tx_qs = PosSavingsTransaction.objects.filter(
                driver_id=primary_driver_id
            ).order_by("transaction_date", "id")
            eligible_driver_ids = [primary_driver_id]

        all_tx = list(tx_qs)

        weekly_preset = ZERO
        if eligible_driver_ids:
            presets = (
                PosDriverPreset.objects.filter(
                    expense_type_id=SAVINGS_EXPENSE_TYPE_ID,
                    driver_id__in=eligible_driver_ids,
                )
                .filter(Q(pause=False) | Q(pause__isnull=True))
                .filter(Q(deleted=False) | Q(deleted__isnull=True))
                .order_by("driver_preset_id")
            )
            for p in presets:
                amt = _q2(p.amount)
                if amt > ZERO:
                    weekly_preset = _q2(weekly_preset + normalize_to_weekly_amount(amt, p.per_type))
    except DatabaseError:
        return None

    as_of_running = ZERO
    current_running = ZERO
    period_deposits = ZERO
    period_withdrawals = ZERO
    as_of_entries: list[dict[str, Any]] = []
    receipt_id_str = str(receipt.receipt_id)

    for tx in all_tx:
        amt = _q2(tx.amount)
        tx_date = _to_valid_date(tx.transaction_date)
        current_running = _q2(current_running + amt)

        if tx_date is not None and as_of_date is not None and tx_date > as_of_date:
            continue

        as_of_running = _q2(as_of_running + amt)
        tx_rid = (tx.receipt_id or "").strip()
        in_period = (tx_rid == receipt_id_str) or (
            period_start is not None
            and tx_date is not None
            and as_of_date is not None
            and period_start <= tx_date <= as_of_date
        )
        if in_period:
            if amt > ZERO:
                period_deposits = _q2(period_deposits + amt)
            elif amt < ZERO:
                period_withdrawals = _q2(period_withdrawals + amt)

        is_deposit = amt >= ZERO
        as_of_entries.append(
            {
                "date_display": _format_clean_date(tx_date or tx.transaction_date),
                "type_label": "Deposit" if is_deposit else "Withdrawal / Reimb.",
                "note": f"Statement #{tx_rid}" if tx_rid else ("Savings Deposit" if is_deposit else "Savings Reimbursement"),
                "amount": str(amt),
                "amount_display": _fmt_currency(amt, show_plus=True),
                "amount_tone": "emerald" if amt > ZERO else ("red" if amt < ZERO else "slate"),
                "running_balance": str(as_of_running),
                "running_balance_display": _fmt_currency(as_of_running),
            }
        )

    if not as_of_entries and weekly_preset == ZERO:
        return None

    as_of_bal_tone = "red" if as_of_running < ZERO else ("emerald" if as_of_running > ZERO else "slate")
    return {
        "as_of_date_display": _format_clean_date(as_of_date),
        "as_of_balance": str(as_of_running),
        "as_of_balance_display": _fmt_currency(as_of_running),
        "as_of_balance_tone": as_of_bal_tone,
        "current_balance": str(current_running),
        "current_balance_display": _fmt_currency(current_running),
        "has_post_receipt_activity": current_running != as_of_running,
        "period_deposits": str(period_deposits),
        "period_deposits_display": _fmt_currency(period_deposits, show_plus=True) if period_deposits > ZERO else "$0.00",
        "period_withdrawals": str(period_withdrawals),
        "period_withdrawals_display": _fmt_currency(period_withdrawals),
        "weekly_preset_display": f"{_fmt_currency(weekly_preset)} / wk" if weekly_preset > ZERO else "",
        "recent_entries": as_of_entries[-5:],
        "total_entries_count": len(as_of_entries),
    }


def build_statement_payload(
    receipt_id: int,
    driver_id: int | None = None,
    role: str = StatementDelivery.RecipientRole.PRIMARY,
) -> dict[str, Any] | None:
    """
    Build a strictly scoped JSON-serializable payload for Typst PDF compilation and email summaries.
    - `PRIMARY`: Full medallion settlement bridge, unified Trip & Statutory Fee Breakdown,
      lease/garage/loans/other, Savings Account Summary as of receipt_date, Active Installment &
      Loan Balances (INFO ONLY), matched + UNASSIGNED tolls/tickets, compliance expiry pills.
    - `SECONDARY`: Strictly `driver_id`'s own unified CC trips, single-driver Trip & Statutory Fee
      Breakdown, informational cash, own matched tolls, and own matched tickets -> Net Driver Credit
      Card Earnings. Contains ZERO savings data, loans, prior balance/reference, lease charges,
      repairs, medallion balance, ACH payout, UNASSIGNED tolls/tickets, or other drivers' PII/earnings.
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
    ordered_driver_ids = ([primary_driver_id] if primary_driver_id else []) + analysis["secondary_driver_ids"]
    trip_fee_rows, trip_fee_totals, trip_fee_by_driver, total_taxes_amount = _build_trip_fee_breakdown(
        ordered_driver_ids=ordered_driver_ids,
        primary_driver_id=primary_driver_id,
        drivers_by_id=drivers_by_id,
        cc_trip_items=analysis["cc_trip_items"],
        curb_credit_items=analysis["curb_credit_items"],
        trip_summaries=trip_summaries,
        tax_dps=tax_dps,
        exptypes=exptypes,
    )

    # =========================================================================
    # SECONDARY PAYLOAD — STRICT ALLOWLIST ISOLATION (ZERO MEDALLION / SAVINGS / LOAN / OTHER DRIVER DATA)
    # =========================================================================
    if norm_role == StatementDelivery.RecipientRole.SECONDARY:
        own_cc_trips = [t for t in analysis["cc_trip_items"] if int(t["driver_id"]) == target_driver_id]
        own_cc_adjs = [c for c in analysis["curb_credit_items"] if int(c["driver_id"]) == target_driver_id]
        own_cc_trips_total = _q2(sum((t["amount"] for t in own_cc_trips), ZERO))
        own_cc_adjs_total = _q2(sum((c["amount"] for c in own_cc_adjs), ZERO))
        own_cc_earnings = _q2(own_cc_trips_total + own_cc_adjs_total)

        own_breakdown = trip_fee_by_driver.get(target_driver_id)
        if own_breakdown is None:
            own_breakdown = {
                "trips": len(own_cc_trips),
                "cash_trips": 0,
                "cc_amt": own_cc_earnings,
                "cc_amt_display": _fmt_currency(own_cc_earnings),
                "cash": ZERO,
                "cash_display": "$0.00",
                "mta": ZERO,
                "mta_display": "$0.00",
                "imp": ZERO,
                "imp_display": "$0.00",
                "cong": ZERO,
                "cong_display": "$0.00",
                "crz": ZERO,
                "crz_display": "$0.00",
                "air": ZERO,
                "air_display": "$0.00",
                "total_fees": ZERO,
                "total_fees_display": "$0.00",
            }
        own_taxes_total = _q2(own_breakdown["total_fees"])
        own_cash_total = _q2(own_breakdown["cash"])
        own_cash_trips = int(own_breakdown["cash_trips"])

        # Strictly matched tolls/tickets belonging ONLY to target_driver_id (never driver_id == 0 / UNASSIGNED)
        own_ezpass = [
            {
                "date_display": _format_short_datetime(ez.tran_date),
                "plaza": (ez.exit_plaza or ez.exit_lane or "Toll Crossing").strip(),
                "lane": (ez.exit_lane or "").strip(),
                "tag": (ez.tag or "").strip(),
                "amount": str(_q2(ez.toll)),
                "amount_display": _fmt_bridge_charge(_q2(ez.toll))[0],
            }
            for ez in ezpass_rows
            if int(ez.driver_id or 0) == target_driver_id and target_driver_id > 0
        ]
        own_ezpass_total = _q2(
            sum((_q2(ez.toll) for ez in ezpass_rows if int(ez.driver_id or 0) == target_driver_id and target_driver_id > 0), ZERO)
        )

        own_tickets = [
            {
                "date_display": _format_clean_date(tk.ticket_date),
                "ticket_num": (tk.ticket_num or "—").strip(),
                "reason": (tk.ticket_reason or tk.note or "Violation / Ticket").strip(),
                "note": (tk.note or "").strip(),
                "amount": str(_q2(tk.amount)),
                "amount_display": _fmt_bridge_charge(_q2(tk.amount))[0],
            }
            for tk in ticket_rows
            if int(tk.driver_id or 0) == target_driver_id and target_driver_id > 0
        ]
        own_tickets_total = _q2(
            sum((_q2(tk.amount) for tk in ticket_rows if int(tk.driver_id or 0) == target_driver_id and target_driver_id > 0), ZERO)
        )

        net_driver_cc_earnings = _q2(own_cc_earnings - own_taxes_total - own_ezpass_total - own_tickets_total)
        own_taxes_bridge_disp, own_taxes_bridge_tone = _fmt_bridge_charge(own_taxes_total)
        own_ezpass_bridge_disp, own_ezpass_bridge_tone = _fmt_bridge_charge(own_ezpass_total)
        own_tickets_bridge_disp, own_tickets_bridge_tone = _fmt_bridge_charge(own_tickets_total)
        own_tolls_tickets_total = _q2(own_ezpass_total + own_tickets_total)
        own_tolls_tickets_bridge_disp, own_tolls_tickets_bridge_tone = _fmt_bridge_charge(own_tolls_tickets_total)

        sec_tlc_eval = _evaluate_compliance_date(target_driver.tlc_exp if target_driver else None, receipt.receipt_day)
        sec_dmv_eval = _evaluate_compliance_date(target_driver.dmv_exp if target_driver else None, receipt.receipt_day)

        unified_sec_trips = [
            {
                "date_display": t["date_display"],
                "trip_num": t["trip_num"],
                "source": t["source"],
                "amount": str(t["amount"]),
                "amount_display": t["amount_display"],
            }
            for t in own_cc_trips
        ]
        for adj in own_cc_adjs:
            unified_sec_trips.append(
                {
                    "date_display": adj["date_display"],
                    "trip_num": adj["trip_num"],
                    "source": "CC Adj",
                    "amount": str(adj["amount"]),
                    "amount_display": adj["amount_display"],
                }
            )

        return {
            "role": "SECONDARY",
            "statement_number": str(receipt.receipt_id),
            "receipt_id": int(receipt.receipt_id),
            "receipt_date_display": _format_clean_date(receipt.receipt_day),
            "period_label": period_label,
            "medallion_no": med_no,
            "plate": plate,
            "support_contact": QML_SUPPORT_CONTACT,
            "driver": {
                "driver_id": target_driver_id,
                "name": _driver_display_name(target_driver, target_driver_id),
                "hack_license": (target_driver.hack_license or "").strip().upper() if target_driver else "",
                "tlc_exp": sec_tlc_eval["date_display"],
                "tlc_exp_status": sec_tlc_eval["status"],
                "tlc_exp_badge": sec_tlc_eval["badge"],
                "dmv_exp": sec_dmv_eval["date_display"],
                "dmv_exp_status": sec_dmv_eval["status"],
                "dmv_exp_badge": sec_dmv_eval["badge"],
            },
            "hero": {
                "label": "Net Driver Credit Card Earnings",
                "amount": str(net_driver_cc_earnings),
                "amount_display": _fmt_currency(net_driver_cc_earnings),
                "tone": "emerald" if net_driver_cc_earnings >= ZERO else "red",
                "subtitle": "Driver-only credit card earnings less your statutory taxes and matched tolls/tickets.",
            },
            "summary": {
                "cc_trips_count": len(own_cc_trips),
                "cc_trips_total": str(own_cc_trips_total),
                "cc_trips_total_display": _fmt_currency(own_cc_trips_total),
                "cc_adjs_count": len(own_cc_adjs),
                "cc_adjs_total": str(own_cc_adjs_total),
                "cc_adjs_total_display": _fmt_currency(own_cc_adjs_total),
                "cc_earnings_total": str(own_cc_earnings),
                "cc_earnings_total_display": _fmt_currency(own_cc_earnings),
                "taxes_total": str(own_taxes_total),
                "taxes_total_display": _fmt_currency(own_taxes_total),
                "taxes_bridge_display": own_taxes_bridge_disp,
                "taxes_bridge_tone": own_taxes_bridge_tone,
                "taxes_is_nonzero": own_taxes_total != ZERO,
                "ezpass_total": str(own_ezpass_total),
                "ezpass_total_display": _fmt_currency(own_ezpass_total),
                "ezpass_bridge_display": own_ezpass_bridge_disp,
                "ezpass_bridge_tone": own_ezpass_bridge_tone,
                "ezpass_is_nonzero": own_ezpass_total != ZERO,
                "tickets_total": str(own_tickets_total),
                "tickets_total_display": _fmt_currency(own_tickets_total),
                "tickets_bridge_display": own_tickets_bridge_disp,
                "tickets_bridge_tone": own_tickets_bridge_tone,
                "tickets_is_nonzero": own_tickets_total != ZERO,
                "tolls_tickets_total": str(own_tolls_tickets_total),
                "tolls_tickets_bridge_display": own_tolls_tickets_bridge_disp,
                "tolls_tickets_bridge_tone": own_tolls_tickets_bridge_tone,
                "tolls_tickets_is_nonzero": own_tolls_tickets_total != ZERO,
                "deductions_total": str(_q2(own_taxes_total + own_ezpass_total + own_tickets_total)),
                "deductions_total_display": _fmt_currency(own_taxes_total + own_ezpass_total + own_tickets_total),
                "net_driver_cc_earnings": str(net_driver_cc_earnings),
                "net_driver_cc_earnings_display": _fmt_currency(net_driver_cc_earnings),
                "cash_trips_count": own_cash_trips,
                "cash_total": str(own_cash_total),
                "cash_total_display": _fmt_currency(own_cash_total),
                "cash_note": "Cash kept by driver (informational — not settled by QML)",
            },
            "trip_fee_row": {
                "trips": int(own_breakdown["trips"]),
                "cc_amt": str(_q2(own_breakdown["cc_amt"])),
                "cc_amt_display": own_breakdown["cc_amt_display"],
                "cash": str(own_cash_total),
                "cash_display": own_breakdown["cash_display"],
                "mta": str(_q2(own_breakdown["mta"])),
                "mta_display": own_breakdown["mta_display"],
                "imp": str(_q2(own_breakdown["imp"])),
                "imp_display": own_breakdown["imp_display"],
                "cong": str(_q2(own_breakdown["cong"])),
                "cong_display": own_breakdown["cong_display"],
                "crz": str(_q2(own_breakdown["crz"])),
                "crz_display": own_breakdown["crz_display"],
                "air": str(_q2(own_breakdown["air"])),
                "air_display": own_breakdown["air_display"],
                "total_fees": str(own_taxes_total),
                "total_fees_display": own_breakdown["total_fees_display"],
                "has_activity": bool(
                    int(own_breakdown["trips"]) > 0
                    or own_cc_earnings != ZERO
                    or own_cash_total != ZERO
                    or own_taxes_total != ZERO
                ),
            },
            "ezpass": own_ezpass,
            "tickets": own_tickets,
            "cc_trips": unified_sec_trips,
            "generated_est": format_est_datetime(timezone.now()),
        }

    # =========================================================================
    # PRIMARY PAYLOAD — FULL MEDALLION SETTLEMENT BRIDGE
    # =========================================================================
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
    prev_receipt_id = bundle.get("prev_receipt_id")
    prev_receipt_day = bundle.get("prev_receipt_day")

    prev_balance_ref = ""
    if prev_bal != ZERO and prev_receipt_id:
        prev_date_str = _format_clean_date(prev_receipt_day) if prev_receipt_day else ""
        prev_balance_ref = (
            f"Carried from Statement #{prev_receipt_id} · {prev_date_str}"
            if prev_date_str and prev_date_str != "—"
            else f"Carried from Statement #{prev_receipt_id}"
        )

    method_short = "ACH" if (ach_batch_num or "ach" in payment_method_label.lower()) else payment_method_label

    # Plain-English settlement outcomes (RECEIPT.BALANCE is driver-perspective: <0 owed to QML, >0 credit held for driver)
    if ending_bal > ZERO:
        hero_label = "Credit Balance Held for You"
        hero_amount_display = _fmt_currency(ending_bal, show_plus=True)
        hero_tone = "emerald"
        if payment_val < ZERO:
            payout_str = _fmt_currency(abs(payment_val), show_plus=True)
            batch_note = f" (ACH Batch #{ach_batch_num} · {ach_date_label})" if ach_batch_num else ""
            hero_subtitle = f"Also paid to you ({method_short}): {payout_str}{batch_note} · Remaining credit held on account"
        elif payment_val > ZERO:
            hero_subtitle = f"Payment received from you: {_fmt_currency(payment_val, show_plus=True)} · Credit held on account"
        else:
            hero_subtitle = "Credit balance held on your account by Queens Medallion Leasing"
    elif payment_val < ZERO and ending_bal == ZERO:
        payout_amt = abs(payment_val)
        hero_label = f"Paid to You ({method_short})"
        hero_amount_display = _fmt_currency(payout_amt, show_plus=True)
        hero_tone = "emerald"
        hero_subtitle = (
            f"ACH Batch #{ach_batch_num} · {ach_date_label}"
            if ach_batch_num
            else f"{payment_method_label} · Settlement completed"
        )
    elif ending_bal < ZERO:
        hero_label = "Balance Owed to QML"
        hero_amount_display = _fmt_currency(abs(ending_bal))
        hero_tone = "red"
        if payment_val > ZERO:
            hero_subtitle = f"Payment received from you: {_fmt_currency(payment_val, show_plus=True)} · Remaining balance owed to QML"
        elif payment_val < ZERO:
            hero_subtitle = f"Paid to you ({method_short}): {_fmt_currency(abs(payment_val), show_plus=True)} · Remaining balance owed to QML"
        else:
            hero_subtitle = "Carry-forward balance owed to Queens Medallion Leasing"
    elif payment_val > ZERO and ending_bal == ZERO:
        hero_label = "Statement Settled"
        hero_amount_display = "$0.00"
        hero_tone = "slate"
        hero_subtitle = f"Payment received from you ({payment_method_label}): {_fmt_currency(payment_val)} · Ending balance $0.00"
    else:
        hero_label = "Statement Settled"
        hero_amount_display = "$0.00"
        hero_tone = "slate"
        hero_subtitle = "No payout or balance due for this period"

    # Driver-perspective Bridge payment row (shown whenever payment_val != 0 and NOT already the sole Hero outcome)
    # Guardrail #1:
    #   - QML pays driver (payment < 0) -> Paid to You (ACH): -$X.XX (reduces net earnings to ending credit/zero)
    #   - Driver pays QML (payment > 0) -> Payment Received from You: +$X.XX (offsets negative balance owed to $0.00)
    show_bridge_payment_row = False
    bridge_payment_label = ""
    bridge_payment_display = "$0.00"
    bridge_payment_tone = "slate"
    if payment_val < ZERO and ending_bal != ZERO:
        show_bridge_payment_row = True
        bridge_payment_label = f"Paid to You ({method_short})"
        bridge_payment_display = f"-${abs(payment_val):,.2f}"
        bridge_payment_tone = "slate"
    elif payment_val > ZERO:
        show_bridge_payment_row = True
        bridge_payment_label = "Payment Received from You"
        bridge_payment_display = f"+${payment_val:,.2f}"
        bridge_payment_tone = "emerald"

    # Categorize non-CC activity lines cleanly using pos_exptypes.receipt + ord_med_lease
    # STRICTLY actual DRIVERPAYMENT activity rows (credit != 0 or debit != 0) — NEVER mix pos_receipt_loans here!
    leasing_items: list[tuple[tuple, dict[str, Any]]] = []
    garage_items: list[dict[str, Any]] = []
    loan_deposit_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []

    for dp in analysis["non_cc_activity_rows"]:
        exp_id = int(dp.exptype)
        if _is_tax_exptype(exp_id, exptypes) or _is_ezpass_exptype(exp_id, exptypes) or _is_ticket_exptype(exp_id, exptypes):
            continue
        amt = _q2(_q2(dp.debit) - _q2(dp.credit))
        if amt == ZERO:
            continue
        meta = exptypes.get(exp_id)
        exp_name = (meta.expense_type if meta and meta.expense_type else f"Expense #{exp_id}").strip()
        receipt_grp = meta.receipt if meta else None
        amt_disp, amt_tone = _fmt_bridge_charge(amt)
        item_dict = {
            "exptype": exp_id,
            "label": exp_name,
            "note": (dp.note or "").strip(),
            "date_display": _format_short_date(dp.dr_payment_date),
            "amount": str(amt),
            "amount_display": amt_disp,
            "amount_tone": amt_tone,
            "is_credit": amt < ZERO,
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
        elif receipt_grp in (8, 9, 10, 12) or exp_id == SAVINGS_EXPENSE_TYPE_ID:
            loan_deposit_items.append(item_dict)
        else:
            other_items.append(item_dict)

    leasing_items.sort(key=lambda pair: pair[0])
    leasing_list = [pair[1] for pair in leasing_items]

    # Dedicated informational card for pos_receipt_loans (completely separated from weekly charges!)
    active_loans: list[dict[str, Any]] = []
    for ln in loans:
        sched_amt = _q2(ln.amount)
        rem_amt = _q2(ln.amount_left)
        tot_amt = _q2(ln.total_amount)
        if rem_amt == ZERO and sched_amt == ZERO:
            continue
        meta = exptypes.get(int(ln.expense_type_id))
        active_loans.append(
            {
                "exptype": int(ln.expense_type_id),
                "label": (meta.expense_type if meta and meta.expense_type else f"Loan #{ln.expense_type_id}").strip(),
                "note": (ln.note or "—").strip(),
                "weekly_schedule": str(abs(sched_amt)),
                "weekly_schedule_display": f"{_fmt_currency(abs(sched_amt))} / wk" if sched_amt != ZERO else "—",
                "remaining_balance": str(abs(rem_amt)),
                "remaining_balance_display": _fmt_currency(abs(rem_amt)),
                "total_amount_display": _fmt_currency(abs(tot_amt)) if tot_amt != ZERO else "—",
            }
        )

    leasing_total = _q2(sum((_q2(x["amount"]) for x in leasing_list), ZERO))
    garage_total = _q2(sum((_q2(x["amount"]) for x in garage_items), ZERO))
    loans_total = _q2(sum((_q2(x["amount"]) for x in loan_deposit_items), ZERO))
    other_total = _q2(sum((_q2(x["amount"]) for x in other_items), ZERO))

    # E-ZPass (Matched + UNASSIGNED inline)
    ezpass_items: list[dict[str, Any]] = []
    for ez in ezpass_rows:
        did = int(ez.driver_id or 0)
        drv = drivers_by_id.get(did) if did else None
        is_unassigned = did == 0
        toll_amt = _q2(ez.toll)
        toll_disp, toll_tone = _fmt_bridge_charge(toll_amt)
        ezpass_items.append(
            {
                "date_display": _format_short_datetime(ez.tran_date),
                "driver_name": "UNASSIGNED" if is_unassigned else _driver_display_name(drv, did),
                "is_unassigned": is_unassigned,
                "plaza": (ez.exit_plaza or ez.exit_lane or "Toll Crossing").strip(),
                "tag": (ez.tag or "").strip(),
                "amount": str(toll_amt),
                "amount_display": toll_disp,
                "amount_tone": toll_tone,
            }
        )
    ezpass_total = _q2(sum((_q2(ez.toll) for ez in ezpass_rows), ZERO))
    if ezpass_total == ZERO:
        ezpass_total = _q2(
            sum(
                (_q2(dp.debit) - _q2(dp.credit) for dp in analysis["non_cc_activity_rows"] if _is_ezpass_exptype(int(dp.exptype), exptypes)),
                ZERO,
            )
        )

    # Tickets (Matched + UNASSIGNED inline — strictly billed pos_receipt_tickets only)
    ticket_items: list[dict[str, Any]] = []
    for tk in ticket_rows:
        did = int(tk.driver_id or 0)
        drv = drivers_by_id.get(did) if did else None
        is_unassigned = did == 0
        tk_amt = _q2(tk.amount)
        tk_disp, tk_tone = _fmt_bridge_charge(tk_amt)
        ticket_items.append(
            {
                "date_display": _format_clean_date(tk.ticket_date),
                "driver_name": "UNASSIGNED" if is_unassigned else _driver_display_name(drv, did),
                "is_unassigned": is_unassigned,
                "ticket_num": (tk.ticket_num or "—").strip(),
                "reason": (tk.ticket_reason or tk.note or "Ticket").strip(),
                "note": (tk.note or "").strip(),
                "amount": str(tk_amt),
                "amount_display": tk_disp,
                "amount_tone": tk_tone,
            }
        )
    tickets_total = _q2(sum((_q2(tk.amount) for tk in ticket_rows), ZERO))
    if tickets_total == ZERO:
        tickets_total = _q2(
            sum(
                (_q2(dp.debit) - _q2(dp.credit) for dp in analysis["non_cc_activity_rows"] if _is_ticket_exptype(int(dp.exptype), exptypes)),
                ZERO,
            )
        )

    # Bridge category displays (driver-perspective: charges -$X.XX, credits +$X.XX emerald, zero $0.00)
    taxes_b_disp, taxes_b_tone = _fmt_bridge_charge(total_taxes_amount)
    leasing_b_disp, leasing_b_tone = _fmt_bridge_charge(leasing_total)
    garage_b_disp, garage_b_tone = _fmt_bridge_charge(garage_total)
    loans_b_disp, loans_b_tone = _fmt_bridge_charge(loans_total)
    other_b_disp, other_b_tone = _fmt_bridge_charge(other_total)
    ezpass_b_disp, ezpass_b_tone = _fmt_bridge_charge(ezpass_total)
    tickets_b_disp, tickets_b_tone = _fmt_bridge_charge(tickets_total)
    total_charges_b_disp, total_charges_b_tone = _fmt_bridge_charge(analysis["total_charges"])
    prev_bal_disp, prev_bal_tone = _fmt_driver_signed(prev_bal)
    end_bal_disp, end_bal_tone = _fmt_driver_signed(ending_bal)

    primary_driver = drivers_by_id.get(primary_driver_id)
    comp_tlc = _evaluate_compliance_date(primary_driver.tlc_exp if primary_driver else None, receipt.receipt_day)
    comp_dmv = _evaluate_compliance_date(primary_driver.dmv_exp if primary_driver else None, receipt.receipt_day)
    comp_med_tlc = _evaluate_compliance_date(
        (medallion.tlc_inspection_date or medallion.tlc_inspection) if medallion else None,
        receipt.receipt_day,
    )
    comp_mile_run = _evaluate_compliance_date(
        (medallion.mile_run_date or medallion.mile_run) if medallion else None,
        receipt.receipt_day,
    )
    comp_state_insp = _evaluate_compliance_date(
        (medallion.state_inspection_date or medallion.state_inspection) if medallion else None,
        receipt.receipt_day,
    )
    compliance = {
        "driver_tlc_exp": comp_tlc["date_display"],
        "driver_tlc_exp_status": comp_tlc["status"],
        "driver_tlc_exp_badge": comp_tlc["badge"],
        "driver_dmv_exp": comp_dmv["date_display"],
        "driver_dmv_exp_status": comp_dmv["status"],
        "driver_dmv_exp_badge": comp_dmv["badge"],
        "med_tlc_insp": comp_med_tlc["date_display"],
        "med_tlc_insp_status": comp_med_tlc["status"],
        "med_tlc_insp_badge": comp_med_tlc["badge"],
        "med_mile_run": comp_mile_run["date_display"],
        "med_mile_run_status": comp_mile_run["status"],
        "med_mile_run_badge": comp_mile_run["badge"],
        "med_state_insp": comp_state_insp["date_display"],
        "med_state_insp_status": comp_state_insp["status"],
        "med_state_insp_badge": comp_state_insp["badge"],
    }

    # Primary-only Savings Account Summary (as of receipt_date)
    savings_summary = _build_primary_savings_summary(
        primary_driver=primary_driver,
        primary_driver_id=primary_driver_id,
        receipt=receipt,
        period_start=analysis["period_start"],
    )

    # Unified chronological CC Trips list (includes Curb trips; appends inline CC Adj only if cc is None)
    unified_cc_trips = [
        {
            "date_display": t["date_display"],
            "driver_name": _driver_display_name(drivers_by_id.get(t["driver_id"]), t["driver_id"]),
            "trip_num": t["trip_num"],
            "source": t["source"],
            "amount": str(t["amount"]),
            "amount_display": t["amount_display"],
        }
        for t in analysis["cc_trip_items"]
    ]
    for adj in analysis["curb_credit_items"]:
        unified_cc_trips.append(
            {
                "date_display": adj["date_display"],
                "driver_name": _driver_display_name(drivers_by_id.get(adj["driver_id"]), adj["driver_id"]),
                "trip_num": adj["trip_num"],
                "source": "CC Adj",
                "amount": str(adj["amount"]),
                "amount_display": adj["amount_display"],
            }
        )

    total_charges_label = (
        "Net Credits & Reimbursements"
        if analysis["total_charges"] < ZERO
        else "Total Charges & Deductions"
    )

    return {
        "role": "PRIMARY",
        "statement_number": str(receipt.receipt_id),
        "receipt_id": int(receipt.receipt_id),
        "receipt_date_display": _format_clean_date(receipt.receipt_day),
        "period_label": period_label,
        "medallion_no": med_no,
        "plate": plate,
        "vehicle_desc": vehicle_desc,
        "support_contact": QML_SUPPORT_CONTACT,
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
            "cc_adjs_count": len(analysis["curb_credit_items"]),
            "cc_adjs_total": str(analysis["curb_credits_total"]),
            "cc_adjs_total_display": _fmt_currency(analysis["curb_credits_total"]),
            "cc_earnings_total": str(analysis["cc_earnings_total"]),
            "cc_earnings_total_display": _fmt_currency(analysis["cc_earnings_total"]),
            "taxes_total_display": taxes_b_disp,
            "taxes_tone": taxes_b_tone,
            "taxes_is_nonzero": total_taxes_amount != ZERO,
            "leasing_total_display": leasing_b_disp,
            "leasing_tone": leasing_b_tone,
            "leasing_is_nonzero": leasing_total != ZERO or len(leasing_list) > 0,
            "garage_total_display": garage_b_disp,
            "garage_tone": garage_b_tone,
            "garage_is_nonzero": garage_total != ZERO or len(garage_items) > 0,
            "loans_total_display": loans_b_disp,
            "loans_tone": loans_b_tone,
            "loans_is_nonzero": loans_total != ZERO or len(loan_deposit_items) > 0,
            "other_total_display": other_b_disp,
            "other_tone": other_b_tone,
            "other_is_nonzero": other_total != ZERO or len(other_items) > 0,
            "ezpass_total_display": ezpass_b_disp,
            "ezpass_tone": ezpass_b_tone,
            "ezpass_is_nonzero": ezpass_total != ZERO or len(ezpass_items) > 0,
            "tickets_total_display": tickets_b_disp,
            "tickets_tone": tickets_b_tone,
            "tickets_is_nonzero": tickets_total != ZERO or len(ticket_items) > 0,
            "total_charges": str(analysis["total_charges"]),
            "total_charges_label": total_charges_label,
            "total_charges_display": total_charges_b_disp,
            "total_charges_tone": total_charges_b_tone,
            "total_charges_is_nonzero": analysis["total_charges"] != ZERO,
            "previous_balance": str(prev_bal),
            "previous_balance_display": prev_bal_disp,
            "previous_balance_tone": prev_bal_tone,
            "previous_balance_is_nonzero": prev_bal != ZERO,
            "previous_balance_ref": prev_balance_ref,
            "prev_receipt_id": prev_receipt_id,
            "payment_amount": str(payment_val),
            "payment_amount_display": _fmt_currency(payment_val),
            "show_payment_row": show_bridge_payment_row,
            "payment_row_label": bridge_payment_label,
            "payment_row_display": bridge_payment_display,
            "payment_row_tone": bridge_payment_tone,
            "ending_balance": str(ending_bal),
            "ending_balance_display": end_bal_disp,
            "ending_balance_tone": end_bal_tone,
        },
        "settlement_details": settlement_details,
        "trip_fee_rows": trip_fee_rows,
        "trip_fee_totals": trip_fee_totals,
        "leasing_items": leasing_list,
        "leasing_total_display": leasing_b_disp,
        "leasing_total_tone": leasing_b_tone,
        "garage_items": garage_items,
        "garage_total_display": garage_b_disp,
        "garage_total_tone": garage_b_tone,
        "loan_deposit_items": loan_deposit_items,
        "loans_total_display": loans_b_disp,
        "loans_total_tone": loans_b_tone,
        "other_items": other_items,
        "other_total_display": other_b_disp,
        "other_total_tone": other_b_tone,
        "active_loans": active_loans,
        "savings_summary": savings_summary,
        "ezpass": ezpass_items,
        "ezpass_total_display": ezpass_b_disp,
        "tickets": ticket_items,
        "tickets_total_display": tickets_b_disp,
        "cc_trips": unified_cc_trips,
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
    newly_matched_pks: list[int] = []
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
                was_held = existing.reconciliation_status == StatementRecord.ReconciliationStatus.MISMATCH_HELD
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
                if not is_held:
                    newly_matched_pks.append(existing.pk)
                if is_held and existing.mismatch_alert_sent_at is None:
                    newly_held.append(existing)

        # Guardrail #2: clear any stale unsent HELD_MISMATCH delivery rows for matched statements
        # so manual and 3:00 PM ET dispatch are never blocked after re-reconciliation.
        if newly_matched_pks:
            StatementDelivery.objects.filter(
                statement_id__in=newly_matched_pks,
                status=StatementDelivery.Status.HELD_MISMATCH,
                sent_at__isnull=True,
            ).delete()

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
