import base64
from contextlib import contextmanager
from email import message_from_bytes
import io
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.crm.models import CrmContact
from apps.notifications.models import SmtpSettings
from apps.notifications.services import (
    GMAIL_SEND_SCOPE,
    GMAIL_SEND_URL,
    send_configured_email,
)
from apps.sms.email_services import (
    process_email_queue,
    process_inline_email_image,
    send_single_driver_email,
)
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

def _sample_sa_json(
    client_email: str = "fleet2-mailer@qml-project.iam.gserviceaccount.com",
    private_key_tag: str = "SHARED_SECRET_KEY",
) -> str:
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "qml-project",
            "private_key_id": "key123",
            "private_key": f"-----BEGIN PRIVATE KEY-----\n{private_key_tag}\n-----END PRIVATE KEY-----\n",
            "client_email": client_email,
            "client_id": "1234567890",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )


def _seed_notifications_gmail_sa(
    *,
    from_email: str = "kosta@qmltaxi.com",
    client_email: str = "fleet2-mailer@qml-project.iam.gserviceaccount.com",
    private_key_tag: str = "SHARED_SECRET_KEY",
) -> SmtpSettings:
    smtp = SmtpSettings.get_solo()
    smtp.from_email = from_email
    smtp.from_name = "Fleet 2.0 Alerts"
    smtp.set_service_account_json(
        _sample_sa_json(client_email=client_email, private_key_tag=private_key_tag)
    )
    smtp.save()
    return smtp


@contextmanager
def _capture_gmail_api_sends():
    records: list[dict] = []
    cred_calls: list[dict] = []
    sessions_created: list[MagicMock] = []

    def _from_info(info, scopes=None, subject=None):
        cred_calls.append({"info": info, "scopes": scopes, "subject": subject})
        creds = MagicMock(name="mock_sa_creds")
        creds.subject = subject
        return creds

    def _make_session(creds):
        sess = MagicMock(name="mock_authorized_session")

        def _post(url, json=None, timeout=None):
            raw_b64 = (json or {}).get("raw", "")
            raw_bytes = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
            parsed = message_from_bytes(raw_bytes)
            text_parts = [
                p.get_payload(decode=True).decode("utf-8", errors="replace")
                for p in parsed.walk()
                if p.get_content_type() == "text/plain"
            ]
            html_parts = [
                p.get_payload(decode=True).decode("utf-8", errors="replace")
                for p in parsed.walk()
                if p.get_content_type() == "text/html"
            ]
            img_parts = [
                p for p in parsed.walk() if p.get_content_maintype() == "image"
            ]
            records.append(
                {
                    "url": url,
                    "timeout": timeout,
                    "delegated_subject": getattr(creds, "subject", ""),
                    "raw_bytes": raw_bytes,
                    "msg": parsed,
                    "subject": parsed["Subject"] or "",
                    "from_email": parsed["From"] or "",
                    "to": [a.strip() for a in (parsed["To"] or "").split(",") if a.strip()],
                    "reply_to": [a.strip() for a in (parsed["Reply-To"] or "").split(",") if a.strip()],
                    "text_body": text_parts[0] if text_parts else "",
                    "html_body": html_parts[0] if html_parts else "",
                    "inline_parts": img_parts,
                }
            )
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": f"gmail-{len(records)}"}
            return resp

        sess.post.side_effect = _post
        sessions_created.append(sess)
        return sess

    with (
        patch(
            "apps.notifications.services.service_account.Credentials.from_service_account_info",
            side_effect=_from_info,
        ),
        patch(
            "apps.notifications.services.AuthorizedSession",
            side_effect=_make_session,
        ),
    ):
        yield {"sends": records, "cred_calls": cred_calls, "sessions": sessions_created}


@pytest.mark.django_db
def test_driver_email_campaign_create_crm_fallback_and_send(sync_writer_conn, client):
    _seed_comms_mirror(sync_writer_conn)
    _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com")
    try:
        ops = _make_user("comms_email_ops", "Operations")
        client.force_login(ops)

        cfg = DriverEmailSettings.get_solo()
        cfg.from_email = "drive@qmltaxi.com"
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

        # Run worker command (--no-pacing) over mocked Gmail API HTTPS 443 transport
        with _capture_gmail_api_sends() as gmail:
            call_command("process_email_queue", "--campaign-id", str(camp.pk), "--no-pacing")

        camp.refresh_from_db()
        assert camp.status == EmailCampaign.Status.COMPLETED
        assert camp.sent_count == 2
        assert camp.skipped_count == 1
        assert camp.failed_count == 0

        # Batch reused ONE AuthorizedSession delegated to drive@qmltaxi.com
        assert len(gmail["sessions"]) == 1
        assert gmail["cred_calls"][0]["subject"] == "drive@qmltaxi.com"
        assert gmail["cred_calls"][0]["scopes"] == [GMAIL_SEND_SCOPE]
        assert len(gmail["sends"]) == 2
        out_by_to = {s["to"][0]: s for s in gmail["sends"]}
        assert "drv9901@qmltest.com" in out_by_to
        assert "maria.crm@qmltest.com" in out_by_to
        msg1 = out_by_to["drv9901@qmltest.com"]
        assert msg1["url"] == GMAIL_SEND_URL
        assert "Queens Medallion Leasing" in msg1["from_email"]
        assert "drive@qmltaxi.com" in msg1["from_email"]
        assert msg1["reply_to"] == ["dispatch@qmltaxi.com"]
        assert msg1["subject"] == "Notice for Medallion 8C01"
        assert "Hello Samir Patel" in msg1["text_body"]
        assert "Hack 8901001 (DOV)" in msg1["text_body"]
        assert msg1["html_body"]

        assert camp.recipients.filter(status=EmailRecipientLog.Status.SKIPPED, driver_hack="8901003").exists()
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


@pytest.mark.django_db
def test_scheduled_email_refresh_and_daily_send_cap(sync_writer_conn):
    _seed_comms_mirror(sync_writer_conn)
    _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com")
    try:
        cfg = DriverEmailSettings.get_solo()
        cfg.from_email = "drive@qmltaxi.com"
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

        with _capture_gmail_api_sends() as gmail:
            early = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
            assert early["campaigns_processed"] == 0
            assert len(gmail["sends"]) == 0

            # Expand audience to include BOTH drivers on 8C01 (DOV + WKLY) when due
            EmailCampaign.objects.filter(pk=future_camp.pk).update(
                scheduled_for=timezone.now() - timedelta(minutes=1),
                audience_spec={"mode": "medallions", "medallions": ["8C01"]},
            )
            res = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
            # Daily cap is 1: sends 1 email, pauses cleanly leaving 1 PENDING
            assert res["cap_reached"] is True
            assert res["sent"] == 1
            assert len(gmail["sends"]) == 1

            future_camp.refresh_from_db()
            assert future_camp.recipients_refreshed_at is not None
            assert future_camp.status == EmailCampaign.Status.SENDING
            assert future_camp.recipients.filter(status=EmailRecipientLog.Status.PENDING).count() == 1

            # Raise cap and drain the paused PENDING email cleanly
            cfg.daily_send_cap = 50
            cfg.save()
            res2 = process_email_queue(campaign_id=future_camp.pk, sleep_fn=lambda _s: None)
            assert res2["sent"] == 1
            assert len(gmail["sends"]) == 2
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

        # Admin: update Driver Email Settings & send test email (no secret leaked)
        _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com", private_key_tag="SUPER_SECRET_SA_KEY")
        client.force_login(admin)
        get_resp = client.get(reverse("driver_email_settings:settings"))
        assert get_resp.status_code == 200
        assert "SUPER_SECRET_SA_KEY" not in get_resp.content.decode("utf-8")

        post_cfg = client.post(
            reverse("driver_email_settings:settings"),
            {
                "is_enabled": "on",
                "from_email": "drive@qmltaxi.com",
                "from_display_name": "QML Fleet Dispatch",
                "reply_to": "support@qmltaxi.com",
                "daily_send_cap": "1200",
                "batch_size": "30",
                "pacing_ms": "0",
            },
        )
        assert post_cfg.status_code == 302
        cfg = DriverEmailSettings.get_solo()
        assert cfg.effective_from_email == "drive@qmltaxi.com"
        assert cfg.from_display_name == "QML Fleet Dispatch"
        assert cfg.daily_send_cap == 1200
        assert cfg.batch_size == 30

        with _capture_gmail_api_sends() as gmail:
            test_resp = client.post(
                reverse("driver_email_settings:test"),
                {"to_email": "verify@qmltaxi.com"},
            )
        assert test_resp.status_code == 302
        assert len(gmail["sends"]) == 1
        assert gmail["sends"][0]["to"] == ["verify@qmltaxi.com"]
        assert "QML Fleet Dispatch" in gmail["sends"][0]["from_email"]
        assert "drive@qmltaxi.com" in gmail["sends"][0]["from_email"]
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


def _make_test_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (200, 120), mode: str = "RGBA", color=(30, 64, 175, 255)) -> bytes:
    buf = io.BytesIO()
    img = Image.new(mode, size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_process_inline_email_image_optimization_and_validation():
    # 1. Resizes > 900px JPEG to <= 900px wide and generates UUID filename
    wide_bytes = _make_test_image_bytes("JPEG", size=(1400, 700), mode="RGB", color=(15, 23, 42))
    wide_upload = SimpleUploadedFile("camera-photo.jpg", wide_bytes, content_type="image/jpeg")
    processed_jpg = process_inline_email_image(wide_upload)
    assert processed_jpg.name.endswith(".jpg")
    assert processed_jpg.name != "camera-photo.jpg"
    with Image.open(io.BytesIO(processed_jpg.read())) as out_img:
        assert out_img.format == "JPEG"
        assert out_img.width <= 900
        assert out_img.height <= 450

    # 2. Preserves transparent PNG
    rgba_buf = io.BytesIO()
    rgba = Image.new("RGBA", (120, 80), (0, 0, 0, 0))
    rgba.putpixel((10, 10), (220, 38, 38, 128))
    rgba.save(rgba_buf, format="PNG")
    png_upload = SimpleUploadedFile("badge.png", rgba_buf.getvalue(), content_type="image/png")
    processed_png = process_inline_email_image(png_upload)
    assert processed_png.name.endswith(".png")
    with Image.open(io.BytesIO(processed_png.read())) as out_png:
        assert out_png.format == "PNG"
        assert out_png.mode in ("RGBA", "LA")

    # 3. Preserves small animated GIF (distinct frame colors so Pillow retains n_frames=2)
    gif_buf = io.BytesIO()
    f1 = Image.new("RGB", (80, 60), color=(220, 38, 38)).convert("P")
    f2 = Image.new("RGB", (80, 60), color=(37, 99, 235)).convert("P")
    f1.save(gif_buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    gif_upload = SimpleUploadedFile("anim.gif", gif_buf.getvalue(), content_type="image/gif")
    processed_gif = process_inline_email_image(gif_upload)
    assert processed_gif.name.endswith(".gif")

    # 4. Rejects oversized file (> 5 MB)
    huge_upload = SimpleUploadedFile("huge.jpg", b"x" * (5 * 1024 * 1024 + 10), content_type="image/jpeg")
    with pytest.raises(ValueError):
        process_inline_email_image(huge_upload)

    # 5. Rejects SVG and corrupt/non-image payloads
    svg_upload = SimpleUploadedFile("vector.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", content_type="image/svg+xml")
    with pytest.raises(ValueError):
        process_inline_email_image(svg_upload)

    bad_upload = SimpleUploadedFile("notanimage.png", b"<html>not a png</html>", content_type="image/png")
    with pytest.raises(ValueError):
        process_inline_email_image(bad_upload)


@pytest.mark.django_db
def test_inline_image_email_delivery_positions_and_template_clone(client, settings, tmp_path, sync_writer_conn):
    settings.MEDIA_ROOT = str(tmp_path / "email_media")
    _seed_comms_mirror(sync_writer_conn)
    _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com")
    try:
        ops_user = _make_user("comms_img_editor", "OPERATIONS", modules={"sms": StaffModuleAccess.AccessLevel.EDIT})
        client.force_login(ops_user)

        # Create EmailTemplate with inline picture at PLACEHOLDER
        png_upload = SimpleUploadedFile(
            "diagram.png",
            _make_test_image_bytes("PNG", size=(240, 120), mode="RGBA"),
            content_type="image/png",
        )
        tpl_resp = client.post(
            reverse("sms:email_template_create"),
            {
                "name": "TLC Diagram Notice",
                "category": "TLC",
                "subject": "Medallion {MEDALLION} Notice",
                "body": "Top greeting for {driver_name}.\n{image}\nBottom footer.",
                "inline_image": png_upload,
                "inline_image_position": "PLACEHOLDER",
                "inline_image_alt": "TLC Inspection Map <script>alert(1)</script>",
                "is_active": "on",
            },
        )
        assert tpl_resp.status_code == 302
        tpl = EmailTemplate.objects.get(name="TLC Diagram Notice")
        assert tpl.has_inline_image is True

        # Schedule EmailCampaign inheriting the template image
        sched_et = (timezone.now().astimezone(EASTERN_TZ) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        camp_resp = client.post(
            reverse("sms:email_campaign_create"),
            {
                "label": "Scheduled TLC Visual",
                "subject": tpl.subject,
                "body": tpl.body,
                "source_template_id": str(tpl.pk),
                "keep_template_image_present": "1",
                "keep_template_image": "1",
                "inline_image_position": "PLACEHOLDER",
                "inline_image_alt": tpl.inline_image_alt,
                "scheduled_for": sched_et,
                "refresh_present": "1",
                "refresh_recipients_at_send": "on",
                "recipients_json": "[]",
                "missing_recipients_json": "[]",
                "audience_spec_json": json.dumps({"mode": "medallions", "medallions": ["8C01"]}),
            },
        )
        assert camp_resp.status_code == 302
        camp = EmailCampaign.objects.get(label="Scheduled TLC Visual")
        assert camp.has_inline_image is True
        assert camp.inline_image.name != tpl.inline_image.name

        # Deleting template must NOT break cloned campaign image
        assert client.post(reverse("sms:email_template_delete", args=[tpl.pk])).status_code == 302
        camp.refresh_from_db()
        assert camp.has_inline_image is True
        assert camp.inline_image.storage.exists(camp.inline_image.name)

        # Make due & process queue over Gmail API HTTPS 443
        EmailCampaign.objects.filter(pk=camp.pk).update(scheduled_for=timezone.now() - timedelta(minutes=1))
        with _capture_gmail_api_sends() as gmail:
            res = process_email_queue(campaign_id=camp.pk, sleep_fn=lambda _s: None)
            assert res["sent"] == 2
            assert len(gmail["sends"]) == 2

            sent0 = gmail["sends"][0]
            assert sent0["delegated_subject"] == "drive@qmltaxi.com"
            assert "{image}" not in sent0["text_body"]
            assert "Top greeting for" in sent0["text_body"]
            assert "Bottom footer." in sent0["text_body"]

            html_body = sent0["html_body"]
            assert 'src="cid:' in html_body
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_body
            assert "<script>" not in html_body
            # Verify PLACEHOLDER puts image BETWEEN Top greeting and Bottom footer
            assert html_body.index("Top greeting for") < html_body.index('src="cid:') < html_body.index("Bottom footer.")

            raw_mime = sent0["msg"]
            assert raw_mime.get_content_type() == "multipart/related"
            inline_parts = sent0["inline_parts"]
            assert len(inline_parts) == 1
            cid_header = (inline_parts[0].get("Content-ID") or "").strip("<>")
            assert cid_header
            assert f"cid:{cid_header}" in html_body
            assert "inline" in (inline_parts[0].get("Content-Disposition") or "").lower()

            # Verify TOP and BOTTOM placement directly via send_single_driver_email
            payload = {
                "bytes": _make_test_image_bytes("PNG", size=(50, 50)),
                "subtype": "png",
                "cid": "unit-test-cid",
                "filename": "unit-test.png",
            }
            send_single_driver_email(
                to_email="top@qmltest.com",
                subject="Top Test",
                body_text="Body text here",
                inline_image_payload=payload,
                inline_image_position="TOP",
                inline_image_alt="Banner",
            )
            top_html = gmail["sends"][-1]["html_body"]
            assert top_html.index('src="cid:unit-test-cid"') < top_html.index("Body text here")

            send_single_driver_email(
                to_email="bottom@qmltest.com",
                subject="Bottom Test",
                body_text="Body text first",
                inline_image_payload=payload,
                inline_image_position="BOTTOM",
                inline_image_alt="FooterBanner",
            )
            bottom_html = gmail["sends"][-1]["html_body"]
            assert bottom_html.index("Body text first") < bottom_html.index('src="cid:unit-test-cid"')
    finally:
        _cleanup_comms_mirror(sync_writer_conn)


@pytest.mark.django_db
def test_inline_image_preview_send_and_rbac(client, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "email_media")
    _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com")
    editor = _make_user("comms_img_edit2", "OPERATIONS", modules={"sms": StaffModuleAccess.AccessLevel.EDIT})
    reader = _make_user("comms_img_ro", "OPERATIONS", modules={"sms": StaffModuleAccess.AccessLevel.READ_ONLY})
    outsider = _make_user("comms_img_none", "OPERATIONS", modules={"contracts": StaffModuleAccess.AccessLevel.EDIT})
    admin = _make_user("comms_img_admin", "ADMIN", modules={"sms": StaffModuleAccess.AccessLevel.EDIT}, is_superuser=True)

    # Create campaign with inline image directly as editor
    client.force_login(editor)
    upload = SimpleUploadedFile(
        "flyer.png",
        _make_test_image_bytes("PNG", size=(160, 100)),
        content_type="image/png",
    )
    resp = client.post(
        reverse("sms:email_campaign_create"),
        {
            "label": "RBAC Inline Flyer",
            "subject": "Notice {MEDALLION}",
            "body": "Hello {driver_name}",
            "inline_image": upload,
            "inline_image_position": "BOTTOM",
            "recipients_json": json.dumps([{"medallion": "8C01", "hack_license": "8901001", "name": "Samir", "full_name": "Samir Patel", "email": "s@qmltest.com", "lease_type": "DOV"}]),
            "missing_recipients_json": "[]",
            "audience_spec_json": json.dumps({"mode": "medallions", "medallions": ["8C01"]}),
        },
    )
    assert resp.status_code == 302
    camp = EmailCampaign.objects.get(label="RBAC Inline Flyer")
    img_url = reverse("sms:email_inline_image", args=["campaign", camp.pk])

    # Editor & Read-Only can view served image with nosniff; unauthorized user gets 403
    r_edit = client.get(img_url)
    assert r_edit.status_code == 200
    assert r_edit["X-Content-Type-Options"] == "nosniff"
    b"".join(r_edit.streaming_content) if getattr(r_edit, "streaming", False) else r_edit.content

    # Preview-send works for Editor over Gmail API HTTPS 443
    preview_upload = SimpleUploadedFile(
        "preview.png",
        _make_test_image_bytes("PNG", size=(150, 90)),
        content_type="image/png",
    )
    with _capture_gmail_api_sends() as gmail:
        prev_resp = client.post(
            reverse("sms:email_preview_send"),
            {
                "preview_to_email": "ops-me@qmltaxi.com",
                "subject": "Preview {MEDALLION}",
                "body": "Hi {driver_name},\n{image}",
                "inline_image": preview_upload,
                "inline_image_position": "PLACEHOLDER",
                "inline_image_alt": "Preview Graphic",
                "sample_driver_json": json.dumps({"medallion": "8C01", "full_name": "Samir Patel", "name": "Samir"}),
            },
        )
    assert prev_resp.status_code == 200
    assert prev_resp.json()["success"] is True
    assert len(gmail["sends"]) == 1
    assert gmail["sends"][0]["subject"] == "Preview 8C01"
    assert gmail["sends"][0]["msg"].get_content_type() == "multipart/related"

    # Read-Only user can view the image, but gets 403 on mutations
    client.force_login(reader)
    r_ro = client.get(img_url)
    assert r_ro.status_code == 200
    if getattr(r_ro, "streaming", False):
        b"".join(r_ro.streaming_content)

    assert (
        client.post(
            reverse("sms:email_preview_send"),
            {"preview_to_email": "ro@qmltaxi.com", "subject": "S", "body": "B"},
        ).status_code
        == 403
    )
    ro_upload = SimpleUploadedFile("ro.png", _make_test_image_bytes("PNG"), content_type="image/png")
    assert (
        client.post(
            reverse("sms:email_template_create"),
            {"name": "Blocked", "subject": "S", "body": "B", "inline_image": ro_upload},
        ).status_code
        == 403
    )

    # Unauthorized user gets 403 on protected inline image route
    client.force_login(outsider)
    assert client.get(img_url).status_code == 403

    # Admin test email with optional inline image sends multipart/related over Gmail API HTTPS 443
    client.force_login(admin)
    test_upload = SimpleUploadedFile("admin-test.png", _make_test_image_bytes("PNG"), content_type="image/png")
    with _capture_gmail_api_sends() as gmail:
        admin_resp = client.post(
            reverse("driver_email_settings:test"),
            {"to_email": "admin-verify@qmltaxi.com", "inline_image": test_upload},
        )
    assert admin_resp.status_code == 302
    assert len(gmail["sends"]) == 1
    assert gmail["sends"][0]["msg"].get_content_type() == "multipart/related"
    assert "drive@qmltaxi.com" in gmail["sends"][0]["from_email"]


@pytest.mark.django_db
def test_independent_notifications_vs_driver_email_override_and_inheritance(client):
    smtp = _seed_notifications_gmail_sa(
        from_email="kosta@qmltaxi.com",
        client_email="shared-sa@qml-project.iam.gserviceaccount.com",
        private_key_tag="SHARED_SA_KEY",
    )
    driver_cfg = DriverEmailSettings.get_solo()
    driver_cfg.from_email = "drive@qmltaxi.com"
    driver_cfg.from_display_name = "Queens Medallion Leasing"
    driver_cfg.save()

    # 1. Both Notifications (kosta@qmltaxi.com) and Driver Email (drive@qmltaxi.com) inherit shared SA
    with _capture_gmail_api_sends() as gmail:
        send_configured_email(
            subject="Notification Alert",
            text_body="Roster change",
            html_body="<p>Roster change</p>",
            recipients=["kosta@qmltaxi.com"],
            smtp_config=smtp,
        )
        send_single_driver_email(
            to_email="driver@qmltest.com",
            subject="Driver Notice",
            body_text="Check inspection",
        )

    assert len(gmail["cred_calls"]) == 2
    assert gmail["cred_calls"][0]["subject"] == "kosta@qmltaxi.com"
    assert gmail["cred_calls"][0]["info"]["client_email"] == "shared-sa@qml-project.iam.gserviceaccount.com"
    assert "kosta@qmltaxi.com" in gmail["sends"][0]["from_email"]

    assert gmail["cred_calls"][1]["subject"] == "drive@qmltaxi.com"
    assert gmail["cred_calls"][1]["info"]["client_email"] == "shared-sa@qml-project.iam.gserviceaccount.com"
    assert "drive@qmltaxi.com" in gmail["sends"][1]["from_email"]

    # 2. Admin saves dedicated override Service Account JSON + custom sender for Driver Email without touching Notifications
    admin = _make_user("driver_sa_admin", "Admin", modules={"sms": StaffModuleAccess.AccessLevel.EDIT}, is_superuser=True)
    ops = _make_user("driver_sa_ops", "Operations", modules={"sms": StaffModuleAccess.AccessLevel.EDIT})

    client.force_login(ops)
    assert client.post(reverse("driver_email_settings:settings"), {"from_email": "ops@qmltaxi.com"}).status_code == 403

    client.force_login(admin)
    override_json = _sample_sa_json(
        client_email="driver-override@qml-driver.iam.gserviceaccount.com",
        private_key_tag="OVERRIDE_PRIVATE_SECRET_KEY",
    )
    save_resp = client.post(
        reverse("driver_email_settings:settings"),
        {
            "is_enabled": "on",
            "from_email": "drive@qmltaxi.com",
            "from_display_name": "QML Driver Desk",
            "reply_to": "dispatch@qmltaxi.com",
            "daily_send_cap": "1500",
            "batch_size": "25",
            "pacing_ms": "350",
            "service_account_json": override_json,
        },
    )
    assert save_resp.status_code == 302
    driver_cfg.refresh_from_db()
    smtp.refresh_from_db()
    assert driver_cfg.has_service_account_override is True
    assert driver_cfg.service_account_client_email == "driver-override@qml-driver.iam.gserviceaccount.com"
    assert smtp.from_email == "kosta@qmltaxi.com"
    assert smtp.service_account_client_email == "shared-sa@qml-project.iam.gserviceaccount.com"

    # Rendered Admin page shows side-by-side senders & client email, never private key
    page_html = client.get(reverse("driver_email_settings:settings")).content.decode("utf-8")
    assert "kosta@qmltaxi.com" in page_html
    assert "drive@qmltaxi.com" in page_html
    assert "driver-override@qml-driver.iam.gserviceaccount.com" in page_html
    assert "OVERRIDE_PRIVATE_SECRET_KEY" not in page_html

    # Driver Email now uses override credentials while Notifications continues using shared SA
    with _capture_gmail_api_sends() as gmail2:
        send_single_driver_email(to_email="drv@qmltest.com", subject="Override Test", body_text="Hello")
    assert gmail2["cred_calls"][0]["info"]["client_email"] == "driver-override@qml-driver.iam.gserviceaccount.com"
    assert gmail2["cred_calls"][0]["subject"] == "drive@qmltaxi.com"

    # Clearing override reverts cleanly back to inheriting SmtpSettings SA
    client.post(
        reverse("driver_email_settings:settings"),
        {
            "is_enabled": "on",
            "from_email": "drive@qmltaxi.com",
            "from_display_name": "QML Driver Desk",
            "reply_to": "",
            "daily_send_cap": "1500",
            "batch_size": "25",
            "pacing_ms": "350",
            "clear_service_account_override": "1",
        },
    )
    driver_cfg.refresh_from_db()
    assert driver_cfg.has_service_account_override is False
    assert driver_cfg.delivery_status["credential_source"] == "inherited"


@pytest.mark.django_db
def test_driver_email_gmail_api_retries_429_and_worker_isolates_403_errors():
    _seed_notifications_gmail_sa(from_email="kosta@qmltaxi.com")
    cfg = DriverEmailSettings.get_solo()
    cfg.from_email = "drive@qmltaxi.com"
    cfg.save()

    # 1. HTTP 429 retries with 1.5s backoff and succeeds
    resp_429 = MagicMock(status_code=429, text="Rate Limit Exceeded")
    resp_429.json.return_value = {"error": {"message": "Rate Limit Exceeded"}}
    resp_200 = MagicMock(status_code=200)
    resp_200.json.return_value = {"id": "ok"}

    mock_session = MagicMock()
    mock_session.post.side_effect = [resp_429, resp_200]
    sleeps = []
    with (
        patch("apps.notifications.services.service_account.Credentials.from_service_account_info", return_value=MagicMock()),
        patch("apps.notifications.services.AuthorizedSession", return_value=mock_session),
    ):
        send_single_driver_email(
            to_email="d@qmltest.com",
            subject="Retry Test",
            body_text="Hi",
            sleep_fn=sleeps.append,
        )
    assert sleeps == [1.5]
    assert mock_session.post.call_count == 2

    # 2. Persistent 403 fails recipient 1 cleanly onto EmailRecipientLog while recipient 2 in same batch succeeds
    camp = EmailCampaign.objects.create(
        label="Gmail API Batch Error Isolation",
        subject="Notice",
        body="Body",
        status=EmailCampaign.Status.QUEUED,
        total_recipients=2,
    )
    r1 = EmailRecipientLog.objects.create(
        campaign=camp,
        medallion_no="8C01",
        driver_hack="8901001",
        driver_name="First Driver",
        email_address="bad@qmltest.com",
        rendered_subject="Notice",
        rendered_body="Body",
        status=EmailRecipientLog.Status.PENDING,
    )
    r2 = EmailRecipientLog.objects.create(
        campaign=camp,
        medallion_no="8C02",
        driver_hack="8901002",
        driver_name="Second Driver",
        email_address="good@qmltest.com",
        rendered_subject="Notice",
        rendered_body="Body",
        status=EmailRecipientLog.Status.PENDING,
    )

    resp_403 = MagicMock(status_code=403, text="Forbidden")
    resp_403.json.return_value = {"error": {"message": "Delegation denied"}}
    batch_session = MagicMock()
    batch_session.post.side_effect = [resp_403, resp_200]

    worker_sleeps = []
    with (
        patch("apps.notifications.services.service_account.Credentials.from_service_account_info", return_value=MagicMock()),
        patch("apps.notifications.services.AuthorizedSession", return_value=batch_session) as mock_sess_cls,
        patch("apps.sms.email_services.time.sleep", side_effect=worker_sleeps.append),
    ):
        call_command("process_email_queue", "--campaign-id", str(camp.pk))

    r1.refresh_from_db()
    r2.refresh_from_db()
    camp.refresh_from_db()
    assert mock_sess_cls.call_count == 1
    assert r1.status == EmailRecipientLog.Status.FAILED
    assert "Gmail API error (HTTP 403): Delegation denied" in r1.error_message
    assert r2.status == EmailRecipientLog.Status.SENT
    assert camp.sent_count == 1
    assert camp.failed_count == 1
    assert worker_sleeps == [0.5]
