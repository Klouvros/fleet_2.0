import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.crm.models import CrmContact
from apps.sms.email_services import process_email_queue
from apps.sms.models import (
    DriverEmailSettings,
    EmailCampaign,
    EmailRecipientLog,
    EmailTemplate,
    JustCallSettings,
    SmsBatchJob,
    SmsBatchRecipient,
)
from apps.sms.services import (
    parse_eastern_schedule_datetime,
    process_sms_queue,
    render_comms_template,
    resolve_audience_recipients,
)
from sync_worker.sync_pos import ensure_pos_medallions_inspection_columns


def _make_user(
    username: str,
    role: str,
    *,
    modules: dict[str, str] | None = None,
    is_superuser: bool = False,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    mod_map = modules if modules is not None else {"sms": StaffModuleAccess.AccessLevel.EDIT}
    for key, lvl in mod_map.items():
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": lvl},
        )
    return user


def _configure_justcall() -> JustCallSettings:
    cfg = JustCallSettings.get_solo()
    cfg.is_enabled = True
    cfg.set_api_key("JC_KEY_TEST")
    cfg.set_api_secret("JC_SECRET_TEST")
    cfg.from_number = "+12125550100"
    cfg.pacing_ms = 500
    cfg.save()
    return cfg


def _mock_jc_ok(*args, **kwargs):
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = {"data": {"id": "JC-MSG-OK"}}
    resp.text = '{"data":{"id":"JC-MSG-OK"}}'
    return resp


def _seed_comms_mirror(pg_conn) -> None:
    """
    Seed isolated pos_mirror rows for scheduled SMS + Driver Email tests:
    - 8C01 (ACTIVE, Sienna WAV):
      - Driver 9901 (Primary, status_id=0, DOV, phone 212-555-2001, email drv9901@qmltest.com, Hack 8901001)
      - Driver 9902 (Secondary, status_id=1, WKLY, phone 917-555-2002, blank PosDriver email -> CRM fallback, Hack 8901002)
    - 8C02 (ACTIVE, Camry Hybrid):
      - Driver 9903 (Primary, status_id=0, MOD, phone 646-555-2003, NO email anywhere, Hack 8901003)
    """
    base_day = eastern_today()
    tlc_dt = datetime(base_day.year, base_day.month, base_day.day, 10, 0, tzinfo=EASTERN_TZ) + timedelta(days=5)
    with pg_conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9901 AND 9910;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9901 AND 9910;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name,
                maker, model, wav_accessible, tlc_inspection, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9901, "8C01", 0, "ACTIVE", 99010, "Comms Fleet LLC", "Toyota", "Sienna", True, tlc_dt),
                (9902, "8C02", 0, "ACTIVE", 99010, "Comms Fleet LLC", "Toyota", "Camry", False, tlc_dt),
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
                (9901, "Samir", "Patel", "8901001", datetime(2023, 1, 1), "(212) 555-2001", "DRV9901@QMLTEST.COM ", 0, "8C01", "DOV"),
                (9902, "Maria", "Lopez", "8901002", datetime(2023, 2, 1), "(917) 555-2002", "", 1, "8C01", "WKLY"),
                (9903, "Devon", "Brooks", "8901003", datetime(2023, 3, 1), "(646) 555-2003", "bad-email", 0, "8C02", "MOD"),
            ],
        )
    pg_conn.commit()
    CrmContact.objects.update_or_create(
        hack_license="8901002",
        defaults={"first_name": "Maria", "last_name": "Lopez", "email": "maria.crm@qmltest.com"},
    )


def _cleanup_comms_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9901 AND 9910;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9901 AND 9910;")
    pg_conn.commit()


# ============================================================================
# 1. Merge Tag & Eastern Time Helper Coverage
# ============================================================================

def test_render_comms_template_and_eastern_schedule_parsing():
    rendered = render_comms_template(
        "Hi {NAME} ({driver_name}), Med {MEDALLION} / Hack {hack} ({lease_type}) - {INSPECTION}",
        {
            "name": "Samir",
            "full_name": "Samir Patel",
            "medallion": "8C01",
            "hack_license": "8901001",
            "lease_type": "DOV",
            "inspection": "05/12/2026 at 10:00 AM",
        },
    )
    assert rendered == "Hi Samir (Samir Patel), Med 8C01 / Hack 8901001 (DOV) - 05/12/2026 at 10:00 AM"

    utc_dt = parse_eastern_schedule_datetime("2026-06-15T09:30")
    assert utc_dt is not None
    # June is EDT (-04:00), so 09:30 ET == 13:30 UTC
    assert utc_dt.hour == 13 and utc_dt.minute == 30


# ============================================================================
# 2. Scheduled SMS With Dynamic Send-Time Refresh vs Snapshot Mode
# ============================================================================

@pytest.mark.django_db
def test_scheduled_sms_waits_for_due_time_and_refreshes_live_fleet(sync_writer_conn, client):
    _seed_comms_mirror(sync_writer_conn)
    _configure_justcall()
    try:
        ops = _make_user("comms_sms_ops", "Operations")
        client.force_login(ops)

        future_et = to_eastern(timezone.now() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        spec = {"mode": "medallions", "medallions": ["8C01", "8C02"]}
        snap = resolve_audience_recipients(spec, channel="sms")["recipients"]

        resp = client.post(
            reverse("sms:batch_create"),
            {
                "label": "Scheduled Fleet SMS",
                "message_template": "Hi {driver_name}, med {MEDALLION} ({hack} / {lease_type})",
                "recipients_json": json.dumps([
                    {
                        "medallion": r["medallion"],
                        "hack_license": r["hack_license"],
                        "name": r["name"],
                        "full_name": r["full_name"],
                        "phone": r["phone"],
                        "lease_type": r["lease_type"],
                    }
                    for r in snap
                ]),
                "audience_spec_json": json.dumps(spec),
                "scheduled_for": future_et,
                "refresh_recipients_at_send": "on",
            },
        )
        assert resp.status_code == 302
        assert "tab=scheduled" in resp["Location"]

        job = SmsBatchJob.objects.get(label="Scheduled Fleet SMS")
        assert job.status == SmsBatchJob.Status.SCHEDULED
        assert job.refresh_recipients_at_send is True
        assert job.total_count == 3

        # Also confirm entire_fleet spec picks up all seeded active drivers dynamically
        all_phones = {
            r["phone"]
            for r in resolve_audience_recipients({"mode": "entire_fleet"}, channel="sms")["recipients"]
        }
        assert {"+12125552001", "+19175552002", "+16465552003"}.issubset(all_phones)

        # Running queue before scheduled_for arrives MUST NOT dispatch
        with patch("apps.sms.services.requests.post", side_effect=_mock_jc_ok) as mock_post:
            early = process_sms_queue(job_id=job.pk, sleep_fn=lambda _s: None)
            assert early["jobs_processed"] == 0
            assert mock_post.call_count == 0
        job.refresh_from_db()
        assert job.status == SmsBatchJob.Status.SCHEDULED

        # Simulate fleet churn before scheduled time:
        # - Remove Driver 9903 (make inactive status_id=2)
        # - Add new active Driver 9904 on 8C02
        with sync_writer_conn.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_drivers SET status_id = 2 WHERE driver_id = 9903;")
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers (
                    driver_id, first_name, last_name, hack_license, date_hire,
                    cell_phone, email, status_id, medallion_no, lease_type_txt, synced_at
                )
                VALUES (9904, 'Nina', 'Vance', '8901004', NOW(), '(347) 555-2004', 'nina@qmltest.com', 0, '8C02', 'MOD', NOW());
                """
            )
        sync_writer_conn.commit()

        # Move scheduled_for to past and process queue
        SmsBatchJob.objects.filter(pk=job.pk).update(scheduled_for=timezone.now() - timedelta(minutes=1))
        sent_phones: list[str] = []
        sent_bodies: list[str] = []

        def _capture_jc(url, json=None, **kwargs):
            sent_phones.append(json["contact_number"])
            sent_bodies.append(json["body"])
            return _mock_jc_ok()

        with patch("apps.sms.services.requests.post", side_effect=_capture_jc):
            res = process_sms_queue(job_id=job.pk, sleep_fn=lambda _s: None)

        assert res["sent"] == 3
        job.refresh_from_db()
        assert job.status == SmsBatchJob.Status.COMPLETED
        assert job.recipients_refreshed_at is not None
        assert set(sent_phones) == {"+12125552001", "+19175552002", "+13475552004"}
        assert "+16465552003" not in sent_phones
        assert any("Nina Vance, med 8C02 (8901004 / MOD)" in b for b in sent_bodies)
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


@pytest.mark.django_db
def test_scheduled_sms_snapshot_mode_preserves_original_recipients(sync_writer_conn):
    _seed_comms_mirror(sync_writer_conn)
    _configure_justcall()
    try:
        job = SmsBatchJob.objects.create(
            label="Frozen Snapshot SMS",
            source=SmsBatchJob.Source.BATCH,
            message_template="Snapshot for {NAME}",
            status=SmsBatchJob.Status.SCHEDULED,
            scheduled_for=timezone.now() - timedelta(minutes=2),
            refresh_recipients_at_send=False,
            audience_spec={"mode": "entire_fleet"},
            total_count=1,
        )
        SmsBatchRecipient.objects.create(
            job=job,
            medallion_no="8C02",
            hack_license="8901003",
            driver_name="Devon Brooks",
            phone="+16465552003",
            rendered_body="Snapshot for Devon",
        )
        # Deactivate 9903 in mirror — frozen snapshot MUST still send to original recipient
        with sync_writer_conn.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_drivers SET status_id = 2 WHERE driver_id = 9903;")
        sync_writer_conn.commit()

        with patch("apps.sms.services.requests.post", side_effect=_mock_jc_ok) as mock_post:
            res = process_sms_queue(job_id=job.pk, sleep_fn=lambda _s: None)
        assert res["sent"] == 1
        assert mock_post.call_count == 1
        job.refresh_from_db()
        assert job.recipients_refreshed_at is None
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


# ============================================================================
# 3. Driver Email Resolution, Sending, CRM Fallback, Scheduling & Cap
# ============================================================================

@pytest.mark.django_db
def test_driver_email_campaign_create_crm_fallback_and_send(sync_writer_conn, client):
    _seed_comms_mirror(sync_writer_conn)
    try:
        ops = _make_user("comms_email_ops", "Operations")
        client.force_login(ops)

        cfg = DriverEmailSettings.get_solo()
        cfg.from_display_name = "Queens Medallion Leasing"
        cfg.reply_to = "dispatch@qmltaxi.com"
        cfg.pacing_ms = 0
        cfg.save()

        # Verify resolve_recipients?channel=email includes CRM fallback & flags missing email
        res_resp = client.get(
            reverse("sms:resolve_recipients"),
            {"channel": "email", "mode": "lookup", "medallions": "8C01,8C02"},
        )
        assert res_resp.status_code == 200
        payload = res_resp.json()
        emails_by_hack = {r["hack_license"]: r["email"] for r in payload["matched"]}
        assert emails_by_hack["8901001"] == "drv9901@qmltest.com"
        assert emails_by_hack["8901002"] == "maria.crm@qmltest.com"
        assert len(payload["missing_email"]) == 1
        assert payload["missing_email"][0]["hack_license"] == "8901003"

        # Verify entire_fleet channel=email also includes both 8C01 emails
        all_email_resp = client.get(
            reverse("sms:resolve_recipients"),
            {"channel": "email", "mode": "all_fleet"},
        )
        assert {"drv9901@qmltest.com", "maria.crm@qmltest.com"}.issubset(
            {r["email"] for r in all_email_resp.json()["matched"]}
        )

        # Verify WAV filter returns 8C01 (Sienna WAV) and excludes 8C02 (Camry Hybrid)
        wav_resp = client.get(
            reverse("sms:resolve_recipients"),
            {"channel": "email", "mode": "lookup", "wav_only": "1"},
        )
        wav_meds = {r["medallion"] for r in wav_resp.json()["matched"]}
        assert "8C01" in wav_meds
        assert "8C02" not in wav_meds

        # Queue email campaign immediately
        mail.outbox.clear()
        post_resp = client.post(
            reverse("sms:email_campaign_create"),
            {
                "label": "Fleet Safety Bulletin",
                "subject": "Notice for Medallion {MEDALLION}",
                "body": "Hello {driver_name},\nHack {hack} ({lease_type}) update.",
                "recipients_json": json.dumps(payload["matched"]),
                "missing_recipients_json": json.dumps(payload["missing_email"]),
                "audience_spec_json": json.dumps(payload["audience_spec"]),
            },
        )
        assert post_resp.status_code == 302
        camp = EmailCampaign.objects.get(label="Fleet Safety Bulletin")
        assert camp.status == EmailCampaign.Status.QUEUED
        assert camp.total_recipients == 3
        assert camp.skipped_count == 1

        # Run worker command (--no-pacing)
        call_command("process_email_queue", "--campaign-id", str(camp.pk), "--no-pacing")

        camp.refresh_from_db()
        assert camp.status == EmailCampaign.Status.COMPLETED
        assert camp.sent_count == 2
        assert camp.skipped_count == 1
        assert camp.failed_count == 0

        assert len(mail.outbox) == 2
        out_by_to = {m.to[0]: m for m in mail.outbox}
        assert "drv9901@qmltest.com" in out_by_to
        assert "maria.crm@qmltest.com" in out_by_to
        msg1 = out_by_to["drv9901@qmltest.com"]
        assert "Queens Medallion Leasing" in msg1.from_email
        assert msg1.reply_to == ["dispatch@qmltaxi.com"]
        assert msg1.subject == "Notice for Medallion 8C01"
        assert "Hello Samir Patel" in msg1.body
        assert "Hack 8901001 (DOV)" in msg1.body
        assert any(alt[1] == "text/html" for alt in msg1.alternatives)

        assert camp.recipients.filter(status=EmailRecipientLog.Status.SKIPPED, driver_hack="8901003").exists()
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


@pytest.mark.django_db
def test_scheduled_email_refresh_and_daily_send_cap(sync_writer_conn):
    _seed_comms_mirror(sync_writer_conn)
    try:
        cfg = DriverEmailSettings.get_solo()
        cfg.daily_send_cap = 1
        cfg.batch_size = 25
        cfg.pacing_ms = 0
        cfg.save()

        # Future scheduled email campaign
        future_camp = EmailCampaign.objects.create(
            label="Scheduled Policy Email",
            subject="Policy Update {MEDALLION}",
            body="Dear {driver_name}, lease {lease_type}",
            status=EmailCampaign.Status.SCHEDULED,
            scheduled_for=timezone.now() + timedelta(hours=3),
            refresh_recipients_at_send=True,
            audience_spec={"mode": "lease_type", "lease_types": ["DOV"]},
            total_recipients=0,
        )

        mail.outbox.clear()
        early = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
        assert early["campaigns_processed"] == 0
        assert len(mail.outbox) == 0

        # Expand audience to include BOTH drivers on 8C01 (DOV + WKLY) when due
        EmailCampaign.objects.filter(pk=future_camp.pk).update(
            scheduled_for=timezone.now() - timedelta(minutes=1),
            audience_spec={"mode": "medallions", "medallions": ["8C01"]},
        )
        res = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
        # Daily cap is 1: sends 1 email, pauses cleanly leaving 1 PENDING
        assert res["cap_reached"] is True
        assert res["sent"] == 1
        assert len(mail.outbox) == 1

        future_camp.refresh_from_db()
        assert future_camp.recipients_refreshed_at is not None
        assert future_camp.status == EmailCampaign.Status.SENDING
        assert future_camp.recipients.filter(status=EmailRecipientLog.Status.PENDING).count() == 1

        # Raise cap and drain the paused PENDING email cleanly
        cfg.daily_send_cap = 50
        cfg.save()
        res2 = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
        assert res2["sent"] == 1
        assert len(mail.outbox) == 2
        future_camp.refresh_from_db()
        assert future_camp.status == EmailCampaign.Status.COMPLETED
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


# ============================================================================
# 4. Reschedule, Cancel, Templates, Logs, Admin Settings & Strict RBAC
# ============================================================================

@pytest.mark.django_db
def test_cancel_reschedule_email_templates_logs_and_rbac(sync_writer_conn, client):
    _seed_comms_mirror(sync_writer_conn)
    try:
        admin = _make_user(
            "comms_admin",
            "Admin",
            modules={"sms": StaffModuleAccess.AccessLevel.EDIT},
        )
        ops_edit = _make_user(
            "comms_ops_edit",
            "Operations",
            modules={"sms": StaffModuleAccess.AccessLevel.EDIT},
        )
        ops_ro = _make_user(
            "comms_ops_ro",
            "Operations",
            modules={"sms": StaffModuleAccess.AccessLevel.READ_ONLY},
        )

        # Create scheduled SMS + Email jobs
        sms_job = SmsBatchJob.objects.create(
            label="Reschedulable SMS",
            message_template="Test {NAME}",
            status=SmsBatchJob.Status.SCHEDULED,
            scheduled_for=timezone.now() + timedelta(hours=4),
            refresh_recipients_at_send=True,
            audience_spec={"mode": "entire_fleet"},
            created_by=ops_edit,
        )
        email_camp = EmailCampaign.objects.create(
            label="Reschedulable Email",
            subject="Subject {MEDALLION}",
            body="Body {driver_name}",
            status=EmailCampaign.Status.SCHEDULED,
            scheduled_for=timezone.now() + timedelta(hours=5),
            refresh_recipients_at_send=True,
            audience_spec={"mode": "entire_fleet"},
            created_by=ops_edit,
        )

        # READ_ONLY user: can view dashboard/email/scheduled/logs, gets 403 on ALL mutations
        client.force_login(ops_ro)
        for tab in ("batch", "email", "scheduled", "templates", "logs"):
            r = client.get(reverse("sms:dashboard") + f"?tab={tab}")
            assert r.status_code == 200
        assert client.post(reverse("sms:email_campaign_create"), {}).status_code == 403
        assert client.post(reverse("sms:batch_reschedule", args=[sms_job.pk]), {}).status_code == 403
        assert client.post(reverse("sms:batch_cancel", args=[sms_job.pk]), {}).status_code == 403
        assert client.post(reverse("sms:email_campaign_reschedule", args=[email_camp.pk]), {}).status_code == 403
        assert client.post(reverse("sms:email_campaign_cancel", args=[email_camp.pk]), {}).status_code == 403
        assert client.post(reverse("sms:email_template_create"), {}).status_code == 403
        assert client.get(reverse("driver_email_settings:settings")).status_code == 403
        assert client.post(reverse("driver_email_settings:test"), {}).status_code == 403

        # EDIT user (non-Admin): cannot access Admin Driver Email Settings, CAN reschedule/cancel & manage email templates
        client.force_login(ops_edit)
        assert client.get(reverse("driver_email_settings:settings")).status_code == 403

        new_sched_et = to_eastern(timezone.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        assert (
            client.post(
                reverse("sms:batch_reschedule", args=[sms_job.pk]),
                {"scheduled_for": new_sched_et, "refresh_present": "1"},
            ).status_code
            == 302
        )
        sms_job.refresh_from_db()
        assert sms_job.refresh_recipients_at_send is False
        assert AuditLog.objects.filter(action="SMS_BATCH_RESCHEDULED", record_id=str(sms_job.pk)).exists()

        assert (
            client.post(
                reverse("sms:email_campaign_reschedule", args=[email_camp.pk]),
                {
                    "scheduled_for": new_sched_et,
                    "refresh_present": "1",
                    "refresh_recipients_at_send": "on",
                },
            ).status_code
            == 302
        )
        assert AuditLog.objects.filter(action="EMAIL_CAMPAIGN_RESCHEDULED", record_id=str(email_camp.pk)).exists()

        # Cancel both
        assert client.post(reverse("sms:batch_cancel", args=[sms_job.pk])).status_code == 302
        assert client.post(reverse("sms:email_campaign_cancel", args=[email_camp.pk])).status_code == 302
        sms_job.refresh_from_db()
        email_camp.refresh_from_db()
        assert sms_job.status == SmsBatchJob.Status.CANCELLED
        assert email_camp.status == EmailCampaign.Status.CANCELLED

        # Email Template CRUD + CSV export
        assert (
            client.post(
                reverse("sms:email_template_create"),
                {
                    "name": "Annual Inspection Notice",
                    "category": "Compliance",
                    "subject": "TLC Notice for {MEDALLION}",
                    "body": "Hi {driver_name}, check {INSPECTION}.",
                    "is_active": "on",
                },
            ).status_code
            == 302
        )
        tpl = EmailTemplate.objects.get(name="Annual Inspection Notice")
        assert (
            client.post(
                reverse("sms:email_template_edit", args=[tpl.pk]),
                {
                    "name": "Annual Inspection Notice",
                    "category": "TLC",
                    "subject": "Updated TLC Notice for {MEDALLION}",
                    "body": "Hi {driver_name}, please check {INSPECTION}.",
                    "is_active": "on",
                },
            ).status_code
            == 302
        )
        tpl.refresh_from_db()
        assert tpl.category == "TLC"
        csv_resp = client.get(reverse("sms:export_email_logs"))
        assert csv_resp.status_code == 200
        assert "Email Address" in csv_resp.content.decode("utf-8")

        assert client.post(reverse("sms:email_template_delete", args=[tpl.pk])).status_code == 302
        assert not EmailTemplate.objects.filter(pk=tpl.pk).exists()

        # Admin: update Driver Email Settings & send test email (no EMAIL_HOST_PASSWORD leaked)
        client.force_login(admin)
        with patch("config.settings.EMAIL_HOST_PASSWORD", "SUPER_SECRET_APP_PW", create=True):
            get_resp = client.get(reverse("driver_email_settings:settings"))
            assert get_resp.status_code == 200
            assert "SUPER_SECRET_APP_PW" not in get_resp.content.decode("utf-8")

        post_cfg = client.post(
            reverse("driver_email_settings:settings"),
            {
                "is_enabled": "on",
                "from_display_name": "QML Fleet Dispatch",
                "reply_to": "support@qmltaxi.com",
                "daily_send_cap": "1200",
                "batch_size": "30",
                "pacing_ms": "0",
            },
        )
        assert post_cfg.status_code == 302
        cfg = DriverEmailSettings.get_solo()
        assert cfg.from_display_name == "QML Fleet Dispatch"
        assert cfg.daily_send_cap == 1200
        assert cfg.batch_size == 30

        mail.outbox.clear()
        test_resp = client.post(
            reverse("driver_email_settings:test"),
            {"to_email": "verify@qmltaxi.com"},
        )
        assert test_resp.status_code == 302
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == ["verify@qmltaxi.com"]
        assert "QML Fleet Dispatch" in mail.outbox[0].from_email
    finally:
        _cleanup_comms_mirror(sync_writer_conn)
