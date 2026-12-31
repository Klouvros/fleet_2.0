"""Phase 1 Enterprise Config Center & Live Settings Wiring Fix tests."""

from __future__ import annotations

from datetime import date, timedelta
from io import StringIO
import json
import logging
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.after_hours.models import AfterHoursCallLog, CallCategory
from apps.after_hours.services import build_emergency_alert_sms
from apps.contracts.models import ContractAlertSettings, OwnerContract
from apps.core.models import (
    AuditLog,
    DashboardSettings,
    OpsModuleSettings,
    StaffModuleAccess,
    TenantConfig,
    User,
    validate_emergency_sms_prefix,
    validate_safe_logo_path,
)
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.pagination import paginate_items
from apps.crm.models import CrmSettings, SalesRepCalendarProfile
from apps.hack_ups.models import HackUpSettings, HackUpVehicle
from apps.notifications.models import SmtpSettings
from apps.notifications.services import _heartbeat_is_fresh, get_ops_dashboard_link
from apps.sms.models import JustCallSettings
from apps.statements.pdf_builder import render_statement_pdf
from apps.tif.models import TifEnrollment, TifQuarterRecord, TifSettings

pytestmark = pytest.mark.django_db

PASSWORD = "StrongFleetPassword#2026!"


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
# 1. TenantConfig Seed Defaults, Zero-Query Caching, Validation & Normalization
# ============================================================================


def test_tenant_config_defaults_caching_invalidation_and_validators(
    client, django_assert_num_queries
):
    cfg = TenantConfig.get_solo()
    assert cfg.company_name == "Queens Medallion Leasing"
    assert cfg.short_name == "QML"
    assert cfg.public_base_url == "https://ops.qmlfleet2.com"
    assert cfg.support_phone == "(718) 784-9292"
    assert cfg.leasing_phone == "917-310-0331"
    assert cfg.office_address_full == "21-03 44th Avenue, Long Island City, NY 11101"
    assert cfg.office_address_short == "21-03 44th Ave LIC"
    assert cfg.default_system_email == "kosta@qmltaxi.com"
    assert cfg.default_driver_email == "drive@qmltaxi.com"
    assert cfg.emergency_alert_email == "answerforceemergency@qmltaxi.com"
    assert cfg.otp_totp_issuer == "Fleet 2.0 (QML)"
    assert cfg.emergency_sms_prefix == "QML"
    assert cfg.logo_path == ""

    # Warm cache -> strictly 0 SQL queries
    vals_cold = TenantConfig.get_cached_values()
    assert vals_cold["short_name"] == "QML"
    with django_assert_num_queries(0):
        vals_warm = TenantConfig.get_cached_values()
    assert vals_warm == vals_cold

    # Trailing slash normalization (Guardrail #1) + immediate invalidation on save
    cfg.public_base_url = "https://ops.acme.example///"
    cfg.company_name = "Acme Cab Fleet"
    cfg.save()
    vals_after = TenantConfig.get_cached_values()
    assert vals_after["public_base_url"] == "https://ops.acme.example"
    assert get_ops_dashboard_link() == "https://ops.acme.example/ops/"
    assert "//ops/" not in get_ops_dashboard_link()

    # Strict GSM-7 ASCII validation for emergency_sms_prefix
    assert validate_emergency_sms_prefix("ACME-NYC 1") == "ACME-NYC 1"
    for bad_prefix in ("", "🚨QML", "QML’s", "A" * 21, "QML!@#"):
        with pytest.raises(ValidationError):
            validate_emergency_sms_prefix(bad_prefix)

    # Path-traversal-safe logo_path validation
    assert validate_safe_logo_path("icons/icon-192.png") == "icons/icon-192.png"
    assert validate_safe_logo_path("") == ""
    for bad_logo in (
        "../config/settings.py",
        "/etc/passwd",
        "icons/../../secret.png",
        "C:\\Windows\\win.ini",
        "icons/nonexistent_logo_xyz.png",
        "js/htmx.min.js",
    ):
        with pytest.raises(ValidationError):
            validate_safe_logo_path(bad_logo)

    # Anonymous zero-query PWA / health endpoints stay 0 SQL queries
    for path in ("/sw.js", "/manifest.webmanifest"):
        with django_assert_num_queries(0):
            assert client.get(path).status_code == 200


# ============================================================================
# 2. TenantConfig RBAC (Superuser vs. Full Admin vs. Non-Admin/Sandboxed) & Reset
# ============================================================================


def test_tenant_config_rbac_superuser_vs_admin_forged_post_audit_and_reset(client):
    su = _make_user("tc_super", is_superuser=True)
    full_admin = _make_user("tc_admin", role_group="Admin")
    ro_staff = _make_user("tc_ro", modules={"contracts": ACCESS_READ_ONLY})
    setter = _make_user("tc_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    garage = _make_user("tc_garage", modules={"garage_check_in": ACCESS_EDIT})

    tenant_url = reverse("tenant_settings")
    reset_url = reverse("tenant_settings_reset")

    # Non-Admin / Read-Only / Sandboxed users get 403 on GET & POST
    for blocked_user in (ro_staff, setter, garage):
        client.force_login(blocked_user)
        assert client.get(tenant_url).status_code == 403
        assert client.post(tenant_url, {"company_name": "Hacked"}).status_code == 403
        assert client.post(reset_url).status_code == 403

    # Full Admin can edit Admin-tier fields, but forged POST cannot modify Superuser-only fields!
    client.force_login(full_admin)
    r_get = client.get(tenant_url)
    assert r_get.status_code == 200

    r_admin_post = client.post(
        tenant_url,
        {
            # Admin-editable fields
            "company_name": "Empire Yellow Fleet",
            "support_phone": "(718) 555-0100",
            "leasing_phone": "917-555-0199",
            "office_address_full": "100 Queens Blvd, LIC, NY 11101",
            "office_address_short": "100 Queens Blvd LIC",
            "emergency_alert_email": "alerts@empire.example",
            "emergency_sms_prefix": "EMPIRE",
            "logo_path": "icons/icon-192.png",
            # Forged Superuser-only fields -> MUST be ignored server-side!
            "short_name": "HACKED",
            "public_base_url": "https://evil.example/",
            "default_system_email": "evil@evil.example",
            "default_driver_email": "evil2@evil.example",
            "otp_totp_issuer": "Evil Issuer",
        },
        follow=True,
    )
    assert r_admin_post.status_code == 200
    cfg = TenantConfig.get_solo()
    assert cfg.company_name == "Empire Yellow Fleet"
    assert cfg.emergency_sms_prefix == "EMPIRE"
    assert cfg.logo_path == "icons/icon-192.png"
    # Superuser fields stayed untouched!
    assert cfg.short_name == "QML"
    assert cfg.public_base_url == "https://ops.qmlfleet2.com"
    assert cfg.default_system_email == "kosta@qmltaxi.com"
    assert cfg.default_driver_email == "drive@qmltaxi.com"
    assert cfg.otp_totp_issuer == "Fleet 2.0 (QML)"

    log_admin = AuditLog.objects.filter(
        module="core", record_id="tenant_config", action="TENANT_CONFIG_UPDATED", actor=full_admin
    ).first()
    assert log_admin is not None
    assert log_admin.diff_json["changed_fields"]["company_name"] == {
        "old": "Queens Medallion Leasing",
        "new": "Empire Yellow Fleet",
    }
    assert "short_name" not in log_admin.diff_json["changed_fields"]

    # Superuser CAN edit Superuser-only fields (with trailing slash stripped)
    client.force_login(su)
    r_su_post = client.post(
        tenant_url,
        {
            "company_name": "Empire Yellow Fleet",
            "support_phone": "(718) 555-0100",
            "leasing_phone": "917-555-0199",
            "office_address_full": "100 Queens Blvd, LIC, NY 11101",
            "office_address_short": "100 Queens Blvd LIC",
            "emergency_alert_email": "alerts@empire.example",
            "emergency_sms_prefix": "EMPIRE",
            "logo_path": "icons/icon-192.png",
            "short_name": "EMP",
            "public_base_url": "https://ops.empire.example/",
            "default_system_email": "sys@empire.example",
            "default_driver_email": "drive@empire.example",
            "otp_totp_issuer": "Empire Fleet 2.0",
        },
        follow=True,
    )
    assert r_su_post.status_code == 200
    cfg.refresh_from_db()
    assert cfg.short_name == "EMP"
    assert cfg.public_base_url == "https://ops.empire.example"
    assert cfg.otp_totp_issuer == "Empire Fleet 2.0"

    # Full Admin Reset -> resets Admin fields ONLY, preserves Superuser fields
    client.force_login(full_admin)
    assert client.post(reset_url, follow=True).status_code == 200
    cfg.refresh_from_db()
    assert cfg.company_name == "Queens Medallion Leasing"
    assert cfg.logo_path == ""
    assert cfg.short_name == "EMP"

    # Superuser Reset -> resets ALL 13 fields back to QML defaults
    client.force_login(su)
    assert client.post(reset_url, follow=True).status_code == 200
    cfg.refresh_from_db()
    assert cfg.short_name == "QML"
    assert cfg.public_base_url == "https://ops.qmlfleet2.com"
    assert AuditLog.objects.filter(
        module="core", record_id="tenant_config", action="TENANT_CONFIG_RESET", actor=su
    ).exists()


# ============================================================================
# 3. Propagation: Typst PDF Compilation w/ Logo, /apply/, Emergency SMS, MFA
# ============================================================================


def test_tenant_config_propagates_to_typst_pdfs_apply_emergency_sms_and_mfa(client):
    cfg = TenantConfig.get_solo()
    cfg.company_name = "Metro Yellow Fleet LLC"
    cfg.short_name = "MYF"
    cfg.support_phone = "(212) 555-0140"
    cfg.leasing_phone = "646-555-0190"
    cfg.office_address_full = "555 5th Ave, New York, NY 10017"
    cfg.office_address_short = "555 5th Ave NYC"
    cfg.emergency_sms_prefix = "MYF"
    cfg.otp_totp_issuer = "Metro Fleet 2.0"
    cfg.logo_path = "icons/icon-192.png"
    cfg.save()

    vals = TenantConfig.get_cached_values()
    assert vals["logo_typst_path"] == "/static/icons/icon-192.png"

    # 1. Real Typst PDF compilation with logo_typst_path (Guardrail #2)
    sec_payload = {
        "role": "SECONDARY",
        "company_name": vals["company_name"],
        "short_name": vals["short_name"],
        "logo_typst_path": vals["logo_typst_path"],
        "statement_number": "999001",
        "receipt_id": 999001,
        "receipt_date_display": "Dec 20, 2026",
        "period_label": "Dec 14 – Dec 20, 2026",
        "medallion_no": "1A32",
        "plate": "Y12345C",
        "support_contact": vals["support_contact"],
        "compliance": {
            "med_tlc_insp": "Mar 15, 2027",
            "med_tlc_insp_status": "OK",
            "med_tlc_insp_badge": "",
            "med_mile_run": "Mar 15, 2027",
            "med_mile_run_status": "OK",
            "med_mile_run_badge": "",
            "med_state_insp": "Jun 30, 2027",
            "med_state_insp_status": "OK",
            "med_state_insp_badge": "",
        },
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
            "cash_note": "Cash kept by driver (informational — not settled by MYF)",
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
    pdf_bytes = render_statement_pdf(sec_payload, role="SECONDARY")
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 5000

    # 2. Public /apply/ renders updated TenantConfig company, address & fallback leasing phone
    crm_cfg = CrmSettings.get_solo()
    crm_cfg.leasing_callback_phone = ""
    crm_cfg.save()
    apply_resp = client.get("/apply/")
    assert apply_resp.status_code == 200
    apply_html = apply_resp.content.decode("utf-8")
    assert "Metro Yellow Fleet LLC" in apply_html
    assert "555 5th Ave, New York, NY 10017" in apply_html
    assert "646-555-0190" in apply_html

    # 3. After-Hours emergency SMS uses updated GSM-7 prefix
    call_log = AfterHoursCallLog(
        retell_call_id="retell-tc-test-1",
        from_number="+19175551111",
        caller_name="John Driver",
        matched_medallion="1A32",
        category=CallCategory.ACCIDENT_REPAIR,
        is_law_enforcement=False,
        started_at=timezone.now(),
    )
    sms_normal = build_emergency_alert_sms(call_log)
    assert sms_normal.startswith("[MYF EMERGENCY]")
    assert len(sms_normal) <= 160

    call_log.is_law_enforcement = True
    sms_le = build_emergency_alert_sms(call_log)
    assert sms_le.startswith("[MYF LE EMERGENCY]")
    assert len(sms_le) <= 160

    # 4. MFA setup renders updated otp_totp_issuer without mutating global settings
    su = _make_user("tc_mfa_su", is_superuser=True)
    client.force_login(su)
    mfa_resp = client.get(reverse("account_mfa_setup"))
    assert mfa_resp.status_code == 200
    assert "Metro Fleet 2.0" in mfa_resp.content.decode("utf-8")
    assert settings.OTP_TOTP_ISSUER == "Fleet 2.0 (QML)"


# ============================================================================
# 4. All 6 Live Wiring Defect Fixes
# ============================================================================


def test_defect1_ops_module_settings_pagination_and_downstream_pause(caplog):
    # Pruned placebo field no longer exists
    assert not hasattr(OpsModuleSettings, "require_audit_notes_on_override")

    ops_cfg = OpsModuleSettings.get_solo()
    ops_cfg.default_page_size = 25
    ops_cfg.auto_sync_downstream_on_bekmans = False
    ops_cfg.save()

    rf = RequestFactory()
    req = rf.get("/ops/test/")
    pg_default = paginate_items(list(range(60)), req)
    assert pg_default["per_page"] == 25
    assert len(pg_default["items"]) == 25

    # Explicit caller override (e.g. C-Suite 52 weeks) still wins
    pg_explicit = paginate_items(list(range(60)), req, per_page=52)
    assert pg_explicit["per_page"] == 52
    assert len(pg_explicit["items"]) == 52

    # sync_mirror_downstream logs WARNING & skips when auto_sync_downstream_on_bekmans=False
    out = StringIO()
    with caplog.at_level(logging.WARNING, logger="fleet2.downstream"):
        call_command("sync_mirror_downstream", "--no-emails", "--no-warm", stdout=out)
    assert "[SKIP]" in out.getvalue()
    assert any("auto_sync_downstream_on_bekmans is OFF" in r.message for r in caplog.records)


def test_defect2_sales_rep_calendar_google_sync_enabled_persists(client):
    admin = _make_user("cal_admin", role_group="Admin", modules={"crm": ACCESS_EDIT})
    rep = _make_user("cal_rep", modules={"crm": ACCESS_EDIT})
    prof = SalesRepCalendarProfile.objects.create(
        user=rep,
        is_leasing_sales_rep=True,
        calendar_sync_mode=SalesRepCalendarProfile.CalendarSyncMode.GOOGLE_CALENDAR_API,
        google_sync_enabled=True,
    )
    client.force_login(admin)

    # Calendar settings page renders the google_sync_enabled checkbox checked
    r_get = client.get(reverse("crm:calendar_settings"))
    assert r_get.status_code == 200
    assert 'name="google_sync_enabled"' in r_get.content.decode("utf-8")

    # Partial POST without sentinel does NOT wipe google_sync_enabled to False
    r_partial = client.post(
        reverse("crm:calendar_settings_save", kwargs={"user_id": rep.pk}),
        {
            "is_leasing_sales_rep": "1",
            "calendar_sync_mode": SalesRepCalendarProfile.CalendarSyncMode.GOOGLE_CALENDAR_API,
            "google_calendar_id": "primary",
            "google_connected_email": "rep@qmltaxi.example",
        },
    )
    assert r_partial.status_code == 302
    prof.refresh_from_db()
    assert prof.google_sync_enabled is True

    # Explicit uncheck WITH sentinel sets google_sync_enabled=False
    r_uncheck = client.post(
        reverse("crm:calendar_settings_save", kwargs={"user_id": rep.pk}),
        {
            "is_leasing_sales_rep": "1",
            "calendar_sync_mode": SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE,
            "google_calendar_id": "primary",
            "google_sync_field_present": "1",
        },
    )
    assert r_uncheck.status_code == 302
    prof.refresh_from_db()
    assert prof.google_sync_enabled is False


def test_defect3_notifications_heartbeat_respects_dashboard_stale_minutes(seeded_pos_mirror):
    now = timezone.now()
    stale_20m = now - timedelta(minutes=20)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_sync_heartbeat SET status = 'OK', last_success_at = %s WHERE job_name = 'pos_full_sync';",
            (stale_20m,),
        )
    seeded_pos_mirror.commit()

    # Default 15m -> 20m-old heartbeat is stale
    dash = DashboardSettings.get_solo()
    dash.bekmans_stale_minutes = 15
    dash.save()
    ok_15, reason_15 = _heartbeat_is_fresh(now)
    assert ok_15 is False
    assert "threshold 15m" in reason_15

    # Raised to 30m -> same 20m-old heartbeat is fresh!
    dash.bekmans_stale_minutes = 30
    dash.save()
    ok_30, reason_30 = _heartbeat_is_fresh(now)
    assert ok_30 is True
    assert reason_30 == ""


def test_defect4_tif_quarter_meets_threshold_cached_zero_n_plus_1(
    django_assert_num_queries,
):
    tif_cfg = TifSettings.get_solo()
    tif_cfg.trip_threshold = 600
    tif_cfg.save()

    enr = TifEnrollment.objects.create(
        medallion_no="9T99",
        vehicle_model="2025 Toyota Sienna",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2025, 1, 15),
    )
    quarters = [
        TifQuarterRecord(
            enrollment=enr,
            year=2025 + (i // 4),
            quarter=(i % 4) + 1,
            quarter_number=i + 1,
            curb_trip_count=650,
        )
        for i in range(16)
    ]

    # Prime cache once, then evaluate all 16 quarters (or 547 medallions) with 0 SQL queries!
    assert TifSettings.get_cached_trip_threshold() == 600
    with django_assert_num_queries(0):
        assert all(q.meets_threshold is True for q in quarters)

    # Raising trip_threshold to 750 invalidates cache immediately
    tif_cfg.trip_threshold = 750
    tif_cfg.save()
    assert TifSettings.get_cached_trip_threshold() == 750
    with django_assert_num_queries(0):
        assert all(q.meets_threshold is False for q in quarters)


def test_defect5_hack_up_create_prefills_defaults_from_hack_up_settings(client):
    admin = _make_user(
        "hu_def_admin", role_group="Admin", modules={"hack_ups": ACCESS_EDIT}
    )
    hu_cfg = HackUpSettings.get_solo()
    hu_cfg.default_hack_type = HackUpVehicle.HackType.RE_HACK
    hu_cfg.default_vehicle_type = HackUpVehicle.VehicleType.HYB
    hu_cfg.save()

    client.force_login(admin)
    resp = client.get(reverse("hack_ups:create"))
    assert resp.status_code == 200
    form = resp.context["form"]
    assert form.initial["hack_type"] == HackUpVehicle.HackType.RE_HACK
    assert form.initial["vehicle_type"] == HackUpVehicle.VehicleType.HYB


def test_defect7_contract_alert_settings_ui_centralized_sms_and_gmail_transport_boundary(
    client, seeded_pos_mirror, settings
):
    admin = _make_user("con_cfg_admin", role_group="Admin")
    ro = _make_user("con_cfg_ro", modules={"contracts": ACCESS_READ_ONLY})

    # Zero secret/key fields on ContractAlertSettings
    field_names = {f.name for f in ContractAlertSettings._meta.get_fields()}
    assert not any(
        tok in name
        for name in field_names
        for tok in ("secret", "password", "api_key", "token")
    )

    url = reverse("contracts_settings:settings")
    client.force_login(ro)
    assert client.get(url).status_code == 403
    assert client.post(url, {"urgent_window_days": "10"}).status_code == 403

    client.force_login(admin)
    r_post = client.post(
        url,
        {
            "ops_emails": "ops-db@acme.example",
            "mgmt_emails": "mgmt-db@acme.example",
            "mgmt_sms_numbers": "+19175550111",
            "urgent_window_days": "10",
            "review_window_days": "45",
            "monday_heartbeat_enabled": "on",
            "sms_alerts_enabled": "on",
        },
        follow=True,
    )
    assert r_post.status_code == 200
    cfg = ContractAlertSettings.get_solo()
    assert cfg.get_ops_email_list() == ["ops-db@acme.example"]
    assert cfg.get_mgmt_email_list() == ["mgmt-db@acme.example"]
    assert cfg.get_mgmt_sms_list() == ["+19175550111"]
    assert cfg.urgent_window_days == 10
    assert cfg.review_window_days == 45
    assert AuditLog.objects.filter(
        module="contracts", action="CONTRACT_ALERT_SETTINGS_UPDATED", actor=admin
    ).exists()

    # Seed an urgent contract (cutoff in 5 days -> M7 milestone triggers email + SMS)
    as_of = date(2026, 6, 10)
    OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Arthur Pendelton",
        counterparty_email="arthur@example.com",
        effective_date=date(2025, 8, 15),
        expiration_date=date(2026, 8, 14),
        notice_days=60,
        auto_renew=False,
        updated_by=admin,
    )

    # Configure centralized JustCallSettings -> SMS routes through apps.sms.services.call_justcall_api
    jc = JustCallSettings.get_solo()
    jc.is_enabled = True
    jc.set_api_key("test_jc_key")
    jc.set_api_secret("test_jc_secret")
    jc.from_number = "+17185550100"
    jc.save()

    # 1. When SmtpSettings has NO Service Account JSON -> email uses Django EmailMessage (mail.outbox), SMS uses apps/sms/
    mail.outbox.clear()
    with patch(
        "apps.sms.services.call_justcall_api",
        return_value={"success": True, "id": "jc-123", "error": ""},
    ) as mock_jc:
        call_command("run_contract_alerts", "--as-of", as_of.isoformat(), stdout=StringIO())
    assert mock_jc.called
    assert mock_jc.call_args[0][0] == "+19175550111"
    assert len(mail.outbox) >= 1
    assert any("mgmt-db@acme.example" in m.to for m in mail.outbox)

    # 2. Guardrail #4: When SmtpSettings HAS a Service Account JSON and Gmail API fails,
    #    MUST NOT fall back to Django SMTP EmailMessage!
    smtp_cfg = SmtpSettings.get_solo()
    smtp_cfg.from_email = "alerts@qmltaxi.com"
    smtp_cfg.set_service_account_json(
        json.dumps(
            {
                "type": "service_account",
                "client_email": "fleet2@example.iam.gserviceaccount.com",
                "private_key": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    )
    smtp_cfg.save()

    from apps.contracts.management.commands.run_contract_alerts import Command as AlertCmd

    mail.outbox.clear()
    with patch(
        "apps.notifications.services.send_mime_message_via_gmail_api",
        side_effect=RuntimeError("Gmail API 503"),
    ):
        ok, err = AlertCmd()._send_email_with_retry(
            subject="Test",
            body="Body",
            recipient="mgmt-db@acme.example",
            cc=[],
        )
    assert ok is False
    assert "Gmail API error" in err
    assert len(mail.outbox) == 0
