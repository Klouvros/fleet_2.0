"""
Low-memory streaming .xlsx preloader for QML - CSUITE FINANCIALS.xlsx.

Uses strictly `zipfile.ZipFile` + `xml.etree.ElementTree.iterparse` (NO openpyxl full load)
so giant worksheets (like the 60 MB `Payments` XML sheet) are never opened or parsed.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import IO, Iterator

from django.db import transaction
from django.utils import timezone

from apps.core.cache_utils import invalidate_csuite_cache
from apps.core.models import AuditLog
from apps.csuite.finance_math import TWO_PLACES, edate
from apps.csuite.models import (
    CsuiteSettings,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    PartnerGroup,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    WeeklyFinancialHistory,
    detect_wav_vehicle,
)
from apps.csuite.services import (
    _compute_csuite_snapshot_uncached,
    compute_csuite_snapshot,
    is_add_back_category,
    is_fleet_liability_account,
    is_fleet_workers_comp_account,
    is_operating_loan_line,
)

EXCEL_EPOCH = date(1899, 12, 30)

TARGET_SHEETS = {
    "medallion_loans": "Medallion_Loans",
    "vehicle_loans": "Vehicle Loans",
    "sba_loans": "SBA Loans",
    "distributions": "Distributions",
    "ownership": "Ownership",
    "recurring_expenses": "Recurring_Expenses",
    "growth_financials": "Growth Financials",
    "weekly_info2": "WeeklyInfo2",
    "summary": "SUMMARY",
    "weekly": "Weekly",
    "credit_cards_incoming": "Credit Cards Incoming",
}

_COL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _norm_sheet_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def _norm_header(val) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(val or "").strip().lower()).strip()


def _to_decimal(val, default: Decimal | None = Decimal("0.00")) -> Decimal | None:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return default
    if isinstance(val, Decimal):
        return val
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s or s.startswith("#"):
        return default
    if s.endswith("%"):
        try:
            return Decimal(s[:-1].strip()) / Decimal("100")
        except (InvalidOperation, ValueError):
            return default
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return default


def _to_q2(val, default: Decimal = Decimal("0.00")) -> Decimal:
    d = _to_decimal(val, default=default)
    if d is None:
        return default
    return d.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _to_int(val, default: int = 0) -> int:
    d = _to_decimal(val, default=None)
    if d is None:
        return default
    try:
        return int(round(float(d)))
    except (ValueError, OverflowError):
        return default


def _to_date(val) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s or s.startswith("#"):
        return None
    # Try ISO or US dates first
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    # Excel serial date number
    d = _to_decimal(s, default=None)
    if d is not None and Decimal("20000") <= d <= Decimal("80000"):
        return EXCEL_EPOCH + timedelta(days=int(d))
    return None


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _read_workbook_sheet_map(zf: zipfile.ZipFile) -> tuple[dict[str, str], list[str]]:
    """
    Parse xl/workbook.xml + xl/_rels/workbook.xml.rels to map sheet_name -> zip_member_path.
    Returns (sheet_map, ordered_sheet_names).
    """
    rels: dict[str, str] = {}
    rels_path = "xl/_rels/workbook.xml.rels"
    if rels_path in zf.namelist():
        with zf.open(rels_path) as f:
            root = ET.parse(f).getroot()
            for rel in root:
                if _strip_ns(rel.tag) == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if target and not target.startswith("xl/"):
                        target = f"xl/{target}"
                    if rid and target:
                        rels[rid] = target

    sheet_map: dict[str, str] = {}
    ordered_names: list[str] = []
    with zf.open("xl/workbook.xml") as f:
        root = ET.parse(f).getroot()
        for elem in root.iter():
            if _strip_ns(elem.tag) == "sheet":
                name = elem.attrib.get("name", "")
                rid = ""
                for attr_k, attr_v in elem.attrib.items():
                    if attr_k == "id" or attr_k.endswith("}id"):
                        rid = attr_v
                        break
                target = rels.get(rid, "")
                if name and target and target in zf.namelist():
                    sheet_map[name] = target
                    ordered_names.append(name)
    return sheet_map, ordered_names


def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    """Stream xl/sharedStrings.xml into a compact list of strings."""
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    strings: list[str] = []
    with zf.open("xl/sharedStrings.xml") as f:
        for _, elem in ET.iterparse(f, events=("end",)):
            if _strip_ns(elem.tag) == "si":
                parts: list[str] = []
                for child in elem.iter():
                    if _strip_ns(child.tag) == "t" and child.text:
                        parts.append(child.text)
                strings.append("".join(parts))
                elem.clear()
    return strings


def _iter_sheet_rows(
    zf: zipfile.ZipFile,
    member_path: str,
    shared_strings: list[str],
) -> Iterator[tuple[int, dict[str, dict]]]:
    """
    Stream rows from a worksheet XML via ET.iterparse.
    Yields `(row_num, {col_letter: {"value": ..., "formula": str | None, "has_formula": bool}})`.
    """
    with zf.open(member_path) as f:
        for _, elem in ET.iterparse(f, events=("end",)):
            if _strip_ns(elem.tag) != "row":
                continue
            row_num = int(elem.attrib.get("r", "0") or 0)
            cells: dict[str, dict] = {}
            for cell in elem:
                if _strip_ns(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "")
                m = _COL_REF_RE.match(ref)
                if not m:
                    continue
                col_letter = m.group(1)
                cell_type = cell.attrib.get("t", "")

                has_formula = False
                formula_text: str | None = None
                raw_v: str | None = None
                inline_text_parts: list[str] = []

                for child in cell:
                    ctag = _strip_ns(child.tag)
                    if ctag == "f":
                        has_formula = True
                        if child.text:
                            formula_text = child.text.strip()
                    elif ctag == "v":
                        raw_v = child.text
                    elif ctag == "is":
                        for t_el in child.iter():
                            if _strip_ns(t_el.tag) == "t" and t_el.text:
                                inline_text_parts.append(t_el.text)

                value: str | float | bool | None = None
                if cell_type == "s":
                    if raw_v is not None:
                        try:
                            idx = int(raw_v)
                            if 0 <= idx < len(shared_strings):
                                value = shared_strings[idx]
                        except ValueError:
                            value = None
                elif cell_type == "inlineStr":
                    value = "".join(inline_text_parts)
                elif cell_type == "str":
                    value = raw_v or ""
                elif cell_type == "b":
                    value = raw_v == "1"
                elif cell_type == "e":
                    value = None
                else:
                    if raw_v is not None and raw_v != "":
                        try:
                            value = float(raw_v)
                        except ValueError:
                            value = raw_v

                cells[col_letter] = {
                    "value": value,
                    "formula": formula_text,
                    "has_formula": has_formula,
                    "type": cell_type,
                }
            yield row_num, cells
            elem.clear()


def _find_col(header_map: dict[str, str], *candidates: str) -> str | None:
    """Match normalized header names against exact then substring candidates."""
    for cand in candidates:
        for col, text in header_map.items():
            if text == cand:
                return col
    for cand in candidates:
        for col, text in header_map.items():
            if cand in text:
                return col
    return None


def _cell_val(cells: dict[str, dict], col: str | None):
    if not col:
        return None
    entry = cells.get(col)
    return entry["value"] if entry else None


def _cell_meta(cells: dict[str, dict], col: str | None) -> dict | None:
    if not col:
        return None
    return cells.get(col)


def _parse_medallion_loans(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    header_map: dict[str, str] | None = None
    parsed: list[dict] = []

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("medallion" in v or v == "med" for v in vals) and any("lender" in v for v in vals):
                header_map = norm
            continue

        col_med = _find_col(header_map, "medallion", "medallion no", "med")
        col_comp = _find_col(header_map, "company", "corp", "corporation")
        col_lender = _find_col(header_map, "lender", "bank")
        col_loan_no = _find_col(header_map, "loan number", "loan no", "loan #")
        col_lien = _find_col(header_map, "lien placed", "lien")
        col_init = _find_col(header_map, "initial note", "note a", "principal")
        col_note_b = _find_col(header_map, "note b")
        col_term = _find_col(header_map, "term length", "term")
        col_orig = _find_col(header_map, "origination date", "origination", "start date")
        col_mat = _find_col(header_map, "maturity date", "maturity")
        col_pmt = _find_col(header_map, "monthly payment", "payment", "pmt")
        col_fee = _find_col(header_map, "fee collected", "fee")
        col_rate_a = _find_col(header_map, "note a interest rate", "interest rate", "rate a", "rate")
        col_rate_b = _find_col(header_map, "note b interest rate", "rate b")
        col_bal_b = _find_col(header_map, "note b balloon")
        col_accr = _find_col(header_map, "accrued interest")
        col_ptrans = _find_col(header_map, "principal transfer")
        col_cur_bal = _find_col(header_map, "current balance", "balance")
        col_notes = _find_col(header_map, "notes", "note")

        raw_med = _cell_val(cells, col_med)
        med = str(raw_med or "").strip().upper()
        if not med or med in ("TOTAL", "TOTALS", "MEDALLION", "SUM"):
            continue

        lender = str(_cell_val(cells, col_lender) or "").strip()
        if not lender and _to_decimal(_cell_val(cells, col_init), Decimal("0")) == Decimal("0"):
            continue

        term = max(0, _to_int(_cell_val(cells, col_term), 0))
        orig_dt = _to_date(_cell_val(cells, col_orig))
        mat_dt = _to_date(_cell_val(cells, col_mat)) or (
            edate(orig_dt, term) if orig_dt and term > 0 else None
        )
        pmt = _to_q2(_cell_val(cells, col_pmt))
        if pmt > Decimal("0.00"):
            pmt = -pmt

        rate_a = _to_decimal(_cell_val(cells, col_rate_a), Decimal("0")) or Decimal("0")
        if rate_a > Decimal("1"):
            rate_a = rate_a / Decimal("100")
        rate_b = _to_decimal(_cell_val(cells, col_rate_b), Decimal("0")) or Decimal("0")
        if rate_b > Decimal("1"):
            rate_b = rate_b / Decimal("100")

        # Hardcoded balance detection (no formula -> manual_balance_override)
        bal_meta = _cell_meta(cells, col_cur_bal)
        manual_bal: Decimal | None = None
        if bal_meta and not bal_meta["has_formula"] and bal_meta["value"] not in (None, ""):
            parsed_bal = _to_decimal(bal_meta["value"], default=None)
            if parsed_bal is not None:
                manual_bal = parsed_bal.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        parsed.append(
            {
                "medallion_no": med[:20],
                "company": str(_cell_val(cells, col_comp) or "").strip()[:150],
                "lender": lender[:80],
                "loan_number": str(_cell_val(cells, col_loan_no) or "").strip()[:80],
                "lien_placed": str(_cell_val(cells, col_lien) or "").strip()[:20],
                "initial_note": _to_q2(_cell_val(cells, col_init)),
                "note_b": _to_q2(_cell_val(cells, col_note_b)),
                "term_length": term,
                "origination_date": orig_dt,
                "maturity_date": mat_dt,
                "monthly_payment": pmt,
                "fee_collected": _to_q2(_cell_val(cells, col_fee)),
                "note_a_interest_rate": rate_a.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP),
                "note_b_interest_rate": rate_b.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP),
                "note_b_balloon": _to_q2(_cell_val(cells, col_bal_b)),
                "accrued_interest": _to_q2(_cell_val(cells, col_accr)),
                "principal_transfer": _to_q2(_cell_val(cells, col_ptrans)),
                "manual_balance_override": manual_bal,
                "notes": str(_cell_val(cells, col_notes) or "").strip()[:255],
            }
        )
    return parsed


def _parse_vehicle_loans(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    header_map: dict[str, str] | None = None
    by_vin: dict[str, dict] = {}

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("vin" in v for v in vals) and any("lender" in v or "loan" in v for v in vals):
                header_map = norm
            continue

        col_vin = _find_col(header_map, "vin")
        col_med = _find_col(header_map, "medallion", "med")
        col_year = _find_col(header_map, "year", "vehicle year")
        col_make = _find_col(header_map, "make")
        col_model = _find_col(header_map, "model")
        col_corp = _find_col(header_map, "holding corp", "corp", "company")
        col_price = _find_col(header_map, "purchase price", "price", "cost")
        col_fee = _find_col(header_map, "fee collected", "fee")
        col_loan_amt = _find_col(header_map, "loan amount", "amount financed", "principal")
        col_down = _find_col(header_map, "down payment", "down")
        col_lender = _find_col(header_map, "lender", "bank")
        col_loan_no = _find_col(header_map, "loan number", "loan no", "loan #")
        col_term = _find_col(header_map, "term length", "term")
        col_orig = _find_col(header_map, "origination date", "origination", "start date")
        col_mat = _find_col(header_map, "maturity date", "maturity")
        col_rate = _find_col(header_map, "interest rate", "rate")
        col_pmt = _find_col(header_map, "monthly payment", "payment", "pmt")
        col_bal = _find_col(header_map, "current balance", "balance")
        col_notes = _find_col(header_map, "notes", "note")

        vin = str(_cell_val(cells, col_vin) or "").strip().upper()
        if not vin or vin in ("VIN", "TOTAL", "TOTALS", "SUM"):
            continue

        make = str(_cell_val(cells, col_make) or "").strip()[:60]
        model = str(_cell_val(cells, col_model) or "").strip()[:80]
        purchase_price = _to_q2(_cell_val(cells, col_price))
        fee = _to_q2(_cell_val(cells, col_fee))
        raw_loan_amt = _to_decimal(_cell_val(cells, col_loan_amt), default=None)
        if raw_loan_amt is None or raw_loan_amt == Decimal("0"):
            loan_amount = _to_q2(purchase_price * Decimal("0.70") + fee)
        else:
            loan_amount = raw_loan_amt.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        raw_down = _to_decimal(_cell_val(cells, col_down), default=None)
        down_payment = (
            raw_down.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if raw_down is not None
            else _to_q2(purchase_price - loan_amount)
        )

        term = max(0, _to_int(_cell_val(cells, col_term), 36))
        orig_dt = _to_date(_cell_val(cells, col_orig))
        mat_dt = _to_date(_cell_val(cells, col_mat)) or (
            edate(orig_dt, term) if orig_dt and term > 0 else None
        )

        rate = _to_decimal(_cell_val(cells, col_rate), Decimal("0")) or Decimal("0")
        if rate > Decimal("1"):
            rate = rate / Decimal("100")

        pmt_meta = _cell_meta(cells, col_pmt)
        manual_pmt: Decimal | None = None
        if pmt_meta and not pmt_meta["has_formula"] and pmt_meta["value"] not in (None, ""):
            p = _to_decimal(pmt_meta["value"], default=None)
            if p is not None:
                if p > Decimal("0"):
                    p = -p
                manual_pmt = p.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        bal_meta = _cell_meta(cells, col_bal)
        manual_bal: Decimal | None = None
        if bal_meta and not bal_meta["has_formula"] and bal_meta["value"] not in (None, ""):
            b = _to_decimal(bal_meta["value"], default=None)
            if b is not None:
                manual_bal = b.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        med_meta = _cell_meta(cells, col_med)
        med_override = ""
        if med_meta and med_meta["value"] not in (None, ""):
            cand_med = str(med_meta["value"]).strip().upper()
            if cand_med not in ("UNASSIGNED", "#N/A", "N/A", "0"):
                med_override = cand_med[:20]

        veh_yr = _to_int(_cell_val(cells, col_year), 0)
        by_vin[vin[:40]] = {
            "vin": vin[:40],
            "medallion_override": med_override,
            "vehicle_year": veh_yr if 1990 <= veh_yr <= 2100 else None,
            "make": make,
            "model": model,
            "is_wav": detect_wav_vehicle(make, model),
            "holding_corp": str(_cell_val(cells, col_corp) or "").strip()[:150],
            "purchase_price": purchase_price,
            "fee_collected": fee,
            "loan_amount": loan_amount,
            "down_payment": down_payment,
            "lender": str(_cell_val(cells, col_lender) or "").strip()[:80],
            "loan_number": str(_cell_val(cells, col_loan_no) or "").strip()[:80],
            "term_length": term,
            "origination_date": orig_dt,
            "maturity_date": mat_dt,
            "interest_rate": rate.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP),
            "manual_payment_override": manual_pmt,
            "manual_balance_override": manual_bal,
            "notes": str(_cell_val(cells, col_notes) or "").strip()[:255],
        }
    return list(by_vin.values())


def _parse_sba_loans(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    header_map: dict[str, str] | None = None
    by_loan_no: dict[str, dict] = {}
    idx = 0

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("loan" in v or "lender" in v or "note a" in v for v in vals) and len(vals) >= 3:
                header_map = norm
            continue

        col_comp = _find_col(header_map, "company", "corp")
        col_lender = _find_col(header_map, "lender", "bank")
        col_loan_no = _find_col(header_map, "loan number", "loan no", "loan #")
        col_note_a = _find_col(header_map, "note a", "initial note", "principal", "loan amount")
        col_term = _find_col(header_map, "term length", "term")
        col_orig = _find_col(header_map, "origination date", "origination", "start date")
        col_mat = _find_col(header_map, "maturity date", "maturity")
        col_pmt = _find_col(header_map, "monthly payment", "payment", "pmt")
        col_rate = _find_col(header_map, "interest rate", "rate")
        col_balloon = _find_col(header_map, "balloon")
        col_bal = _find_col(header_map, "current balance", "balance")

        comp = str(_cell_val(cells, col_comp) or "").strip()
        loan_no = str(_cell_val(cells, col_loan_no) or "").strip()
        note_a = _to_q2(_cell_val(cells, col_note_a))
        pmt = _to_q2(_cell_val(cells, col_pmt))
        if not comp and not loan_no and note_a == Decimal("0.00") and pmt == Decimal("0.00"):
            continue
        if comp.upper() in ("TOTAL", "TOTALS", "SUM") or loan_no.upper() in ("TOTAL", "TOTALS"):
            continue

        idx += 1
        if not loan_no:
            loan_no = f"SBA-{idx}"
        if pmt > Decimal("0.00"):
            pmt = -pmt

        term = max(0, _to_int(_cell_val(cells, col_term), 300))
        orig_dt = _to_date(_cell_val(cells, col_orig))
        mat_dt = _to_date(_cell_val(cells, col_mat)) or (
            edate(orig_dt, term) if orig_dt and term > 0 else None
        )
        rate = _to_decimal(_cell_val(cells, col_rate), Decimal("0.03")) or Decimal("0.03")
        if rate > Decimal("1"):
            rate = rate / Decimal("100")

        bal_meta = _cell_meta(cells, col_bal)
        manual_bal: Decimal | None = None
        if bal_meta and not bal_meta["has_formula"] and bal_meta["value"] not in (None, ""):
            b = _to_decimal(bal_meta["value"], default=None)
            if b is not None:
                manual_bal = b.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        by_loan_no[loan_no[:80]] = {
            "company": (comp or "SBA")[:120],
            "lender": str(_cell_val(cells, col_lender) or "SBA").strip()[:80],
            "loan_number": loan_no[:80],
            "note_a": note_a,
            "term_length": term,
            "origination_date": orig_dt,
            "maturity_date": mat_dt,
            "monthly_payment": pmt,
            "interest_rate": rate.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP),
            "balloon": _to_q2(_cell_val(cells, col_balloon)),
            "manual_balance_override": manual_bal,
        }
    return list(by_loan_no.values())


def _parse_distributions(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    header_map: dict[str, str] | None = None
    by_med: dict[str, dict] = {}

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("medallion" in v or v == "med" for v in vals) and any("distribution" in v or "monthly" in v for v in vals):
                header_map = norm
            continue

        col_med = _find_col(header_map, "medallion", "medallion no", "med")
        col_corp = _find_col(header_map, "corporation", "corp", "company")
        col_dist = _find_col(header_map, "monthly distribution", "distribution", "monthly")
        col_lender = _find_col(header_map, "lender")
        col_notes = _find_col(header_map, "notes", "note")

        med = str(_cell_val(cells, col_med) or "").strip().upper()
        if not med or med in ("TOTAL", "TOTALS", "SUM", "MEDALLION"):
            continue

        lender_meta = _cell_meta(cells, col_lender)
        lender_override = ""
        if lender_meta and not lender_meta["has_formula"] and lender_meta["value"] not in (None, ""):
            lender_override = str(lender_meta["value"]).strip()[:80]

        by_med[med[:20]] = {
            "medallion_no": med[:20],
            "corporation": str(_cell_val(cells, col_corp) or "").strip()[:150],
            "monthly_distribution": _to_q2(_cell_val(cells, col_dist)),
            "lender_override": lender_override,
            "notes": str(_cell_val(cells, col_notes) or "").strip()[:255],
        }
    return list(by_med.values())


def _parse_ownership(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    header_map: dict[str, str] | None = None
    by_pair: dict[tuple[str, str], dict] = {}

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("medallion" in v or v == "med" for v in vals) and any("owner" in v for v in vals):
                header_map = norm
            continue

        col_med = _find_col(header_map, "medallion", "medallion no", "med")
        col_corp = _find_col(header_map, "corporation", "corp", "company")
        col_owner = _find_col(header_map, "owner")
        col_shares = _find_col(header_map, "shares", "share", "ownership", "pct")
        col_ben = _find_col(header_map, "beneficial owner", "beneficial")
        col_note = _find_col(header_map, "note", "notes")

        med = str(_cell_val(cells, col_med) or "").strip().upper()
        owner = str(_cell_val(cells, col_owner) or "").strip()
        if not med or not owner or med in ("TOTAL", "TOTALS", "MEDALLION"):
            continue

        shares = _to_decimal(_cell_val(cells, col_shares), Decimal("1.0000")) or Decimal("1.0000")
        if shares > Decimal("1") and shares <= Decimal("100"):
            shares = shares / Decimal("100")
        shares_q = shares.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        key = (med[:20], owner[:100])
        if key in by_pair:
            by_pair[key]["shares"] = (by_pair[key]["shares"] + shares_q).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        else:
            by_pair[key] = {
                "medallion_no": med[:20],
                "corporation": str(_cell_val(cells, col_corp) or "").strip()[:150],
                "owner": owner[:100],
                "shares": shares_q,
                "beneficial_owner": str(_cell_val(cells, col_ben) or "").strip()[:100],
                "note": str(_cell_val(cells, col_note) or "").strip()[:255],
            }
    return list(by_pair.values())


def _classify_recurring_line(
    *,
    account: str,
    category: str,
    occurrence: str,
    per_car_meta: dict | None,
    monthly_meta: dict | None,
    annual_meta: dict | None,
    known_lenders: set[str],
    description: str = "",
) -> dict:
    """Classify a Recurring_Expenses row into its exact RecurringLineItem calc_mode."""
    acct_lower = account.strip().lower()
    cat_lower = category.strip().lower()
    occ_lower = occurrence.strip().lower()

    f_per_car = (per_car_meta.get("formula") or "") if per_car_meta else ""
    f_monthly = (monthly_meta.get("formula") or "") if monthly_meta else ""
    f_annual = (annual_meta.get("formula") or "") if annual_meta else ""
    all_f = f"{f_per_car} {f_monthly} {f_annual}".lower()

    per_car_val = _to_decimal(per_car_meta["value"], Decimal("0")) if per_car_meta else Decimal("0")
    monthly_val = _to_q2(monthly_meta["value"]) if monthly_meta else Decimal("0.00")
    annual_val = _to_q2(annual_meta["value"]) if annual_meta else Decimal("0.00")
    weekly_val = Decimal("0.00")
    linked_lender = ""
    reference_account = ""
    percent_factor = Decimal("0.00000")

    mode = RecurringLineItem.CalcMode.FIXED_MONTHLY

    if "tif" in acct_lower:
        mode = RecurringLineItem.CalcMode.LINKED_TIF
    elif is_fleet_liability_account(account, category, description):
        mode = RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE
    elif is_fleet_workers_comp_account(account, category, description):
        mode = RecurringLineItem.CalcMode.LINKED_WORKERS_COMP
    elif "lease income" in acct_lower or ("weekly" in f_per_car.lower() and "inventory" not in acct_lower and "cc" not in acct_lower and "credit" not in acct_lower):
        mode = RecurringLineItem.CalcMode.LINKED_LEASE_INCOME
    elif "inventory" in acct_lower or cat_lower == "inventory":
        mode = RecurringLineItem.CalcMode.LINKED_INVENTORY_LOSS
    elif "future cars" in acct_lower or "future car" in acct_lower:
        mode = RecurringLineItem.CalcMode.LINKED_FUTURE_CARS
    elif "cc processing" in acct_lower or "credit card processing" in acct_lower:
        mode = RecurringLineItem.CalcMode.LINKED_CC_PROCESSING
    elif "excess" in acct_lower and "lease" in acct_lower:
        mode = RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE
    elif "base lease" in acct_lower or "third party" in acct_lower or "3rd party" in acct_lower:
        mode = RecurringLineItem.CalcMode.LINKED_BASE_LEASE
    elif "vehicle loan" in acct_lower or "vehicle loans" in all_f:
        mode = RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS
    elif "sba" in acct_lower or "sba loans" in all_f:
        mode = RecurringLineItem.CalcMode.LINKED_SBA_LOAN
    elif "medallion_loans" in all_f or (cat_lower == "loans" and any(l.lower() in acct_lower for l in known_lenders)):
        mode = RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER
        for l in sorted(known_lenders, key=len, reverse=True):
            if l.lower() in acct_lower or l.lower() in all_f:
                linked_lender = l
                break
        if not linked_lender:
            linked_lender = account.strip()
    elif "parts rebate" in acct_lower:
        mode = RecurringLineItem.CalcMode.PCT_OF_ACCOUNT
        reference_account = "Parts"
        percent_factor = Decimal("-0.16700")
        m = re.search(r"(-?\d+\.\d+)", f_per_car or f_monthly)
        if m:
            try:
                parsed_factor = Decimal(m.group(1))
                if (f_per_car or f_monthly).strip().startswith("-") and parsed_factor > 0:
                    parsed_factor = -parsed_factor
                percent_factor = parsed_factor
            except InvalidOperation:
                pass
    elif "claims paid out" in acct_lower:
        mode = RecurringLineItem.CalcMode.PCT_OF_ACCOUNT
        reference_account = "Claim Service"
        percent_factor = Decimal("-0.15000")
        f_ref = (f_monthly or f_annual).strip()
        m = re.search(r"(-?\d+\.\d+)", f_ref)
        if m:
            try:
                parsed_factor = Decimal(m.group(1))
                if (f_ref.startswith("-") or monthly_val < Decimal("0")) and parsed_factor > 0:
                    parsed_factor = -parsed_factor
                percent_factor = parsed_factor
            except InvalidOperation:
                pass
    elif "*52" in all_f.replace(" ", "") or (
        "weekly" in occ_lower
        and annual_val != Decimal("0.00")
        and abs(monthly_val * Decimal("12") - annual_val) > Decimal("0.05")
    ):
        mode = RecurringLineItem.CalcMode.FIXED_WEEKLY
        if annual_val != Decimal("0.00"):
            weekly_val = _to_q2(annual_val / Decimal("52"))
        else:
            m = re.search(r"(-?\d+(?:\.\d+)?)\s*\*\s*52", f_annual or f_monthly)
            if m:
                weekly_val = _to_q2(m.group(1))
    elif per_car_val and per_car_val != Decimal("0"):
        f_mo_norm = f_monthly.lower().replace(" ", "")
        if (
            "running" in all_f
            or "cars_running" in all_f
            or "$g$2" in f_mo_norm
            or "!g2" in f_mo_norm
            or "d4" in f_mo_norm
        ):
            mode = RecurringLineItem.CalcMode.PER_RUNNING_CAR
        else:
            mode = RecurringLineItem.CalcMode.PER_CURRENT_CAR
    elif (
        "/12" in f_monthly.replace(" ", "")
        or "year" in occ_lower
        or "annual" in occ_lower
        or (
            annual_val != Decimal("0.00")
            and abs(monthly_val * Decimal("12") - annual_val) > Decimal("0.02")
        )
    ):
        mode = RecurringLineItem.CalcMode.FIXED_ANNUAL
    else:
        mode = RecurringLineItem.CalcMode.FIXED_MONTHLY

    if is_add_back_category(category):
        if per_car_val and per_car_val > Decimal("0"):
            per_car_val = -per_car_val
        if monthly_val > Decimal("0.00"):
            monthly_val = -monthly_val
        if annual_val > Decimal("0.00"):
            annual_val = -annual_val
        if weekly_val > Decimal("0.00"):
            weekly_val = -weekly_val

    return {
        "calc_mode": mode,
        "per_car_amount": (per_car_val or Decimal("0")).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ),
        "monthly_amount": monthly_val,
        "annual_amount": annual_val,
        "weekly_amount": weekly_val,
        "linked_lender": linked_lender[:80],
        "reference_account": reference_account[:120],
        "percent_factor": percent_factor.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP),
    }


def _parse_recurring_expenses(
    rows: list[tuple[int, dict[str, dict]]],
    known_lenders: set[str],
) -> tuple[list[dict], dict[str, Decimal]]:
    header_map: dict[str, str] | None = None
    parsed: list[dict] = []
    wb_cached_annuals: dict[str, Decimal] = {}
    seen_accounts: set[str] = set()
    sort_idx = 0

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("account" in v for v in vals) and any("type" in v or "category" in v or "monthly" in v for v in vals):
                header_map = norm
            continue

        col_acct = _find_col(header_map, "account")
        col_desc = _find_col(header_map, "description", "desc")
        col_cat = _find_col(header_map, "type", "category")
        col_occ = _find_col(header_map, "occurrence", "frequency")
        col_per_car = _find_col(header_map, "per car", "per medallion")
        col_monthly = _find_col(header_map, "monthly", "month")
        col_annual = _find_col(header_map, "annual", "yearly", "year")
        col_note = _find_col(header_map, "note", "notes")

        account = str(_cell_val(cells, col_acct) or "").strip()
        if not account:
            continue
        acct_lower = account.lower()
        if acct_lower in ("cash flow", "total", "totals", "net cash flow", "excess cash flow", "account"):
            continue
        if acct_lower in seen_accounts:
            continue
        seen_accounts.add(acct_lower)

        category = str(_cell_val(cells, col_cat) or "Overhead").strip()[:60]
        occurrence = str(_cell_val(cells, col_occ) or "Monthly").strip()[:40]
        description = str(_cell_val(cells, col_desc) or "").strip()[:150]

        classified = _classify_recurring_line(
            account=account,
            category=category,
            occurrence=occurrence,
            per_car_meta=_cell_meta(cells, col_per_car),
            monthly_meta=_cell_meta(cells, col_monthly),
            annual_meta=_cell_meta(cells, col_annual),
            known_lenders=known_lenders,
            description=description,
        )
        if category.strip().lower() == "loans":
            category = (
                "Operating Debt Service"
                if is_operating_loan_line(
                    account=account,
                    category=category,
                    calc_mode=classified["calc_mode"],
                )
                else "Owner Medallion Loans"
            )
        wb_cached_annuals[acct_lower] = _to_q2(_cell_val(cells, col_annual))
        sort_idx += 10
        parsed.append(
            {
                "sort_order": sort_idx,
                "account": account[:120],
                "description": description,
                "category": category,
                "occurrence": occurrence,
                "note": str(_cell_val(cells, col_note) or "").strip()[:255],
                **classified,
            }
        )
    return parsed, wb_cached_annuals


def _extract_settings_and_summary(
    growth_rows: list[tuple[int, dict[str, dict]]],
    weekly_info_rows: list[tuple[int, dict[str, dict]]],
    summary_rows: list[tuple[int, dict[str, dict]]],
    weekly_rows: list[tuple[int, dict[str, dict]]],
) -> tuple[dict, dict]:
    """
    Extract authoritative CsuiteSettings overrides and SUMMARY sheet comparison benchmarks.
    Prefers exact table values from Growth Financials row 2 & WeeklyInfo2 over single-week Weekly rows.
    """
    settings_updates: dict = {
        "link_live_tif_forecast": False,
        "use_live_weekly_baselines": False,
    }
    workbook_summary: dict = {}

    def _scan_kv(rows: list[tuple[int, dict[str, dict]]]) -> list[tuple[str, Decimal]]:
        pairs: list[tuple[str, Decimal]] = []
        for _, cells in rows:
            ordered_cols = sorted(cells.keys(), key=lambda c: (len(c), c))
            for idx, col in enumerate(ordered_cols):
                v = cells[col]["value"]
                if isinstance(v, str) and v.strip():
                    label = _norm_header(v)
                    for next_col in ordered_cols[idx + 1 : idx + 3]:
                        num = _to_decimal(cells[next_col]["value"], default=None)
                        if num is not None:
                            pairs.append((label, num))
                            break
        return pairs

    # 1. Growth Financials table (Row 1 headers -> Row 2 authoritative values)
    if len(growth_rows) >= 2:
        gf_headers = {
            col: _norm_header(c["value"])
            for col, c in growth_rows[0][1].items()
            if c["value"] not in (None, "")
        }
        gf_vals = growth_rows[1][1]
        gf_current_cars: Decimal | None = None
        gf_cars_retiring: Decimal | None = None
        gf_cars_retiring_formula = ""
        for col, htext in gf_headers.items():
            num = _to_decimal(_cell_val(gf_vals, col), default=None)
            if htext == "current cars" and num is not None and num > 0:
                gf_current_cars = num
            elif "cars retiring" in htext:
                gf_cars_retiring = num
                meta = _cell_meta(gf_vals, col)
                gf_cars_retiring_formula = (meta.get("formula") or "") if meta else ""
            if num is None:
                continue
            if "growth rate" in htext:
                settings_updates["target_growth_rate_pct"] = (
                    num * Decimal("100") if num <= Decimal("1") else num
                ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            elif htext == "1 year ago" and num > 0:
                settings_updates["medallions_1_year_ago"] = int(round(float(num)))
            elif "inventory rate" in htext and Decimal("0") <= num < Decimal("1"):
                settings_updates["inventory_rate"] = num.quantize(
                    Decimal("0.0000000001"), rounding=ROUND_HALF_UP
                )
            elif "average lease" in htext and num > Decimal("100"):
                settings_updates["average_lease_weekly"] = num.quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
            elif "hybrid cost" in htext and num > 0:
                settings_updates["hybrid_cost"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            elif "wav cost" in htext and num > 0:
                settings_updates["wav_cost"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            elif "interest rate" in htext and num > 0:
                settings_updates["car_loan_interest_rate_pct"] = (
                    num * Decimal("100") if num <= Decimal("1") else num
                ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            elif "retirement" in htext and num > 0:
                settings_updates["retirement_years"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        # Infer retirement_years from `Cars Retiring` formula (`.../8`) or ratio (`545 / 68.125 = 8.00`)
        if "retirement_years" not in settings_updates:
            m_ret = re.search(r"/\s*(\d+(?:\.\d+)?)", gf_cars_retiring_formula)
            if m_ret:
                parsed_ret = _to_decimal(m_ret.group(1), default=None)
                if parsed_ret is not None and parsed_ret > 0:
                    settings_updates["retirement_years"] = parsed_ret.quantize(
                        TWO_PLACES, rounding=ROUND_HALF_UP
                    )
            elif gf_current_cars and gf_cars_retiring and gf_cars_retiring > 0:
                settings_updates["retirement_years"] = (
                    gf_current_cars / gf_cars_retiring
                ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    # Also support key-value layout in Growth Financials (e.g. synthetic test workbooks)
    for label, num in _scan_kv(growth_rows):
        if "growth rate" in label and "target_growth_rate_pct" not in settings_updates:
            settings_updates["target_growth_rate_pct"] = (
                num * Decimal("100") if num <= Decimal("1") else num
            ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        elif "retirement" in label and num > 0:
            settings_updates["retirement_years"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "hybrid cost" in label and num > 0 and "hybrid_cost" not in settings_updates:
            settings_updates["hybrid_cost"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "wav cost" in label and num > 0 and "wav_cost" not in settings_updates:
            settings_updates["wav_cost"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "interest rate" in label and num > 0 and "car_loan_interest_rate_pct" not in settings_updates:
            settings_updates["car_loan_interest_rate_pct"] = (
                num * Decimal("100") if num <= Decimal("1") else num
            ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    # 2. WeeklyInfo2 exact cells + Week Ending serial lookup key
    winfo_by_row = {rn: cells for rn, cells in weekly_info_rows}
    target_week_ending_serial = _to_decimal(
        _cell_val(winfo_by_row.get(3, {}), "B"), default=None
    )

    for label, num in _scan_kv(weekly_info_rows):
        if "cc processing rate" in label and Decimal("-1") < num < Decimal("1"):
            settings_updates["cc_processing_rate"] = num.quantize(
                Decimal("0.0000000001"), rounding=ROUND_HALF_UP
            )
        elif "medallions 1 year ago" in label and num > 0:
            settings_updates["medallions_1_year_ago"] = int(round(float(num)))
        elif "base lease" in label and num > 0:
            settings_updates["base_lease_rate_monthly"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "market value" in label and num > 0:
            settings_updates["medallion_market_value"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    # WeeklyInfo2 vertical header/value pairs: A88="Base Lease Rate/Month" -> A89=600, A93="Medallion Value" -> A94=105000
    a89 = _to_decimal(_cell_val(winfo_by_row.get(89, {}), "A"), default=None)
    if a89 is not None and a89 > 0 and "base_lease_rate_monthly" not in settings_updates:
        settings_updates["base_lease_rate_monthly"] = a89.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    a94 = _to_decimal(_cell_val(winfo_by_row.get(94, {}), "A"), default=None)
    if a94 is not None and a94 > 0 and "medallion_market_value" not in settings_updates:
        settings_updates["medallion_market_value"] = a94.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    # 3. SUMMARY sheet: populate ALL 5 executive comparison metrics
    debt_components: dict[str, Decimal] = {}
    for label, num in _scan_kv(summary_rows):
        if label in ("gross income", "gross income yearly"):
            workbook_summary["gross_income_yearly"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif label in ("expenses", "total expenses", "expenses yearly"):
            workbook_summary["total_expenses_yearly"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif ("excess" in label and "cash" in label) or label == "free cash flow":
            workbook_summary["excess_cash_flow_yearly"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif label == "current income" or "net profit" in label:
            workbook_summary["current_net_profit"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "total debt" in label or "total loans" in label:
            workbook_summary["total_debt_balance"] = num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif "vehicle loan balance" in label:
            debt_components["vehicle"] = num
        elif "medallion loan balance" in label:
            debt_components["medallion"] = num
        elif "sba loan balance" in label:
            debt_components["sba"] = num
        elif "exec" in label and "payroll" in label and num > 0:
            workbook_summary["legacy_exec_payroll_annual"] = num.quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )

    if "total_debt_balance" not in workbook_summary and debt_components:
        workbook_summary["total_debt_balance"] = sum(
            debt_components.values(), Decimal("0.00")
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    # 4. Weekly sheet: match exact Week Ending from WeeklyInfo2!B3, or latest COMPLETED week (Med Paid Out > 0 & numeric Avg Lease)
    if len(weekly_rows) >= 2:
        header_map = {
            col: _norm_header(c["value"])
            for col, c in weekly_rows[0][1].items()
            if c["value"] not in (None, "")
        }
        col_end_dt = _find_col(header_map, "end date")
        col_med_paid = _find_col(header_map, "med paid out")
        col_avg_lease = _find_col(header_map, "average lease", "avg lease")
        col_inv_rate = _find_col(header_map, "inventory rate", "inv rate")
        col_cc_avg = _find_col(header_map, "cc med avg", "cc per med", "6wk avg", "cc 6wk")
        col_cc_rate = _find_col(header_map, "cc rate", "cc processing rate", "processing rate")
        col_1yr = _find_col(header_map, "1yearago", "1 year ago")

        chosen_cells: dict[str, dict] | None = None
        if target_week_ending_serial is not None and col_end_dt:
            for _, cells in weekly_rows[1:]:
                end_num = _to_decimal(_cell_val(cells, col_end_dt), default=None)
                if end_num is not None and abs(end_num - target_week_ending_serial) <= Decimal("0.5"):
                    chosen_cells = cells
                    break

        if chosen_cells is None:
            for _, cells in reversed(weekly_rows[1:]):
                med_paid = _to_decimal(_cell_val(cells, col_med_paid), default=Decimal("0")) if col_med_paid else Decimal("1")
                avg_l = _to_decimal(_cell_val(cells, col_avg_lease), default=None)
                if (med_paid is None or med_paid > Decimal("0")) and avg_l is not None and avg_l > Decimal("100"):
                    chosen_cells = cells
                    break

        if chosen_cells is not None:
            if "average_lease_weekly" not in settings_updates:
                avg_l = _to_decimal(_cell_val(chosen_cells, col_avg_lease), default=None)
                if avg_l is not None and avg_l > Decimal("100"):
                    settings_updates["average_lease_weekly"] = avg_l.quantize(
                        Decimal("0.00000001"), rounding=ROUND_HALF_UP
                    )
            if "inventory_rate" not in settings_updates:
                inv_r = _to_decimal(_cell_val(chosen_cells, col_inv_rate), default=None)
                if inv_r is not None and Decimal("0") <= inv_r < Decimal("1"):
                    settings_updates["inventory_rate"] = inv_r.quantize(
                        Decimal("0.0000000001"), rounding=ROUND_HALF_UP
                    )
            cc_a = _to_decimal(_cell_val(chosen_cells, col_cc_avg), default=None)
            if cc_a is not None and cc_a > Decimal("0"):
                settings_updates["cc_per_med_6wk_avg"] = cc_a.quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
            if "cc_processing_rate" not in settings_updates:
                cc_r = _to_decimal(_cell_val(chosen_cells, col_cc_rate), default=None)
                if cc_r is not None and Decimal("-1") < cc_r < Decimal("1"):
                    settings_updates["cc_processing_rate"] = cc_r.quantize(
                        Decimal("0.0000000001"), rounding=ROUND_HALF_UP
                    )
            if "medallions_1_year_ago" not in settings_updates and col_1yr:
                m1 = _to_decimal(_cell_val(chosen_cells, col_1yr), default=None)
                if m1 is not None and m1 > 0:
                    settings_updates["medallions_1_year_ago"] = int(round(float(m1)))

    return settings_updates, workbook_summary


def _parse_credit_cards_incoming(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    """
    Parse `Credit Cards Incoming` daily settlement ledger into CurbSettlementDay dicts.
    Keyed as `XLSX-<YYYY-MM-DD>` so live `CURB_API` records supersede workbook rows cleanly.
    """
    header_map: dict[str, str] | None = None
    by_date: dict[date, dict] = {}

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("receipt date" in v or v == "date" for v in vals) and any(
                "sub total" in v or "subtotal" in v or "processing" in v for v in vals
            ):
                header_map = norm
            continue

        col_dt = _find_col(header_map, "receipt date", "date")
        col_sub = _find_col(header_map, "sub total", "subtotal")
        col_proc = _find_col(header_map, "processing fees", "processing fee")
        col_ded = _find_col(header_map, "deductions", "deduction")
        col_svc = _find_col(header_map, "service fee", "service fees")
        col_disb = _find_col(header_map, "disbursement fee", "disbursement")
        col_tot = _find_col(header_map, "total")
        col_cb = _find_col(header_map, "chargebacks", "chargeback")
        col_rate = _find_col(header_map, "rate")

        rec_date = _to_date(_cell_val(cells, col_dt))
        if rec_date is None:
            continue

        sub_total = _to_q2(_cell_val(cells, col_sub))
        proc_fees = _to_q2(_cell_val(cells, col_proc))
        deductions = _to_q2(_cell_val(cells, col_ded))
        svc_fee = _to_q2(_cell_val(cells, col_svc))
        disb_fee = _to_q2(_cell_val(cells, col_disb))
        total = _to_q2(_cell_val(cells, col_tot))
        chargebacks = _to_q2(_cell_val(cells, col_cb))

        if sub_total == Decimal("0.00") and total == Decimal("0.00") and proc_fees == Decimal("0.00"):
            continue

        raw_rate = _to_decimal(_cell_val(cells, col_rate), default=None)
        if raw_rate is None or abs(raw_rate) >= Decimal("1"):
            rate = (
                (proc_fees / sub_total).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
                if sub_total != Decimal("0.00")
                else Decimal("0.000000")
            )
        else:
            rate = raw_rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

        by_date[rec_date] = {
            "payment_id": f"XLSX-{rec_date.isoformat()}",
            "receipt_date": rec_date,
            "payment_timestamp": None,
            "sub_total": sub_total,
            "processing_fees": proc_fees,
            "deductions": deductions,
            "raw_api_deductions": None,
            "service_fee": svc_fee,
            "disbursement_fee": disb_fee,
            "chargebacks": chargebacks,
            "total": total,
            "processing_rate": rate,
            "status": "Paid",
            "source": CurbSettlementDay.Source.WORKBOOK,
        }

    return [by_date[d] for d in sorted(by_date.keys())]


def _parse_weekly_history(rows: list[tuple[int, dict[str, dict]]]) -> list[dict]:
    """
    Parse completed weeks from the `Weekly` sheet into WeeklyFinancialHistory dicts.
    Skips future/incomplete weeks where `Med Paid Out <= 0`.
    """
    header_map: dict[str, str] | None = None
    by_end: dict[date, dict] = {}

    for _, cells in rows:
        if header_map is None:
            norm = {col: _norm_header(c["value"]) for col, c in cells.items() if c["value"] not in (None, "")}
            vals = set(norm.values())
            if any("end date" in v for v in vals) and any("med paid out" in v or "curb" in v for v in vals):
                header_map = norm
            continue

        col_wk = _find_col(header_map, "week")
        col_start = _find_col(header_map, "start date")
        col_end = _find_col(header_map, "end date")
        col_curb = _find_col(header_map, "curb")
        col_other = _find_col(header_map, "other income")
        col_reimb = _find_col(header_map, "reimbursements", "driver reimbursements")
        col_ez = _find_col(header_map, "ezpass", "ez pass")
        col_tix = _find_col(header_map, "tickets")
        col_med_exp = _find_col(header_map, "medallion expenses", "medallion expense")
        col_ovh = _find_col(header_map, "overhead")
        col_loans = _find_col(header_map, "loans")
        col_self = _find_col(header_map, "self insurance")
        col_ins = _find_col(header_map, "insider lease payments", "insider lease")
        col_exec_dist = _find_col(header_map, "executive distributions", "exec distributions")
        col_cf = _find_col(header_map, "cash flow")
        col_med_paid = _find_col(header_map, "med paid out")
        col_act_lease = _find_col(header_map, "actual lease charged")
        col_tot_curb = _find_col(header_map, "total curb")
        col_cc_rate = _find_col(header_map, "cc rate")
        col_cur_meds = _find_col(header_map, "current medallions")
        col_avg_fares = _find_col(header_map, "average total fares", "avg total fares")
        col_govt = _find_col(header_map, "govt fees", "government fees")

        week_end = _to_date(_cell_val(cells, col_end))
        if week_end is None:
            continue
        meds_paid = _to_int(_cell_val(cells, col_med_paid), 0)
        if meds_paid <= 0:
            continue

        week_start = _to_date(_cell_val(cells, col_start)) or (week_end - timedelta(days=6))
        week_num = _to_int(_cell_val(cells, col_wk), 0)
        if week_num <= 0:
            week_num = week_end.isocalendar()[1]

        cc_rate_raw = _to_decimal(_cell_val(cells, col_cc_rate), default=Decimal("0")) or Decimal("0")
        if abs(cc_rate_raw) >= Decimal("1"):
            cc_rate_raw = Decimal("0")

        raw_exec_dist = _to_decimal(_cell_val(cells, col_exec_dist), default=None) if col_exec_dist else None
        exec_dist_val = (
            raw_exec_dist.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if raw_exec_dist is not None
            else None
        )

        by_end[week_end] = {
            "week_start": week_start,
            "week_end": week_end,
            "week_number": max(1, min(53, week_num)),
            "curb_net": _to_q2(_cell_val(cells, col_curb)),
            "total_curb": _to_q2(_cell_val(cells, col_tot_curb)),
            "other_income": _to_q2(_cell_val(cells, col_other)),
            "reimbursements": _to_q2(_cell_val(cells, col_reimb)),
            "ez_pass": _to_q2(_cell_val(cells, col_ez)),
            "tickets": _to_q2(_cell_val(cells, col_tix)),
            "medallion_expenses": _to_q2(_cell_val(cells, col_med_exp)),
            "overhead": _to_q2(_cell_val(cells, col_ovh)),
            "loans": _to_q2(_cell_val(cells, col_loans)),
            "self_insurance": _to_q2(_cell_val(cells, col_self)),
            "insider_lease_payments": _to_q2(_cell_val(cells, col_ins)),
            "exec_distributions": exec_dist_val,
            "cash_flow": _to_q2(_cell_val(cells, col_cf)),
            "meds_paid_out": meds_paid,
            "actual_lease_charged": (
                _to_decimal(_cell_val(cells, col_act_lease), Decimal("0")) or Decimal("0")
            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            "cc_rate": cc_rate_raw.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
            "current_medallions": max(0, _to_int(_cell_val(cells, col_cur_meds), meds_paid)),
            "avg_total_fares": (
                _to_decimal(_cell_val(cells, col_avg_fares), Decimal("0")) or Decimal("0")
            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            "govt_fees_per_med": (
                _to_decimal(_cell_val(cells, col_govt), Decimal("0")) or Decimal("0")
            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
        }

    return [by_end[d] for d in sorted(by_end.keys())]


def _apply_parsed_payload(
    *,
    med_loans: list[dict],
    veh_loans: list[dict],
    sba_loans: list[dict],
    distributions: list[dict],
    ownerships: list[dict],
    recurring_lines: list[dict],
    settings_updates: dict,
    curb_settlements: list[dict] | None = None,
    weekly_history: list[dict] | None = None,
    legacy_exec_payroll_annual: Decimal | None = None,
    actor=None,
) -> None:
    """Atomically replace/upsert C-Suite datasets inside an active transaction."""
    cfg = CsuiteSettings.get_solo()
    for field, value in settings_updates.items():
        if hasattr(cfg, field):
            setattr(cfg, field, value)
    cfg.last_workbook_import_at = timezone.now()
    if actor is not None:
        cfg.updated_by = actor
    cfg.save()

    if med_loans:
        MedallionLoan.objects.all().delete()
        MedallionLoan.objects.bulk_create(
            [MedallionLoan(**row, updated_by=actor) for row in med_loans]
        )

    if veh_loans:
        VehicleLoan.objects.all().delete()
        VehicleLoan.objects.bulk_create(
            [VehicleLoan(**row, updated_by=actor) for row in veh_loans]
        )

    if sba_loans:
        SbaLoan.objects.all().delete()
        SbaLoan.objects.bulk_create(
            [SbaLoan(**row, updated_by=actor) for row in sba_loans]
        )

    if distributions:
        preserved_excludes = set(
            MedallionDistribution.objects.filter(exclude_from_excess=True).values_list(
                "medallion_no", flat=True
            )
        )
        MedallionDistribution.objects.all().delete()
        MedallionDistribution.objects.bulk_create(
            [
                MedallionDistribution(
                    **row,
                    exclude_from_excess=(
                        bool(row.get("exclude_from_excess", False))
                        or row["medallion_no"] in preserved_excludes
                    ),
                    updated_by=actor,
                )
                for row in distributions
            ]
        )

    if ownerships:
        MedallionOwnership.objects.all().delete()
        MedallionOwnership.objects.bulk_create(
            [MedallionOwnership(**row, updated_by=actor) for row in ownerships]
        )

    if recurring_lines:
        preserved_attributions = {
            (acct or "").strip().lower(): (pg, bo or "")
            for acct, pg, bo in RecurringLineItem.objects.values_list(
                "account", "partner_group", "beneficial_owner"
            )
            if (pg and pg != PartnerGroup.UNASSIGNED) or (bo or "").strip()
        }
        RecurringLineItem.objects.all().delete()
        rec_objs = []
        for row in recurring_lines:
            acct_key = (row.get("account") or "").strip().lower()
            pg, bo = preserved_attributions.get(
                acct_key, (PartnerGroup.UNASSIGNED, "")
            )
            rec_objs.append(
                RecurringLineItem(
                    **row,
                    partner_group=pg,
                    beneficial_owner=bo,
                    updated_by=actor,
                )
            )
        RecurringLineItem.objects.bulk_create(rec_objs)

    if curb_settlements:
        api_dates = set(
            CurbSettlementDay.objects.filter(
                source=CurbSettlementDay.Source.CURB_API
            ).values_list("receipt_date", flat=True)
        )
        CurbSettlementDay.objects.filter(
            source=CurbSettlementDay.Source.WORKBOOK
        ).delete()
        to_insert = [
            CurbSettlementDay(**row)
            for row in curb_settlements
            if row["receipt_date"] not in api_dates
        ]
        if to_insert:
            CurbSettlementDay.objects.bulk_create(to_insert, batch_size=500)

    if weekly_history:
        snapshot_ends = set(
            WeeklyFinancialHistory.objects.filter(
                source=WeeklyFinancialHistory.Source.SNAPSHOT
            ).values_list("week_end", flat=True)
        )
        WeeklyFinancialHistory.objects.filter(
            source=WeeklyFinancialHistory.Source.WORKBOOK
        ).delete()

        imported_add_backs_annual = sum(
            (Decimal(r.get("annual_amount") or Decimal("0.00")) for r in recurring_lines if is_add_back_category(r.get("category", ""))),
            Decimal("0.00"),
        )
        effective_exec_payroll_annual = (
            legacy_exec_payroll_annual
            if legacy_exec_payroll_annual is not None
            else abs(imported_add_backs_annual)
        )
        exec_payroll_wk = _to_q2(effective_exec_payroll_annual / Decimal("52"))
        target_growth_pct = Decimal(cfg.target_growth_rate_pct or Decimal("10.000"))
        default_1yr = int(cfg.medallions_1_year_ago or 550)
        by_week_end: dict[date, int] = {}
        to_insert_history: list[WeeklyFinancialHistory] = []

        for row in weekly_history:
            w_end = row["week_end"]
            cur_meds = int(row["current_medallions"] or row["meds_paid_out"] or 0)
            by_week_end[w_end] = cur_meds
            if w_end in snapshot_ends:
                continue

            row_copy = dict(row)
            if row_copy.get("exec_distributions") is None:
                subtotal_no_exec = _to_q2(
                    row_copy["curb_net"]
                    + row_copy["other_income"]
                    + row_copy["reimbursements"]
                    + row_copy["ez_pass"]
                    + row_copy["tickets"]
                    + row_copy["medallion_expenses"]
                    + row_copy["overhead"]
                    + row_copy["loans"]
                    + row_copy["self_insurance"]
                    + row_copy["insider_lease_payments"]
                )
                inferred = _to_q2(row_copy["cash_flow"] - subtotal_no_exec)
                row_copy["exec_distributions"] = (
                    inferred if abs(inferred) > Decimal("1.00") else Decimal("0.00")
                )

            target_1yr = w_end - timedelta(days=364)
            meds_1yr = None
            for offset in (0, -1, 1, -2, 2, -3, 3, -4, 4):
                cand = by_week_end.get(target_1yr + timedelta(days=offset))
                if cand is not None:
                    meds_1yr = cand
                    break
            if meds_1yr is None:
                meds_1yr = default_1yr
            cars_target = int(
                round(
                    float(
                        Decimal(cur_meds)
                        * (Decimal("1") + (target_growth_pct / Decimal("100")))
                    )
                )
            )

            to_insert_history.append(
                WeeklyFinancialHistory(
                    **row_copy,
                    exec_payroll_weekly=exec_payroll_wk,
                    source=WeeklyFinancialHistory.Source.WORKBOOK,
                    is_locked=True,
                    report_snapshot_json={
                        "growth_panel": {
                            "medallions_1_year_ago": int(meds_1yr),
                            "current_medallions": int(cur_meds),
                            "target_growth_pct": str(target_growth_pct),
                            "cars_target": cars_target,
                        }
                    },
                )
            )

        if to_insert_history:
            WeeklyFinancialHistory.objects.bulk_create(to_insert_history, batch_size=500)


def import_csuite_workbook(
    file_or_path: str | Path | IO[bytes],
    *,
    dry_run: bool = False,
    actor=None,
) -> dict:
    """
    Stream-parse QML - CSUITE FINANCIALS.xlsx using zipfile + ET.iterparse.
    Skips massive sheets (Payments, Pivot Tables, Helper) while loading Credit Cards Incoming
    and Weekly history alongside Phase 1 balance-sheet, loan, ownership, and P&L sheets.
    Supports dry_run=True (exact post-import projection rolled back via savepoint)
    and idempotent atomic commit (dry_run=False).
    """
    with zipfile.ZipFile(file_or_path, "r") as zf:
        sheet_map, ordered_names = _read_workbook_sheet_map(zf)
        shared_strings = _read_shared_strings(zf)

        normalized_to_actual = {_norm_sheet_key(name): name for name in ordered_names}
        loaded_sheets: list[str] = []
        skipped_sheets: list[str] = []

        def _load_target(key: str) -> list[tuple[int, dict[str, dict]]]:
            actual = normalized_to_actual.get(key)
            if not actual:
                return []
            loaded_sheets.append(actual)
            return list(_iter_sheet_rows(zf, sheet_map[actual], shared_strings))

        med_loan_raw = _load_target("medallion_loans")
        veh_loan_raw = _load_target("vehicle_loans")
        sba_loan_raw = _load_target("sba_loans")
        dist_raw = _load_target("distributions")
        own_raw = _load_target("ownership")
        rec_raw = _load_target("recurring_expenses")
        growth_raw = _load_target("growth_financials")
        winfo_raw = _load_target("weeklyinfo2") or _load_target("weekly_info2")
        summary_raw = _load_target("summary")
        weekly_raw = _load_target("weekly")
        cc_incoming_raw = _load_target("credit_cards_incoming")

        loaded_set = set(loaded_sheets)
        skipped_sheets = [name for name in ordered_names if name not in loaded_set]

    med_loans = _parse_medallion_loans(med_loan_raw)
    veh_loans = _parse_vehicle_loans(veh_loan_raw)
    sba_loans = _parse_sba_loans(sba_loan_raw)
    distributions = _parse_distributions(dist_raw)
    ownerships = _parse_ownership(own_raw)
    curb_settlements = _parse_credit_cards_incoming(cc_incoming_raw)
    weekly_history = _parse_weekly_history(weekly_raw)

    known_lenders = {r["lender"] for r in med_loans if r["lender"]}
    recurring_lines, wb_cached_annuals = _parse_recurring_expenses(
        rec_raw, known_lenders=known_lenders
    )
    settings_updates, workbook_summary = _extract_settings_and_summary(
        growth_raw, winfo_raw, summary_raw, weekly_raw
    )

    counts = {
        "medallion_loans": len(med_loans),
        "medallion_loans_manual_override": sum(
            1 for r in med_loans if r["manual_balance_override"] is not None
        ),
        "vehicle_loans": len(veh_loans),
        "sba_loans": len(sba_loans),
        "distributions": len(distributions),
        "ownerships": len(ownerships),
        "recurring_lines": len(recurring_lines),
        "curb_settlements": len(curb_settlements),
        "weekly_history": len(weekly_history),
    }

    line_variances: list[dict] = []
    summary_comparison: list[dict] = []

    with transaction.atomic():
        _apply_parsed_payload(
            med_loans=med_loans,
            veh_loans=veh_loans,
            sba_loans=sba_loans,
            distributions=distributions,
            ownerships=ownerships,
            recurring_lines=recurring_lines,
            settings_updates=settings_updates,
            curb_settlements=curb_settlements,
            weekly_history=weekly_history,
            legacy_exec_payroll_annual=workbook_summary.get("legacy_exec_payroll_annual"),
            actor=actor,
        )
        projected = _compute_csuite_snapshot_uncached(use_live_baselines=False)
        projected_summary = {
            "gross_income_yearly": projected["summary"]["gross_income_yearly"],
            "total_expenses_yearly": projected["summary"]["total_expenses_yearly"],
            "excess_cash_flow_yearly": projected["summary"]["excess_cash_flow_yearly"],
            "current_net_profit": projected["summary"]["current_net_profit"],
            "total_debt_balance": projected["loans"]["total_debt_balance"],
        }

        for row in projected["budget"]["rows"]:
            acct_key = row["account"].strip().lower()
            if acct_key not in wb_cached_annuals:
                continue
            wb_val = wb_cached_annuals[acct_key]
            diff = (row["annual"] - wb_val).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if abs(diff) > Decimal("1.00"):
                line_variances.append(
                    {
                        "account": row["account"],
                        "category": row["category"],
                        "calc_mode": row["calc_mode_label"],
                        "projected_annual": row["annual"],
                        "workbook_annual": wb_val,
                        "diff": diff,
                        "abs_diff": abs(diff),
                    }
                )
        line_variances.sort(key=lambda r: -r["abs_diff"])

        metric_specs = (
            ("gross_income_yearly", "Gross Income (Yearly)"),
            ("total_expenses_yearly", "Expenses (Yearly)"),
            ("excess_cash_flow_yearly", "Excess Free Cash Flow"),
            ("current_net_profit", "Current Net Profit"),
            ("total_debt_balance", "Total Debt Balance"),
        )
        for key, label in metric_specs:
            proj_val = projected_summary[key]
            wb_val = workbook_summary.get(key)
            diff_val = (
                (proj_val - wb_val).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                if wb_val is not None
                else None
            )
            summary_comparison.append(
                {
                    "key": key,
                    "label": label,
                    "projected": proj_val,
                    "workbook": wb_val,
                    "diff": diff_val,
                }
            )

        if dry_run:
            transaction.set_rollback(True)
        else:
            AuditLog.objects.create(
                actor=actor,
                module="csuite",
                record_id="workbook_import",
                action="CSUITE_WORKBOOK_IMPORTED",
                diff_json={
                    "counts": counts,
                    "loaded_sheets": loaded_sheets,
                    "skipped_sheets": skipped_sheets,
                    "projected_gross_income": str(projected_summary["gross_income_yearly"]),
                    "projected_net_profit": str(projected_summary["current_net_profit"]),
                    "projected_total_debt": str(projected_summary["total_debt_balance"]),
                    "line_variance_count": len(line_variances),
                },
            )

    invalidate_csuite_cache()

    return {
        "dry_run": dry_run,
        "loaded_sheets": loaded_sheets,
        "skipped_sheets": skipped_sheets,
        "counts": counts,
        "settings_updates": {k: str(v) for k, v in settings_updates.items()},
        "projected_summary": projected_summary,
        "workbook_summary": workbook_summary,
        "summary_comparison": summary_comparison,
        "line_variances": line_variances,
    }
