import json
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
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
    format_inspection_display,
    get_active_fleet_sms_drivers,
    get_upcoming_due_drivers,
    preview_daily_automations,
    process_sms_queue,
    resolve_sms_template,
    run_daily_automations,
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

        # Upcoming due radar
        upcoming = get_upcoming_due_drivers(window_days=7, due_type="TLC_INSPECTION", today=today_ny)
        assert any(r["medallion"] == "7S01" and r["days_until"] == 7 for r in upcoming)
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
    # Legacy ?tab=optouts falls back cleanly to Delivery Log
    fallback_resp = client.get(reverse("sms:dashboard"), {"tab": "optouts"})
    assert fallback_resp.status_code == 200
    assert fallback_resp.context["active_tab"] == "logs"

    assert client.get(reverse("sms_settings:justcall_settings")).status_code == 403
    assert client.post(reverse("sms_settings:justcall_settings_test"), {"to_phone": "2125551234", "message": "Hi"}).status_code == 403

    # Read-Only gets 200 on all tabs & CSV export, 403 on all POST mutations
    client.force_login(ro)
    for tab in ("batch", "direct", "upcoming", "templates", "automations", "logs"):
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

