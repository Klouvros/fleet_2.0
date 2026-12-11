import base64
import json
from email import message_from_bytes
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, User
from apps.notifications.crypto import decrypt_secret, encrypt_secret
from apps.notifications.models import (
    MedallionRosterSnapshot,
    NotificationDeliveryLog,
    NotificationRule,
    SmtpSettings,
)
from apps.notifications.services import (
    GMAIL_SEND_SCOPE,
    GMAIL_SEND_URL,
    run_medallion_roster_check,
    send_configured_email,
)
from sync_worker.seed_mock_pos import seed_mock_pos


SAMPLE_PRIVATE_KEY = (
    "-----BEGIN PRIVATE KEY-----\n"
    "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQCfakekeymaterial\n"
    "-----END PRIVATE KEY-----\n"
)


def _sample_service_account_json(
    client_email: str = "fleet-mailer@qml-prod.iam.gserviceaccount.com",
) -> str:
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "qml-prod",
            "private_key_id": "key-123456",
            "private_key": SAMPLE_PRIVATE_KEY,
            "client_email": client_email,
            "client_id": "109876543210987654321",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )


def _make_user(username: str, role: str) -> User:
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
    return user


def _assert_secret_not_in_audit_logs(secret: str) -> None:
    for log in AuditLog.objects.all():
        serialized = json.dumps(
            {
                "module": log.module,
                "record_id": log.record_id,
                "action": log.action,
                "diff_json": log.diff_json,
            }
        )
        assert secret not in serialized


@pytest.mark.django_db
def test_fernet_encryption_round_trip_and_password_never_rendered_in_html(client):
    raw_secret = "abcd efgh ijkl mnop"
    ciphertext = encrypt_secret(raw_secret)
    assert ciphertext != raw_secret
    assert raw_secret not in ciphertext
    assert decrypt_secret(ciphertext) == raw_secret

    smtp = SmtpSettings.get_solo()
    smtp.set_password(raw_secret)
    smtp.save()
    smtp.refresh_from_db()
    assert smtp.has_password is True
    assert smtp.encrypted_password != raw_secret
    assert smtp.get_password() == raw_secret

    admin = _make_user("admin_smtp_enc", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    resp = client.get(reverse("notifications:email_settings"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert raw_secret not in body
    assert smtp.encrypted_password not in body
    assert "Password Saved" in body
    assert 'data-settings-nav="true"' in body
    assert "Email &amp; SMTP" in body
    assert "Notifications" in body
    assert "Staff &amp; Access" in body

    # Shared Settings tab bar also renders on Staff & Access pages
    staff_resp = client.get(reverse("staff_directory"))
    assert staff_resp.status_code == 200
    staff_body = staff_resp.content.decode()
    assert 'data-settings-nav="true"' in staff_body
    assert reverse("notifications:email_settings") in staff_body
    assert reverse("notifications:notifications_settings") in staff_body


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["Operations", "Read-Only"])
def test_non_admin_staff_get_403_on_all_settings_routes_and_no_settings_sidebar_link(
    client, role, seeded_pos_mirror
):
    non_admin = _make_user(f"non_admin_{role.lower().replace('-', '_')}", role)
    assert client.login(username=non_admin.username, password="StrongPass#2026!")

    # Settings link must NOT appear in sidebar for non-admins
    ops_body = client.get("/ops/").content.decode()
    assert reverse("notifications:email_settings") not in ops_body

    rule_key = NotificationRule.RULE_MEDALLION_ROSTER_CHANGE
    assert client.get(reverse("notifications:settings_index")).status_code == 403
    assert client.get(reverse("notifications:email_settings")).status_code == 403
    assert client.post(reverse("notifications:email_settings"), {}).status_code == 403
    assert client.post(reverse("notifications:send_test_email"), {"recipient": "a@b.com"}).status_code == 403
    assert client.get(reverse("notifications:notifications_settings")).status_code == 403
    assert client.post(reverse("notifications:run_notifications_now")).status_code == 403
    assert client.post(
        reverse("notifications:toggle_notification_rule", kwargs={"rule_key": rule_key})
    ).status_code == 403
    assert client.post(
        reverse("notifications:update_notification_rule", kwargs={"rule_key": rule_key}),
        {"recipients": "a@b.com"},
    ).status_code == 403


@pytest.mark.django_db
def test_admin_updates_smtp_preserves_blank_password_sends_test_email_and_manages_rules(client):
    admin = _make_user("admin_settings_mgr", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    app_password = "my-super-secret-app-pw"

    # 1. Save SMTP settings with password (explicitly selecting SMTP fallback transport)
    save_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.SMTP,
            "host": "smtp.gmail.com",
            "port": "587",
            "use_tls": "on",
            "username": "kosta@qmltaxi.com",
            "password": app_password,
            "from_email": "kosta@qmltaxi.com",
            "from_name": "Fleet 2.0 Alerts",
        },
    )
    assert save_resp.status_code == 302
    smtp = SmtpSettings.get_solo()
    assert smtp.transport_mode == SmtpSettings.TransportMode.SMTP
    assert smtp.get_password() == app_password

    # 2. Save again with blank password -> preserves existing encrypted password
    save_blank = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.SMTP,
            "host": "smtp.gmail.com",
            "port": "587",
            "use_tls": "on",
            "username": "kosta@qmltaxi.com",
            "password": "",
            "from_email": "kosta@qmltaxi.com",
            "from_name": "QML Fleet Alerts",
        },
    )
    assert save_blank.status_code == 302
    smtp.refresh_from_db()
    assert smtp.from_name == "QML Fleet Alerts"
    assert smtp.get_password() == app_password

    # 3. Send Test Email (mocked SMTP transport)
    with patch(
        "apps.notifications.services.EmailBackend.send_messages",
        return_value=1,
    ) as mock_send:
        test_resp = client.post(
            reverse("notifications:send_test_email"),
            {"recipient": "kosta@qmltaxi.com"},
        )
    assert test_resp.status_code == 302
    assert mock_send.call_count == 1
    assert NotificationDeliveryLog.objects.filter(
        rule_key="smtp_test_email",
        status=NotificationDeliveryLog.Status.SENT,
    ).exists()

    # 4. Toggle notification rule OFF then ON, and update recipients
    rule_key = NotificationRule.RULE_MEDALLION_ROSTER_CHANGE
    rule = NotificationRule.objects.get(rule_key=rule_key)
    assert rule.is_enabled is True

    assert client.post(
        reverse("notifications:toggle_notification_rule", kwargs={"rule_key": rule_key})
    ).status_code == 302
    rule.refresh_from_db()
    assert rule.is_enabled is False

    assert client.post(
        reverse("notifications:toggle_notification_rule", kwargs={"rule_key": rule_key})
    ).status_code == 302
    rule.refresh_from_db()
    assert rule.is_enabled is True

    assert client.post(
        reverse("notifications:update_notification_rule", kwargs={"rule_key": rule_key}),
        {"recipients": "kosta@qmltaxi.com, ops@qmltaxi.com\nKOSTA@qmltaxi.com"},
    ).status_code == 302
    rule.refresh_from_db()
    assert rule.get_recipient_list() == ["kosta@qmltaxi.com", "ops@qmltaxi.com"]

    # Verify AuditLog entries exist and NEVER contain the SMTP password
    assert AuditLog.objects.filter(module="notifications", action="SMTP_SETTINGS_UPDATED").count() == 2
    assert AuditLog.objects.filter(module="notifications", action="NOTIFICATION_RULE_TOGGLED").count() == 2
    assert AuditLog.objects.filter(module="notifications", action="NOTIFICATION_RULE_UPDATED").count() == 1
    _assert_secret_not_in_audit_logs(app_password)


@pytest.mark.django_db
def test_medallion_roster_diff_engine_baseline_diff_guards_and_error_handling(seeded_pos_mirror):
    # Configure encrypted SMTP password & enabled rule (SMTP fallback path)
    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.transport_mode = SmtpSettings.TransportMode.SMTP
    smtp.set_password("test-google-app-pw")
    smtp.save()

    rule = NotificationRule.objects.get(rule_key=NotificationRule.RULE_MEDALLION_ROSTER_CHANGE)
    rule.is_enabled = True
    rule.recipients = "kosta@qmltaxi.com"
    rule.save()

    MedallionRosterSnapshot.objects.all().delete()
    NotificationDeliveryLog.objects.all().delete()

    try:
        # 1. Cold-start baseline seeds silently with 0 emails
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_seed = run_medallion_roster_check(dry_run=False)
        assert res_seed["status"] == NotificationDeliveryLog.Status.BASELINE_SEEDED
        assert mock_send.call_count == 0
        assert MedallionRosterSnapshot.objects.count() == 12
        assert NotificationDeliveryLog.objects.filter(
            status=NotificationDeliveryLog.Status.BASELINE_SEEDED
        ).count() == 1

        # 2. Re-running with no changes sends 0 emails and adds no log spam
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_noop = run_medallion_roster_check(dry_run=False)
        assert res_noop["status"] == "NO_CHANGES"
        assert mock_send.call_count == 0
        assert NotificationDeliveryLog.objects.count() == 1

        # 3. Add 1 new active medallion (9X99) and flip 1 existing medallion (1A32) to SURRENDERED
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, make_year, maker, model,
                    status_id, status, owner_id, owner_name, company_name, synced_at
                )
                VALUES (9999, '9X99', 'Y9999C', '2025', 'TOYOTA', 'CAMRY',
                        0, 'ACTIVE', 501, 'Arthur Pendelton', 'Harbor Cab Holdings', NOW());
                """
            )
            cur.execute(
                """
                UPDATE pos_mirror.pos_medallions
                SET status_id = 2, status = 'SURRENDERED'
                WHERE taxi_id = 101;
                """
            )
        seeded_pos_mirror.commit()

        # Dry run via management command logs DRY_RUN without sending or changing snapshot
        dry_out = StringIO()
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            call_command("check_notifications", "--dry-run", stdout=dry_out)
        assert mock_send.call_count == 0
        assert "DRY_RUN" in dry_out.getvalue()
        assert MedallionRosterSnapshot.objects.filter(medallion_no="1A32").exists()
        assert not MedallionRosterSnapshot.objects.filter(medallion_no="9X99").exists()

        # Live run sends 1 consolidated email naming both 9X99 and 1A32 and updates snapshot
        sent_messages = []

        def _capture_send(self, email_messages):
            sent_messages.extend(email_messages)
            return len(email_messages)

        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            autospec=True,
            side_effect=_capture_send,
        ):
            res_sent = run_medallion_roster_check(dry_run=False)

        assert res_sent["status"] == NotificationDeliveryLog.Status.SENT
        assert res_sent["added"] == ["9X99"]
        assert res_sent["removed"] == ["1A32"]
        assert len(sent_messages) == 1
        msg = sent_messages[0]
        assert msg.subject == "[Fleet 2.0] Medallion Roster Update: +1 Added, -1 Removed"
        assert "9X99" in msg.body
        assert "1A32" in msg.body
        assert "SURRENDERED" in msg.body
        assert msg.to == ["kosta@qmltaxi.com"]

        # Snapshot now reflects 9X99 added and 1A32 removed
        assert MedallionRosterSnapshot.objects.filter(medallion_no="9X99").exists()
        assert not MedallionRosterSnapshot.objects.filter(medallion_no="1A32").exists()
        assert NotificationDeliveryLog.objects.filter(
            status=NotificationDeliveryLog.Status.SENT
        ).count() == 1

        # Re-running immediately sends 0 emails
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_after = run_medallion_roster_check(dry_run=False)
        assert res_after["status"] == "NO_CHANGES"
        assert mock_send.call_count == 0

        # 4. SMTP failure logs FAILED and preserves snapshot so alert retries cleanly
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, status_id, status,
                    owner_id, owner_name, synced_at
                )
                VALUES (9998, '9Y88', 'Y9988C', 0, 'ACTIVE', 502, 'Miriam Goldstein', NOW());
                """
            )
        seeded_pos_mirror.commit()

        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            side_effect=OSError("SMTP authentication failed"),
        ):
            res_fail = run_medallion_roster_check(dry_run=False)
        assert res_fail["status"] == NotificationDeliveryLog.Status.FAILED
        assert not MedallionRosterSnapshot.objects.filter(medallion_no="9Y88").exists()
        fail_log = NotificationDeliveryLog.objects.filter(
            status=NotificationDeliveryLog.Status.FAILED
        ).first()
        assert fail_log is not None
        assert "SMTP authentication failed" in fail_log.error_message

        # 5. Rule disabled (or master_enabled=False) advances snapshot silently, logs SKIPPED_DISABLED, 0 emails
        rule.is_enabled = False
        rule.save()
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_skip = run_medallion_roster_check(dry_run=False)
        assert res_skip["status"] == NotificationDeliveryLog.Status.SKIPPED_DISABLED
        assert mock_send.call_count == 0
        assert MedallionRosterSnapshot.objects.filter(medallion_no="9Y88").exists()

        # Also test master_enabled=False when rule is ON
        rule.is_enabled = True
        rule.save()
        smtp.master_enabled = False
        smtp.save()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, status_id, status,
                    owner_id, owner_name, synced_at
                )
                VALUES (9997, '9Z77', 'Y9977C', 0, 'ACTIVE', 502, 'Miriam Goldstein', NOW());
                """
            )
        seeded_pos_mirror.commit()
        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_master_off = run_medallion_roster_check(dry_run=False)
        assert res_master_off["status"] == NotificationDeliveryLog.Status.SKIPPED_DISABLED
        assert mock_send.call_count == 0
        assert MedallionRosterSnapshot.objects.filter(medallion_no="9Z77").exists()

        # 6. Safety Guard 1: Empty active mirror aborts safely without deleting snapshot or sending email
        smtp.master_enabled = True
        smtp.save()
        snapshot_before_empty = MedallionRosterSnapshot.objects.count()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_medallions SET status_id = 1, status = 'INACTIVE';")
        seeded_pos_mirror.commit()

        with patch(
            "apps.notifications.services.EmailBackend.send_messages",
            return_value=1,
        ) as mock_send:
            res_empty = run_medallion_roster_check(dry_run=False)
        assert res_empty["status"] == "ABORTED_EMPTY_MIRROR"
        assert mock_send.call_count == 0
        assert MedallionRosterSnapshot.objects.count() == snapshot_before_empty
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (9999, 9998, 9997);")
        seeded_pos_mirror.commit()
        seed_mock_pos(seeded_pos_mirror)


@pytest.mark.django_db
def test_gmail_api_service_account_encryption_validation_preservation_and_upload(client):
    admin = _make_user("admin_gmail_sa", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    sa_json = _sample_service_account_json("mailer@qml-prod.iam.gserviceaccount.com")

    # 1. Invalid JSON is rejected with inline error
    bad_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.GMAIL_API,
            "from_email": "kosta@qmltaxi.com",
            "from_name": "Fleet 2.0 Alerts",
            "service_account_json": "{not-valid-json",
        },
    )
    assert bad_resp.status_code == 200
    assert "Invalid JSON format" in bad_resp.content.decode()

    # 2. Missing private_key is rejected
    missing_key_json = json.dumps(
        {
            "type": "service_account",
            "client_email": "mailer@qml-prod.iam.gserviceaccount.com",
        }
    )
    missing_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.GMAIL_API,
            "from_email": "kosta@qmltaxi.com",
            "from_name": "Fleet 2.0 Alerts",
            "service_account_json": missing_key_json,
        },
    )
    assert missing_resp.status_code == 200
    assert "private_key" in missing_resp.content.decode()

    # 3. Valid Service Account JSON saves encrypted at rest and extracts client_email
    save_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.GMAIL_API,
            "from_email": "kosta@qmltaxi.com",
            "from_name": "Fleet 2.0 Alerts",
            "service_account_json": sa_json,
        },
    )
    assert save_resp.status_code == 302
    smtp = SmtpSettings.get_solo()
    assert smtp.transport_mode == SmtpSettings.TransportMode.GMAIL_API
    assert smtp.has_service_account_json is True
    assert smtp.is_configured is True
    assert smtp.service_account_client_email == "mailer@qml-prod.iam.gserviceaccount.com"
    assert SAMPLE_PRIVATE_KEY not in smtp.encrypted_service_account_json
    assert "fakekeymaterial" not in smtp.encrypted_service_account_json
    assert smtp.get_service_account_info()["private_key"] == SAMPLE_PRIVATE_KEY

    # Rendered HTML shows client_email badge and NEVER exposes private key or ciphertext
    page_body = client.get(reverse("notifications:email_settings")).content.decode()
    assert "Service Account Loaded (mailer@qml-prod.iam.gserviceaccount.com)" in page_body
    assert "fakekeymaterial" not in page_body
    assert smtp.encrypted_service_account_json not in page_body

    # 4. Subsequent edit with blank service_account_json preserves saved credentials
    update_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.GMAIL_API,
            "from_email": "alerts@qmltaxi.com",
            "from_name": "QML Alerts",
            "service_account_json": "",
        },
    )
    assert update_resp.status_code == 302
    smtp.refresh_from_db()
    assert smtp.from_email == "alerts@qmltaxi.com"
    assert smtp.service_account_client_email == "mailer@qml-prod.iam.gserviceaccount.com"
    assert smtp.get_service_account_info()["private_key"] == SAMPLE_PRIVATE_KEY

    # 5. Direct .json file upload replaces key cleanly
    uploaded_sa = _sample_service_account_json("uploader@qml-prod.iam.gserviceaccount.com")
    upload_file = SimpleUploadedFile(
        "service-account.json",
        uploaded_sa.encode("utf-8"),
        content_type="application/json",
    )
    upload_resp = client.post(
        reverse("notifications:email_settings"),
        {
            "master_enabled": "on",
            "transport_mode": SmtpSettings.TransportMode.GMAIL_API,
            "from_email": "alerts@qmltaxi.com",
            "from_name": "QML Alerts",
            "service_account_json": "",
            "service_account_file": upload_file,
        },
    )
    assert upload_resp.status_code == 302
    smtp.refresh_from_db()
    assert smtp.service_account_client_email == "uploader@qml-prod.iam.gserviceaccount.com"

    # Private key must NEVER appear in any AuditLog entry
    _assert_secret_not_in_audit_logs("fakekeymaterial")
    _assert_secret_not_in_audit_logs("BEGIN PRIVATE KEY")


@pytest.mark.django_db
def test_gmail_api_transport_payload_headers_test_email_and_error_handling(client):
    admin = _make_user("admin_gmail_send", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    smtp = SmtpSettings.get_solo()
    smtp.transport_mode = SmtpSettings.TransportMode.GMAIL_API
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.from_name = "Fleet 2.0 Alerts"
    smtp.set_service_account_json(_sample_service_account_json())
    smtp.save()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"id": "msg-abc-123"}

    mock_session = MagicMock()
    mock_session.post.return_value = mock_resp

    with (
        patch(
            "apps.notifications.services.service_account.Credentials.from_service_account_info",
            return_value=MagicMock(name="mock_creds"),
        ) as mock_from_info,
        patch(
            "apps.notifications.services.AuthorizedSession",
            return_value=mock_session,
        ) as mock_session_cls,
    ):
        sent = send_configured_email(
            subject="Test Gmail API Subject",
            text_body="Plain body text",
            html_body="<p>HTML body text</p>",
            recipients=["ops@qmltaxi.com"],
            smtp_config=smtp,
        )

    assert sent == 1
    mock_from_info.assert_called_once()
    _, cred_kwargs = mock_from_info.call_args
    assert cred_kwargs["scopes"] == [GMAIL_SEND_SCOPE]
    assert cred_kwargs["subject"] == "kosta@qmltaxi.com"
    mock_session_cls.assert_called_once()

    mock_session.post.assert_called_once()
    post_args, post_kwargs = mock_session.post.call_args
    assert post_args[0] == GMAIL_SEND_URL
    assert post_kwargs["timeout"] == 15
    raw_b64 = post_kwargs["json"]["raw"]
    decoded_mime = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
    parsed = message_from_bytes(decoded_mime)
    assert parsed["Subject"] == "Test Gmail API Subject"
    assert "kosta@qmltaxi.com" in parsed["From"]
    assert parsed["To"] == "ops@qmltaxi.com"
    assert b"Plain body text" in decoded_mime
    assert b"<p>HTML body text</p>" in decoded_mime

    # Manual Send Test Email view dispatches via Gmail API and logs SENT
    mock_session.post.reset_mock()
    with (
        patch(
            "apps.notifications.services.service_account.Credentials.from_service_account_info",
            return_value=MagicMock(name="mock_creds"),
        ),
        patch(
            "apps.notifications.services.AuthorizedSession",
            return_value=mock_session,
        ),
    ):
        test_resp = client.post(
            reverse("notifications:send_test_email"),
            {"recipient": "kosta@qmltaxi.com"},
        )
    assert test_resp.status_code == 302
    assert mock_session.post.call_count == 1
    assert NotificationDeliveryLog.objects.filter(
        rule_key="smtp_test_email",
        status=NotificationDeliveryLog.Status.SENT,
        summary__contains="GMAIL_API",
    ).exists()

    # Non-2xx response from Gmail API raises actionable RuntimeError without leaking secrets
    err_resp = MagicMock()
    err_resp.status_code = 403
    err_resp.json.return_value = {
        "error": {
            "code": 403,
            "message": "Delegation denied for kosta@qmltaxi.com",
            "status": "PERMISSION_DENIED",
        }
    }
    mock_session.post.return_value = err_resp

    with (
        patch(
            "apps.notifications.services.service_account.Credentials.from_service_account_info",
            return_value=MagicMock(name="mock_creds"),
        ),
        patch(
            "apps.notifications.services.AuthorizedSession",
            return_value=mock_session,
        ),
        pytest.raises(RuntimeError) as exc_info,
    ):
        send_configured_email(
            subject="Will Fail",
            text_body="Fail body",
            html_body="",
            recipients=["ops@qmltaxi.com"],
            smtp_config=smtp,
        )

    assert "HTTP 403" in str(exc_info.value)
    assert "Delegation denied" in str(exc_info.value)
    assert "fakekeymaterial" not in str(exc_info.value)


@pytest.mark.django_db
def test_medallion_roster_check_via_gmail_api_success_missing_config_and_failure(seeded_pos_mirror):
    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.transport_mode = SmtpSettings.TransportMode.GMAIL_API
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.encrypted_service_account_json = ""
    smtp.service_account_client_email = ""
    smtp.save()

    rule = NotificationRule.objects.get(rule_key=NotificationRule.RULE_MEDALLION_ROSTER_CHANGE)
    rule.is_enabled = True
    rule.recipients = "kosta@qmltaxi.com"
    rule.save()

    MedallionRosterSnapshot.objects.all().delete()
    NotificationDeliveryLog.objects.all().delete()

    try:
        # 1. Seed baseline silently
        res_seed = run_medallion_roster_check(dry_run=False)
        assert res_seed["status"] == NotificationDeliveryLog.Status.BASELINE_SEEDED

        # Add new active medallion 8G88
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, make_year, maker, model,
                    status_id, status, owner_id, owner_name, company_name, synced_at
                )
                VALUES (9991, '8G88', 'Y8888C', '2025', 'TOYOTA', 'SIENNA',
                        0, 'ACTIVE', 501, 'Arthur Pendelton', 'Harbor Cab Holdings', NOW());
                """
            )
        seeded_pos_mirror.commit()

        # 2. Missing Service Account JSON -> FAILED, snapshot NOT advanced
        res_unconfigured = run_medallion_roster_check(dry_run=False)
        assert res_unconfigured["status"] == NotificationDeliveryLog.Status.FAILED
        assert "Service Account JSON" in res_unconfigured["message"]
        assert not MedallionRosterSnapshot.objects.filter(medallion_no="8G88").exists()

        # 3. Configure Service Account JSON, simulate HTTP 500 -> FAILED, snapshot still NOT advanced
        smtp.set_service_account_json(_sample_service_account_json())
        smtp.save()

        fail_resp = MagicMock()
        fail_resp.status_code = 500
        fail_resp.json.return_value = {"error": {"message": "Backend Error"}}
        mock_session = MagicMock()
        mock_session.post.return_value = fail_resp

        with (
            patch(
                "apps.notifications.services.service_account.Credentials.from_service_account_info",
                return_value=MagicMock(),
            ),
            patch(
                "apps.notifications.services.AuthorizedSession",
                return_value=mock_session,
            ),
        ):
            res_http_fail = run_medallion_roster_check(dry_run=False)
        assert res_http_fail["status"] == NotificationDeliveryLog.Status.FAILED
        assert "Backend Error" in res_http_fail["message"]
        assert not MedallionRosterSnapshot.objects.filter(medallion_no="8G88").exists()

        # 4. Retry succeeds with HTTP 200 -> SENT and snapshot advances to include 8G88
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {"id": "msg-ok-1"}
        mock_session.post.return_value = ok_resp

        with (
            patch(
                "apps.notifications.services.service_account.Credentials.from_service_account_info",
                return_value=MagicMock(),
            ),
            patch(
                "apps.notifications.services.AuthorizedSession",
                return_value=mock_session,
            ),
        ):
            res_ok = run_medallion_roster_check(dry_run=False)
        assert res_ok["status"] == NotificationDeliveryLog.Status.SENT
        assert res_ok["added"] == ["8G88"]
        assert MedallionRosterSnapshot.objects.filter(medallion_no="8G88").exists()
        raw_sent = mock_session.post.call_args.kwargs["json"]["raw"]
        decoded_email = base64.urlsafe_b64decode(raw_sent.encode("ascii"))
        assert b"8G88" in decoded_email
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 9991;")
        seeded_pos_mirror.commit()
        seed_mock_pos(seeded_pos_mirror)
