import json
import threading
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connections
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.sms.models import (
    JustCallSettings,
    SmsAutomationRule,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMediaAsset,
    SmsMessageLog,
    SmsTemplate,
)
from apps.sms.services import (
    JUSTCALL_SEND_URL,
    call_justcall_api,
    clean_phone,
    compute_sms_body_hash,
    estimate_sms_segments,
    format_inspection_display,
    get_active_fleet_sms_drivers,
    get_sms_segments_sent_today,
    get_upcoming_due_drivers,
    has_recent_duplicate_sms,
    preview_daily_automations,
    process_sms_queue,
    resolve_audience_recipients,
    resolve_sms_template,
    run_daily_automations,
    sanitize_sms_gsm7,
    save_uploaded_mms_files,
)
from sync_worker.sync_pos import (
    ensure_pos_medallions_inspection_columns,
    normalize_medallion_row,
)


def _make_user(username: str, role: str, *, modules: list[str] | None = None) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )
    user.groups.add(group)
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["sms", "contracts", "driver_audit", "savings", "hack_ups", "balances", "check_ins", "driver_requests"]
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


def _configure_justcall(
    *,
    is_enabled: bool = True,
    pacing_ms: int = 1100,
    daily_automation_enabled: bool = False,
    daily_trigger_hour: int = 9,
) -> JustCallSettings:
    cfg = JustCallSettings.get_solo()
    cfg.is_enabled = is_enabled
    cfg.set_api_key("JC_KEY_SECRET_123")
    cfg.set_api_secret("JC_SECRET_TOKEN_999")
    cfg.from_number = "+12125550100"
    cfg.pacing_ms = pacing_ms
    cfg.daily_automation_enabled = daily_automation_enabled
    cfg.daily_trigger_hour = daily_trigger_hour
    cfg.save()
    return cfg


def _mock_http_response(status_code: int = 200, json_body=None, text: str = "", headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_body is not None:
        resp.json.return_value = json_body
        resp.text = text or json.dumps(json_body)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = text
    return resp


def _seed_sms_mirror(pg_conn, *, today_ny: date | None = None) -> date:
    """
    Seed isolated pos_mirror rows for JustCall SMS testing:
    - Medallion 7S01 (ACTIVE): TLC inspection in 7 days at 9:30 AM ET, Mile Run in 7 days, State Insp in 15 days
      - Driver 9801 (Primary, status_id=0, DOV, valid cell 212-555-1001, Hack 7801001)
      - Driver 9802 (Secondary, status_id=1, WKLY, valid cell 917-555-1002, Hack 7801002)
    - Medallion 7S02 (ACTIVE): TLC inspection in 20 days, Mile Run in 7 days, State Insp None
      - Driver 9803 (Primary, status_id=0, DOV, invalid/missing phone, Hack 7801003)
      - Driver 9804 (Secondary, status_id=1, WKLY, valid cell 646-555-1004 — will be opted out in tests, Hack 7801004)
      - Driver 9805 (Inactive, status_id=2, DOV, valid cell 347-555-1005 — must be excluded, Hack 7801005)
    - Medallion 7S99 (INACTIVE):
      - Driver 9806 (Primary, status_id=0, valid cell 212-555-1006 — must be excluded because medallion is INACTIVE)
    """
    base_day = today_ny or eastern_today()
    tlc_7d = datetime(
        (base_day + timedelta(days=7)).year,
        (base_day + timedelta(days=7)).month,
        (base_day + timedelta(days=7)).day,
        9,
        30,
        0,
        tzinfo=EASTERN_TZ,
    )
    tlc_20d = datetime(
        (base_day + timedelta(days=20)).year,
        (base_day + timedelta(days=20)).month,
        (base_day + timedelta(days=20)).day,
        14,
        15,
        0,
        tzinfo=EASTERN_TZ,
    )
    mile_7d = base_day + timedelta(days=7)
    state_15d = base_day + timedelta(days=15)

    with pg_conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9801 AND 9809;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9801 AND 9809;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name,
                tlc_inspection, mile_run, state_inspection, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9801, "7S01", 0, "ACTIVE", 98010, "SMS Fleet A LLC", tlc_7d, mile_7d, state_15d),
                (9802, "7S02", 0, "ACTIVE", 98010, "SMS Fleet A LLC", tlc_20d, mile_7d, None),
                (9803, "7S99", 2, "INACTIVE", 98010, "SMS Fleet A LLC", tlc_7d, mile_7d, state_15d),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                cell_phone, status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9801, "Alice", "Primary", "7801001", datetime(2022, 1, 1), "(212) 555-1001", 0, "7S01", "DOV"),
                (9802, "Bob", "Secondary", "7801002", datetime(2023, 2, 1), "1-917-555-1002", 1, "7S01", "WKLY"),
                (9803, "Charlie", "NoPhone", "7801003", datetime(2023, 3, 1), "555-12", 0, "7S02", "DOV"),
                (9804, "Dana", "OptOut", "7801004", datetime(2023, 4, 1), "6465551004", 1, "7S02", "WKLY"),
                (9805, "Eli", "Inactive", "7801005", datetime(2021, 5, 1), "3475551005", 2, "7S02", "DOV"),
                (9806, "Frank", "ClosedMed", "7801006", datetime(2021, 6, 1), "2125551006", 0, "7S99", "DOV"),
            ],
        )
    pg_conn.commit()
    return base_day


def _cleanup_sms_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9801 AND 9809;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9801 AND 9809;")
    pg_conn.commit()


# ============================================================================
# 1. Default Seed Data, Credential Encryption & Settings Form Validation
# ============================================================================

@pytest.mark.django_db
def test_default_templates_and_production_rules_and_8am_schedule_seeded():
    titles = set(SmsTemplate.objects.values_list("title", flat=True))
    assert {
        "TLC Inspection Notice",
        "Mile Run Due Notice",
        "State Inspection Due Notice",
        "Urgent Garage Alert",
    }.issubset(titles)

    # Daily trigger hour migrated to 8 (8:00 AM - 9:00 AM ET)
    cfg = JustCallSettings.get_solo()
    assert cfg.daily_trigger_hour == 8

    # Placeholder rules removed
    for old_title in (
        "TLC Inspection (3-Day Notice)",
        "Mile Run (7-Day Notice)",
        "State Inspection (14-Day Notice)",
    ):
        assert not SmsAutomationRule.objects.filter(title=old_title).exists()

    tlc_body = (
        "Hi {NAME}, reminder: TLC Inspection for Medallion {MEDALLION} is scheduled for {INSPECTION}. "
        "Go to 24-55 BQE WEST WOODSIDE. Yes, bring your car to QML garage to get checked out Weds-Friday "
        "before your TLC inspection date. Please ensure the vehicle is brought in on that date and time "
        "to avoid receiving a $100 ticket."
    )
    mile_body = (
        "Hi {NAME}, reminder: Vehicle {MEDALLION} is due for a Mile Run by {MILERUN}. "
        "Go to 11-11 34th Avenue -YES, You may go early before the date to get this done, "
        "failure to get this done on time will result in a Ticket."
    )
    state_body = (
        "Hi {NAME}. NYS State Inspection for Medallion {MEDALLION} expires {STATE_INSPECTION}. "
        "Get it done before expiration."
    )

    expected = {
        "TLC Inspection 2 Week Notice": ("TLC_INSPECTION", 14, tlc_body),
        "TLC Inspection 7 Days Notice": ("TLC_INSPECTION", 7, tlc_body),
        "TLC Inspection 1 Day Notice": ("TLC_INSPECTION", 1, tlc_body),
        "Mile Run 30 Day Notice": ("MILE_RUN", 30, mile_body),
        "Mile Run 15 Days Notice": ("MILE_RUN", 15, mile_body),
        "Mile Run 7 Days Notice": ("MILE_RUN", 7, mile_body),
        "State Inspection 30 Days Notice": ("STATE_INSPECTION", 30, state_body),
        "State Inspection 15 day Notice": ("STATE_INSPECTION", 15, state_body),
        "State Inspection 7 Day Notice": ("STATE_INSPECTION", 7, state_body),
    }

    rules_by_title = {r.title: r for r in SmsAutomationRule.objects.all()}
    assert len(rules_by_title) == 9
    for title, (rtype, days_before, body) in expected.items():
        rule = rules_by_title[title]
        assert rule.rule_type == rtype
        assert rule.days_before == days_before
        assert rule.template_body == body
        assert rule.is_active is True


@pytest.mark.django_db
def test_justcall_settings_fernet_encryption_blank_preserves_and_pacing_validation(client):
    admin = _make_user("sms_admin_cfg", "Admin", modules=["sms"])
    client.force_login(admin)

    url = reverse("sms_settings:justcall_settings")
    resp = client.post(
        url,
        {
            "is_enabled": "on",
            "api_key": "MY_LIVE_KEY_ABC123",
            "api_secret": "MY_LIVE_SECRET_XYZ789",
            "from_number": "(212) 555-0199",
            "pacing_ms": "750",
            "daily_automation_enabled": "on",
            "daily_trigger_hour": "10",
        },
        follow=True,
    )
    assert resp.status_code == 200

    cfg = JustCallSettings.get_solo()
    assert cfg.is_configured is True
    assert cfg.from_number == "+12125550199"
    assert cfg.pacing_ms == 750
    assert cfg.daily_automation_enabled is True
    assert cfg.daily_trigger_hour == 10
    # Plaintext secrets NEVER stored directly in DB
    assert "MY_LIVE_KEY_ABC123" not in cfg.encrypted_api_key
    assert "MY_LIVE_SECRET_XYZ789" not in cfg.encrypted_api_secret
    assert cfg.get_api_key() == "MY_LIVE_KEY_ABC123"
    assert cfg.get_api_secret() == "MY_LIVE_SECRET_XYZ789"

    # Plaintext secrets NEVER rendered back into HTML
    get_resp = client.get(url)
    html = get_resp.content.decode("utf-8")
    assert "MY_LIVE_KEY_ABC123" not in html
    assert "MY_LIVE_SECRET_XYZ789" not in html
    assert "+12125550199" in html

    # Blank key/secret preserves existing encrypted values
    resp2 = client.post(
        url,
        {
            "is_enabled": "on",
            "api_key": "",
            "api_secret": "",
            "from_number": "+12125550199",
            "pacing_ms": "1500",
            "daily_automation_enabled": "",
            "daily_trigger_hour": "9",
        },
        follow=True,
    )
    assert resp2.status_code == 200
    cfg.refresh_from_db()
    assert cfg.get_api_key() == "MY_LIVE_KEY_ABC123"
    assert cfg.get_api_secret() == "MY_LIVE_SECRET_XYZ789"
    assert cfg.pacing_ms == 1500
    assert cfg.daily_automation_enabled is False

    # AuditLog written
    assert AuditLog.objects.filter(
        module="sms",
        action="JUSTCALL_SETTINGS_UPDATED",
        actor=admin,
    ).exists()

    # Invalid pacing_ms rejected (< 500 or > 5000)
    resp_low = client.post(
        url,
        {
            "is_enabled": "on",
            "from_number": "+12125550199",
            "pacing_ms": "200",
            "daily_trigger_hour": "9",
        },
    )
    assert resp_low.status_code == 200
    cfg.refresh_from_db()
    assert cfg.pacing_ms == 1500

    resp_high = client.post(
        url,
        {
            "is_enabled": "on",
            "from_number": "+12125550199",
            "pacing_ms": "9000",
            "daily_trigger_hour": "9",
        },
    )
    assert resp_high.status_code == 200
    cfg.refresh_from_db()
    assert cfg.pacing_ms == 1500


# ============================================================================
# 2. Phone Normalization, Template Resolution & Eastern Time TLC_INSPECTION
# ============================================================================

def test_clean_phone_and_template_resolution_and_eastern_tlc_inspection():
    assert clean_phone("(212) 555-1234") == "+12125551234"
    assert clean_phone("1-917-555-8888") == "+19175558888"
    assert clean_phone("+1 646 555 9999") == "+16465559999"
    assert clean_phone("555-1234") == ""
    assert clean_phone("22125551234") == ""

    # Verify sync_pos.normalize_medallion_row attaches America/New_York to naive SQL Server TLC_INSPECTION
    naive_tlc = datetime(2026, 12, 18, 9, 30, 0)
    raw_row = (
        1, "8B71", 0, "ACTIVE", 10, "Owner LLC",
        "2024", "TOYOTA", "CAMRY", "VIN123", "Y12345",
        None, None, None, None, None, None, None, None, None,
        None, None, None, None, None, None, None, None, None, None,
        None, None, None, None, None, None, None, None, None,
        naive_tlc, date(2026, 12, 22), date(2026, 12, 31),
    )
    norm = normalize_medallion_row(raw_row)
    tlc_dt = norm[39]
    assert tlc_dt.tzinfo == ZoneInfo("America/New_York")
    # Convert to UTC (as Postgres TIMESTAMPTZ stores) and back to ET -> must stay 9:30 AM, zero 5-hour shift!
    tlc_as_utc = tlc_dt.astimezone(dt_timezone.utc)
    assert tlc_as_utc.hour == 14  # 9:30 AM EST == 14:30 UTC
    assert format_inspection_display(tlc_as_utc) == "12/18/2026 at 9:30 AM"

    # Resolve merge tags case-insensitively + fallbacks
    rendered = resolve_sms_template(
        "Hi {name}, Med {MEDALLION}: TLC {INSPECTION}, Mile {milerun}, State {STATE_INSPECTION}.",
        {
            "name": "Maria",
            "medallion": "8B71",
            "inspection": "12/18/2026 at 9:30 AM",
            "milerun": "",
            "state_inspection": None,
        },
    )
    assert rendered == "Hi Maria, Med 8B71: TLC 12/18/2026 at 9:30 AM, Mile [No Date], State [No Date]."

    fallback = resolve_sms_template("Hi {NAME}!", {"name": ""})
    assert fallback == "Hi Driver!"


# ============================================================================
# 3. JustCall API v2.1 Client & 429 Header-Aware Backoff
# ============================================================================

@pytest.mark.django_db
def test_call_justcall_api_payload_headers_and_201_id():
    cfg = _configure_justcall()

    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(
            status_code=201,
            json_body={"status": "success", "data": {"id": 987654}},
        )
        res = call_justcall_api("(917) 555-2222", "Hello driver!", settings_obj=cfg, sleep_fn=lambda _: None)

    assert res == {"success": True, "id": "987654", "error": ""}
    mock_post.assert_called_once()
    call_args = mock_post.call_args
    assert call_args.args[0] == JUSTCALL_SEND_URL
    assert call_args.kwargs["headers"]["Authorization"] == "JC_KEY_SECRET_123:JC_SECRET_TOKEN_999"
    assert call_args.kwargs["headers"]["Content-Type"] == "application/json"
    assert call_args.kwargs["json"] == {
        "justcall_number": "+12125550100",
        "contact_number": "+19175552222",
        "body": "Hello driver!",
    }


@pytest.mark.django_db
def test_call_justcall_api_429_backoff_retries_and_clamps():
    cfg = _configure_justcall()
    slept: list[float] = []

    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.side_effect = [
            _mock_http_response(status_code=429, text="rate limited", headers={"X-Rate-Limit-Burst-Reset": "8.2"}),
            _mock_http_response(status_code=429, text="rate limited", headers={"retry-after": "120"}),
            _mock_http_response(status_code=200, json_body={"data": {"id": "msg_ok_3"}}),
        ]
        res = call_justcall_api("+19175552222", "Retry test", settings_obj=cfg, sleep_fn=slept.append)

    assert res["success"] is True
    assert res["id"] == "msg_ok_3"
    # ceil(8.2)+1 = 10s, ceil(120)+1 clamped to 65s
    assert slept == [10, 65]
    assert mock_post.call_count == 3


@pytest.mark.django_db
def test_call_justcall_api_429_exhausted_fails_cleanly():
    cfg = _configure_justcall()
    slept: list[float] = []

    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=429, text="still limited", headers={})
        res = call_justcall_api("+19175552222", "Fail test", settings_obj=cfg, sleep_fn=slept.append)

    assert res["success"] is False
    assert "429" in res["error"]
    # Fallback waits: 15s on retry 1, 45s on retry 2
    assert slept == [15, 45]
    assert mock_post.call_count == 3


# ============================================================================
# 4. Audience Resolver & Smart Segment Filters
# ============================================================================

@pytest.mark.django_db
def test_get_active_fleet_sms_drivers_splits_and_filters(sync_writer_conn, client):
    today_ny = _seed_sms_mirror(sync_writer_conn)
    try:
        res = get_active_fleet_sms_drivers(
            tokens=["7S01", "7S02", "7S99", "NOPE99"],
            today=today_ny,
        )
        assert {r["hack_license"] for r in res["matched"]} == {"7801001", "7801002", "7801004"}
        assert [r["hack_license"] for r in res["missing_phone"]] == ["7801003"]
        assert "opted_out" not in res
        # 7S99 is INACTIVE so unmatched; NOPE99 doesn't exist; inactive driver 9805 excluded completely
        assert "7S99" in res["unmatched"]
        assert "NOPE99" in res["unmatched"]

        # Role filter PRIMARY
        res_primary = get_active_fleet_sms_drivers(tokens=["7S01"], role="PRIMARY", today=today_ny)
        assert [r["hack_license"] for r in res_primary["matched"]] == ["7801001"]

        # Lease Type filter WKLY
        res_wkly = get_active_fleet_sms_drivers(tokens=["7S01"], lease_type="WKLY", today=today_ny)
        assert [r["hack_license"] for r in res_wkly["matched"]] == ["7801002"]

        # Due filter TLC_7D matches 7S01 (7 days away) but not 7S02 (20 days away)
        res_tlc = get_active_fleet_sms_drivers(tokens=["7S01", "7S02"], due_filter="TLC_7D", today=today_ny)
        assert {r["medallion"] for r in res_tlc["matched"]} == {"7S01"}
        assert res_tlc["missing_phone"] == []

        # JSON endpoint never exposes raw driver_id or owner_id
        ops = _make_user("sms_ops_resolve", "Operations", modules=["sms"])
        client.force_login(ops)
        resp = client.get(reverse("sms:resolve_recipients"), {"mode": "list", "tokens": "7S01, 7S02"})
        assert resp.status_code == 200
        payload = resp.json()
        assert len(payload["matched"]) == 3
        for row in payload["matched"]:
            assert "driver_id" not in row
            assert "owner_id" not in row

        # Upcoming due radar (service preserved for backward compatibility)
        upcoming = get_upcoming_due_drivers(window_days=7, due_type="TLC_INSPECTION", today=today_ny)
        assert any(r["medallion"] == "7S01" and r["days_until"] == 7 for r in upcoming)

        # Expanded due_filter options work uniformly for SMS and Email channels (including *_date parity)
        with sync_writer_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pos_mirror.pos_drivers
                SET email = 'alice@qmltest.com'
                WHERE driver_id = 9801;
                """
            )
            cur.execute(
                """
                UPDATE pos_mirror.pos_medallions
                SET state_inspection = NULL,
                    state_inspection_date = %s
                WHERE taxi_id = 9801;
                """,
                [today_ny - timedelta(days=3)],
            )
        sync_writer_conn.commit()

        state_overdue_sms = resolve_audience_recipients(
            {"mode": "lookup", "due_filter": "STATE_OVERDUE"},
            channel="sms",
            today=today_ny,
        )
        assert {r["medallion"] for r in state_overdue_sms["recipients"]} == {"7S01"}

        state_overdue_email = resolve_audience_recipients(
            {"mode": "lookup", "due_filter": "STATE_OVERDUE"},
            channel="email",
            today=today_ny,
        )
        assert {r["medallion"] for r in state_overdue_email["recipients"]} == {"7S01"}
        assert state_overdue_email["recipients"][0]["email"] == "alice@qmltest.com"

        any_7d_sms = resolve_audience_recipients(
            {"mode": "lookup", "due_filter": "ANY_7D"},
            channel="sms",
            today=today_ny,
        )
        assert {r["medallion"] for r in any_7d_sms["recipients"]} == {"7S01", "7S02"}

        tlc_30d_resp = client.get(
            reverse("sms:resolve_recipients"),
            {"mode": "lookup", "channel": "email", "due_filter": "TLC_30D"},
        )
        assert tlc_30d_resp.status_code == 200
        assert {r["medallion"] for r in tlc_30d_resp.json()["matched"]} == {"7S01"}
    finally:
        _cleanup_sms_mirror(sync_writer_conn)


# ============================================================================
# 5. Queue Processor, Mid-Batch Cancel & Retry Failed
# ============================================================================

@pytest.mark.django_db
def test_process_sms_queue_pacing_cancel_and_retry_failed(client):
    cfg = _configure_justcall(pacing_ms=800)
    ops = _make_user("sms_ops_batch", "Operations", modules=["sms"])
    client.force_login(ops)

    # 1. Batch with 1 success + 1 failure -> verify logs, pacing, and Retry Failed
    job = SmsBatchJob.objects.create(
        label="Garage Notice",
        source=SmsBatchJob.Source.BATCH,
        message_template="Hi {NAME}",
        total_count=2,
        created_by=ops,
    )
    SmsBatchRecipient.objects.create(
        job=job,
        medallion_no="7S01",
        driver_name="Alice Primary",
        phone="+12125551001",
        rendered_body="Hi Alice",
    )
    SmsBatchRecipient.objects.create(
        job=job,
        medallion_no="7S02",
        driver_name="Bob Secondary",
        phone="+19175551002",
        rendered_body="Hi Bob",
    )

    slept: list[float] = []
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.side_effect = [
            _mock_http_response(status_code=200, json_body={"data": {"id": "jc_1"}}),
            _mock_http_response(status_code=400, text="Bad destination number"),
        ]
        res = process_sms_queue(job_id=job.pk, sleep_fn=slept.append)

    assert res["sent"] == 1
    assert res["failed"] == 1
    assert slept == [0.8]  # 800ms pacing between recipient 1 and 2

    job.refresh_from_db()
    assert job.status == SmsBatchJob.Status.COMPLETED
    assert job.sent_count == 1
    assert job.failed_count == 1
    assert SmsMessageLog.objects.filter(batch_job=job, status=SmsMessageLog.Status.SENT).count() == 1
    assert SmsMessageLog.objects.filter(batch_job=job, status=SmsMessageLog.Status.FAILED).count() == 1

    # Retry Failed queues ONLY the 1 failed recipient
    retry_resp = client.post(reverse("sms:batch_retry_failed", args=[job.pk]))
    assert retry_resp.status_code == 302
    retry_job = SmsBatchJob.objects.exclude(pk=job.pk).order_by("-id").first()
    assert retry_job is not None
    assert retry_job.total_count == 1
    assert list(retry_job.recipients.values_list("phone", flat=True)) == ["+19175551002"]

    # 2. Mid-batch cancellation stops remaining recipients
    cancel_job = SmsBatchJob.objects.create(
        label="Cancel Me",
        source=SmsBatchJob.Source.BATCH,
        message_template="Test",
        total_count=2,
        created_by=ops,
    )
    SmsBatchRecipient.objects.create(
        job=cancel_job, medallion_no="7S01", driver_name="A", phone="+12125551001", rendered_body="Msg 1"
    )
    SmsBatchRecipient.objects.create(
        job=cancel_job, medallion_no="7S02", driver_name="B", phone="+19175551002", rendered_body="Msg 2"
    )

    def _cancel_after_first(*args, **kwargs):
        SmsBatchJob.objects.filter(pk=cancel_job.pk).update(cancel_requested=True)
        return _mock_http_response(status_code=200, json_body={"data": {"id": "jc_first"}})

    with patch("apps.sms.services.requests.post", side_effect=_cancel_after_first):
        c_res = process_sms_queue(job_id=cancel_job.pk, sleep_fn=lambda _: None)

    assert c_res["sent"] == 1
    assert c_res["cancelled"] == 1
    cancel_job.refresh_from_db()
    assert cancel_job.status == SmsBatchJob.Status.CANCELLED
    assert cancel_job.recipients.filter(status=SmsBatchRecipient.Status.CANCELLED).count() == 1


# ============================================================================
# 6. Daily Automations Preview, Shared Medallion & Idempotency
# ============================================================================

@pytest.mark.django_db
def test_daily_automations_preview_run_shared_medallion_and_idempotency(sync_writer_conn):
    today_ny = _seed_sms_mirror(sync_writer_conn)
    try:
        _configure_justcall(is_enabled=True, daily_automation_enabled=False, daily_trigger_hour=8)

        # Preview matches:
        # - 7S01 (Alice + Bob): TLC 7d (both), Mile Run 7d (both), State 15d (both) = 6 matches
        # - 7S02 (Charlie missing phone + Dana valid phone): Mile Run 7d = 2 matches
        preview = preview_daily_automations(today=today_ny)
        meds_7s01 = [m for m in preview if m["medallion"] == "7S01"]
        assert len(meds_7s01) == 6
        assert {m["phone"] for m in meds_7s01} == {"+12125551001", "+19175551002"}

        meds_7s02 = [m for m in preview if m["medallion"] == "7S02"]
        assert len(meds_7s02) == 2
        assert any(m["missing_phone"] for m in meds_7s02)

        # Without force=True and daily_automation_enabled=False -> skipped cleanly
        skipped_res = run_daily_automations(force=False, today=today_ny, sleep_fn=lambda _: None)
        assert skipped_res["skipped"] is True

        # Run with force=True -> sends 7 (6 on 7S01 + Dana on 7S02), logs 1 FAILED (Charlie missing phone)
        with patch("apps.sms.services.requests.post") as mock_post:
            mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "auto_1"}})
            run1 = run_daily_automations(force=True, today=today_ny, sleep_fn=lambda _: None)

        assert run1["skipped"] is False
        assert run1["sent"] == 7
        assert run1["failed"] == 1
        assert run1["skipped_count"] == 0
        assert mock_post.call_count == 7

        # Re-run same day -> 100% idempotent, ZERO new JustCall API calls!
        with patch("apps.sms.services.requests.post") as mock_post2:
            run2 = run_daily_automations(force=True, today=today_ny, sleep_fn=lambda _: None)

        assert run2["sent"] == 0
        assert mock_post2.call_count == 0

        # Management command dry-run works cleanly
        out = StringIO()
        call_command("run_daily_sms_automations", "--dry-run", stdout=out)
        assert "[DRY-RUN]" in out.getvalue()
        assert "matched=8" in out.getvalue()
        assert "sendable=0" in out.getvalue()
    finally:
        _cleanup_sms_mirror(sync_writer_conn)


# ============================================================================
# 7. RBAC, Settings Guard, Opt-Out Removal & CSV Export
# ============================================================================

@pytest.mark.django_db
def test_sms_rbac_readonly_no_access_settings_admin_only_and_optout_removed(client):
    _configure_justcall()
    ro = _make_user("sms_readonly", "Read-Only", modules=["sms"])
    ops = _make_user("sms_ops_rbac", "Operations", modules=["sms"])
    no_access = _make_user("sms_no_access", "Operations", modules=["contracts"])

    # Staff without sms access gets 403 everywhere and no sidebar link
    client.force_login(no_access)
    assert client.get(reverse("sms:dashboard")).status_code == 403
    assert client.get(reverse("sms:resolve_recipients")).status_code == 403
    assert client.get(reverse("sms_settings:justcall_settings")).status_code == 403
    ops_home = client.get(reverse("ops_dashboard"))
    assert "/ops/sms/" not in ops_home.content.decode("utf-8")

    # Operations gets 403 on Admin Settings -> JustCall SMS; Opt-Out UI is completely removed
    client.force_login(ops)
    dash_resp = client.get(reverse("sms:dashboard"))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode("utf-8")
    assert "Opt-Outs" not in dash_html
    assert "Do-Not-Text" not in dash_html
    assert "sms-opted-out-box" not in dash_html
    assert "Upcoming Due" not in dash_html
    # Legacy ?tab=optouts falls back cleanly to Delivery Log
    fallback_resp = client.get(reverse("sms:dashboard"), {"tab": "optouts"})
    assert fallback_resp.status_code == 200
    assert fallback_resp.context["active_tab"] == "logs"
    # Legacy ?tab=upcoming falls back to Batch when user lacks `inspections` access
    upcoming_fallback = client.get(reverse("sms:dashboard"), {"tab": "upcoming", "window": "7"})
    assert upcoming_fallback.status_code == 200
    assert upcoming_fallback.context["active_tab"] == "batch"

    # Legacy ?tab=upcoming redirects to /ops/inspections/ when user has `inspections` access
    ops_with_insp = _make_user("sms_ops_with_insp", "Operations", modules=["sms", "inspections"])
    client.force_login(ops_with_insp)
    upcoming_redir = client.get(
        reverse("sms:dashboard"),
        {"tab": "upcoming", "window": "7", "due_type": "TLC_INSPECTION"},
    )
    assert upcoming_redir.status_code == 302
    assert upcoming_redir["Location"] == f"{reverse('inspections:dashboard')}?type=tlc&status=7d"

    client.force_login(ops)
    assert client.get(reverse("sms_settings:justcall_settings")).status_code == 403
    assert client.post(reverse("sms_settings:justcall_settings_test"), {"to_phone": "2125551234", "message": "Hi"}).status_code == 403

    # Read-Only gets 200 on all tabs & CSV export, 403 on all POST mutations
    client.force_login(ro)
    for tab in ("batch", "email", "scheduled", "direct", "templates", "automations", "logs"):
        assert client.get(reverse("sms:dashboard"), {"tab": tab}).status_code == 200
    assert client.get(reverse("sms:export_logs")).status_code == 200
    assert client.get(reverse("sms_settings:justcall_settings")).status_code == 403

    assert client.post(reverse("sms:send_direct"), {"to_phone": "2125551234", "message": "Hi"}).status_code == 403
    assert client.post(reverse("sms:batch_create"), {"message_template": "Hi", "recipients_json": "[]"}).status_code == 403
    assert client.post(reverse("sms:template_create"), {"title": "T", "body": "B"}).status_code == 403
    assert client.post(reverse("sms:rule_create"), {"title": "R", "rule_type": "MILE_RUN", "days_before": "3", "template_body": "B"}).status_code == 403
    assert client.post(reverse("sms:automations_run")).status_code == 403


@pytest.mark.django_db
def test_sms_csv_export_eastern_time_and_formula_sanitization(client):
    ops = _make_user("sms_ops_csv", "Operations", modules=["sms"])
    client.force_login(ops)

    log = SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="=CMD('calc')",
        medallion_no="8B71",
        driver_name="Test Driver",
        phone="+12125551234",
        status=SmsMessageLog.Status.SENT,
        provider_message_id="msg_99",
        message_body="Hello from Fleet 2.0",
        sent_by=ops,
    )
    # Set created_at to 2026-12-14 01:30:00 UTC -> 2026-12-13 20:30:00 EST
    SmsMessageLog.objects.filter(pk=log.pk).update(
        created_at=datetime(2026, 12, 14, 1, 30, 0, tzinfo=dt_timezone.utc)
    )

    resp = client.get(reverse("sms:export_logs"))
    assert resp.status_code == 200
    csv_text = resp.content.decode("utf-8")
    assert "2026-12-13 20:30:00 EST" in csv_text
    assert "'=CMD('calc')" in csv_text


# ============================================================================
# 8. Operations Scorecard (/ops/) Integration
# ============================================================================

@pytest.mark.django_db
def test_ops_dashboard_shows_justcall_sms_card_only_when_failed_today(client):
    ops = _make_user("sms_ops_scorecard", "Operations", modules=["sms"])
    client.force_login(ops)

    # Clean state: NO JustCall SMS card
    resp_clean = client.get(reverse("ops_dashboard"))
    assert resp_clean.status_code == 200
    assert "failed SMS deliver" not in resp_clean.content.decode("utf-8")

    # Yesterday's failure should NOT trigger today's card
    old_log = SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="Yesterday Test",
        phone="+12125551234",
        status=SmsMessageLog.Status.FAILED,
        error_details="Old timeout",
        message_body="Test",
    )
    SmsMessageLog.objects.filter(pk=old_log.pk).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    resp_old = client.get(reverse("ops_dashboard"))
    assert "failed SMS deliver" not in resp_old.content.decode("utf-8")

    # Today's failure SHOULD show clickable JustCall SMS card linking to ?tab=logs&status=FAILED
    SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.BATCH,
        label="Today Batch",
        phone="+12125551234",
        status=SmsMessageLog.Status.FAILED,
        error_details="Carrier rejected",
        message_body="Test",
    )
    resp_failed = client.get(reverse("ops_dashboard"))
    html = resp_failed.content.decode("utf-8")
    assert "JustCall SMS" in html
    assert "1 failed SMS delivery today" in html
    assert "/ops/sms/?tab=logs&amp;status=FAILED" in html or "/ops/sms/?tab=logs&status=FAILED" in html


# ============================================================================
# 9. Find Recipients (mode=lookup) vs Message Entire Fleet (mode=all_fleet)
# ============================================================================

@pytest.mark.django_db
def test_find_recipients_lookup_and_message_entire_fleet_modes(sync_writer_conn, client):
    _seed_sms_mirror(sync_writer_conn)
    try:
        ops = _make_user("sms_ops_modes", "Operations", modules=["sms"])
        client.force_login(ops)
        resolve_url = reverse("sms:resolve_recipients")

        # 1. Empty lookup with no segment filter -> clear inline validation notice
        resp_empty = client.get(resolve_url, {"mode": "lookup", "medallions": "", "role": "ALL"})
        assert resp_empty.status_code == 200
        data_empty = resp_empty.json()
        assert data_empty["matched"] == []
        assert "Enter one or more medallions/hacks" in data_empty["validation_error"]

        # 2. Lookup with specific medallion + unknown token -> returns ONLY pasted medallion + unmatched
        resp_lookup = client.get(resolve_url, {"mode": "lookup", "medallions": "7S01, NOPE123"})
        assert resp_lookup.status_code == 200
        data_lookup = resp_lookup.json()
        assert data_lookup["validation_error"] == ""
        assert {r["medallion"] for r in data_lookup["matched"]} == {"7S01"}
        assert data_lookup["unmatched"] == ["NOPE123"]

        # 3. Message Entire Fleet (mode=all_fleet) ignores stale medallion & segment filters and returns ALL active drivers
        resp_fleet = client.get(
            resolve_url,
            {"mode": "all_fleet", "medallions": "7S01", "role": "PRIMARY", "lease_type": "DOV"},
        )
        assert resp_fleet.status_code == 200
        data_fleet = resp_fleet.json()
        assert data_fleet["mode"] == "all_fleet"
        assert data_fleet["validation_error"] == ""
        assert data_fleet["unmatched"] == []
        # Must include both 7S01 drivers (Alice Primary + Bob Secondary) AND 7S02 Dana (valid phone, Secondary)
        matched_hacks = {r["hack_license"] for r in data_fleet["matched"]}
        assert {"7801001", "7801002", "7801004"}.issubset(matched_hacks)
    finally:
        _cleanup_sms_mirror(sync_writer_conn)


# ============================================================================
# 10. MMS Upload Validation, Public UUID Media Endpoint & JustCall media_url
# ============================================================================

@pytest.mark.django_db
def test_mms_upload_validation_public_endpoint_and_justcall_delivery(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / "mms_media"
    settings.PUBLIC_BASE_URL = "https://ops.qmlfleet2.com"
    cfg = _configure_justcall()
    ops = _make_user("sms_ops_mms", "Operations", modules=["sms"])

    valid_jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    valid_png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"

    # 1. Rejects .txt, .svg, disguised .jpg, and > 5 MB uploads
    bad_txt = SimpleUploadedFile("note.txt", b"hello world", content_type="text/plain")
    with pytest.raises(ValueError, match="Only JPG, PNG, and GIF"):
        save_uploaded_mms_files([bad_txt], uploaded_by=ops)

    bad_svg = SimpleUploadedFile("icon.svg", b"<svg></svg>", content_type="image/svg+xml")
    with pytest.raises(ValueError, match="Only JPG, PNG, and GIF"):
        save_uploaded_mms_files([bad_svg], uploaded_by=ops)

    disguised_jpg = SimpleUploadedFile("evil.jpg", b"not actually a jpeg!", content_type="image/jpeg")
    with pytest.raises(ValueError, match="not a valid JPG, PNG, or GIF"):
        save_uploaded_mms_files([disguised_jpg], uploaded_by=ops)

    oversized_jpg = SimpleUploadedFile(
        "huge.jpg",
        b"\xff\xd8\xff" + (b"\x00" * (5 * 1024 * 1024 + 10)),
        content_type="image/jpeg",
    )
    with pytest.raises(ValueError, match="5 MB"):
        save_uploaded_mms_files([oversized_jpg], uploaded_by=ops)

    # 2. Valid JPEG upload creates SmsMediaAsset & serves publicly without login
    good_jpg = SimpleUploadedFile("garage.jpg", valid_jpg_bytes, content_type="image/jpeg")
    pub_url = save_uploaded_mms_files([good_jpg], uploaded_by=ops)
    asset = SmsMediaAsset.objects.order_by("-id").first()
    assert asset is not None
    assert asset.content_type == "image/jpeg"
    assert pub_url == f"https://ops.qmlfleet2.com/sms-media/{asset.token}/"

    # Unauthenticated client GETs /sms-media/<uuid>/ -> HTTP 200
    public_resp = client.get(reverse("sms_media_public", args=[asset.token]))
    assert public_resp.status_code == 200
    assert public_resp["Content-Type"] == "image/jpeg"
    assert public_resp["Cache-Control"] == "public, max-age=86400"
    assert public_resp["X-Content-Type-Options"] == "nosniff"
    assert b"".join(public_resp.streaming_content) == valid_jpg_bytes

    # 3. call_justcall_api omits media_url for text-only SMS and includes media_url for MMS
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "txt_1"}})
        call_justcall_api("+12125551234", "Text only", settings_obj=cfg, sleep_fn=lambda _: None)
        assert "media_url" not in mock_post.call_args.kwargs["json"]

    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "mms_1"}})
        call_justcall_api(
            "+12125551234",
            "With picture",
            settings_obj=cfg,
            sleep_fn=lambda _: None,
            media_urls=pub_url,
        )
        assert mock_post.call_args.kwargs["json"]["media_url"] == pub_url

    # 4. Direct SMS & Batch SMS with image uploads persist media_urls & show MMS badge in Delivery Log + CSV
    client.force_login(ops)
    direct_jpg = SimpleUploadedFile("direct.jpg", valid_jpg_bytes, content_type="image/jpeg")
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=201, json_body={"data": {"id": "direct_mms_1"}})
        resp_direct = client.post(
            reverse("sms:send_direct"),
            {
                "to_phone": "(212) 555-3333",
                "message": "See attached garage map",
                "media_files": direct_jpg,
            },
        )
        assert resp_direct.status_code == 302
        sent_payload = mock_post.call_args.kwargs["json"]
        assert sent_payload["media_url"].startswith("https://ops.qmlfleet2.com/sms-media/")

    direct_log = SmsMessageLog.objects.filter(phone="+12125553333").order_by("-id").first()
    assert direct_log is not None
    assert direct_log.media_urls == sent_payload["media_url"]

    # Batch SMS with PNG upload
    batch_png = SimpleUploadedFile("flyer.png", valid_png_bytes, content_type="image/png")
    resp_batch = client.post(
        reverse("sms:batch_create"),
        {
            "label": "MMS Flyer Batch",
            "message_template": "Hi {NAME}, check this image!",
            "recipients_json": json.dumps(
                [{"medallion": "7S01", "name": "Alice", "full_name": "Alice Primary", "phone": "+12125554444"}]
            ),
            "media_files": batch_png,
        },
    )
    assert resp_batch.status_code == 302
    batch_job = SmsBatchJob.objects.filter(label="MMS Flyer Batch").order_by("-id").first()
    assert batch_job is not None
    assert batch_job.media_urls.startswith("https://ops.qmlfleet2.com/sms-media/")

    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "batch_mms_1"}})
        process_sms_queue(job_id=batch_job.pk, sleep_fn=lambda _: None)
        assert mock_post.call_args.kwargs["json"]["media_url"] == batch_job.media_urls

    batch_log = SmsMessageLog.objects.filter(batch_job=batch_job).first()
    assert batch_log is not None
    assert batch_log.media_urls == batch_job.media_urls

    # Delivery log renders MMS badge and CSV includes Media URLs
    logs_html = client.get(reverse("sms:dashboard"), {"tab": "logs"}).content.decode("utf-8")
    assert ">MMS<" in logs_html
    csv_text = client.get(reverse("sms:export_logs")).content.decode("utf-8")
    assert "Media URLs" in csv_text
    assert batch_job.media_urls in csv_text


# ============================================================================
# 11. Admin-Only Inline Automations Schedule Control
# ============================================================================

@pytest.mark.django_db
def test_automations_inline_schedule_rbac_and_persistence(client):
    admin = _make_user("sms_admin_sched", "Admin", modules=["sms"])
    ops = _make_user("sms_ops_sched", "Operations", modules=["sms"])
    ro = _make_user("sms_ro_sched", "Read-Only", modules=["sms"])
    sched_url = reverse("sms:automations_schedule")

    # Non-Admins get 403
    for non_admin in (ops, ro):
        client.force_login(non_admin)
        resp = client.post(sched_url, {"action": "save", "daily_trigger_hour": "10"})
        assert resp.status_code == 403

    # Admin can activate & save schedule hour, then disable
    client.force_login(admin)
    resp_save = client.post(sched_url, {"action": "save", "daily_trigger_hour": "11"}, follow=True)
    assert resp_save.status_code == 200
    cfg = JustCallSettings.get_solo()
    assert cfg.daily_automation_enabled is True
    assert cfg.daily_trigger_hour == 11
    assert "Active: Daily between 11:00 AM" in resp_save.content.decode("utf-8")
    assert AuditLog.objects.filter(
        module="sms", action="SMS_AUTOMATION_SCHEDULE_UPDATED", actor=admin
    ).exists()

    resp_disable = client.post(sched_url, {"action": "disable"}, follow=True)
    assert resp_disable.status_code == 200
    cfg.refresh_from_db()
    assert cfg.daily_automation_enabled is False


# ============================================================================
# 12. Billing Leak Guards: Atomic Claiming, Phone Dedup, 24h Guard, GSM-7, Caps
# ============================================================================

@pytest.mark.django_db
def test_concurrent_sms_queue_workers_atomic_claim_never_double_send():
    """
    Use worker threads with independent Postgres connections so select_for_update(skip_locked=True)
    races against real committed rows without triggering pytest-django transaction=True flush.
    """
    state: dict = {}

    def _setup():
        try:
            cfg = JustCallSettings.get_solo()
            state["prev_cfg"] = {
                "is_enabled": cfg.is_enabled,
                "encrypted_api_key": cfg.encrypted_api_key,
                "encrypted_api_secret": cfg.encrypted_api_secret,
                "from_number": cfg.from_number,
                "pacing_ms": cfg.pacing_ms,
                "max_segments_per_job": cfg.max_segments_per_job,
                "daily_segment_cap": cfg.daily_segment_cap,
                "daily_automation_enabled": cfg.daily_automation_enabled,
                "daily_trigger_hour": cfg.daily_trigger_hour,
            }
            _configure_justcall(
                pacing_ms=500,
                daily_automation_enabled=cfg.daily_automation_enabled,
                daily_trigger_hour=cfg.daily_trigger_hour,
            )
            job = SmsBatchJob.objects.create(
                label="Concurrent Race Test",
                source=SmsBatchJob.Source.BATCH,
                message_template="Hello driver!",
                total_count=6,
                estimated_segments=6,
            )
            SmsBatchRecipient.objects.bulk_create(
                [
                    SmsBatchRecipient(
                        job=job,
                        medallion_no=f"9C0{i}",
                        driver_name=f"Driver {i}",
                        phone=f"+1212555990{i}",
                        rendered_body=f"Hello driver {i}!",
                        body_hash=compute_sms_body_hash(f"Hello driver {i}!"),
                        segment_count=1,
                    )
                    for i in range(1, 7)
                ]
            )
            state["job_id"] = job.pk
        finally:
            connections.close_all()

    def _cleanup():
        try:
            job_id = state.get("job_id")
            if job_id:
                SmsMessageLog.objects.filter(batch_job_id=job_id).delete()
                AuditLog.objects.filter(module="sms", record_id=str(job_id)).delete()
                SmsBatchJob.objects.filter(pk=job_id).delete()
            prev = state.get("prev_cfg")
            if prev:
                JustCallSettings.objects.filter(pk=1).update(**prev)
        finally:
            connections.close_all()

    t_setup = threading.Thread(target=_setup)
    t_setup.start()
    t_setup.join(timeout=10)
    job_id = state["job_id"]

    sent_phones: list[str] = []
    send_lock = threading.Lock()
    first_overlap = threading.Barrier(2, timeout=5)
    barrier_done = {"flag": False}

    def _mock_post(url, json=None, headers=None, timeout=15):
        if not barrier_done["flag"]:
            try:
                first_overlap.wait()
            except threading.BrokenBarrierError:
                pass
            barrier_done["flag"] = True
        time.sleep(0.02)
        with send_lock:
            sent_phones.append(json["contact_number"])
            msg_id = f"jc_conc_{len(sent_phones)}"
        return _mock_http_response(status_code=200, json_body={"data": {"id": msg_id}})

    errors: list[BaseException] = []

    def _worker():
        try:
            process_sms_queue(job_id=job_id, sleep_fn=lambda _: None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    try:
        with patch("apps.sms.services.requests.post", side_effect=_mock_post):
            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        assert errors == []
        assert len(sent_phones) == 6
        assert len(set(sent_phones)) == 6
        job = SmsBatchJob.objects.get(pk=job_id)
        assert job.status == SmsBatchJob.Status.COMPLETED
        assert job.sent_count == 6
        assert job.sent_segments == 6
        assert SmsMessageLog.objects.filter(batch_job_id=job_id, status=SmsMessageLog.Status.SENT).count() == 6
    finally:
        t_clean = threading.Thread(target=_cleanup)
        t_clean.start()
        t_clean.join(timeout=10)


@pytest.mark.django_db
def test_phone_dedup_collapses_multi_medallion_by_default_and_allows_explicit_opt_out(
    sync_writer_conn, client
):
    _configure_justcall()
    ops = _make_user("sms_dedup_ops", "Operations", modules=["sms"])
    client.force_login(ops)

    with sync_writer_conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9821 AND 9829;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9821 AND 9829;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name, synced_at
            ) VALUES (%s, %s, 0, 'ACTIVE', 98020, 'Multi Cab LLC', NOW());
            """,
            [(9821, "9D01"), (9822, "9D02"), (9823, "9D03"), (9824, "9D04")],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                cell_phone, status_id, medallion_no, lease_type_txt, synced_at
            ) VALUES (%s, %s, %s, %s, NOW(), %s, 0, %s, 'DOV', NOW());
            """,
            [
                (9821, "Collins", "Manager", "7821001", "(646) 379-0951", "9D01"),
                (9822, "Collins", "Manager", "7821001", "1-646-379-0951", "9D02"),
                (9823, "Collins", "Manager", "7821001", "6463790951", "9D03"),
                (9824, "Solo", "Driver", "7821002", "(212) 555-7777", "9D04"),
            ],
        )
    sync_writer_conn.commit()

    try:
        resolve_url = reverse("sms:resolve_recipients")
        # Default lookup collapses 3 cabs sharing +16463790951 into 1 row (+ 1 solo = 2)
        r_default = client.get(
            resolve_url, {"mode": "medallions", "medallions": "9D01,9D02,9D03,9D04"}
        ).json()
        assert len(r_default["matched"]) == 2
        assert r_default["collapsed_duplicate_phones"] == 2
        assert r_default["dedupe_by_phone"] is True

        # Explicit opt-out keeps all 4 medallion rows
        r_multi = client.get(
            resolve_url,
            {
                "mode": "medallions",
                "medallions": "9D01,9D02,9D03,9D04",
                "allow_duplicate_phones": "1",
            },
        ).json()
        assert len(r_multi["matched"]) == 4
        assert r_multi["collapsed_duplicate_phones"] == 0
        assert r_multi["dedupe_by_phone"] is False

        # batch_create also enforces phone dedup by default even if all rows are posted
        resp_dedup = client.post(
            reverse("sms:batch_create"),
            {
                "label": "Dedup Default Blast",
                "message_template": "QML closes at 4pm today.",
                "recipients_json": json.dumps(r_multi["matched"]),
            },
        )
        assert resp_dedup.status_code == 302
        job_dedup = SmsBatchJob.objects.get(label="Dedup Default Blast")
        assert job_dedup.dedupe_by_phone is True
        assert job_dedup.total_count == 2

        # With allow_duplicate_phones=1 -> queues all 4
        resp_multi = client.post(
            reverse("sms:batch_create"),
            {
                "label": "Per-Medallion Blast",
                "message_template": "Med {MEDALLION} inspection due.",
                "allow_duplicate_phones": "1",
                "recipients_json": json.dumps(r_multi["matched"]),
            },
        )
        assert resp_multi.status_code == 302
        job_multi = SmsBatchJob.objects.get(label="Per-Medallion Blast")
        assert job_multi.dedupe_by_phone is False
        assert job_multi.total_count == 4
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9821 AND 9829;")
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9821 AND 9829;")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_24h_duplicate_guard_batch_direct_override_and_settings_test(client):
    _configure_justcall()
    ops = _make_user("sms_dup24_ops", "Operations", modules=["sms"])
    admin = _make_user("sms_dup24_admin", "Admin", modules=["sms"])

    # 1. Direct SMS sends once, blocks duplicate within 24h for Ops & Admin without override
    client.force_login(ops)
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "d_1"}})
        r1 = client.post(
            reverse("sms:send_direct"),
            {"to_phone": "(212) 555-8888", "message": "Garage closes at 4pm"},
        )
        assert r1.status_code == 302
        assert mock_post.call_count == 1

        # Second identical send within 24h is blocked before calling JustCall
        r2 = client.post(
            reverse("sms:send_direct"),
            {"to_phone": "2125558888", "message": "Garage closes at 4pm"},
        )
        assert r2.status_code == 302
        assert mock_post.call_count == 1

        # Ops passing allow_duplicate_override=1 is still blocked (Admin-only override)
        r_ops_override = client.post(
            reverse("sms:send_direct"),
            {
                "to_phone": "2125558888",
                "message": "Garage closes at 4pm",
                "allow_duplicate_override": "1",
            },
        )
        assert r_ops_override.status_code == 302
        assert mock_post.call_count == 1

    assert has_recent_duplicate_sms("+12125558888", "Garage closes at 4pm") is True

    # Admin without override blocked, Admin WITH override allowed
    client.force_login(admin)
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "d_2"}})
        client.post(
            reverse("sms:send_direct"),
            {"to_phone": "2125558888", "message": "Garage closes at 4pm"},
        )
        assert mock_post.call_count == 0

        client.post(
            reverse("sms:send_direct"),
            {
                "to_phone": "2125558888",
                "message": "Garage closes at 4pm",
                "allow_duplicate_override": "1",
            },
        )
        assert mock_post.call_count == 1

    # Admin Settings Test SMS automatically bypasses 24h duplicate guard
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "t_1"}})
        for _ in range(2):
            client.post(
                reverse("sms_settings:justcall_settings_test"),
                {"to_phone": "2125558888", "message": "Fleet 2.0 Test"},
            )
        assert mock_post.call_count == 2

    # 2. Batch worker skips (phone, body) sent <24h ago, allows if log is >25h old
    job_dup = SmsBatchJob.objects.create(
        label="Dup Batch Guard",
        source=SmsBatchJob.Source.BATCH,
        message_template="Garage closes at 4pm",
        total_count=1,
        estimated_segments=1,
        created_by=ops,
    )
    SmsBatchRecipient.objects.create(
        job=job_dup,
        medallion_no="7S01",
        driver_name="Alice",
        phone="+12125558888",
        rendered_body="Garage closes at 4pm",
    )
    with patch("apps.sms.services.requests.post") as mock_post:
        res_skip = process_sms_queue(job_id=job_dup.pk, sleep_fn=lambda _: None)
    assert res_skip["skipped"] == 1
    assert res_skip["sent"] == 0
    assert mock_post.call_count == 0
    assert SmsMessageLog.objects.filter(
        batch_job=job_dup, status=SmsMessageLog.Status.SKIPPED_DUPLICATE
    ).exists()

    # Age prior SENT logs for +12125558888 >24h -> next batch sends normally
    SmsMessageLog.objects.filter(
        phone="+12125558888", status=SmsMessageLog.Status.SENT
    ).update(created_at=timezone.now() - timedelta(hours=26))
    job_ok = SmsBatchJob.objects.create(
        label="After 24h Batch",
        source=SmsBatchJob.Source.BATCH,
        message_template="Garage closes at 4pm",
        total_count=1,
        estimated_segments=1,
        created_by=ops,
    )
    SmsBatchRecipient.objects.create(
        job=job_ok,
        medallion_no="7S01",
        driver_name="Alice",
        phone="+12125558888",
        rendered_body="Garage closes at 4pm",
    )
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "ok_26h"}})
        res_ok = process_sms_queue(job_id=job_ok.pk, sleep_fn=lambda _: None)
    assert res_ok["sent"] == 1
    assert mock_post.call_count == 1


@pytest.mark.django_db
def test_gsm7_sanitizer_segment_estimator_and_mms_flat_3_segments():
    _configure_justcall()

    dirty = "Hi\u00a0Driver\t\u2014\u00a0\u201cQML\u201d\u2019s\u00a0lot\u200b `check`\u2026 " + ("A" * 115)
    cleaned = sanitize_sms_gsm7(dirty)
    assert cleaned.startswith("Hi Driver - \"QML\"'s lot 'check'... ")
    assert "\u200b" not in cleaned
    assert "\t" not in cleaned

    est = estimate_sms_segments(dirty)
    assert est["encoding"] == "GSM-7"
    assert est["chars"] <= 160
    assert est["segments"] == 1
    assert est["non_gsm_chars"] == []

    # Real emoji stays UCS-2
    est_uni = estimate_sms_segments("Hi driver \U0001f695")
    assert est_uni["encoding"] == "UCS-2"
    assert est_uni["non_gsm_chars"] == ["\U0001f695"]
    assert est_uni["segments"] == 1

    # MMS counts as flat 3 segment-equivalents
    est_mms = estimate_sms_segments("Short MMS", has_mms=True)
    assert est_mms["segments"] == 3

    # Wire call sends sanitized GSM-7 ASCII
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "gsm_1"}})
        call_justcall_api("+12125551111", "Don\u2019t miss\u2014\tQML \u201c4pm\u201d")
        assert mock_post.call_args.kwargs["json"]["body"] == 'Don\'t miss- QML "4pm"'


@pytest.mark.django_db
def test_hard_segment_caps_and_stuck_sending_admin_recovery(client):
    _configure_justcall()
    admin = _make_user("sms_cap_admin", "Admin", modules=["sms"])
    ops = _make_user("sms_cap_ops", "Operations", modules=["sms"])

    # Admin configures caps via JustCall Settings
    client.force_login(admin)
    resp_cfg = client.post(
        reverse("sms_settings:justcall_settings"),
        {
            "is_enabled": "on",
            "from_number": "+12125550100",
            "pacing_ms": "500",
            "max_segments_per_job": "4",
            "daily_segment_cap": "5",
            "daily_trigger_hour": "8",
        },
        follow=True,
    )
    assert resp_cfg.status_code == 200
    cfg = JustCallSettings.get_solo()
    assert cfg.max_segments_per_job == 4
    assert cfg.daily_segment_cap == 5

    # 1. batch_create rejects a 5-recipient batch (> max_segments_per_job=4)
    client.force_login(ops)
    recipients_5 = [
        {"medallion": f"8A0{i}", "full_name": f"D{i}", "phone": f"+1212555660{i}"}
        for i in range(1, 6)
    ]
    resp_over = client.post(
        reverse("sms:batch_create"),
        {
            "label": "Over Cap Batch",
            "message_template": "Short alert",
            "recipients_json": json.dumps(recipients_5),
        },
        follow=True,
    )
    assert resp_over.status_code == 200
    assert not SmsBatchJob.objects.filter(label="Over Cap Batch").exists()
    assert "exceeding the per-job cap" in resp_over.content.decode("utf-8")

    # 2. Runtime cap enforcement halts mid-job when daily_segment_cap is reached
    cfg.max_segments_per_job = 20
    cfg.daily_segment_cap = 5
    cfg.save()
    long_msg = "X" * 170  # 2 segments per recipient in GSM-7
    job_cap = SmsBatchJob.objects.create(
        label="Runtime Daily Cap Job",
        source=SmsBatchJob.Source.BATCH,
        message_template=long_msg,
        total_count=4,
        estimated_segments=8,
        created_by=ops,
    )
    SmsBatchRecipient.objects.bulk_create(
        [
            SmsBatchRecipient(
                job=job_cap,
                medallion_no=f"8B0{i}",
                driver_name=f"D{i}",
                phone=f"+1212555770{i}",
                rendered_body=long_msg,
                segment_count=2,
            )
            for i in range(1, 5)
        ]
    )
    with patch("apps.sms.services.requests.post") as mock_post:
        mock_post.return_value = _mock_http_response(status_code=200, json_body={"data": {"id": "cap_ok"}})
        res_cap = process_sms_queue(job_id=job_cap.pk, sleep_fn=lambda _: None)

    assert res_cap["sent"] == 2  # 2 * 2 = 4 segments sent; 3rd (4 + 2 > 5) halts job
    assert res_cap["skipped"] == 1
    assert res_cap["cancelled"] == 1
    assert mock_post.call_count == 2
    assert get_sms_segments_sent_today() == 4
    job_cap.refresh_from_db()
    assert job_cap.status == SmsBatchJob.Status.CANCELLED
    assert job_cap.sent_segments == 4
    assert SmsMessageLog.objects.filter(
        batch_job=job_cap, status=SmsMessageLog.Status.SKIPPED_CAP
    ).count() == 1
    assert AuditLog.objects.filter(
        module="sms", record_id=str(job_cap.pk), action="SMS_BATCH_HALTED_CAP"
    ).exists()

    # 3. Stuck SENDING (>5m) recovery: flagged on panel, 403 for Ops, Admin resolves to FAILED
    stuck_job = SmsBatchJob.objects.create(
        label="Interrupted Crash Job",
        source=SmsBatchJob.Source.BATCH,
        message_template="Crash test",
        status=SmsBatchJob.Status.RUNNING,
        total_count=1,
        estimated_segments=1,
        created_by=ops,
    )
    SmsBatchRecipient.objects.create(
        job=stuck_job,
        medallion_no="8C99",
        driver_name="Stuck Driver",
        phone="+12125559999",
        rendered_body="Crash test",
        status=SmsBatchRecipient.Status.SENDING,
        claimed_at=timezone.now() - timedelta(minutes=10),
    )

    # Ops sees warning badge, does NOT see Admin button, and gets 403 on POST
    client.force_login(ops)
    ops_panel = client.get(reverse("sms:batch_jobs_partial")).content.decode("utf-8")
    assert "1 Interrupted" in ops_panel
    assert "Mark Stuck Failed" not in ops_panel
    assert client.post(reverse("sms:batch_resolve_stuck", args=[stuck_job.pk])).status_code == 403

    # Admin sees button and resolves stuck SENDING -> FAILED + COMPLETED
    client.force_login(admin)
    adm_panel = client.get(reverse("sms:batch_jobs_partial")).content.decode("utf-8")
    assert "Mark Stuck Failed (1)" in adm_panel
    resp_resolve = client.post(reverse("sms:batch_resolve_stuck", args=[stuck_job.pk]))
    assert resp_resolve.status_code == 302
    stuck_job.refresh_from_db()
    assert stuck_job.status == SmsBatchJob.Status.COMPLETED
    assert stuck_job.failed_count == 1
    assert stuck_job.recipients.first().status == SmsBatchRecipient.Status.FAILED
    assert AuditLog.objects.filter(
        module="sms", record_id=str(stuck_job.pk), action="SMS_BATCH_STUCK_MARKED_FAILED"
    ).exists()


@pytest.mark.django_db
def test_justcall_unsubscribed_auto_unblock_sync_and_rbac(client, sync_writer_conn):
    """
    Active drivers rejected by JustCall as unsubscribed/DNM automatically trigger a
    JustCall v2.1 unblock attempt (PUT /v2.1/contacts/status) + retry; persistent
    carrier STOP blocks are tracked in SmsUnsubscribedPhone, surfaced on /ops/ and
    SMS Delivery Logs, and support JustCall blacklist sync + unblock endpoints with RBAC.
    """
    from apps.sms.models import SmsUnsubscribedPhone
    from apps.sms.services import (
        call_justcall_api,
        get_active_unsubscribed_drivers,
        sync_justcall_restricted_contacts,
    )

    _seed_sms_mirror(sync_writer_conn)
    cfg = _configure_justcall()
    # Seeded active driver 9801 on 7S01 has cell 212-555-1001 -> +12125551001
    active_phone = "+12125551001"
    SmsUnsubscribedPhone.objects.all().delete()

    try:
        # 1. Auto-unblock succeeds + retry send succeeds -> phone delivered & cleared
        with (
            patch("apps.sms.services.requests.post") as mock_post,
            patch("apps.sms.services.requests.put") as mock_put,
        ):
            mock_post.side_effect = [
                _mock_http_response(
                    status_code=400,
                    json_body={"message": "Contact is in Do Not Message (DNM) / unsubscribed list"},
                ),
                _mock_http_response(status_code=200, json_body={"data": {"id": "jc_ok_after_unblock"}}),
            ]
            mock_put.return_value = _mock_http_response(status_code=200, json_body={"status": "success"})
            res_ok = call_justcall_api(active_phone, "Inspection reminder", settings_obj=cfg)

        assert res_ok["success"] is True
        assert res_ok["id"] == "jc_ok_after_unblock"
        assert mock_put.call_count == 1
        assert mock_post.call_count == 2
        assert SmsUnsubscribedPhone.objects.filter(phone=active_phone, is_resolved=False).count() == 0

        # 2. Unblock succeeds at JustCall, but carrier STOP still rejects retry -> flagged unresolved
        with (
            patch("apps.sms.services.requests.post") as mock_post,
            patch("apps.sms.services.requests.put") as mock_put,
        ):
            mock_post.side_effect = [
                _mock_http_response(status_code=400, json_body={"message": "Contact is unsubscribed"}),
                _mock_http_response(status_code=400, json_body={"message": "Contact is unsubscribed"}),
            ]
            mock_put.return_value = _mock_http_response(status_code=200, json_body={"status": "success"})
            res_stop = call_justcall_api(active_phone, "Urgent notice", settings_obj=cfg)

        assert res_stop["success"] is False
        assert "START" in res_stop["error"]
        flagged = SmsUnsubscribedPhone.objects.get(phone=active_phone)
        assert flagged.is_resolved is False
        assert flagged.restriction_type == "carrier_stop"

        # Also create an unresolved entry for a non-active/former phone -> must NOT appear in active list
        SmsUnsubscribedPhone.objects.create(
            phone="+19175559999",
            restriction_type="dnm",
            last_error="Former driver opted out",
            is_resolved=False,
        )
        active_list = get_active_unsubscribed_drivers()
        assert [r["phone"] for r in active_list] == [active_phone]

        # 3. RBAC: READ_ONLY sees alert on /ops/ and Delivery Logs, gets 403 on POST unblock/sync
        ro_user = _make_user("unsub_ro", "ReadOnly", modules=["sms"])
        edit_user = _make_user("unsub_edit", "Operations", modules=["sms"])

        client.force_login(ro_user)
        ops_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
        assert "unsubscribed / DNM in JustCall" in ops_html
        logs_html = client.get(reverse("sms:dashboard"), {"tab": "logs"}).content.decode("utf-8")
        assert "Active Drivers Unsubscribed / JustCall DNM (1)" in logs_html
        assert active_phone in logs_html
        assert "Unblock in JustCall" not in logs_html

        assert client.post(reverse("sms:unsubscribed_sync")).status_code == 403
        assert client.post(reverse("sms:unsubscribed_unblock_all")).status_code == 403
        assert client.post(reverse("sms:unsubscribed_unblock_single", args=[flagged.pk])).status_code == 403

        # 4. EDIT user can run single unblock and sync & unblock from JustCall blacklist API
        client.force_login(edit_user)
        with patch("apps.sms.services.requests.put") as mock_put:
            mock_put.return_value = _mock_http_response(status_code=200, json_body={"status": "ok"})
            r_single = client.post(reverse("sms:unsubscribed_unblock_single", args=[flagged.pk]))
        assert r_single.status_code == 302
        flagged.refresh_from_db()
        assert flagged.is_resolved is True
        assert AuditLog.objects.filter(module="sms", action="SMS_JUSTCALL_UNBLOCK_ATTEMPT").exists()

        # Sync from JustCall blacklist finds active driver + former driver, unblocks ONLY active driver
        with (
            patch("apps.sms.services.requests.get") as mock_get,
            patch("apps.sms.services.requests.put") as mock_put,
        ):
            mock_get.return_value = _mock_http_response(
                status_code=200,
                json_body={
                    "data": [
                        {"contact_number": active_phone, "status": "dnm"},
                        {"contact_number": "+19175558888", "status": "blacklist"},
                    ]
                },
            )
            mock_put.return_value = _mock_http_response(status_code=200, json_body={"status": "ok"})
            sync_res = sync_justcall_restricted_contacts(
                settings_obj=cfg, auto_unblock_active=True, actor=edit_user
            )
        assert sync_res["success"] is True
        assert sync_res["fetched_total"] == 2
        assert sync_res["active_restricted_found"] == 1
        assert sync_res["unblocked_count"] == 1
        assert mock_put.call_count == 1
    finally:
        _cleanup_sms_mirror(sync_writer_conn)



