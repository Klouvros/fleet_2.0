"""Penny-exact Weekly Statement reconciliation & Primary/Secondary payload builder."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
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
    PosReceiptTrip,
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

# Section 2 Statutory Tax Breakdown spec (NY Tax Law Arts. 28/28-A)
STATUTORY_TAX_SPEC: tuple[tuple[str, str, Decimal], ...] = (
    ("mta_tax", "MTA State Tax ($0.50)", Decimal("0.50")),
    ("imp_surcharge", "TLC Improvement Surcharge ($1.00)", Decimal("1.00")),
    ("congestion_surcharge", "NYS Congestion Surcharge ($2.50)", Decimal("2.50")),
    ("crz_fee", "Manhattan CBDT / CRZ Fee ($0.75)", Decimal("0.75")),
    ("airport_fee", "Airport Access Fee ($2.00)", Decimal("2.00")),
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


def _format_short_datetime(val: datetime | None, *, ref_year: int | None = None) -> str:
    """Format Eastern date + 12h time compactly (e.g. 'Dec 22 · 2:15 PM', or 'Jan 18 \'27 · 2:15 PM' across years)."""
    if val is None:
        return "—"
    et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
    if et is None or et.year < 1950 or et.year > 2099:
        return "—"
    yr_suffix = f" '{et.year % 100:02d}" if (ref_year is not None and et.year != ref_year) else ""
    if et.hour == 0 and et.minute == 0 and et.second == 0:
        return f"{et.strftime('%b')} {et.day}{yr_suffix}"
    hour12 = et.hour % 12 or 12
    return f"{et.strftime('%b')} {et.day}{yr_suffix} · {hour12}:{et.strftime('%M %p')}"


def _format_short_date(val: date | datetime | None, *, ref_year: int | None = None) -> str:
    if val is None:
        return "—"
    if isinstance(val, datetime):
        et = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = et.date() if et else val.date()
    else:
        d = val
    if d.year < 1950 or d.year > 2099:
        return "—"
    yr_suffix = f" '{d.year % 100:02d}" if (ref_year is not None and d.year != ref_year) else ""
    return f"{d.strftime('%b')} {d.day}{yr_suffix}"


def format_period_range(
    period_start: date | None,
    period_end: date | None,
    *,
    ref_year: int | None = None,
) -> str:
    """Compact period range for UI tables, appending 'YY whenever a bound differs from ref_year (or across bounds)."""
    if not period_start or not period_end:
        return ""
    effective_ref = ref_year if ref_year is not None else period_start.year
    cross_year = (period_start.year != effective_ref) or (period_end.year != effective_ref) or (period_start.year != period_end.year)
    if cross_year:
        s_str = f"{period_start.strftime('%b')} {period_start.day} '{period_start.year % 100:02d}"
        e_str = f"{period_end.strftime('%b')} {period_end.day} '{period_end.year % 100:02d}"
        return f"{s_str}–{e_str}"
    return f"{period_start.strftime('%b')} {period_start.day}–{period_end.strftime('%b')} {period_end.day}"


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
    """Tag a CC_DR_TRAN trip as Curb (Way2Ride / cur000 / cctype 10) vs regular CC / E-Hail."""
    if cc is None:
        return False
    if cc.cctype_id == 10:
        return True
    if (cc.app_code or "").strip().lower().startswith("cur"):
        return True
    if (cc.cr_number or "").strip().lower().startswith("x"):
        return True
    ehail_low = (cc.ehail_name or "").strip().lower()
    if "curb" in ehail_low or "way2ride" in ehail_low:
        return True
    return False


def classify_cc_source(cc: PosReceiptCcTran | None) -> str:
    """Classify a settled CC_DR_TRAN row strictly into: Curb, Curb Tips, E-Hail, or CC."""
    if cc is None:
        return "CC Adj"
    note_low = (cc.note or "").strip().lower()
    ehail_low = (cc.ehail_name or "").strip().lower()
    is_tip = "tip" in note_low
    if is_curb_source(cc):
        return "Curb Tips" if is_tip else "Curb"
    if getattr(cc, "ehail", False) or bool(ehail_low):
        return "E-Hail"
    return "CC"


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


def _norm_hack(val: Any) -> str:
    """
    Extract canonical hack digits stripping leading zeros (e.g. '0489154' -> '489154',
    '5131057 E' -> '5131057', '6129953 A' -> '6129953'), returning '' for
    None / '' / '0' / '000000' / 'UNKNOWN'.
    """
    raw = str(val or "").strip().upper()
    if not raw or raw in ("UNKNOWN", "NONE", "N/A", "NA"):
        return ""
    return re.sub(r"\D", "", raw).lstrip("0")


def _fallback_driver_id_for_hack(norm_hack: str) -> int:
    """Deterministic negative fallback driver_id when a shift hack has no PosDriver row."""
    return -int(norm_hack)


def _format_phone_clean(raw: str | None) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        d10 = digits[-10:]
        return f"({d10[:3]}) {d10[3:6]}-{d10[6:]}"
    return (raw or "").strip()


def _format_ezpass_location(exit_lane: str | None, exit_plaza: str | None) -> str:
    """Always render both exit_lane and exit_plaza (e.g. 'PANYNJ · LT', 'MTAB&T · QMT', 'NJTP · 13A')."""
    lane = (exit_lane or "").strip()
    plaza = (exit_plaza or "").strip()
    if lane and plaza:
        if lane.upper() == plaza.upper():
            return plaza
        return f"{lane} · {plaza}"
    return lane or plaza or "Toll Crossing"


def _driver_priority_key(drv: PosDriver) -> tuple[int, int]:
    """Prefer Active Primary (0) -> Secondary (1) -> Archived, then highest driver_id."""
    rank = 0 if drv.status_id == 0 else (1 if drv.status_id == 1 else 2)
    return (rank, -int(drv.driver_id))


def _resolve_drivers_by_hacks(
    norm_hacks: set[str],
    drivers_by_id: dict[int, PosDriver],
) -> dict[str, PosDriver]:
    """
    Bulk-resolve normalized shift hack licenses to PosDriver rows using the exact same
    Postgres normalization expression (`LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0')`).
    Updates `drivers_by_id` in place and returns `{norm_hack: best_PosDriver}`.
    """
    clean_hacks = {h for h in norm_hacks if h}
    by_hack: dict[str, PosDriver] = {}
    for drv in drivers_by_id.values():
        h = _norm_hack(drv.hack_license)
        if not h:
            continue
        prev = by_hack.get(h)
        if prev is None or _driver_priority_key(drv) < _driver_priority_key(prev):
            by_hack[h] = drv

    missing_hacks = sorted(clean_hacks - set(by_hack.keys()))
    if missing_hacks:
        matched_drivers = list(
            PosDriver.objects.raw(
                """
                SELECT *
                FROM pos_mirror.pos_drivers
                WHERE LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0') = ANY(%s)
                """,
                [missing_hacks],
            )
        )
        for drv in matched_drivers:
            drivers_by_id[int(drv.driver_id)] = drv
            h = _norm_hack(drv.hack_license)
            if not h:
                continue
            prev = by_hack.get(h)
            if prev is None or _driver_priority_key(drv) < _driver_priority_key(prev):
                by_hack[h] = drv
    return by_hack


def _driver_display_name(driver: PosDriver | None, driver_id: int, fallback_hack: str = "") -> str:
    if driver is not None:
        name = driver.full_name or (driver.nickname or "").strip()
        if name:
            return name
    if fallback_hack:
        return f"Driver (Hack {fallback_hack})"
    if driver_id < 0:
        return f"Driver (Hack {abs(driver_id)})"
    if driver_id:
        return f"Driver #{driver_id}"
    return "UNKNOWN"


def _fetch_previous_balance_for_receipt(receipt: PosReceipt) -> dict[str, Any]:
    """
    Fetch the immediately preceding receipt's (receipt_id, receipt_day, taxi_id, medallion_no, balance)
    strictly by DRIVERID ONLY (receipt_id < curr.receipt_id, ordered by -receipt_id), regardless of
    TAXIID so cab swaps (#403934, #403937, #403964) carry forward the driver's true prior balance.
    """
    if not receipt.driver_id:
        return {
            "receipt_id": None,
            "receipt_day": None,
            "taxi_id": None,
            "medallion_no": "",
            "balance": ZERO,
        }
    prev = (
        PosReceipt.objects.filter(
            driver_id=receipt.driver_id,
            receipt_id__lt=receipt.receipt_id,
        )
        .order_by("-receipt_id")
        .first()
    )
    if prev is None:
        return {
            "receipt_id": None,
            "receipt_day": None,
            "taxi_id": None,
            "medallion_no": "",
            "balance": ZERO,
        }
    prev_taxi_id = int(prev.taxi_id or 0)
    prev_med_no = ""
    if prev_taxi_id > 0 and prev_taxi_id != int(receipt.taxi_id or 0):
        raw_med = (
            PosMedallion.objects.filter(taxi_id=prev_taxi_id)
            .values_list("medallion_no", flat=True)
            .first()
        )
        prev_med_no = (raw_med or "").strip().upper()
    return {
        "receipt_id": int(prev.receipt_id),
        "receipt_day": prev.receipt_day,
        "taxi_id": prev_taxi_id or None,
        "medallion_no": prev_med_no,
        "balance": _q2(prev.balance),
    }


def _fetch_all_previous_balances(receipt_ids: list[int] | None = None) -> dict[int, Decimal]:
    """
    Compute previous_balance for every non-boundary receipt in 1 SQL window query
    partitioned strictly by DRIVERID ONLY (ordered by receipt_id ASC), including
    is_boundary_only prior rows across all history (even across different TAXIIDs).
    """
    sql = """
        WITH ranked AS (
            SELECT
                receipt_id,
                is_boundary_only,
                CASE
                    WHEN driver_id > 0 THEN COALESCE(
                        LAG(balance) OVER (
                            PARTITION BY driver_id
                            ORDER BY receipt_id ASC
                        ),
                        0.00
                    )
                    ELSE 0.00
                END AS prev_balance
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
    try:
        trip_rows = list(
            PosReceiptTrip.objects.filter(receipt_id=receipt_id).order_by("drop_time", "trip_num", "triplog_id")
        )
    except DatabaseError:
        trip_rows = []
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

    driver_ids: set[int] = {int(receipt.driver_id)} if receipt.driver_id else set()
    shift_hacks: set[str] = set()
    for cc in cc_trans:
        h = _norm_hack(cc.dr_prof_lic)
        if h:
            shift_hacks.add(h)
    for ts in trip_summaries:
        h = _norm_hack(ts.driver_lic)
        if h:
            shift_hacks.add(h)
    for tr in trip_rows:
        h = _norm_hack(tr.driver_lic)
        if h:
            shift_hacks.add(h)
    for ez in ezpass_rows:
        h = _norm_hack(ez.driver_lic)
        if h:
            shift_hacks.add(h)
    for tk in ticket_rows:
        h = _norm_hack(tk.driver_lic)
        if h:
            shift_hacks.add(h)

    drivers_by_id: dict[int, PosDriver] = (
        {int(d.driver_id): d for d in PosDriver.objects.filter(driver_id__in=driver_ids)}
        if driver_ids
        else {}
    )
    drivers_by_hack = _resolve_drivers_by_hacks(shift_hacks, drivers_by_id)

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
        "trip_rows": trip_rows,
        "ezpass": ezpass_rows,
        "tickets": ticket_rows,
        "details": details,
        "loans": loans,
        "balances": balances,
        "drivers_by_id": drivers_by_id,
        "drivers_by_hack": drivers_by_hack,
        "previous_balance": prev_info["balance"],
        "prev_receipt_id": prev_info["receipt_id"],
        "prev_receipt_day": prev_info["receipt_day"],
        "prev_taxi_id": prev_info["taxi_id"],
        "prev_medallion_no": prev_info["medallion_no"],
    }


def _analyze_receipt_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """
    Core deterministic reconciliation & hack-license shift attribution engine.
    - Separates Activity rows (`credit != 0 or debit != 0`) vs Clearing rows.
    - Anchors CC earnings on `DRIVERPAYMENT (EXPTYPE = 1093)` LEFT JOIN `CC_DR_TRAN`.
    - Attributes shift drivers strictly by normalized hack license (`dr_prof_lic` / `driver_lic`),
      NEVER billing-account `DRIVERID` (so non-driving Managers like 1B44/5E87 cleanly separate
      from Secondary shift drivers, and blank/0 E-ZPass/Tickets stay strictly `UNKNOWN`).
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
    drivers_by_hack: dict[str, PosDriver] = bundle.get("drivers_by_hack") or {}
    prev_balance: Decimal = _q2(bundle["previous_balance"])

    primary_driver_id = int(receipt.driver_id or 0)
    primary_driver = drivers_by_id.get(primary_driver_id)
    primary_hack = _norm_hack(primary_driver.hack_license if primary_driver else "")

    activity_rows = [dp for dp in dps if is_activity_payment_row(dp)]
    clearing_rows = [dp for dp in dps if is_clearing_payment_row(dp)]

    # Group CC transactions by dr_payment_id
    cc_by_drp: dict[int, list[PosReceiptCcTran]] = defaultdict(list)
    for cc in cc_trans:
        cc_by_drp[int(cc.dr_payment_id)].append(cc)

    # Anchor CC earnings strictly on DRIVERPAYMENT (EXPTYPE = 1093) LEFT JOIN CC_DR_TRAN
    cc_dp_rows = [dp for dp in activity_rows if int(dp.exptype) == CC_EARNINGS_EXPTYPE]
    dp_cc_earnings_sum = _q2(
        sum((_q2(dp.credit) - _q2(dp.debit) for dp in cc_dp_rows), ZERO)
    )

    # Collect distinct non-empty shift hacks across CC, trip_summary, ezpass, and tickets
    shift_hacks_from_trips: set[str] = set()
    for dp in cc_dp_rows:
        for cc in cc_by_drp.get(int(dp.dr_payment_id), []):
            h = _norm_hack(cc.dr_prof_lic)
            if h:
                shift_hacks_from_trips.add(h)
    for ts in trip_summaries:
        h = _norm_hack(ts.driver_lic)
        if h:
            shift_hacks_from_trips.add(h)

    all_shift_hacks: set[str] = set(shift_hacks_from_trips)
    for ez in ezpass_rows:
        h = _norm_hack(ez.driver_lic)
        if h:
            all_shift_hacks.add(h)
    for tk in ticket_rows:
        h = _norm_hack(tk.driver_lic)
        if h:
            all_shift_hacks.add(h)

    # Build canonical shift-driver registry keyed by norm_hack and driver_id
    shift_driver_by_hack: dict[str, dict[str, Any]] = {}
    shift_driver_by_id: dict[int, dict[str, Any]] = {}

    if primary_driver_id:
        p_info = {
            "driver_id": primary_driver_id,
            "norm_hack": primary_hack,
            "hack_license": (primary_driver.hack_license or "").strip().upper() if primary_driver else "",
            "driver_obj": primary_driver,
            "name": _driver_display_name(primary_driver, primary_driver_id, primary_hack),
            "email": _clean_valid_email(primary_driver.email if primary_driver else ""),
            "phone": _format_phone_clean(
                (primary_driver.cell_phone or primary_driver.home_phone) if primary_driver else ""
            ),
            "is_primary": True,
        }
        shift_driver_by_id[primary_driver_id] = p_info
        if primary_hack:
            shift_driver_by_hack[primary_hack] = p_info

    for h in sorted(all_shift_hacks):
        if primary_hack and h == primary_hack:
            continue
        drv = drivers_by_hack.get(h)
        if drv is not None and int(drv.driver_id) == primary_driver_id:
            # Same PosDriver record as primary
            shift_driver_by_hack[h] = shift_driver_by_id[primary_driver_id]
            continue
        if drv is not None:
            did = int(drv.driver_id)
            disp_hack = (drv.hack_license or h).strip().upper()
            info = {
                "driver_id": did,
                "norm_hack": h,
                "hack_license": disp_hack,
                "driver_obj": drv,
                "name": _driver_display_name(drv, did, h),
                "email": _clean_valid_email(drv.email),
                "phone": _format_phone_clean(drv.cell_phone or drv.home_phone),
                "is_primary": False,
            }
        else:
            did = _fallback_driver_id_for_hack(h)
            info = {
                "driver_id": did,
                "norm_hack": h,
                "hack_license": h,
                "driver_obj": None,
                "name": f"Driver (Hack {h})",
                "email": "",
                "phone": "",
                "is_primary": False,
            }
        shift_driver_by_hack[h] = info
        shift_driver_by_id[did] = info

    def _resolve_cc_attribution(raw_hack: str) -> tuple[int, str]:
        h = _norm_hack(raw_hack)
        if h and h in shift_driver_by_hack:
            return shift_driver_by_hack[h]["driver_id"], h
        # Fallback for DRPROFLIC='0' / blank (e.g., #404368 $39.76 Curb trip)
        if len(shift_hacks_from_trips) == 1:
            sole_h = next(iter(shift_hacks_from_trips))
            return shift_driver_by_hack[sole_h]["driver_id"], sole_h
        if len(shift_hacks_from_trips) == 0:
            return primary_driver_id, primary_hack
        # Multi-driver receipt: attribute blank-hack CC row to Primary if Primary drives, else Unassigned (0)
        if primary_hack and primary_hack in shift_hacks_from_trips:
            return primary_driver_id, primary_hack
        return 0, ""

    cc_trip_items: list[dict[str, Any]] = []
    curb_credit_items: list[dict[str, Any]] = []
    receipt_year = receipt.receipt_day.year if receipt.receipt_day else None

    for dp in cc_dp_rows:
        matched_ccs = cc_by_drp.get(int(dp.dr_payment_id), [])
        if not matched_ccs:
            amt = _q2(_q2(dp.credit) - _q2(dp.debit))
            if amt == ZERO:
                continue
            eff_drv = primary_driver_id
            curb_credit_items.append(
                {
                    "dr_payment_id": dp.dr_payment_id,
                    "cc_dr_tran_id": None,
                    "driver_id": eff_drv,
                    "norm_hack": primary_hack,
                    "date": dp.dr_payment_date,
                    "date_display": _format_short_datetime(dp.dr_payment_date, ref_year=receipt_year),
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
            eff_drv, eff_hack = _resolve_cc_attribution(cc.dr_prof_lic)
            amt = _cc_effective_amount(cc)
            raw_tnum = (cc.trip_num or "").strip()
            trip_ref = raw_tnum if (raw_tnum and raw_tnum != "0") else ((cc.cr_number or "").strip() or str(cc.cc_dr_tran_id))
            note_text = (cc.note or "").strip()
            source_label = classify_cc_source(cc)
            cc_trip_items.append(
                {
                    "dr_payment_id": dp.dr_payment_id,
                    "cc_dr_tran_id": cc.cc_dr_tran_id,
                    "driver_id": eff_drv,
                    "norm_hack": eff_hack,
                    "date": cc.tr_date or dp.dr_payment_date,
                    "date_display": _format_short_datetime(cc.tr_date or dp.dr_payment_date, ref_year=receipt_year),
                    "trip_num": trip_ref,
                    "card_ref": (cc.cr_number or "").strip(),
                    "ehail_name": (cc.ehail_name or "").strip(),
                    "note": note_text,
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

    secondary_entries = sorted(
        (info for info in shift_driver_by_hack.values() if not info["is_primary"]),
        key=lambda info: (info["name"].lower(), info["norm_hack"]),
    )
    secondary_driver_ids = [int(info["driver_id"]) for info in secondary_entries]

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
        "primary_hack": primary_hack,
        "secondary_entries": secondary_entries,
        "secondary_driver_ids": secondary_driver_ids,
        "shift_driver_by_hack": shift_driver_by_hack,
        "shift_driver_by_id": shift_driver_by_id,
        "shift_hacks_from_trips": shift_hacks_from_trips,
        "driver_count": max(1, (1 if primary_driver_id else 0) + len(secondary_entries)),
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
    shift_driver_by_hack: dict[str, dict[str, Any]],
    shift_driver_by_id: dict[int, dict[str, Any]],
    shift_hacks_from_trips: set[str],
    cc_trip_items: list[dict[str, Any]],
    curb_credit_items: list[dict[str, Any]],
    trip_summaries: list[PosReceiptTripSummary],
    tax_dps: list[PosReceiptDriverPayment],
    exptypes: dict[int, PosExpType],
    matched_ezpass_by_drv: dict[int, Decimal],
    matched_tickets_by_drv: dict[int, Decimal],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[int, dict[str, Any]], Decimal, bool]:
    """
    Build the unified per-driver Trip & Statutory Fee Breakdown table and Medallion Total footer
    using strict hack-license attribution.
    - Omits a non-driving Primary Lessee (MANAGER with 0 trips, $0 CC/cash/taxes/tolls/tickets)
      whenever >= 1 Secondary shift driver is present.
    - Guarantees Medallion Total `total_fees` reconciles penny-for-penny with billed
      `DRIVERPAYMENT` taxes (adding an `Adjustment / Unassigned` row if needed).
    """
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
    unassigned_cc = ZERO
    unassigned_trips = 0

    cc_count_by_drv: dict[int, int] = defaultdict(int)
    for item in cc_trip_items:
        did = int(item["driver_id"] or 0)
        if did == 0:
            unassigned_cc = _q2(unassigned_cc + _q2(item["amount"]))
            unassigned_trips += 1
        else:
            cc_count_by_drv[did] += 1
            stats_by_drv[did]["cc_amt"] = _q2(stats_by_drv[did]["cc_amt"] + _q2(item["amount"]))
    for item in curb_credit_items:
        did = int(item["driver_id"] or 0)
        if did == 0:
            unassigned_cc = _q2(unassigned_cc + _q2(item["amount"]))
        else:
            stats_by_drv[did]["cc_amt"] = _q2(stats_by_drv[did]["cc_amt"] + _q2(item["amount"]))

    # Aggregate pos_receipt_trip_summary strictly by normalized driver_lic
    ts_fee_total = ZERO
    for ts in trip_summaries:
        h = _norm_hack(ts.driver_lic)
        if h and h in shift_driver_by_hack:
            did = int(shift_driver_by_hack[h]["driver_id"])
        elif len(shift_hacks_from_trips) == 0:
            did = primary_driver_id
        else:
            did = 0
        st = stats_by_drv[did]
        st["trips"] += int(ts.total_trip_count or 0)
        st["cash_trips"] += int(ts.cash_trip_count or 0)
        st["cash"] = _q2(st["cash"] + _q2(ts.cash_total))
        for field_name, _lbl in TAX_SUMMARY_FIELDS:
            val = _q2(getattr(ts, field_name, ZERO))
            if val != ZERO:
                st[field_name] = _q2(st[field_name] + val)
                ts_fee_total = _q2(ts_fee_total + val)

    # Billed DRIVERPAYMENT tax total + per-bucket breakdown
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

    # Fallback: if TRIPDATA summary had zero fees while DRIVERPAYMENT had billed taxes
    if ts_fee_total == ZERO and dp_tax_total != ZERO:
        fallback_did = (
            next(iter(shift_driver_by_hack.values()))["driver_id"]
            if len(shift_driver_by_hack) == 1
            else primary_driver_id
        )
        for dp in tax_dps:
            amt = _q2(_q2(dp.debit) - _q2(dp.credit))
            if amt == ZERO:
                continue
            bucket = _map_tax_bucket(int(dp.exptype), exptypes, dp.note or "")
            if bucket:
                stats_by_drv[fallback_did][bucket] = _q2(stats_by_drv[fallback_did][bucket] + amt)
            else:
                stats_by_drv[fallback_did]["other_fees"] = _q2(stats_by_drv[fallback_did]["other_fees"] + amt)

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

    # Guardrail #3: determine if Primary is a non-driving Manager (0 trips/CC/cash/taxes/tolls/tickets)
    has_secondaries = any(did != primary_driver_id for did in ordered_driver_ids)
    p_st = stats_by_drv[primary_driver_id]
    primary_fees = _q2(
        p_st["mta_tax"]
        + p_st["imp_surcharge"]
        + p_st["congestion_surcharge"]
        + p_st["crz_fee"]
        + p_st["airport_fee"]
        + p_st["other_fees"]
    )
    primary_has_shift_activity = bool(
        p_st["trips"] > 0
        or cc_count_by_drv.get(primary_driver_id, 0) > 0
        or p_st["cc_amt"] != ZERO
        or p_st["cash"] != ZERO
        or primary_fees != ZERO
        or matched_ezpass_by_drv.get(primary_driver_id, ZERO) != ZERO
        or matched_tickets_by_drv.get(primary_driver_id, ZERO) != ZERO
    )
    omit_primary_manager = has_secondaries and not primary_has_shift_activity

    rows: list[dict[str, Any]] = []
    by_driver_formatted: dict[int, dict[str, Any]] = {}

    for did in ordered_driver_ids:
        info = shift_driver_by_id.get(did)
        d_name = info["name"] if info else _driver_display_name(None, did)
        d_hack = info["norm_hack"] if info else (str(abs(did)) if did < 0 else "")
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
        if did == primary_driver_id and omit_primary_manager:
            continue
        rows.append(formatted)

    # Include any unassigned trip/CC/fee bucket (did == 0) + exact fee reconciliation delta
    unassigned_st = stats_by_drv[0]
    unassigned_st["cc_amt"] = _q2(unassigned_st["cc_amt"] + unassigned_cc)
    if unassigned_st["trips"] == 0 and unassigned_trips > 0:
        unassigned_st["trips"] = unassigned_trips
    unassigned_fees = _q2(
        unassigned_st["mta_tax"]
        + unassigned_st["imp_surcharge"]
        + unassigned_st["congestion_surcharge"]
        + unassigned_st["crz_fee"]
        + unassigned_st["airport_fee"]
        + unassigned_st["other_fees"]
    )

    sum_mta = _q2(sum((r["mta"] for r in rows), ZERO) + unassigned_st["mta_tax"])
    sum_imp = _q2(sum((r["imp"] for r in rows), ZERO) + unassigned_st["imp_surcharge"])
    sum_cong = _q2(sum((r["cong"] for r in rows), ZERO) + unassigned_st["congestion_surcharge"])
    sum_crz = _q2(sum((r["crz"] for r in rows), ZERO) + unassigned_st["crz_fee"])
    sum_air = _q2(sum((r["air"] for r in rows), ZERO) + unassigned_st["airport_fee"])
    sum_fees = _q2(sum((r["total_fees"] for r in rows), ZERO) + unassigned_fees)

    target_taxes = dp_tax_total if dp_tax_total != ZERO else sum_fees
    fee_delta = _q2(target_taxes - sum_fees)
    has_unassigned_activity = bool(
        unassigned_st["trips"] > 0
        or unassigned_st["cc_amt"] != ZERO
        or unassigned_st["cash"] != ZERO
        or unassigned_fees != ZERO
        or fee_delta != ZERO
    )
    if has_unassigned_activity:
        adj_st = dict(unassigned_st)
        if fee_delta != ZERO:
            bucketed_dp_sum = _q2(sum(dp_buckets_total.values(), ZERO))
            if dp_unbucketed_total == ZERO and bucketed_dp_sum == dp_tax_total:
                adj_st["mta_tax"] = _q2(adj_st["mta_tax"] + dp_buckets_total["mta_tax"] - sum_mta)
                adj_st["imp_surcharge"] = _q2(adj_st["imp_surcharge"] + dp_buckets_total["imp_surcharge"] - sum_imp)
                adj_st["congestion_surcharge"] = _q2(adj_st["congestion_surcharge"] + dp_buckets_total["congestion_surcharge"] - sum_cong)
                adj_st["crz_fee"] = _q2(adj_st["crz_fee"] + dp_buckets_total["crz_fee"] - sum_crz)
                adj_st["airport_fee"] = _q2(adj_st["airport_fee"] + dp_buckets_total["airport_fee"] - sum_air)
                added_bucket_delta = _q2(
                    (dp_buckets_total["mta_tax"] - sum_mta)
                    + (dp_buckets_total["imp_surcharge"] - sum_imp)
                    + (dp_buckets_total["congestion_surcharge"] - sum_cong)
                    + (dp_buckets_total["crz_fee"] - sum_crz)
                    + (dp_buckets_total["airport_fee"] - sum_air)
                )
                adj_st["other_fees"] = _q2(adj_st["other_fees"] + fee_delta - added_bucket_delta)
            else:
                adj_st["other_fees"] = _q2(adj_st["other_fees"] + fee_delta)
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

    return serialized_rows, totals, by_driver_formatted, target_taxes, omit_primary_manager


def _parse_positive_trip_num(raw: Any) -> int | None:
    """Return positive int trip_num when raw is a positive integer/digit string, else None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip()
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    return None


def _fmt_detail_cell(val: Decimal) -> str:
    """Compact cell formatter for 11-column Trip Detail rows ('—' for zero, exact '$X.XX' otherwise)."""
    dec = _q2(val)
    if dec == ZERO:
        return "—"
    return _fmt_currency(dec)


def _sum_trip_detail_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    cc_amt = _q2(sum((_q2(r["cc_amt"]) for r in rows), ZERO))
    cash = _q2(sum((_q2(r["cash"]) for r in rows), ZERO))
    mta = _q2(sum((_q2(r["mta"]) for r in rows), ZERO))
    imp = _q2(sum((_q2(r["imp"]) for r in rows), ZERO))
    cong = _q2(sum((_q2(r["cong"]) for r in rows), ZERO))
    crz = _q2(sum((_q2(r["crz"]) for r in rows), ZERO))
    air = _q2(sum((_q2(r["air"]) for r in rows), ZERO))
    fees = _q2(sum((_q2(r["fees"]) for r in rows), ZERO))
    return {
        "count": len(rows),
        "cc_amt": str(cc_amt),
        "cc_amt_display": _fmt_currency(cc_amt),
        "cash": str(cash),
        "cash_display": _fmt_currency(cash),
        "mta": str(mta),
        "mta_display": _fmt_currency(mta),
        "imp": str(imp),
        "imp_display": _fmt_currency(imp),
        "cong": str(cong),
        "cong_display": _fmt_currency(cong),
        "crz": str(crz),
        "crz_display": _fmt_currency(crz),
        "air": str(air),
        "air_display": _fmt_currency(air),
        "fees": str(fees),
        "fees_display": _fmt_currency(fees),
    }


def _resolve_trip_driver_id(
    raw_driver_lic: str | None,
    *,
    primary_driver_id: int,
    shift_driver_by_hack: dict[str, dict[str, Any]],
    shift_hacks_from_trips: set[str],
) -> tuple[int, str]:
    """Attribute a pos_receipt_trips / pos_receipt_trip_summary row to a driver_id & norm_hack."""
    h = _norm_hack(raw_driver_lic)
    if h and h in shift_driver_by_hack:
        return int(shift_driver_by_hack[h]["driver_id"]), h
    if len(shift_hacks_from_trips) == 1:
        sole_h = next(iter(shift_hacks_from_trips))
        return int(shift_driver_by_hack[sole_h]["driver_id"]), sole_h
    if len(shift_hacks_from_trips) == 0:
        return primary_driver_id, ""
    return 0, ""


def _estimate_net_trips_from_amount(amount: Decimal, unit_rate: Decimal) -> int | None:
    """When only aggregate tax amounts exist (no pos_receipt_trips), derive exact integer trip count if divisible."""
    dec = _q2(amount)
    if dec == ZERO:
        return 0
    if unit_rate <= ZERO:
        return None
    quotient = dec / unit_rate
    if quotient == quotient.to_integral_value():
        return int(quotient)
    return None


def _build_statutory_tax_summary(
    *,
    scoped_trip_rows: list[Any],
    scoped_trip_summaries: list[Any],
    billed_taxes_total: Decimal,
    short_name: str,
    dp_buckets_total: dict[str, Decimal] | None = None,
) -> dict[str, Any]:
    """
    Build Section 2 — Statutory Taxes & Surcharges Summary (NY Tax Law Arts. 28/28-A).
    - Counts net trips accurately across reversals (+1 for positive tax row, -1 for negative reversal).
    - Reconciles penny-for-penny with `billed_taxes_total` (`SUM(rows) == billed_taxes_total` to $0.00),
      appending `Statutory Fee Adjustment` ONLY if a non-zero delta exists.
    - Generates the concise 2-line driver note (meter activity + reversal callout if any + timing disclosure).
    """
    billed_target = _q2(billed_taxes_total)
    rows: list[dict[str, Any]] = []

    net_trips = 0
    net_card_trips = 0
    net_cash_trips = 0
    cash_total = ZERO
    reversal_count = 0
    reversal_total = ZERO

    if scoped_trip_rows:
        counts: dict[str, int] = {f: 0 for f, _l, _r in STATUTORY_TAX_SPEC}
        amounts: dict[str, Decimal] = {f: ZERO for f, _l, _r in STATUTORY_TAX_SPEC}

        for tr in scoped_trip_rows:
            row_fees = ZERO
            for field_name, _label, _rate in STATUTORY_TAX_SPEC:
                val = _q2(getattr(tr, field_name, ZERO))
                if val > ZERO:
                    counts[field_name] += 1
                    amounts[field_name] = _q2(amounts[field_name] + val)
                elif val < ZERO:
                    counts[field_name] -= 1
                    amounts[field_name] = _q2(amounts[field_name] + val)
                row_fees = _q2(row_fees + val)

            is_cash = int(getattr(tr, "trip_type", 0) or 0) == 0
            if row_fees < ZERO:
                reversal_count += 1
                reversal_total = _q2(reversal_total + row_fees)
                net_trips -= 1
                if is_cash:
                    net_cash_trips -= 1
                else:
                    net_card_trips -= 1
            else:
                net_trips += 1
                if is_cash:
                    net_cash_trips += 1
                else:
                    net_card_trips += 1
            if is_cash:
                cash_total = _q2(cash_total + _q2(getattr(tr, "amount", ZERO)))

        for field_name, label, _rate in STATUTORY_TAX_SPEC:
            amt = amounts[field_name]
            cnt = counts[field_name]
            rows.append(
                {
                    "key": field_name,
                    "label": label,
                    "net_trips": cnt,
                    "net_trips_display": str(cnt),
                    "amount": str(amt),
                    "amount_display": _fmt_currency(amt),
                    "is_adjustment": False,
                }
            )
    else:
        amounts = {f: ZERO for f, _l, _r in STATUTORY_TAX_SPEC}
        if scoped_trip_summaries:
            for ts in scoped_trip_summaries:
                t_cnt = int(getattr(ts, "total_trip_count", 0) or 0)
                c_cnt = int(getattr(ts, "cash_trip_count", 0) or 0)
                net_trips += t_cnt
                net_cash_trips += c_cnt
                net_card_trips += max(0, t_cnt - c_cnt)
                cash_total = _q2(cash_total + _q2(getattr(ts, "cash_total", ZERO)))
                for field_name, _label, _rate in STATUTORY_TAX_SPEC:
                    amounts[field_name] = _q2(amounts[field_name] + _q2(getattr(ts, field_name, ZERO)))
        elif dp_buckets_total:
            for field_name, _label, _rate in STATUTORY_TAX_SPEC:
                amounts[field_name] = _q2(dp_buckets_total.get(field_name, ZERO))

        for field_name, label, unit_rate in STATUTORY_TAX_SPEC:
            amt = amounts[field_name]
            est_cnt = _estimate_net_trips_from_amount(amt, unit_rate)
            rows.append(
                {
                    "key": field_name,
                    "label": label,
                    "net_trips": est_cnt,
                    "net_trips_display": str(est_cnt) if est_cnt is not None else "—",
                    "amount": str(amt),
                    "amount_display": _fmt_currency(amt),
                    "is_adjustment": False,
                }
            )

    raw_sum = _q2(sum((_q2(r["amount"]) for r in rows), ZERO))
    adj_delta = _q2(billed_target - raw_sum)
    if adj_delta != ZERO:
        rows.append(
            {
                "key": "adjustment",
                "label": "Statutory Fee Adjustment",
                "net_trips": None,
                "net_trips_display": "—",
                "amount": str(adj_delta),
                "amount_display": _fmt_currency(adj_delta),
                "is_adjustment": True,
            }
        )

    final_total = _q2(raw_sum + adj_delta)
    total_disp, total_tone = _fmt_bridge_charge(final_total)

    activity_note = ""
    if net_trips != 0 or cash_total != ZERO or reversal_count > 0:
        trip_word = "trip" if abs(net_trips) == 1 else "trips"
        activity_note = (
            f"Meter activity: {net_trips} net {trip_word} "
            f"({net_card_trips} card, {net_cash_trips} cash; "
            f"{_fmt_currency(cash_total)} cash kept by driver — informational, not settled by {short_name})."
        )
        if reversal_count > 0:
            rev_word = "reversal" if reversal_count == 1 else "reversals"
            activity_note += f" Includes {reversal_count} fee {rev_word} totaling {_fmt_currency(reversal_total)}."

    timing_note = (
        "Statutory meter taxes are billed once per trip when recorded. "
        "Late-week credit card payouts appear in Section 1 on the statement in which Curb settles them."
    )

    has_activity = bool(
        final_total != ZERO
        or net_trips != 0
        or cash_total != ZERO
        or reversal_count > 0
        or any(_q2(r["amount"]) != ZERO for r in rows)
    )

    return {
        "rows": rows,
        "has_adjustment": adj_delta != ZERO,
        "adjustment_amount": str(adj_delta),
        "total": str(final_total),
        "total_display": _fmt_currency(final_total),
        "total_bridge_display": total_disp,
        "total_bridge_tone": total_tone,
        "net_trips": net_trips,
        "net_card_trips": net_card_trips,
        "net_cash_trips": net_cash_trips,
        "cash_total": str(cash_total),
        "cash_total_display": _fmt_currency(cash_total),
        "reversal_count": reversal_count,
        "reversal_total": str(reversal_total),
        "reversal_total_display": _fmt_currency(reversal_total),
        "activity_note": activity_note,
        "timing_note": timing_note,
        "has_activity": has_activity,
    }


def _build_trip_detail_rows(
    *,
    trip_rows: list[Any],
    cc_trip_items: list[dict[str, Any]],
    curb_credit_items: list[dict[str, Any]],
    primary_driver_id: int,
    shift_driver_by_hack: dict[str, dict[str, Any]],
    shift_driver_by_id: dict[int, dict[str, Any]],
    shift_hacks_from_trips: set[str],
    ordered_driver_ids: list[int],
    omit_primary_manager: bool,
    billed_taxes_total: Decimal,
    ref_year: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """
    Merge per-trip `pos_receipt_trips` (TRIPDATA) with settled `cc_trans` (CC_DR_TRAN)
    for internal staff auditability (Fleet 2.0 Web UI drawer — NOT rendered on driver PDFs):
      - Negative statutory fee rows (`fees < 0`) are strictly classified as `Fee Rev` (never `CC (Pend)` or `Cash`).
      - Unmatched positive meter card rows (`trip_type != 0`) are classified as `Card (Meter)` (never `CC (Pend)`).
      - Cross-year timestamps include `'YY` suffix relative to `ref_year`.
    """
    # 1. Resolve driver attribution & index pos_receipt_trips by (norm_hack, int_trip_num)
    trip_meta: list[tuple[Any, int, str, int | None]] = []
    trip_by_hack_num: dict[tuple[str, int], int] = {}
    trip_by_num_single: dict[int, int] = {}
    single_driver_mode = len(shift_hacks_from_trips) <= 1

    for tr in trip_rows:
        did, eff_h = _resolve_trip_driver_id(
            tr.driver_lic,
            primary_driver_id=primary_driver_id,
            shift_driver_by_hack=shift_driver_by_hack,
            shift_hacks_from_trips=shift_hacks_from_trips,
        )
        tnum = _parse_positive_trip_num(tr.trip_num)
        tid = int(tr.triplog_id)
        trip_meta.append((tr, did, eff_h, tnum))
        if tnum is not None:
            if (eff_h, tnum) not in trip_by_hack_num:
                trip_by_hack_num[(eff_h, tnum)] = tid
            if single_driver_mode and tnum not in trip_by_num_single:
                trip_by_num_single[tnum] = tid

    # 2. Match settled cc_trans onto pos_receipt_trips using pre-resolved norm_hack
    matched_ccs_by_triplog: dict[int, list[dict[str, Any]]] = defaultdict(list)
    unmatched_cc_items: list[dict[str, Any]] = []

    for cc_item in cc_trip_items:
        eff_hack = cc_item.get("norm_hack") or ""
        tnum = _parse_positive_trip_num(cc_item.get("trip_num"))
        target_tid: int | None = None
        if tnum is not None:
            target_tid = trip_by_hack_num.get((eff_hack, tnum))
            if target_tid is None and single_driver_mode:
                target_tid = trip_by_num_single.get(tnum)
        if target_tid is not None:
            matched_ccs_by_triplog[target_tid].append(cc_item)
        else:
            unmatched_cc_items.append(cc_item)

    # 3. Build unified detail rows for staff audit drawer
    detail_entries: list[tuple[tuple[float, int, int], dict[str, Any]]] = []

    for tr, did, eff_h, tnum in trip_meta:
        tid = int(tr.triplog_id)
        matched = matched_ccs_by_triplog.get(tid, [])
        cc_amt = _q2(sum((_q2(c["amount"]) for c in matched), ZERO))
        cash_amt = _q2(tr.amount) if int(tr.trip_type or 0) == 0 else ZERO

        mta = _q2(tr.mta_tax)
        imp = _q2(tr.imp_surcharge)
        cong = _q2(tr.congestion_surcharge)
        crz = _q2(tr.crz_fee)
        air = _q2(tr.airport_fee)
        fees = _q2(mta + imp + cong + crz + air)

        if fees < ZERO:
            type_label = "Fee Rev"
        elif matched:
            sources = {c.get("source") or "CC" for c in matched}
            if "Curb" in sources and "Curb Tips" in sources:
                type_label = "Curb+Tip"
            elif "Curb Tips" in sources:
                type_label = "Curb Tips"
            elif "Curb" in sources:
                type_label = "Curb"
            elif "E-Hail" in sources:
                type_label = "E-Hail"
            else:
                type_label = "CC"
        else:
            if int(tr.trip_type or 0) == 0:
                type_label = "Cash"
            else:
                type_label = "Card (Meter)"

        dt_val = tr.drop_time
        ts_val = dt_val.timestamp() if isinstance(dt_val, datetime) else 0.0
        d_info = shift_driver_by_id.get(did)
        row_dict = {
            "driver_id": did,
            "driver_name": d_info["name"] if d_info else "UNKNOWN",
            "norm_hack": eff_h,
            "drop_time_display": _format_short_datetime(dt_val, ref_year=ref_year),
            "trip_num": str(tnum) if tnum is not None else "—",
            "type": type_label,
            "cc_amt": str(cc_amt),
            "cc_amt_display": _fmt_detail_cell(cc_amt),
            "cash": str(cash_amt),
            "cash_display": _fmt_detail_cell(cash_amt),
            "mta": str(mta),
            "mta_display": _fmt_detail_cell(mta),
            "imp": str(imp),
            "imp_display": _fmt_detail_cell(imp),
            "cong": str(cong),
            "cong_display": _fmt_detail_cell(cong),
            "crz": str(crz),
            "crz_display": _fmt_detail_cell(crz),
            "air": str(air),
            "air_display": _fmt_detail_cell(air),
            "fees": str(fees),
            "fees_display": _fmt_detail_cell(fees),
            "is_adjustment": False,
            "is_reversal": fees < ZERO,
        }
        detail_entries.append(((ts_val, tnum or 0, tid), row_dict))

    for cc_item in unmatched_cc_items:
        type_label = cc_item.get("source") or "CC"

        did = int(cc_item.get("driver_id") or 0)
        d_info = shift_driver_by_id.get(did)
        raw_tnum = (cc_item.get("trip_num") or "").strip()
        tnum = _parse_positive_trip_num(raw_tnum)
        tnum_disp = raw_tnum if (raw_tnum and raw_tnum != "0") else "—"
        cc_amt = _q2(cc_item["amount"])
        dt_val = cc_item.get("date")
        ts_val = dt_val.timestamp() if isinstance(dt_val, datetime) else 0.0
        cid = int(cc_item.get("cc_dr_tran_id") or 0)
        row_dict = {
            "driver_id": did,
            "driver_name": d_info["name"] if d_info else "UNKNOWN",
            "norm_hack": cc_item.get("norm_hack") or "",
            "drop_time_display": _format_short_datetime(dt_val, ref_year=ref_year),
            "trip_num": tnum_disp,
            "type": type_label,
            "cc_amt": str(cc_amt),
            "cc_amt_display": _fmt_detail_cell(cc_amt),
            "cash": "0.00",
            "cash_display": "—",
            "mta": "0.00",
            "mta_display": "—",
            "imp": "0.00",
            "imp_display": "—",
            "cong": "0.00",
            "cong_display": "—",
            "crz": "0.00",
            "crz_display": "—",
            "air": "0.00",
            "air_display": "—",
            "fees": "0.00",
            "fees_display": "—",
            "is_adjustment": False,
            "is_reversal": False,
        }
        detail_entries.append(((ts_val, tnum or 0, 10**12 + cid), row_dict))

    for adj in curb_credit_items:
        did = int(adj.get("driver_id") or 0)
        d_info = shift_driver_by_id.get(did)
        cc_amt = _q2(adj["amount"])
        dt_val = adj.get("date")
        ts_val = dt_val.timestamp() if isinstance(dt_val, datetime) else 0.0
        drp_id = int(adj.get("dr_payment_id") or 0)
        row_dict = {
            "driver_id": did,
            "driver_name": d_info["name"] if d_info else "UNKNOWN",
            "norm_hack": adj.get("norm_hack") or "",
            "drop_time_display": _format_short_datetime(dt_val, ref_year=ref_year),
            "trip_num": adj.get("trip_num") or "—",
            "type": "CC Adj",
            "cc_amt": str(cc_amt),
            "cc_amt_display": _fmt_detail_cell(cc_amt),
            "cash": "0.00",
            "cash_display": "—",
            "mta": "0.00",
            "mta_display": "—",
            "imp": "0.00",
            "imp_display": "—",
            "cong": "0.00",
            "cong_display": "—",
            "crz": "0.00",
            "crz_display": "—",
            "air": "0.00",
            "air_display": "—",
            "fees": "0.00",
            "fees_display": "—",
            "is_adjustment": False,
            "is_reversal": False,
        }
        detail_entries.append(((ts_val, 0, 2 * 10**12 + drp_id), row_dict))

    detail_entries.sort(key=lambda pair: pair[0])
    all_rows = [pair[1] for pair in detail_entries]

    # When pos_receipt_trips IS populated and billed taxes differ by a rounding adjustment,
    # append a Fee Adjustment row so staff audit table total matches Bridge Taxes to $0.00.
    if trip_rows and billed_taxes_total != ZERO:
        sum_row_fees = _q2(sum((_q2(r["fees"]) for r in all_rows), ZERO))
        fee_delta = _q2(billed_taxes_total - sum_row_fees)
        if fee_delta != ZERO:
            all_rows.append(
                {
                    "driver_id": 0,
                    "driver_name": "Adjustment",
                    "norm_hack": "",
                    "drop_time_display": "—",
                    "trip_num": "—",
                    "type": "Fee Adj",
                    "cc_amt": "0.00",
                    "cc_amt_display": "—",
                    "cash": "0.00",
                    "cash_display": "—",
                    "mta": "0.00",
                    "mta_display": "—",
                    "imp": "0.00",
                    "imp_display": "—",
                    "cong": "0.00",
                    "cong_display": "—",
                    "crz": "0.00",
                    "crz_display": "—",
                    "air": "0.00",
                    "air_display": "—",
                    "fees": str(fee_delta),
                    "fees_display": _fmt_currency(fee_delta),
                    "is_adjustment": True,
                    "is_reversal": False,
                }
            )

    # Group by shift driver on multi-driver Primary statements (omitting non-driving Manager)
    rows_by_drv: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in all_rows:
        rows_by_drv[int(r["driver_id"])].append(r)

    active_group_dids: list[int] = []
    for did in ordered_driver_ids:
        if did == primary_driver_id and omit_primary_manager:
            continue
        if rows_by_drv.get(did):
            active_group_dids.append(did)
    if rows_by_drv.get(0):
        active_group_dids.append(0)

    detail_groups: list[dict[str, Any]] = []
    non_zero_driver_groups = [did for did in active_group_dids if did != 0]
    if len(non_zero_driver_groups) >= 2:
        for did in active_group_dids:
            g_rows = rows_by_drv[did]
            d_info = shift_driver_by_id.get(did)
            detail_groups.append(
                {
                    "driver_id": did,
                    "driver_name": d_info["name"] if d_info else "Adjustment / Unassigned",
                    "hack_license": d_info["norm_hack"] if d_info else "",
                    "rows": g_rows,
                    "totals": _sum_trip_detail_rows(g_rows),
                }
            )

    overall_totals = _sum_trip_detail_rows(all_rows)
    return all_rows, detail_groups, overall_totals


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
    trip_rows: list[PosReceiptTrip] = bundle.get("trip_rows") or []

    norm_role = (role or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    primary_driver_id = analysis["primary_driver_id"]
    shift_driver_by_hack = analysis["shift_driver_by_hack"]
    shift_driver_by_id = analysis["shift_driver_by_id"]
    target_driver_id = int(driver_id) if driver_id is not None and int(driver_id) != 0 else primary_driver_id
    target_info = shift_driver_by_id.get(target_driver_id)
    target_driver = (target_info["driver_obj"] if target_info else None) or drivers_by_id.get(target_driver_id)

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

    receipt_year = receipt.receipt_day.year if receipt.receipt_day else None

    # Pre-attribute E-ZPass & Tickets strictly by normalized hack license (blank/0 -> UNKNOWN, driver_id=0)
    attributed_ezpass: list[dict[str, Any]] = []
    matched_ezpass_by_drv: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unknown_ezpass_total = ZERO
    for ez in ezpass_rows:
        h = _norm_hack(ez.driver_lic)
        info = shift_driver_by_hack.get(h) if h else None
        is_unknown = info is None
        eff_did = 0 if is_unknown else int(info["driver_id"])
        toll_amt = _q2(ez.toll)
        fee_amt = _q2(getattr(ez, "ezpass_com", ZERO))
        tot_amt = _q2(toll_amt + fee_amt)
        tot_disp, tot_tone = _fmt_bridge_charge(tot_amt)
        if is_unknown:
            unknown_ezpass_total = _q2(unknown_ezpass_total + tot_amt)
        else:
            matched_ezpass_by_drv[eff_did] = _q2(matched_ezpass_by_drv[eff_did] + tot_amt)
        attributed_ezpass.append(
            {
                "driver_id": eff_did,
                "norm_hack": h,
                "driver_name": "UNKNOWN" if is_unknown else info["name"],
                "is_unknown": is_unknown,
                "is_unassigned": is_unknown,
                "date_display": _format_short_datetime(ez.tran_date, ref_year=receipt_year),
                "location": _format_ezpass_location(ez.exit_lane, ez.exit_plaza),
                "plaza": _format_ezpass_location(ez.exit_lane, ez.exit_plaza),
                "lane": (ez.exit_lane or "").strip(),
                "tag": (ez.tag or "").strip(),
                "toll": str(toll_amt),
                "toll_display": _fmt_currency(toll_amt),
                "fee": str(fee_amt),
                "fee_display": _fmt_currency(fee_amt),
                "amount": str(tot_amt),
                "amount_display": tot_disp,
                "amount_tone": tot_tone,
            }
        )

    attributed_tickets: list[dict[str, Any]] = []
    matched_tickets_by_drv: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unknown_tickets_total = ZERO
    for tk in ticket_rows:
        h = _norm_hack(tk.driver_lic)
        info = shift_driver_by_hack.get(h) if h else None
        is_unknown = info is None
        eff_did = 0 if is_unknown else int(info["driver_id"])
        fine_amt = _q2(tk.amount)
        fee_amt = _q2(getattr(tk, "ticket_com", ZERO))
        tot_amt = _q2(fine_amt + fee_amt)
        tot_disp, tot_tone = _fmt_bridge_charge(tot_amt)
        if is_unknown:
            unknown_tickets_total = _q2(unknown_tickets_total + tot_amt)
        else:
            matched_tickets_by_drv[eff_did] = _q2(matched_tickets_by_drv[eff_did] + tot_amt)
        attributed_tickets.append(
            {
                "driver_id": eff_did,
                "norm_hack": h,
                "driver_name": "UNKNOWN" if is_unknown else info["name"],
                "is_unknown": is_unknown,
                "is_unassigned": is_unknown,
                "date_display": _format_clean_date(tk.ticket_date),
                "ticket_num": (tk.ticket_num or "—").strip(),
                "reason": (tk.ticket_reason or tk.note or "Violation / Ticket").strip(),
                "note": (tk.note or "").strip(),
                "fine": str(fine_amt),
                "fine_display": _fmt_currency(fine_amt),
                "fee": str(fee_amt),
                "fee_display": _fmt_currency(fee_amt),
                "amount": str(tot_amt),
                "amount_display": tot_disp,
                "amount_tone": tot_tone,
            }
        )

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
    cab_compliance = {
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

    tax_dps = [dp for dp in analysis["non_cc_activity_rows"] if _is_tax_exptype(int(dp.exptype), exptypes)]
    dp_billed_taxes_total = _q2(sum((_q2(dp.debit) - _q2(dp.credit) for dp in tax_dps), ZERO))
    ordered_driver_ids = ([primary_driver_id] if primary_driver_id else []) + analysis["secondary_driver_ids"]
    trip_fee_rows, trip_fee_totals, trip_fee_by_driver, total_taxes_amount, omit_primary_manager = _build_trip_fee_breakdown(
        ordered_driver_ids=ordered_driver_ids,
        primary_driver_id=primary_driver_id,
        shift_driver_by_hack=shift_driver_by_hack,
        shift_driver_by_id=shift_driver_by_id,
        shift_hacks_from_trips=analysis["shift_hacks_from_trips"],
        cc_trip_items=analysis["cc_trip_items"],
        curb_credit_items=analysis["curb_credit_items"],
        trip_summaries=trip_summaries,
        tax_dps=tax_dps,
        exptypes=exptypes,
        matched_ezpass_by_drv=matched_ezpass_by_drv,
        matched_tickets_by_drv=matched_tickets_by_drv,
    )

    trip_detail_rows, trip_detail_groups, trip_detail_totals = _build_trip_detail_rows(
        trip_rows=trip_rows,
        cc_trip_items=analysis["cc_trip_items"],
        curb_credit_items=analysis["curb_credit_items"],
        primary_driver_id=primary_driver_id,
        shift_driver_by_hack=shift_driver_by_hack,
        shift_driver_by_id=shift_driver_by_id,
        shift_hacks_from_trips=analysis["shift_hacks_from_trips"],
        ordered_driver_ids=ordered_driver_ids,
        omit_primary_manager=omit_primary_manager,
        billed_taxes_total=dp_billed_taxes_total,
        ref_year=receipt_year,
    )

    # =========================================================================
    # SECONDARY PAYLOAD — STRICT ALLOWLIST ISOLATION (ZERO MEDALLION / SAVINGS / LOAN / OTHER DRIVER / UNKNOWN DATA)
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

        # Strictly matched tolls/tickets belonging ONLY to target_driver_id (NEVER UNKNOWN / other drivers)
        own_ezpass = [
            {
                "date_display": ez["date_display"],
                "plaza": ez["plaza"],
                "location": ez["location"],
                "lane": ez["lane"],
                "tag": ez["tag"],
                "toll": ez["toll"],
                "toll_display": ez["toll_display"],
                "fee": ez["fee"],
                "fee_display": ez["fee_display"],
                "amount": ez["amount"],
                "amount_display": ez["amount_display"],
            }
            for ez in attributed_ezpass
            if not ez["is_unknown"] and int(ez["driver_id"]) == target_driver_id
        ]
        own_ezpass_total = _q2(matched_ezpass_by_drv.get(target_driver_id, ZERO))

        own_tickets = [
            {
                "date_display": tk["date_display"],
                "ticket_num": tk["ticket_num"],
                "reason": tk["reason"],
                "note": tk["note"],
                "fine": tk["fine"],
                "fine_display": tk["fine_display"],
                "fee": tk["fee"],
                "fee_display": tk["fee_display"],
                "amount": tk["amount"],
                "amount_display": tk["amount_display"],
            }
            for tk in attributed_tickets
            if not tk["is_unknown"] and int(tk["driver_id"]) == target_driver_id
        ]
        own_tickets_total = _q2(matched_tickets_by_drv.get(target_driver_id, ZERO))

        net_driver_cc_earnings = _q2(own_cc_earnings - own_taxes_total - own_ezpass_total - own_tickets_total)
        own_taxes_bridge_disp, own_taxes_bridge_tone = _fmt_bridge_charge(own_taxes_total)
        own_ezpass_bridge_disp, own_ezpass_bridge_tone = _fmt_bridge_charge(own_ezpass_total)
        own_tickets_bridge_disp, own_tickets_bridge_tone = _fmt_bridge_charge(own_tickets_total)
        own_tolls_tickets_total = _q2(own_ezpass_total + own_tickets_total)
        own_tolls_tickets_bridge_disp, own_tolls_tickets_bridge_tone = _fmt_bridge_charge(own_tolls_tickets_total)

        sec_detail_rows = [
            {
                "drop_time_display": r["drop_time_display"],
                "trip_num": r["trip_num"],
                "type": r["type"],
                "cc_amt": r["cc_amt"],
                "cc_amt_display": r["cc_amt_display"],
                "cash": r["cash"],
                "cash_display": r["cash_display"],
                "mta": r["mta"],
                "mta_display": r["mta_display"],
                "imp": r["imp"],
                "imp_display": r["imp_display"],
                "cong": r["cong"],
                "cong_display": r["cong_display"],
                "crz": r["crz"],
                "crz_display": r["crz_display"],
                "air": r["air"],
                "air_display": r["air_display"],
                "fees": r["fees"],
                "fees_display": r["fees_display"],
            }
            for r in trip_detail_rows
            if not r["is_adjustment"] and int(r["driver_id"]) == target_driver_id
        ]
        sec_detail_totals = _sum_trip_detail_rows(sec_detail_rows)

        # Strictly scope Section 2 statutory taxes to target_driver_id (never pulling other drivers or medallion-level adj)
        sec_scoped_trips = [
            tr
            for tr in trip_rows
            if _resolve_trip_driver_id(
                tr.driver_lic,
                primary_driver_id=primary_driver_id,
                shift_driver_by_hack=shift_driver_by_hack,
                shift_hacks_from_trips=analysis["shift_hacks_from_trips"],
            )[0]
            == target_driver_id
        ]
        sec_scoped_summaries = [
            ts
            for ts in trip_summaries
            if _resolve_trip_driver_id(
                ts.driver_lic,
                primary_driver_id=primary_driver_id,
                shift_driver_by_hack=shift_driver_by_hack,
                shift_hacks_from_trips=analysis["shift_hacks_from_trips"],
            )[0]
            == target_driver_id
        ]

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
        sec_distinct_trips = len({t["trip_num"] for t in unified_sec_trips if t["trip_num"]})
        sec_txns_len = len(unified_sec_trips)
        sec_cc_header_count = (
            f"{sec_txns_len} txn{'s' if sec_txns_len != 1 else ''} · {sec_distinct_trips} trip{'s' if sec_distinct_trips != 1 else ''}"
            if sec_distinct_trips > 0 and sec_txns_len != sec_distinct_trips
            else f"{sec_txns_len} trip{'s' if sec_txns_len != 1 else ''}"
        )

        sec_name = target_info["name"] if target_info else _driver_display_name(target_driver, target_driver_id)
        sec_hack = (
            target_info["hack_license"]
            if target_info
            else ((target_driver.hack_license or "").strip().upper() if target_driver else "")
        )

        from apps.core.models import TenantConfig

        tenant_vals = TenantConfig.get_cached_values()
        company_name = tenant_vals["company_name"]
        short_name = tenant_vals["short_name"]
        support_contact = tenant_vals["support_contact"]

        sec_statutory_tax_summary = _build_statutory_tax_summary(
            scoped_trip_rows=sec_scoped_trips,
            scoped_trip_summaries=sec_scoped_summaries,
            billed_taxes_total=own_taxes_total,
            short_name=short_name,
            dp_buckets_total=None,
        )

        return {
            "role": "SECONDARY",
            "company_name": company_name,
            "short_name": short_name,
            "logo_typst_path": tenant_vals["logo_typst_path"],
            "accent_hex": tenant_vals.get("pdf_accent_hex", "#0F172A"),
            "statement_number": str(receipt.receipt_id),
            "receipt_id": int(receipt.receipt_id),
            "receipt_date_display": _format_clean_date(receipt.receipt_day),
            "period_label": period_label,
            "medallion_no": med_no,
            "plate": plate,
            "support_contact": support_contact,
            "compliance": cab_compliance,
            "driver": {
                "driver_id": target_driver_id,
                "name": sec_name,
                "hack_license": sec_hack,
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
                "cc_distinct_trips_count": sec_distinct_trips,
                "cc_header_count": sec_cc_header_count,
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
                "cash_note": f"Cash kept by driver (informational — not settled by {short_name})",
                "unassigned_note": "Unassigned cab tolls/tickets (driver unknown) are excluded from this total; confirm with your primary lessee.",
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
            "statutory_tax_summary": sec_statutory_tax_summary,
            "trip_detail_rows": sec_detail_rows,
            "trip_detail_totals": sec_detail_totals,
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
    prev_taxi_id = bundle.get("prev_taxi_id")
    prev_med_no = (bundle.get("prev_medallion_no") or "").strip().upper()

    prev_balance_ref = ""
    if prev_bal != ZERO and prev_receipt_id:
        prev_date_str = _format_clean_date(prev_receipt_day) if prev_receipt_day else ""
        diff_cab = bool(prev_taxi_id and int(prev_taxi_id) != int(receipt.taxi_id or 0) and prev_med_no)
        if diff_cab:
            if prev_date_str and prev_date_str != "—":
                prev_balance_ref = f"Carried from Statement #{prev_receipt_id} (Medallion {prev_med_no} · {prev_date_str})"
            else:
                prev_balance_ref = f"Carried from Statement #{prev_receipt_id} (Medallion {prev_med_no})"
        elif prev_date_str and prev_date_str != "—":
            prev_balance_ref = f"Carried from Statement #{prev_receipt_id} · {prev_date_str}"
        else:
            prev_balance_ref = f"Carried from Statement #{prev_receipt_id}"

    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    company_name = tenant_vals["company_name"]
    short_name = tenant_vals["short_name"]
    support_contact = tenant_vals["support_contact"]

    method_short = "ACH" if (ach_batch_num or "ach" in payment_method_label.lower()) else payment_method_label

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
            hero_subtitle = f"Credit balance held on your account by {company_name}"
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
        hero_label = f"Balance Owed to {short_name}"
        hero_amount_display = _fmt_currency(abs(ending_bal))
        hero_tone = "red"
        if payment_val > ZERO:
            hero_subtitle = f"Payment received from you: {_fmt_currency(payment_val, show_plus=True)} · Remaining balance owed to {short_name}"
        elif payment_val < ZERO:
            hero_subtitle = f"Paid to you ({method_short}): {_fmt_currency(abs(payment_val), show_plus=True)} · Remaining balance owed to {short_name}"
        else:
            hero_subtitle = f"Carry-forward balance owed to {company_name}"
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

    # Strict partition of ALL non-CC DRIVERPAYMENT activity rows so visible Bridge rows ALWAYS sum to Total Charges to $0.00
    leasing_items: list[tuple[tuple, dict[str, Any]]] = []
    garage_items: list[dict[str, Any]] = []
    loan_deposit_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []
    dp_taxes_total = ZERO
    dp_ezpass_total = ZERO
    dp_tickets_total = ZERO

    for dp in analysis["non_cc_activity_rows"]:
        exp_id = int(dp.exptype)
        amt = _q2(_q2(dp.debit) - _q2(dp.credit))
        if amt == ZERO:
            continue
        if _is_tax_exptype(exp_id, exptypes):
            dp_taxes_total = _q2(dp_taxes_total + amt)
            continue
        if _is_ezpass_exptype(exp_id, exptypes):
            dp_ezpass_total = _q2(dp_ezpass_total + amt)
            continue
        if _is_ticket_exptype(exp_id, exptypes):
            dp_tickets_total = _q2(dp_tickets_total + amt)
            continue

        meta = exptypes.get(exp_id)
        exp_name = (meta.expense_type if meta and meta.expense_type else f"Expense #{exp_id}").strip()
        receipt_grp = meta.receipt if meta else None
        amt_disp, amt_tone = _fmt_bridge_charge(amt)
        item_dict = {
            "exptype": exp_id,
            "label": exp_name,
            "note": (dp.note or "").strip(),
            "date_display": _format_short_date(dp.dr_payment_date, ref_year=receipt_year),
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
    # Bridge category totals strictly reflect DRIVERPAYMENT activity rows (including ticket_com / ezpass_com!)
    total_taxes_amount = dp_taxes_total
    ezpass_total = dp_ezpass_total
    tickets_total = dp_tickets_total

    # Build Primary Shift Drivers Summary & Contact table whenever >= 1 Secondary shift driver exists
    shift_drivers_summary: list[dict[str, Any]] = []
    if len(analysis["secondary_driver_ids"]) >= 1:
        for did in ordered_driver_ids:
            if did == primary_driver_id and omit_primary_manager:
                continue
            info = shift_driver_by_id.get(did)
            brk = trip_fee_by_driver.get(did)
            d_cc = _q2(brk["cc_amt"]) if brk else ZERO
            d_tax = _q2(brk["total_fees"]) if brk else ZERO
            d_ez = _q2(matched_ezpass_by_drv.get(did, ZERO))
            d_tk = _q2(matched_tickets_by_drv.get(did, ZERO))
            d_net = _q2(d_cc - d_tax - d_ez - d_tk)
            contact_parts = [p for p in ((info["phone"] if info else ""), (info["email"] if info else "")) if p]
            shift_drivers_summary.append(
                {
                    "driver_id": did,
                    "driver_name": info["name"] if info else _driver_display_name(None, did),
                    "hack_license": info["norm_hack"] if info else "",
                    "role": "Primary" if did == primary_driver_id else "Secondary",
                    "phone": info["phone"] if info else "",
                    "email": info["email"] if info else "",
                    "contact_line": " · ".join(contact_parts),
                    "is_unknown": False,
                    "cc_earnings": str(d_cc),
                    "cc_earnings_display": _fmt_currency(d_cc),
                    "taxes_display": _fmt_bridge_charge(d_tax)[0],
                    "ezpass_display": _fmt_bridge_charge(d_ez)[0],
                    "tickets_display": _fmt_bridge_charge(d_tk)[0],
                    "net_earnings": str(d_net),
                    "net_earnings_display": _fmt_currency(d_net),
                    "net_tone": "emerald" if d_net >= ZERO else "red",
                }
            )
        if unknown_ezpass_total != ZERO or unknown_tickets_total != ZERO:
            unk_net = _q2(-(unknown_ezpass_total + unknown_tickets_total))
            shift_drivers_summary.append(
                {
                    "driver_id": 0,
                    "driver_name": "UNKNOWN / UNASSIGNED",
                    "hack_license": "",
                    "role": "Unassigned",
                    "phone": "",
                    "email": "",
                    "contact_line": "Not matched to any shift driver",
                    "is_unknown": True,
                    "cc_earnings": "0.00",
                    "cc_earnings_display": "$0.00",
                    "taxes_display": "$0.00",
                    "ezpass_display": _fmt_bridge_charge(unknown_ezpass_total)[0],
                    "tickets_display": _fmt_bridge_charge(unknown_tickets_total)[0],
                    "net_earnings": str(unk_net),
                    "net_earnings_display": _fmt_currency(unk_net),
                    "net_tone": "amber",
                }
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
    compliance = cab_compliance

    # Primary-only Savings Account Summary (as of receipt_date)
    savings_summary = _build_primary_savings_summary(
        primary_driver=primary_driver,
        primary_driver_id=primary_driver_id,
        receipt=receipt,
        period_start=analysis["period_start"],
    )

    # Unified chronological CC Transactions list + grouped-by-driver view when >= 2 shift drivers
    unified_cc_trips: list[dict[str, Any]] = []
    trips_grouped_map: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for t in analysis["cc_trip_items"]:
        did = int(t["driver_id"] or 0)
        d_info = shift_driver_by_id.get(did)
        entry = {
            "driver_id": did,
            "date_display": t["date_display"],
            "driver_name": d_info["name"] if d_info else "UNKNOWN",
            "trip_num": t["trip_num"],
            "source": t["source"],
            "amount": str(t["amount"]),
            "amount_display": t["amount_display"],
        }
        unified_cc_trips.append(entry)
        trips_grouped_map[did].append(entry)

    for adj in analysis["curb_credit_items"]:
        did = int(adj["driver_id"] or 0)
        d_info = shift_driver_by_id.get(did)
        entry = {
            "driver_id": did,
            "date_display": adj["date_display"],
            "driver_name": d_info["name"] if d_info else "UNKNOWN",
            "trip_num": adj["trip_num"],
            "source": "CC Adj",
            "amount": str(adj["amount"]),
            "amount_display": adj["amount_display"],
        }
        unified_cc_trips.append(entry)
        trips_grouped_map[did].append(entry)

    cc_distinct_trips = len({t["trip_num"] for t in unified_cc_trips if t["trip_num"]})
    cc_txns_len = len(unified_cc_trips)
    cc_header_count = (
        f"{cc_txns_len} txn{'s' if cc_txns_len != 1 else ''} · {cc_distinct_trips} trip{'s' if cc_distinct_trips != 1 else ''}"
        if cc_distinct_trips > 0 and cc_txns_len != cc_distinct_trips
        else f"{cc_txns_len} trip{'s' if cc_txns_len != 1 else ''}"
    )

    active_cc_driver_ids = [did for did in ordered_driver_ids if trips_grouped_map.get(did)]
    if trips_grouped_map.get(0):
        active_cc_driver_ids.append(0)
    cc_trips_by_driver: list[dict[str, Any]] = []
    if len(active_cc_driver_ids) >= 2:
        for did in active_cc_driver_ids:
            grp_items = trips_grouped_map[did]
            grp_sub = _q2(sum((_q2(x["amount"]) for x in grp_items), ZERO))
            grp_distinct = len({x["trip_num"] for x in grp_items if x["trip_num"]})
            grp_len = len(grp_items)
            d_info = shift_driver_by_id.get(did)
            g_name = d_info["name"] if d_info else "UNASSIGNED"
            g_hack = d_info["norm_hack"] if d_info else ""
            g_count_lbl = (
                f"{grp_len} txn{'s' if grp_len != 1 else ''} · {grp_distinct} trip{'s' if grp_distinct != 1 else ''}"
                if grp_distinct > 0 and grp_len != grp_distinct
                else f"{grp_len} txn{'s' if grp_len != 1 else ''}"
            )
            cc_trips_by_driver.append(
                {
                    "driver_id": did,
                    "driver_name": g_name,
                    "hack_license": g_hack,
                    "count_label": g_count_lbl,
                    "subtotal_display": _fmt_currency(grp_sub),
                    "trips": grp_items,
                }
            )

    # Section 2 — Primary Statutory Taxes & Surcharges Summary (reconciled to dp_taxes_total to $0.00)
    primary_dp_buckets: dict[str, Decimal] = {f: ZERO for f, _l, _r in STATUTORY_TAX_SPEC}
    for dp in tax_dps:
        amt = _q2(_q2(dp.debit) - _q2(dp.credit))
        if amt == ZERO:
            continue
        bucket = _map_tax_bucket(int(dp.exptype), exptypes, dp.note or "")
        if bucket and bucket in primary_dp_buckets:
            primary_dp_buckets[bucket] = _q2(primary_dp_buckets[bucket] + amt)

    primary_statutory_tax_summary = _build_statutory_tax_summary(
        scoped_trip_rows=trip_rows,
        scoped_trip_summaries=trip_summaries,
        billed_taxes_total=total_taxes_amount,
        short_name=short_name,
        dp_buckets_total=primary_dp_buckets,
    )

    total_charges_label = (
        "Net Credits & Reimbursements"
        if analysis["total_charges"] < ZERO
        else "Total Charges & Deductions"
    )

    return {
        "role": "PRIMARY",
        "company_name": company_name,
        "short_name": short_name,
        "logo_typst_path": tenant_vals["logo_typst_path"],
        "accent_hex": tenant_vals.get("pdf_accent_hex", "#0F172A"),
        "statement_number": str(receipt.receipt_id),
        "receipt_id": int(receipt.receipt_id),
        "receipt_date_display": _format_clean_date(receipt.receipt_day),
        "period_label": period_label,
        "medallion_no": med_no,
        "plate": plate,
        "vehicle_desc": vehicle_desc,
        "support_contact": support_contact,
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
            "cc_distinct_trips_count": cc_distinct_trips,
            "cc_header_count": cc_header_count,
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
            "ezpass_is_nonzero": ezpass_total != ZERO or len(attributed_ezpass) > 0,
            "tickets_total_display": tickets_b_disp,
            "tickets_tone": tickets_b_tone,
            "tickets_is_nonzero": tickets_total != ZERO or len(attributed_tickets) > 0,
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
        "shift_drivers_summary": shift_drivers_summary,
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
        "ezpass": attributed_ezpass,
        "ezpass_total_display": ezpass_b_disp,
        "tickets": attributed_tickets,
        "tickets_total_display": tickets_b_disp,
        "cc_trips": unified_cc_trips,
        "cc_trips_by_driver": cc_trips_by_driver,
        "statutory_tax_summary": primary_statutory_tax_summary,
        "trip_detail_rows": trip_detail_rows,
        "trip_detail_groups": trip_detail_groups,
        "trip_detail_totals": trip_detail_totals,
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

    # Bulk-load involved primary drivers, shift drivers (by normalized hack), & medallions
    all_driver_ids: set[int] = set()
    all_taxi_ids: set[int] = set()
    all_shift_hacks: set[str] = set()
    for r in receipts:
        if r.driver_id:
            all_driver_ids.add(int(r.driver_id))
        if r.taxi_id:
            all_taxi_ids.add(int(r.taxi_id))
    for rid in target_rids:
        for cc in cc_by_rid[rid]:
            h = _norm_hack(cc.dr_prof_lic)
            if h:
                all_shift_hacks.add(h)
        for ts in trips_by_rid[rid]:
            h = _norm_hack(ts.driver_lic)
            if h:
                all_shift_hacks.add(h)
        for ez in ez_by_rid[rid]:
            h = _norm_hack(ez.driver_lic)
            if h:
                all_shift_hacks.add(h)
        for tk in tk_by_rid[rid]:
            h = _norm_hack(tk.driver_lic)
            if h:
                all_shift_hacks.add(h)

    drivers_by_id = (
        {int(d.driver_id): d for d in PosDriver.objects.filter(driver_id__in=all_driver_ids)}
        if all_driver_ids
        else {}
    )
    drivers_by_hack = _resolve_drivers_by_hacks(all_shift_hacks, drivers_by_id)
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
                "drivers_by_hack": drivers_by_hack,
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
    """Return Primary + all hack-resolved Secondary driver recipients (with resolved email) for a receipt."""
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

    for sec_info in analysis["secondary_entries"]:
        participants.append(
            {
                "driver_id": int(sec_info["driver_id"]),
                "driver_name": sec_info["name"],
                "driver_hack": sec_info["hack_license"],
                "recipient_role": StatementDelivery.RecipientRole.SECONDARY,
                "email": sec_info["email"],
            }
        )
    return participants


def build_anomaly_dict(
    *,
    receipt_date: date | None,
    taxi_id: int | None,
    medallion_no: str | None,
    future_trip_count: int = 0,
    max_future_date: date | None = None,
) -> dict[str, Any]:
    """Build standardized safety-hold anomaly metadata for a statement receipt."""
    ref_year = receipt_date.year if receipt_date else None
    no_medallion = (taxi_id is None or int(taxi_id or 0) <= 0) or not (medallion_no or "").strip()
    future_meter_clock = int(future_trip_count or 0) > 0
    max_future_disp = (
        _format_short_date(max_future_date, ref_year=ref_year)
        if max_future_date is not None
        else ""
    )

    reasons: list[str] = []
    if future_meter_clock:
        cutoff_disp = (
            _format_short_date(receipt_date + timedelta(days=1), ref_year=ref_year)
            if receipt_date
            else ""
        )
        detail = f"{future_trip_count} trip{'s' if future_trip_count != 1 else ''}"
        if max_future_disp:
            detail += f" up to {max_future_disp}"
        if cutoff_disp:
            detail += f" (> {cutoff_disp})"
        reasons.append(f"Future Meter Clock ({detail})")
    if no_medallion:
        reasons.append("No Medallion (taxi_id=0 / unlinked)")

    return {
        "has_anomaly": bool(future_meter_clock or no_medallion),
        "future_meter_clock": future_meter_clock,
        "future_trip_count": int(future_trip_count or 0),
        "max_future_date": max_future_date,
        "max_future_date_display": max_future_disp,
        "no_medallion": no_medallion,
        "reasons": reasons,
        "summary": "; ".join(reasons),
    }


def detect_statement_anomalies(statements: list[Any]) -> dict[int, dict[str, Any]]:
    """
    Bulk-detect auto-dispatch safety anomalies across a list of StatementRecords in 1 SQL query:
      1. Future Meter Clock: any pos_receipt_trips.drop_time (in America/New_York) > receipt_date + 1 day
      2. No Medallion: taxi_id <= 0 / None OR blank medallion_no
    Never checks or blocks on PosReceipt.email_date.
    """
    if not statements:
        return {}

    rids: list[int] = []
    rdates: list[date] = []
    meta_by_rid: dict[int, tuple[date | None, int | None, str]] = {}

    for st in statements:
        if isinstance(st, dict):
            rid = int(st["receipt_id"])
            rdate = st.get("receipt_date")
            tid = st.get("taxi_id")
            med = (st.get("medallion_no") or "").strip()
        else:
            rid = int(st.receipt_id)
            rdate = st.receipt_date
            tid = st.taxi_id
            med = (st.medallion_no or "").strip()
        if rid in meta_by_rid:
            continue
        meta_by_rid[rid] = (rdate, tid, med)
        if rdate is not None:
            rids.append(rid)
            rdates.append(rdate)

    future_by_rid: dict[int, tuple[int, date | None]] = {}
    if rids:
        try:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    WITH targets(receipt_id, receipt_date) AS (
                        SELECT * FROM UNNEST(%s::bigint[], %s::date[])
                    )
                    SELECT
                        t.receipt_id,
                        COUNT(*) AS future_trip_count,
                        MAX((tr.drop_time AT TIME ZONE 'America/New_York')::date) AS max_future_date
                    FROM targets t
                    JOIN pos_mirror.pos_receipt_trips tr ON tr.receipt_id = t.receipt_id
                    WHERE tr.drop_time IS NOT NULL
                      AND (tr.drop_time AT TIME ZONE 'America/New_York')::date > (t.receipt_date + 1)
                    GROUP BY t.receipt_id
                    """,
                    [rids, rdates],
                )
                for rid_val, f_cnt, f_max in cur.fetchall():
                    future_by_rid[int(rid_val)] = (int(f_cnt or 0), f_max)
        except DatabaseError:
            future_by_rid = {}

    out: dict[int, dict[str, Any]] = {}
    for rid, (rdate, tid, med) in meta_by_rid.items():
        f_cnt, f_max = future_by_rid.get(rid, (0, None))
        out[rid] = build_anomaly_dict(
            receipt_date=rdate,
            taxi_id=tid,
            medallion_no=med,
            future_trip_count=f_cnt,
            max_future_date=f_max,
        )
    return out


def _parse_iso_dt_utc(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw
    try:
        text = str(raw).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _parse_iso_date_val(raw: Any) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def build_statement_audit_context(
    receipt_id: int,
    *,
    q: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any] | None:
    """
    Lean 2-SQL-query staff trip-level audit builder for `/ops/statements/<receipt_id>/audit/`.
    Provides paginated meter + CC trip detail (with `Fee Rev`, cross-year `'YY` dates),
    Section 2 Statutory Tax Summary, and active safety anomaly badges strictly within <= 10 queries.
    """
    from django.core.paginator import Paginator

    stmt = StatementRecord.objects.filter(receipt_id=receipt_id).first()
    if stmt is None:
        return None

    with connection.cursor() as cur:
        cur.execute(
            """
            WITH
            rec AS (
                SELECT receipt_id, receipt_day, driver_id, taxi_id, balance, payment
                FROM pos_mirror.pos_receipts
                WHERE receipt_id = %s
                LIMIT 1
            ),
            dps AS (
                SELECT dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype, credit, debit, payment, note
                FROM pos_mirror.pos_receipt_driver_payments
                WHERE receipt_id = %s
                  AND (credit <> 0 OR debit <> 0)
                ORDER BY dr_payment_id
            ),
            ccs AS (
                SELECT cc_dr_tran_id, dr_payment_id, receipt_id, tr_date, cr_number, note,
                       amount, dr_paid_amount, tolls, driver_id, taxi_id, cctype_id,
                       dr_prof_lic, trip_num, app_code, ehail, ehail_name, tax, comm
                FROM pos_mirror.pos_receipt_cc_trans
                WHERE receipt_id = %s
                ORDER BY tr_date, cc_dr_tran_id
            ),
            trips AS (
                SELECT triplog_id, receipt_id, dr_payment_id, driver_id, driver_lic,
                       trip_num, trip_type, drop_time, fare, tips, tolls,
                       mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee, amount
                FROM pos_mirror.pos_receipt_trips
                WHERE receipt_id = %s
                ORDER BY drop_time, trip_num, triplog_id
            ),
            tsums AS (
                SELECT summary_key, receipt_id, dr_payment_id, driver_id, driver_lic,
                       total_trip_count, cash_trip_count, cash_total,
                       mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                       min_pick_time, max_drop_time
                FROM pos_mirror.pos_receipt_trip_summary
                WHERE receipt_id = %s
                ORDER BY dr_payment_id, driver_id
            ),
            involved_hacks AS (
                SELECT DISTINCT LTRIM(REGEXP_REPLACE(COALESCE(dr_prof_lic, ''), '[^0-9]', '', 'g'), '0') AS nh FROM ccs
                UNION
                SELECT DISTINCT LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') AS nh FROM trips
                UNION
                SELECT DISTINCT LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') AS nh FROM tsums
            ),
            drvs AS (
                SELECT driver_id, first_name, last_name, nickname, hack_license, email,
                       cell_phone, home_phone, status_id, medallion_no
                FROM pos_mirror.pos_drivers
                WHERE driver_id = %s
                   OR LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0') IN (
                       SELECT nh FROM involved_hacks WHERE nh <> ''
                   )
            ),
            exps AS (
                SELECT expense_type_id, expense_type, receipt, ord, ord_med_lease
                FROM pos_mirror.pos_exptypes
            ),
            fut AS (
                SELECT
                    COUNT(*) AS future_trip_count,
                    MAX((drop_time AT TIME ZONE 'America/New_York')::date) AS max_future_date
                FROM trips
                WHERE drop_time IS NOT NULL
                  AND (drop_time AT TIME ZONE 'America/New_York')::date > (%s::date + 1)
            )
            SELECT json_build_object(
                'receipt', (SELECT row_to_json(rec) FROM rec),
                'dps', COALESCE((SELECT json_agg(dps) FROM dps), '[]'::json),
                'ccs', COALESCE((SELECT json_agg(ccs) FROM ccs), '[]'::json),
                'trips', COALESCE((SELECT json_agg(trips) FROM trips), '[]'::json),
                'tsums', COALESCE((SELECT json_agg(tsums) FROM tsums), '[]'::json),
                'drivers', COALESCE((SELECT json_agg(drvs) FROM drvs), '[]'::json),
                'exptypes', COALESCE((SELECT json_agg(exps) FROM exps), '[]'::json),
                'future', (SELECT row_to_json(fut) FROM fut)
            )
            """,
            [
                receipt_id,
                receipt_id,
                receipt_id,
                receipt_id,
                receipt_id,
                int(stmt.primary_driver_id or 0),
                stmt.receipt_date,
            ],
        )
        raw_blob = cur.fetchone()[0]

    blob = json.loads(raw_blob) if isinstance(raw_blob, str) else (raw_blob or {})
    rec_raw = blob.get("receipt") or {}
    receipt_day = _parse_iso_date_val(rec_raw.get("receipt_day")) or stmt.receipt_date
    receipt_ns = SimpleNamespace(
        receipt_id=int(rec_raw.get("receipt_id") or stmt.receipt_id),
        receipt_day=receipt_day,
        driver_id=int(rec_raw.get("driver_id") or stmt.primary_driver_id or 0),
        taxi_id=int(rec_raw.get("taxi_id") or stmt.taxi_id or 0),
        balance=_q2(rec_raw.get("balance") if rec_raw.get("balance") is not None else stmt.ending_balance),
        payment=_q2(rec_raw.get("payment") if rec_raw.get("payment") is not None else stmt.payment_amount),
    )

    exptypes = {
        int(e["expense_type_id"]): SimpleNamespace(
            expense_type_id=int(e["expense_type_id"]),
            expense_type=e.get("expense_type") or "",
            receipt=e.get("receipt"),
            ord=e.get("ord"),
            ord_med_lease=e.get("ord_med_lease"),
        )
        for e in (blob.get("exptypes") or [])
    }

    dps = [
        SimpleNamespace(
            dr_payment_id=int(d["dr_payment_id"]),
            receipt_id=int(d["receipt_id"]),
            driver_id=int(d.get("driver_id") or 0),
            dr_payment_date=_parse_iso_dt_utc(d.get("dr_payment_date")),
            exptype=int(d.get("exptype") or 0),
            credit=_q2(d.get("credit")),
            debit=_q2(d.get("debit")),
            payment=_q2(d.get("payment")),
            note=d.get("note") or "",
        )
        for d in (blob.get("dps") or [])
    ]

    cc_trans = [
        SimpleNamespace(
            cc_dr_tran_id=int(c["cc_dr_tran_id"]),
            dr_payment_id=int(c["dr_payment_id"]),
            receipt_id=int(c.get("receipt_id") or receipt_id),
            tr_date=_parse_iso_dt_utc(c.get("tr_date")),
            cr_number=c.get("cr_number") or "",
            note=c.get("note") or "",
            amount=_q2(c.get("amount")),
            dr_paid_amount=_q2(c.get("dr_paid_amount")),
            tolls=_q2(c.get("tolls")),
            driver_id=int(c.get("driver_id") or 0),
            taxi_id=int(c.get("taxi_id") or 0),
            cctype_id=c.get("cctype_id"),
            dr_prof_lic=c.get("dr_prof_lic") or "",
            trip_num=c.get("trip_num") or "",
            app_code=c.get("app_code") or "",
            ehail=bool(c.get("ehail")),
            ehail_name=c.get("ehail_name") or "",
            tax=_q2(c.get("tax")),
            comm=_q2(c.get("comm")),
        )
        for c in (blob.get("ccs") or [])
    ]

    trip_rows = [
        SimpleNamespace(
            triplog_id=int(t["triplog_id"]),
            receipt_id=int(t.get("receipt_id") or receipt_id),
            dr_payment_id=int(t.get("dr_payment_id") or 0),
            driver_id=int(t.get("driver_id") or 0),
            driver_lic=t.get("driver_lic") or "",
            trip_num=t.get("trip_num"),
            trip_type=int(t.get("trip_type") or 0),
            drop_time=_parse_iso_dt_utc(t.get("drop_time")),
            fare=_q2(t.get("fare")),
            tips=_q2(t.get("tips")),
            tolls=_q2(t.get("tolls")),
            mta_tax=_q2(t.get("mta_tax")),
            imp_surcharge=_q2(t.get("imp_surcharge")),
            congestion_surcharge=_q2(t.get("congestion_surcharge")),
            crz_fee=_q2(t.get("crz_fee")),
            airport_fee=_q2(t.get("airport_fee")),
            amount=_q2(t.get("amount")),
        )
        for t in (blob.get("trips") or [])
    ]

    trip_summaries = [
        SimpleNamespace(
            summary_key=ts.get("summary_key") or "",
            receipt_id=int(ts.get("receipt_id") or receipt_id),
            dr_payment_id=int(ts.get("dr_payment_id") or 0),
            driver_id=int(ts.get("driver_id") or 0),
            driver_lic=ts.get("driver_lic") or "",
            total_trip_count=int(ts.get("total_trip_count") or 0),
            cash_trip_count=int(ts.get("cash_trip_count") or 0),
            cash_total=_q2(ts.get("cash_total")),
            mta_tax=_q2(ts.get("mta_tax")),
            imp_surcharge=_q2(ts.get("imp_surcharge")),
            congestion_surcharge=_q2(ts.get("congestion_surcharge")),
            crz_fee=_q2(ts.get("crz_fee")),
            airport_fee=_q2(ts.get("airport_fee")),
            min_pick_time=_parse_iso_dt_utc(ts.get("min_pick_time")),
            max_drop_time=_parse_iso_dt_utc(ts.get("max_drop_time")),
        )
        for ts in (blob.get("tsums") or [])
    ]

    drivers_by_id: dict[int, Any] = {}
    drivers_by_hack: dict[str, Any] = {}
    for dr in blob.get("drivers") or []:
        full = " ".join(p.strip() for p in (dr.get("first_name") or "", dr.get("last_name") or "") if p and p.strip())
        d_ns = SimpleNamespace(
            driver_id=int(dr["driver_id"]),
            full_name=full,
            nickname=dr.get("nickname") or "",
            hack_license=dr.get("hack_license") or "",
            email=dr.get("email") or "",
            cell_phone=dr.get("cell_phone") or "",
            home_phone=dr.get("home_phone") or "",
            status_id=int(dr["status_id"]) if dr.get("status_id") is not None else 9,
            medallion_no=dr.get("medallion_no") or "",
        )
        drivers_by_id[d_ns.driver_id] = d_ns
        h = _norm_hack(d_ns.hack_license)
        if h:
            prev = drivers_by_hack.get(h)
            if prev is None or _driver_priority_key(d_ns) < _driver_priority_key(prev):
                drivers_by_hack[h] = d_ns

    bundle = {
        "receipt": receipt_ns,
        "exptypes": exptypes,
        "driver_payments": dps,
        "cc_trans": cc_trans,
        "trip_summaries": trip_summaries,
        "ezpass": [],
        "tickets": [],
        "drivers_by_id": drivers_by_id,
        "drivers_by_hack": drivers_by_hack,
        "previous_balance": _q2(stmt.previous_balance),
    }
    analysis = _analyze_receipt_bundle(bundle)
    primary_driver_id = analysis["primary_driver_id"]
    ordered_driver_ids = ([primary_driver_id] if primary_driver_id else []) + analysis["secondary_driver_ids"]

    tax_dps = [dp for dp in analysis["non_cc_activity_rows"] if _is_tax_exptype(int(dp.exptype), exptypes)]
    dp_billed_taxes_total = _q2(sum((_q2(dp.debit) - _q2(dp.credit) for dp in tax_dps), ZERO))
    dp_buckets: dict[str, Decimal] = {f: ZERO for f, _l, _r in STATUTORY_TAX_SPEC}
    for dp in tax_dps:
        amt = _q2(_q2(dp.debit) - _q2(dp.credit))
        if amt == ZERO:
            continue
        bucket = _map_tax_bucket(int(dp.exptype), exptypes, dp.note or "")
        if bucket and bucket in dp_buckets:
            dp_buckets[bucket] = _q2(dp_buckets[bucket] + amt)

    ref_year = receipt_day.year if receipt_day else None
    all_rows, _groups, overall_totals = _build_trip_detail_rows(
        trip_rows=trip_rows,
        cc_trip_items=analysis["cc_trip_items"],
        curb_credit_items=analysis["curb_credit_items"],
        primary_driver_id=primary_driver_id,
        shift_driver_by_hack=analysis["shift_driver_by_hack"],
        shift_driver_by_id=analysis["shift_driver_by_id"],
        shift_hacks_from_trips=analysis["shift_hacks_from_trips"],
        ordered_driver_ids=ordered_driver_ids,
        omit_primary_manager=False,
        billed_taxes_total=dp_billed_taxes_total,
        ref_year=ref_year,
    )

    from apps.core.models import TenantConfig

    short_name = TenantConfig.get_cached_values()["short_name"]
    statutory_tax_summary = _build_statutory_tax_summary(
        scoped_trip_rows=trip_rows,
        scoped_trip_summaries=trip_summaries,
        billed_taxes_total=dp_billed_taxes_total,
        short_name=short_name,
        dp_buckets_total=dp_buckets,
    )

    fut_raw = blob.get("future") or {}
    anomaly = build_anomaly_dict(
        receipt_date=stmt.receipt_date,
        taxi_id=stmt.taxi_id,
        medallion_no=stmt.medallion_no,
        future_trip_count=int(fut_raw.get("future_trip_count") or 0),
        max_future_date=_parse_iso_date_val(fut_raw.get("max_future_date")),
    )

    q_clean = (q or "").strip()
    if q_clean:
        q_low = q_clean.lower()
        filtered_rows = [
            r
            for r in all_rows
            if q_low in (r.get("trip_num") or "").lower()
            or q_low in (r.get("driver_name") or "").lower()
            or q_low in (r.get("norm_hack") or "").lower()
            or q_low in (r.get("type") or "").lower()
            or q_low in (r.get("drop_time_display") or "").lower()
        ]
    else:
        filtered_rows = all_rows

    paginator = Paginator(filtered_rows, page_size)
    page_obj = paginator.get_page(page)

    return {
        "statement": stmt,
        "period_display": format_period_range(stmt.period_start, stmt.period_end, ref_year=ref_year),
        "anomaly": anomaly,
        "statutory_tax_summary": statutory_tax_summary,
        "totals": overall_totals,
        "total_rows_count": len(all_rows),
        "filtered_rows_count": len(filtered_rows),
        "page_obj": page_obj,
        "q": q_clean,
    }
