"""Verification suite for apps/after_hours (Retell AI After-Hours Receptionist)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.after_hours.models import (
    ALL_ELSE_LAW_ENFORCEMENT_KEY,
    AfterHoursCallLog,
    AfterHoursSettings,
    AlertTier,
    CallCategory,
)
from apps.after_hours.services import (
    build_emergency_alert_sms,
    build_inbound_webhook_response,
    sign_retell_payload,
    verify_retell_signature,
)
from apps.core.cache_utils import invalidate_after_hours_cache
from apps.core.models import StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY, ADMIN_GROUP_NAME
from apps.core.time_utils import EASTERN_TZ
from apps.crm.models import CrmContact
from apps.sms.models import SmsBatchJob, SmsBatchRecipient
from apps.sms.services import estimate_sms_segments

TEST_API_KEY = "retell_webhook_secret_key_test_12345"


def _make_staff_user(
    username: str,
    *,
    is_superuser: bool = False,
    is_admin: bool = False,
    module_level: str | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        user_type=User.UserType.STAFF,
        is_superuser=is_superuser,
        is_staff=is_superuser,
        is_active=True,
    )
    if is_admin:
        grp, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        user.groups.add(grp)
    if module_level:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="after_hours",
            defaults={"access_level": module_level},
        )
    return user


def _configure_after_hours(*, api_key: str = TEST_API_KEY, **kwargs) -> AfterHoursSettings:
    cfg = AfterHoursSettings.get_solo()
    if api_key:
        cfg.set_retell_api_key(api_key)
    for k, v in kwargs.items():
        setattr(cfg, k, v)
    cfg.save()
    invalidate_after_hours_cache()
    return cfg


def _post_signed(client, url: str, payload: dict, *, api_key: str = TEST_API_KEY, sig_override: str | None = None):
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = sig_override if sig_override is not None else sign_retell_payload(raw_body, api_key)
    headers = {}
    if sig != "__OMIT__":
        headers["HTTP_X_RETELL_SIGNATURE"] = sig
    return client.post(url, data=raw_body, content_type="application/json", **headers)


@pytest.fixture
def seeded_after_hours_driver(sync_writer_conn):
    """Seed a synthetic pos_mirror driver/medallion/lease card and always clean up afterwards."""
    driver_id = 990101
    taxi_id = 990101
    hack_license = "5899101"
    medallion_no = "4Y88"
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = %s;", (hack_license,))
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s;", (driver_id,))
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (taxi_id,))
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions
                (taxi_id, medallion_no, plate, make_year, maker, model, wav_accessible,
                 status_id, status, owner_id, owner_name)
            VALUES (%s, %s, 'Y9988C', '2024', 'TOYOTA', 'SIENNA', TRUE, 0, 'ACTIVE', 1, 'QML FLEET LLC')
            """,
            (taxi_id, medallion_no),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers
                (driver_id, first_name, last_name, cell_phone, hack_license,
                 status_id, medallion_no, plate, lease_type_txt)
            VALUES (%s, 'Carlos', 'Mendez', '(718) 555-8811', %s, 0, %s, 'Y9988C', 'DOV')
            """,
            (driver_id, hack_license, medallion_no),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards
                (medallion_no, hack_license, driver_name, status_id)
            VALUES (%s, %s, 'Carlos Mendez', 0)
            """,
            (medallion_no, hack_license),
        )
    sync_writer_conn.commit()
    try:
        yield {
            "driver_id": driver_id,
            "taxi_id": taxi_id,
            "hack_license": hack_license,
            "medallion_no": medallion_no,
        }
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = %s;", (hack_license,))
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s;", (driver_id,))
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (taxi_id,))
        sync_writer_conn.commit()


# ============================================================================
# 1. Signature Verification Tests
# ============================================================================


@pytest.mark.django_db
def test_signature_validation_rejects_missing_bad_tampered_and_expired(client):
    _configure_after_hours()
    inbound_url = reverse("after_hours_api:inbound")
    webhook_url = reverse("after_hours_api:webhook")
    payload = {"event": "call_inbound", "call_inbound": {"from_number": "+17185550001"}}

    # Missing header -> 403
    resp = _post_signed(client, inbound_url, payload, sig_override="__OMIT__")
    assert resp.status_code == 403

    # Bad digest -> 403
    resp = _post_signed(client, inbound_url, payload, sig_override="v=1700000000000,d=deadbeef")
    assert resp.status_code == 403

    # Wrong signing key -> 403
    resp = _post_signed(client, webhook_url, {"event": "call_started", "call": {"call_id": "c1"}}, api_key="wrong_key")
    assert resp.status_code == 403

    # Expired timestamp (> 5 min ago) -> 403
    old_ts_ms = int((timezone.now().timestamp() - 400) * 1000)
    raw = json.dumps(payload).encode("utf-8")
    expired_sig = sign_retell_payload(raw, TEST_API_KEY, timestamp_ms=old_ts_ms)
    resp = client.post(
        inbound_url,
        data=raw,
        content_type="application/json",
        HTTP_X_RETELL_SIGNATURE=expired_sig,
    )
    assert resp.status_code == 403

    # Tampered body after signing -> 403
    good_sig = sign_retell_payload(raw, TEST_API_KEY)
    tampered = raw + b" "
    resp = client.post(
        inbound_url,
        data=tampered,
        content_type="application/json",
        HTTP_X_RETELL_SIGNATURE=good_sig,
    )
    assert resp.status_code == 403

    # Valid signature -> 200
    resp = _post_signed(client, inbound_url, payload)
    assert resp.status_code == 200


@pytest.mark.django_db
def test_signature_env_fallback_when_db_key_blank(client, settings):
    cfg = AfterHoursSettings.get_solo()
    cfg.clear_retell_api_key()
    cfg.save()
    invalidate_after_hours_cache()

    settings.RETELL_API_KEY = "env_fallback_secret_999"
    resp = _post_signed(
        client,
        reverse("after_hours_api:inbound"),
        {"call_inbound": {"from_number": "+17185550002"}},
        api_key="env_fallback_secret_999",
    )
    assert resp.status_code == 200

    # Verify helper directly
    assert verify_retell_signature("{}", sign_retell_payload("{}", "abc", now_ms := 1700000000000), "abc", now_ms=now_ms)
    assert not verify_retell_signature("{}", "", "abc", now_ms=now_ms)


# ============================================================================
# 2. Inbound Lookup Speed / Queries, Driver Match & Eastern Time Boundaries
# ============================================================================


@pytest.mark.django_db
def test_inbound_pos_driver_match_query_ceiling_and_all_string_vars(
    client,
    seeded_after_hours_driver,
    django_assert_max_num_queries,
):
    _configure_after_hours()

    payload = {"event": "call_inbound", "call_inbound": {"from_number": "+17185558811"}}
    with django_assert_max_num_queries(4):
        resp = _post_signed(client, reverse("after_hours_api:inbound"), payload)

    assert resp.status_code == 200
    data = resp.json()
    ci = data["call_inbound"]
    dv = ci["dynamic_variables"]
    meta = ci["metadata"]

    assert dv["driver_found"] == "true"
    assert dv["driver_name"] == "Carlos Mendez"
    assert dv["driver_hack_license"] == "5899101"
    assert dv["driver_medallion"] == "4Y88"
    assert dv["medallion_count"] == "1"
    assert dv["driver_medallions_list"] == "4Y88"
    assert dv["towing_partners_spoken"] == "ATA Towing Inc at 7 1 8, 3 6 1, 5 8 3 1"
    assert dv["curb_support_number"] == "+18884327031"
    assert dv["curb_meter_shop_number"] == "+17187888585"
    assert dv["curb_meter_shop_ext"] == "0"
    assert dv["curb_meter_shop_open"] in ("true", "false")
    assert dv["curb_support_dtmf"] in ("0", "1")
    assert "curb_support_business_hours" not in dv  # Omitted per Q1 spec
    assert dv["tlc_phone"] == "718-391-5501"
    assert dv["dmv_phone"] == "1-800-698-2931"
    assert "Monday to Thursday" in dv["office_hours_text"]
    assert all(isinstance(v, str) for v in dv.values())

    assert meta["matched_driver_id"] == "990101"
    assert meta["matched_medallion"] == "4Y88"
    assert meta["matched_source"] == "pos_driver"


@pytest.mark.django_db
def test_inbound_crm_fallback_and_unknown_caller(client, django_assert_max_num_queries):
    _configure_after_hours()
    CrmContact.objects.create(
        hack_license="6001234",
        first_name="Amir",
        last_name="Khan",
        phone="347-555-7722",
    )

    with django_assert_max_num_queries(4):
        resp_crm = _post_signed(
            client,
            reverse("after_hours_api:inbound"),
            {"call_inbound": {"from_number": "+13475557722"}},
        )
    assert resp_crm.status_code == 200
    dv_crm = resp_crm.json()["call_inbound"]["dynamic_variables"]
    assert dv_crm["driver_found"] == "true"
    assert dv_crm["driver_name"] == "Amir Khan"
    assert dv_crm["driver_hack_license"] == "6001234"
    assert dv_crm["driver_medallion"] == ""

    with django_assert_max_num_queries(4):
        resp_unk = _post_signed(
            client,
            reverse("after_hours_api:inbound"),
            {"call_inbound": {"from_number": "+19175550099"}},
        )
    assert resp_unk.status_code == 200
    dv_unk = resp_unk.json()["call_inbound"]["dynamic_variables"]
    assert dv_unk["driver_found"] == "false"
    assert dv_unk["driver_name"] == ""
    assert dv_unk["driver_medallion"] == ""
    assert all(isinstance(v, str) for v in dv_unk.values())


@pytest.mark.django_db
def test_curb_meter_shop_and_support_eastern_time_boundaries():
    cfg = _configure_after_hours()

    # Wednesday 06:59 ET -> Shop closed, Support after-hours ("1")
    wed_0659 = datetime(2026, 12, 23, 6, 59, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=wed_0659)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "false"
    assert dv["curb_support_dtmf"] == "1"

    # Wednesday 07:00 ET -> Shop open, Support still after-hours ("1")
    wed_0700 = datetime(2026, 12, 23, 7, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=wed_0700)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "true"
    assert dv["curb_support_dtmf"] == "1"

    # Wednesday 08:00 ET -> Shop open, Support business hours ("0")
    wed_0800 = datetime(2026, 12, 23, 8, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=wed_0800)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "true"
    assert dv["curb_support_dtmf"] == "0"

    # Wednesday 18:00 ET -> Shop open, Support switched to after-hours ("1")
    wed_1800 = datetime(2026, 12, 23, 18, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=wed_1800)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "true"
    assert dv["curb_support_dtmf"] == "1"

    # Wednesday 23:00 ET -> Shop closed
    wed_2300 = datetime(2026, 12, 23, 23, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=wed_2300)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "false"

    # Saturday 08:59 ET -> Shop closed, Support after-hours ("1")
    sat_0859 = datetime(2026, 12, 26, 8, 59, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=sat_0859)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "false"
    assert dv["curb_support_dtmf"] == "1"

    # Saturday 09:00 ET -> Shop open, Support still after-hours ("1")
    sat_0900 = datetime(2026, 12, 26, 9, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=sat_0900)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "true"
    assert dv["curb_support_dtmf"] == "1"

    # Sunday 17:00 ET -> Shop closed
    sun_1700 = datetime(2026, 12, 27, 17, 0, tzinfo=EASTERN_TZ)
    dv = build_inbound_webhook_response("+19170000001", cfg=cfg, now_dt=sun_1700)["call_inbound"]["dynamic_variables"]
    assert dv["curb_meter_shop_open"] == "false"
    assert dv["curb_support_dtmf"] == "1"


# ============================================================================
# 3. Webhook Idempotency, Lifecycle & Alert Routing Tests
# ============================================================================


def _make_analyzed_payload(
    call_id: str,
    *,
    category: str,
    is_law_enforcement: bool = False,
    from_number: str = "+17185558811",
    callback_phone: str = "+17185559999",
    caller_name: str = "Carlos Mendez",
    hack_license: str = "5899101",
    medallion_number: str = "4Y88",
    issue_summary: str = "Vehicle stalled on Queens Blvd near 71st Ave.",
    transferred_to: str = "NONE",
    event: str = "call_analyzed",
    metadata: dict | None = None,
) -> dict:
    now_ms = int(timezone.now().timestamp() * 1000)
    return {
        "event": event,
        "call": {
            "call_id": call_id,
            "from_number": from_number,
            "to_number": "+17185550000",
            "start_timestamp": now_ms - 125_000,
            "end_timestamp": now_ms,
            "duration_ms": 125_000,
            "transcript": "Agent: Thank you for calling QML.\nUser: My taxi won't start.",
            "recording_url": f"https://recordings.retellai.com/{call_id}.wav",
            "metadata": metadata if metadata is not None else {
                "matched_driver_id": "990101",
                "matched_medallion": medallion_number,
            },
            "call_analysis": {
                "call_summary": "Fallback summary from Retell.",
                "custom_analysis_data": {
                    "category": category,
                    "is_law_enforcement": is_law_enforcement,
                    "caller_name": caller_name,
                    "callback_phone": callback_phone,
                    "hack_license": hack_license,
                    "medallion_number": medallion_number,
                    "issue_summary": issue_summary,
                    "transferred_to": transferred_to,
                },
            },
        },
    }


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_webhook_idempotency_duplicate_call_analyzed_sends_once(mock_send_email, client):
    _configure_after_hours()
    webhook_url = reverse("after_hours_api:webhook")
    payload = _make_analyzed_payload(
        "call_idemp_tow_001",
        category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW,
    )

    resp1 = _post_signed(client, webhook_url, payload)
    assert resp1.status_code == 200
    assert resp1.json()["email_sent"] is True
    assert resp1.json()["alert_sms_queued"] is True
    assert resp1.json()["driver_sms_queued"] is True

    # Retry identical Retell webhook -> zero duplicate emails or SMS
    resp2 = _post_signed(client, webhook_url, payload)
    assert resp2.status_code == 200
    assert resp2.json()["email_sent"] is False
    assert resp2.json()["alert_sms_queued"] is False
    assert resp2.json()["driver_sms_queued"] is False

    assert mock_send_email.call_count == 1
    assert AfterHoursCallLog.objects.filter(retell_call_id="call_idemp_tow_001").count() == 1
    log = AfterHoursCallLog.objects.get(retell_call_id="call_idemp_tow_001")
    assert log.alert_tier == AlertTier.EMERGENCY
    assert log.alert_email_sent is True
    assert log.alert_sms_sent is True
    assert log.driver_sms_sent is True
    assert log.callback_phone == "+17185559999"
    assert log.medallion_reported == "4Y88"
    assert log.matched_driver_id == "990101"
    assert log.matched_medallion == "4Y88"

    # 2 emergency SMS recipients + 1 driver auto-SMS = 3 queued recipients across 2 jobs
    assert SmsBatchJob.objects.count() == 2
    assert SmsBatchRecipient.objects.count() == 3

    # Verify emergency SMS is strictly 1-segment GSM-7
    emerg_rec = SmsBatchRecipient.objects.filter(phone="+19172246739").first()
    assert emerg_rec is not None
    seg_info = estimate_sms_segments(emerg_rec.rendered_body)
    assert seg_info["encoding"] == "GSM-7"
    assert seg_info["segments"] == 1

    # Verify driver auto-SMS includes clickable towing partners
    drv_rec = SmsBatchRecipient.objects.filter(phone="+17185558811").first()
    assert drv_rec is not None
    assert "ATA Towing Inc" in drv_rec.rendered_body
    assert "718-361-5831" in drv_rec.rendered_body
    assert estimate_sms_segments(drv_rec.rendered_body)["encoding"] == "GSM-7"


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_call_ended_without_analysis_waits_for_call_analyzed(mock_send_email, client):
    _configure_after_hours()
    webhook_url = reverse("after_hours_api:webhook")

    # 1. call_ended without call_analysis -> logs transcript, sends 0 alerts
    ended_payload = {
        "event": "call_ended",
        "call": {
            "call_id": "call_lifecycle_001",
            "from_number": "+17185558811",
            "to_number": "+17185550000",
            "transcript": "User: I was in an accident.",
            "recording_url": "https://recordings.retellai.com/call_lifecycle_001.wav",
        },
    }
    resp_end = _post_signed(client, webhook_url, ended_payload)
    assert resp_end.status_code == 200
    assert resp_end.json()["analyzed"] is False
    assert mock_send_email.call_count == 0
    assert SmsBatchRecipient.objects.count() == 0

    log = AfterHoursCallLog.objects.get(retell_call_id="call_lifecycle_001")
    assert log.transcript == "User: I was in an accident."
    assert log.status == AfterHoursCallLog.Status.NEW

    # 2. call_analyzed arrives seconds later -> dispatches emergency email, alert SMS, and accident checklist SMS
    analyzed_payload = _make_analyzed_payload(
        "call_lifecycle_001",
        category=CallCategory.ACCIDENT_REPAIR,
        issue_summary="Rear-ended at JFK terminal 4.",
    )
    resp_an = _post_signed(client, webhook_url, analyzed_payload)
    assert resp_an.status_code == 200
    assert resp_an.json()["alert_tier"] == AlertTier.EMERGENCY
    assert mock_send_email.call_count == 1
    drv_sms = SmsBatchRecipient.objects.filter(phone="+17185558811").first()
    assert drv_sms is not None
    assert "Police Report" in drv_sms.rendered_body


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_routing_rules_across_categories_and_law_enforcement(mock_send_email, client):
    _configure_after_hours(routine_email_recipients="routine@qmltaxi.com")
    webhook_url = reverse("after_hours_api:webhook")

    # 1. BOOK_TAXI_RIDE -> NONE (0 emails, 0 SMS)
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_book_01", category=CallCategory.BOOK_TAXI_RIDE),
    )
    assert resp.status_code == 200
    assert resp.json()["alert_tier"] == AlertTier.NONE
    assert mock_send_email.call_count == 0
    assert SmsBatchRecipient.objects.count() == 0

    # 2. LEASING_TAXIS -> ROUTINE (Routine email only, NO Emergency SMS)
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_lease_01", category=CallCategory.LEASING_TAXIS),
    )
    assert resp.status_code == 200
    assert resp.json()["alert_tier"] == AlertTier.ROUTINE
    assert mock_send_email.call_count == 1
    assert mock_send_email.call_args.kwargs["recipients"] == ["routine@qmltaxi.com"]
    assert SmsBatchRecipient.objects.count() == 0

    # 3. ALL_ELSE with is_law_enforcement=False -> ROUTINE (NO Emergency SMS)
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_else_norm", category=CallCategory.ALL_ELSE, is_law_enforcement=False),
    )
    assert resp.json()["alert_tier"] == AlertTier.ROUTINE
    assert mock_send_email.call_count == 2
    assert mock_send_email.call_args.kwargs["recipients"] == ["routine@qmltaxi.com"]
    assert SmsBatchRecipient.objects.count() == 0

    # 4. ALL_ELSE with is_law_enforcement=True -> EMERGENCY (Emergency email + Emergency SMS)
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_else_le", category=CallCategory.ALL_ELSE, is_law_enforcement=True),
    )
    assert resp.json()["alert_tier"] == AlertTier.EMERGENCY
    assert mock_send_email.call_count == 3
    assert mock_send_email.call_args.kwargs["recipients"] == ["answerforceemergency@qmltaxi.com"]
    assert SmsBatchRecipient.objects.count() == 2
    le_sms = SmsBatchRecipient.objects.first().rendered_body
    assert "LE EMERGENCY" in le_sms
    assert estimate_sms_segments(le_sms)["segments"] == 1

    # 5. METER_DRIVER_NOT_AUTH -> ROUTINE + Driver Auto-SMS with TLC & DMV numbers
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_dna_01", category=CallCategory.METER_DRIVER_NOT_AUTH),
    )
    assert resp.json()["alert_tier"] == AlertTier.ROUTINE
    assert resp.json()["driver_sms_queued"] is True
    dna_sms = SmsBatchRecipient.objects.filter(phone="+17185558811").last()
    assert "718-391-5501" in dna_sms.rendered_body
    assert "1-800-698-2931" in dna_sms.rendered_body

    # 6. METER_OTHER_SHOP_CLOSED -> EMERGENCY; METER_OTHER_SHOP_OPEN -> ROUTINE
    r_closed = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_meter_closed", category=CallCategory.METER_OTHER_SHOP_CLOSED),
    )
    assert r_closed.json()["alert_tier"] == AlertTier.EMERGENCY
    r_open = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_meter_open", category=CallCategory.METER_OTHER_SHOP_OPEN),
    )
    assert r_open.json()["alert_tier"] == AlertTier.ROUTINE


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_routine_empty_recipients_and_master_disabled_suppress_alerts(mock_send_email, client):
    # Empty routine_email_recipients -> Routine logs only, 0 emails
    _configure_after_hours(routine_email_recipients="")
    webhook_url = reverse("after_hours_api:webhook")
    resp = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_routine_no_email", category=CallCategory.LEASING_TAXIS),
    )
    assert resp.status_code == 200
    assert resp.json()["email_sent"] is False
    assert mock_send_email.call_count == 0
    assert AfterHoursCallLog.objects.filter(retell_call_id="call_routine_no_email").exists()

    # Master switch is_enabled=False -> still returns 200 and logs call, suppresses ALL emails & SMS
    _configure_after_hours(is_enabled=False)
    resp_off = _post_signed(
        client,
        webhook_url,
        _make_analyzed_payload("call_disabled_emerg", category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW),
    )
    assert resp_off.status_code == 200
    assert resp_off.json()["email_sent"] is False
    assert resp_off.json()["alert_sms_queued"] is False
    assert resp_off.json()["driver_sms_queued"] is False
    assert mock_send_email.call_count == 0
    assert SmsBatchRecipient.objects.count() == 0
    assert AfterHoursCallLog.objects.filter(retell_call_id="call_disabled_emerg").exists()


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_editable_settings_reflect_immediately_without_code_changes(mock_send_email, client):
    _configure_after_hours()
    admin_user = _make_staff_user("ah_admin", is_admin=True, module_level=ACCESS_EDIT)
    client.force_login(admin_user)

    new_partners = [
        {"name": "Queens Express Tow", "phones": ["718-999-1111"], "active": True},
    ]
    post_data = {
        "is_enabled": "on",
        "retell_agent_id": "agent_live_001",
        "towing_partners_json": json.dumps(new_partners),
        "curb_support_number": "+18884327031",
        "curb_support_dtmf_business": "0",
        "curb_support_dtmf_after_hours": "1",
        "curb_support_weekday_open": "08:00",
        "curb_support_weekday_close": "18:00",
        "curb_meter_shop_number": "+17187888585",
        "curb_meter_shop_ext": "0",
        "curb_meter_shop_weekday_open": "07:00",
        "curb_meter_shop_weekday_close": "23:00",
        "curb_meter_shop_weekend_open": "09:00",
        "curb_meter_shop_weekend_close": "17:00",
        "tlc_phone": "718-391-5501",
        "dmv_phone": "1-800-698-2931",
        "office_hours_text": "Mon-Fri 9 AM to 5 PM",
        "routine_email": ["morningdesk@qmltaxi.com"],
        "emergency_email": ["custom-emerg@qmltaxi.com"],
        "emergency_sms": ["+16465551212"],
        f"override_{CallCategory.LEASING_TAXIS}": AlertTier.EMERGENCY,
        "driver_sms_tow_enabled": "on",
        "driver_sms_tow_template": "Tow: {towing_partners}",
        "driver_sms_license_suspended_enabled": "on",
        "driver_sms_license_suspended_template": "TLC {tlc_phone}",
        "driver_sms_accident_checklist_enabled": "on",
        "driver_sms_accident_checklist_template": "Take photos",
    }
    resp = client.post(reverse("after_hours_settings:settings"), data=post_data)
    assert resp.status_code == 302

    # Inbound reflects new towing partner immediately (first active partner primary phone spoken slowly)
    in_resp = _post_signed(
        client,
        reverse("after_hours_api:inbound"),
        {"call_inbound": {"from_number": "+19175550000"}},
    )
    assert in_resp.json()["call_inbound"]["dynamic_variables"]["towing_partners_spoken"] == (
        "Queens Express Tow at 7 1 8, 9 9 9, 1 1 1 1"
    )

    # Overridden LEASING_TAXIS now triggers EMERGENCY to custom email & custom SMS
    wh_resp = _post_signed(
        client,
        reverse("after_hours_api:webhook"),
        _make_analyzed_payload("call_custom_override", category=CallCategory.LEASING_TAXIS),
    )
    assert wh_resp.json()["alert_tier"] == AlertTier.EMERGENCY
    assert mock_send_email.call_args.kwargs["recipients"] == ["custom-emerg@qmltaxi.com"]
    assert list(SmsBatchRecipient.objects.values_list("phone", flat=True)) == ["+16465551212"]


# ============================================================================
# 4. Morning Review UI, RBAC & Pagination Query Ceiling Tests
# ============================================================================


@pytest.mark.django_db
def test_dashboard_pagination_query_ceiling_and_drawer(
    client,
    seeded_after_hours_driver,
    django_assert_max_num_queries,
):
    _configure_after_hours()
    su = _make_staff_user("ah_super", is_superuser=True)
    client.force_login(su)

    now = timezone.now()
    AfterHoursCallLog.objects.bulk_create(
        [
            AfterHoursCallLog(
                retell_call_id=f"call_page_{i:03d}",
                from_number=f"+1718555{i:04d}",
                callback_phone="+17185559999",
                started_at=now - timedelta(minutes=i),
                duration_seconds=90,
                category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW if i % 5 == 0 else CallCategory.LEASING_TAXIS,
                alert_tier=AlertTier.EMERGENCY if i % 5 == 0 else AlertTier.ROUTINE,
                matched_driver_id="990101" if i == 0 else "",
                matched_medallion="4Y88" if i == 0 else "",
                caller_name=f"Driver {i}",
                summary=f"Summary {i}",
                transcript=f"Long transcript {i}" * 20,
                recording_url=f"https://recordings.retellai.com/call_page_{i:03d}.wav",
                status=AfterHoursCallLog.Status.NEW,
            )
            for i in range(65)
        ]
    )

    # Strictly <= 10 SQL queries and 50 rows on page 1
    with django_assert_max_num_queries(10):
        resp = client.get(reverse("after_hours:dashboard"))
    assert resp.status_code == 200
    assert len(resp.context["calls"]) == 50
    assert resp.context["pg"]["total_count"] == 65
    assert resp.context["pg"]["has_other_pages"] is True

    # Page 2 has remaining 15 rows
    resp_p2 = client.get(reverse("after_hours:dashboard") + "?page=2")
    assert resp_p2.status_code == 200
    assert len(resp_p2.context["calls"]) == 15

    # Detail drawer shows transcript, callback phone, recording link, and pos_mirror driver card
    first_call = AfterHoursCallLog.objects.get(retell_call_id="call_page_000")
    drawer = client.get(reverse("after_hours:call_detail", args=[first_call.pk]))
    assert drawer.status_code == 200
    body = drawer.content.decode("utf-8")
    assert "Long transcript 0" in body
    assert "+17185559999" in body
    assert "Carlos Mendez" in body
    assert "4Y88" in body
    assert "Play Recording" in body


@pytest.mark.django_db
def test_rbac_readonly_blocks_post_and_hides_buttons_and_non_admin_blocked_from_settings(client):
    _configure_after_hours()
    call = AfterHoursCallLog.objects.create(
        retell_call_id="call_rbac_001",
        from_number="+17185551234",
        category=CallCategory.ACCIDENT_REPAIR,
        alert_tier=AlertTier.EMERGENCY,
        status=AfterHoursCallLog.Status.NEW,
    )

    ro_user = _make_staff_user("ah_ro", module_level=ACCESS_READ_ONLY)
    client.force_login(ro_user)

    # READ_ONLY can view dashboard, write buttons hidden
    resp = client.get(reverse("after_hours:dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Read-Only" in html
    assert "Mark Reviewed" not in html

    # READ_ONLY POST mutation -> 403
    post_resp = client.post(
        reverse("after_hours:call_update_status", args=[call.pk]),
        {"status": "REVIEWED"},
    )
    assert post_resp.status_code == 403
    call.refresh_from_db()
    assert call.status == AfterHoursCallLog.Status.NEW

    # Non-admin blocked from settings and test lookup -> 403
    assert client.get(reverse("after_hours_settings:settings")).status_code == 403
    assert client.post(reverse("after_hours_settings:test_lookup"), {"test_phone": "7185551234"}).status_code == 403

    # EDIT user can mark Reviewed & Resolved via HTMX
    edit_user = _make_staff_user("ah_edit", module_level=ACCESS_EDIT)
    client.force_login(edit_user)
    hx_resp = client.post(
        reverse("after_hours:call_update_status", args=[call.pk]),
        {"status": "RESOLVED"},
        HTTP_HX_REQUEST="true",
    )
    assert hx_resp.status_code == 200
    call.refresh_from_db()
    assert call.status == AfterHoursCallLog.Status.RESOLVED
    assert call.reviewed_by == edit_user

    # Admin can access settings & Test Lookup preview
    admin_user = _make_staff_user("ah_admin_ui", is_admin=True, module_level=ACCESS_EDIT)
    client.force_login(admin_user)
    s_resp = client.get(reverse("after_hours_settings:settings"))
    assert s_resp.status_code == 200
    assert 'badge' in s_resp.content.decode("utf-8").lower()
    tl_resp = client.post(
        reverse("after_hours_settings:test_lookup"),
        {"test_phone": "+17185551234"},
    )
    assert tl_resp.status_code == 200
    tl_body = tl_resp.content.decode("utf-8")
    assert "dynamic_variables" in tl_body
    assert "medallion_count" in tl_body
    assert "driver_medallions_list" in tl_body


# ============================================================================
# 5. Multi-Medallion Managers, Shared Phones & Post-Call Medallion Resolution
# ============================================================================


@pytest.mark.django_db
def test_multi_medallion_manager_never_guesses_single_medallion(
    client,
    sync_writer_conn,
    django_assert_max_num_queries,
):
    _configure_after_hours()
    mgr_driver_id = 990201
    mgr_hack = "5899201"
    mgr_meds = [(990201, "1A10"), (990202, "1B10"), (990203, "1C10")]

    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = %s;", (mgr_hack,))
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s;", (mgr_driver_id,))
        for tid, _ in mgr_meds:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (tid,))
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions
                    (taxi_id, medallion_no, plate, status_id, status, owner_id, owner_name)
                VALUES (%s, %s, 'YMGR01', 0, 'ACTIVE', 1, 'QML FLEET LLC')
                """,
                (tid, _),
            )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers
                (driver_id, first_name, last_name, cell_phone, hack_license,
                 status_id, medallion_no, plate, lease_type_txt)
            VALUES (%s, 'Victor', 'Reyes', '(718) 555-3333', %s, 0, '1A10', 'YMGR01', 'MANAGER')
            """,
            (mgr_driver_id, mgr_hack),
        )
        for _tid, med_no in mgr_meds:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (medallion_no, hack_license, driver_name, status_id)
                VALUES (%s, %s, 'Victor Reyes', 0)
                """,
                (med_no, mgr_hack),
            )
    sync_writer_conn.commit()

    try:
        with django_assert_max_num_queries(4):
            resp = _post_signed(
                client,
                reverse("after_hours_api:inbound"),
                {"call_inbound": {"from_number": "+17185553333"}},
            )
        assert resp.status_code == 200
        ci = resp.json()["call_inbound"]
        dv = ci["dynamic_variables"]
        meta = ci["metadata"]

        assert dv["driver_found"] == "true"
        assert dv["driver_name"] == "Victor Reyes"
        assert dv["driver_hack_license"] == mgr_hack
        assert dv["driver_medallion"] == ""
        assert dv["medallion_count"] == "3"
        assert dv["driver_medallions_list"] == "1A10, 1B10, 1C10"
        assert all(isinstance(v, str) for v in dv.values())
        assert meta["matched_driver_id"] == ""
        assert meta["matched_medallion"] == ""

        # Verify Test Lookup UI displays medallion_count and driver_medallions_list clearly
        admin_user = _make_staff_user("ah_mgr_ui", is_admin=True, module_level=ACCESS_EDIT)
        client.force_login(admin_user)
        tl_resp = client.post(
            reverse("after_hours_settings:test_lookup"),
            {"test_phone": "718-555-3333"},
        )
        assert tl_resp.status_code == 200
        tl_html = tl_resp.content.decode("utf-8")
        assert "Medallions: 3" in tl_html
        assert "1A10, 1B10, 1C10" in tl_html
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = %s;", (mgr_hack,))
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s;", (mgr_driver_id,))
            for tid, _ in mgr_meds:
                cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (tid,))
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_shared_phone_between_two_drivers_returns_blank_name_and_medallion(
    client,
    sync_writer_conn,
    django_assert_max_num_queries,
):
    _configure_after_hours()
    d1_id, d2_id = 990301, 990302
    h1, h2 = "5899301", "5899302"
    t1, t2 = 990301, 990302

    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license IN (%s, %s);", (h1, h2))
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (%s, %s);", (d1_id, d2_id))
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (%s, %s);", (t1, t2))
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (taxi_id, medallion_no, plate, status_id, status, owner_id, owner_name)
            VALUES (%s, '2A20', 'YSH01', 0, 'ACTIVE', 1, 'QML FLEET LLC'),
                   (%s, '2B20', 'YSH02', 0, 'ACTIVE', 1, 'QML FLEET LLC')
            """,
            (t1, t2),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers
                (driver_id, first_name, last_name, cell_phone, hack_license, status_id, medallion_no)
            VALUES (%s, 'Ali', 'Hassan', '917-555-4444', %s, 0, '2A20'),
                   (%s, 'Omar', 'Farooq', '(917) 555-4444', %s, 1, '2B20')
            """,
            (d1_id, h1, d2_id, h2),
        )
    sync_writer_conn.commit()

    try:
        with django_assert_max_num_queries(4):
            resp = _post_signed(
                client,
                reverse("after_hours_api:inbound"),
                {"call_inbound": {"from_number": "+19175554444"}},
            )
        assert resp.status_code == 200
        ci = resp.json()["call_inbound"]
        dv = ci["dynamic_variables"]
        meta = ci["metadata"]

        assert dv["driver_found"] == "true"
        assert dv["driver_name"] == ""
        assert dv["driver_hack_license"] == ""
        assert dv["driver_medallion"] == ""
        assert dv["medallion_count"] == "2"
        assert dv["driver_medallions_list"] == "2A20, 2B20"
        assert meta["matched_driver_id"] == ""
        assert meta["matched_medallion"] == ""
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license IN (%s, %s);", (h1, h2))
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (%s, %s);", (d1_id, d2_id))
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (%s, %s);", (t1, t2))
        sync_writer_conn.commit()


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_post_call_webhook_resolves_reported_medallion_from_pos_mirror(
    mock_send_email,
    client,
    sync_writer_conn,
):
    _configure_after_hours()
    t_id = 990401
    d_other_id, d_caller_id = 990401, 990402
    h_other, h_caller = "5899401", "5899402"

    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license IN (%s, %s);", (h_other, h_caller))
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (%s, %s);", (d_other_id, d_caller_id))
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (t_id,))
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions
                (taxi_id, medallion_no, plate, status_id, status, owner_id, owner_name)
            VALUES (%s, '1B10', 'Y1B10', 0, 'ACTIVE', 1, 'QML FLEET LLC')
            """,
            (t_id,),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers
                (driver_id, first_name, last_name, cell_phone, hack_license, status_id, medallion_no)
            VALUES (%s, 'Other', 'Driver', '718-555-9001', %s, 0, '1B10'),
                   (%s, 'Victor', 'Reyes', '718-555-3333', %s, 1, '1B10')
            """,
            (d_other_id, h_other, d_caller_id, h_caller),
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards
                (medallion_no, hack_license, driver_name, status_id)
            VALUES ('1B10', %s, 'Other Driver', 0),
                   ('1B10', %s, 'Victor Reyes', 1)
            """,
            (h_other, h_caller),
        )
    sync_writer_conn.commit()

    try:
        # Multi-medallion inbound passed blank metadata; post-call reports "1b 10"
        payload = _make_analyzed_payload(
            "call_resolve_1b10",
            category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW,
            from_number="+17185553333",
            medallion_number="1b 10",
            metadata={"matched_driver_id": "", "matched_medallion": ""},
        )
        resp = _post_signed(client, reverse("after_hours_api:webhook"), payload)
        assert resp.status_code == 200
        log = AfterHoursCallLog.objects.get(retell_call_id="call_resolve_1b10")
        assert log.medallion_reported == "1B10"
        assert log.matched_medallion == "1B10"
        # Prefer the driver on medallion 1B10 whose phone matches caller from_number (+17185553333)
        assert log.matched_driver_id == str(d_caller_id)
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license IN (%s, %s);", (h_other, h_caller))
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id IN (%s, %s);", (d_other_id, d_caller_id))
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = %s;", (t_id,))
        sync_writer_conn.commit()


# ============================================================================
# 6. Global Law Enforcement Override, Spoken Tow Formatting & Optional DTMF
# ============================================================================


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_global_law_enforcement_override_escalates_any_category_to_emergency(
    mock_send_email,
    client,
):
    _configure_after_hours(routine_email_recipients="routine@qmltaxi.com")
    webhook_url = reverse("after_hours_api:webhook")

    payload = _make_analyzed_payload(
        "call_le_driver_all_else",
        category=CallCategory.DRIVER_ALL_ELSE,
        is_law_enforcement=True,
        issue_summary="NYPD officer calling regarding taxi driver involved in incident.",
    )
    resp = _post_signed(client, webhook_url, payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["alert_tier"] == AlertTier.EMERGENCY
    assert body["email_sent"] is True
    assert body["alert_sms_queued"] is True

    # Must dispatch to Emergency email & Emergency SMS recipients (not Routine)
    assert mock_send_email.call_count == 1
    assert mock_send_email.call_args.kwargs["recipients"] == ["answerforceemergency@qmltaxi.com"]
    assert set(SmsBatchRecipient.objects.values_list("phone", flat=True)) == {
        "+19172246739",
        "+17187158884",
    }

    log = AfterHoursCallLog.objects.get(retell_call_id="call_le_driver_all_else")
    assert log.category == CallCategory.DRIVER_ALL_ELSE
    assert log.is_law_enforcement is True
    assert log.alert_tier == AlertTier.EMERGENCY


@pytest.mark.django_db
@patch("apps.after_hours.services.send_configured_email", return_value=1)
def test_spoken_tow_first_primary_only_while_driver_sms_keeps_all_partners(
    mock_send_email,
    client,
):
    _configure_after_hours()

    # Inbound spoken string has ONLY first active partner's primary phone with digit pauses
    in_resp = _post_signed(
        client,
        reverse("after_hours_api:inbound"),
        {"call_inbound": {"from_number": "+17185558811"}},
    )
    assert in_resp.status_code == 200
    spoken = in_resp.json()["call_inbound"]["dynamic_variables"]["towing_partners_spoken"]
    assert spoken == "ATA Towing Inc at 7 1 8, 3 6 1, 5 8 3 1"
    assert "835-4033" not in spoken
    assert "Sardar Ji" not in spoken
    assert "Superfast" not in spoken

    # Driver Auto-SMS still includes ALL active towing partners and ALL phone numbers
    wh_resp = _post_signed(
        client,
        reverse("after_hours_api:webhook"),
        _make_analyzed_payload("call_tow_full_sms", category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW),
    )
    assert wh_resp.status_code == 200
    drv_sms = SmsBatchRecipient.objects.get(phone="+17185558811").rendered_body
    assert "ATA Towing Inc" in drv_sms
    assert "718-361-5831" in drv_sms
    assert "718-835-4033" in drv_sms
    assert "800-506-4002" in drv_sms
    assert "Sardar Ji Towing" in drv_sms
    assert "718-200-5460" in drv_sms
    assert "347-820-5494" in drv_sms
    assert "Superfast Towing" in drv_sms
    assert "917-572-5550" in drv_sms


@pytest.mark.django_db
def test_blank_curb_support_dtmf_saves_cleanly_and_returns_empty_string(client):
    _configure_after_hours()
    admin_user = _make_staff_user("ah_dtmf_admin", is_admin=True, module_level=ACCESS_EDIT)
    client.force_login(admin_user)

    post_data = {
        "is_enabled": "on",
        "retell_agent_id": "agent_dtmf_blank",
        "towing_partners_json": json.dumps(AfterHoursSettings.get_solo().towing_partners),
        "curb_support_number": "+18884327031",
        "curb_support_dtmf_business": "",
        "curb_support_dtmf_after_hours": "",
        "curb_support_weekday_open": "08:00",
        "curb_support_weekday_close": "18:00",
        "curb_meter_shop_number": "+17187888585",
        "curb_meter_shop_ext": "0",
        "curb_meter_shop_weekday_open": "07:00",
        "curb_meter_shop_weekday_close": "23:00",
        "curb_meter_shop_weekend_open": "09:00",
        "curb_meter_shop_weekend_close": "17:00",
        "tlc_phone": "718-391-5501",
        "dmv_phone": "1-800-698-2931",
        "office_hours_text": "Mon-Fri 9 AM to 5 PM",
        "routine_email": [],
        "emergency_email": ["answerforceemergency@qmltaxi.com"],
        "emergency_sms": ["+19172246739"],
        "driver_sms_tow_enabled": "on",
        "driver_sms_tow_template": "Tow: {towing_partners}",
        "driver_sms_license_suspended_enabled": "on",
        "driver_sms_license_suspended_template": "TLC {tlc_phone}",
        "driver_sms_accident_checklist_enabled": "on",
        "driver_sms_accident_checklist_template": "Take photos",
    }
    resp = client.post(reverse("after_hours_settings:settings"), data=post_data)
    assert resp.status_code == 302

    cfg = AfterHoursSettings.get_solo()
    assert cfg.curb_support_dtmf_business == ""
    assert cfg.curb_support_dtmf_after_hours == ""

    in_resp = _post_signed(
        client,
        reverse("after_hours_api:inbound"),
        {"call_inbound": {"from_number": "+19175550000"}},
    )
    assert in_resp.status_code == 200
    assert in_resp.json()["call_inbound"]["dynamic_variables"]["curb_support_dtmf"] == ""
