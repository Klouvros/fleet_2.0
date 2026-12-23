"""Tests for Monthly Day(s)-of-Month + Eastern Time Outreach Automations (SMS & Email) and Reusable Extra Contacts."""

from datetime import date, datetime, time as dt_time, timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.notifications.models import SmtpSettings
from apps.sms.email_services import process_email_queue
from apps.sms.models import (
    DriverEmailSettings,
    EmailCampaign,
    EmailRecipientLog,
    JustCallSettings,
    MonthlyOutreachRule,
    OutreachContact,
    SmsBatchJob,
    SmsMessageLog,
)
from apps.sms.monthly_services import (
    apply_past_time_save_guard,
    compute_next_monthly_run_et,
    effective_days_for_month,
    enqueue_due_monthly_email_rules,
    enqueue_due_monthly_sms_rules,
    is_rule_matching_date,
    preview_monthly_outreach_rule,
    resolve_monthly_rule_recipients,
)
from apps.sms.services import process_sms_queue
from sync_worker.sync_pos import ensure_pos_medallions_inspection_columns


def _make_user(username: str, role: str, *, sms_level: str) -> User:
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
    if sms_level != "NONE":
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="sms",
            defaults={"access_level": sms_level},
        )
    return user


def _configure_justcall(*, is_enabled: bool = True, daily_automation_enabled: bool = False) -> JustCallSettings:
    cfg = JustCallSettings.get_solo()
    cfg.is_enabled = is_enabled
    cfg.set_api_key("JC_KEY_MONTHLY")
    cfg.set_api_secret("JC_SECRET_MONTHLY")
    cfg.from_number = "+12125550100"
    cfg.pacing_ms = 500
    cfg.daily_automation_enabled = daily_automation_enabled
    cfg.save()
    return cfg


def _configure_driver_email(*, is_enabled: bool = True) -> DriverEmailSettings:
    sa_json = (
        '{"type":"service_account","project_id":"qml-test",'
        '"private_key_id":"k1","private_key":"-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----\\n",'
        '"client_email":"mailer@qml-test.iam.gserviceaccount.com","client_id":"123",'
        '"token_uri":"https://oauth2.googleapis.com/token"}'
    )
    smtp = SmtpSettings.get_solo()
    smtp.set_service_account_json(sa_json)
    smtp.save()

    cfg = DriverEmailSettings.get_solo()
    cfg.is_enabled = is_enabled
    cfg.from_email = "drive@qmltaxi.com"
    cfg.from_display_name = "Queens Medallion Leasing"
    cfg.pacing_ms = 0
    cfg.save()
    return cfg


def _mock_jc_ok(*args, **kwargs):
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = {"data": {"id": "JC-MONTHLY-OK"}}
    resp.text = '{"data":{"id":"JC-MONTHLY-OK"}}'
    return resp


def _seed_monthly_mirror(pg_conn) -> None:
    base_day = eastern_today()
    tlc_dt = datetime(base_day.year, base_day.month, base_day.day, 10, 0, tzinfo=EASTERN_TZ) + timedelta(days=10)
    with pg_conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9801 AND 9810;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9801 AND 9810;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name,
                maker, model, wav_accessible, tlc_inspection, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9801, "9M01", 0, "ACTIVE", 98010, "Monthly Fleet LLC", "Toyota", "Sienna", True, tlc_dt),
                (9802, "9M02", 0, "ACTIVE", 98010, "Monthly Fleet LLC", "Toyota", "Camry", False, tlc_dt),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                cell_phone, email, status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9801, "Alex", "Rivera", "8801001", datetime(2023, 1, 1), "(212) 555-3001", "alex@qmltest.com", 0, "9M01", "DOV"),
                (9802, "Bina", "Shah", "8801002", datetime(2023, 2, 1), "(917) 555-3002", "bina@qmltest.com", 0, "9M02", "WKLY"),
            ],
        )
    pg_conn.commit()


def _cleanup_monthly_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9801 AND 9810;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9801 AND 9810;")
    pg_conn.commit()


# ============================================================================
# 1. Multi-Day Calendar Clamping & Next-Run Calculation
# ============================================================================

def test_effective_days_clamping_across_short_and_leap_months():
    assert effective_days_for_month(2027, 2, [1, 15, 31]) == {1, 15, 28}
    assert effective_days_for_month(2028, 2, [1, 15, 31]) == {1, 15, 29}  # Leap year
    assert effective_days_for_month(2027, 4, [1, 30, 31]) == {1, 30}
    assert effective_days_for_month(2027, 12, [1, 15, 31]) == {1, 15, 31}
    # Duplicate clamped days collapse cleanly
    assert effective_days_for_month(2027, 2, [29, 30, 31]) == {28}


@pytest.mark.django_db
def test_past_time_save_guard_prevents_accidental_immediate_blast():
    # Today is 2027-02-28 at 14:30 ET; rule is scheduled for [1, 31] at 09:00 ET
    # (31 clamps to Feb 28, and 09:00 is already in the past!)
    now_et = datetime(2027, 2, 28, 14, 30, tzinfo=EASTERN_TZ)
    rule = MonthlyOutreachRule.objects.create(
        title="Month-End Outreach",
        channel=MonthlyOutreachRule.Channel.BOTH,
        days_of_month=[1, 31],
        trigger_time=dt_time(9, 0),
        audience_spec={"mode": "entire_fleet"},
        sms_body="Hello {NAME}",
        email_subject="Monthly Notice",
        email_body="Hi {NAME}",
        is_active=True,
    )
    assert is_rule_matching_date(rule, date(2027, 2, 28)) is True

    skipped_today = apply_past_time_save_guard(rule, now=now_et)
    assert skipped_today is True
    rule.refresh_from_db()
    assert rule.last_sms_triggered_date == date(2027, 2, 28)
    assert rule.last_email_triggered_date == date(2027, 2, 28)

    next_run = compute_next_monthly_run_et(rule, now=now_et)
    assert next_run == datetime(2027, 3, 1, 9, 0, tzinfo=EASTERN_TZ)

    # Moving trigger_time forward to 16:00 ET on the same day clears the non-run guard
    rule.trigger_time = dt_time(16, 0)
    rule.save(update_fields=["trigger_time"])
    skipped_after_move = apply_past_time_save_guard(rule, now=now_et)
    assert skipped_after_move is False
    rule.refresh_from_db()
    assert rule.last_sms_triggered_date is None
    assert rule.last_email_triggered_date is None
    assert compute_next_monthly_run_et(rule, now=now_et) == datetime(
        2027, 2, 28, 16, 0, tzinfo=EASTERN_TZ
    )


# ============================================================================
# 2. Audience Resolution With Reusable Boss / Extra Contacts & Deduplication
# ============================================================================

@pytest.mark.django_db
def test_resolve_monthly_recipients_merges_fleet_and_reusable_boss_contacts(sync_writer_conn):
    _seed_monthly_mirror(sync_writer_conn)
    try:
        boss_main = OutreachContact.objects.create(
            name="Kosta Boss",
            role_label="Boss",
            phone="+17185559901",
            email="kosta.boss@qmltest.com",
            is_active=True,
        )
        # Boss whose phone duplicates active driver Alex (212-555-3001) -> should dedupe to 1 SMS
        boss_dup = OutreachContact.objects.create(
            name="Owner SamePhone",
            role_label="Owner",
            phone="+12125553001",
            email="owner.unique@qmltest.com",
            is_active=True,
        )
        # Paused contact -> must be excluded
        boss_paused = OutreachContact.objects.create(
            name="Paused Boss",
            role_label="Boss",
            phone="+17185559999",
            email="paused@qmltest.com",
            is_active=False,
        )
        # Email-only boss -> missing phone on SMS, sendable on Email
        boss_email_only = OutreachContact.objects.create(
            name="Finance Boss",
            role_label="Management",
            phone="",
            email="finance.boss@qmltest.com",
            is_active=True,
        )

        rule = MonthlyOutreachRule.objects.create(
            title="Monthly DOV + Bosses",
            channel=MonthlyOutreachRule.Channel.BOTH,
            days_of_month=[1, 15],
            trigger_time=dt_time(9, 0),
            audience_spec={"mode": "lease_type", "lease_types": ["DOV"], "role": "ALL"},
            dedupe_by_phone=True,
            sms_body="Hi {NAME}, monthly update for {MEDALLION}.",
            email_subject="Monthly Update",
            email_body="Hello {NAME}, monthly update.",
            is_active=True,
        )
        rule.extra_contacts.set([boss_main, boss_dup, boss_paused, boss_email_only])

        sms_res = resolve_monthly_rule_recipients(rule, channel="sms")
        sms_phones = [r["phone"] for r in sms_res["recipients"]]
        assert "+17185559901" in sms_phones
        assert "+12125553001" in sms_phones
        assert sms_phones.count("+12125553001") == 1  # Deduplicated against Alex Rivera
        assert "+17185559999" not in sms_phones  # Paused excluded
        assert "+19175553002" not in sms_phones  # WKLY excluded by DOV filter
        assert any(m["full_name"] == "Finance Boss" for m in sms_res["missing_contact"])

        email_res = resolve_monthly_rule_recipients(rule, channel="email")
        email_addrs = {r["email"] for r in email_res["recipients"]}
        assert {
            "kosta.boss@qmltest.com",
            "owner.unique@qmltest.com",
            "finance.boss@qmltest.com",
            "alex@qmltest.com",
        }.issubset(email_addrs)
        assert "paused@qmltest.com" not in email_addrs
        assert "bina@qmltest.com" not in email_addrs

        # Dry-run preview warns about driver-only merge tag {MEDALLION} when extras are attached
        prev = preview_monthly_outreach_rule(rule)
        assert prev["sms"]["has_driver_only_tags_for_extras"] is True
        assert prev["email"]["has_driver_only_tags_for_extras"] is False
    finally:
        _cleanup_monthly_mirror(sync_writer_conn)


# ============================================================================
# 3. Worker Auto-Triggering (SMS + Email) & Daily Idempotency
# ============================================================================

@pytest.mark.django_db
def test_process_sms_and_email_queues_auto_trigger_monthly_rules_once_per_day(sync_writer_conn):
    _seed_monthly_mirror(sync_writer_conn)
    try:
        # Note: daily_automation_enabled=False -> MonthlyOutreachRule uses its OWN active toggle!
        _configure_justcall(is_enabled=True, daily_automation_enabled=False)
        _configure_driver_email(is_enabled=True)

        boss = OutreachContact.objects.create(
            name="Peter Boss",
            role_label="Boss",
            phone="+17185558888",
            email="peter.boss@qmltest.com",
            is_active=True,
        )
        now_ny = datetime(2027, 5, 15, 9, 5, tzinfo=EASTERN_TZ)
        rule = MonthlyOutreachRule.objects.create(
            title="Mid-Month Outreach",
            channel=MonthlyOutreachRule.Channel.BOTH,
            days_of_month=[1, 15],
            trigger_time=dt_time(9, 0),
            audience_spec={"mode": "none"},
            sms_body="Hello {NAME}, mid-month reminder.",
            email_subject="Mid-Month Reminder",
            email_body="Hi {NAME}, please review.",
            is_active=True,
        )
        rule.extra_contacts.set([boss])

        # Before trigger time (08:59 ET) -> does not fire
        before_et = datetime(2027, 5, 15, 8, 59, tzinfo=EASTERN_TZ)
        assert enqueue_due_monthly_sms_rules(now=before_et)["enqueued_rules"] == 0
        assert enqueue_due_monthly_email_rules(now=before_et)["enqueued_rules"] == 0

        # On 2027-05-15 at 09:05 ET -> fires via process_sms_queue & process_email_queue
        with (
            patch("apps.sms.monthly_services.timezone.now", return_value=now_ny),
            patch("apps.sms.services.requests.post", side_effect=_mock_jc_ok) as mock_jc,
            patch("apps.sms.email_services.create_gmail_api_session", return_value=MagicMock()),
            patch("apps.sms.email_services.send_mime_message_via_gmail_api") as mock_gmail,
        ):
            sms_res = process_sms_queue(sleep_fn=lambda _s: None)
            email_res = process_email_queue(sleep_fn=lambda _s: None, min_pacing_seconds=0.0)

            assert sms_res["sent"] == 1
            assert mock_jc.call_count == 1
            assert email_res["sent"] == 1
            assert mock_gmail.call_count == 1

            # Second worker tick on the same day -> 100% idempotent (0 new sends)
            sms_res_2 = process_sms_queue(sleep_fn=lambda _s: None)
            email_res_2 = process_email_queue(sleep_fn=lambda _s: None, min_pacing_seconds=0.0)
            assert sms_res_2["sent"] == 0
            assert email_res_2["sent"] == 0
            assert mock_jc.call_count == 1
            assert mock_gmail.call_count == 1

        rule.refresh_from_db()
        assert rule.last_sms_triggered_date == date(2027, 5, 15)
        assert rule.last_email_triggered_date == date(2027, 5, 15)
        assert rule.last_sms_job_id is not None
        assert rule.last_email_campaign_id is not None
        assert SmsMessageLog.objects.filter(
            phone="+17185558888",
            source=SmsMessageLog.Source.AUTO,
            status=SmsMessageLog.Status.SENT,
        ).exists()
        assert EmailRecipientLog.objects.filter(
            email_address="peter.boss@qmltest.com",
            status=EmailRecipientLog.Status.SENT,
        ).exists()

        # Next matching day in same month (e.g. June 1st at 09:00 ET) fires again cleanly!
        next_day_et = datetime(2027, 6, 1, 9, 1, tzinfo=EASTERN_TZ)
        assert enqueue_due_monthly_sms_rules(now=next_day_et)["enqueued_rules"] == 1
        assert enqueue_due_monthly_email_rules(now=next_day_et)["enqueued_rules"] == 1
    finally:
        _cleanup_monthly_mirror(sync_writer_conn)


# ============================================================================
# 4. Views, Staff RBAC (EDIT vs READ_ONLY), Preview, Run Now & CLI Command
# ============================================================================

@pytest.mark.django_db
def test_monthly_outreach_views_rbac_and_cli(client):
    _configure_justcall(is_enabled=True)
    _configure_driver_email(is_enabled=True)

    ops_staff = _make_user("ops_monthly", "Operations", sms_level=StaffModuleAccess.AccessLevel.EDIT)
    ro_staff = _make_user("ro_monthly", "Customer Service", sms_level=StaffModuleAccess.AccessLevel.READ_ONLY)

    # 1. Operations staff (EDIT, non-Admin) creates reusable Boss contact
    client.force_login(ops_staff)
    resp = client.post(
        reverse("sms:outreach_contact_create"),
        {
            "name": "Big Boss",
            "role_label": "Boss",
            "phone": "718-555-7777",
            "email": "bigboss@qmltaxi.com",
            "is_active": "on",
        },
    )
    assert resp.status_code == 302
    contact = OutreachContact.objects.get(name="Big Boss")
    assert contact.phone == "+17185557777"
    assert contact.email == "bigboss@qmltaxi.com"
    assert AuditLog.objects.filter(action="OUTREACH_CONTACT_CREATED", record_id=str(contact.pk)).exists()

    # 2. Operations staff creates multi-day SMS & Email monthly outreach rule
    resp = client.post(
        reverse("sms:monthly_rule_create"),
        {
            "title": "1st & 15th Boss Check-In",
            "channel": "BOTH",
            "days_of_month": ["1", "15", "31"],
            "trigger_time": "09:30",
            "audience_mode": "none",
            "extra_contact_ids": [str(contact.pk)],
            "dedupe_by_phone": "on",
            "sms_body": "Hi {NAME}, monthly check-in.",
            "email_subject": "Monthly Check-In",
            "email_body": "Hello {NAME}, check-in email.",
            "is_active": "on",
        },
    )
    assert resp.status_code == 302
    rule = MonthlyOutreachRule.objects.get(title="1st & 15th Boss Check-In")
    assert rule.days_of_month == [1, 15, 31]
    assert rule.trigger_time == dt_time(9, 30)
    assert list(rule.extra_contacts.all()) == [contact]
    assert AuditLog.objects.filter(action="MONTHLY_OUTREACH_RULE_CREATED", record_id=str(rule.pk)).exists()

    # 3. Dashboard automations tab renders rule + contact cleanly
    dash_resp = client.get(reverse("sms:dashboard") + "?tab=automations")
    assert dash_resp.status_code == 200
    body_html = dash_resp.content.decode("utf-8")
    assert "1st &amp; 15th Boss Check-In" in body_html
    assert "Big Boss" in body_html

    # 4. Dry-Run Preview works for both EDIT and READ_ONLY staff
    prev_resp = client.get(reverse("sms:monthly_rule_preview", args=[rule.pk]))
    assert prev_resp.status_code == 200
    assert "+17185557777" in prev_resp.content.decode("utf-8")
    assert "bigboss@qmltaxi.com" in prev_resp.content.decode("utf-8")

    # 5. Manual Run Now queues both SMS batch job and Email campaign immediately
    run_resp = client.post(reverse("sms:monthly_rule_run", args=[rule.pk]))
    assert run_resp.status_code == 302
    assert SmsBatchJob.objects.filter(label__icontains="1st & 15th Boss Check-In").exists()
    assert EmailCampaign.objects.filter(label__icontains="1st & 15th Boss Check-In").exists()

    # 6. READ_ONLY user can preview, but gets 403 on ALL POST mutations
    client.force_login(ro_staff)
    assert client.get(reverse("sms:monthly_rule_preview", args=[rule.pk])).status_code == 200
    assert client.post(reverse("sms:outreach_contact_create"), {"name": "Nope", "phone": "7185551111"}).status_code == 403
    assert client.post(reverse("sms:outreach_contact_toggle", args=[contact.pk])).status_code == 403
    assert client.post(reverse("sms:outreach_contact_delete", args=[contact.pk])).status_code == 403
    assert client.post(reverse("sms:monthly_rule_create"), {"title": "Nope"}).status_code == 403
    assert client.post(reverse("sms:monthly_rule_toggle", args=[rule.pk])).status_code == 403
    assert client.post(reverse("sms:monthly_rule_run", args=[rule.pk])).status_code == 403
    assert client.post(reverse("sms:monthly_rule_delete", args=[rule.pk])).status_code == 403

    # 7. CLI management command dry-run works cleanly
    out = StringIO()
    call_command("run_monthly_outreach_automations", "--dry-run", "--rule-id", str(rule.pk), stdout=out)
    cli_output = out.getvalue()
    assert "[DRY-RUN]" in cli_output
    assert "SMS=1 sendable" in cli_output
    assert "Email=1 sendable" in cli_output
