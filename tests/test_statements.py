"""Comprehensive verification suite for Weekly Driver & Medallion Statements (apps/statements/)."""

from __future__ import annotations

import json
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
from apps.statements.email_services import run_scheduled_statement_dispatch
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings
from apps.statements.pdf_builder import render_statement_pdf
from apps.statements.services import build_statement_payload, reconcile_statements

EASTERN_TZ = ZoneInfo("America/New_York")


def _extract_pdf_streams_text(pdf_bytes: bytes) -> str:
    """Decompress FlateDecode PDF streams to inspect rendered text tokens cleanly in tests."""
    chunks: list[str] = [pdf_bytes.decode("latin-1", errors="ignore")]
    idx = 0
    while True:
        start = pdf_bytes.find(b"stream", idx)
        if start == -1:
            break
        start += 6
        if pdf_bytes[start : start + 2] == b"\r\n":
            start += 2
        elif pdf_bytes[start : start + 1] == b"\n":
            start += 1
        end = pdf_bytes.find(b"endstream", start)
        if end == -1:
            break
        raw_stream = pdf_bytes[start:end].strip(b"\r\n")
        try:
            chunks.append(zlib.decompress(raw_stream).decode("latin-1", errors="ignore"))
        except zlib.error:
            pass
        idx = end + 9
    return "\n".join(chunks)


def _clear_statement_mirror_tables(sync_writer_conn):
    with sync_writer_conn.cursor() as cur:
        for tbl in (
            "pos_receipt_tickets",
            "pos_receipt_ezpass",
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
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 7701;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (9001, 9002);")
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
        (67, "VIOLATION TICKETS", 67, 67, False, 5, None),
        (1093, "CREDIT CARD EARNINGS", 10, 10, False, 1, None),
        (1099, "NYC TLC TAXES & SURCHARGES", 20, 20, False, 2, None),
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
            tr_dt = receipt_dt - timedelta(hours=idx + 1)
            cc_rows.append(
                (
                    600001 + idx,
                    500001,
                    404368,
                    tr_dt,
                    f"4111****{1000 + idx}",
                    "5K21",
                    "Regular CC Trip",
                    amt,
                    amt,
                    Decimal("0.00"),
                    9001,
                    7701,
                    1,
                    "5511001",
                    f"TRP{800001 + idx}",
                    "OK1234",
                    False,
                    "",
                    Decimal("0.00"),
                    Decimal("0.00"),
                )
            )
        # 1 Curb credit with DRPROFLIC='0' and cctype_id=10, trip_num='855394511', $39.76
        cc_rows.append(
            (
                600999,
                500001,
                404368,
                receipt_dt - timedelta(days=2),
                "XCURB99",
                "5K21",
                "Curb Promo / Adjustment Credit",
                Decimal("39.76"),
                Decimal("39.76"),
                Decimal("0.00"),
                0,  # driver_id=0 -> falls back to dp.driver_id (9001)
                7701,
                10,
                "0",  # DRPROFLIC='0' MUST NOT be filtered out!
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

        # Trip summary with exact taxes summing to $348.50 + Cash trips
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
                75, 14, 210.00,
                37.50, 75.00, 180.00, 41.00, 15.00,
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
    """Exact Statement #404368 fixture: $0.00 diff, DRPROFLIC=0 Curb Credit $39.76, valid Typst PDF."""
    _seed_statement_404368(sync_writer_conn)

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["skipped"] is False
    assert res["matched"] == 1
    assert res["held"] == 0

    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")
    assert rec.cc_trips_total == Decimal("1707.49")
    assert rec.curb_credits_total == Decimal("39.76")
    assert rec.cc_earnings_total == Decimal("1747.25")
    assert rec.total_charges == Decimal("1222.75")
    assert rec.payment_amount == Decimal("-524.50")
    assert rec.ending_balance == Decimal("0.00")

    payload = build_statement_payload(404368, driver_id=9001, role="PRIMARY")
    assert payload is not None
    assert payload["bridge"]["cc_trips_total"] == "1707.49"
    assert payload["bridge"]["curb_credits_total"] == "39.76"
    assert payload["bridge"]["cc_earnings_total"] == "1747.25"
    assert len(payload["curb_credits"]) == 1
    assert payload["curb_credits"][0]["ref_num"] == "855394511"
    assert payload["curb_credits"][0]["amount"] == "39.76"
    assert payload["hero"]["amount_display"] == "+$524.50"
    assert payload["compliance"]["driver_tlc_exp"] == "Mar 31, 2027"
    assert "12:00:00" not in json.dumps(payload)

    pdf_bytes = render_statement_pdf(payload, role="PRIMARY")
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 5000


@pytest.mark.django_db
def test_previous_balance_partitioned_by_taxi_and_driver_only(sync_writer_conn):
    """Previous Balance uses (TAXIID, DRIVERID) boundary receipt and never inherits another medallion's balance."""
    _seed_statement_404368(sync_writer_conn)
    prior_same_dt = datetime(2026, 12, 15, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)
    prior_other_med_dt = datetime(2026, 12, 18, 10, 0, tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc)

    with sync_writer_conn.cursor() as cur:
        # Prior receipt on a DIFFERENT medallion (taxi_id=8888) for the SAME driver (9001): balance = +$999.00
        # MUST be ignored for taxi_id=7701!
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404100, %s, '2026-12-18', 9001, 8888,
                999.00, 0.00, 0.00, FALSE, TRUE, NOW()
            );
            """,
            (prior_other_med_dt,),
        )
        # Prior boundary receipt on SAME (taxi_id=7701, driver_id=9001): balance = +$100.00
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipts (
                receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                balance, payment, loan_balance, arch, is_boundary_only, synced_at
            ) VALUES (
                404050, %s, '2026-12-15', 9001, 7701,
                100.00, 0.00, 0.00, FALSE, TRUE, NOW()
            );
            """,
            (prior_same_dt,),
        )
        # Adjust #404368 payment from -524.50 to -424.50 so Prev(+100) + Net(-524.50) == Pay(-424.50) + End(0)
        cur.execute(
            "UPDATE pos_mirror.pos_receipts SET payment = -424.50 WHERE receipt_id = 404368;"
        )
    sync_writer_conn.commit()

    res = reconcile_statements(send_mismatch_alerts=False)
    assert res["processed"] == 1  # Boundary-only rows must NOT create StatementRecord rows
    assert not StatementRecord.objects.filter(receipt_id__in=[404050, 404100]).exists()

    rec = StatementRecord.objects.get(receipt_id=404368)
    assert rec.previous_balance == Decimal("100.00")
    assert rec.reconciliation_status == StatementRecord.ReconciliationStatus.MATCHED
    assert rec.reconciliation_diff == Decimal("0.00")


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
        # Update receipt payment for added $5.50 toll + $65.00 ticket on dp
        cur.execute(
            "UPDATE pos_mirror.pos_receipt_driver_payments SET debit = 29.75 WHERE dr_payment_id = 500003;"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_receipts SET payment = -454.00 WHERE receipt_id = 404368;"
        )
    sync_writer_conn.commit()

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
    assert "Kept by Driver" in sec_payload["summary"]["cash_note"]
    assert sec_payload["tickets"][0]["reason"] == "Bus Lane Camera Violation"

    # Strict Zero-Leakage assertions on JSON payload
    payload_str = json.dumps(sec_payload)
    for forbidden in (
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
    ):
        assert forbidden not in payload_str, f"Leak detected in Secondary payload: {forbidden}"

    # Compile Secondary Typst PDF & verify rendered PDF text also has ZERO leakage
    sec_pdf = render_statement_pdf(sec_payload, role="SECONDARY")
    assert sec_pdf.startswith(b"%PDF-")
    pdf_text = _extract_pdf_streams_text(sec_pdf)
    for forbidden in (
        "850.00",
        "454.00",
        "524.50",
        "16.79",
        "Marcus",
        "Thorne",
        "5511001",
        "ACH-20261222",
    ):
        assert forbidden not in pdf_text, f"Leak detected in Secondary PDF: {forbidden}"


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
    """Verify ACH_DBATCH DATED/STATUS columns and strict activity-row EXPTYPE child filtering with zero fallback."""
    from sync_worker.sync_pos import (
        SQL_STATEMENTS_RECEIPT_DETAILS_BASE,
        fetch_statement_data_chunked,
    )

    # 1. ACH_DBATCH column names fixed
    assert "ab.DATED AS ach_batch_date" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.STATUS" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "AS ach_status" in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.ACH_DATE" not in SQL_STATEMENTS_RECEIPT_DETAILS_BASE
    assert "ab.ACH_STATUS" not in SQL_STATEMENTS_RECEIPT_DETAILS_BASE

    # 2. Strict EXPTYPE filtering + activity-row-only check (no clearing rows, no all_drp_ids fallback)
    executed_queries: list[tuple[str, list]] = []

    class FakeSqlCursor:
        def __init__(self, dp_rows):
            self._dp_rows = dp_rows
            self._last_results = []

        def execute(self, sql, params=None):
            executed_queries.append((sql, list(params) if params is not None else []))
            if "FROM dbo.EXPTYPE" in sql:
                self._last_results = [(1093, "CC", 1, 1, 0, 1, None)]
            elif "WITH window_pairs AS" in sql:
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
        # Clearing-only row for 1093 (credit=0, debit=0, payment!=0) -> MUST be excluded!
        (103, 404368, 9001, datetime(2026, 12, 22, 10, 0), 1093, Decimal("0.00"), Decimal("0.00"), Decimal("-500.00"), ""),
        # MTA TAX activity row (EXPTYPE=9) -> ONLY this goes to TRIPDATA
        (104, 404368, 9001, datetime(2026, 12, 22, 10, 0), 9, Decimal("0.00"), Decimal("37.50"), Decimal("0.00"), "MTA"),
        # Clearing-only row for EXPTYPE=9 -> MUST be excluded!
        (105, 404368, 9001, datetime(2026, 12, 22, 10, 0), 9, Decimal("0.00"), Decimal("0.00"), Decimal("37.50"), ""),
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
    assert by_table["dbo.TRIPDATA"] == [104]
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
            elif "WITH window_pairs AS" in sql:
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
    assert tmod1 == 1
    assert tmod2 == 0

