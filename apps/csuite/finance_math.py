"""Pure, Excel-compatible financial math helpers for C-Suite Financials."""

import calendar
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")


def _to_float(val: Decimal | float | int | None) -> float:
    if val is None:
        return 0.0
    return float(val)


def _quantize_2dp(val: float | Decimal) -> Decimal:
    return Decimal(str(val)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def edate(start_date: date | None, months: int) -> date | None:
    """Excel EDATE(start_date, months): add signed months, clamping end-of-month dates."""
    if start_date is None:
        return None
    total_months = (start_date.year * 12 + (start_date.month - 1)) + int(months)
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(start_date.day, max_day))


def datedif_months(start_date: date | None, end_date: date | None) -> int:
    """Excel DATEDIF(start_date, end_date, 'm'): completed calendar months; 0 if end <= start."""
    if start_date is None or end_date is None:
        return 0
    if end_date <= start_date:
        return 0
    months = (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month)
    if end_date.day < start_date.day:
        months -= 1
    return max(0, months)


def excel_pv_raw(
    rate: Decimal | float | int,
    nper: int | float,
    pmt: Decimal | float | int,
    fv: Decimal | float | int = 0.0,
) -> float:
    """Unrounded Excel PV(rate, nper, pmt, [fv], 0)."""
    r = _to_float(rate)
    n = float(nper or 0)
    p = _to_float(pmt)
    f = _to_float(fv)
    if n <= 0:
        return -f
    if abs(r) < 1e-12:
        return -(p * n + f)
    factor = (1.0 + r) ** n
    return -(f + p * (factor - 1.0) / r) / factor


def excel_pv(
    rate: Decimal | float | int,
    nper: int | float,
    pmt: Decimal | float | int,
    fv: Decimal | float | int = 0.0,
) -> Decimal:
    """Excel PV(rate, nper, pmt, [fv], 0) quantized to 2 decimal places."""
    return _quantize_2dp(excel_pv_raw(rate, nper, pmt, fv))


def excel_fv_raw(
    rate: Decimal | float | int,
    nper: int | float,
    pmt: Decimal | float | int,
    pv: Decimal | float | int = 0.0,
) -> float:
    """Unrounded Excel FV(rate, nper, pmt, [pv], 0)."""
    r = _to_float(rate)
    n = float(nper or 0)
    p = _to_float(pmt)
    v = _to_float(pv)
    if n <= 0:
        return -v
    if abs(r) < 1e-12:
        return -(v + p * n)
    factor = (1.0 + r) ** n
    return -(v * factor + p * (factor - 1.0) / r)


def excel_fv(
    rate: Decimal | float | int,
    nper: int | float,
    pmt: Decimal | float | int,
    pv: Decimal | float | int = 0.0,
) -> Decimal:
    """Excel FV(rate, nper, pmt, [pv], 0) quantized to 2 decimal places."""
    return _quantize_2dp(excel_fv_raw(rate, nper, pmt, pv))


def excel_pmt_raw(
    rate: Decimal | float | int,
    nper: int | float,
    pv: Decimal | float | int,
    fv: Decimal | float | int = 0.0,
) -> float:
    """Unrounded Excel PMT(rate, nper, pv, [fv], 0)."""
    r = _to_float(rate)
    n = float(nper or 0)
    v = _to_float(pv)
    f = _to_float(fv)
    if n <= 0:
        return 0.0
    if abs(r) < 1e-12:
        return -(v + f) / n
    factor = (1.0 + r) ** n
    return -(v * factor + f) * r / (factor - 1.0)


def excel_pmt(
    rate: Decimal | float | int,
    nper: int | float,
    pv: Decimal | float | int,
    fv: Decimal | float | int = 0.0,
) -> Decimal:
    """Excel PMT(rate, nper, pv, [fv], 0) quantized to 2 decimal places."""
    return _quantize_2dp(excel_pmt_raw(rate, nper, pv, fv))
