"""Tests for the Fleet 2.0 two-layer Theme & Dark Mode System."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core.models import AuditLog, StaffModuleAccess, TenantConfig, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.themes import (
    DEFAULT_MODE,
    DEFAULT_THEME_KEY,
    MODE_COOKIE_NAME,
    THEME_BY_KEY,
    THEME_COOKIE_NAME,
    THEMES,
    normalize_mode,
    normalize_theme_key,
)
from apps.statements.pdf_builder import render_statement_pdf

pytestmark = pytest.mark.django_db

PASSWORD = "StrongThemePassword#2026!"


def _make_user(
    username: str,
    *,
    role_group: str | None = None,
    is_superuser: bool = False,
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
        is_staff=is_superuser,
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


# ============================================================================
# 1. Registry, TenantConfig.default_theme, Admin Edit, AuditLog Diff & RBAC
# ============================================================================


def test_theme_registry_and_tenant_config_default_theme(django_assert_num_queries):
    assert len(THEMES) == 6
    assert set(THEME_BY_KEY.keys()) == {
        "fleet_blue",
        "nyc_taxi",
        "emerald_ops",
        "steel_slate",
        "crimson_dispatch",
        "ocean_teal",
    }
    for spec in THEMES:
        for required_key in (
            "key",
            "label",
            "swatch_hex",
            "meta_theme_color_light",
            "meta_theme_color_dark",
            "pdf_accent_hex",
        ):
            assert spec[required_key].strip()

    assert THEME_BY_KEY["fleet_blue"]["pdf_accent_hex"] == "#0F172A"

    # Strict allowlist normalization (never echoes invalid or XSS payloads)
    assert normalize_theme_key("NYC_TAXI ") == "nyc_taxi"
    assert normalize_theme_key('"><script>alert(1)</script>') == DEFAULT_THEME_KEY
    assert normalize_theme_key("unknown", fallback="ocean_teal") == "ocean_teal"
    assert normalize_mode("DARK ") == "dark"
    assert normalize_mode("system") == "system"
    assert normalize_mode('"><img src=x>') == DEFAULT_MODE

    cfg = TenantConfig.get_solo()
    assert cfg.default_theme == "fleet_blue"

    cache.clear()
    vals = TenantConfig.get_cached_values()
    assert vals["default_theme"] == "fleet_blue"
    assert vals["pdf_accent_hex"] == "#0F172A"

    # Warm cache -> strictly 0 SQL queries
    with django_assert_num_queries(0):
        vals_warm = TenantConfig.get_cached_values()
    assert vals_warm["default_theme"] == "fleet_blue"


def test_admin_edit_default_theme_audit_diff_reset_and_readonly_403(client):
    admin_user = _make_user("theme_admin", role_group="Admin")
    ro_user = _make_user("theme_ro", modules={"contracts": ACCESS_READ_ONLY})
    setter = _make_user("theme_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    garage = _make_user("theme_garage", modules={"garage_check_in": ACCESS_EDIT})

    tenant_url = reverse("tenant_settings")
    reset_url = reverse("tenant_settings_reset")

    for blocked in (ro_user, setter, garage):
        client.force_login(blocked)
        assert client.get(tenant_url).status_code == 403
        assert client.post(tenant_url, {"default_theme": "nyc_taxi"}).status_code == 403
        assert client.post(reset_url).status_code == 403

    client.force_login(admin_user)
    cfg = TenantConfig.get_solo()
    base_payload = {
        "company_name": cfg.company_name,
        "support_phone": cfg.support_phone,
        "leasing_phone": cfg.leasing_phone,
        "office_address_full": cfg.office_address_full,
        "office_address_short": cfg.office_address_short,
        "emergency_alert_email": cfg.emergency_alert_email,
        "emergency_sms_prefix": cfg.emergency_sms_prefix,
        "logo_path": cfg.logo_path,
    }

    # Invalid theme rejected
    r_bad = client.post(
        tenant_url,
        {**base_payload, "default_theme": "neon_hacker_theme"},
    )
    assert r_bad.status_code == 200
    assert TenantConfig.get_solo().default_theme == "fleet_blue"

    # Valid theme saved + AuditLog before/after diff recorded + cache invalidated
    r_ok = client.post(
        tenant_url,
        {**base_payload, "default_theme": "emerald_ops"},
        follow=True,
    )
    assert r_ok.status_code == 200
    cfg.refresh_from_db()
    assert cfg.default_theme == "emerald_ops"
    assert TenantConfig.get_cached_values()["default_theme"] == "emerald_ops"
    assert TenantConfig.get_cached_values()["pdf_accent_hex"] == "#065F46"

    log = AuditLog.objects.filter(
        module="core",
        record_id="tenant_config",
        action="TENANT_CONFIG_UPDATED",
        actor=admin_user,
    ).first()
    assert log is not None
    assert log.diff_json["changed_fields"]["default_theme"] == {
        "old": "fleet_blue",
        "new": "emerald_ops",
    }

    # Reset to default restores fleet_blue and logs diff
    r_reset = client.post(reset_url, follow=True)
    assert r_reset.status_code == 200
    cfg.refresh_from_db()
    assert cfg.default_theme == "fleet_blue"
    reset_log = AuditLog.objects.filter(
        module="core",
        record_id="tenant_config",
        action="TENANT_CONFIG_RESET",
        actor=admin_user,
    ).first()
    assert reset_log is not None
    assert reset_log.diff_json["changed_fields"]["default_theme"] == {
        "old": "emerald_ops",
        "new": "fleet_blue",
    }


# ============================================================================
# 2. SSR Cookie Resolution, XSS Sanitization, READ_ONLY & Call Mode Support
# ============================================================================


def test_ssr_cookie_resolution_and_xss_sanitization(client, seeded_pos_mirror):
    cfg = TenantConfig.get_solo()
    cfg.default_theme = "ocean_teal"
    cfg.save()

    ro_user = _make_user("theme_ssr_ro", modules={"inspections": ACCESS_READ_ONLY})
    client.force_login(ro_user)

    # 1. No cookies -> inherits TenantConfig.default_theme + light mode
    r_default = client.get(reverse("ops_dashboard"))
    assert r_default.status_code == 200
    html_default = r_default.content.decode("utf-8")
    assert 'data-theme="ocean_teal"' in html_default
    assert 'data-mode="light"' in html_default
    assert 'data-resolved-mode="light"' in html_default
    assert 'data-org-theme="ocean_teal"' in html_default
    # Switcher is available to READ_ONLY users (desktop + mobile)
    assert 'id="theme-picker-root"' in html_default
    assert 'data-mobile-theme-switcher="true"' in html_default
    assert 'static/js/theme.js' in html_default

    # 2. Valid cookies -> stamps personal preset + dark mode
    client.cookies[THEME_COOKIE_NAME] = "nyc_taxi"
    client.cookies[MODE_COOKIE_NAME] = "dark"
    r_dark = client.get(reverse("ops_dashboard"))
    assert r_dark.status_code == 200
    html_dark = r_dark.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_dark
    assert 'data-mode="dark"' in html_dark
    assert 'data-resolved-mode="dark"' in html_dark
    assert 'data-org-theme="ocean_teal"' in html_dark
    assert 'content="#0c0a09"' in html_dark

    # 3. System mode stamps data-mode="system" cleanly
    client.cookies[MODE_COOKIE_NAME] = "system"
    r_sys = client.get(reverse("ops_dashboard"))
    html_sys = r_sys.content.decode("utf-8")
    assert 'data-mode="system"' in html_sys

    # 4. Tampered / XSS cookie payloads -> sanitized to org default & light, never echoed!
    xss_theme = '"><script>alert("xss")</script>'
    xss_mode = '" onmouseover="alert(1)'
    client.cookies[THEME_COOKIE_NAME] = xss_theme
    client.cookies[MODE_COOKIE_NAME] = xss_mode
    r_xss = client.get(reverse("ops_dashboard"))
    assert r_xss.status_code == 200
    html_xss = r_xss.content.decode("utf-8")
    assert 'data-theme="ocean_teal"' in html_xss
    assert 'data-mode="light"' in html_xss
    assert 'alert("xss")' not in html_xss
    assert "onmouseover=" not in html_xss


def test_call_mode_setter_can_use_theme_switcher_and_cookies(client, seeded_pos_mirror):
    setter = _make_user("theme_call_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    client.force_login(setter)
    client.cookies[THEME_COOKIE_NAME] = "crimson_dispatch"
    client.cookies[MODE_COOKIE_NAME] = "dark"

    resp = client.get(reverse("crm:lead_queue"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'data-theme="crimson_dispatch"' in html
    assert 'data-mode="dark"' in html
    assert 'id="call-mode-theme-picker-root"' in html
    assert 'id="theme-picker-root"' in html


# ============================================================================
# 3. Public / Auth / MFA / Kiosk Isolation & QR White-Box Protection
# ============================================================================


def test_public_auth_mfa_and_qr_pages_inherit_org_default_and_ignore_stale_cookies(
    client, seeded_pos_mirror
):
    cfg = TenantConfig.get_solo()
    cfg.default_theme = "nyc_taxi"
    cfg.save()

    # Plant stale personal cookies before visiting public/auth pages
    client.cookies[THEME_COOKIE_NAME] = "crimson_dispatch"
    client.cookies[MODE_COOKIE_NAME] = "dark"

    # 1. /login/ inherits org default in light mode
    r_login = client.get(reverse("login"))
    assert r_login.status_code == 200
    html_login = r_login.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_login
    assert 'data-mode="light"' in html_login
    assert 'data-resolved-mode="light"' in html_login
    assert 'content="#1c1917"' in html_login

    # 2. Public /apply/ inherits org default in light mode
    r_apply = client.get(reverse("public_lead_apply"))
    assert r_apply.status_code == 200
    html_apply = r_apply.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_apply
    assert 'data-mode="light"' in html_apply
    assert 'data-resolved-mode="light"' in html_apply

    # 3. Authenticated MFA setup inherits org default, stays light, and protects QR in .f2-qr-safe
    staff = _make_user("theme_mfa_staff", role_group="Admin", modules={"crm": ACCESS_EDIT})
    client.force_login(staff)
    client.cookies[THEME_COOKIE_NAME] = "crimson_dispatch"
    client.cookies[MODE_COOKIE_NAME] = "dark"

    r_mfa_setup = client.get(reverse("account_mfa_setup"))
    assert r_mfa_setup.status_code == 200
    html_mfa_setup = r_mfa_setup.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_mfa_setup
    assert 'data-mode="light"' in html_mfa_setup
    assert "f2-qr-safe" in html_mfa_setup

    # 4. Authenticated MFA verify also inherits org default in light mode
    TOTPDevice.objects.create(user=staff, name="default", confirmed=True)
    r_mfa_verify = client.get(reverse("account_mfa_verify"))
    assert r_mfa_verify.status_code == 200
    html_mfa_verify = r_mfa_verify.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_mfa_verify
    assert 'data-mode="light"' in html_mfa_verify

    # 5. CRM Printable QR Card & CRM Settings QR preview both use .f2-qr-safe
    r_qr_card = client.get(reverse("crm:lead_channel_qr_card") + "?src=WEB&campaign=spring")
    assert r_qr_card.status_code == 200
    html_qr_card = r_qr_card.content.decode("utf-8")
    assert 'data-theme="nyc_taxi"' in html_qr_card
    assert 'data-mode="light"' in html_qr_card
    assert "f2-qr-safe" in html_qr_card

    r_crm_settings = client.get(reverse("crm_settings:crm_settings"))
    assert r_crm_settings.status_code == 200
    assert "f2-qr-safe" in r_crm_settings.content.decode("utf-8")


def test_kiosk_mode_stays_locked_to_org_default_and_light_mode(client, seeded_pos_mirror):
    cfg = TenantConfig.get_solo()
    cfg.default_theme = "emerald_ops"
    cfg.save()

    garage_user = _make_user("theme_kiosk_user", modules={"garage_check_in": ACCESS_EDIT})
    client.force_login(garage_user)
    client.cookies[THEME_COOKIE_NAME] = "crimson_dispatch"
    client.cookies[MODE_COOKIE_NAME] = "dark"

    resp = client.get(reverse("garage_check_in:dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'data-theme="emerald_ops"' in html
    assert 'data-mode="light"' in html
    assert 'data-resolved-mode="light"' in html
    assert "theme-picker-root" not in html


# ============================================================================
# 4. Zero-Query Endpoints, Compiled CSS Guardrails & Typst PDF Accent Parity
# ============================================================================


def test_pwa_and_healthz_query_locks(client, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert client.get("/manifest.webmanifest").status_code == 200

    with django_assert_num_queries(0):
        assert client.get("/sw.js").status_code == 200

    # /healthz/ runs strictly its single `SELECT 1;` liveness check (0 ORM/theme queries)
    with django_assert_num_queries(1):
        resp = client.get("/healthz/")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_compiled_css_and_theme_js_guardrails_present():
    base_dir = Path(django_settings.BASE_DIR)
    compiled_css = (base_dir / "static" / "css" / "tailwind.min.css").read_text(encoding="utf-8")
    theme_js = (base_dir / "static" / "js" / "theme.js").read_text(encoding="utf-8")

    # Guardrail #1: Split button bg/text variables
    assert "--f2-accent-btn-bg" in compiled_css
    assert "--f2-accent-btn-text" in compiled_css
    assert "--f2-accent-text" in compiled_css
    # Guardrail #2: Native dark/light controls via color-scheme
    assert "color-scheme:dark" in compiled_css
    assert "color-scheme:light" in compiled_css
    # QR white-box & print light lock
    assert ".f2-qr-safe" in compiled_css
    assert "@media print" in compiled_css

    # Guardrail #4: Reset clears BOTH cookie (Max-Age=0) and localStorage entry
    assert "Max-Age=0" in theme_js
    assert "localStorage.removeItem(THEME_COOKIE)" in theme_js

    # Dark-mode utility completeness, scoped tab underlines & dynamic Balances row tints
    assert "@media screen" in compiled_css
    assert ".border-b-2.border-slate-900" in compiled_css
    assert "main .border-slate-900" not in compiled_css
    for token in (
        ".bg-yellow-200",
        ".hover\\:bg-yellow-300\\/80:hover",
        ".bg-blue-100",
        ".hover\\:bg-blue-200\\/80:hover",
        ".bg-green-100",
        ".hover\\:bg-green-200\\/80:hover",
        ".bg-red-100",
        ".hover\\:bg-red-200\\/80:hover",
        ".bg-amber-50\\/75",
        ".bg-emerald-50\\/40",
        ".bg-red-50\\/80",
        ".bg-slate-50\\/80",
        ".bg-purple-50",
        ".bg-cyan-50",
        ".bg-teal-50",
        ".af-pill-filled",
        ".af-pill-override",
        ".bg-amber-400.text-slate-950",
        ".bg-yellow-400.text-slate-900",
        ".overflow-x-clip",
    ):
        assert token in compiled_css, f"Missing compiled CSS rule for {token}"

    # Live Driver Email preview must not inject hardcoded dark ink
    sms_email_tpl = (base_dir / "templates" / "sms" / "_tab_email.html").read_text(
        encoding="utf-8"
    )
    assert "color:#1e293b" not in sms_email_tpl

    # App shell uses overflow-x-clip (preserves position: sticky) + min-w-0 on main
    base_tpl = (base_dir / "templates" / "base.html").read_text(encoding="utf-8")
    assert "overflow-x-clip" in base_tpl
    assert 'class="flex-1 min-w-0 w-full max-w-none' in base_tpl


def test_typst_statement_pdfs_compile_with_non_default_theme_and_fallback():
    cfg = TenantConfig.get_solo()
    cfg.default_theme = "nyc_taxi"
    cfg.save()
    vals = TenantConfig.get_cached_values()
    assert vals["pdf_accent_hex"] == "#92400E"

    base_compliance = {
        "med_tlc_insp": "Mar 15, 2027",
        "med_tlc_insp_status": "OK",
        "med_tlc_insp_badge": "",
        "med_mile_run": "Mar 15, 2027",
        "med_mile_run_status": "OK",
        "med_mile_run_badge": "",
        "med_state_insp": "Jun 30, 2027",
        "med_state_insp_status": "OK",
        "med_state_insp_badge": "",
    }

    sec_payload = {
        "role": "SECONDARY",
        "company_name": vals["company_name"],
        "short_name": vals["short_name"],
        "logo_typst_path": "",
        "accent_hex": vals["pdf_accent_hex"],
        "statement_number": "999101",
        "receipt_id": 999101,
        "receipt_date_display": "Dec 20, 2026",
        "period_label": "Dec 14 – Dec 20, 2026",
        "medallion_no": "1A32",
        "plate": "Y12345C",
        "support_contact": vals["support_contact"],
        "compliance": base_compliance,
        "driver": {"driver_id": 10, "name": "Test Shift Driver", "hack_license": "5410001"},
        "hero": {
            "label": "Net Driver Credit Card Earnings",
            "amount_display": "$450.00",
            "tone": "emerald",
            "subtitle": "Strictly your own shift CC earnings",
        },
        "summary": {
            "cc_trips_count": 5,
            "cc_distinct_trips_count": 5,
            "cc_header_count": 5,
            "cc_trips_total_display": "$500.00",
            "cc_adjs_count": 0,
            "cc_adjs_total_display": "$0.00",
            "cc_earnings_total_display": "$500.00",
            "taxes_bridge_display": "-$50.00",
            "taxes_bridge_tone": "red",
            "taxes_is_nonzero": True,
            "ezpass_bridge_display": "$0.00",
            "ezpass_bridge_tone": "slate",
            "ezpass_is_nonzero": False,
            "tickets_bridge_display": "$0.00",
            "tickets_bridge_tone": "slate",
            "tickets_is_nonzero": False,
            "tolls_tickets_bridge_display": "$0.00",
            "tolls_tickets_bridge_tone": "slate",
            "tolls_tickets_is_nonzero": False,
            "net_driver_cc_earnings_display": "$450.00",
            "cash_trips_count": 1,
            "cash_total_display": "$20.00",
            "cash_note": "Cash kept by driver",
            "unassigned_note": "",
        },
        "trip_fee_row": {
            "trips": 5,
            "cc_amt_display": "$500.00",
            "cash_display": "$20.00",
            "mta_display": "$10.00",
            "imp_display": "$10.00",
            "cong_display": "$15.00",
            "crz_display": "$10.00",
            "air_display": "$5.00",
            "total_fees_display": "$50.00",
            "has_activity": True,
        },
        "ezpass": [],
        "tickets": [],
        "cc_trips": [],
        "trip_detail_rows": [],
        "trip_detail_totals": {},
        "trip_detail_has_pending_cc": False,
        "generated_est": "Dec 30, 2026 10:00 AM EST",
    }

    pdf_sec_themed = render_statement_pdf(sec_payload, role="SECONDARY")
    assert pdf_sec_themed.startswith(b"%PDF-")
    assert len(pdf_sec_themed) > 5000

    # Empty / missing accent_hex falls back cleanly to #0F172A without Typst compile error
    sec_payload_missing = dict(sec_payload)
    sec_payload_missing.pop("accent_hex", None)
    pdf_sec_fallback = render_statement_pdf(sec_payload_missing, role="SECONDARY")
    assert pdf_sec_fallback.startswith(b"%PDF-")

    sec_payload_empty = dict(sec_payload, accent_hex="")
    pdf_sec_empty = render_statement_pdf(sec_payload_empty, role="SECONDARY")
    assert pdf_sec_empty.startswith(b"%PDF-")

    # Primary statement compilation with emerald_ops accent_hex
    prim_payload = {
        "role": "PRIMARY",
        "company_name": vals["company_name"],
        "short_name": vals["short_name"],
        "logo_typst_path": "",
        "accent_hex": THEME_BY_KEY["emerald_ops"]["pdf_accent_hex"],
        "statement_number": "999102",
        "receipt_id": 999102,
        "receipt_date_display": "Dec 20, 2026",
        "period_label": "Dec 14 – Dec 20, 2026",
        "medallion_no": "1A32",
        "plate": "Y12345C",
        "vehicle_desc": "2024 Toyota Camry",
        "support_contact": vals["support_contact"],
        "compliance": base_compliance,
        "driver": {
            "driver_id": 10,
            "name": "Test Primary Driver",
            "hack_license": "5410001",
            "lease_type": "Weekly",
        },
        "reconciliation": {"status": "MATCHED", "diff": "0.00", "notes": ""},
        "hero": {
            "label": "Paid to You (ACH)",
            "amount_display": "$325.00",
            "tone": "emerald",
            "subtitle": "Statement settled cleanly",
            "ach_batch": "",
            "ach_date": "",
        },
        "bridge": {
            "cc_trips_count": 5,
            "cc_distinct_trips_count": 5,
            "cc_header_count": 5,
            "cc_trips_total": "500.00",
            "cc_trips_total_display": "$500.00",
            "cc_adjs_count": 0,
            "cc_adjs_total": "0.00",
            "cc_adjs_total_display": "$0.00",
            "cc_earnings_total": "500.00",
            "cc_earnings_total_display": "$500.00",
            "taxes_total_display": "$0.00",
            "taxes_tone": "slate",
            "taxes_is_nonzero": False,
            "leasing_total_display": "-$175.00",
            "leasing_tone": "red",
            "leasing_is_nonzero": True,
            "garage_total_display": "$0.00",
            "garage_tone": "slate",
            "garage_is_nonzero": False,
            "loans_total_display": "$0.00",
            "loans_tone": "slate",
            "loans_is_nonzero": False,
            "other_total_display": "$0.00",
            "other_tone": "slate",
            "other_is_nonzero": False,
            "ezpass_total_display": "$0.00",
            "ezpass_tone": "slate",
            "ezpass_is_nonzero": False,
            "tickets_total_display": "$0.00",
            "tickets_tone": "slate",
            "tickets_is_nonzero": False,
            "total_charges": "-175.00",
            "total_charges_label": "Total Charges & Deductions",
            "total_charges_display": "-$175.00",
            "total_charges_tone": "red",
            "total_charges_is_nonzero": True,
            "previous_balance": "0.00",
            "previous_balance_display": "$0.00",
            "previous_balance_tone": "slate",
            "previous_balance_is_nonzero": False,
            "previous_balance_ref": "",
            "prev_receipt_id": None,
            "payment_amount": "-325.00",
            "payment_amount_display": "-$325.00",
            "show_payment_row": False,
            "payment_row_label": "",
            "payment_row_display": "$0.00",
            "payment_row_tone": "slate",
            "ending_balance": "0.00",
            "ending_balance_display": "$0.00",
            "ending_balance_tone": "slate",
        },
        "settlement_details": [],
        "trip_fee_rows": [],
        "trip_fee_totals": {
            "has_activity": False,
            "trips": 0,
            "cc_amt_display": "$0.00",
            "cash_display": "$0.00",
            "mta_display": "$0.00",
            "imp_display": "$0.00",
            "cong_display": "$0.00",
            "crz_display": "$0.00",
            "air_display": "$0.00",
            "total_fees_display": "$0.00",
        },
        "shift_drivers_summary": [],
        "leasing_items": [],
        "leasing_total_display": "-$175.00",
        "leasing_total_tone": "red",
        "garage_items": [],
        "garage_total_display": "$0.00",
        "garage_total_tone": "slate",
        "loan_deposit_items": [],
        "loans_total_display": "$0.00",
        "loans_total_tone": "slate",
        "other_items": [],
        "other_total_display": "$0.00",
        "other_total_tone": "slate",
        "active_loans": [],
        "savings_summary": None,
        "ezpass": [],
        "ezpass_total_display": "$0.00",
        "tickets": [],
        "tickets_total_display": "$0.00",
        "cc_trips": [],
        "cc_trips_by_driver": [],
        "trip_detail_rows": [],
        "trip_detail_groups": [],
        "trip_detail_totals": {},
        "trip_detail_has_pending_cc": False,
        "secondary_driver_ids": [],
        "generated_est": "Dec 30, 2026 10:00 AM EST",
    }
    pdf_prim = render_statement_pdf(prim_payload, role="PRIMARY")
    assert pdf_prim.startswith(b"%PDF-")
    assert len(pdf_prim) > 5000
