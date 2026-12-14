"""Idempotent openpyxl preloader for TIF Payments.xlsx (Current Year + optional 2025 / Payments_Raw tabs)."""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import openpyxl
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.pos_mirror.models import PosMedallion
from apps.tif.models import (
    TifEnrollment,
    TifPayment,
    TifQuarterRecord,
    TifSettings,
)
from apps.tif.services import generate_enrollment_quarters

TWO_PLACES = Decimal("0.01")
HACK_UP_MIN = Decimal("10000.00")
RATE_CUTOFF_DATE = date(2025, 3, 28)

QUARTER_HEADER_RE = re.compile(r"Q([1-4])\s*[-/]\s*(\d{4})", re.IGNORECASE)
DATE_IN_TEXT_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")
APP_SENT_RE = re.compile(r"application\s+se(?:nt|tn)\s+(\d{1,2}/\d{1,2}/\d{4})", re.IGNORECASE)
FORMER_MED_RE = re.compile(r"\bformer\s+([A-Z0-9]+)\b", re.IGNORECASE)


def _to_date(val) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    text = str(val).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _to_decimal(val) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float, Decimal)):
        try:
            d = Decimal(str(val)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            return d if d > Decimal("0.00") else None
        except (InvalidOperation, ValueError):
            return None
    cleaned = str(val).strip().replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        d = Decimal(cleaned).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        return d if d > Decimal("0.00") else None
    except (InvalidOperation, ValueError):
        return None


def _extract_cell_fill_status(cell) -> str:
    """Detect blank-cell color fill convention: Orange -> SHORT_TRIPS, Red -> MISSING_PAYMENT, Gray -> NOT_EXPECTED."""
    fill = getattr(cell, "fill", None)
    if fill is None or not fill.fill_type or str(fill.fill_type).lower() == "none":
        return ""
    for color_attr in ("fgColor", "start_color"):
        color_obj = getattr(fill, color_attr, None)
        rgb = str(getattr(color_obj, "rgb", "") or "").strip().upper()
        if len(rgb) >= 6:
            tail = rgb[-6:]
            if tail == "FF9900":
                return TifQuarterRecord.Status.SHORT_TRIPS
            if tail == "FF0000":
                return TifQuarterRecord.Status.MISSING_PAYMENT
            if tail == "999999":
                return TifQuarterRecord.Status.NOT_EXPECTED
    return ""


def _parse_historical_hack_ups(wb) -> dict[str, tuple[date, Decimal]]:
    """Read optional '2025' and 'Payments_Raw' sheets to extract historical hack-up payouts (>= $10,000)."""
    hist: dict[str, tuple[date, Decimal]] = {}

    def _record(med: str, dt: date | None, amt: Decimal | None):
        if not med or dt is None or amt is None or amt < HACK_UP_MIN:
            return
        existing = hist.get(med)
        if existing is None or dt >= existing[0]:
            hist[med] = (dt, amt)

    sheet_map = {name.strip().lower(): wb[name] for name in wb.sheetnames}

    # 1. Payments_Raw (Date, Medallion, Amount columns)
    raw_ws = sheet_map.get("payments_raw")
    if raw_ws is not None:
        header_idx = None
        date_col = med_col = amt_col = None
        for r_idx in range(1, min(15, raw_ws.max_row + 1)):
            vals = [str(raw_ws.cell(r_idx, c).value or "").strip().lower() for c in range(1, min(15, raw_ws.max_column + 1))]
            for i, v in enumerate(vals, start=1):
                if "date" in v and date_col is None:
                    date_col = i
                if ("med" in v or "cab" in v) and med_col is None:
                    med_col = i
                if ("amount" in v or "amt" in v or "paid" in v) and amt_col is None:
                    amt_col = i
            if date_col and med_col and amt_col:
                header_idx = r_idx
                break
        if header_idx:
            for r_idx in range(header_idx + 1, raw_ws.max_row + 1):
                med_val = str(raw_ws.cell(r_idx, med_col).value or "").strip().upper()
                if not med_val or med_val == "TOTAL":
                    continue
                _record(
                    med_val,
                    _to_date(raw_ws.cell(r_idx, date_col).value),
                    _to_decimal(raw_ws.cell(r_idx, amt_col).value),
                )

    # 2. 2025 sheet (MED# header + date-typed hack-up columns)
    ws_2025 = sheet_map.get("2025")
    if ws_2025 is not None:
        h_row = None
        for r_idx in range(1, min(25, ws_2025.max_row + 1)):
            if str(ws_2025.cell(r_idx, 1).value or "").strip().upper() == "MED#":
                h_row = r_idx
                break
        if h_row:
            date_cols: list[tuple[int, date]] = []
            for c_idx in range(2, ws_2025.max_column + 1):
                hv = ws_2025.cell(h_row, c_idx).value
                if isinstance(hv, (datetime, date)):
                    date_cols.append((c_idx, _to_date(hv)))
            for r_idx in range(h_row + 1, ws_2025.max_row + 1):
                med_val = str(ws_2025.cell(r_idx, 1).value or "").strip().upper()
                if not med_val or med_val == "TOTAL":
                    break
                for c_idx, c_date in date_cols:
                    amt = _to_decimal(ws_2025.cell(r_idx, c_idx).value)
                    if amt is not None and amt >= HACK_UP_MIN:
                        _record(med_val, c_date, amt)

    return hist


def _find_current_year_sheet(wb):
    for name in wb.sheetnames:
        if name.strip().lower() == "current year":
            return wb[name]
    return wb.active


def _load_pos_medallion_enrichment() -> dict[str, tuple[str, str]]:
    """Return {medallion_no: (vin, 'YEAR MAKER MODEL')} from pos_mirror safely."""
    result: dict[str, tuple[str, str]] = {}
    try:
        for pm in PosMedallion.objects.order_by("medallion_no", "status_id", "-taxi_id"):
            med = (pm.medallion_no or "").strip().upper()
            if not med or med in result:
                continue
            vin = (pm.vin or "").strip().upper()[:40]
            model = " ".join(
                p
                for p in (
                    (pm.make_year or "").strip(),
                    (pm.maker or "").strip(),
                    (pm.model or "").strip(),
                )
                if p
            )[:100]
            result[med] = (vin, model)
    except DatabaseError:
        pass
    return result


def _find_matching_enrollment(medallion_no: str, initial_hack_up_date: date | None) -> TifEnrollment | None:
    qs = list(
        TifEnrollment.objects.filter(medallion_no=medallion_no).order_by(
            "-initial_hack_up_date", "-id"
        )
    )
    if not qs:
        return None
    if initial_hack_up_date is not None:
        for e in qs:
            if e.initial_hack_up_date == initial_hack_up_date:
                return e
    for e in qs:
        if e.initial_hack_up_date is None:
            return e
    return qs[0]


def _parse_workbook_records(file_or_path) -> tuple[list[dict], dict]:
    """Parse TIF Payments.xlsx into normalized row payloads + summary stats."""
    wb = openpyxl.load_workbook(file_or_path, data_only=True)
    ws = _find_current_year_sheet(wb)
    if ws is None:
        raise ValueError("Workbook does not contain a readable 'Current Year' worksheet.")

    header_row = None
    for r_idx in range(1, min(30, ws.max_row + 1)):
        if str(ws.cell(r_idx, 1).value or "").strip().upper() == "MED#":
            header_row = r_idx
            break
    if header_row is None:
        raise ValueError("Could not find header row with 'MED#' in Column A of 'Current Year'.")

    # Detect dynamic columns
    init_col = 2
    exp_col = 3
    ops_cols: list[tuple[int, int, int, date | None]] = []  # (col_idx, year, quarter, paid_date)
    hack_up_date_cols: list[tuple[int, date]] = []          # (col_idx, payout_date)
    hack_ups_due_col: int | None = None
    note_col: int | None = None

    for c_idx in range(2, ws.max_column + 1):
        hv = ws.cell(header_row, c_idx).value
        if hv is None:
            continue
        if isinstance(hv, (datetime, date)):
            dt = _to_date(hv)
            if dt is not None:
                hack_up_date_cols.append((c_idx, dt))
            continue

        h_str = str(hv).strip()
        h_low = h_str.lower()
        if "initial" in h_low and "hack" in h_low:
            init_col = c_idx
            continue
        if "exp" in h_low and c_idx <= 4:
            exp_col = c_idx
            continue
        if "hack" in h_low and "due" in h_low:
            hack_ups_due_col = c_idx
            continue
        if "note" in h_low:
            note_col = c_idx
            continue

        q_match = QUARTER_HEADER_RE.search(h_str)
        if q_match:
            q_num = int(q_match.group(1))
            q_year = int(q_match.group(2))
            d_match = DATE_IN_TEXT_RE.search(h_str)
            q_paid_dt = _to_date(d_match.group(1)) if d_match else None
            ops_cols.append((c_idx, q_year, q_num, q_paid_dt))
            continue

        parsed_header_date = _to_date(h_str)
        if parsed_header_date is not None:
            hack_up_date_cols.append((c_idx, parsed_header_date))

    historical_hack_ups = _parse_historical_hack_ups(wb)
    cfg = TifSettings.get_solo()
    today_ny = eastern_today()

    parsed_rows: list[dict] = []
    counts = {
        "total_medallions": 0,
        "active_or_pending": 0,
        "owner_direct": 0,
        "removed": 0,
        "expired": 0,
        "hack_ups_due": 0,
        "hack_up_payments": 0,
        "operational_payments": 0,
        "short_trips_cells": 0,
        "missing_payment_cells": 0,
        "not_expected_cells": 0,
        "merging_existing": 0,
    }

    for r_idx in range(header_row + 1, ws.max_row + 1):
        raw_med = ws.cell(r_idx, 1).value
        if raw_med is None:
            break
        med_str = str(raw_med).strip().upper()
        if not med_str or med_str == "TOTAL":
            break

        medallion_no = med_str[:20]
        initial_hu_date = _to_date(ws.cell(r_idx, init_col).value)
        exp_date = _to_date(ws.cell(r_idx, exp_col).value)
        if initial_hu_date and not exp_date:
            exp_date = initial_hu_date + timedelta(days=1462)

        note_text = str(ws.cell(r_idx, note_col).value or "").strip() if note_col else ""
        note_low = note_text.lower()

        is_owner_direct = ("owner" in note_low and "directly" in note_low)
        is_removed = (not is_owner_direct) and ("removed" in note_low)

        app_sent_date = None
        m_app = APP_SENT_RE.search(note_text)
        if m_app:
            app_sent_date = _to_date(m_app.group(1))

        former_med = ""
        m_former = FORMER_MED_RE.search(note_text)
        if m_former:
            former_med = m_former.group(1).strip().upper()[:20]

        # Operational quarter cells
        ops_events: list[dict] = []
        ops_numeric_vals: list[Decimal] = []
        for c_idx, q_year, q_num, q_paid_dt in ops_cols:
            cell = ws.cell(r_idx, c_idx)
            amt = _to_decimal(cell.value)
            if amt is not None:
                ops_numeric_vals.append(amt)
                ops_events.append(
                    {
                        "kind": "PAID",
                        "year": q_year,
                        "quarter": q_num,
                        "amount": amt,
                        "paid_date": q_paid_dt or today_ny,
                    }
                )
                counts["operational_payments"] += 1
            else:
                fill_status = _extract_cell_fill_status(cell)
                if fill_status:
                    ops_events.append(
                        {
                            "kind": "STATUS",
                            "year": q_year,
                            "quarter": q_num,
                            "status": fill_status,
                        }
                    )
                    if fill_status == TifQuarterRecord.Status.SHORT_TRIPS:
                        counts["short_trips_cells"] += 1
                    elif fill_status == TifQuarterRecord.Status.MISSING_PAYMENT:
                        counts["missing_payment_cells"] += 1
                    elif fill_status == TifQuarterRecord.Status.NOT_EXPECTED:
                        counts["not_expected_cells"] += 1

        # Infer expected_quarterly_rate
        if any(v == Decimal("1000.00") for v in ops_numeric_vals):
            expected_q_rate = Decimal("1000.00")
        elif any(v in (Decimal("625.00"), Decimal("1250.00")) for v in ops_numeric_vals):
            expected_q_rate = Decimal("625.00")
        elif initial_hu_date and initial_hu_date < RATE_CUTOFF_DATE:
            expected_q_rate = Decimal("1000.00")
        else:
            expected_q_rate = Decimal("625.00")

        # Hack-up grant payouts & due amount
        hu_payments: list[tuple[date, Decimal]] = []
        for c_idx, col_dt in hack_up_date_cols:
            amt = _to_decimal(ws.cell(r_idx, c_idx).value)
            if amt is not None and amt >= HACK_UP_MIN:
                hu_payments.append((col_dt, amt))

        hack_ups_due_amt = (
            _to_decimal(ws.cell(r_idx, hack_ups_due_col).value)
            if hack_ups_due_col
            else None
        )

        expected_hu_amt = Decimal(cfg.default_hack_up_amount)
        hu_paid_amt = Decimal("0.00")
        hu_paid_date = None
        due_flag = False

        if hu_payments:
            expected_hu_amt = max(amt for _, amt in hu_payments)
            hu_paid_amt = sum((amt for _, amt in hu_payments), Decimal("0.00"))
            hu_paid_date = max(dt for dt, _ in hu_payments)
            counts["hack_up_payments"] += len(hu_payments)
        elif hack_ups_due_amt is not None and hack_ups_due_amt > Decimal("0.00"):
            expected_hu_amt = hack_ups_due_amt
            hu_paid_amt = Decimal("0.00")
            due_flag = True
            counts["hack_ups_due"] += 1
        elif not is_owner_direct and not is_removed:
            hist = historical_hack_ups.get(medallion_no)
            if hist is not None:
                hist_dt, hist_amt = hist
                expected_hu_amt = hist_amt
                hu_paid_amt = hist_amt
                hu_paid_date = hist_dt
                hu_payments.append((hist_dt, hist_amt))
                counts["hack_up_payments"] += 1
            elif initial_hu_date and initial_hu_date < date(2026, 1, 1):
                # Historical pre-2026 car with no Hack-Up Due -> mark paid so it does not falsely show $20k due
                hu_paid_amt = expected_hu_amt

        if is_owner_direct:
            final_status = TifEnrollment.Status.OWNER_DIRECT
            counts["owner_direct"] += 1
        elif is_removed:
            final_status = TifEnrollment.Status.REMOVED
            counts["removed"] += 1
        elif due_flag:
            final_status = (
                TifEnrollment.Status.APP_SENT
                if app_sent_date is not None
                else TifEnrollment.Status.PENDING_APP
            )
            counts["active_or_pending"] += 1
        elif exp_date and exp_date < today_ny:
            final_status = TifEnrollment.Status.EXPIRED
            counts["expired"] += 1
        else:
            final_status = TifEnrollment.Status.ACTIVE
            counts["active_or_pending"] += 1

        existing = _find_matching_enrollment(medallion_no, initial_hu_date)
        if existing is not None:
            counts["merging_existing"] += 1

        counts["total_medallions"] += 1
        parsed_rows.append(
            {
                "medallion_no": medallion_no,
                "initial_hack_up_date": initial_hu_date,
                "expiration_date": exp_date,
                "status": final_status,
                "is_owner_direct": is_owner_direct,
                "note": note_text,
                "application_sent_date": app_sent_date,
                "former_medallion": former_med,
                "expected_quarterly_rate": expected_q_rate,
                "expected_hack_up_amount": expected_hu_amt,
                "hack_up_paid_amount": hu_paid_amt,
                "hack_up_paid_date": hu_paid_date,
                "hu_payments": hu_payments,
                "ops_events": ops_events,
                "merges_existing": existing is not None,
            }
        )

    return parsed_rows, counts


def import_tif_workbook(file_or_path, *, dry_run: bool = False, actor=None) -> dict:
    """
    Parse and (unless dry_run=True) atomically import a TIF Payments.xlsx workbook.
    Strictly idempotent on re-runs and cleanly merges with Bekman's-synced enrollments.
    """
    parsed_rows, counts = _parse_workbook_records(file_or_path)
    if dry_run:
        return {
            "dry_run": True,
            "counts": counts,
            "sample_rows": parsed_rows[:25],
            "created_enrollments": counts["total_medallions"] - counts["merging_existing"],
            "updated_enrollments": counts["merging_existing"],
            "created_payments": 0,
        }

    pos_enrichment = _load_pos_medallion_enrichment()
    now = timezone.now()
    today_ny = eastern_today()

    created_enrollments = 0
    updated_enrollments = 0
    created_payments = 0

    with transaction.atomic():
        for row in parsed_rows:
            med = row["medallion_no"]
            enr = _find_matching_enrollment(med, row["initial_hack_up_date"])
            pos_vin, pos_model = pos_enrichment.get(med, ("", ""))

            if enr is None:
                enr = TifEnrollment(
                    medallion_no=med,
                    vin=pos_vin,
                    vehicle_model=pos_model,
                    created_by=actor,
                )
                created_enrollments += 1
            else:
                # Preserve existing Bekman's vin, vehicle_model, and hack_up link
                if not enr.vin and pos_vin:
                    enr.vin = pos_vin
                if not enr.vehicle_model and pos_model:
                    enr.vehicle_model = pos_model
                updated_enrollments += 1

            enr.status = row["status"]
            if row["initial_hack_up_date"] is not None:
                enr.initial_hack_up_date = row["initial_hack_up_date"]
            if row["expiration_date"] is not None:
                enr.expiration_date = row["expiration_date"]
            if row["application_sent_date"] is not None:
                enr.application_sent_date = row["application_sent_date"]
            if row["former_medallion"]:
                enr.former_medallion = row["former_medallion"]
            if row["note"]:
                enr.notes = row["note"]

            enr.expected_quarterly_rate = row["expected_quarterly_rate"]
            enr.expected_hack_up_amount = row["expected_hack_up_amount"]
            if row["hack_up_paid_amount"] > enr.hack_up_paid_amount:
                enr.hack_up_paid_amount = row["hack_up_paid_amount"]
            if row["hack_up_paid_date"] is not None:
                enr.hack_up_paid_date = row["hack_up_paid_date"]

            if row["is_owner_direct"]:
                enr.is_owner_direct_override = True
                enr.owner_direct_reason = (row["note"] or "Owner receives TIF directly")[:200]
                enr.owner_direct_set_by = enr.owner_direct_set_by or actor
                enr.owner_direct_set_at = enr.owner_direct_set_at or now
            elif row["status"] == TifEnrollment.Status.REMOVED and not enr.removed_date:
                enr.removed_date = today_ny

            if actor is not None:
                enr.updated_by = actor
            enr.save()

            if enr.initial_hack_up_date:
                generate_enrollment_quarters(enr)

            if enr.is_owner_direct_override:
                enr.quarters.filter(paid_amount=Decimal("0.00")).update(
                    status=TifQuarterRecord.Status.NOT_EXPECTED
                )

            # Idempotent Hack-Up TifPayments
            for pay_dt, pay_amt in row["hu_payments"]:
                exists = TifPayment.objects.filter(
                    enrollment=enr,
                    payment_type=TifPayment.PaymentType.HACK_UP,
                    payment_date=pay_dt,
                    amount=pay_amt,
                    quarter_year__isnull=True,
                    quarter_num__isnull=True,
                ).exists()
                if not exists:
                    TifPayment.objects.create(
                        payment_date=pay_dt,
                        medallion_no=med,
                        amount=pay_amt,
                        payment_type=TifPayment.PaymentType.HACK_UP,
                        enrollment=enr,
                        bank_reference="Workbook Preload",
                        recorded_by=actor,
                    )
                    created_payments += 1

            # Operational Quarter Records & Idempotent Operational TifPayments
            for ev in row["ops_events"]:
                q_yr = ev["year"]
                q_num = ev["quarter"]
                qrec = TifQuarterRecord.objects.filter(
                    enrollment=enr,
                    year=q_yr,
                    quarter=q_num,
                ).first()

                if ev["kind"] == "PAID":
                    if qrec is None:
                        next_num = enr.quarters.count() + 1
                        qrec = TifQuarterRecord.objects.create(
                            enrollment=enr,
                            quarter_number=next_num,
                            year=q_yr,
                            quarter=q_num,
                            status=TifQuarterRecord.Status.PAID,
                            paid_amount=ev["amount"],
                            paid_date=ev["paid_date"],
                        )
                    else:
                        qrec.status = TifQuarterRecord.Status.PAID
                        qrec.paid_amount = ev["amount"]
                        qrec.paid_date = ev["paid_date"]
                        qrec.save(update_fields=["status", "paid_amount", "paid_date", "updated_at"])

                    exists = TifPayment.objects.filter(
                        enrollment=enr,
                        payment_type=TifPayment.PaymentType.OPERATIONAL,
                        payment_date=ev["paid_date"],
                        amount=ev["amount"],
                        quarter_year=q_yr,
                        quarter_num=q_num,
                    ).exists()
                    if not exists:
                        TifPayment.objects.create(
                            payment_date=ev["paid_date"],
                            medallion_no=med,
                            amount=ev["amount"],
                            payment_type=TifPayment.PaymentType.OPERATIONAL,
                            quarter_year=q_yr,
                            quarter_num=q_num,
                            enrollment=enr,
                            quarter_record=qrec,
                            bank_reference="Workbook Preload",
                            recorded_by=actor,
                        )
                        created_payments += 1
                else:
                    # Blank cell color status — NEVER overwrite already PAID quarter
                    if qrec is not None and qrec.status != TifQuarterRecord.Status.PAID:
                        qrec.status = ev["status"]
                        qrec.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=actor,
            module="tif",
            record_id="tif_workbook_import",
            action="TIF_WORKBOOK_IMPORTED",
            diff_json={
                "total_medallions": counts["total_medallions"],
                "created_enrollments": created_enrollments,
                "updated_enrollments": updated_enrollments,
                "created_payments": created_payments,
                "owner_direct": counts["owner_direct"],
                "removed": counts["removed"],
                "expired": counts["expired"],
            },
        )

    return {
        "dry_run": False,
        "counts": counts,
        "created_enrollments": created_enrollments,
        "updated_enrollments": updated_enrollments,
        "created_payments": created_payments,
    }
