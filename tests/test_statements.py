"""Comprehensive verification suite for Weekly Driver & Medallion Statements (apps/statements/)."""

from __future__ import annotations

import json
import re
import zlib
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core.entity_drawer_services import (
    build_driver_drawer_data,
    build_medallion_drawer_data,
)
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ADMIN_GROUP_NAME
from apps.notifications.models import SmtpSettings
from apps.sms.models import DriverEmailSettings
from apps.statements.email_services import (
    build_statement_email_message,
    run_scheduled_statement_dispatch,
)
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings
from apps.statements.pdf_builder import render_statement_pdf
from apps.statements.services import build_statement_payload, reconcile_statements

EASTERN_TZ = ZoneInfo("America/New_York")


def _extract_pdf_streams_text(pdf_bytes: bytes) -> str:
    """Decode Typst Identity-H CID PDF text streams via each font's ToUnicode CMap."""
    objects: dict[int, tuple[bytes, bytes]] = {}
    for m in re.finditer(rb"(\d+)\s+0\s+obj\b(.*?)endobj", pdf_bytes, re.S):
        obj_num = int(m.group(1))
        body = m.group(2)
        sm = re.search(rb"stream\r?\n(.*?)\r?\n?endstream", body, re.S)
        stream_data = b""
        if sm:
            raw = sm.group(1)
            try:
                stream_data = zlib.decompress(raw)
            except zlib.error:
                stream_data = raw
        objects[obj_num] = (body, stream_data)

    def _parse_cmap(data: bytes) -> dict[int, str]:
        text = data.decode("latin-1", errors="ignore")
        cmap: dict[int, str] = {}
        for blk in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
            for cid_h, uni_h in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                cmap[int(cid_h, 16)] = bytes.fromhex(uni_h).decode("utf-16-be", errors="ignore")
        for blk in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
            for line in blk.splitlines():
                rm = re.match(r"\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", line)
                if rm:
                    s, e, dst = int(rm.group(1), 16), int(rm.group(2), 16), int(rm.group(3), 16)
                    for idx, cid in enumerate(range(s, e + 1)):
                        cmap[cid] = chr(dst + idx)
        return cmap

    # Map each page's content stream object -> that page's own /Resources /Font -> ToUnicode CMap
    content_cmaps: dict[int, dict[str, dict[int, str]]] = {}
    fallback_cmaps: dict[str, dict[int, str]] = {}
    for _obj_num, (hdr, _) in objects.items():
        if not re.search(rb"/Type\s*/Page\b", hdr):
            continue
        cm = re.search(rb"/Contents\s*(?:\[\s*)?(\d+)\s+0\s+R", hdr)
        fm = re.search(rb"/Font\s*<<([^>]*)>>", hdr, re.S)
        if not fm:
            rm = re.search(rb"/Resources\s+(\d+)\s+0\s+R", hdr)
            if rm:
                rhdr, _ = objects.get(int(rm.group(1)), (b"", b""))
                fm = re.search(rb"/Font\s*<<([^>]*)>>", rhdr, re.S)
        page_fmap: dict[str, dict[int, str]] = {}
        if fm:
            for fname_b, fobj_b in re.findall(rb"/(f\d+)\s+(\d+)\s+0\s+R", fm.group(1)):
                fhdr, _ = objects.get(int(fobj_b), (b"", b""))
                tu = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", fhdr)
                if tu:
                    _, cmap_bytes = objects.get(int(tu.group(1)), (b"", b""))
                    parsed = _parse_cmap(cmap_bytes)
                    page_fmap[fname_b.decode("ascii")] = parsed
                    fallback_cmaps[fname_b.decode("ascii")] = parsed
        if cm:
            content_cmaps[int(cm.group(1))] = page_fmap

    def _unescape_pdf_str(raw: bytes) -> bytes:
        out = bytearray()
        i = 0
        n = len(raw)
        while i < n:
            b = raw[i]
            if b == 0x5C and i + 1 < n:
                nxt = raw[i + 1]
                if 0x30 <= nxt <= 0x37:
                    j = i + 1
                    while j < min(i + 4, n) and 0x30 <= raw[j] <= 0x37:
                        j += 1
                    out.append(int(raw[i + 1 : j], 8) & 0xFF)
                    i = j
                else:
                    esc = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
                    out.append(esc.get(nxt, nxt))
                    i += 2
            else:
                out.append(b)
                i += 1
        return bytes(out)

    parts: list[str] = []
    for obj_num, (_hdr, sdata) in objects.items():
        if not sdata or b"BT" not in sdata:
            continue
        page_cmaps = content_cmaps.get(obj_num, fallback_cmaps)
        cur_font = None
        for tok in re.finditer(rb"/(f\d+)\s+[\d.]+\s+Tf|\[(.*?)\]\s*TJ|\(((?:\\.|[^\\)])*)\)\s*Tj", sdata, re.S):
            if tok.group(1):
                cur_font = tok.group(1).decode("ascii")
            else:
                cmap = page_cmaps.get(cur_font or "", {})
                raw_chunks = (
                    [m.group(1) for m in re.finditer(rb"\(((?:\\.|[^\\)])*)\)", tok.group(2))]
                    if tok.group(2) is not None
                    else [tok.group(3)]
                )
                line_chars: list[str] = []
                for chunk in raw_chunks:
                    u = _unescape_pdf_str(chunk)
                    for k in range(0, len(u) - 1, 2):
                        cid = (u[k] << 8) | u[k + 1]
                        line_chars.append(cmap.get(cid, ""))
                if line_chars:
                    parts.append("".join(line_chars))
    return "\n".join(parts)


def _extract_pdf_max_bottom_pt(pdf_bytes: bytes, page_height_pt: float = 792.0) -> float:
    """
    Parse Typst PDF content stream CTM (`cm`) and font size (`Tf`) matrices in pure Python
    to return the maximum bottom Y coordinate (in top-down points from top of 792pt Letter page)
    across all rendered text blocks on every page. Proves zero footer clipping past 792.0 pt.
    """
    max_bottom = 0.0
    for m in re.finditer(rb"(\d+)\s+0\s+obj\b(.*?)endobj", pdf_bytes, re.S):
        body = m.group(2)
        sm = re.search(rb"stream\r?\n(.*?)\r?\n?endstream", body, re.S)
        if not sm:
            continue
        raw = sm.group(1)
        try:
            sdata = zlib.decompress(raw)
        except zlib.error:
            sdata = raw
        if b"BT" not in sdata:
            continue
        # Typst emits `q 1 0 0 -1 <x> <y_pdf> cm ... BT ... /fN <size> Tf ... TJ ET Q`
        # Track state stack for `q`/`Q` and `cm` transforms
        ctm_stack: list[tuple[float, float]] = [(0.0, 0.0)]
        cur_ty = 0.0
        cur_scale_y = 1.0
        cur_font_size = 8.0
        for tok in re.finditer(
            rb"\bq\b|\bQ\b|(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+cm|/f\d+\s+([\d.]+)\s+Tf|\bT[Jj]\b",
            sdata,
        ):
            val = tok.group(0)
            if val == b"q":
                ctm_stack.append((cur_ty, cur_scale_y))
            elif val == b"Q":
                if len(ctm_stack) > 1:
                    cur_ty, cur_scale_y = ctm_stack.pop()
            elif tok.group(6) is not None:
                d_val = float(tok.group(4))
                f_val = float(tok.group(6))
                cur_ty = cur_ty + cur_scale_y * f_val
                cur_scale_y = cur_scale_y * d_val
            elif tok.group(7) is not None:
                cur_font_size = float(tok.group(7))
            elif val in (b"TJ", b"Tj"):
                # cur_ty is the PDF baseline Y (measured from bottom of page);
                # top-down baseline = page_height_pt - cur_ty; add 0.25 * font_size for descenders.
                bottom_from_top = (page_height_pt - cur_ty) + (0.25 * cur_font_size)
                if bottom_from_top > max_bottom:
                    max_bottom = bottom_from_top
    return max_bottom


def _clear_statement_mirror_tables(sync_writer_conn):
    with sync_writer_conn.cursor() as cur:
        for tbl in (
            "pos_receipt_tickets",
            "pos_receipt_ezpass",
            "pos_receipt_trips",
            "pos_receipt_trip_summary",
            "pos_receipt_cc_trans",
            "pos_receipt_driver_payments",
            "pos_receipt_loans",
            "pos_receipt_balances",
            "pos_receipt_details",
            "pos_receipts",
            "pos_exptypes",
        ):
            cur.execute(f"DELETE FROM pos_mirror.{tbl};")
        cur.execute(
            "DELETE FROM pos_mirror.pos_savings_transactions "
            "WHERE driver_id IN (9001, 9002, 9010, 9011, 9012, 9013) "
            "OR hack_license IN ('5511001', '5522991', '5131057 E', '0489154', '489154', '5532456', '5557219');"
        )
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_id IN (9001, 9002, 9010, 9011, 9012, 9013);")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (7701, 7702, 7744);")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (9001, 9002, 9010, 9011, 9012, 9013);")
    sync_writer_conn.commit()


@pytest.fixture(autouse=True)
def _cleanup_statement_pos_mirror(sync_writer_conn):
    """Ensure synthetic pos_mirror rows created by statement tests never leak to other test modules."""
    yield
    _clear_statement_mirror_tables(sync_writer_conn)


def _seed_exptypes(sync_writer_conn):
    rows = [
        (1, "MEDALLION LEASE", 1, 1, False, 7, 1),
        (5, "E-ZPASS TOLLS", 5, 5, False, 5, None),
        (9, "MTA STATE SURCHARGE", 9, 9, False, 2, None),
        (67, "VIOLATION TICKETS", 67, 67, False, 5, None),
        (86, "TAXI IMPROVEMENT FUND", 86, 86, False, 2, None),
        (100, "VEHICLE INSTALLMENT LOAN", 100, 100, False, 8, None),
        (1092, "NYS CONGESTION SURCHARGE", 19, 19, False, 2, None),
        (1093, "CREDIT CARD EARNINGS", 10, 10, False, 1, None),
        (1098, "CONGESTION RELIEF ZONE", 21, 21, False, 2, None),
        (1099, "NYC TLC TAXES & SURCHARGES", 20, 20, False, 2, None),
        (1101, "SAVINGS ACCOUNT REIMBURSEMENT", 30, 30, False, 10, None),
        (1102, "AIRPORT ACCESS FEE", 22, 22, False, 2, None),
    ]
    with sync_writer_conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_exptypes (
                expense_type_id, expense_type, ord, pay_order, is_deleted, receipt, ord_med_lease, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (expense_type_id) DO NOTHING;
            """,
            rows,
        )
    sync_writer_conn.commit()


def _seed_statement_404368(sync_writer_conn, *, mismatch_cents: Decimal = Decimal("0.00")):
    """
    Exact Statement #404368 fixture:
    - 61 regular CC trips totaling $1,707.49
    - 1 DRPROFLIC='0' Curb credit (cctype_id=10, trip_num='855394511') = $39.76
    - Total CC Earnings (EXPTYPE=1093 CREDIT) = $1,747.25
    - Taxes = $348.50 (MTA + TIF + Congestion + CBDT + Airport)
    - Matched E-ZPass toll = $7.46 + UNASSIGNED toll (driver_id=0) = $16.79 => $24.25
    - Medallion Lease = $850.00
    - Total Charges = $1,222.75
    - Net Payout (ACH) = -$524.50 (`payment = -524.50`, `balance = 0.00`)
    """
    _clear_statement_mirror_tables(sync_writer_conn)
    _seed_exptypes(sync_writer_conn)

    receipt_dt = datetime(2026, 12, 22, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    receipt_day = date(2026, 12, 22)
    ach_dt = datetime(2026, 12, 23, 9, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    tlc_exp = datetime(2027, 3, 31, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    dmv_exp = datetime(2028, 6, 15, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id, owner_name,
                tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            ) VALUES (
                7701, '5K21', 'Y205K21', '4T1B11HK5JU123456', '2024', 'TOYOTA', 'RAV4',
                FALSE, '0081234567', 0, 'ACTIVE', 100, 'QML FLEET CORP',
                '2027-03-31', '2027-02-15', '2027-04-30', NOW()
            )
            ON CONFLICT (taxi_id) DO UPDATE SET medallion_no = EXCLUDED.medallion_no;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, email, hack_license,
                tlc_exp, dmv_exp, status_id, balance, medallion_no, lease_type_txt, synced_at
            ) VALUES (
                9001, 'Marcus', 'Thorne', 'marcus.thorne@example.com', '5511001',
                %s, %s, 0, 0.00, '5K21', 'LT', NOW()
            )
            ON CONFLICT (driver_id) DO UPDATE SET
                first_name = EXCLUDED.first_name,
                last_name = EXCLUDED.last_name,
                email = EXCLUDED.email,
                hack_license = EXCLUDED.hack_license,
                medallion_no = EXCLUDED.medallion_no;
            """,
            (tlc_exp, dmv_exp),
        )

        # Receipt #404368
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id, batch,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404368, %s, %s, 9001, 7701, 'B404368',
                0.00, %s, 0.00, FALSE, FALSE, NOW()
            );
            """,
            (receipt_dt, receipt_day, Decimal("-524.50") + mismatch_cents),
        )

        # ACH Receipt Detail
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_details (
                receipt_payment_id, receipt_id, payment_type_id, payment_type_name,
                amount, dc_batch, ach_batch_date, ach_status, driver_id, memo, synced_at
            ) VALUES (
                88001, 404368, 3, 'ACH Direct Deposit', -524.50, 'ACH-20261222', %s, 'POSTED', 9001, '', NOW()
            );
            """,
            (ach_dt,),
        )

        # Activity DRIVERPAYMENT rows + 1 Clearing row (must NOT double-count!)
        dp_rows = [
            (500001, 404368, 9001, receipt_dt, 1093, Decimal("1747.25"), Decimal("0.00"), Decimal("0.00"), "CC Batch"),
            (500002, 404368, 9001, receipt_dt, 1099, Decimal("0.00"), Decimal("348.50"), Decimal("0.00"), "Taxes"),
            (500003, 404368, 9001, receipt_dt, 5, Decimal("0.00"), Decimal("24.25"), Decimal("0.00"), "E-ZPass"),
            (500004, 404368, 9001, receipt_dt, 1, Decimal("0.00"), Decimal("850.00"), Decimal("0.00"), "Weekly Lease"),
            # Clearing row: credit=0, debit=0, payment=-524.50, note=''
            (500005, 404368, 9001, receipt_dt, 1093, Decimal("0.00"), Decimal("0.00"), Decimal("-524.50"), ""),
        ]
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            dp_rows,
        )

        # 61 regular trips totaling $1,707.49 (60 * $28.00 = $1,680.00 + 1 * $27.49 = $1,707.49)
        cc_rows = []
        for idx in range(61):
            amt = Decimal("27.49") if idx == 60 else Decimal("28.00")
            tr_dt = receipt_dt - timedelta(hours=62 - idx)
            tnum_str = "0" if idx == 60 else str(800001 + idx)
            cc_rows.append(
                (
                    600001 + idx,
                    500001,
                    404368,
                    tr_dt,
                    f"4111****{1000 + idx}",
                    "5K21",
                    "Curb Adj" if idx == 60 else "Regular CC Trip",
                    amt,
                    amt,
                    Decimal("0.00"),
                    9001,
                    7701,
                    10 if idx == 60 else 1,
                    "5511001",
                    tnum_str,
                    "CUR000" if idx == 60 else "OK1234",
                    idx == 60,
                    "Curb" if idx == 60 else "",
                    Decimal("0.00"),
                    Decimal("0.00"),
                )
            )
        # 1 Curb credit with DRPROFLIC='0' and cctype_id=10, trip_num='855394511', $39.76
        curb_drop_dt = receipt_dt - timedelta(days=2)
        cc_rows.append(
            (
                600999,
                500001,
                404368,
                curb_drop_dt,
                "XCURB99",
                "5K21",
                "Curb Promo / Adjustment Credit",
                Decimal("39.76"),
                Decimal("39.76"),
                Decimal("0.00"),
                0,  # driver_id=0 -> falls back to sole shift hack 5511001
                7701,
                10,
                "0",  # DRPROFLIC='0' MUST NOT be filtered out and MUST merge onto trip 855394511!
                "855394511",
                "CURBADJ",
                True,
                "Curb",
                Decimal("0.00"),
                Decimal("0.00"),
            )
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_cc_trans (
                cc_dr_tran_id, dr_payment_id, receipt_id, tr_date, cr_number, cab_num, note,
                amount, dr_paid_amount, tolls, driver_id, taxi_id, cctype_id, dr_prof_lic,
                trip_num, app_code, ehail, ehail_name, tax, comm, synced_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, NOW()
            );
            """,
            cc_rows,
        )

        # Per-trip PosReceiptTrip rows matching #404368 exactly:
        # 60 Meter CC (800001..800060) + 1 Curb CC (855394511) + 1 unsettled CC (Pend) (899999) + 13 Cash trips = 75 trips
        # Fees sum exactly to MTA $37.00, IMP $75.00, Cong $182.50, CRZ $54.00, Air $0.00 -> Total Fees $348.50; Cash = $307.40
        trip_detail_seed = []
        for idx in range(60):
            drop_dt = receipt_dt - timedelta(hours=62 - idx)
            trip_detail_seed.append(
                (
                    7000001 + idx,
                    404368,
                    500002,
                    9001,
                    "5511001",
                    800001 + idx,
                    1,
                    drop_dt,
                    Decimal("24.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.50"),   # 60 * 0.50 = 30.00
                    Decimal("1.00"),   # 60 * 1.00 = 60.00
                    Decimal("2.50"),   # 60 * 2.50 = 150.00
                    Decimal("0.75") if idx < 50 else Decimal("0.00"),  # 50 * 0.75 = 37.50
                    Decimal("0.00"),
                    Decimal("28.00"),
                )
            )
        # Matching TRIPDATA row for DRPROFLIC='0' Curb trip 855394511 (must merge cleanly via Guardrail #1!)
        trip_detail_seed.append(
            (
                7000090,
                404368,
                500002,
                9001,
                "5511001",
                855394511,
                1,
                curb_drop_dt,
                Decimal("35.00"),
                Decimal("0.00"),
                Decimal("0.00"),
                Decimal("0.50"),
                Decimal("1.00"),
                Decimal("2.50"),
                Decimal("0.75"),
                Decimal("0.00"),
                Decimal("39.76"),
            )
        )
        # 1 unsettled CC (Pend) trip (trip_type=1, no matching cc_trans row -> displays 'CC (Pend)' & '—' in CC Amt)
        trip_detail_seed.append(
            (
                7000091,
                404368,
                500002,
                9001,
                "5511001",
                899999,
                1,
                receipt_dt - timedelta(minutes=30),
                Decimal("20.00"),
                Decimal("0.00"),
                Decimal("0.00"),
                Decimal("0.50"),
                Decimal("1.00"),
                Decimal("2.50"),
                Decimal("0.75"),
                Decimal("0.00"),
                Decimal("24.75"),
            )
        )
        # 13 Cash trips (trip_type=0) summing to $307.40; remaining fees: MTA $6.00, IMP $13.00, Cong $27.50, CRZ $15.00
        for c_idx in range(13):
            # Exact sum = 307.40: 12 * 23.00 = 276.00 + 31.40 = 307.40
            cash_amt = Decimal("31.40") if c_idx == 12 else Decimal("23.00")
            mta_c = Decimal("0.50") if c_idx < 12 else Decimal("0.00")      # 12 * 0.50 = 6.00 (total MTA = 37.00)
            imp_c = Decimal("1.00")                                          # 13 * 1.00 = 13.00 (total IMP = 75.00)
            cong_c = Decimal("2.50") if c_idx < 11 else Decimal("0.00")      # 11 * 2.50 = 27.50 (total Cong = 182.50)
            crz_c = Decimal("1.50") if c_idx < 10 else Decimal("0.00")       # 10 * 1.50 = 15.00 (total CRZ = 54.00)
            trip_detail_seed.append(
                (
                    7000100 + c_idx,
                    404368,
                    500002,
                    9001,
                    "5511001",
                    900100 + c_idx,
                    0,
                    receipt_dt - timedelta(hours=75 - c_idx),
                    cash_amt,
                    Decimal("0.00"),
                    Decimal("0.00"),
                    mta_c,
                    imp_c,
                    cong_c,
                    crz_c,
                    Decimal("0.00"),
                    cash_amt,
                )
            )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_trips (
                triplog_id, receipt_id, dr_payment_id, driver_id, driver_lic,
                trip_num, trip_type, drop_time, fare, tips, tolls,
                mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                amount, synced_at
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, NOW()
            );
            """,
            trip_detail_seed,
        )

        # Trip summary with exact taxes summing to $348.50 + Cash $307.40
        pick_start = datetime(2026, 12, 15, 6, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
        drop_end = datetime(2026, 12, 21, 23, 30, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_trip_summary (
                summary_key, receipt_id, dr_payment_id, driver_id, driver_lic,
                total_trip_count, cash_trip_count, cash_total,
                mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                min_pick_time, max_drop_time, synced_at
            ) VALUES (
                'sum_404368_9001', 404368, 500001, 9001, '5511001',
                75, 13, 307.40,
                37.00, 75.00, 182.50, 54.00, 0.00,
                %s, %s, NOW()
            );
            """,
            (pick_start, drop_end),
        )

        # E-ZPass: matched $7.46 + UNASSIGNED (driver_id=0) $16.79 = $24.25
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_ezpass (
                ezpass_tran_id, dr_payment_id, receipt_id, tran_date, tag,
                exit_lane, exit_plaza, toll, driver_id, taxi_id, driver_lic, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (700001, 500003, 404368, receipt_dt - timedelta(days=3), "0081234567", "04", "RFK Triborough", Decimal("7.46"), 9001, 7701, "5511001"),
                (700002, 500003, 404368, receipt_dt - timedelta(days=2), "0081234567", "09", "Queens Midtown Tunnel", Decimal("16.79"), 0, 7701, ""),
            ],
        )
    sync_writer_conn.commit()


def _create_staff_user(username: str, *, email: str = "", is_admin: bool = False, modules: dict[str, str] | None = None) -> User:
    user = User.objects.create_user(
        username=username,
        email=email or f"{username}@qmltaxi.com",
        password="TestPassword123!",
        user_type=User.UserType.STAFF,
        is_active=True,
    )
    if is_admin:
        grp, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        user.groups.add(grp)
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.create(user=user, module_key=mod_key, access_level=level)
    return user


def _configure_email_settings():
    fake_sa = json.dumps(
        {
            "type": "service_account",
            "client_email": "fleet2-mailer@qml.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
        }
    )
    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.from_name = "Fleet 2.0 Alerts"
    smtp.set_service_account_json(fake_sa)
    smtp.save()

    drv_cfg = DriverEmailSettings.get_solo()
    drv_cfg.is_enabled = True
    drv_cfg.from_email = "drive@qmltaxi.com"
    drv_cfg.from_display_name = "Queens Medallion Leasing"
    drv_cfg.save()


@pytest.mark.django_db
def test_statement_404368_exact_reconciliation_curb_credit_and_pdf(sync_writer_conn):
    """Exact Statement #404368 fixture: 62 unified CC trips (incl. DRPROFLIC=0 Curb trip 855394511), Trip & Fee Breakdown, valid Typst PDF."""
    _seed_statement_404368(sync_writer_conn)

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["skipped"] is False
    assert res["matched"] == 1
    assert res["held"] == 0

    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")
    assert rec.cc_trips_total == Decimal("1747.25")
    assert rec.curb_credits_total == Decimal("0.00")
    assert rec.cc_earnings_total == Decimal("1747.25")
    assert rec.total_charges == Decimal("1222.75")
    assert rec.payment_amount == Decimal("-524.50")
    assert rec.ending_balance == Decimal("0.00")

    payload = build_statement_payload(404368, driver_id=9001, role="PRIMARY")
    assert payload is not None
    assert payload["bridge"]["cc_trips_count"] == 62
    assert payload["bridge"]["cc_trips_total"] == "1747.25"
    assert payload["bridge"]["cc_adjs_total"] == "0.00"
    assert payload["bridge"]["cc_earnings_total"] == "1747.25"
    assert len(payload["cc_trips"]) == 62
    curb_row = next((t for t in payload["cc_trips"] if t["trip_num"] == "855394511"), None)
    assert curb_row is not None
    assert curb_row["source"] == "Curb"
    assert curb_row["amount"] == "39.76"
    assert payload["hero"]["label"] == "Paid to You (ACH)"
    assert payload["hero"]["amount_display"] == "+$524.50"
    assert "driver_tlc_exp" not in payload["compliance"]
    assert "driver_dmv_exp" not in payload["compliance"]
    assert payload["compliance"]["med_tlc_insp"] == "Mar 31, 2027"
    assert "12:00:00" not in json.dumps(payload)

    # Unified Trip & Statutory Fee Breakdown totals
    totals = payload["trip_fee_totals"]
    assert totals["cc_amt_display"] == "$1,747.25"
    assert totals["cash_display"] == "$307.40"
    assert totals["mta_display"] == "$37.00"
    assert totals["imp_display"] == "$75.00"
    assert totals["cong_display"] == "$182.50"
    assert totals["crz_display"] == "$54.00"
    assert totals["air_display"] == "$0.00"
    assert totals["total_fees_display"] == "$348.50"

    # Per-Trip 11-column Detail Table totals MUST match Summary & Bridge to $0.00!
    dtot = payload["trip_detail_totals"]
    assert dtot["cc_amt_display"] == "$1,747.25"
    assert dtot["cash_display"] == "$307.40"
    assert dtot["mta_display"] == "$37.00"
    assert dtot["imp_display"] == "$75.00"
    assert dtot["cong_display"] == "$182.50"
    assert dtot["crz_display"] == "$54.00"
    assert dtot["air_display"] == "$0.00"
    assert dtot["fees_display"] == "$348.50"
    # DRPROFLIC='0' Curb trip 855394511 merged cleanly onto its single PosReceiptTrip row (Guardrail #1)
    rows_855 = [r for r in payload["trip_detail_rows"] if r["trip_num"] == "855394511"]
    assert len(rows_855) == 1
    assert rows_855[0]["type"] == "Curb"
    assert rows_855[0]["cc_amt_display"] == "$39.76"
    assert rows_855[0]["fees_display"] == "$4.75"
    # Unsettled CC (Pend) row shows CC (Pend) and '—' in CC Amt (Guardrail #3)
    pend_rows = [r for r in payload["trip_detail_rows"] if r["trip_num"] == "899999"]
    assert len(pend_rows) == 1
    assert pend_rows[0]["type"] == "CC (Pend)"
    assert pend_rows[0]["cc_amt_display"] == "—"
    assert payload["trip_detail_has_pending_cc"] is True
    # Sorted chronologically ascending by drop_time (first row is earliest cash trip 900100)
    assert payload["trip_detail_rows"][0]["trip_num"] == "900100"

    pdf_bytes = render_statement_pdf(payload, role="PRIMARY")
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 5000
    assert _extract_pdf_max_bottom_pt(pdf_bytes) <= 785.0
    pdf_text = _extract_pdf_streams_text(pdf_bytes)
    assert "Curb Credits & Adjustments" not in pdf_text
    assert "DRIVER TLC EXP" not in pdf_text
    assert "DRIVER DMV EXP" not in pdf_text
    assert "--$" not in pdf_text
    assert "-$0.00" not in pdf_text
    for expected in (
        "TLC INSPECTION",
        "MILE RUN DUE",
        "NY STATE INSP",
        "TRIP & FEE DETAIL",
        "CC (Pend)",
        "855394511",
        "$1,747.25",
        "$307.40",
        "$37.00",
        "$75.00",
        "$182.50",
        "$54.00",
        "$348.50",
        "(718) 784-9292",
        "(917) 310-0331",
    ):
        assert expected in pdf_text, f"Expected token missing from #404368 PDF: {expected}"


@pytest.mark.django_db
def test_previous_balance_carries_across_cab_swap_by_driver_id_only(sync_writer_conn):
    """
    Previous Balance partitions by DRIVERID ONLY across all history (even across different TAXIIDs,
    matching #403934 -> #291445, #403937 -> #162059, #403964 -> #403398) and displays the prior
    medallion reference on the Settlement Bridge. Another driver's receipt on the same taxi is ignored.
    """
    _seed_statement_404368(sync_writer_conn)
    prior_cab_swap_dt = datetime(2023, 8, 15, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    other_driver_same_cab_dt = datetime(2026, 12, 18, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        # Prior medallion 9J51 (taxi_id=7702)
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id, owner_name, synced_at
            ) VALUES (
                7702, '9J51', 'Y209J51', '4T1B11HK5JU999999', '2022', 'TOYOTA', 'CAMRY',
                FALSE, '0089999999', 0, 'ACTIVE', 100, 'QML FLEET CORP', NOW()
            );
            """
        )
        # Different driver (9002) on SAME medallion (taxi_id=7701) -> MUST be ignored for driver 9001!
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404100, %s, '2026-12-18', 9002, 7701,
                -999.00, 0.00, 0.00, FALSE, TRUE, NOW()
            );
            """,
            (other_driver_same_cab_dt,),
        )
        # Same driver (9001) on DIFFERENT prior medallion 9J51 (taxi_id=7702): 2023 receipt #291445, balance = -$100.00
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                291445, %s, '2023-08-15', 9001, 7702,
                -100.00, 0.00, 0.00, FALSE, TRUE, NOW()
            );
            """,
            (prior_cab_swap_dt,),
        )
        # Adjust #404368 payment from -524.50 to -424.50: prev_owed(+100) + activity(-524.50) == payment(-424.50) + end_owed(0)
        cur.execute(
            "UPDATE pos_mirror.pos_receipts SET payment = -424.50 WHERE receipt_id = 404368;"
        )
    sync_writer_conn.commit()

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["processed"] == 1  # Boundary-only rows must NOT create StatementRecord rows
    assert not StatementRecord.objects.filter(receipt_id__in=[291445, 404100]).exists()

    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.previous_balance == Decimal("-100.00")
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")

    payload = build_statement_payload(404368, driver_id=9001, role="PRIMARY")
    assert payload is not None
    assert payload["bridge"]["previous_balance_ref"] == "Carried from Statement #291445 (Medallion 9J51 · Aug 15, 2023)"


@pytest.mark.django_db
def test_statement_403661_multidriver_manager_unknown_toll_ticket_fee_dispatch_and_layout(client, sync_writer_conn):
    """
    Exact Statement #403661 (1B44) multi-driver regression:
    - Non-driving Primary Manager Magatt Diop (hack '5131057 E') omitted from Trip & Shift Drivers tables
    - 3 Secondary shift drivers attributed strictly by normalized hack license (incl. leading-zero '0489154' vs '489154'):
      * Ousmane Savane (489154): CC $500.89 - Taxes $102.50 - Ticket ($50.00 + $1.24 fee = $51.24) = $347.15
      * Sada Diagne (5532456):   CC $2,027.38 - Taxes $357.18 = $1,670.20
      * Massogui Samb (5557219): CC $4,707.29 (incl. Curb Tip sharing trip_num) - Taxes $810.11 = $3,897.18
    - UNKNOWN $14.79 toll (exit_lane='PANYNJ', exit_plaza='LT', driver_lic='') -> amber UNKNOWN on Primary, excluded from all Secondaries
    - Primary Bridge sums strictly to -$2,442.09 (Tickets = -$51.24), ACH Payout = +$4,793.47, MATCHED (diff == $0.00)
    - 3:00 PM ET auto-dispatch sends 4 emails (1 Primary + 3 Secondary)
    - Driver 360° Drawer shows #403661 as SECONDARY for Ousmane Savane within <= 8 SQL queries
    - All compiled Primary & Secondary PDFs keep footer bottom <= 785.0 pt (zero clipping past 792.0 pt)
    """
    _clear_statement_mirror_tables(sync_writer_conn)
    _seed_exptypes(sync_writer_conn)
    _configure_email_settings()

    receipt_dt = datetime(2026, 12, 15, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    ach_dt = datetime(2026, 12, 16, 9, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    pick_start = datetime(2026, 12, 8, 6, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    drop_end = datetime(2026, 12, 14, 23, 45, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id, owner_name, synced_at
            ) VALUES (
                7744, '1B44', 'Y201B44', '4T1B11HK5JU111B44', '2024', 'TOYOTA', 'SIENNA',
                TRUE, '0081111444', 0, 'ACTIVE', 100, 'QML FLEET CORP', NOW()
            );
            """
        )
        # Manager Magatt Diop (non-driving Primary) + 3 Secondary shift drivers
        # Note Ousmane Savane has leading-zero hack '0489154' in pos_drivers vs '489154' in child tables!
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, cell_phone, email, hack_license,
                status_id, balance, medallion_no, lease_type_txt, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 0.00, '1B44', 'MANAGER', NOW());
            """,
            [
                (9010, "Magatt", "Diop", "9175550100", "magatt.diop@example.com", "5131057 E", 0),
                (9011, "Ousmane", "Savane", "9175550101", "ousmane.savane@example.com", "0489154", 1),
                (9012, "Sada", "Diagne", "9175550102", "sada.diagne@example.com", "5532456", 1),
                (9013, "Massogui", "Samb", "9175550103", "massogui.samb@example.com", "5557219", 1),
            ],
        )
        # Receipt #403661: CC = $7,235.56, Total Charges = $2,442.09, ACH Payout = -$4,793.47, Balance = $0.00
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id, batch,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                403661, %s, '2026-12-15', 9010, 7744, 'B403661',
                0.00, -4793.47, 0.00, FALSE, FALSE, NOW()
            );
            """,
            (receipt_dt,),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_details (
                receipt_payment_id, receipt_id, payment_type_id, payment_type_name,
                amount, dc_batch, ach_batch_date, ach_status, driver_id, memo, synced_at
            ) VALUES (
                88661, 403661, 3, 'ACH Direct Deposit', -4793.47, 'ACH-403661', %s, 'POSTED', 9010, '', NOW()
            );
            """,
            (ach_dt,),
        )
        # DRIVERPAYMENT activity rows:
        # CC = 7235.56; Taxes = 1269.79; Lease = 994.00; E-ZPass = 14.79; Tickets = 51.24 (50.00 + 1.24 fee); Loan = 112.27
        # Total Charges = 1269.79 + 994.00 + 14.79 + 51.24 + 112.27 = 2442.09
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (530001, 403661, 9010, receipt_dt, 1093, Decimal("7235.56"), Decimal("0.00"), Decimal("0.00"), "CC Batch"),
                (530002, 403661, 9010, receipt_dt, 9, Decimal("0.00"), Decimal("133.50"), Decimal("0.00"), "MTA"),
                (530003, 403661, 9010, receipt_dt, 86, Decimal("0.00"), Decimal("267.00"), Decimal("0.00"), "IMP"),
                (530004, 403661, 9010, receipt_dt, 1092, Decimal("0.00"), Decimal("665.29"), Decimal("0.00"), "Congestion"),
                (530005, 403661, 9010, receipt_dt, 1098, Decimal("0.00"), Decimal("189.00"), Decimal("0.00"), "CRZ"),
                (530006, 403661, 9010, receipt_dt, 1102, Decimal("0.00"), Decimal("15.00"), Decimal("0.00"), "Airport"),
                (530007, 403661, 9010, receipt_dt, 1, Decimal("0.00"), Decimal("994.00"), Decimal("0.00"), "Weekly Lease"),
                (530008, 403661, 9010, receipt_dt, 5, Decimal("0.00"), Decimal("14.79"), Decimal("0.00"), "E-ZPass"),
                (530009, 403661, 9010, receipt_dt, 67, Decimal("0.00"), Decimal("51.24"), Decimal("0.00"), "Ticket + Fee"),
                (530010, 403661, 9010, receipt_dt, 100, Decimal("0.00"), Decimal("112.27"), Decimal("0.00"), "Weekly Loan"),
            ],
        )
        # CC Transactions — ALL carry billing-account driver_id=9010 (Magatt Diop) while dr_prof_lic carries the actual shift driver!
        # Massogui Samb has Curb fare + separate CURB TIPS sharing trip_num '903001' (merging into Curb+Tip)
        # PLUS an unmatched TRIPNUM='0' Curb row ($20.00) so total = $4,707.29.
        cc_rows = [
            (630001, 530001, 403661, receipt_dt - timedelta(days=4), "4111****1001", "1B44", "Meter Trip", Decimal("500.89"), Decimal("500.89"), Decimal("0.00"), 9010, 7744, 1, "489154", "901001", "OK", False, "", Decimal("0.00"), Decimal("0.00")),
            (630002, 530001, 403661, receipt_dt - timedelta(days=3), "4111****1002", "1B44", "Meter Trip", Decimal("2027.38"), Decimal("2027.38"), Decimal("0.00"), 9010, 7744, 1, "5532456", "902001", "OK", False, "", Decimal("0.00"), Decimal("0.00")),
            (630003, 530001, 403661, receipt_dt - timedelta(days=2), "XCURB001", "1B44", "Curb Fare", Decimal("4680.00"), Decimal("4680.00"), Decimal("0.00"), 9010, 7744, 10, "5557219", "903001", "CUR000", True, "Curb", Decimal("0.00"), Decimal("0.00")),
            (630004, 530001, 403661, receipt_dt - timedelta(days=2) + timedelta(minutes=1), "XCURB001", "1B44", "CURB TIPS", Decimal("7.29"), Decimal("7.29"), Decimal("0.00"), 9010, 7744, 10, "5557219", "903001", "CUR000", True, "Curb", Decimal("0.00"), Decimal("0.00")),
            (630005, 530001, 403661, receipt_dt - timedelta(days=1), "XCURB002", "1B44", "Curb Prior Adj", Decimal("20.00"), Decimal("20.00"), Decimal("0.00"), 9010, 7744, 10, "5557219", "0", "CUR000", True, "Curb", Decimal("0.00"), Decimal("0.00")),
        ]
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_cc_trans (
                cc_dr_tran_id, dr_payment_id, receipt_id, tr_date, cr_number, cab_num, note,
                amount, dr_paid_amount, tolls, driver_id, taxi_id, cctype_id, dr_prof_lic,
                trip_num, app_code, ehail, ehail_name, tax, comm, synced_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, NOW()
            );
            """,
            cc_rows,
        )
        # Per-trip PosReceiptTrip rows matching all 3 drivers' Cash & Statutory Fees to $0.00
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_trips (
                triplog_id, receipt_id, dr_payment_id, driver_id, driver_lic,
                trip_num, trip_type, drop_time, fare, tips, tolls,
                mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                amount, synced_at
            ) VALUES (
                %s, 403661, %s, 9010, %s,
                %s, %s, %s, %s, 0.00, 0.00,
                %s, %s, %s, %s, %s,
                %s, NOW()
            );
            """,
            [
                # Ousmane Savane (489154): 1 Cash ($40.61) + 1 CC (901001) -> fees $102.50
                (7300001, 530002, "489154", 901000, 0, receipt_dt - timedelta(days=5), Decimal("40.61"), Decimal("1.00"), Decimal("2.00"), Decimal("4.50"), Decimal("0.00"), Decimal("0.00"), Decimal("40.61")),
                (7300002, 530002, "489154", 901001, 1, receipt_dt - timedelta(days=4), Decimal("400.00"), Decimal("10.00"), Decimal("20.00"), Decimal("50.00"), Decimal("15.00"), Decimal("0.00"), Decimal("500.89")),
                # Sada Diagne (5532456): 1 Cash ($85.00) + 1 CC (902001) -> fees $357.18
                (7300003, 530003, "5532456", 902000, 0, receipt_dt - timedelta(days=4), Decimal("85.00"), Decimal("7.50"), Decimal("15.00"), Decimal("34.68"), Decimal("5.00"), Decimal("0.00"), Decimal("85.00")),
                (7300004, 530003, "5532456", 902001, 1, receipt_dt - timedelta(days=3), Decimal("1700.00"), Decimal("30.00"), Decimal("60.00"), Decimal("150.00"), Decimal("50.00"), Decimal("5.00"), Decimal("2027.38")),
                # Massogui Samb (5557219): 1 Cash ($115.00) + 1 Curb+Tip CC (903001) -> fees $810.11
                (7300005, 530004, "5557219", 903000, 0, receipt_dt - timedelta(days=3), Decimal("115.00"), Decimal("15.00"), Decimal("30.00"), Decimal("76.11"), Decimal("19.00"), Decimal("0.00"), Decimal("115.00")),
                (7300006, 530004, "5557219", 903001, 1, receipt_dt - timedelta(days=2), Decimal("4000.00"), Decimal("70.00"), Decimal("140.00"), Decimal("350.00"), Decimal("100.00"), Decimal("10.00"), Decimal("4680.00")),
            ],
        )
        # Trip Summaries (all carry billing-account driver_id=9010, shift driver in driver_lic!)
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_trip_summary (
                summary_key, receipt_id, dr_payment_id, driver_id, driver_lic,
                total_trip_count, cash_trip_count, cash_total,
                mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                min_pick_time, max_drop_time, synced_at
            ) VALUES (%s, 403661, %s, 9010, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                ("sum_403661_ous", 530002, "489154", 22, 3, Decimal("40.61"), Decimal("11.00"), Decimal("22.00"), Decimal("54.50"), Decimal("15.00"), Decimal("0.00"), pick_start, drop_end),
                ("sum_403661_sada", 530003, "5532456", 75, 10, Decimal("85.00"), Decimal("37.50"), Decimal("75.00"), Decimal("184.68"), Decimal("55.00"), Decimal("5.00"), pick_start, drop_end),
                ("sum_403661_mass", 530004, "5557219", 170, 18, Decimal("115.00"), Decimal("85.00"), Decimal("170.00"), Decimal("426.11"), Decimal("119.00"), Decimal("10.00"), pick_start, drop_end),
            ],
        )
        # UNKNOWN E-ZPass toll: driver_id=9010 (billing acct) but driver_lic='' -> MUST be labeled UNKNOWN!
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_ezpass (
                ezpass_tran_id, dr_payment_id, receipt_id, tran_date, tag,
                exit_lane, exit_plaza, toll, ezpass_com, driver_id, taxi_id, driver_lic, synced_at
            ) VALUES (
                730001, 530008, 403661, %s, '0081111444',
                'PANYNJ', 'LT', 14.79, 0.00, 9010, 7744, '', NOW()
            );
            """,
            (datetime(2026, 12, 11, 10, 15, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc),),
        )
        # Ticket 6411652223: $50.00 fine + $1.24 ticket_com = $51.24 -> Ousmane Savane (489154)
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_tickets (
                ticket_id, dr_payment_id, receipt_id, ticket_date, ticket_num,
                amount, ticket_com, driver_id, taxi_id, driver_lic,
                ticket_reason_id, ticket_reason, note, synced_at
            ) VALUES (
                830001, 530009, 403661, %s, '6411652223',
                50.00, 1.24, 9010, 7744, '489154',
                15, 'Red Light Camera', 'Queens Blvd', NOW()
            );
            """,
            (receipt_dt - timedelta(days=3),),
        )
    sync_writer_conn.commit()

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["matched"] == 1
    assert res["held"] == 0

    rec = StatementRecord.objects.get(receipt_id=403661)
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")
    assert rec.driver_count == 4  # 1 Manager + 3 Secondaries
    assert rec.total_charges == Decimal("2442.09")

    # 1. Primary Payload & PDF assertions
    p_payload = build_statement_payload(403661, driver_id=9010, role="PRIMARY")
    assert p_payload is not None
    assert p_payload["hero"]["amount_display"] == "+$4,793.47"
    assert p_payload["bridge"]["tickets_total_display"] == "-$51.24"
    assert p_payload["bridge"]["ezpass_total_display"] == "-$14.79"
    assert p_payload["bridge"]["total_charges_display"] == "-$2,442.09"
    # Non-driving manager Magatt Diop omitted from Trip & Fee Breakdown and Shift Drivers Summary
    assert all(r["driver_name"] != "Magatt Diop" for r in p_payload["trip_fee_rows"])
    assert all(r["driver_name"] != "Magatt Diop" for r in p_payload["shift_drivers_summary"])
    assert len(p_payload["trip_fee_rows"]) == 3
    assert p_payload["trip_fee_totals"]["trips"] == 267
    assert p_payload["trip_fee_totals"]["cash_display"] == "$240.61"
    # 11-column Trip & Fee Detail groups (3 active shift drivers; Medallion Total matches Summary & Bridge to $0.00)
    assert len(p_payload["trip_detail_groups"]) == 3
    p_dtot = p_payload["trip_detail_totals"]
    assert p_dtot["cc_amt_display"] == "$7,235.56"
    assert p_dtot["cash_display"] == "$240.61"
    assert p_dtot["mta_display"] == "$133.50"
    assert p_dtot["imp_display"] == "$267.00"
    assert p_dtot["cong_display"] == "$665.29"
    assert p_dtot["crz_display"] == "$189.00"
    assert p_dtot["air_display"] == "$15.00"
    assert p_dtot["fees_display"] == "$1,269.79"
    # Massogui Samb's same-TRIPNUM Curb + CURB TIPS merged cleanly into Curb+Tip ($4,687.29) + unmatched TRIPNUM=0 Curb ($20.00)
    mass_grp = next(g for g in p_payload["trip_detail_groups"] if g["driver_name"] == "Massogui Samb")
    mass_903001 = [r for r in mass_grp["rows"] if r["trip_num"] == "903001"]
    assert len(mass_903001) == 1
    assert mass_903001[0]["type"] == "Curb+Tip"
    assert mass_903001[0]["cc_amt_display"] == "$4,687.29"
    assert mass_grp["totals"]["cc_amt_display"] == "$4,707.29"
    assert mass_grp["totals"]["fees_display"] == "$810.11"
    # UNKNOWN toll labeled strictly UNKNOWN + PANYNJ · LT
    assert len(p_payload["ezpass"]) == 1
    assert p_payload["ezpass"][0]["is_unknown"] is True
    assert p_payload["ezpass"][0]["driver_name"] == "UNKNOWN"
    assert p_payload["ezpass"][0]["location"] == "PANYNJ · LT"
    # Shift Drivers Summary matches Bekman's exact net payouts
    by_name = {d["driver_name"]: d for d in p_payload["shift_drivers_summary"]}
    assert by_name["Ousmane Savane"]["net_earnings_display"] == "$347.15"
    assert by_name["Sada Diagne"]["net_earnings_display"] == "$1,670.20"
    assert by_name["Massogui Samb"]["net_earnings_display"] == "$3,897.18"
    assert by_name["UNKNOWN / UNASSIGNED"]["ezpass_display"] == "-$14.79"

    p_pdf = render_statement_pdf(p_payload, role="PRIMARY")
    assert p_pdf.startswith(b"%PDF-")
    p_text = _extract_pdf_streams_text(p_pdf)
    assert "DRIVER TLC EXP" not in p_text
    assert "DRIVER DMV EXP" not in p_text
    for expected in (
        "TLC INSPECTION",
        "MILE RUN DUE",
        "NY STATE INSP",
        "TRIP & FEE DETAIL",
        "UNKNOWN",
        "PANYNJ · LT",
        "-$51.24",
        "$1.24",
        "-$2,442.09",
        "$347.15",
        "$1,670.20",
        "$3,897.18",
        "Curb+Tip",
        "$4,687.29",
    ):
        assert expected in p_text, f"Missing expected token in #403661 Primary PDF: {expected}"
    assert _extract_pdf_max_bottom_pt(p_pdf) <= 785.0

    # 2. All 3 Secondary Payloads & PDFs (strict isolation + exact net payouts + own trips only + layout bounds)
    expected_secondaries = [
        (9011, "Ousmane Savane", "$347.15", "$500.89", "$102.50", ("Sada Diagne", "Massogui Samb", "902001", "903001")),
        (9012, "Sada Diagne", "$1,670.20", "$2,027.38", "$357.18", ("Ousmane Savane", "Massogui Samb", "901001", "903001")),
        (9013, "Massogui Samb", "$3,897.18", "$4,707.29", "$810.11", ("Ousmane Savane", "Sada Diagne", "901001", "902001")),
    ]
    for sec_id, sec_name, expected_net, exp_cc, exp_fees, other_tokens in expected_secondaries:
        sp = build_statement_payload(403661, driver_id=sec_id, role="SECONDARY")
        assert sp is not None
        assert sp["driver"]["name"] == sec_name
        assert sp["summary"]["net_driver_cc_earnings_display"] == expected_net
        assert sp["trip_detail_totals"]["cc_amt_display"] == exp_cc
        assert sp["trip_detail_totals"]["fees_display"] == exp_fees
        sp_json = json.dumps(sp)
        sec_pdf = render_statement_pdf(sp, role="SECONDARY")
        assert sec_pdf.startswith(b"%PDF-")
        sec_text = _extract_pdf_streams_text(sec_pdf)
        assert expected_net in sec_text
        assert "DRIVER TLC EXP" not in sec_text
        assert "DRIVER DMV EXP" not in sec_text
        assert "YOUR TLC LICENSE" not in sec_text
        assert "YOUR DMV LICENSE" not in sec_text
        assert "TLC INSPECTION" in sec_text
        assert _extract_pdf_max_bottom_pt(sec_pdf) <= 785.0
        for forbidden in (
            *other_tokens,
            "Magatt",
            "Diop",
            "5131057",
            "994.00",
            "4,793.47",
            "4793.47",
            "14.79",
            "PANYNJ",
            "ACH-403661",
            "112.27",
        ):
            assert forbidden not in sp_json, f"Leak in Secondary {sec_name} JSON: {forbidden}"
            assert forbidden not in sec_text, f"Leak in Secondary {sec_name} PDF: {forbidden}"

    # 3. 3:00 PM ET auto-dispatch sends 4 emails (1 Primary + 3 Secondary)
    cfg = StatementSettings.get_solo()
    cfg.shadow_mode_enabled = True
    cfg.shadow_recipient_email = "kosta@qmltaxi.com"
    cfg.auto_send_enabled = True
    cfg.auto_send_hour_et = 15
    cfg.auto_send_cutoff_date = date(2026, 12, 1)
    cfg.send_secondary_statements = True
    cfg.save()

    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"id": "gmail-403661"}
    mock_session.post.return_value = mock_resp

    at_305pm_et = datetime(2026, 12, 15, 15, 5, tzinfo=EASTERN_TZ)
    with patch("apps.statements.email_services.create_gmail_api_session", return_value=mock_session):
        d_res = run_scheduled_statement_dispatch(now=at_305pm_et)
        assert d_res["status"] == "SENT"
        assert d_res["sent"] == 4
        assert mock_session.post.call_count == 4
    assert StatementDelivery.objects.filter(statement=rec, recipient_role="PRIMARY", status="SENT").count() == 1
    assert StatementDelivery.objects.filter(statement=rec, recipient_role="SECONDARY", status="SENT").count() == 3

    # 4. Dashboard renders all 3 Secondary PDF links within <= 10 cold-cache SQL queries
    admin_user = _create_staff_user("stmt_403661_admin", is_admin=True, modules={"statements": StaffModuleAccess.AccessLevel.EDIT})
    client.force_login(admin_user)
    with CaptureQueriesContext(connection) as dash_q:
        dash_resp = client.get(reverse("statements:dashboard"))
    assert dash_resp.status_code == 200
    assert len(dash_q) <= 10
    for sec_name in (b"Ousmane Savane", b"Sada Diagne", b"Massogui Samb"):
        assert sec_name in dash_resp.content

    # 5. Driver 360° Drawer shows #403661 as SECONDARY for Ousmane Savane (even if delivery cleared) within <= 8 queries
    StatementDelivery.objects.filter(statement=rec, driver_id=9011).delete()
    with CaptureQueriesContext(connection) as drv_q:
        ous_drawer = build_driver_drawer_data(admin_user, 9011)
    assert len(drv_q) <= 8
    assert ous_drawer is not None
    assert ous_drawer["statements_card"] is not None
    assert len(ous_drawer["statements_card"]["items"]) == 1
    assert ous_drawer["statements_card"]["items"][0]["receipt_id"] == 403661
    assert ous_drawer["statements_card"]["items"][0]["role"] == "SECONDARY"


@pytest.mark.django_db
def test_statement_404566_reimbursement_sign_loan_info_only_expired_and_savings_as_of(sync_writer_conn):
    """
    Exact Statement #404566 regression:
    - Prior receipt #404438 (Dec 28, 2026, balance = -549.30 owed to QML)
    - EXPTYPE=1101 Savings Account Reimbursement credit = $549.30 + 10 clearing rows netting $0.00
    - RECEIPT_LOAN ($340.00/wk, $59,840.00 remaining) -> rendered ONLY in INFO ONLY loan box
    - Expired Driver TLC date (Aug 31, 2026) -> EXPIRED badge; due-soon inspection -> DUE SOON badge
    - As-of apps/savings/ balance ($500.00 on Dec 29, 2026) excludes post-receipt Dec 30 deposit (+$100.00)
    - Re-reconciliation clears stale MISMATCH_HELD / HELD_MISMATCH delivery rows
    """
    _clear_statement_mirror_tables(sync_writer_conn)
    _seed_exptypes(sync_writer_conn)
    _configure_email_settings()

    prev_dt = datetime(2026, 12, 28, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    receipt_dt = datetime(2026, 12, 29, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    expired_tlc = datetime(2026, 8, 31, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    ok_dmv = datetime(2028, 6, 15, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id, owner_name,
                tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            ) VALUES (
                7701, '5K21', 'Y205K21', '4T1B11HK5JU123456', '2024', 'TOYOTA', 'RAV4',
                FALSE, '0081234567', 0, 'ACTIVE', 100, 'QML FLEET CORP',
                '2026-08-31', '2027-01-15', '2027-06-30', NOW()
            );
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, email, hack_license,
                tlc_exp, dmv_exp, status_id, balance, medallion_no, lease_type_txt, synced_at
            ) VALUES (
                9001, 'Marcus', 'Thorne', 'marcus.thorne@example.com', '5511001',
                %s, %s, 0, 0.00, '5K21', 'LT', NOW()
            );
            """,
            (expired_tlc, ok_dmv),
        )
        # Prior receipt #404438 (Dec 28, 2026) with ending balance = -549.30
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id, batch,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404438, %s, '2026-12-28', 9001, 7701, 'B404438',
                -549.30, 0.00, 59840.00, FALSE, TRUE, NOW()
            );
            """,
            (prev_dt,),
        )
        # Receipt #404566 (Dec 29, 2026): payment=0.00, balance=0.00
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id, batch,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404566, %s, '2026-12-29', 9001, 7701, 'B404566',
                0.00, 0.00, 59840.00, FALSE, FALSE, NOW()
            );
            """,
            (receipt_dt,),
        )
        # EXPTYPE=1101 credit $549.30 + 10 clearing rows netting $0.00
        dp_rows = [
            (510001, 404566, 9001, receipt_dt, 1101, Decimal("549.30"), Decimal("0.00"), Decimal("0.00"), "Savings Reimb."),
        ]
        for idx in range(10):
            amt = Decimal("54.93") if idx % 2 == 0 else Decimal("-54.93")
            dp_rows.append(
                (510010 + idx, 404566, 9001, receipt_dt, 1101, Decimal("0.00"), Decimal("0.00"), amt, "")
            )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            dp_rows,
        )
        # Informational pos_receipt_loans row ($340/wk, $59,840 remaining — NOT charged this week!)
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_loans (
                receipt_loan_id, receipt_id, expense_type_id, amount,
                date_from, date_to, total_amount, amount_left, note, synced_at
            ) VALUES (
                91001, 404566, 100, 340.00,
                %s, NULL, 70000.00, 59840.00, 'Vehicle Purchase Plan', NOW()
            );
            """,
            (prev_dt,),
        )
        # Savings transactions: 3 deposits (+$1,049.30), 1 Dec 29 withdrawal (-$549.30 => $500.00 as-of),
        # plus 1 Dec 30 post-receipt deposit (+$100.00 => $600.00 current, excluded from as-of!)
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_savings_transactions (
                driver_id, transaction_date, amount, receipt_id, driver_name, hack_license, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9001, datetime(2026, 11, 10, 10, 0), Decimal("500.00"), "404101", "Marcus Thorne", "5511001"),
                (9001, datetime(2026, 11, 24, 10, 0), Decimal("300.00"), "404202", "Marcus Thorne", "5511001"),
                (9001, datetime(2026, 12, 15, 10, 0), Decimal("249.30"), "404303", "Marcus Thorne", "5511001"),
                (9001, datetime(2026, 12, 29, 10, 0), Decimal("-549.30"), "404566", "Marcus Thorne", "5511001"),
                (9001, datetime(2026, 12, 30, 10, 0), Decimal("100.00"), "404999", "Marcus Thorne", "5511001"),
            ],
        )
    sync_writer_conn.commit()

    # Pre-seed stale MISMATCH_HELD record + HELD_MISMATCH delivery to verify re-reconciliation cleanup
    stale_rec = StatementRecord.objects.create(
        receipt_id=404566,
        medallion_no="5K21",
        taxi_id=7701,
        primary_driver_id=9001,
        primary_driver_name="Marcus Thorne",
        primary_driver_hack="5511001",
        receipt_date=date(2026, 12, 29),
        reconciliation_status=StatementRecord.ReconciliationStatus.MISMATCH_HELD,
        reconciliation_diff=Decimal("-1098.60"),
        mismatch_alert_sent_at=timezone.now(),
    )
    StatementDelivery.objects.create(
        statement=stale_rec,
        driver_id=9001,
        recipient_role=StatementDelivery.RecipientRole.PRIMARY,
        status=StatementDelivery.Status.HELD_MISMATCH,
        last_error="Old sign mismatch",
    )

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["matched"] == 1
    assert res["held"] == 0

    stale_rec.refresh_from_db()
    assert stale_rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert stale_rec.reconciliation_diff == Decimal("0.00")
    assert stale_rec.mismatch_alert_sent_at is None
    assert not StatementDelivery.objects.filter(
        statement=stale_rec, status=StatementDelivery.Status.HELD_MISMATCH
    ).exists()

    payload = build_statement_payload(404566, driver_id=9001, role="PRIMARY")
    assert payload is not None
    assert payload["hero"]["label"] == "Statement Settled"
    assert payload["hero"]["amount_display"] == "$0.00"
    assert payload["bridge"]["loans_total_display"] == "+$549.30"
    assert payload["bridge"]["loans_tone"] == "emerald"
    assert payload["bridge"]["previous_balance_display"] == "-$549.30"
    assert payload["bridge"]["previous_balance_ref"] == "Carried from Statement #404438 · Dec 28, 2026"
    # Weekly charges table must contain ONLY the actual DRIVERPAYMENT row, NOT the $340 / $59,840 loan snapshot
    assert len(payload["loan_deposit_items"]) == 1
    assert payload["loan_deposit_items"][0]["amount_display"] == "+$549.30"
    assert len(payload["active_loans"]) == 1
    assert payload["active_loans"][0]["remaining_balance_display"] == "$59,840.00"
    assert payload["active_loans"][0]["weekly_schedule_display"] == "$340.00 / wk"
    # Cab compliance pills (Driver TLC/DMV exp removed; strictly 3 cab inspection dates)
    assert "driver_tlc_exp" not in payload["compliance"]
    assert "driver_dmv_exp" not in payload["compliance"]
    assert payload["compliance"]["med_tlc_insp_status"] == "EXPIRED"
    assert payload["compliance"]["med_tlc_insp_badge"] == "EXPIRED"
    assert payload["compliance"]["med_mile_run_status"] == "DUE_SOON"
    assert payload["compliance"]["med_mile_run_badge"] == "DUE SOON"
    assert payload["trip_detail_rows"] == []
    # Historically accurate Savings Account Summary as of Dec 29, 2026 ($500.00, excluding Dec 30 +$100)
    sav = payload["savings_summary"]
    assert sav is not None
    assert sav["as_of_balance"] == "500.00"
    assert sav["as_of_balance_display"] == "$500.00"
    assert sav["current_balance"] == "600.00"
    assert sav["has_post_receipt_activity"] is True
    assert sav["period_withdrawals_display"] == "-$549.30"
    assert len(sav["recent_entries"]) == 4

    pdf_bytes = render_statement_pdf(payload, role="PRIMARY")
    assert pdf_bytes.startswith(b"%PDF-")
    pdf_text = _extract_pdf_streams_text(pdf_bytes)
    assert "DRIVER TLC EXP" not in pdf_text
    assert "DRIVER DMV EXP" not in pdf_text
    assert "TRIP & FEE DETAIL" not in pdf_text
    assert "--$" not in pdf_text
    assert "-$0.00" not in pdf_text
    for expected in (
        "EXPIRED",
        "DUE SOON",
        "Carried from Statement #404438",
        "+$549.30",
        "ACTIVE INSTALLMENT & LOAN BALANCES (INFO ONLY)",
        "$59,840.00",
        "$340.00 / wk",
        "SAVINGS ACCOUNT SUMMARY",
        "$500.00",
    ):
        assert expected in pdf_text, f"Expected token missing from #404566 PDF: {expected}"

    # Verify Primary email HTML & plain text also avoid --$ / -$0.00 and include Savings + Carryover
    drv_cfg = DriverEmailSettings.get_solo()
    msg = build_statement_email_message(
        payload=payload,
        role="PRIMARY",
        to_email="marcus.thorne@example.com",
        pdf_bytes=pdf_bytes,
        driver_email_cfg=drv_cfg,
    )
    html_part = msg.alternatives[0][0]
    assert "--$" not in html_part and "--$" not in msg.body
    assert "-$0.00" not in html_part and "-$0.00" not in msg.body
    assert "Carried from Statement #404438" in html_part
    assert "$500.00" in html_part
    assert "(718) 784-9292" in html_part


@pytest.mark.django_db
def test_statement_404535_credit_balance_held_and_partial_ach_payout(sync_writer_conn):
    """
    Exact Statement #404535 regression:
    - prev_bal = 0.00, net activity (DEBIT - CREDIT) = -1263.76, payment = -636.90, end_bal = +626.86
    - Asserts MATCHED (diff == 0.00), positive emerald Credit Balance framing, and driver-perspective
      Bridge payment row (`Paid to You (ACH): -$636.90`).
    """
    _clear_statement_mirror_tables(sync_writer_conn)
    _seed_exptypes(sync_writer_conn)
    _configure_email_settings()

    receipt_dt = datetime(2026, 12, 29, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    ach_dt = datetime(2026, 12, 30, 9, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id, owner_name, synced_at
            ) VALUES (
                7701, '5K21', 'Y205K21', '4T1B11HK5JU123456', '2024', 'TOYOTA', 'RAV4',
                FALSE, '0081234567', 0, 'ACTIVE', 100, 'QML FLEET CORP', NOW()
            );
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, email, hack_license,
                status_id, balance, medallion_no, lease_type_txt, synced_at
            ) VALUES (
                9001, 'Marcus', 'Thorne', 'marcus.thorne@example.com', '5511001',
                0, 626.86, '5K21', 'LT', NOW()
            );
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id, batch,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404535, %s, '2026-12-29', 9001, 7701, 'B404535',
                626.86, -636.90, 0.00, FALSE, FALSE, NOW()
            );
            """,
            (receipt_dt,),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_details (
                receipt_payment_id, receipt_id, payment_type_id, payment_type_name,
                amount, dc_batch, ach_batch_date, ach_status, driver_id, memo, synced_at
            ) VALUES (
                88535, 404535, 3, 'ACH Direct Deposit', -636.90, 'ACH-404535', %s, 'POSTED', 9001, '', NOW()
            );
            """,
            (ach_dt,),
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (520001, 404535, 9001, receipt_dt, 1093, Decimal("2000.00"), Decimal("0.00"), Decimal("0.00"), "CC Batch"),
                (520002, 404535, 9001, receipt_dt, 1, Decimal("0.00"), Decimal("736.24"), Decimal("0.00"), "Lease"),
            ],
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_cc_trans (
                cc_dr_tran_id, dr_payment_id, receipt_id, tr_date, cr_number, cab_num, note,
                amount, dr_paid_amount, tolls, driver_id, taxi_id, cctype_id, dr_prof_lic,
                trip_num, app_code, ehail, ehail_name, tax, comm, synced_at
            ) VALUES (
                620001, 520001, 404535, %s, '4111****9999', '5K21', 'Meter CC',
                2000.00, 2000.00, 0.00, 9001, 7701, 1, '5511001',
                'TRP990001', 'OK1', FALSE, '', 0.00, 0.00, NOW()
            );
            """,
            (receipt_dt - timedelta(days=1),),
        )
    sync_writer_conn.commit()

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["matched"] == 1
    assert res["held"] == 0

    rec = StatementRecord.objects.get(receipt_id=404535)
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")

    payload = build_statement_payload(404535, driver_id=9001, role="PRIMARY")
    assert payload is not None
    assert payload["hero"]["tone"] == "emerald"
    assert payload["hero"]["label"] == "Credit Balance Held for You"
    assert payload["hero"]["amount_display"] == "+$626.86"
    assert "+$636.90" in payload["hero"]["subtitle"]
    assert payload["bridge"]["show_payment_row"] is True
    assert payload["bridge"]["payment_row_label"] == "Paid to You (ACH)"
    assert payload["bridge"]["payment_row_display"] == "-$636.90"
    assert payload["bridge"]["ending_balance_display"] == "+$626.86"

    pdf_bytes = render_statement_pdf(payload, role="PRIMARY")
    assert pdf_bytes.startswith(b"%PDF-")
    pdf_text = _extract_pdf_streams_text(pdf_bytes)
    assert "CREDIT BALANCE HELD FOR YOU" in pdf_text
    assert "+$626.86" in pdf_text
    assert "-$636.90" in pdf_text
    assert "--$" not in pdf_text
    assert "-$0.00" not in pdf_text

    # Also verify opposite payment direction (driver pays QML payment > 0 -> Payment Received from You: +$X.XX)
    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            UPDATE pos_mirror.pos_receipts
            SET payment = 500.00, balance = 0.00
            WHERE receipt_id = 404535;
            """
        )
        cur.execute(
            """
            UPDATE pos_mirror.pos_receipt_driver_payments
            SET debit = 2500.00
            WHERE dr_payment_id = 520002;
            """
        )
    sync_writer_conn.commit()
    reconcile_statements(send_mismatch_alerts=False)
    rec.refresh_from_db()
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")
    paid_payload = build_statement_payload(404535, driver_id=9001, role="PRIMARY")
    assert paid_payload["bridge"]["show_payment_row"] is True
    assert paid_payload["bridge"]["payment_row_label"] == "Payment Received from You"
    assert paid_payload["bridge"]["payment_row_display"] == "+$500.00"
    assert paid_payload["hero"]["label"] == "Statement Settled"
    assert paid_payload["hero"]["amount_display"] == "$0.00"


@pytest.mark.django_db
def test_multi_driver_secondary_strict_isolation_payload_and_pdf(sync_writer_conn):
    """Secondary payload & PDF contain strictly Secondary's activity and ZERO lease/ACH/unassigned/Primary PII."""
    _seed_statement_404368(sync_writer_conn)
    receipt_dt = datetime(2026, 12, 22, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    tlc_exp = datetime(2027, 9, 30, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    dmv_exp = datetime(2028, 11, 15, 0, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        # Secondary driver #9002
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, email, hack_license,
                tlc_exp, dmv_exp, status_id, balance, medallion_no, lease_type_txt, synced_at
            ) VALUES (
                9002, 'Elena', 'Vasquez', 'elena.vasquez@example.com', '5522991',
                %s, %s, 1, 0.00, '5K21', 'LT', NOW()
            )
            ON CONFLICT (driver_id) DO UPDATE SET
                first_name = EXCLUDED.first_name,
                last_name = EXCLUDED.last_name,
                email = EXCLUDED.email,
                hack_license = EXCLUDED.hack_license;
            """,
            (tlc_exp, dmv_exp),
        )
        # Reassign 5 trips ($140.00) to Secondary driver 9002, add Secondary matched toll ($5.50),
        # Secondary ticket ($65.00), and Secondary trip summary (cash + taxes)
        cur.execute(
            """
            UPDATE pos_mirror.pos_receipt_cc_trans
            SET driver_id = 9002, dr_prof_lic = '5522991'
            WHERE cc_dr_tran_id BETWEEN 600001 AND 600005;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_trip_summary (
                summary_key, receipt_id, dr_payment_id, driver_id, driver_lic,
                total_trip_count, cash_trip_count, cash_total,
                mta_tax, imp_surcharge, congestion_surcharge, crz_fee, airport_fee,
                min_pick_time, max_drop_time, synced_at
            ) VALUES (
                'sum_404368_9002', 404368, 500001, 9002, '5522991',
                9, 4, 82.50,
                2.50, 5.00, 12.50, 0.00, 0.00,
                %s, %s, NOW()
            );
            """,
            (receipt_dt - timedelta(days=4), receipt_dt - timedelta(days=1)),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_ezpass (
                ezpass_tran_id, dr_payment_id, receipt_id, tran_date, tag,
                exit_lane, exit_plaza, toll, driver_id, taxi_id, driver_lic, synced_at
            ) VALUES (
                700003, 500003, 404368, %s, '0081234567',
                '02', 'Verrazzano Bridge', 5.50, 9002, 7701, '5522991', NOW()
            );
            """,
            (receipt_dt - timedelta(days=1),),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (
                500010, 404368, 9002, %s, 67, 0.00, 65.00, 0.00, 'Bus Lane Ticket', NOW()
            );
            """,
            (receipt_dt,),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_tickets (
                ticket_id, dr_payment_id, receipt_id, ticket_date, ticket_num,
                amount, driver_id, taxi_id, driver_lic, ticket_reason_id, ticket_reason, note, synced_at
            ) VALUES (
                800001, 500010, 404368, %s, 'NYC-998877',
                65.00, 9002, 7701, '5522991', 12, 'Bus Lane Camera Violation', '3rd Ave', NOW()
            );
            """,
            (receipt_dt - timedelta(days=3),),
        )
        # Also seed Primary-only sensitive data (apps/savings/, pos_receipt_loans, prior carryover #404238 < #404368)
        # to guarantee ZERO leakage into Secondary payload, PDF, or email!
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404238, %s, '2026-12-15', 9001, 7701,
                -549.30, 0.00, 59840.00, FALSE, TRUE, NOW()
            );
            """,
            (receipt_dt - timedelta(days=7),),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_loans (
                receipt_loan_id, receipt_id, expense_type_id, amount,
                date_from, date_to, total_amount, amount_left, note, synced_at
            ) VALUES (
                91099, 404368, 100, 340.00,
                %s, NULL, 70000.00, 59840.00, 'Private Medallion Loan', NOW()
            );
            """,
            (receipt_dt - timedelta(days=30),),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_savings_transactions (
                driver_id, transaction_date, amount, receipt_id, driver_name, hack_license, synced_at
            ) VALUES (
                9001, %s, 1234.56, '404100', 'Marcus Thorne', '5511001', NOW()
            );
            """,
            (datetime(2026, 12, 10, 10, 0),),
        )
        # Update receipt payment for added $5.50 toll + $65.00 ticket + prev_owed($549.30):
        # prev_owed(+549.30) + activity(-454.00) = +95.30 -> set balance=-95.30, payment=0.00 (or payment=+95.30, balance=0)
        cur.execute(
            "UPDATE pos_mirror.pos_receipt_driver_payments SET debit = 29.75 WHERE dr_payment_id = 500003;"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_receipts SET payment = 95.30, balance = 0.00 WHERE receipt_id = 404368;"
        )
    sync_writer_conn.commit()

    _configure_email_settings()
    reconcile_statements(send_mismatch_alerts=False)
    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.driver_count == 2
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED

    sec_payload = build_statement_payload(404368, driver_id=9002, role="SECONDARY")
    assert sec_payload is not None
    assert sec_payload["driver"]["name"] == "Elena Vasquez"
    assert sec_payload["summary"]["cc_trips_count"] == 5
    assert sec_payload["summary"]["cc_earnings_total"] == "140.00"
    assert sec_payload["summary"]["taxes_total"] == "20.00"
    assert sec_payload["summary"]["ezpass_total"] == "5.50"
    assert sec_payload["summary"]["tickets_total"] == "65.00"
    assert sec_payload["summary"]["net_driver_cc_earnings"] == "49.50"
    assert sec_payload["summary"]["cash_total"] == "82.50"
    assert "Cash kept by driver" in sec_payload["summary"]["cash_note"]
    assert sec_payload["trip_fee_row"]["mta_display"] == "$2.50"
    assert sec_payload["trip_fee_row"]["imp_display"] == "$5.00"
    assert sec_payload["trip_fee_row"]["cong_display"] == "$12.50"
    assert sec_payload["trip_fee_row"]["total_fees_display"] == "$20.00"
    assert sec_payload["tickets"][0]["reason"] == "Bus Lane Camera Violation"
    assert "savings_summary" not in sec_payload
    assert "active_loans" not in sec_payload

    # Strict Zero-Leakage assertions on JSON payload
    payload_str = json.dumps(sec_payload)
    forbidden_tokens = (
        "850.00",
        "454.00",
        "524.50",
        "16.79",
        "7.46",
        "UNASSIGNED",
        "Marcus",
        "Thorne",
        "5511001",
        "marcus.thorne@example.com",
        "ACH-20261222",
        "59,840",
        "59840",
        "340.00",
        "Private Medallion Loan",
        "1,234.56",
        "1234.56",
        "SAVINGS ACCOUNT",
        "404238",
        "549.30",
        "Carried from",
    )
    for forbidden in forbidden_tokens:
        assert forbidden not in payload_str, f"Leak detected in Secondary payload: {forbidden}"

    # Compile Secondary Typst PDF & verify decoded rendered PDF text also has ZERO leakage
    sec_pdf = render_statement_pdf(sec_payload, role="SECONDARY")
    assert sec_pdf.startswith(b"%PDF-")
    pdf_text = _extract_pdf_streams_text(sec_pdf)
    assert "--$" not in pdf_text
    assert "-$0.00" not in pdf_text
    for forbidden in forbidden_tokens:
        assert forbidden not in pdf_text, f"Leak detected in Secondary PDF: {forbidden}"

    # Build Secondary email & verify HTML + plain text also have ZERO leakage
    sec_msg = build_statement_email_message(
        payload=sec_payload,
        role="SECONDARY",
        to_email="elena.vasquez@example.com",
        pdf_bytes=sec_pdf,
        driver_email_cfg=DriverEmailSettings.get_solo(),
    )
    sec_html = sec_msg.alternatives[0][0]
    for forbidden in forbidden_tokens:
        assert forbidden not in sec_html, f"Leak detected in Secondary email HTML: {forbidden}"
        assert forbidden not in sec_msg.body, f"Leak detected in Secondary email text: {forbidden}"


@pytest.mark.django_db
def test_reconciliation_gate_holds_mismatch_blocks_autosend_and_fires_one_alert(sync_writer_conn):
    """$0.05 mismatch marks MISMATCH_HELD, fires 1 deduplicated SmtpSettings alert, and blocks auto-send."""
    _configure_email_settings()
    _seed_statement_404368(sync_writer_conn, mismatch_cents=Decimal("0.05"))

    cfg = StatementSettings.get_solo()
    cfg.auto_send_enabled = True
    cfg.auto_send_cutoff_date = date(2026, 12, 1)
    cfg.auto_send_hour_et = 15
    cfg.mismatch_alert_recipients = "kosta@qmltaxi.com"
    cfg.save()

    with patch("apps.notifications.services.send_configured_email", return_value=1) as mock_alert:
        res1 = reconcile_statements(send_mismatch_alerts=True)
        assert res1["held"] == 1
        assert res1["alerts_sent"] == 1
        assert mock_alert.call_count == 1

        # Re-running reconciliation must NOT send a duplicate alert
        res2 = reconcile_statements(send_mismatch_alerts=True)
        assert res2["held"] == 1
        assert res2["alerts_sent"] == 0
        assert mock_alert.call_count == 1

    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MISMATCH_HELD
    assert abs(rec.reconciliation_diff) == Decimal("0.05")

    # Auto-dispatch at 3:05 PM ET MUST NOT queue or send the held statement
    at_305pm_et = datetime(2026, 12, 22, 15, 5, tzinfo=EASTERN_TZ)
    with patch("apps.statements.email_services.create_gmail_api_session") as mock_sess:
        dispatch_res = run_scheduled_statement_dispatch(now=at_305pm_et)
        assert dispatch_res["status"] == "NO_WORK"
        assert StatementDelivery.objects.count() == 0
        mock_sess.assert_not_called()


@pytest.mark.django_db
def test_autosend_cutoff_hour_shadow_mode_stale_recovery_and_unique_constraint(sync_writer_conn):
    """Verify cutoff date guard, 3:00 PM ET gate, shadow redirect, missing-email handling, stale SENDING, and zero duplicates."""
    _configure_email_settings()
    _seed_statement_404368(sync_writer_conn)
    reconcile_statements(send_mismatch_alerts=False)

    cfg = StatementSettings.get_solo()
    cfg.shadow_mode_enabled = True
    cfg.shadow_recipient_email = "kosta@qmltaxi.com"
    cfg.auto_send_enabled = True
    cfg.auto_send_hour_et = 15
    cfg.auto_send_cutoff_date = date(2026, 12, 25)  # AFTER 2026-12-22 -> must skip!
    cfg.save()

    at_310pm_et = datetime(2026, 12, 22, 15, 10, tzinfo=EASTERN_TZ)
    res_cutoff = run_scheduled_statement_dispatch(now=at_310pm_et)
    assert res_cutoff["status"] == "NO_WORK"
    assert StatementDelivery.objects.count() == 0

    # Set cutoff <= receipt_date, test BEFORE 3:00 PM ET (14:55 ET) -> must skip!
    cfg.auto_send_cutoff_date = date(2026, 12, 20)
    cfg.save()
    at_255pm_et = datetime(2026, 12, 22, 14, 55, tzinfo=EASTERN_TZ)
    res_early = run_scheduled_statement_dispatch(now=at_255pm_et)
    assert res_early["status"] == "SKIPPED"
    assert StatementDelivery.objects.count() == 0

    # At 15:05 ET -> sends ONCE via mocked drive@qmltaxi.com Gmail API in Shadow Mode
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"id": "gmail-msg-404368"}
    mock_session.post.return_value = mock_resp

    with patch("apps.statements.email_services.create_gmail_api_session", return_value=mock_session) as mock_create:
        res_sent = run_scheduled_statement_dispatch(now=at_310pm_et)
        assert res_sent["status"] == "SENT"
        assert res_sent["sent"] == 1
        assert mock_create.call_args[0][1] == "drive@qmltaxi.com"
        assert mock_session.post.call_count == 1

        deliv = StatementDelivery.objects.get(statement__receipt_id=404368, driver_id=9001, recipient_role="PRIMARY")
        assert deliv.status == StatementDelivery.Status.SENT
        assert deliv.is_shadow is True
        assert deliv.recipient_email == "kosta@qmltaxi.com"
        assert deliv.gmail_message_id == "gmail-msg-404368"

        # Re-running at 15:15 ET produces ZERO duplicate sends
        res_rerun = run_scheduled_statement_dispatch(now=at_310pm_et + timedelta(minutes=5))
        assert res_rerun["status"] == "NO_WORK"
        assert mock_session.post.call_count == 1

    # Verify UniqueConstraint at DB level
    stmt = StatementRecord.objects.get(receipt_id=404368)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            StatementDelivery.objects.create(
                statement=stmt,
                driver_id=9001,
                recipient_role="PRIMARY",
            )

    # Verify stale >15m SENDING row is marked FAILED (never auto-retried)
    stale_deliv = StatementDelivery.objects.create(
        statement=stmt,
        driver_id=9999,
        recipient_role="SECONDARY",
        recipient_email="sec@example.com",
        status=StatementDelivery.Status.SENDING,
    )
    StatementDelivery.objects.filter(pk=stale_deliv.pk).update(
        updated_at=at_310pm_et - timedelta(minutes=25)
    )
    run_scheduled_statement_dispatch(now=at_310pm_et)
    stale_deliv.refresh_from_db()
    assert stale_deliv.status == StatementDelivery.Status.FAILED
    assert "interrupted mid-send" in stale_deliv.last_error


@pytest.mark.django_db
def test_rbac_sandbox_query_budget_and_360_drawers(client, sync_writer_conn):
    """Verify RBAC (READ_ONLY/EDIT/Admin/kiosk/setter), <=10 cold-cache SQL queries, and 360° Drawer integration."""
    _configure_email_settings()
    _seed_statement_404368(sync_writer_conn)
    reconcile_statements(send_mismatch_alerts=False)

    ro_user = _create_staff_user("stmt_ro", modules={"statements": StaffModuleAccess.AccessLevel.READ_ONLY})
    edit_user = _create_staff_user("stmt_edit", modules={"statements": StaffModuleAccess.AccessLevel.EDIT})
    admin_user = _create_staff_user("stmt_admin", is_admin=True, modules={"statements": StaffModuleAccess.AccessLevel.EDIT})
    kiosk_user = _create_staff_user("stmt_kiosk", modules={"garage_check_in": StaffModuleAccess.AccessLevel.EDIT})
    setter_user = _create_staff_user("stmt_setter", modules={"crm_leads_setter": StaffModuleAccess.AccessLevel.EDIT})
    no_stmt_user = _create_staff_user("stmt_other", modules={"inspections": StaffModuleAccess.AccessLevel.READ_ONLY})

    dash_url = reverse("statements:dashboard")
    pdf_url = reverse("statements:pdf_preview", args=[404368, 9001, "PRIMARY"])
    send_url = reverse("statements:send_delivery", args=[404368, 9001, "PRIMARY"])
    reconcile_url = reverse("statements:reconcile_now")
    settings_url = reverse("statements_settings:settings")

    # 1. Sandboxed kiosk & lead setter receive 403 on all /ops/statements/* routes
    for sandbox_u in (kiosk_user, setter_user):
        client.force_login(sandbox_u)
        assert client.get(dash_url).status_code == 403
        assert client.get(pdf_url).status_code == 403
        assert client.get(settings_url).status_code == 403

    # 2. READ_ONLY can view dashboard & preview PDF (200), hides write controls, gets 403 on POST
    client.force_login(ro_user)
    with CaptureQueriesContext(connection) as ro_queries:
        resp_ro = client.get(dash_url)
    assert resp_ro.status_code == 200
    assert len(ro_queries) <= 10, f"Expected <=10 cold-cache queries, got {len(ro_queries)}"
    assert b"Reconcile Now" not in resp_ro.content
    assert b"Test to Me" not in resp_ro.content

    pdf_resp = client.get(pdf_url)
    assert pdf_resp.status_code == 200
    assert pdf_resp["Content-Type"] == "application/pdf"
    assert pdf_resp.content.startswith(b"%PDF-")

    assert client.post(send_url).status_code == 403
    assert client.post(reconcile_url).status_code == 403
    assert client.get(settings_url).status_code == 403

    # 3. EDIT user can POST Send (with mocked Gmail API -> AuditLog) but still gets 403 on Admin Settings
    client.force_login(edit_user)
    assert client.get(settings_url).status_code == 403
    with patch("apps.statements.email_services._send_built_message", return_value="gmail-manual-1"):
        resp_send = client.post(send_url)
        assert resp_send.status_code == 302
    assert AuditLog.objects.filter(module="statements", action="STATEMENT_SENT_MANUAL").exists()

    # 4. Admin can access & save /ops/settings/statements/
    client.force_login(admin_user)
    assert client.get(settings_url).status_code == 200
    post_set = client.post(
        settings_url,
        {
            "shadow_mode_enabled": "on",
            "shadow_recipient_email": "kosta@qmltaxi.com",
            "auto_send_enabled": "on",
            "auto_send_hour_et": "15",
            "auto_send_cutoff_date": "2026-12-20",
            "send_secondary_statements": "on",
            "batch_size_per_tick": "40",
            "mismatch_alert_recipients": "kosta@qmltaxi.com",
        },
    )
    assert post_set.status_code == 302
    cfg = StatementSettings.get_solo()
    assert cfg.auto_send_enabled is True
    assert cfg.auto_send_cutoff_date == date(2026, 12, 20)

    # 5. 360° Medallion & Driver Drawer integration (<= 8 SQL queries HTMX; hidden when unauthorized)
    with CaptureQueriesContext(connection) as med_q:
        med_drawer = build_medallion_drawer_data(admin_user, "5K21")
    assert len(med_q) <= 8
    assert med_drawer is not None
    assert med_drawer["statements_card"] is not None
    assert len(med_drawer["statements_card"]["items"]) == 1
    assert med_drawer["statements_card"]["items"][0]["receipt_id"] == 404368

    with CaptureQueriesContext(connection) as drv_q:
        drv_drawer = build_driver_drawer_data(admin_user, 9001)
    assert len(drv_q) <= 8
    assert drv_drawer is not None
    assert drv_drawer["statements_card"] is not None
    assert len(drv_drawer["statements_card"]["items"]) == 1

    # Staff without statements access must NOT see statements_card
    med_drawer_no = build_medallion_drawer_data(no_stmt_user, "5K21")
    assert med_drawer_no["statements_card"] is None
    drv_drawer_no = build_driver_drawer_data(no_stmt_user, 9001)
    assert drv_drawer_no["statements_card"] is None


def test_sync_statement_ach_columns_and_strict_exptype_child_filtering():
    """Verify ACH_DBATCH columns, DRIVERID-only prior boundary, ticket/ezpass commissions, and EXPTYPE IN (9,86,1092,1098,1102) TRIPDATA fetch."""
    from sync_worker.sync_pos import (
        SQL_STATEMENTS_EZPASS_BASE,
        SQL_STATEMENTS_PRIOR_BOUNDARY,
        SQL_STATEMENTS_RECEIPT_DETAILS_BASE,
        SQL_STATEMENTS_TICKETS_BASE,
        fetch_statement_data_chunked,
    )

    # 1. ACH_DBATCH, prior boundary (DRIVERID only), and commission columns
    assert "ab.DATED AS ach_batch_date" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.STATUS" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "AS ach_status" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.ACH_DATE" not in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.ACH_STATUS" not in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "PARTITION BY ISNULL(r.DRIVERID, 0)" in SQL_STATEMENTS_PRIOR_BOUNDARY
    assert "PARTITION BY ISNULL(r.TAXIID, 0)" not in SQL_STATEMENTS_PRIOR_BOUNDARY
    assert "ISNULL(EZPASS_COM, 0) AS ezpass_com" in SQL_STATEMENTS_EZPASS_BASE
    assert "ISNULL(t.TICKET_COM, 0) AS ticket_com" in SQL_STATEMENTS_TICKETS_BASE

    # 2. Strict EXPTYPE filtering (all 5 tax EXPTYPEs go to TRIPDATA incl. zero/clearing rows; lease excluded)
    executed_queries: list[tuple[str, list]] = []

    class FakeSqlCursor:
        def __init__(self, dp_rows):
            self._dp_rows = dp_rows
            self._last_results = []

        def execute(self, sql, params=None):
            executed_queries.append((sql, list(params) if params is not None else []))
            if "FROM dbo.EXPTYPE" in sql:
                self._last_results = [(1093, "CC", 1, 1, 0, 1, None)]
            elif "WITH window_drivers AS" in sql:
                self._last_results = []
            elif "FROM dbo.RECEIPT WITH (NOLOCK)" in sql:
                self._last_results = [
                    (404368, datetime(2026, 12, 22, 10, 0), 9001, 7701, "B1", Decimal("0.00"), Decimal("-500.00"), Decimal("0.00"), 0, None)
                ]
            elif "FROM dbo.DRIVERPAYMENT WITH (NOLOCK)" in sql:
                self._last_results = list(self._dp_rows)
            else:
                self._last_results = []

        def fetchall(self):
            return list(self._last_results)

    dp_fixture = [
        # (DRPAYMENTID, RECEIPTID, DRIVERID, DRPAYMENTDATE, EXPTYPE, CREDIT, DEBIT, PAYMENT, NOTE)
        (101, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1093, Decimal("1000.00"), Decimal("0.00"), Decimal("0.00"), "CC"),
        (102, 404368, 9001, datetime(2026, 12, 22, 10, 0), 69, Decimal("25.00"), Decimal("0.00"), Decimal("0.00"), "CC Adj"),
        # Clearing-only row for 1093 (credit=0, debit=0, payment!=0) -> MUST be excluded from CC_DR_TRAN!
        (103, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1093, Decimal("0.00"), Decimal("0.00"), Decimal("-500.00"), ""),
        # All 5 statutory tax EXPTYPEs (9, 86, 1092, 1098, 1102) -> ALL go to TRIPDATA (incl. clearing rows on those 5)
        (104, 404368, 9001, datetime(2026, 12, 22, 10, 0), 9, Decimal("0.00"), Decimal("37.50"), Decimal("0.00"), "MTA"),
        (105, 404368, 9001, datetime(2026, 12, 22, 10, 0), 9, Decimal("0.00"), Decimal("0.00"), Decimal("37.50"), ""),
        (109, 404368, 9001, datetime(2026, 12, 22, 10, 0), 86, Decimal("0.00"), Decimal("75.00"), Decimal("0.00"), "IMP"),
        (110, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1092, Decimal("0.00"), Decimal("180.00"), Decimal("0.00"), "CONG"),
        (111, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1098, Decimal("0.00"), Decimal("54.00"), Decimal("0.00"), "CRZ"),
        (112, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1102, Decimal("0.00"), Decimal("15.00"), Decimal("0.00"), "AIR"),
        # EZPASS activity row (EXPTYPE=5)
        (106, 404368, 9001, datetime(2026, 12, 22, 10, 0), 5, Decimal("0.00"), Decimal("24.25"), Decimal("0.00"), "EZ"),
        # TICKET activity row (EXPTYPE=67)
        (107, 404368, 9001, datetime(2026, 12, 22, 10, 0), 67, Decimal("0.00"), Decimal("65.00"), Decimal("0.00"), "TKT"),
        # LEASE activity row (EXPTYPE=1) -> MUST NOT be sent to any child table!
        (108, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1, Decimal("0.00"), Decimal("850.00"), Decimal("0.00"), "Lease"),
    ]
    fetch_statement_data_chunked(
        FakeSqlCursor(dp_fixture),
        statement_days=45,
        full_backfill=True,
        today_et=date(2026, 12, 29),
    )

    by_table = {}
    for sql, params in executed_queries:
        for tbl in ("dbo.CC_DR_TRAN", "dbo.TRIPDATA", "dbo.EZPASS_TRAN", "dbo.TICKETS"):
            if f"FROM {tbl}" in sql:
                by_table.setdefault(tbl, []).extend(params)

    assert by_table["dbo.CC_DR_TRAN"] == [101, 102]
    assert by_table["dbo.TRIPDATA"] == [104, 105, 109, 110, 111, 112]
    assert by_table["dbo.EZPASS_TRAN"] == [106]
    assert by_table["dbo.TICKETS"] == [107]

    # 3. Zero fallback when EXPTYPEs are absent (only EXPTYPE=1 lease row present -> skip all 4 heavy child tables)
    executed_queries.clear()
    lease_only = [
        (201, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1, Decimal("0.00"), Decimal("850.00"), Decimal("0.00"), "Lease"),
    ]
    fetch_statement_data_chunked(
        FakeSqlCursor(lease_only),
        statement_days=45,
        full_backfill=True,
        today_et=date(2026, 12, 29),
    )
    for sql, _params in executed_queries:
        assert "FROM dbo.CC_DR_TRAN" not in sql
        assert "FROM dbo.TRIPDATA" not in sql
        assert "FROM dbo.EZPASS_TRAN" not in sql
        assert "FROM dbo.TICKETS" not in sql


@pytest.mark.django_db
def test_sync_statement_incremental_skip_and_self_heal(sync_writer_conn):
    """Incremental mode skips complete receipts >2d old, self-heals partial receipts, keeps <=2d & new, and always refreshes details."""
    from sync_worker.sync_pos import (
        fetch_statement_data_chunked,
        get_completed_statement_receipt_ids,
    )

    _clear_statement_mirror_tables(sync_writer_conn)
    today_et = date(2026, 12, 29)
    old_day = date(2026, 12, 19)    # 10 days old (> 2d)
    recent_day = date(2026, 12, 28) # 1 day old (<= 2d)

    old_dt = datetime(2026, 12, 19, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    recent_dt = datetime(2026, 12, 28, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    # Seed pos_mirror:
    # 7001 = old + complete (in pos_receipts AND pos_receipt_driver_payments) -> SKIP heavy children
    # 7002 = old + partial (in pos_receipts ONLY, missing driver_payments) -> SELF-HEAL (fetch!)
    # 7003 = recent (<=2d) + complete -> ALWAYS fetch heavy children
    # 7004 = brand new (not in Postgres) -> ALWAYS fetch heavy children
    with sync_writer_conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (%s, %s, %s, 9001, 7701, 0, 0, 0, FALSE, FALSE, NOW());
            """,
            [
                (7001, old_dt, old_day),
                (7002, old_dt, old_day),
                (7003, recent_dt, recent_day),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_driver_payments (
                dr_payment_id, receipt_id, driver_id, dr_payment_date, exptype,
                credit, debit, payment, note, synced_at
            ) VALUES (%s, %s, 9001, %s, 1, 0, 850, 0, 'Lease', NOW());
            """,
            [
                (87001, 7001, old_dt),
                (87003, 7003, recent_dt),
            ],
        )
    sync_writer_conn.commit()

    completed = get_completed_statement_receipt_ids(
        sync_writer_conn, statement_days=45, today_et=today_et
    )
    assert completed == {7001, 7003}
    assert 7002 not in completed  # partial receipt NOT marked complete

    executed: list[tuple[str, list]] = []

    class FakeIncCursor:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=None):
            executed.append((sql, list(params) if params is not None else []))
            if "FROM dbo.EXPTYPE" in sql:
                self._rows = []
            elif "WITH window_drivers AS" in sql:
                self._rows = []
            elif "FROM dbo.RECEIPT WITH (NOLOCK)" in sql:
                self._rows = [
                    (7001, datetime(2026, 12, 19, 10, 0), 9001, 7701, "", 0, 0, 0, 0, None),
                    (7002, datetime(2026, 12, 19, 10, 0), 9001, 7701, "", 0, 0, 0, 0, None),
                    (7003, datetime(2026, 12, 28, 10, 0), 9001, 7701, "", 0, 0, 0, 0, None),
                    (7004, datetime(2026, 12, 24, 10, 0), 9001, 7701, "", 0, 0, 0, 0, None),
                ]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    fetch_statement_data_chunked(
        FakeIncCursor(),
        statement_days=45,
        existing_complete_receipt_ids=completed,
        full_backfill=False,
        today_et=today_et,
    )

    detail_rids = []
    dp_rids = []
    bal_rids = []
    for sql, params in executed:
        if "FROM dbo.RECEIPT_DETAIL" in sql:
            detail_rids.extend(params)
        elif "FROM dbo.DRIVERPAYMENT" in sql:
            dp_rids.extend(params)
        elif "FROM dbo.RECEIPT_BALANCE" in sql:
            bal_rids.extend(params)

    # Lightweight RECEIPT_DETAIL always refreshes ALL 4 rolling-window receipts
    assert detail_rids == [7001, 7002, 7003, 7004]
    # Heavy child tables skip 7001 (complete & >2d), while keeping 7002 (partial), 7003 (<=2d), and 7004 (new)
    assert dp_rids == [7002, 7003, 7004]
    assert bal_rids == [7002, 7003, 7004]

    # With full_backfill=True, all 4 receipts are fetched for heavy child tables
    executed.clear()
    fetch_statement_data_chunked(
        FakeIncCursor(),
        statement_days=45,
        existing_complete_receipt_ids=completed,
        full_backfill=True,
        today_et=today_et,
    )
    dp_rids_full = [p for sql, params in executed if "FROM dbo.DRIVERPAYMENT" in sql for p in params]
    assert dp_rids_full == [7001, 7002, 7003, 7004]


@pytest.mark.django_db
def test_copy_upsert_via_temp_table_dedup_and_idempotent_merge(sync_writer_conn):
    """_copy_upsert_via_temp_table deduplicates PKs before COPY and skips unchanged rows via IS DISTINCT FROM."""
    from sync_worker.sync_pos import (
        _copy_upsert_via_temp_table,
        normalize_pos_receipt_trip_summary_row,
    )

    _clear_statement_mirror_tables(sync_writer_conn)
    ts_utc = datetime(2026, 12, 22, 15, 0, tzinfo=dt_timezone.utc)

    dp_cols = (
        "dr_payment_id",
        "receipt_id",
        "driver_id",
        "dr_payment_date",
        "exptype",
        "credit",
        "debit",
        "payment",
        "note",
    )
    dp_upd = dp_cols[1:]

    # Pass 1: includes duplicate dr_payment_id=910001 -> must NOT raise CardinalityViolation; last row wins!
    rows_pass1 = [
        (910001, 404368, 9001, ts_utc, 1093, Decimal("100.00"), Decimal("0.00"), Decimal("0.00"), "Old"),
        (910001, 404368, 9001, ts_utc, 1093, Decimal("125.50"), Decimal("0.00"), Decimal("0.00"), "Final"),
        (910002, 404368, 9001, ts_utc, 9, Decimal("0.00"), Decimal("37.50"), Decimal("0.00"), "MTA"),
    ]
    with sync_writer_conn.cursor() as cur:
        mod1 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_driver_payments",
            columns=dp_cols,
            pk_columns=("dr_payment_id",),
            update_columns=dp_upd,
            rows=rows_pass1,
        )
    sync_writer_conn.commit()
    assert mod1 == 2

    # Pass 2: identical rows -> 0 rows modified (IS DISTINCT FROM prevents WAL bloat)
    with sync_writer_conn.cursor() as cur:
        mod2 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_driver_payments",
            columns=dp_cols,
            pk_columns=("dr_payment_id",),
            update_columns=dp_upd,
            rows=rows_pass1[1:],
        )
    sync_writer_conn.commit()
    assert mod2 == 0

    # Pass 3: mutate 1 row -> exactly 1 row modified
    rows_pass3 = [
        (910001, 404368, 9001, ts_utc, 1093, Decimal("130.00"), Decimal("0.00"), Decimal("0.00"), "Final"),
        (910002, 404368, 9001, ts_utc, 9, Decimal("0.00"), Decimal("37.50"), Decimal("0.00"), "MTA"),
    ]
    with sync_writer_conn.cursor() as cur:
        mod3 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_driver_payments",
            columns=dp_cols,
            pk_columns=("dr_payment_id",),
            update_columns=dp_upd,
            rows=rows_pass3,
        )
        cur.execute(
            "SELECT credit, note FROM pos_mirror.pos_receipt_driver_payments WHERE dr_payment_id = 910001;"
        )
        val_credit, val_note = cur.fetchone()
    sync_writer_conn.commit()
    assert mod3 == 1
    assert val_credit == Decimal("130.00")
    assert val_note == "Final"

    # Also test pos_receipt_trip_summary deduplication + idempotent merge
    trip_cols = (
        "summary_key",
        "receipt_id",
        "dr_payment_id",
        "driver_id",
        "driver_lic",
        "total_trip_count",
        "cash_trip_count",
        "cash_total",
        "mta_tax",
        "imp_surcharge",
        "congestion_surcharge",
        "crz_fee",
        "airport_fee",
        "min_pick_time",
        "max_drop_time",
    )
    t_row_a = normalize_pos_receipt_trip_summary_row(
        (910002, 9001, "5511001", 75, 14, Decimal("210.00"), Decimal("37.50"), Decimal("75.00"), Decimal("180.00"), Decimal("41.00"), Decimal("15.00"), datetime(2026, 12, 15, 6, 0), datetime(2026, 12, 21, 23, 30)),
        receipt_id=404368,
    )
    t_row_dup = normalize_pos_receipt_trip_summary_row(
        (910002, 9001, "5511001", 75, 14, Decimal("215.00"), Decimal("37.50"), Decimal("75.00"), Decimal("180.00"), Decimal("41.00"), Decimal("15.00"), datetime(2026, 12, 15, 6, 0), datetime(2026, 12, 21, 23, 30)),
        receipt_id=404368,
    )
    assert t_row_a[0] == t_row_dup[0]  # Same deterministic composite summary_key
    with sync_writer_conn.cursor() as cur:
        tmod1 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_trip_summary",
            columns=trip_cols,
            pk_columns=("summary_key",),
            update_columns=trip_cols[1:],
            rows=[t_row_a, t_row_dup],
        )
        tmod2 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_trip_summary",
            columns=trip_cols,
            pk_columns=("summary_key",),
            update_columns=trip_cols[1:],
            rows=[t_row_dup],
        )
    sync_writer_conn.commit()
    # Also test pos_receipt_trips single-pass deduplication + summary aggregation + idempotent COPY upsert
    from sync_worker.sync_pos import (
        build_trip_summaries_from_trips,
        normalize_pos_receipt_trip_row,
    )

    tr_raw_a = (
        990001, 910002, 9001, "5511001", 855394511, 1,
        datetime(2026, 12, 15, 6, 0), datetime(2026, 12, 15, 6, 20),
        Decimal("30.00"), Decimal("5.00"), Decimal("0.00"),
        Decimal("0.50"), Decimal("1.00"), Decimal("2.50"), Decimal("0.75"), Decimal("0.00"),
        Decimal("39.75"),
    )
    tr_raw_dup = (
        990001, 910002, 9001, "5511001", 855394511, 1,
        datetime(2026, 12, 15, 6, 0), datetime(2026, 12, 15, 6, 20),
        Decimal("30.01"), Decimal("5.00"), Decimal("0.00"),
        Decimal("0.50"), Decimal("1.00"), Decimal("2.50"), Decimal("0.75"), Decimal("0.00"),
        Decimal("39.76"),
    )
    tr_raw_cash = (
        990002, 910002, 9001, "5511001", 855394512, 0,
        datetime(2026, 12, 15, 7, 0), datetime(2026, 12, 15, 7, 15),
        Decimal("18.00"), Decimal("0.00"), Decimal("0.00"),
        Decimal("0.50"), Decimal("1.00"), Decimal("2.50"), Decimal("0.75"), Decimal("0.00"),
        Decimal("22.75"),
    )
    pg_a, pick_a = normalize_pos_receipt_trip_row(tr_raw_a, receipt_id=404368)
    pg_dup, pick_dup = normalize_pos_receipt_trip_row(tr_raw_dup, receipt_id=404368)
    pg_cash, pick_cash = normalize_pos_receipt_trip_row(tr_raw_cash, receipt_id=404368)
    agg_sums = build_trip_summaries_from_trips([(pg_dup, pick_dup), (pg_cash, pick_cash)])
    assert len(agg_sums) == 1
    assert agg_sums[0][5] == 2  # total_trip_count
    assert agg_sums[0][6] == 1  # cash_trip_count
    assert agg_sums[0][7] == Decimal("22.75")  # cash_total
    assert agg_sums[0][8] == Decimal("1.00")   # mta_tax

    per_trip_cols = (
        "triplog_id", "receipt_id", "dr_payment_id", "driver_id", "driver_lic",
        "trip_num", "trip_type", "drop_time", "fare", "tips", "tolls",
        "mta_tax", "imp_surcharge", "congestion_surcharge", "crz_fee", "airport_fee", "amount",
    )
    with sync_writer_conn.cursor() as cur:
        pt_mod1 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_trips",
            columns=per_trip_cols,
            pk_columns=("triplog_id",),
            update_columns=per_trip_cols[1:],
            rows=[pg_a, pg_dup, pg_cash],
        )
        pt_mod2 = _copy_upsert_via_temp_table(
            cur,
            "pos_mirror.pos_receipt_trips",
            columns=per_trip_cols,
            pk_columns=("triplog_id",),
            update_columns=per_trip_cols[1:],
            rows=[pg_dup, pg_cash],
        )
    sync_writer_conn.commit()
    assert pt_mod1 == 2
    assert pt_mod2 == 0
    assert tmod1 == 1
    assert tmod2 == 0

