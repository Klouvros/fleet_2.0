"""Security hardening tests: proxy-aware django-axes, mandatory TOTP MFA, /apply/ throttle, audit logs, deploy checks."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from axes.helpers import get_client_ip_address
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django_otp.oath import totp as generate_totp_code
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.security import generate_totp_qr_svg, get_client_ip
from apps.crm.models import CrmLead

pytestmark = pytest.mark.django_db

PASSWORD = "StrongFleetPassword#2026!"


def _make_user(
    username: str,
    *,
    role_group: str | None = None,
    is_superuser: bool = False,
    is_staff: bool = False,
    has_finance_access: bool = False,
    modules: dict[str, str] | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@qmltaxi.example",
        password=PASSWORD,
        user_type=User.UserType.STAFF,
        is_active=True,
        is_superuser=is_superuser,
        is_staff=is_staff or is_superuser,
        has_finance_access=has_finance_access,
    )
    if role_group:
        grp, _ = Group.objects.get_or_create(name=role_group)
        user.groups.add(grp)
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.create(
            user=user,
            module_key=mod_key,
            access_level=level,
        )
    return user


def _current_totp_str(device: TOTPDevice) -> str:
    return f"{generate_totp_code(device.bin_key, step=device.step, t0=device.t0, digits=device.digits):0{device.digits}d}"


# ============================================================================
# 1. Proxy-Aware IP Extraction & django-axes Lockout Behind Caddy
# ============================================================================


def test_proxy_aware_ip_extraction_matches_axes_and_blocks_xff_spoofing():
    rf = RequestFactory()

    # Single IP forwarded by Caddy -> real client IP, never 127.0.0.1
    req_single = rf.get(
        "/login/",
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.10",
    )
    assert get_client_ip(req_single) == "198.51.100.10"
    assert get_client_ip_address(req_single) == "198.51.100.10"

    # Spoofed leftmost X-Forwarded-For + real client IP appended by Caddy -> strictly rightmost IP
    req_spoofed = rf.get(
        "/login/",
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="1.1.1.1, 198.51.100.10",
    )
    assert get_client_ip(req_spoofed) == "198.51.100.10"
    assert get_client_ip_address(req_spoofed) == "198.51.100.10"

    # Direct request without X-Forwarded-For -> REMOTE_ADDR
    req_direct = rf.get("/login/", REMOTE_ADDR="203.0.113.55")
    assert get_client_ip(req_direct) == "203.0.113.55"
    assert get_client_ip_address(req_direct) == "203.0.113.55"


@override_settings(AXES_ENABLED=True)
def test_axes_proxy_aware_lockout_does_not_lock_127_0_0_1_and_logs_lockout(caplog):
    user_a = _make_user("axes_user_a", modules={"inspections": ACCESS_READ_ONLY})
    user_b = _make_user("axes_user_b", modules={"inspections": ACCESS_READ_ONLY})
    login_url = reverse("login")

    client_attacker = Client()
    with caplog.at_level(logging.WARNING, logger="fleet2.security"):
        for attempt in range(8):
            resp = client_attacker.post(
                login_url,
                {"username": user_a.username, "password": f"WrongPass!{attempt}"},
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_FORWARDED_FOR="198.51.100.10",
            )
            if attempt < 7:
                assert resp.status_code == 200
            else:
                # 8th failure hits AXES_FAILURE_LIMIT = 8 -> HTTP 429 lockout template
                assert resp.status_code == 429
                assert "Sign-In Temporarily Locked" in resp.content.decode("utf-8")

    # Lockout event was explicitly logged to fleet2.security (since AxesCacheHandler skips DB writes)
    assert any(
        "LOGIN_LOCKOUT" in rec.message
        and user_a.username in rec.message
        and "198.51.100.10" in rec.message
        for rec in caplog.records
    )

    # Even with the right password from 198.51.100.10 (or spoofed leftmost header), user_a stays locked
    resp_locked = client_attacker.post(
        login_url,
        {"username": user_a.username, "password": PASSWORD},
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="2.2.2.2, 198.51.100.10",
    )
    assert resp_locked.status_code == 429

    # Same user from a DIFFERENT real client IP behind Caddy (still REMOTE_ADDR=127.0.0.1) succeeds!
    client_other_ip = Client()
    resp_other_ip = client_other_ip.post(
        login_url,
        {"username": user_a.username, "password": PASSWORD},
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.20",
    )
    assert resp_other_ip.status_code == 302
    assert resp_other_ip["Location"] == "/ops/"

    # Different user from the SAME IP (198.51.100.10, REMOTE_ADDR=127.0.0.1) also succeeds!
    client_user_b = Client()
    resp_user_b = client_user_b.post(
        login_url,
        {"username": user_b.username, "password": PASSWORD},
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.10",
    )
    assert resp_user_b.status_code == 302
    assert resp_user_b["Location"] == "/ops/"


# ============================================================================
# 2. Mandatory TOTP MFA (django-otp) for Admin, Superuser, Finance Gate & /admin/
# ============================================================================


@override_settings(FLEET2_ENFORCE_PRIVILEGED_MFA=True)
def test_mfa_mandatory_enrollment_verification_overwrite_block_and_recovery_throttling(
    seeded_pos_mirror,
):
    fin_user = _make_user(
        "mfa_finance_exec",
        has_finance_access=True,
        modules={"csuite": ACCESS_EDIT, "insurance_finance": ACCESS_READ_ONLY},
    )
    admin_user = _make_user("mfa_ops_admin", role_group="Admin", is_staff=True)
    superuser = _make_user("mfa_super", is_superuser=True)

    # 1. Privileged roles without TOTP are forced to /ops/account/mfa/setup/
    for priv_user, target_url in (
        (fin_user, reverse("csuite:dashboard")),
        (fin_user, reverse("insurance:finance_dashboard")),
        (admin_user, reverse("staff_directory")),
        (admin_user, "/admin/"),
        (superuser, "/admin/"),
    ):
        c = Client()
        c.force_login(priv_user)
        resp = c.get(target_url)
        assert resp.status_code == 302
        assert resp["Location"].startswith(reverse("account_mfa_setup"))

    # HTMX request receives 403 + HX-Redirect instead of injecting full HTML into a fragment
    c_htmx = Client()
    c_htmx.force_login(fin_user)
    r_htmx = c_htmx.get(reverse("csuite:dashboard"), HTTP_HX_REQUEST="true")
    assert r_htmx.status_code == 403
    assert r_htmx["HX-Redirect"].startswith(reverse("account_mfa_setup"))

    # 2. Complete QR setup flow for fin_user
    c = Client()
    c.force_login(fin_user)
    r_setup_get = c.get(reverse("account_mfa_setup") + "?next=/ops/finance/csuite/")
    assert r_setup_get.status_code == 200
    setup_html = r_setup_get.content.decode("utf-8")
    assert "<svg" in setup_html
    assert 'viewBox="' in setup_html
    assert 'id="copy-mfa-secret-btn"' in setup_html
    assert "no-store" in r_setup_get["Cache-Control"]

    device = TOTPDevice.objects.get(user=fin_user, confirmed=False)
    qr_svg = generate_totp_qr_svg(device.config_url)
    svg_open_tag = qr_svg.split(">", 1)[0]
    assert "viewBox=" in svg_open_tag
    assert 'width="' not in svg_open_tag
    assert 'height="' not in svg_open_tag
    assert 'class="w-52 h-52 mx-auto"' in svg_open_tag
    raw_secret = r_setup_get.context["secret_key_raw"]
    assert " " not in raw_secret
    assert f'data-secret-raw="{raw_secret}"' in setup_html
    r_setup_post = c.post(
        reverse("account_mfa_setup"),
        {"otp_token": _current_totp_str(device), "next": "/ops/finance/csuite/"},
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.42",
    )
    assert r_setup_post.status_code == 200
    enrolled_html = r_setup_post.content.decode("utf-8")
    assert "Two-Factor Authentication Enabled" in enrolled_html

    device.refresh_from_db()
    assert device.confirmed is True
    static_device = StaticDevice.objects.get(user=fin_user, confirmed=True)
    recovery_tokens = list(static_device.token_set.values_list("token", flat=True))
    assert len(recovery_tokens) == 8

    # Session is now verified -> Finance Gate route opens directly
    r_csuite = c.get(reverse("csuite:dashboard"))
    assert r_csuite.status_code == 200

    # 3. Guardrail #3: Active session with confirmed TOTP CANNOT overwrite device via /ops/account/mfa/setup/
    original_key = device.key
    r_re_setup_get = c.get(reverse("account_mfa_setup"))
    assert r_re_setup_get.status_code == 302
    assert r_re_setup_get["Location"] == reverse("account_mfa_status")
    r_re_setup_post = c.post(reverse("account_mfa_setup"), {"otp_token": "123456"})
    assert r_re_setup_post.status_code == 302
    assert r_re_setup_post["Location"] == reverse("account_mfa_status")
    assert TOTPDevice.objects.filter(user=fin_user).count() == 1
    assert TOTPDevice.objects.get(user=fin_user).key == original_key

    # Privileged user cannot self-disable mandatory MFA
    r_disable = c.post(
        reverse("account_mfa_status"),
        {"action": "disable_mfa", "otp_token": _current_totp_str(device)},
    )
    assert r_disable.status_code == 200
    assert "mandatory" in r_disable.content.decode("utf-8").lower()
    assert TOTPDevice.objects.filter(user=fin_user, confirmed=True).exists()

    # 4. New session requires /ops/account/mfa/verify/ -> single-use recovery code works once & throttles failures
    c2 = Client()
    c2.force_login(fin_user)
    r_blocked = c2.get(reverse("csuite:dashboard"))
    assert r_blocked.status_code == 302
    assert r_blocked["Location"].startswith(reverse("account_mfa_verify"))

    # Bad recovery code increments StaticDevice throttling (verify_is_allowed enforced)
    r_bad_rec = c2.post(
        reverse("account_mfa_verify"),
        {"mode": "recovery", "otp_token": "ZZZZ-ZZZZ", "next": "/ops/finance/csuite/"},
    )
    assert r_bad_rec.status_code == 200
    static_device.refresh_from_db()
    assert static_device.throttling_failure_count == 1
    # Immediate second attempt hits StaticDevice exponential throttle cooldown
    r_throttled = c2.post(
        reverse("account_mfa_verify"),
        {"mode": "recovery", "otp_token": recovery_tokens[0], "next": "/ops/finance/csuite/"},
    )
    assert r_throttled.status_code == 200
    assert "Too many failed verification attempts" in r_throttled.content.decode("utf-8")

    # Reset throttle window to verify valid single-use recovery code succeeds once and cannot be reused
    static_device.throttle_reset()
    first_code = recovery_tokens[0]
    r_ok_rec = c2.post(
        reverse("account_mfa_verify"),
        {
            "mode": "recovery",
            "otp_token": f"{first_code[:4].upper()}-{first_code[4:].upper()}",
            "next": "/ops/finance/csuite/",
        },
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.42",
    )
    assert r_ok_rec.status_code == 302
    assert r_ok_rec["Location"] == "/ops/finance/csuite/"
    assert not StaticToken.objects.filter(device=static_device, token=first_code).exists()
    assert AuditLog.objects.filter(
        actor=fin_user, action="MFA_RECOVERY_CODE_USED"
    ).exists()

    # Reusing the same recovery code in a fresh session fails
    c3 = Client()
    c3.force_login(fin_user)
    r_reuse = c3.post(
        reverse("account_mfa_verify"),
        {"mode": "recovery", "otp_token": first_code, "next": "/ops/finance/csuite/"},
    )
    assert r_reuse.status_code == 200
    assert "Invalid recovery code" in r_reuse.content.decode("utf-8")


@override_settings(FLEET2_ENFORCE_PRIVILEGED_MFA=True)
def test_mfa_opt_in_for_standard_and_sandboxed_staff_and_admin_reset_hierarchy(
    seeded_pos_mirror,
):
    ops_staff = _make_user(
        "mfa_std_ops",
        role_group="Operations",
        modules={"inspections": ACCESS_READ_ONLY},
    )
    garage_kiosk = _make_user(
        "mfa_garage_kiosk",
        modules={"garage_check_in": ACCESS_EDIT},
    )
    lead_setter = _make_user(
        "mfa_lead_setter",
        modules={"crm_leads_setter": ACCESS_EDIT},
    )
    admin_user = _make_user("mfa_admin_mgr", role_group="Admin")
    superuser = _make_user("mfa_super_mgr", is_superuser=True)

    # Standard Operations, garage kiosk, and lead setter bypass mandatory MFA without setup
    for user_obj, url in (
        (ops_staff, reverse("inspections:dashboard")),
        (garage_kiosk, reverse("garage_check_in:dashboard")),
        (lead_setter, reverse("crm:lead_queue")),
    ):
        c = Client()
        c.force_login(user_obj)
        assert c.get(url).status_code == 200

    # Enroll TOTP on admin_user and superuser so admin_user is verified
    admin_dev = TOTPDevice.objects.create(user=admin_user, name="default", confirmed=True)
    TOTPDevice.objects.create(user=superuser, name="default", confirmed=True)
    TOTPDevice.objects.create(user=ops_staff, name="default", confirmed=True)

    c_admin = Client()
    c_admin.force_login(admin_user)
    r_verify = c_admin.post(
        reverse("account_mfa_verify"),
        {"otp_token": _current_totp_str(admin_dev), "next": reverse("staff_directory")},
    )
    assert r_verify.status_code == 302

    # Non-superuser Admin CANNOT reset a Superuser's 2FA (403)
    r_forbid = c_admin.post(reverse("staff_reset_mfa", kwargs={"user_id": superuser.pk}))
    assert r_forbid.status_code == 403
    assert TOTPDevice.objects.filter(user=superuser, confirmed=True).exists()

    # Non-superuser Admin CAN reset standard staff's 2FA + writes STAFF_MFA_RESET AuditLog
    r_reset = c_admin.post(
        reverse("staff_reset_mfa", kwargs={"user_id": ops_staff.pk}),
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.88",
    )
    assert r_reset.status_code == 302
    assert not TOTPDevice.objects.filter(user=ops_staff).exists()
    reset_log = AuditLog.objects.filter(
        actor=admin_user,
        action="STAFF_MFA_RESET",
        record_id=str(ops_staff.pk),
    ).first()
    assert reset_log is not None
    assert reset_log.diff_json["ip"] == "198.51.100.88"

    # CLI break-glass reset_user_mfa clears Superuser's TOTP device cleanly
    call_command("reset_user_mfa", superuser.username)
    assert not TOTPDevice.objects.filter(user=superuser).exists()
    assert AuditLog.objects.filter(
        action="CLI_MFA_RESET", record_id=str(superuser.pk)
    ).exists()


# ============================================================================
# 3. Public /apply/ Honeypot & Proxy-Aware 5/hr Rate Limit
# ============================================================================


def test_public_apply_honeypot_and_spoof_resistant_5_per_hour_throttle(client):
    # Honeypot bot silently dropped without creating CrmLead
    r_bot = client.post(
        "/apply/",
        {
            "full_name": "Spam Bot",
            "phone": "917-555-7100",
            "website_url": "https://evil-spam.example",
        },
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.77",
    )
    assert r_bot.status_code == 200
    assert not CrmLead.objects.filter(phone="+19175557100").exists()

    # 5 valid submissions succeed even when client tries rotating spoofed leftmost X-Forwarded-For
    for i in range(5):
        r_ok = client.post(
            "/apply/",
            {
                "full_name": f"Applicant {i}",
                "phone": f"91755572{i:02d}",
            },
            REMOTE_ADDR="127.0.0.1",
            HTTP_X_FORWARDED_FOR=f"10.0.0.{i + 1}, 198.51.100.77",
        )
        assert r_ok.status_code == 200

    # 6th attempt from same real client IP (even with new spoofed leftmost IP) returns HTTP 429
    r_blocked = client.post(
        "/apply/",
        {
            "full_name": "Applicant 6",
            "phone": "9175557299",
        },
        REMOTE_ADDR="127.0.0.1",
        HTTP_X_FORWARDED_FOR="203.0.113.250, 198.51.100.77",
    )
    assert r_blocked.status_code == 429
    assert not CrmLead.objects.filter(phone="+19175557299").exists()


# ============================================================================
# 4. Sensitive Action Audit Logging (Statements PDF + Finance Gate Exports)
# ============================================================================


def test_sensitive_audit_logging_for_statement_pdfs_and_finance_exports(
    client, seeded_pos_mirror
):
    superuser = _make_user("audit_fin_super", is_superuser=True)
    client.force_login(superuser)

    proxy_headers = {
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_X_FORWARDED_FOR": "1.1.1.1, 198.51.100.99",
    }

    # 1. Statement PDF inline preview & attachment download (mock Typst bytes for speed)
    fake_payload = {
        "receipt_id": 424242,
        "receipt_date": "2026-12-20",
        "medallion_no": "1A32",
        "primary_driver_name": "Marcus Alvarez",
    }
    with (
        patch("apps.statements.views.build_statement_payload", return_value=fake_payload),
        patch("apps.statements.views.render_statement_pdf", return_value=b"%PDF-1.4\n%%EOF\n"),
        patch("apps.statements.views.statement_pdf_filename", return_value="statement_424242.pdf"),
    ):
        pdf_url = reverse(
            "statements:pdf_preview",
            kwargs={"receipt_id": 424242, "role": "primary", "driver_id": 101},
        )
        r_inline = client.get(pdf_url, **proxy_headers)
        assert r_inline.status_code == 200
        assert r_inline["Content-Type"] == "application/pdf"

        r_dl = client.get(pdf_url + "?download=1", **proxy_headers)
        assert r_dl.status_code == 200
        assert r_dl["Content-Disposition"].startswith("attachment;")

    inline_log = AuditLog.objects.filter(
        actor=superuser,
        module="statements",
        action="STATEMENT_PDF_PREVIEW",
        record_id="424242",
    ).first()
    assert inline_log is not None
    assert inline_log.diff_json["ip"] == "198.51.100.99"
    assert inline_log.diff_json["receipt_id"] == 424242
    assert inline_log.timestamp is not None

    dl_log = AuditLog.objects.filter(
        actor=superuser,
        module="statements",
        action="STATEMENT_PDF_DOWNLOAD",
        record_id="424242",
    ).first()
    assert dl_log is not None
    assert dl_log.diff_json["ip"] == "198.51.100.99"

    # 2. Finance Gate exports across all 4 Finance modules write FINANCE_EXPORT AuditLog rows
    finance_exports = [
        ("csuite", "export_budget_csv", reverse("csuite:export_budget")),
        ("insurance_finance", "export_liability_csv", reverse("insurance:export_liability")),
        ("insurance_finance", "export_wc_batch_xlsx", reverse("insurance:export_wc_batch_xlsx")),
        ("tif", "export_tracker_csv", reverse("tif:export_tracker")),
        ("tolls", "export_tolls_csv", reverse("tolls:export_csv")),
    ]
    for expected_module, expected_record_id, url in finance_exports:
        resp = client.get(url, **proxy_headers)
        assert resp.status_code == 200
        log_entry = AuditLog.objects.filter(
            actor=superuser,
            module=expected_module,
            action="FINANCE_EXPORT",
            record_id=expected_record_id,
        ).first()
        assert log_entry is not None, f"Missing AuditLog for {expected_module}:{expected_record_id}"
        assert log_entry.diff_json["ip"] == "198.51.100.99"
        assert log_entry.diff_json["endpoint"] == url
        assert log_entry.timestamp is not None


# ============================================================================
# 5. Production manage.py check --deploy (0 Warnings) & Platform Invariants
# ============================================================================


def test_manage_py_check_deploy_returns_zero_warnings_in_production_mode():
    env = os.environ.copy()
    env["DJANGO_DEBUG"] = "False"
    env["DJANGO_SECRET_KEY"] = (
        "prod-deploy-check-strong-secret-key-at-least-64-chars-long-9x8y7z6w"
    )
    env["DJANGO_SETTINGS_MODULE"] = "config.settings"

    proc = subprocess.run(
        [
            sys.executable,
            "manage.py",
            "check",
            "--deploy",
            "--fail-level",
            "WARNING",
        ],
        cwd=str(settings.BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"check --deploy failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "System check identified no issues" in proc.stdout


def test_security_settings_preserve_pwa_sessions_iframes_and_sw_zero_cache(
    client, django_assert_num_queries
):
    assert settings.X_FRAME_OPTIONS == "SAMEORIGIN"
    assert settings.SESSION_COOKIE_AGE == 604800
    assert settings.SESSION_SAVE_EVERY_REQUEST is False
    assert settings.AXES_HANDLER == "axes.handlers.cache.AxesCacheHandler"
    assert settings.AXES_FAILURE_LIMIT == 8
    assert settings.AXES_COOLOFF_TIME == 0.5
    assert settings.AXES_LOCKOUT_PARAMETERS == [["username", "ip_address"]]
    assert settings.AXES_IPWARE_PROXY_COUNT == 1
    assert settings.AXES_IPWARE_META_PRECEDENCE_ORDER == [
        "HTTP_X_FORWARDED_FOR",
        "REMOTE_ADDR",
    ]

    with django_assert_num_queries(0):
        sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert "no-cache" in sw_resp["Cache-Control"]
