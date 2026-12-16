import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch
from xml.sax.saxutils import escape as xml_escape

import openpyxl
import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from openpyxl.styles import PatternFill

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import eastern_today
from apps.driver_requests.models import CurbApiSettings
from apps.hack_ups.models import HackUpVehicle
from apps.tif.curb_trips import fetch_cab_trips_range, parse_trips_log11_xml
from apps.tif.importer import import_tif_workbook
from apps.tif.models import (
    TifDailyTripCount,
    TifEnrollment,
    TifPayment,
    TifQuarterRecord,
    TifSettings,
)
from apps.tif.services import (
    commit_ach_payments,
    compute_tif_forecast,
    generate_enrollment_quarters,
    handle_hack_up_completed,
    is_wav_model,
    parse_ach_payment_rows,
    rollup_quarter_trips_and_statuses,
    set_owner_direct_override,
    sync_tif_enrollments_from_bekmans,
    sync_tif_trips,
)


def _make_user(username: str, role: str, *, modules: list[str] | None = None) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    grant_finance = role == "Admin" or ("tif" in (modules or []))
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=False,
        is_superuser=False,
        has_finance_access=grant_finance,
    )
    user.groups.add(group)
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["tif", "contracts", "driver_audit", "savings", "hack_ups", "balances", "check_ins", "driver_requests", "sms"]
        if role == "Admin" and modules is None
        else (modules or [])
    )
    for key in keys:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": level},
        )
    return user


def _configure_curb() -> CurbApiSettings:
    cfg = CurbApiSettings.get_solo()
    cfg.is_enabled = True
    cfg.endpoint_url = "https://api.taxitronic.org/VTS_SERVICE/Taxi_Service.asmx"
    cfg.user_id = "curb_user"
    cfg.merchant = "TEST_MERCHANT"
    cfg.set_password("CurbSecret#123")
    cfg.save()
    return cfg


def _trips_soap_response(inner_trips_xml: str, status_code: int = 200) -> MagicMock:
    escaped = xml_escape(inner_trips_xml)
    soap = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        '<GET_TRIPS_LOG11Response xmlns="https://www.taxitronic.org/VTS_SERVICE/">'
        f"<GET_TRIPS_LOG11Result>{escaped}</GET_TRIPS_LOG11Result>"
        "</GET_TRIPS_LOG11Response>"
        "</soap:Body>"
        "</soap:Envelope>"
    )
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = soap
    return resp


# ============================================================================
# 1. WAV Detection, Hack-Up Auto-Integration, Email Deduplication & Re-Hack
# ============================================================================

@pytest.mark.django_db
def test_wav_detection_and_hack_up_auto_creates_tif_with_email_and_smtp_fault_tolerance(client):
    cfg = TifSettings.get_solo()
    cfg.app_email_enabled = True
    cfg.app_notification_recipients = "tif-ops@qmltaxi.com, billing@qmltaxi.com"
    cfg.save()

    assert is_wav_model("2026 Toyota Sienna Hybrid", cfg) is True
    assert is_wav_model("FORD TRANSIT CONNECT", cfg) is True
    assert is_wav_model("nissan nv200", cfg) is True
    assert is_wav_model("2026 Toyota Camry", cfg) is False
    assert is_wav_model("RAV4", cfg) is False

    ops = _make_user("tif_ops_hu", "Operations", modules=["hack_ups", "tif"])
    client.force_login(ops)

    # 1. Non-WAV completing Hack-Up does NOT create TifEnrollment
    camry = HackUpVehicle.objects.create(
        medallion_no="1C01",
        vehicle_type=HackUpVehicle.VehicleType.HYB,
        vehicle_model="CAMRY",
        vin="VIN_CAMRY_001",
        hack_up=False,
    )
    with patch("apps.tif.services.send_configured_email") as mock_email:
        resp = client.post(
            reverse("hack_ups:toggle_milestone", args=[camry.pk, "hack_up"]),
            {"value": "true"},
        )
        assert resp.status_code == 302
        assert not TifEnrollment.objects.filter(medallion_no="1C01").exists()
        mock_email.assert_not_called()

    # 2. WAV (Sienna) completing Hack-Up creates TifEnrollment + 16 quarters + sends 1 email
    sienna = HackUpVehicle.objects.create(
        medallion_no="9W01",
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_year=2026,
        vehicle_model="SIENNA",
        vin="5TDYRKEC0TS000001",
        hack_up=False,
    )
    with patch("apps.tif.services.send_configured_email", return_value=1) as mock_email:
        resp2 = client.post(
            reverse("hack_ups:toggle_milestone", args=[sienna.pk, "hack_up"]),
            {"value": "true"},
        )
        assert resp2.status_code == 302
        mock_email.assert_called_once()
        subject = mock_email.call_args.kwargs["subject"]
        assert "Medallion 9W01" in subject
        assert mock_email.call_args.kwargs["recipients"] == ["tif-ops@qmltaxi.com", "billing@qmltaxi.com"]

    enr = TifEnrollment.objects.get(hack_up=sienna)
    assert enr.medallion_no == "9W01"
    assert enr.status == TifEnrollment.Status.PENDING_APP
    assert enr.expiration_date == enr.initial_hack_up_date + timedelta(days=1462)
    assert enr.application_email_sent_at is not None
    assert enr.quarters.count() == 16

    # Re-triggering handle_hack_up_completed is strictly idempotent (no duplicate, no 2nd email)
    sienna.refresh_from_db()
    with patch("apps.tif.services.send_configured_email", return_value=1) as mock_email2:
        again = handle_hack_up_completed(sienna, actor=ops)
        assert again.pk == enr.pk
        assert TifEnrollment.objects.filter(medallion_no="9W01").count() == 1
        mock_email2.assert_not_called()

    # 3. SMTP outage MUST NOT break Hack-Up save or roll back TifEnrollment
    transit = HackUpVehicle.objects.create(
        medallion_no="9W02",
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_model="TRANSIT",
        vin="1FMZK1YM0TKA00002",
        hack_up=False,
    )
    with patch("apps.tif.services.send_configured_email", side_effect=RuntimeError("SMTP down")):
        resp3 = client.post(
            reverse("hack_ups:toggle_milestone", args=[transit.pk, "hack_up"]),
            {"value": "true"},
        )
        assert resp3.status_code == 302

    transit.refresh_from_db()
    assert transit.hack_up is True
    enr2 = TifEnrollment.objects.get(hack_up=transit)
    assert enr2.application_email_sent_at is None
    assert enr2.quarters.count() == 16


@pytest.mark.django_db
def test_rehack_closes_prior_enrollment_and_opens_fresh_16_quarters():
    old_enr = TifEnrollment.objects.create(
        medallion_no="8R10",
        vehicle_model="2022 SIENNA",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2024, 1, 15),
    )
    generate_enrollment_quarters(old_enr)
    # Mark Q1 2024 as PAID; future quarters should become NOT_EXPECTED when re-hacked in 2026
    q1_2024 = old_enr.quarters.get(year=2024, quarter=1)
    q1_2024.status = TifQuarterRecord.Status.PAID
    q1_2024.paid_amount = Decimal("625.00")
    q1_2024.save()

    new_hu = HackUpVehicle.objects.create(
        medallion_no="8R10",
        hack_type=HackUpVehicle.HackType.RE_HACK,
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_year=2026,
        vehicle_model="SIENNA",
        vin="5TDYRKEC0TS999999",
        hack_up=True,
        hack_up_date=date(2026, 4, 10),
    )
    with patch("apps.tif.services.send_configured_email", return_value=1):
        new_enr = handle_hack_up_completed(new_hu)

    old_enr.refresh_from_db()
    assert old_enr.status == TifEnrollment.Status.REMOVED
    assert old_enr.removed_date == date(2026, 4, 10)
    # Historical PAID quarter stays PAID; future unpaid quarters become NOT_EXPECTED
    assert old_enr.quarters.get(year=2024, quarter=1).status == TifQuarterRecord.Status.PAID
    assert old_enr.quarters.get(year=2026, quarter=3).status == TifQuarterRecord.Status.NOT_EXPECTED

    assert new_enr.pk != old_enr.pk
    assert new_enr.status == TifEnrollment.Status.PENDING_APP
    assert new_enr.quarters.count() == 16
    assert new_enr.quarters.first().year == 2026
    assert new_enr.quarters.first().quarter == 2


# ============================================================================
# 2. Curb GET_TRIPS_LOG11 Parser, Deduplication, 111333 Filter & 4900 Bisect
# ============================================================================

@pytest.mark.django_db
def test_curb_get_trips_log11_parsing_imptax_dedup_ignore_111333_and_auto_bisect():
    cfg = _configure_curb()

    # 1. Sample XML parsing:
    #    - T1 (IMPTAX=1.0000, dup -> counted once)
    #    - T2 (IMPTAX=1.0000 -> counted)
    #    - T3 (DRIVER=111333, IMPTAX=1.0000 -> excluded)
    #    - T_ZERO (IMPTAX=0.0000 -> excluded!)
    #    - T_MISSING (no IMPTAX attribute -> excluded!)
    #    - T4 (IMPTAX=1.0000 on 10/02 -> counted)
    #    - T5 (IMPTAX=1.0000 on 10/03 -> out of exclusive range)
    sample_xml = (
        "<TRIPS>"
        '<RECORD ID="T1" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/01/2026 08:15:00" />'
        '<RECORD ID="T1" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/01/2026 08:15:00" />'
        '<RECORD ID="T2" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/01/2026 14:20:00" />'
        '<RECORD ID="T3" CABNUMBER="8B71" DRIVER="111333" IMPTAX="1.0000" START_DATE="10/01/2026 16:00:00" />'
        '<RECORD ID="T_ZERO" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="0.0000" START_DATE="10/01/2026 17:00:00" />'
        '<RECORD ID="T_MISSING" CABNUMBER="8B71" DRIVER="5318178" START_DATE="10/01/2026 18:00:00" />'
        '<RECORD ID="T4" CABNUMBER="8B71" DRIVER="5431814" IMPTAX="1.0000" START_DATE="10/02/2026 09:00:00" />'
        '<RECORD ID="T5" CABNUMBER="8B71" DRIVER="5431814" IMPTAX="1.0000" START_DATE="10/03/2026 00:05:00" />'
        "</TRIPS>"
    )
    ok, recs, err = parse_trips_log11_xml(sample_xml)
    assert ok is True and err == "" and len(recs) == 8

    with patch("apps.tif.curb_trips.requests.post") as mock_post:
        mock_post.return_value = _trips_soap_response(sample_xml)
        res = fetch_cab_trips_range("8B71", date(2026, 10, 1), date(2026, 10, 3), settings_obj=cfg)

    assert res["ok"] is True
    # 10/01: T1 (deduped) + T2 = 2 (T3 ignored 111333, T_ZERO skipped IMPTAX=0, T_MISSING skipped); 10/02: T4 = 1
    assert res["daily_counts"] == {date(2026, 10, 1): 2, date(2026, 10, 2): 1}

    # 2. Auto-bisect when >= 4,900 rows returned on initial 4-day range
    big_xml = "<TRIPS>" + "".join(
        f'<RECORD ID="B{i}" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/01/2026 08:00:00" />'
        for i in range(4900)
    ) + "</TRIPS>"
    left_xml = (
        "<TRIPS>"
        '<RECORD ID="L1" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/01/2026 09:00:00" />'
        '<RECORD ID="SHARED" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/02/2026 23:59:00" />'
        "</TRIPS>"
    )
    right_xml = (
        "<TRIPS>"
        '<RECORD ID="SHARED" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/02/2026 23:59:00" />'
        '<RECORD ID="R1" CABNUMBER="8B71" DRIVER="5318178" IMPTAX="1.0000" START_DATE="10/03/2026 11:00:00" />'
        "</TRIPS>"
    )
    with patch("apps.tif.curb_trips.requests.post") as mock_post:
        mock_post.side_effect = [
            _trips_soap_response(big_xml),
            _trips_soap_response(left_xml),
            _trips_soap_response(right_xml),
        ]
        bisected = fetch_cab_trips_range("8B71", date(2026, 10, 1), date(2026, 10, 5), settings_obj=cfg)

    assert bisected["ok"] is True
    assert mock_post.call_count == 3
    # SHARED is deduplicated across bisect halves!
    assert bisected["daily_counts"] == {
        date(2026, 10, 1): 1,
        date(2026, 10, 2): 1,
        date(2026, 10, 3): 1,
    }


# ============================================================================
# 3. Quarter Trip Rollup (749 Short vs 750 Pending vs Grace Period Missing)
# ============================================================================

@pytest.mark.django_db
def test_quarter_rollup_749_short_750_pending_and_grace_period_missing():
    enr_short = TifEnrollment.objects.create(
        medallion_no="3T01",
        vehicle_model="SIENNA",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 5),
    )
    generate_enrollment_quarters(enr_short)

    enr_ok = TifEnrollment.objects.create(
        medallion_no="3T02",
        vehicle_model="SIENNA",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 5),
    )
    generate_enrollment_quarters(enr_ok)

    # Q1 2026 closes 2026-03-31
    TifDailyTripCount.objects.create(medallion_no="3T01", trip_date=date(2026, 2, 10), trip_count=749)
    TifDailyTripCount.objects.create(medallion_no="3T02", trip_date=date(2026, 2, 10), trip_count=750)

    # 30 days after Q1 close (2026-04-30): 749 -> SHORT_TRIPS, 750 -> PENDING_PAYOUT (< 75d grace)
    rollup_quarter_trips_and_statuses(today=date(2026, 4, 30))
    q_short = enr_short.quarters.get(year=2026, quarter=1)
    q_ok = enr_ok.quarters.get(year=2026, quarter=1)
    assert q_short.curb_trip_count == 749
    assert q_short.status == TifQuarterRecord.Status.SHORT_TRIPS
    assert q_ok.curb_trip_count == 750
    assert q_ok.status == TifQuarterRecord.Status.PENDING_PAYOUT

    # 80 days after Q1 close (2026-06-19 >= 75d grace): 750 unpaid -> MISSING_PAYMENT
    rollup_quarter_trips_and_statuses(today=date(2026, 6, 19))
    q_ok.refresh_from_db()
    assert q_ok.status == TifQuarterRecord.Status.MISSING_PAYMENT


# ============================================================================
# 4. Bank ACH Batch Parsing, Classification, Duplicates & Quarter Reconcile
# ============================================================================

@pytest.mark.django_db
def test_ach_batch_parse_classify_duplicates_post_and_reconcile_quarter():
    enr_hu = TifEnrollment.objects.create(
        medallion_no="5A01",
        vehicle_model="SIENNA",
        status=TifEnrollment.Status.APP_SENT,
        initial_hack_up_date=date(2026, 1, 10),
    )
    generate_enrollment_quarters(enr_hu)

    enr_ops = TifEnrollment.objects.create(
        medallion_no="5A02",
        vehicle_model="SIENNA",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 10),
        expected_quarterly_rate=Decimal("1000.00"),
    )
    generate_enrollment_quarters(enr_ops)

    # Two unpaid medallions in Q1 2026: 5A03 has 800 trips (-> MISSING_PAYMENT), 5A04 has 500 trips (-> SHORT_TRIPS)
    enr_miss = TifEnrollment.objects.create(
        medallion_no="5A03",
        vehicle_model="TRANSIT",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 10),
    )
    generate_enrollment_quarters(enr_miss)
    q_miss = enr_miss.quarters.get(year=2026, quarter=1)
    q_miss.curb_trip_count = 800
    q_miss.save()

    enr_short = TifEnrollment.objects.create(
        medallion_no="5A04",
        vehicle_model="NV200",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 10),
    )
    generate_enrollment_quarters(enr_short)
    q_short = enr_short.quarters.get(year=2026, quarter=1)
    q_short.curb_trip_count = 500
    q_short.save()

    raw_ach = "\n".join(
        [
            "Date,Medallion,Amount",
            "04/20/2026,5A01,\"$20,000.00\"",
            "2026-04-20,5A02,$1,000.00",
            "2026-04-20,5A01,$625.00",
            "2026-04-20,9Z99,$1,250.00",
        ]
    )
    parsed = parse_ach_payment_rows(raw_ach)
    assert len(parsed) == 4
    assert parsed[0]["payment_type"] == TifPayment.PaymentType.HACK_UP
    assert parsed[1]["payment_type"] == TifPayment.PaymentType.OPERATIONAL
    assert parsed[2]["payment_type"] == TifPayment.PaymentType.OPERATIONAL
    assert parsed[3]["payment_type"] == TifPayment.PaymentType.OPERATIONAL
    assert parsed[3]["is_matched"] is False

    res = commit_ach_payments(
        parsed,
        default_year=2026,
        default_quarter=1,
        reconcile_quarter=True,
        bank_reference="ACH-2026-Q1",
    )
    assert res["posted_count"] == 4
    assert res["hack_up_count"] == 1
    assert res["operational_count"] == 3
    assert res["reconciled_missing"] == 1
    assert res["reconciled_short"] == 1

    enr_hu.refresh_from_db()
    assert enr_hu.status == TifEnrollment.Status.ACTIVE
    assert enr_hu.hack_up_paid_amount == Decimal("20000.00")
    assert enr_hu.quarters.get(year=2026, quarter=1).status == TifQuarterRecord.Status.PAID
    assert enr_ops.quarters.get(year=2026, quarter=1).paid_amount == Decimal("1000.00")

    q_miss.refresh_from_db()
    q_short.refresh_from_db()
    assert q_miss.status == TifQuarterRecord.Status.MISSING_PAYMENT
    assert q_short.status == TifQuarterRecord.Status.SHORT_TRIPS

    # Re-parsing same rows now detects duplicates cleanly
    parsed_again = parse_ach_payment_rows(raw_ach)
    assert all(r["is_duplicate"] for r in parsed_again)


# ============================================================================
# 5. Forecast Math (ALL_ACTIVE vs WAV_ONLY, 25% Miss Haircut & Exclusions)
# ============================================================================

@pytest.mark.django_db
def test_tif_forecast_math_all_active_wav_only_and_exclusions(sync_writer_conn):
    # Ensure exact known active PosMedallion count = 70 for clean math (70 * 10% = 7, 70 / 7 = 10 -> 17 hack-ups * $20,000 = $340,000)
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 99001 AND 99099;")
        cur.execute("SELECT COUNT(DISTINCT medallion_no) FROM pos_mirror.pos_medallions WHERE status_id = 0 OR UPPER(status) = 'ACTIVE';")
        existing_active = cur.fetchone()[0]
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (taxi_id, medallion_no, status_id, status, owner_id, owner_name, synced_at)
            VALUES (%s, %s, 0, 'ACTIVE', 99000, 'Forecast LLC', NOW());
            """,
            [(99001 + i, f"FC{i:02d}") for i in range(14)],
        )
    sync_writer_conn.commit()

    try:
        expected_all_active = existing_active + 14

        # 2 Active eligible WAVs + 1 Owner Direct + 1 Removed (all starting Q1 2026)
        e1 = TifEnrollment.objects.create(
            medallion_no="FC01", status=TifEnrollment.Status.ACTIVE,
            initial_hack_up_date=date(2026, 1, 1), expected_quarterly_rate=Decimal("1000.00"),
        )
        generate_enrollment_quarters(e1)
        # Q1 PAID ($1,000), Q2 SHORT_TRIPS (excluded!), Q3 UPCOMING ($1,000), Q4 UPCOMING ($1,000)
        q1 = e1.quarters.get(year=2026, quarter=1)
        q1.status = TifQuarterRecord.Status.PAID
        q1.paid_amount = Decimal("1000.00")
        q1.save()
        q2 = e1.quarters.get(year=2026, quarter=2)
        q2.status = TifQuarterRecord.Status.SHORT_TRIPS
        q2.save()

        e2 = TifEnrollment.objects.create(
            medallion_no="FC02", status=TifEnrollment.Status.ACTIVE,
            initial_hack_up_date=date(2026, 1, 1), expected_quarterly_rate=Decimal("625.00"),
        )
        generate_enrollment_quarters(e2)
        # All 4 quarters UPCOMING -> $2,500 gross

        e_owner = TifEnrollment.objects.create(
            medallion_no="FC03", status=TifEnrollment.Status.OWNER_DIRECT,
            initial_hack_up_date=date(2026, 1, 1), expected_quarterly_rate=Decimal("1000.00"),
        )
        generate_enrollment_quarters(e_owner)

        e_rem = TifEnrollment.objects.create(
            medallion_no="FC04", status=TifEnrollment.Status.REMOVED,
            initial_hack_up_date=date(2026, 1, 1), expected_quarterly_rate=Decimal("1000.00"),
        )
        generate_enrollment_quarters(e_rem)

        # ALL_ACTIVE forecast
        f_all = compute_tif_forecast(
            year=2026,
            miss_rate_pct=Decimal("25.00"),
            growth_rate_pct=Decimal("10.00"),
            retirement_years=Decimal("7.00"),
            fleet_scope="ALL_ACTIVE",
        )
        assert f_all["current_cars"] == expected_all_active
        expected_growth = (Decimal(expected_all_active) * Decimal("0.10")).quantize(Decimal("0.01"))
        expected_retiring = (Decimal(expected_all_active) / Decimal("7.00")).quantize(Decimal("0.01"))
        assert f_all["forecast_hack_up_cars"] == expected_growth + expected_retiring
        # Remaining gross: e1 (Q3+Q4 = $2,000) + e2 (Q1..Q4 = $2,500) = $4,500 (OWNER_DIRECT, REMOVED, SHORT_TRIPS excluded!)
        assert f_all["ytd_operational_paid"] == Decimal("1000.00")
        assert f_all["remaining_expected_gross"] == Decimal("4500.00")
        # 25% miss -> 75% realization = $3,375.00
        assert f_all["remaining_expected_net"] == Decimal("3375.00")
        assert f_all["forecast_operational_income"] == Decimal("4375.00")

        # WAV_ONLY forecast: current_cars = 2 (e1, e2 only; excludes OWNER_DIRECT & REMOVED)
        f_wav = compute_tif_forecast(
            year=2026,
            miss_rate_pct=Decimal("25.00"),
            growth_rate_pct=Decimal("10.00"),
            retirement_years=Decimal("7.00"),
            fleet_scope="WAV_ONLY",
        )
        assert f_wav["current_cars"] == 2
        assert f_wav["growth_cars"] == Decimal("0.20")
        assert f_wav["retiring_cars"] == Decimal("0.29")
        assert f_wav["forecast_hack_up_cars"] == Decimal("0.49")
        assert f_wav["forecast_hack_up_income"] == Decimal("9800.00")
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 99001 AND 99099;")
        sync_writer_conn.commit()


# ============================================================================
# 6. RBAC, Admin Settings, Trip Override Guard & Management Command
# ============================================================================

@pytest.mark.django_db
def test_tif_rbac_settings_and_management_command(client, seeded_pos_mirror):
    admin = _make_user("tif_admin_rbac", "Admin", modules=["tif"])
    ops = _make_user("tif_ops_rbac", "Operations", modules=["tif"])
    ro = _make_user("tif_ro_rbac", "Read-Only", modules=["tif"])
    no_access = _make_user("tif_no_access", "Operations", modules=["contracts"])

    # Use active WAV medallion 2B14 from seeded_pos_mirror so auto-sync keeps it active
    enr = TifEnrollment.objects.create(
        medallion_no="2B14",
        vin="5TDKRKEC8PS100102",
        vehicle_model="2023 TOYOTA SIENNA",
        status=TifEnrollment.Status.PENDING_APP,
        initial_hack_up_date=date(2026, 1, 5),
    )
    q1 = enr.quarters.first()
    pay = TifPayment.objects.create(
        payment_date=date(2026, 2, 1),
        medallion_no="2B14",
        amount=Decimal("625.00"),
        payment_type=TifPayment.PaymentType.OPERATIONAL,
        quarter_year=2026,
        quarter_num=1,
        enrollment=enr,
        quarter_record=q1,
    )

    # 1. Unauthorized staff without tif module gets 403 everywhere and no sidebar link
    client.force_login(no_access)
    assert client.get(reverse("tif:dashboard")).status_code == 403
    assert client.get(reverse("tif:enrollment_detail", args=[enr.pk])).status_code == 403
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403
    assert "/ops/tif/" not in client.get(reverse("ops_dashboard")).content.decode("utf-8")

    # 2. Read-Only can view all tabs & export CSV, gets 403 on all POST actions
    client.force_login(ro)
    for tab in ("tracker", "trips", "payments", "forecast"):
        assert client.get(reverse("tif:dashboard"), {"tab": tab}).status_code == 200
    assert client.get(reverse("tif:enrollment_detail", args=[enr.pk])).status_code == 200
    assert client.get(reverse("tif:export_tracker")).status_code == 200
    assert client.get(reverse("tif:export_payments")).status_code == 200
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403

    assert client.post(reverse("tif:sync_wavs")).status_code == 403
    assert client.post(reverse("tif:confirm_hack_up_paid", args=[enr.pk])).status_code == 403
    assert client.post(reverse("tif:mark_app_sent", args=[enr.pk])).status_code == 403
    assert client.post(reverse("tif:quarter_update", args=[q1.pk]), {"status": "PAID"}).status_code == 403
    assert client.post(reverse("tif:sync_trips"), {"quarter": "2026Q1"}).status_code == 403
    assert client.post(reverse("tif:payment_single"), {"medallion_no": "2B14"}).status_code == 403
    assert client.post(reverse("tif:forecast_save_defaults"), {"miss_rate_pct": "20"}).status_code == 403
    assert client.post(reverse("tif:enrollment_delete", args=[enr.pk])).status_code == 403

    # 3. Operations can sync WAVs, mark app sent, update quarter status (but NOT trip_count_override), gets 403 on settings & deletes
    client.force_login(ops)
    assert client.post(reverse("tif:sync_wavs")).status_code == 302
    assert client.post(reverse("tif:mark_app_sent", args=[enr.pk])).status_code == 302
    enr.refresh_from_db()
    assert enr.status == TifEnrollment.Status.APP_SENT

    assert client.post(
        reverse("tif:quarter_update", args=[q1.pk]),
        {"status": "HELD", "paid_amount": "0.00", "trip_count_override": "999", "notes": "Ops check"},
    ).status_code == 302
    q1.refresh_from_db()
    assert q1.status == TifQuarterRecord.Status.HELD
    assert q1.trip_count_override is None  # Admin-only enforced server-side!

    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403
    assert client.post(reverse("tif:enrollment_delete", args=[enr.pk])).status_code == 403
    assert client.post(reverse("tif:payment_delete", args=[pay.pk])).status_code == 403

    # 4. Admin can set trip_count_override, update TIF settings, and delete payments
    client.force_login(admin)
    assert client.post(
        reverse("tif:quarter_update", args=[q1.pk]),
        {"status": "PENDING_PAYOUT", "paid_amount": "0.00", "trip_count_override": "805", "notes": "Admin override"},
    ).status_code == 302
    q1.refresh_from_db()
    assert q1.trip_count_override == 805

    resp_cfg = client.post(
        reverse("tif_settings:tif_settings"),
        {
            "wav_model_keywords": "Sienna, Transit, NV200, Pacifica",
            "auto_create_on_hack_up": "on",
            "app_email_enabled": "on",
            "app_notification_recipients": "tif@qmltaxi.com",
            "default_hack_up_amount": "20000.00",
            "default_quarterly_rate": "625.00",
            "trip_threshold": "750",
            "missing_payment_grace_days": "75",
            "operational_miss_rate_pct": "25.00",
            "estimated_growth_rate_pct": "12.00",
            "retirement_years": "7.00",
            "forecast_fleet_scope": "ALL_ACTIVE",
        },
        follow=True,
    )
    assert resp_cfg.status_code == 200
    assert "Pacifica" in TifSettings.get_solo().get_wav_keywords()
    assert AuditLog.objects.filter(module="tif", action="TIF_SETTINGS_UPDATED", actor=admin).exists()

    # Management command runs cleanly with mocked Curb response
    _configure_curb()
    out = StringIO()
    with patch("apps.tif.curb_trips.requests.post", return_value=_trips_soap_response("<TRIPS/>")):
        call_command("sync_tif_trips", "--days", "2", "--medallion", "2B14", "--workers", "1", stdout=out)
    assert "[OK] TIF trips sync" in out.getvalue()


# ============================================================================
# 7. Operations Scorecard (/ops/) Integration
# ============================================================================

@pytest.mark.django_db
def test_ops_dashboard_tif_card_visibility_and_severity(client, seeded_pos_mirror):
    ops = _make_user("tif_ops_scorecard", "Operations", modules=["tif"])
    client.force_login(ops)
    today_ny = eastern_today()

    # 1. Baseline sync via downstream job imports seeded active WAVs as ACTIVE; TIF Payments card stays hidden!
    sync_tif_enrollments_from_bekmans(send_emails=False)
    resp_clean = client.get(reverse("ops_dashboard"))
    assert resp_clean.status_code == 200
    assert "pending TIF application" not in resp_clean.content.decode("utf-8")
    assert "missing quarterly payment" not in resp_clean.content.decode("utf-8")

    # 2. Pending Application on active WAV 2B14 -> card appears (amber)
    enr = TifEnrollment.objects.get(medallion_no="2B14")
    enr.status = TifEnrollment.Status.PENDING_APP
    enr.initial_hack_up_date = today_ny
    enr.save()
    resp_pending = client.get(reverse("ops_dashboard"))
    html_p = resp_pending.content.decode("utf-8")
    assert "TIF Payments" in html_p
    assert "1 WAV pending TIF application" in html_p
    assert "/ops/tif/?tab=tracker" in html_p

    # 3. Overdue Hack-Up (>60d default) & Missing Quarterly Payment -> shows both lines
    enr.status = TifEnrollment.Status.APP_SENT
    enr.application_sent_date = today_ny - timedelta(days=65)
    enr.save()
    q1 = enr.quarters.first()
    q1.status = TifQuarterRecord.Status.MISSING_PAYMENT
    q1.save()

    resp_red = client.get(reverse("ops_dashboard"))
    html_r = resp_red.content.decode("utf-8")
    assert "1 missing quarterly payment (&gt;=750 trips)" in html_r or "1 missing quarterly payment (>=750 trips)" in html_r
    assert "1 overdue hack-up payout (&gt;60d)" in html_r or "1 overdue hack-up payout (>60d)" in html_r


# ============================================================================
# 8. Bekman's WAV Auto-Population, VIN Re-Hack, Guard & 1-Click Confirmations
# ============================================================================

def _replace_pos_medallions(pg_conn, rows: list[tuple]) -> None:
    """Replace pos_mirror.pos_medallions cleanly for isolated sync tests."""
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions;")
        if rows:
            cur.executemany(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, vin, make_year, maker, model,
                    status_id, status, owner_id, owner_name, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 99100, 'TIF Sync LLC', NOW());
                """,
                rows,
            )
    pg_conn.commit()


@pytest.mark.django_db
def test_bekmans_baseline_sync_ongoing_new_wav_rehack_removal_preserves_and_empty_guard(
    sync_writer_conn,
):
    from sync_worker.seed_mock_pos import seed_mock_pos

    cfg = TifSettings.get_solo()
    cfg.app_email_enabled = True
    cfg.app_notification_recipients = "tif-alerts@qmltaxi.com"
    cfg.save()

    today_ny = eastern_today()
    expired_hu_date = today_ny - timedelta(days=1600)

    try:
        # 1. Baseline sync (0 existing TifEnrollments):
        #    - 1W01: TOYOTA SIENNA (active WAV, no hack-up -> ACTIVE)
        #    - 1W02: FORD TRANSIT (linked completed HackUp > 1462d old -> EXPIRED)
        #    - 1W03: NISSAN NV200 (active WAV -> ACTIVE)
        #    - 1C99: TOYOTA CAMRY (non-WAV -> ignored)
        HackUpVehicle.objects.create(
            medallion_no="1W02",
            vehicle_type=HackUpVehicle.VehicleType.WAV,
            vehicle_model="TRANSIT",
            vin="VIN_1W02_OLD",
            hack_up=True,
            hack_up_date=expired_hu_date,
        )
        _replace_pos_medallions(
            sync_writer_conn,
            [
                (9101, "1W01", "VIN_1W01_A", "2025", "TOYOTA", "SIENNA", 0, "ACTIVE"),
                (9102, "1W02", "VIN_1W02_OLD", "2021", "FORD", "TRANSIT", 0, "ACTIVE"),
                (9103, "1W03", "VIN_1W03_A", "2024", "NISSAN", "NV200", 0, "ACTIVE"),
                (9104, "1C99", "VIN_1C99_A", "2025", "TOYOTA", "CAMRY", 0, "ACTIVE"),
            ],
        )

        with patch("apps.tif.services.send_configured_email", return_value=1) as mock_email:
            base_res = sync_tif_enrollments_from_bekmans(send_emails=True)

        assert base_res["skipped"] is False
        assert base_res["is_baseline"] is True
        assert base_res["active_count"] == 3
        assert base_res["created_count"] == 3
        assert base_res["emails_sent"] == 0
        mock_email.assert_not_called()

        assert not TifEnrollment.objects.filter(medallion_no="1C99").exists()
        enr_1w01 = TifEnrollment.objects.get(medallion_no="1W01")
        enr_1w02 = TifEnrollment.objects.get(medallion_no="1W02")
        enr_1w03 = TifEnrollment.objects.get(medallion_no="1W03")
        assert enr_1w01.status == TifEnrollment.Status.ACTIVE
        assert enr_1w01.initial_hack_up_date is None
        assert enr_1w01.quarters.count() == 0  # waits until initial_hack_up_date is set
        assert enr_1w02.status == TifEnrollment.Status.EXPIRED
        assert enr_1w02.quarters.count() == 16  # hack_up_date was enriched from HackUpVehicle

        # Staff mark 1W01 as OWNER_DIRECT and confirm app/payment on 1W03; give 1W03 a hack-up date
        enr_1w01.status = TifEnrollment.Status.OWNER_DIRECT
        enr_1w01.application_sent_date = date(2026, 2, 1)
        enr_1w01.hack_up_paid_amount = Decimal("20000.00")
        enr_1w01.save()

        enr_1w03.initial_hack_up_date = date(2026, 1, 10)
        enr_1w03.save()
        assert enr_1w03.quarters.count() == 16

        # 2. Ongoing sync:
        #    - 1W01 stays active with same VIN -> OWNER_DIRECT, app_sent, hack_up_paid MUST be preserved
        #    - 1W03 removed from active Bekman's -> marked REMOVED, unpaid UPCOMING quarters -> NOT_EXPECTED
        #    - 1W04 newly added active SIENNA -> created as PENDING_APP + triggers 1 email
        #    - 1W05 created first with VIN_OLD, then VIN changes to VIN_NEW -> old REMOVED, new PENDING_APP
        enr_rehack = TifEnrollment.objects.create(
            medallion_no="1W05",
            vin="VIN_1W05_OLD",
            vehicle_model="2022 TOYOTA SIENNA",
            status=TifEnrollment.Status.ACTIVE,
            initial_hack_up_date=date(2025, 1, 1),
        )
        _replace_pos_medallions(
            sync_writer_conn,
            [
                (9101, "1W01", "VIN_1W01_A", "2025", "TOYOTA", "SIENNA", 0, "ACTIVE"),
                (9102, "1W02", "VIN_1W02_OLD", "2021", "FORD", "TRANSIT", 0, "ACTIVE"),
                (9105, "1W04", "VIN_1W04_NEW", "2026", "TOYOTA", "SIENNA", 0, "ACTIVE"),
                (9106, "1W05", "VIN_1W05_NEW", "2026", "TOYOTA", "SIENNA", 0, "ACTIVE"),
            ],
        )

        with patch("apps.tif.services.send_configured_email", return_value=1) as mock_email2:
            inc_res = sync_tif_enrollments_from_bekmans(send_emails=True)

        assert inc_res["is_baseline"] is False
        assert inc_res["created_count"] == 2  # 1W04 new + 1W05 re-hack
        assert inc_res["removed_count"] == 1  # 1W03 removed
        assert inc_res["rehack_count"] == 1   # 1W05 VIN changed
        assert inc_res["emails_sent"] == 2
        assert mock_email2.call_count == 2

        # Staff confirmations on 1W01 preserved untouched
        enr_1w01.refresh_from_db()
        assert enr_1w01.status == TifEnrollment.Status.OWNER_DIRECT
        assert enr_1w01.application_sent_date == date(2026, 2, 1)
        assert enr_1w01.hack_up_paid_amount == Decimal("20000.00")

        # 1W03 auto-removed and unpaid upcoming quarters -> NOT_EXPECTED
        enr_1w03.refresh_from_db()
        assert enr_1w03.status == TifEnrollment.Status.REMOVED
        assert enr_1w03.quarters.filter(status=TifQuarterRecord.Status.NOT_EXPECTED).count() == 16

        # 1W04 auto-created as PENDING_APP
        enr_1w04 = TifEnrollment.objects.get(medallion_no="1W04")
        assert enr_1w04.status == TifEnrollment.Status.PENDING_APP
        assert enr_1w04.application_email_sent_at is not None

        # 1W05 old cycle REMOVED, fresh cycle PENDING_APP with new VIN
        enr_rehack.refresh_from_db()
        assert enr_rehack.status == TifEnrollment.Status.REMOVED
        new_1w05 = TifEnrollment.objects.filter(medallion_no="1W05", vin="VIN_1W05_NEW").first()
        assert new_1w05 is not None
        assert new_1w05.status == TifEnrollment.Status.PENDING_APP

        # 3. Empty-mirror safety guard: 0 ACTIVE PosMedallions -> aborts cleanly, ZERO removals
        _replace_pos_medallions(sync_writer_conn, [])
        empty_res = sync_tif_enrollments_from_bekmans(send_emails=True)
        assert empty_res["skipped"] is True
        enr_1w04.refresh_from_db()
        assert enr_1w04.status == TifEnrollment.Status.PENDING_APP
    finally:
        _replace_pos_medallions(sync_writer_conn, [])
        seed_mock_pos(sync_writer_conn)


@pytest.mark.django_db
def test_setting_hack_up_date_generates_16_quarters_and_confirm_hack_up_paid_action(client, seeded_pos_mirror):
    ops = _make_user("tif_ops_confirm", "Operations", modules=["tif"])
    client.force_login(ops)

    # Create auto-populated-style enrollment with initial_hack_up_date=None
    enr = TifEnrollment.objects.create(
        medallion_no="2B14",
        vin="5TDKRKEC8PS100102",
        vehicle_model="2023 TOYOTA SIENNA",
        status=TifEnrollment.Status.PENDING_APP,
        initial_hack_up_date=None,
    )
    assert enr.quarters.count() == 0

    # Setting initial_hack_up_date later auto-computes expiration_date (+1462d) and generates 16 quarters
    enr.initial_hack_up_date = date(2026, 2, 15)
    enr.save()
    enr.refresh_from_db()
    assert enr.expiration_date == date(2026, 2, 15) + timedelta(days=1462)
    assert enr.quarters.count() == 16

    # 1-click Confirm Hack-Up Paid posts $20,000 TifPayment and promotes PENDING_APP -> ACTIVE
    resp = client.post(reverse("tif:confirm_hack_up_paid", args=[enr.pk]))
    assert resp.status_code == 302
    enr.refresh_from_db()
    assert enr.status == TifEnrollment.Status.ACTIVE
    assert enr.hack_up_paid_amount == Decimal("20000.00")
    assert enr.hack_up_balance_due == Decimal("0.00")
    assert TifPayment.objects.filter(
        enrollment=enr,
        payment_type=TifPayment.PaymentType.HACK_UP,
        amount=Decimal("20000.00"),
    ).exists()


# ============================================================================
# 9. Admin-Only Owner Direct Override & Full Exclusions
# ============================================================================

@pytest.mark.django_db
def test_owner_direct_override_rbac_exclusions_and_sync_protection(client, seeded_pos_mirror):
    admin = _make_user("tif_admin_od", "Admin", modules=["tif"])
    ops = _make_user("tif_ops_od", "Operations", modules=["tif"])
    ro = _make_user("tif_ro_od", "Read-Only", modules=["tif"])
    _configure_curb()

    # Seed baseline active WAVs from seeded_pos_mirror
    sync_tif_enrollments_from_bekmans(send_emails=False)
    baseline_wav_count = TifEnrollment.objects.filter(
        is_owner_direct_override=False,
        status__in=[
            TifEnrollment.Status.PENDING_APP,
            TifEnrollment.Status.APP_SENT,
            TifEnrollment.Status.ACTIVE,
        ],
    ).count()
    assert baseline_wav_count >= 2
    enr = TifEnrollment.objects.get(medallion_no="2B14")
    enr.status = TifEnrollment.Status.PENDING_APP
    enr.initial_hack_up_date = date(2026, 1, 10)
    enr.save()
    assert enr.quarters.count() == 16
    before_forecast = compute_tif_forecast(year=2026, fleet_scope="WAV_ONLY")

    toggle_url = reverse("tif:toggle_owner_direct", args=[enr.pk])

    # Non-Admins get 403 on toggle-owner-direct AND cannot switch status to OWNER_DIRECT via edit form
    for non_admin in (ops, ro):
        client.force_login(non_admin)
        assert client.post(toggle_url, {"enabled": "true", "reason": "Unauthorized"}).status_code == 403

    client.force_login(ops)
    resp_form_block = client.post(
        reverse("tif:enrollment_detail", args=[enr.pk]),
        {
            "medallion_no": "2B14",
            "vin": enr.vin,
            "vehicle_model": enr.vehicle_model,
            "status": TifEnrollment.Status.OWNER_DIRECT,
            "expected_hack_up_amount": "20000.00",
            "hack_up_paid_amount": "0.00",
            "expected_quarterly_rate": "625.00",
            "max_quarters": "16",
        },
    )
    assert resp_form_block.status_code == 403

    # Admin enables Owner Direct override ON
    client.force_login(admin)
    resp_on = client.post(toggle_url, {"enabled": "true", "reason": "Owner is getting the TIF directly"})
    assert resp_on.status_code == 302

    enr.refresh_from_db()
    assert enr.is_owner_direct_override is True
    assert enr.status == TifEnrollment.Status.OWNER_DIRECT
    assert enr.owner_direct_reason == "Owner is getting the TIF directly"
    assert enr.owner_direct_set_by == admin
    assert enr.owner_direct_set_at is not None
    assert enr.is_eligible_for_ops is False
    assert enr.hack_up_balance_due == Decimal("0.00")
    assert enr.quarters.filter(status=TifQuarterRecord.Status.NOT_EXPECTED).count() == 16

    # Excluded from default Tracker view, visible under pill=owner_direct
    tracker_default_html = client.get(reverse("tif:dashboard"), {"tab": "tracker", "year": "2026"}).content.decode("utf-8")
    assert ">2B14<" not in tracker_default_html
    assert "Owner Direct (1)" in tracker_default_html
    tracker_od_html = client.get(reverse("tif:dashboard"), {"tab": "tracker", "year": "2026", "pill": "owner_direct"}).content.decode("utf-8")
    assert ">2B14<" in tracker_od_html

    # Excluded from ?tab=trips (750-Trip Pace)
    trips_html = client.get(reverse("tif:dashboard"), {"tab": "trips", "quarter": "2026Q1"}).content.decode("utf-8")
    assert ">2B14<" not in trips_html
    assert "IMPTAX" in trips_html

    # Excluded from sync_tif_trips (Curb never called for 2B14)
    with patch("apps.tif.curb_trips.requests.post") as mock_curb:
        sync_res = sync_tif_trips(date(2026, 10, 1), date(2026, 10, 2), medallions=["2B14"], max_workers=1)
        assert sync_res["medallions_checked"] == 0
        mock_curb.assert_not_called()

    # Excluded from compute_tif_forecast (WAV_ONLY excludes 2B14; remaining_expected_gross excludes 2B14)
    f_wav = compute_tif_forecast(year=2026, fleet_scope="WAV_ONLY")
    assert f_wav["current_cars"] == baseline_wav_count - 1
    assert f_wav["remaining_expected_gross"] < before_forecast["remaining_expected_gross"]

    # Excluded from /ops/ scorecard (no pending app alert even though it used to be PENDING_APP)
    ops_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "pending TIF application" not in ops_html

    # Survives sync_tif_enrollments_from_bekmans unchanged
    sync_tif_enrollments_from_bekmans(send_emails=False)
    enr.refresh_from_db()
    assert enr.is_owner_direct_override is True
    assert enr.status == TifEnrollment.Status.OWNER_DIRECT

    # Admin clears Owner Direct override OFF -> restores status cleanly
    resp_off = client.post(toggle_url, {"enabled": "false"})
    assert resp_off.status_code == 302
    enr.refresh_from_db()
    assert enr.is_owner_direct_override is False
    assert enr.status == TifEnrollment.Status.ACTIVE
    assert AuditLog.objects.filter(module="tif", action="TIF_OWNER_DIRECT_CLEARED", actor=admin).exists()


# ============================================================================
# 10. Idempotent TIF Payments.xlsx Preloader (Importer, CLI & Admin-Only UI)
# ============================================================================

def _build_synthetic_tif_workbook() -> BytesIO:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Current Year"

    # Put header at Row 9 matching real TIF Payments.xlsx layout
    headers = [
        "MED#",                      # A (1)
        "Initial Hack Up",           # B (2)
        "Expiration",                # C (3)
        "Q4-2025 03/10/2026",        # D (4)
        "Q1-2026-6/02/2026",         # E (5)
        datetime(2026, 2, 15),       # F (6) hack-up date col
        "Hack Ups Due",              # G (7)
        "Note",                      # H (8)
    ]
    for col_i, h in enumerate(headers, start=1):
        ws.cell(9, col_i, h)

    orange_fill = PatternFill(start_color="FFFF9900", end_color="FFFF9900", fill_type="solid")
    gray_fill = PatternFill(start_color="FF999999", end_color="FF999999", fill_type="solid")

    # Row 10: 2B14 — pre-existing Bekman's row (2025-04-01, $625 Q4-2025 paid, Q1-2026 Orange Short Trips)
    ws.cell(10, 1, "2B14")
    ws.cell(10, 2, date(2025, 4, 1))
    ws.cell(10, 3, date(2029, 4, 2))
    ws.cell(10, 4, 625)
    c_short = ws.cell(10, 5, None)
    c_short.fill = orange_fill
    ws.cell(10, 8, "Former 9A99")

    # Row 11: 9D01 — Owner Direct ("Owner is getting the TIF directly")
    ws.cell(11, 1, "9D01")
    ws.cell(11, 2, date(2025, 6, 1))
    ws.cell(11, 8, "Owner is getting the TIF directly")

    # Row 12: 9R01 — Removed ("Medallion Removed") + Gray fill on Q1-2026
    ws.cell(12, 1, "9R01")
    ws.cell(12, 2, date(2024, 1, 15))
    ws.cell(12, 4, 1000)
    c_gray = ws.cell(12, 5, None)
    c_gray.fill = gray_fill
    ws.cell(12, 8, "Medallion Removed")

    # Row 13: 9A01 — App Sent typo ("Application setn 03/12/2026") + $20,000 Hack Ups Due
    ws.cell(13, 1, "9A01")
    ws.cell(13, 2, date(2026, 3, 1))
    ws.cell(13, 7, 20000)
    ws.cell(13, 8, "Application setn 03/12/2026")

    # Row 14: 9P01 — Paid $20,000 hack-up on 2026-02-15 + $1,000 Q4-2025 operational
    ws.cell(14, 1, "9P01")
    ws.cell(14, 2, date(2024, 11, 1))
    ws.cell(14, 4, 1000)
    ws.cell(14, 6, 20000)

    # Row 15: Total terminator
    ws.cell(15, 1, "Total")

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@pytest.mark.django_db
def test_tif_workbook_importer_classification_merge_idempotency_and_rbac(client, tmp_path):
    admin = _make_user("tif_admin_imp", "Admin", modules=["tif"])
    ops = _make_user("tif_ops_imp", "Operations", modules=["tif"])
    ro = _make_user("tif_ro_imp", "Read-Only", modules=["tif"])

    # Pre-create Bekman's-synced enrollment for 2B14 (blank hack-up date, populated VIN & model)
    bekmans_2b14 = TifEnrollment.objects.create(
        medallion_no="2B14",
        vin="5TDKRKEC8PS100102",
        vehicle_model="2023 TOYOTA SIENNA",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=None,
    )

    # 1. RBAC on /ops/tif/import-workbook/ -> Admin 200, Operations & Read-Only 403
    import_url = reverse("tif:import_workbook")
    for non_admin in (ops, ro):
        client.force_login(non_admin)
        assert client.get(import_url).status_code == 403
    client.force_login(admin)
    assert client.get(import_url).status_code == 200

    # 2. First import run
    buf1 = _build_synthetic_tif_workbook()
    res1 = import_tif_workbook(buf1, dry_run=False, actor=admin)
    assert res1["counts"]["total_medallions"] == 5
    assert res1["counts"]["merging_existing"] == 1
    assert res1["created_enrollments"] == 4
    assert res1["updated_enrollments"] == 1
    assert res1["created_payments"] == 4  # 3 ops ($625, $1000, $1000) + 1 hack-up ($20,000)

    # Verify Bekman's 2B14 merged cleanly WITHOUT erasing VIN/vehicle_model
    bekmans_2b14.refresh_from_db()
    assert bekmans_2b14.vin == "5TDKRKEC8PS100102"
    assert bekmans_2b14.vehicle_model == "2023 TOYOTA SIENNA"
    assert bekmans_2b14.initial_hack_up_date == date(2025, 4, 1)
    assert bekmans_2b14.former_medallion == "9A99"
    assert bekmans_2b14.expected_quarterly_rate == Decimal("625.00")
    assert bekmans_2b14.quarters.get(year=2025, quarter=4).status == TifQuarterRecord.Status.PAID
    assert bekmans_2b14.quarters.get(year=2026, quarter=1).status == TifQuarterRecord.Status.SHORT_TRIPS

    # Verify Owner Direct (9D01)
    e_od = TifEnrollment.objects.get(medallion_no="9D01")
    assert e_od.is_owner_direct_override is True
    assert e_od.status == TifEnrollment.Status.OWNER_DIRECT

    # Verify Removed (9R01) + $1,000 rate + Gray NOT_EXPECTED
    e_rem = TifEnrollment.objects.get(medallion_no="9R01")
    assert e_rem.status == TifEnrollment.Status.REMOVED
    assert e_rem.expected_quarterly_rate == Decimal("1000.00")
    assert e_rem.quarters.get(year=2026, quarter=1).status == TifQuarterRecord.Status.NOT_EXPECTED

    # Verify App Sent typo parsing + $20,000 Hack-Up Due (9A01)
    e_app = TifEnrollment.objects.get(medallion_no="9A01")
    assert e_app.status == TifEnrollment.Status.APP_SENT
    assert e_app.application_sent_date == date(2026, 3, 12)
    assert e_app.hack_up_balance_due == Decimal("20000.00")

    # Verify Paid Hack-Up (9P01)
    e_paid = TifEnrollment.objects.get(medallion_no="9P01")
    assert e_paid.hack_up_paid_amount == Decimal("20000.00")
    assert e_paid.hack_up_paid_date == date(2026, 2, 15)
    assert e_paid.expected_quarterly_rate == Decimal("1000.00")

    # 3. Running import a SECOND time is strictly idempotent (0 duplicate enrollments, 0 duplicate payments!)
    total_enr_before = TifEnrollment.objects.count()
    total_pay_before = TifPayment.objects.count()
    buf2 = _build_synthetic_tif_workbook()
    res2 = import_tif_workbook(buf2, dry_run=False, actor=admin)
    assert res2["created_enrollments"] == 0
    assert res2["created_payments"] == 0
    assert TifEnrollment.objects.count() == total_enr_before
    assert TifPayment.objects.count() == total_pay_before

    # 4. Management command --dry-run runs cleanly on saved .xlsx file
    xlsx_path = tmp_path / "TIF_Payments.xlsx"
    xlsx_path.write_bytes(_build_synthetic_tif_workbook().getvalue())
    out = StringIO()
    call_command("import_tif_workbook", str(xlsx_path), "--dry-run", stdout=out)
    assert "[DRY-RUN] TIF workbook: total=5" in out.getvalue()


@pytest.mark.django_db
def test_csuite_growth_and_retirement_override_in_tif_forecast_and_zero_recursion(
    client, seeded_pos_mirror
):
    from apps.csuite.models import CsuiteSettings, RecurringLineItem
    from apps.csuite.services import compute_csuite_snapshot

    tif_cfg = TifSettings.get_solo()
    tif_cfg.estimated_growth_rate_pct = Decimal("5.00")
    tif_cfg.retirement_years = Decimal("6.00")
    tif_cfg.operational_miss_rate_pct = Decimal("25.00")
    tif_cfg.forecast_fleet_scope = "ALL_ACTIVE"
    tif_cfg.save()

    cs_cfg = CsuiteSettings.get_solo()
    cs_cfg.target_growth_rate_pct = Decimal("12.000")
    cs_cfg.retirement_years = Decimal("8.00")
    cs_cfg.link_live_tif_forecast = True
    cs_cfg.save()

    # 1. Default compute_tif_forecast() uses CsuiteSettings (12% / 8 yrs), overriding TifSettings (5% / 6 yrs)
    fc = compute_tif_forecast(year=2026)
    assert fc["assumptions_source"] == "C-Suite Growth Model"
    assert fc["growth_rate_pct"] == Decimal("12.000")
    assert fc["retirement_years"] == Decimal("8.00")
    assert fc["csuite_growth_rate_pct"] == Decimal("12.000")
    assert fc["csuite_retirement_years"] == Decimal("8.00")

    # 2. Explicit what-if params override cleanly
    fc_whatif = compute_tif_forecast(
        year=2026,
        growth_rate_pct=Decimal("15.00"),
        retirement_years=Decimal("7.00"),
    )
    assert fc_whatif["assumptions_source"] == "What-If Override"
    assert fc_whatif["growth_rate_pct"] == Decimal("15.00")
    assert fc_whatif["retirement_years"] == Decimal("7.00")

    # 3. Zero circular recursion when CsuiteSettings.link_live_tif_forecast=True calls compute_tif_forecast()
    RecurringLineItem.objects.create(
        sort_order=10,
        account="TIF & Hack Ups",
        category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.LINKED_TIF,
        annual_amount=Decimal("2862625.00"),
    )
    snap = compute_csuite_snapshot()
    live_tif_expected = compute_tif_forecast()["total_tif_income_estimate"]
    tif_line = next(r for r in snap["budget"]["rows"] if r["account"] == "TIF & Hack Ups")
    assert tif_line["annual"] == live_tif_expected

    # 4. UI verification: synced badge on /ops/tif/?tab=forecast & read-only display on /ops/settings/tif/
    superuser = _make_user("tif_cs_super", "Admin", modules=["tif", "csuite"])
    superuser.is_superuser = True
    superuser.save(update_fields=["is_superuser"])
    client.force_login(superuser)

    resp_fc = client.get(reverse("tif:dashboard"), {"tab": "forecast"})
    assert resp_fc.status_code == 200
    fc_html = resp_fc.content.decode("utf-8")
    assert "Growth &amp; Retirement synced from C-Suite Growth Model" in fc_html
    assert "12.0%" in fc_html

    resp_set = client.get(reverse("tif_settings:tif_settings"))
    assert resp_set.status_code == 200
    set_html = resp_set.content.decode("utf-8")
    assert "Manage in C-Suite Growth Model" in set_html
    assert 'name="estimated_growth_rate_pct"' not in set_html
    assert 'name="retirement_years"' not in set_html

    # Saving TIF forecast defaults saves only miss_rate_pct & fleet_scope without mutating C-Suite
    resp_save = client.post(
        reverse("tif:forecast_save_defaults"),
        {
            "miss_rate_pct": "20.00",
            "fleet_scope": "WAV_ONLY",
            "growth_rate_pct": "99.00",
            "retirement_years": "2.00",
        },
    )
    assert resp_save.status_code == 302
    tif_cfg.refresh_from_db()
    cs_cfg.refresh_from_db()
    assert tif_cfg.operational_miss_rate_pct == Decimal("20.00")
    assert tif_cfg.forecast_fleet_scope == "WAV_ONLY"
    assert cs_cfg.target_growth_rate_pct == Decimal("12.000")
    assert cs_cfg.retirement_years == Decimal("8.00")


@pytest.mark.django_db
def test_wav_hack_up_triggers_tif_without_lease_and_custom_overdue_days(
    client, seeded_pos_mirror
):
    from apps.hack_ups.models import HackUpSettings, HackUpVehicle
    from apps.tif.services import handle_hack_up_completed

    admin = _make_user("tif_hu_admin", "Admin", modules=["tif", "hack_ups"])
    admin.is_superuser = True
    admin.save(update_fields=["is_superuser"])
    client.force_login(admin)

    tif_cfg = TifSettings.get_solo()
    tif_cfg.app_email_enabled = True
    tif_cfg.app_notification_recipients = "tif-team@test.local"
    tif_cfg.hack_up_payment_overdue_days = 30
    tif_cfg.save()

    hu = HackUpVehicle.objects.create(
        medallion_no="7H77",
        hack_type=HackUpVehicle.HackType.NEW_CAR,
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vin="5TDYRKEC7NS000777",
        vehicle_year=2025,
        vehicle_model="SIENNA",
        hack_up=False,
        leased=False,
    )

    # Checking hack_up milestone (WITHOUT leased=True) creates TIF enrollment + 16 quarters + sends email once
    with patch("apps.tif.services.send_tif_application_email") as mock_email:
        resp = client.post(
            reverse("hack_ups:toggle_milestone", kwargs={"pk": hu.pk, "milestone": "hack_up"}),
            {},
        )
        assert resp.status_code == 302
        hu.refresh_from_db()
        assert hu.hack_up is True
        assert hu.leased is False

        enr = TifEnrollment.objects.get(hack_up=hu)
        assert enr.medallion_no == "7H77"
        assert enr.status == TifEnrollment.Status.PENDING_APP
        assert enr.quarters.count() == 16
        assert mock_email.call_count == 1

        # Idempotent: re-running never creates duplicate enrollment or duplicate email
        handle_hack_up_completed(hu, actor=admin)
        assert TifEnrollment.objects.filter(hack_up=hu).count() == 1
        assert mock_email.call_count == 1

    # Respects HackUpSettings.auto_notify_tif_on_wav_complete = False
    hu_cfg = HackUpSettings.get_solo()
    hu_cfg.auto_notify_tif_on_wav_complete = False
    hu_cfg.save()
    hu2 = HackUpVehicle.objects.create(
        medallion_no="8H88",
        hack_type=HackUpVehicle.HackType.NEW_CAR,
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vin="5TDYRKEC7NS000888",
        vehicle_year=2025,
        vehicle_model="SIENNA",
        hack_up=True,
        leased=False,
    )
    assert handle_hack_up_completed(hu2, actor=admin) is None
    assert not TifEnrollment.objects.filter(hack_up=hu2).exists()

    # Editable overdue threshold (30d) drives /ops/ scorecard wording & matching
    today_ny = eastern_today()
    enr.status = TifEnrollment.Status.APP_SENT
    enr.application_sent_date = today_ny - timedelta(days=35)
    enr.hack_up_paid_amount = Decimal("0.00")
    enr.save()

    resp_ops = client.get(reverse("ops_dashboard"))
    ops_html = resp_ops.content.decode("utf-8")
    assert "1 overdue hack-up payout (&gt;30d)" in ops_html or "1 overdue hack-up payout (>30d)" in ops_html




