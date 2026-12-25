"""Comprehensive verification suite for QML Driver Leasing Leads & Appointments."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.after_hours.models import AfterHoursCallLog, AfterHoursSettings, CallCategory
from apps.after_hours.services import sign_retell_payload
from apps.core.cache_utils import invalidate_after_hours_cache
from apps.core.models import StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY, ADMIN_GROUP_NAME
from apps.core.time_utils import EASTERN_TZ
from apps.crm.calendar_services import (
    build_appointment_confirmation_sms,
    build_appointment_ics,
    build_appointment_reminder_2h_sms,
    build_google_calendar_url,
    send_due_appointment_reminders,
)
from apps.crm.lead_services import (
    SOCRATA_MAX_BATCH_SIZE,
    ingest_lead,
    query_socrata_tlc_batch,
    sanitize_tlc_hack_digits,
    seed_qml_winback_leads,
)
from apps.crm.models import (
    CrmAppointment,
    CrmContact,
    CrmLead,
    CrmLeadActivity,
    CrmLeadSuppression,
    CrmSettings,
    CrmTlcStatus,
    SalesRepCalendarProfile,
)
from apps.insurance.models import NotApprovedDriver
from apps.notifications.models import SmtpSettings
from apps.sms.models import SmsBatchJob, SmsBatchRecipient
from apps.sms.services import estimate_sms_segments


def _make_user(
    username: str,
    *,
    email: str = "",
    is_superuser: bool = False,
    is_admin: bool = False,
    modules: dict[str, str] | None = None,
    is_sales_rep: bool = False,
    sync_mode: str = SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email or f"{username}@qmltaxi.com",
        password="Password123!",
        user_type=User.UserType.STAFF,
        is_superuser=is_superuser,
        is_staff=is_superuser,
        is_active=True,
    )
    if is_admin:
        grp, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        user.groups.add(grp)
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=mod_key,
            defaults={"access_level": level},
        )
    if is_sales_rep:
        SalesRepCalendarProfile.objects.update_or_create(
            user=user,
            defaults={
                "is_leasing_sales_rep": True,
                "calendar_sync_mode": sync_mode,
            },
        )
    return user


def _configure_fake_smtp() -> SmtpSettings:
    smtp = SmtpSettings.get_solo()
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.from_name = "QML Leasing"
    smtp.master_enabled = True
    smtp.set_service_account_json(
        json.dumps(
            {
                "type": "service_account",
                "client_email": "fleet2@qml-test.iam.gserviceaccount.com",
                "private_key": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    )
    smtp.save()
    return smtp


def _mock_socrata_response(rows: list[dict], status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = rows
    return resp


# ============================================================================
# 1. Setter RBAC Isolation & READ_ONLY Enforcement
# ============================================================================


@pytest.mark.django_db
def test_setter_rbac_strict_isolation(client):
    setter_a = _make_user("setter_a", modules={"crm_leads_setter": ACCESS_EDIT})
    setter_b = _make_user("setter_b", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("sales_rep_1", is_sales_rep=True)

    lead_a = CrmLead.objects.create(
        full_name="Driver Alpha",
        phone="9175550101",
        hack_license="5400101",
        assigned_to=setter_a,
    )
    lead_b = CrmLead.objects.create(
        full_name="Driver Beta",
        phone="9175550102",
        hack_license="5400102",
        assigned_to=setter_b,
    )
    lead_unassigned = CrmLead.objects.create(
        full_name="Driver Unassigned",
        phone="9175550103",
        hack_license="5400103",
        assigned_to=None,
    )

    client.force_login(setter_a)

    # /ops/ redirects setter-only user to /ops/crm/leads/queue/
    resp_root = client.get("/ops/")
    assert resp_root.status_code == 302
    assert resp_root["Location"] == "/ops/crm/leads/queue/"

    # Setter sees ONLY own assigned lead in queue
    resp_q = client.get(reverse("crm:lead_queue"))
    assert resp_q.status_code == 200
    html = resp_q.content.decode("utf-8")
    assert "Driver Alpha" in html
    assert "Driver Beta" not in html
    assert "Driver Unassigned" not in html
    assert "Export CSV" not in html

    # 403 on another setter's lead (disposition, verify-tlc, book)
    assert client.post(
        reverse("crm:lead_queue_disposition", args=[lead_b.pk]),
        {"outcome": "NO_ANSWER"},
    ).status_code == 403
    assert client.post(
        reverse("crm:lead_queue_verify_tlc", args=[lead_b.pk]),
        {"hack_license": "5400102"},
    ).status_code == 403
    assert client.post(
        reverse("crm:lead_queue_book", args=[lead_b.pk]),
        {
            "hack_license": "5400102",
            "preferred_lease_type": "WEEKLY",
            "sales_rep_id": str(rep.pk),
            "scheduled_at": "2026-12-28T14:00",
        },
    ).status_code == 403

    # 403 on unassigned lead
    assert client.post(
        reverse("crm:lead_queue_disposition", args=[lead_unassigned.pk]),
        {"outcome": "NO_ANSWER"},
    ).status_code == 403

    # 403 on global CRM, CSV export, admin leads, appointments, calendar settings, after-hours, insurance, finance
    blocked_urls = [
        "/ops/crm/",
        "/ops/crm/export/",
        "/ops/crm/leads/",
        "/ops/crm/appointments/",
        "/ops/crm/settings/calendar/",
        "/ops/after-hours/",
        "/ops/insurance/",
        "/ops/tif/",
        "/ops/finance/csuite/",
    ]
    for url in blocked_urls:
        assert client.get(url).status_code == 403, f"Expected 403 for setter on {url}"

    # Setter CAN mutate own lead (No Answer auto-sets next_follow_up_at = +24h)
    resp_ok = client.post(
        reverse("crm:lead_queue_disposition", args=[lead_a.pk]),
        {"outcome": "NO_ANSWER"},
    )
    assert resp_ok.status_code == 302
    lead_a.refresh_from_db()
    assert lead_a.status == CrmLead.Status.ATTEMPTING
    assert lead_a.attempt_count == 1
    assert lead_a.next_follow_up_at is not None


@pytest.mark.django_db
def test_readonly_blocks_posts_with_403_and_hides_controls(client):
    ro_setter = _make_user("ro_setter", modules={"crm_leads_setter": ACCESS_READ_ONLY})
    ro_mgr = _make_user("ro_mgr", modules={"crm": ACCESS_READ_ONLY})
    lead = CrmLead.objects.create(
        full_name="RO Test Driver",
        phone="9175550199",
        hack_license="5400199",
        assigned_to=ro_setter,
    )

    client.force_login(ro_setter)
    q_resp = client.get(reverse("crm:lead_queue"))
    assert q_resp.status_code == 200
    assert "Book Appointment" not in q_resp.content.decode("utf-8")
    assert client.post(
        reverse("crm:lead_queue_disposition", args=[lead.pk]),
        {"outcome": "NO_ANSWER"},
    ).status_code == 403
    assert client.post(
        reverse("crm:lead_queue_verify_tlc", args=[lead.pk]),
        {"hack_license": "5400199"},
    ).status_code == 403

    client.force_login(ro_mgr)
    list_resp = client.get(reverse("crm:lead_list"))
    assert list_resp.status_code == 200
    assert "Assign Selected" not in list_resp.content.decode("utf-8")
    assert client.post(
        reverse("crm:lead_bulk_assign"),
        {"setter_id": str(ro_setter.pk), "batch_count": "25"},
    ).status_code == 403


# ============================================================================
# 2. Auto-Suppression, Win-Back Seeder & Duplicate Priority Bump
# ============================================================================


@pytest.mark.django_db
def test_suppression_dnc_and_duplicate_phone_bump():
    lead = CrmLead.objects.create(
        full_name="Repeat Caller",
        phone="917-555-0201",
        source=CrmLead.Source.WINBACK_POS,
        priority=CrmLead.Priority.STANDARD,
    )
    assert lead.phone == "+19175550201"

    # Duplicate phone submission bumps priority to HOT instead of duplicating
    res = ingest_lead(
        phone="(917) 555-0201",
        full_name="Repeat Caller",
        source=CrmLead.Source.WEB_FORM,
        notes="Submitted website form",
        skip_active_drivers=False,
    )
    assert res["ok"] is True
    assert res["created"] is False
    assert res["outcome"] == "updated_duplicate"
    assert CrmLead.objects.filter(phone="+19175550201").count() == 1
    lead.refresh_from_db()
    assert lead.priority == CrmLead.Priority.HOT

    # Marking DO_NOT_CALL auto-inserts CrmLeadSuppression and blocks re-import
    lead.status = CrmLead.Status.DO_NOT_CALL
    lead.save()
    assert CrmLeadSuppression.objects.filter(phone="+19175550201").exists()

    blocked = ingest_lead(
        phone="9175550201",
        full_name="Should Not Reimport",
        source=CrmLead.Source.WEB_FORM,
        skip_active_drivers=False,
    )
    assert blocked["ok"] is False
    assert blocked["outcome"] == "suppressed_dnc"
    assert CrmLead.objects.filter(phone="+19175550201").count() == 1


@pytest.mark.django_db
def test_winback_seeder_skips_active_dnc_not_approved_and_debt_setting(seeded_pos_mirror):
    test_driver_ids = [99101, 99102, 99103, 99104, 99105, 99106]
    test_hacks = ["5501001", "5501002", "5501003", "5501004", "5501005", "5501006"]
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s)", [test_hacks])
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s) OR hack_license = ANY(%s)", [test_driver_ids, test_hacks])
            old_hire = timezone.now() - timedelta(days=400)
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers
                    (driver_id, first_name, last_name, cell_phone, hack_license, date_hire, status_id, balance, alert)
                VALUES
                    (99101, 'Active', 'Driver', '9175551001', '5501001', %s, 0, 0, FALSE),
                    (99102, 'Dormant', 'Eligible', '9175551002', '5501002', %s, 2, 0, FALSE),
                    (99103, 'Dormant', 'ExpiredTlc', '9175551003', '5501003', %s, 2, 0, FALSE),
                    (99104, 'Dormant', 'DeclinedIns', '9175551004', '5501004', %s, 2, 0, FALSE),
                    (99105, 'Dormant', 'BadDebt', '9175551005', '5501005', %s, 2, -1200.00, FALSE),
                    (99106, 'Dormant', 'DncSuppressed', '9175551006', '5501006', %s, 2, 0, FALSE)
                """,
                [old_hire] * 6,
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (medallion_no, hack_license, driver_name, status_id)
                VALUES ('9W01', '5501001', 'Active Driver', 0)
                ON CONFLICT (medallion_no, hack_license) DO NOTHING
                """
            )
        seeded_pos_mirror.commit()

        NotApprovedDriver.objects.create(
            driver_hack="5501004",
            driver_name="Dormant DeclinedIns",
            reason="Too many accidents",
            disposition=NotApprovedDriver.Disposition.ACTIVE_BLOCK,
        )
        CrmLeadSuppression.objects.create(phone="9175551006", reason="Opted out")

        # Enable Admin setting to exclude debt < -$500
        cfg = CrmSettings.get_solo()
        cfg.winback_exclude_negative_balance = True
        cfg.winback_max_debt_threshold = Decimal("500.00")
        cfg.save()

        future_exp = (date.today() + timedelta(days=365)).isoformat()
        past_exp = (date.today() - timedelta(days=30)).isoformat()
        mock_rows = [
            {
                "license_number": "5501002",
                "name": "ELIGIBLE, DORMANT",
                "type": "MEDALLION DRIVER",
                "expiration_date": f"{future_exp}T00:00:00.000",
            },
            {
                "license_number": "5501003",
                "name": "EXPIREDTLC, DORMANT",
                "type": "MEDALLION DRIVER",
                "expiration_date": f"{past_exp}T00:00:00.000",
            },
        ]

        with patch("apps.crm.lead_services.requests.get", return_value=_mock_socrata_response(mock_rows)):
            res = seed_qml_winback_leads(days_inactive=60, limit=50)

        assert res["created"] == 1
        assert CrmLead.objects.filter(hack_license="5501002", tlc_status_verified=True).exists()
        lead = CrmLead.objects.get(hack_license="5501002")
        assert lead.tlc_expiration_date == date.fromisoformat(future_exp)
        assert not CrmLead.objects.filter(hack_license="5501001").exists()  # active
        assert not CrmLead.objects.filter(hack_license="5501003").exists()  # expired TLC
        assert not CrmLead.objects.filter(hack_license="5501004").exists()  # NotApprovedDriver
        assert not CrmLead.objects.filter(hack_license="5501005").exists()  # bad debt
        assert not CrmLead.objects.filter(hack_license="5501006").exists()  # DNC

        # Also verify ingest_lead skips active pos_mirror driver for cold source
        cold_active = ingest_lead(
            phone="9175551001",
            hack_license="5501001",
            source=CrmLead.Source.CSV_IMPORT,
        )
        assert cold_active["ok"] is False
        assert cold_active["outcome"] == "skipped_active_driver"
    finally:
        seeded_pos_mirror.rollback()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s)", [test_hacks])
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s) OR hack_license = ANY(%s)", [test_driver_ids, test_hacks])
        seeded_pos_mirror.commit()


# ============================================================================
# 3. Retell AI LEASING_TAXIS Idempotent Handoff & Inbound Form Webhook
# ============================================================================


@pytest.mark.django_db
def test_retell_leasing_taxis_webhook_creates_hot_lead_idempotently(client):
    api_key = "retell_test_secret_leasing_999"
    cfg = AfterHoursSettings.get_solo()
    cfg.is_enabled = True
    cfg.set_retell_api_key(api_key)
    cfg.routine_email_recipients = ""
    cfg.save()
    invalidate_after_hours_cache()

    payload = {
        "event": "call_analyzed",
        "call": {
            "call_id": "call_leasing_idem_001",
            "from_number": "+19175553301",
            "to_number": "+17185550000",
            "call_analysis": {
                "call_summary": "Interested in weekly WAV Sienna starting Monday.",
                "custom_analysis_data": {
                    "category": CallCategory.LEASING_TAXIS,
                    "caller_name": "Carlos Mendez",
                    "callback_phone": "917-555-3302",
                    "hack_license": "5603302",
                    "issue_summary": "Wants weekly WAV lease ASAP.",
                },
            },
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = sign_retell_payload(raw_body, api_key)
    url = "/api/voice/after-hours/webhook/"

    # Post twice with the exact same retell_call_id
    r1 = client.post(url, data=raw_body, content_type="application/json", HTTP_X_RETELL_SIGNATURE=sig)
    r2 = client.post(url, data=raw_body, content_type="application/json", HTTP_X_RETELL_SIGNATURE=sig)
    assert r1.status_code == 200
    assert r2.status_code == 200

    assert CrmLead.objects.filter(phone="+19175553302").count() == 1
    lead = CrmLead.objects.get(phone="+19175553302")
    assert lead.source == CrmLead.Source.AFTER_HOURS_AI
    assert lead.priority == CrmLead.Priority.HOT
    assert lead.full_name == "Carlos Mendez"
    assert lead.hack_license == "5603302"
    assert lead.source_after_hours_call == AfterHoursCallLog.objects.get(retell_call_id="call_leasing_idem_001")
    assert CrmLeadActivity.objects.filter(lead=lead, source_event_key="retell:call_leasing_idem_001").count() == 1


@pytest.mark.django_db
def test_inbound_lead_intake_webhook_bearer_auth(client):
    cfg = CrmSettings.get_solo()
    cfg.set_lead_intake_token("super_secret_intake_tok_42")
    cfg.save()

    url = "/api/crm/leads/intake/"

    # Missing / wrong token -> 403
    assert client.post(url, data=json.dumps({"phone": "9175554401"}), content_type="application/json").status_code == 403
    assert client.post(
        url,
        data=json.dumps({"phone": "9175554401"}),
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer wrong_token",
    ).status_code == 403

    # Valid token -> 201 created
    r1 = client.post(
        url,
        data=json.dumps(
            {
                "full_name": "Web Prospect",
                "phone": "917-555-4401",
                "email": "web@example.com",
                "hack_license": "5704401",
                "preferred_lease_type": "WAV",
                "source": "WEB_FORM",
                "notes": "Saw Facebook ad",
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer super_secret_intake_tok_42",
    )
    assert r1.status_code == 201
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["created"] is True
    assert body1["priority"] == "HOT"

    # Repeat submission -> 200 updated_duplicate (no duplicate row)
    r2 = client.post(
        url,
        data={"phone": "9175554401", "notes": "Submitted again"},
        HTTP_AUTHORIZATION="Bearer super_secret_intake_tok_42",
    )
    assert r2.status_code == 200
    assert r2.json()["outcome"] == "updated_duplicate"
    assert CrmLead.objects.filter(phone="+19175554401").count() == 1


# ============================================================================
# 4. Booking Workflow, .ics Email, 1-Segment GSM-7 SMS, Reminders & TLC Verify
# ============================================================================


@pytest.mark.django_db
def test_booking_workflow_validation_ics_sms_insurance_block_and_reminders(client):
    _configure_fake_smtp()
    crm_cfg = CrmSettings.get_solo()
    crm_cfg.leasing_callback_phone = "917-310-0331"
    crm_cfg.save()

    setter = _make_user("setter_book", modules={"crm_leads_setter": ACCESS_EDIT})
    mgr = _make_user("mgr_book", is_admin=True, modules={"crm": ACCESS_EDIT})
    rep = _make_user("rep_book", email="rep@qmltaxi.com", is_sales_rep=True)

    lead = CrmLead.objects.create(
        full_name="Elena Driver",
        phone="9175556601",
        hack_license="",
        preferred_lease_type=CrmLead.PreferredLeaseType.UNDECIDED,
        assigned_to=setter,
    )

    client.force_login(setter)

    # 1) Missing hack_license rejected
    client.post(
        reverse("crm:lead_queue_book", args=[lead.pk]),
        {
            "hack_license": "",
            "preferred_lease_type": "WEEKLY",
            "sales_rep_id": str(rep.pk),
            "scheduled_at": "2026-12-28T14:30",
        },
    )
    assert CrmAppointment.objects.count() == 0

    # 2) UNDECIDED preferred_lease_type rejected
    client.post(
        reverse("crm:lead_queue_book", args=[lead.pk]),
        {
            "hack_license": "5806601",
            "preferred_lease_type": "UNDECIDED",
            "sales_rep_id": str(rep.pk),
            "scheduled_at": "2026-12-28T14:30",
        },
    )
    assert CrmAppointment.objects.count() == 0

    # 3) Hard-block Insurance NotApprovedDriver (ACTIVE_BLOCK)
    NotApprovedDriver.objects.create(
        driver_hack="5806699",
        driver_name="Blocked Driver",
        reason="High risk",
        disposition=NotApprovedDriver.Disposition.ACTIVE_BLOCK,
    )
    resp_blocked = client.post(
        reverse("crm:lead_queue_book", args=[lead.pk]),
        {
            "hack_license": "5806699",
            "preferred_lease_type": "WEEKLY",
            "sales_rep_id": str(rep.pk),
            "scheduled_at": "2026-12-28T14:30",
        },
        follow=True,
    )
    assert CrmAppointment.objects.count() == 0
    assert "Insurance Declined" in resp_blocked.content.decode("utf-8")

    # 4) 1-click Verify TLC POST (mocked Socrata)
    future_exp = (date.today() + timedelta(days=400)).isoformat()
    with patch(
        "apps.crm.lead_services.requests.get",
        return_value=_mock_socrata_response(
            [
                {
                    "license_number": "5806601",
                    "name": "DRIVER, ELENA",
                    "type": "MEDALLION DRIVER",
                    "expiration_date": f"{future_exp}T00:00:00.000",
                }
            ]
        ),
    ):
        r_tlc = client.post(
            reverse("crm:lead_queue_verify_tlc", args=[lead.pk]),
            {"hack_license": "5806601"},
        )
    assert r_tlc.status_code == 302
    lead.refresh_from_db()
    assert lead.tlc_status_verified is True
    assert lead.tlc_expiration_date == date.fromisoformat(future_exp)
    assert CrmTlcStatus.objects.filter(hack_license="5806601", status=CrmTlcStatus.Status.ACTIVE).exists()
    assert CrmLeadActivity.objects.filter(lead=lead, activity_type=CrmLeadActivity.ActivityType.TLC_CHECK).exists()

    # 5) Valid Booking -> .ics email via Gmail API mock + 1-segment GSM-7 confirmation SMS
    captured_messages = []

    def _fake_gmail_send(message, **kwargs):
        captured_messages.append(message)
        return 1

    with patch("apps.crm.calendar_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        r_book = client.post(
            reverse("crm:lead_queue_book", args=[lead.pk]),
            {
                "hack_license": "5806601",
                "preferred_lease_type": "WAV",
                "sales_rep_id": str(rep.pk),
                "scheduled_at": "2026-12-28T14:30",
                "notes": "Wants 2024 Sienna WAV",
            },
        )
    assert r_book.status_code == 302
    assert CrmAppointment.objects.count() == 1
    appt = CrmAppointment.objects.first()
    assert appt.confirmation_sms_sent_at is not None

    # Verify RFC 5545 .ics MIME attachment in sent email
    assert len(captured_messages) == 1
    raw_mime = captured_messages[0].message().as_string()
    assert "text/calendar" in raw_mime
    assert "method=\"REQUEST\"" in raw_mime or "method=REQUEST" in raw_mime
    ics_text = build_appointment_ics(appt)
    assert "BEGIN:VCALENDAR\r\n" in ics_text
    assert "METHOD:REQUEST\r\n" in ics_text
    assert f"UID:qml-appt-{appt.pk}@qmltaxi.com\r\n" in ics_text
    assert "calendar.google.com/calendar/render" in build_google_calendar_url(appt)

    # Verify 1-segment GSM-7 Confirmation SMS
    confirm_recip = SmsBatchRecipient.objects.get(dedup_key=f"crm_appt_confirm:{appt.pk}")
    assert confirm_recip.phone == "+19175556601"
    assert "21-03 44th Ave LIC" in confirm_recip.rendered_body
    assert "917-310-0331" in confirm_recip.rendered_body
    seg_info = estimate_sms_segments(confirm_recip.rendered_body)
    assert seg_info["encoding"] == "GSM-7"
    assert seg_info["segments"] == 1
    assert seg_info["septets"] <= 160

    # 6) 2-Hour Show-Rate Reminder fires once idempotently via management command
    now = timezone.now()
    appt.scheduled_at = now + timedelta(minutes=120)
    appt.save(update_fields=["scheduled_at"])

    res_rem1 = send_due_appointment_reminders(now=now)
    assert res_rem1["queued"] == 1
    appt.refresh_from_db()
    assert appt.reminder_2h_sms_sent_at is not None

    rem_recip = SmsBatchRecipient.objects.get(dedup_key=f"crm_appt_rem2h:{appt.pk}")
    rem_seg = estimate_sms_segments(rem_recip.rendered_body)
    assert rem_seg["encoding"] == "GSM-7"
    assert rem_seg["segments"] == 1
    assert rem_seg["septets"] <= 160

    # Second run is a complete no-op
    res_rem2 = send_due_appointment_reminders(now=now)
    assert res_rem2["queued"] == 0
    assert SmsBatchRecipient.objects.filter(dedup_key=f"crm_appt_rem2h:{appt.pk}").count() == 1

    # 7) Manager marks Appointment WON -> promotes Lead to CrmContact
    client.force_login(mgr)
    r_won = client.post(
        reverse("crm:appointment_update_status", args=[appt.pk]),
        {"action": "WON", "tab": "today"},
    )
    assert r_won.status_code == 302
    lead.refresh_from_db()
    assert lead.status == CrmLead.Status.WON
    assert lead.converted_contact is not None
    assert lead.converted_contact.hack_license == "5806601"
    assert CrmContact.objects.filter(hack_license="5806601").count() == 1


# ============================================================================
# 5. Query Ceiling Checks (<= 10 SQL Queries on List, Queue & Appointments)
# ============================================================================


@pytest.mark.django_db
def test_views_stay_within_10_sql_query_budget(client, django_assert_max_num_queries):
    mgr = _make_user("perf_mgr", is_admin=True, modules={"crm": ACCESS_EDIT})
    setter = _make_user("perf_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("perf_rep", is_sales_rep=True)

    now = timezone.now()
    leads = []
    for i in range(60):
        leads.append(
            CrmLead(
                full_name=f"Perf Driver {i}",
                phone=f"+1917556{i:04d}",
                hack_license=f"590{i:04d}",
                source=CrmLead.Source.WINBACK_POS if i % 2 == 0 else CrmLead.Source.WEB_FORM,
                priority=CrmLead.Priority.HOT if i < 5 else CrmLead.Priority.STANDARD,
                assigned_to=setter,
            )
        )
    CrmLead.objects.bulk_create(leads)
    created_leads = list(CrmLead.objects.all()[:15])
    CrmAppointment.objects.bulk_create(
        [
            CrmAppointment(
                lead=ld,
                sales_rep=rep,
                booked_by=setter,
                scheduled_at=now + timedelta(hours=2),
            )
            for ld in created_leads
        ]
    )

    # 1) Lead Management view <= 10 queries
    client.force_login(mgr)
    with django_assert_max_num_queries(10):
        r1 = client.get(reverse("crm:lead_list"))
    assert r1.status_code == 200

    # 2) Appointments Board view <= 10 queries
    with django_assert_max_num_queries(10):
        r2 = client.get(reverse("crm:appointments_board"))
    assert r2.status_code == 200

    # 3) Setter Power Queue view <= 10 queries
    client.force_login(setter)
    with django_assert_max_num_queries(10):
        r3 = client.get(reverse("crm:lead_queue"))
    assert r3.status_code == 200


# ============================================================================
# 6. Dirty Hack Sanitization, Socrata <= 75 Batching & Real Active Driver Checks
# ============================================================================


@pytest.mark.django_db
def test_socrata_dirty_hacks_small_batches_leading_zeros_and_error_snippet():
    # Sanitizer rejects garbage, apostrophes, N/A, all-zeros, <6 digits, >7 digits
    assert sanitize_tlc_hack_digits("O'BRIEN") == ""
    assert sanitize_tlc_hack_digits("N/A") == ""
    assert sanitize_tlc_hack_digits("0000000") == ""
    assert sanitize_tlc_hack_digits("000000") == ""
    assert sanitize_tlc_hack_digits("12345") == ""
    assert sanitize_tlc_hack_digits("12345678") == ""
    assert sanitize_tlc_hack_digits(" 047316 ") == "047316"
    assert sanitize_tlc_hack_digits("5322785.0") == "5322785"

    # Passing 140 hacks (including dirty strings) chunks into <= 75 per GET request
    # with valid jb3k-j3gp columns and explicit $limit=500
    future_exp = (date.today() + timedelta(days=365)).isoformat()
    input_hacks = (
        ["O'MALLEY", "N/A", "0000000", "123", "047316"]
        + [f"560{i:04d}" for i in range(139)]
    )
    captured_calls = []

    def _fake_get(url, params=None, headers=None, timeout=None):
        captured_calls.append(params)
        # Verify no invalid columns and safe URL/batch size
        assert "last_date_updated" not in params["$select"]
        assert params["$select"] == "license_number,name,type,expiration_date,last_updated_date"
        assert params["$limit"] == 500
        assert "O'MALLEY" not in params["$where"]
        assert "0000000" not in params["$where"]
        # Count quoted values in `$where` (<= 75 + small padding variants)
        return _mock_socrata_response(
            [
                {
                    "license_number": "047316",
                    "name": "HARRIS,JEFFREY",
                    "type": "MEDALLION TAXI DRIVER",
                    "expiration_date": f"{future_exp}T00:00:00.000",
                    "last_updated_date": "2026-12-23T00:00:00.000",
                }
            ]
        )

    with patch("apps.crm.lead_services.requests.get", side_effect=_fake_get):
        found, err = query_socrata_tlc_batch(input_hacks, batch_size=200)  # clamped to <= 75

    assert err is None
    # 140 valid hacks with clamp 75 -> 2 GET calls (75 + 65)
    assert len(captured_calls) == 2
    assert "047316" in found
    assert found["047316"]["active"] is True
    assert found["047316"]["license_type"] == "MEDALLION TAXI DRIVER"

    # HTTP 400 response body snippet is surfaced verbatim in error string
    bad_resp = MagicMock()
    bad_resp.status_code = 400
    bad_resp.text = '{"code":"query.soql.no-such-column","message":"No such column foo"}'
    with patch("apps.crm.lead_services.requests.get", return_value=bad_resp):
        _, err_400 = query_socrata_tlc_batch(["5322785"])
    assert err_400 is not None
    assert "HTTP 400" in err_400
    assert "query.soql.no-such-column" in err_400


@pytest.mark.django_db
def test_winback_seeder_active_driver_removed_not_approved_dirty_hacks_and_dup_phone_split(seeded_pos_mirror):
    test_driver_ids = [99201, 99202, 99203, 99204, 99205, 99206, 99207, 99208, 99209, 99210, 99211]
    test_hacks = [
        "5512001", "5512002", "0552003", "5512004", "5512005",
        "5512006", "O'BAD", "0000000", "5512009", "5512010", "5512011",
    ]
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s) OR hack_license = '552003'", [test_hacks])
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s)", [test_driver_ids])
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 99204")
            old_hire = timezone.now() - timedelta(days=400)
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers
                    (driver_id, first_name, last_name, cell_phone, hack_license, date_hire, status_id, balance, alert)
                VALUES
                    -- Active primary (status_id=0) -> active_driver
                    (99201, 'Act', 'Primary', '9175552001', '5512001', %s, 0, 0, FALSE),
                    -- Active secondary (status_id=1) -> active_driver
                    (99202, 'Act', 'Secondary', '9175552002', '5512002', %s, 1, 0, FALSE),
                    -- Inactive row BUT leading-zero active lease card ('552003' vs '0552003') -> active_driver
                    (99203, 'Act', 'LeaseCard', '9175552003', '0552003', %s, 2, 0, FALSE),
                    -- Inactive row BUT current_driver_id on active medallion -> active_driver
                    (99204, 'Act', 'MedDriver', '9175552004', '5512004', %s, 2, 0, FALSE),
                    -- Inactive row sharing phone with active primary 99201 -> active_driver
                    (99205, 'Act', 'SharedPhone', '9175552001', '5512005', %s, 2, 0, FALSE),
                    -- Dormant driver with NotApprovedDriver(REMOVED) -> insurance_declined
                    (99206, 'Declined', 'Removed', '9175552006', '5512006', %s, 2, 0, FALSE),
                    -- Dirty hack strings -> invalid_hack
                    (99207, 'Dirty', 'Quote', '9175552007', 'O''BAD', %s, 2, 0, FALSE),
                    (99208, 'Dirty', 'Zeros', '9175552008', '0000000', %s, 2, 0, FALSE),
                    -- Two dormant drivers sharing same phone -> 1 eligible + 1 duplicate_phone (NOT dnc_or_existing)
                    (99209, 'DupPhone', 'One', '9175552009', '5512009', %s, 2, 0, FALSE),
                    (99210, 'DupPhone', 'Two', '9175552009', '5512010', %s, 2, 0, FALSE),
                    -- Dormant driver with NotApprovedDriver(REINSTATED) -> eligible!
                    (99211, 'Reinstated', 'Ok', '9175552011', '5512011', %s, 2, 0, FALSE)
                """,
                [old_hire] * 11,
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (medallion_no, hack_license, driver_name, status_id)
                VALUES ('9W03', '552003', 'Act LeaseCard', 0)
                ON CONFLICT (medallion_no, hack_license) DO NOTHING
                """
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions
                    (taxi_id, medallion_no, status_id, status, owner_id, owner_name, current_driver_id)
                VALUES (99204, '9W04', 0, 'ACTIVE', 1, 'QML Test', 99204)
                ON CONFLICT (taxi_id) DO NOTHING
                """
            )
        seeded_pos_mirror.commit()

        NotApprovedDriver.objects.create(
            driver_hack="5512006",
            driver_name="Declined Removed",
            reason="Removed after loss run",
            disposition=NotApprovedDriver.Disposition.REMOVED,
        )
        NotApprovedDriver.objects.create(
            driver_hack="5512011",
            driver_name="Reinstated Ok",
            reason="Cleared by carrier",
            disposition=NotApprovedDriver.Disposition.REINSTATED,
        )

        future_exp = (date.today() + timedelta(days=365)).isoformat()
        mock_rows = [
            {"license_number": "5512010", "name": "TWO, DUPPHONE", "type": "MEDALLION TAXI DRIVER", "expiration_date": f"{future_exp}T00:00:00.000"},
            {"license_number": "5512011", "name": "OK, REINSTATED", "type": "MEDALLION TAXI DRIVER", "expiration_date": f"{future_exp}T00:00:00.000"},
        ]

        with patch("apps.crm.lead_services.requests.get", return_value=_mock_socrata_response(mock_rows)):
            res = seed_qml_winback_leads(days_inactive=60, limit=50, dry_run=True)

        assert res["errors"] == []
        # All 5 synthetic active drivers (plus seeded_pos_mirror active drivers) are caught in active_driver
        assert res["skipped"]["active_driver"] >= 5
        assert res["skipped"]["invalid_hack"] >= 2
        assert res["skipped"]["insurance_declined"] >= 1
        assert res["skipped"]["duplicate_phone"] >= 1
        assert res["skipped"]["dnc_or_existing"] == 0
        # Eligible: 5512010 (first of dup phone due to -driver_id ordering) and 5512011 (REINSTATED)
        assert res["would_create"] == 2
    finally:
        seeded_pos_mirror.rollback()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s) OR hack_license = '552003'", [test_hacks])
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 99204")
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s)", [test_driver_ids])
        seeded_pos_mirror.commit()


# ============================================================================
# 7. Admin UI Win-Back Seed Modal, Quick Add, Streaming CSV Import & Public /apply/
# ============================================================================


@pytest.mark.django_db
def test_admin_winback_seed_ui_rbac_clamp_lock_and_dry_run(client):
    from django.core.cache import cache
    from apps.core.models import AuditLog

    admin_user = _make_user("wb_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    non_admin = _make_user("wb_ops", modules={"crm": ACCESS_EDIT})
    setter = _make_user("wb_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    url = reverse("crm:lead_seed_winback")

    # Non-admin CRM user and setter both get 403
    client.force_login(non_admin)
    assert client.post(url, {"days_inactive": "60", "limit": "50"}).status_code == 403

    client.force_login(setter)
    assert client.post(url, {"days_inactive": "60", "limit": "50"}).status_code == 403

    # Admin: limit > 200 clamped to 200, days_inactive < 14 clamped to 14, dry_run=1 creates 0 rows
    client.force_login(admin_user)
    captured_kwargs = {}

    def _fake_seed(**kwargs):
        captured_kwargs.update(kwargs)
        return {
            "dry_run": kwargs["dry_run"],
            "dormant_scanned": 500,
            "candidates_eligible_for_tlc": 200,
            "candidates_checked_tlc": 120,
            "tlc_verified_eligible": 25,
            "tlc_inactive_skipped": 95,
            "created": 0,
            "would_create": 25,
            "skipped": {"active_driver": 40},
            "errors": [],
        }

    with patch("apps.crm.lead_views.seed_qml_winback_leads", side_effect=_fake_seed):
        r1 = client.post(
            url,
            {"days_inactive": "3", "limit": "9999", "dry_run": "1", "assign_to": str(setter.pk)},
            follow=True,
        )
    assert r1.status_code == 200
    assert captured_kwargs["days_inactive"] == 14
    assert captured_kwargs["limit"] == 200
    assert captured_kwargs["dry_run"] is True
    assert captured_kwargs["assign_to"] == setter
    assert CrmLead.objects.count() == 0
    assert AuditLog.objects.filter(action="CRM_WINBACK_SEED_RUN").exists()
    assert "Win-Back Batch Summary" in r1.content.decode("utf-8")

    # 60s cache lock blocks concurrent overlap
    cache.set("crm_winback_seed_lock", "other_admin", timeout=60)
    with patch("apps.crm.lead_views.seed_qml_winback_leads") as mock_seed:
        r_locked = client.post(url, {"days_inactive": "60", "limit": "50"}, follow=True)
        assert mock_seed.call_count == 0
    assert "already in progress" in r_locked.content.decode("utf-8")
    cache.delete("crm_winback_seed_lock")


@pytest.mark.django_db
def test_admin_csv_import_and_quick_add_suppression_and_rbac(client, seeded_pos_mirror):
    from django.core.files.uploadedfile import SimpleUploadedFile

    admin_user = _make_user("csv_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    ops_edit = _make_user("csv_ops_edit", modules={"crm": ACCESS_EDIT})
    ops_ro = _make_user("csv_ops_ro", modules={"crm": ACCESS_READ_ONLY})
    setter = _make_user("csv_setter", modules={"crm_leads_setter": ACCESS_EDIT})

    csv_url = reverse("crm:lead_import_csv")
    create_url = reverse("crm:lead_create")

    # RBAC: setter & non-admin blocked from CSV import; setter & READ_ONLY blocked from Quick Add
    client.force_login(setter)
    assert client.post(csv_url, {}).status_code == 403
    assert client.post(create_url, {"phone": "9175557001"}).status_code == 403

    client.force_login(ops_ro)
    assert client.post(create_url, {"phone": "9175557001"}).status_code == 403

    client.force_login(ops_edit)
    assert client.post(csv_url, {}).status_code == 403

    # Seed 1 active pos_mirror driver, 1 NotApprovedDriver (REMOVED), 1 DNC, 1 existing CrmLead
    test_id = 99301
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s", [test_id])
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers
                    (driver_id, first_name, last_name, cell_phone, hack_license, status_id)
                VALUES (%s, 'Active', 'CsvSkip', '9175557101', '5537101', 0)
                """,
                [test_id],
            )
        seeded_pos_mirror.commit()

        NotApprovedDriver.objects.create(
            driver_hack="5537102",
            driver_name="Declined Csv",
            reason="Loss run",
            disposition=NotApprovedDriver.Disposition.REMOVED,
        )
        CrmLeadSuppression.objects.create(phone="9175557103", reason="DNC list")
        CrmLead.objects.create(full_name="Already Exists", phone="9175557104")

        # Quick Add blocks NotApprovedDriver and accepts valid walk-in with campaign_tag
        client.force_login(ops_edit)
        r_qa_bad = client.post(
            create_url,
            {"full_name": "Declined Walkin", "phone": "9175557199", "hack_license": "5537102"},
            follow=True,
        )
        assert not CrmLead.objects.filter(phone="+19175557199").exists()
        assert "Insurance Not Approved" in r_qa_bad.content.decode("utf-8")

        client.force_login(admin_user)
        csv_content = (
            "\ufeffName,Cell,TLC,Email,Notes\n"
            "Active Skip,917-555-7101,5537101,a@ex.com,active\n"
            "Declined Skip,917-555-7102,5537102,b@ex.com,declined\n"
            "DNC Skip,917-555-7103,5537103,c@ex.com,dnc\n"
            "Existing Skip,917-555-7104,5537104,d@ex.com,dup db\n"
            "Good Driver One,917-555-7105,5537105,e@ex.com,From Mustafa\n"
            "Dup In File,917-555-7105,5537106,f@ex.com,dup file\n"
            "Bad Phone,123,5537107,g@ex.com,bad phone\n"
        ).encode("utf-8")
        upload = SimpleUploadedFile("mustafa_dec.csv", csv_content, content_type="text/csv")

        resp_csv = client.post(
            csv_url,
            {
                "csv_file": upload,
                "source": CrmLead.Source.TAXI_SCHOOL,
                "campaign_tag": "Mustafa Dec",
                "assign_to": str(setter.pk),
            },
            follow=True,
        )
        assert resp_csv.status_code == 200
        body = resp_csv.content.decode("utf-8")
        assert "CSV Import Summary" in body
        assert CrmLead.objects.filter(phone="+19175557105").count() == 1
        lead = CrmLead.objects.get(phone="+19175557105")
        assert lead.source == CrmLead.Source.TAXI_SCHOOL
        assert lead.campaign_tag == "Mustafa Dec"
        assert lead.assigned_to == setter
        assert not CrmLead.objects.filter(phone="+19175557101").exists()
        assert not CrmLead.objects.filter(phone="+19175557102").exists()
        assert not CrmLead.objects.filter(phone="+19175557103").exists()
    finally:
        seeded_pos_mirror.rollback()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s", [test_id])
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_public_apply_form_attribution_honeypot_rate_limit_and_ops_lock(client):
    # Unauthenticated user can access /apply/ while /ops/* remains locked
    r_ops = client.get("/ops/crm/leads/")
    assert r_ops.status_code == 302
    assert "/login/" in r_ops["Location"]

    r_get = client.get("/apply/?src=flyer_qr&campaign=astoria")
    assert r_get.status_code == 200
    assert "917-310-0331" in r_get.content.decode("utf-8")

    # Valid submission creates HOT FLYER_QR lead with campaign_tag='astoria'
    r_post1 = client.post(
        "/apply/?src=flyer_qr&campaign=astoria",
        {
            "src": "flyer_qr",
            "campaign": "astoria",
            "full_name": "Astoria Applicant",
            "phone": "917-555-8801",
            "hack_license": "5888801",
            "preferred_lease_type": "WAV",
            "referred_by": "Med 1A22",
            "website_url": "",
        },
        REMOTE_ADDR="203.0.113.10",
    )
    assert r_post1.status_code == 200
    html1 = r_post1.content.decode("utf-8")
    assert "Thank You" in html1
    assert "21-03 44th Avenue" in html1

    lead = CrmLead.objects.get(phone="+19175558801")
    assert lead.source == CrmLead.Source.FLYER_QR
    assert lead.campaign_tag == "astoria"
    assert lead.priority == CrmLead.Priority.HOT
    assert lead.preferred_lease_type == CrmLead.PreferredLeaseType.WAV
    assert lead.referred_by_driver_id == "Med 1A22"

    # Repeat submission updates idempotently (still 1 row)
    r_post2 = client.post(
        "/apply/?src=flyer_qr&campaign=astoria",
        {
            "src": "flyer_qr",
            "campaign": "astoria",
            "full_name": "Astoria Applicant",
            "phone": "9175558801",
            "preferred_lease_type": "WAV",
        },
        REMOTE_ADDR="203.0.113.10",
    )
    assert r_post2.status_code == 200
    assert CrmLead.objects.filter(phone="+19175558801").count() == 1

    # Honeypot bot submission is silently dropped without creating a row
    r_bot = client.post(
        "/apply/?src=fb_group&campaign=spam",
        {
            "full_name": "Bot Spammer",
            "phone": "917-555-8899",
            "website_url": "https://spam.example.com",
        },
        REMOTE_ADDR="203.0.113.11",
    )
    assert r_bot.status_code == 200
    assert not CrmLead.objects.filter(phone="+19175558899").exists()

    # IP rate limit (max 10/hr -> 11th returns 429)
    for i in range(10):
        resp_i = client.post(
            "/apply/",
            {
                "full_name": f"Rate Driver {i}",
                "phone": f"91755599{i:02d}",
            },
            REMOTE_ADDR="203.0.113.77",
        )
        assert resp_i.status_code == 200
    resp_11 = client.post(
        "/apply/",
        {"full_name": "Rate Driver 11", "phone": "9175559999"},
        REMOTE_ADDR="203.0.113.77",
    )
    assert resp_11.status_code == 429
    assert not CrmLead.objects.filter(phone="+19175559999").exists()


# ============================================================================
# 10. Lead -> Opportunity Conversion, Call Mode Auto-Advance & Clear All Leads
# ============================================================================


@pytest.mark.django_db
def test_lead_to_opportunity_conversion_idempotent_pending_hack_and_rbac(client):
    from apps.core.models import AuditLog
    from apps.crm.lead_services import convert_lead_to_opportunity, find_or_create_crm_contact_for_lead
    from apps.crm.models import CrmOpportunity

    mgr = _make_user("conv_mgr", email="mgr@qmltaxi.com", modules={"crm": ACCESS_EDIT})
    ro_mgr = _make_user("conv_ro", modules={"crm": ACCESS_READ_ONLY})
    setter = _make_user("conv_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("conv_rep", email="rep@qmltaxi.com", is_sales_rep=True)

    # 1. Standard lead conversion idempotency & pre-filled fields
    lead = CrmLead.objects.create(
        full_name="Carlos Mendez",
        phone="917-555-7101",
        email="carlos@example.com",
        hack_license="5610101",
        source=CrmLead.Source.WINBACK_POS,
        campaign_tag="q4_winback",
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        status=CrmLead.Status.NEW,
        notes="Wants 2024 Sienna hybrid",
        assigned_to=setter,
    )
    CrmLeadActivity.objects.create(
        lead=lead,
        actor=setter,
        activity_type=CrmLeadActivity.ActivityType.CALL,
        outcome=CrmLeadActivity.Outcome.QUALIFIED,
        notes="Ready to start Monday",
    )

    opp1 = convert_lead_to_opportunity(lead, mgr, sales_rep=rep)
    opp2 = convert_lead_to_opportunity(lead, mgr, sales_rep=rep)
    assert opp1.pk == opp2.pk
    assert CrmOpportunity.objects.filter(driver_hack="5610101").count() == 1
    assert CrmContact.objects.filter(hack_license="5610101").count() == 1

    lead.refresh_from_db()
    assert lead.converted_opportunity_id == opp1.pk
    assert lead.converted_contact_id is not None
    assert lead.status == CrmLead.Status.QUALIFIED
    assert opp1.driver_name == "Carlos Mendez"
    assert opp1.phone == "917-555-7101"
    assert opp1.email == "carlos@example.com"
    assert opp1.source == "Worked at QML"
    assert opp1.lease_looking_for == "Weekly"
    assert opp1.owner == "rep@qmltaxi.com"
    assert "Wants 2024 Sienna hybrid" in opp1.note
    assert "Ready to start Monday" in opp1.note
    assert AuditLog.objects.filter(
        module="crm",
        record_id=f"lead:{lead.pk}",
        action="CRM_LEAD_CONVERTED_TO_OPPORTUNITY",
    ).exists()

    # 2. Hack-less lead -> PENDING<10digits> CrmContact, blank CrmOpportunity.driver_hack,
    #    and safe upgrade when real hack already belongs to an existing CrmContact
    existing_real = CrmContact.objects.create(
        hack_license="5610202",
        first_name="Existing",
        last_name="Driver",
        phone="917-555-7109",
    )
    no_hack_lead = CrmLead.objects.create(
        full_name="New Inbound",
        phone="917-555-7102",
        hack_license="",
        source=CrmLead.Source.WEB_FORM,
        preferred_lease_type=CrmLead.PreferredLeaseType.SHIFT,
    )
    opp_no_hack = convert_lead_to_opportunity(no_hack_lead, mgr)
    no_hack_lead.refresh_from_db()
    assert opp_no_hack.driver_hack == ""  # Never copies PENDING* placeholder
    assert opp_no_hack.lease_looking_for == "DOV"
    assert no_hack_lead.converted_contact.hack_license == "PENDING9175557102"

    # Later driver provides real hack 5610202 which already exists on existing_real -> reuses cleanly without IntegrityError
    no_hack_lead.hack_license = "5610202"
    no_hack_lead.save(update_fields=["hack_license"])
    resolved_contact = find_or_create_crm_contact_for_lead(no_hack_lead, actor=mgr)
    assert resolved_contact.pk == existing_real.pk
    no_hack_lead.refresh_from_db()
    assert no_hack_lead.converted_contact_id == existing_real.pk

    # 3. View POST /ops/crm/leads/<pk>/convert/ + NotApprovedDriver warning + Origin Lead banner
    NotApprovedDriver.objects.create(
        driver_hack="5610303",
        driver_name="Blocked Driver",
        reason="Hereford carrier decline",
        disposition=NotApprovedDriver.Disposition.ACTIVE_BLOCK,
    )
    blocked_lead = CrmLead.objects.create(
        full_name="Blocked Driver",
        phone="917-555-7103",
        hack_license="5610303",
        source=CrmLead.Source.WALK_IN,
    )
    client.force_login(mgr)
    resp_conv = client.post(reverse("crm:lead_convert", args=[blocked_lead.pk]), follow=True)
    blocked_lead.refresh_from_db()
    assert resp_conv.status_code == 200
    assert resp_conv.redirect_chain[-1][0] == reverse(
        "crm:opportunity_edit", args=[blocked_lead.converted_opportunity_id]
    )
    page_html = resp_conv.content.decode("utf-8")
    assert "INSURANCE WARNING" in page_html
    assert "Origin Lead" in page_html
    assert "Blocked Driver" in page_html

    # /ops/crm/leads/ shows clickable View Opportunity -> pill once converted
    leads_resp = client.get(reverse("crm:lead_list"))
    assert leads_resp.status_code == 200
    assert "View Opportunity" in leads_resp.content.decode("utf-8")

    # 4. RBAC: READ_ONLY and crm_leads_setter get 403 on convert endpoint
    client.force_login(ro_mgr)
    assert client.post(reverse("crm:lead_convert", args=[lead.pk])).status_code == 403
    client.force_login(setter)
    assert client.post(reverse("crm:lead_convert", args=[lead.pk])).status_code == 403


@pytest.mark.django_db
def test_appointment_showed_open_opportunity_flow(client):
    from apps.crm.models import CrmOpportunity

    mgr = _make_user("appt_mgr", modules={"crm": ACCESS_EDIT})
    rep = _make_user("appt_rep", email="apptrep@qmltaxi.com", is_sales_rep=True)
    lead = CrmLead.objects.create(
        full_name="Walkin Driver",
        phone="917-555-7201",
        hack_license="5620101",
        preferred_lease_type=CrmLead.PreferredLeaseType.WAV,
        status=CrmLead.Status.APPOINTMENT_BOOKED,
    )
    appt = CrmAppointment.objects.create(
        lead=lead,
        sales_rep=rep,
        booked_by=mgr,
        scheduled_at=timezone.now() + timedelta(hours=1),
        status=CrmAppointment.Status.BOOKED,
    )

    client.force_login(mgr)
    resp = client.post(
        reverse("crm:appointment_update_status", args=[appt.pk]),
        {"action": "SHOWED", "open_opportunity": "1", "tab": "today"},
        follow=True,
    )
    assert resp.status_code == 200
    appt.refresh_from_db()
    lead.refresh_from_db()
    assert appt.status == CrmAppointment.Status.SHOWED
    assert lead.status == CrmLead.Status.SHOWED
    assert lead.converted_opportunity_id is not None
    assert resp.redirect_chain[-1][0] == reverse(
        "crm:opportunity_edit", args=[lead.converted_opportunity_id]
    )
    opp = CrmOpportunity.objects.get(pk=lead.converted_opportunity_id)
    assert opp.owner == "apptrep@qmltaxi.com"
    assert opp.lease_looking_for == "WAV"
    html = resp.content.decode("utf-8")
    assert "Origin Lead" in html
    assert "Appointment:" in html

    # Second click does not create a duplicate Opportunity
    resp2 = client.post(
        reverse("crm:appointment_update_status", args=[appt.pk]),
        {"action": "SHOWED", "open_opportunity": "1", "tab": "today"},
    )
    assert resp2.status_code == 302
    assert CrmOpportunity.objects.filter(driver_hack="5620101").count() == 1


@pytest.mark.django_db
def test_setter_call_mode_auto_advance_notes_and_rbac_isolation(client):
    setter = _make_user("call_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("call_rep", is_sales_rep=True)

    lead1 = CrmLead.objects.create(
        full_name="First Hot Lead",
        phone="917-555-7301",
        hack_license="5630101",
        priority=CrmLead.Priority.HOT,
        assigned_to=setter,
    )
    lead2 = CrmLead.objects.create(
        full_name="Second Std Lead",
        phone="917-555-7302",
        hack_license="5630102",
        priority=CrmLead.Priority.STANDARD,
        assigned_to=setter,
    )

    client.force_login(setter)

    # Call Mode renders split workspace with tel: link, top-bar counters, and NO internal CRM subnav tabs
    r_q = client.get(reverse("crm:lead_queue"))
    assert r_q.status_code == 200
    html = r_q.content.decode("utf-8")
    assert "First Hot Lead" in html
    assert "Second Std Lead" in html
    assert "tel:+19175557301" in html
    assert "Due Now" in html
    assert "Dials Today" in html
    assert "Booked Today" in html
    assert "Dashboard / Pipeline" not in html
    assert "Clear All Leads" not in html

    # Verify TLC stays on lead1 (does not advance away)
    with patch("apps.crm.lead_services.requests.get") as mock_get:
        mock_get.return_value = _mock_socrata_response(
            [
                {
                    "license_number": "5630101",
                    "name": "LEAD, FIRST HOT",
                    "type": "MEDALLION DRIVER",
                    "expiration_date": "2028-06-30T00:00:00.000",
                    "last_updated_date": "2026-12-01T00:00:00.000",
                }
            ]
        )
        r_tlc = client.post(
            reverse("crm:lead_queue_verify_tlc", args=[lead1.pk]),
            {"hack_license": "5630101", "filter": "due"},
        )
    assert r_tlc.status_code == 302
    assert f"lead={lead1.pk}" in r_tlc["Location"]

    # Logging disposition saves quick notes + lease-type pill and auto-advances to lead2
    r_disp = client.post(
        reverse("crm:lead_queue_disposition", args=[lead1.pk]),
        {
            "outcome": "NO_ANSWER",
            "notes": "Left quick ring, try tomorrow",
            "preferred_lease_type": "WEEKLY",
            "filter": "due",
        },
    )
    assert r_disp.status_code == 302
    assert f"lead={lead2.pk}" in r_disp["Location"]
    lead1.refresh_from_db()
    assert "Left quick ring, try tomorrow" in lead1.notes
    assert lead1.preferred_lease_type == CrmLead.PreferredLeaseType.WEEKLY

    # Strict RBAC: setter gets 403 on convert, clear-all, and opportunity endpoints
    assert client.post(reverse("crm:lead_convert", args=[lead1.pk])).status_code == 403
    assert client.post(
        reverse("crm:lead_clear_all"), {"confirm_phrase": "DELETE ALL LEADS"}
    ).status_code == 403
    assert client.get(reverse("crm:opportunity_create")).status_code == 403


@pytest.mark.django_db
def test_admin_clear_all_leads_rbac_confirmation_and_preservation(client):
    from apps.core.models import AuditLog
    from apps.crm.models import CrmOpportunity

    admin = _make_user("wipe_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    mgr = _make_user("wipe_mgr", modules={"crm": ACCESS_EDIT})
    setter = _make_user("wipe_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("wipe_rep", is_sales_rep=True)

    contact = CrmContact.objects.create(
        hack_license="5640101", first_name="Keep", last_name="Contact", phone="917-555-7401"
    )
    opp = CrmOpportunity.objects.create(
        driver_hack="5640101", driver_name="Keep Opp", phone="917-555-7401", stage="Open / Quoted"
    )
    lead = CrmLead.objects.create(
        full_name="Delete Me",
        phone="917-555-7401",
        hack_license="5640101",
        converted_contact=contact,
        converted_opportunity=opp,
    )
    CrmLeadActivity.objects.create(
        lead=lead, actor=mgr, activity_type=CrmLeadActivity.ActivityType.CALL, notes="Test call"
    )
    CrmAppointment.objects.create(
        lead=lead, sales_rep=rep, booked_by=mgr, scheduled_at=timezone.now() + timedelta(hours=2)
    )
    CrmLeadSuppression.objects.create(phone="917-555-7499", reason="DNC keep by default")

    # 1. Non-admin CRM staff & setter get 403 and cannot see Clear All Leads button
    client.force_login(mgr)
    assert "Clear All Leads" not in client.get(reverse("crm:lead_list")).content.decode("utf-8")
    assert client.post(
        reverse("crm:lead_clear_all"), {"confirm_phrase": "DELETE ALL LEADS"}
    ).status_code == 403

    client.force_login(setter)
    assert client.post(
        reverse("crm:lead_clear_all"), {"confirm_phrase": "DELETE ALL LEADS"}
    ).status_code == 403

    # 2. Admin sees button, but wrong confirmation text rejects wipe
    client.force_login(admin)
    assert "Clear All Leads" in client.get(reverse("crm:lead_list")).content.decode("utf-8")
    r_bad = client.post(reverse("crm:lead_clear_all"), {"confirm_phrase": "delete all leads"})
    assert r_bad.status_code == 302
    assert CrmLead.objects.count() == 1
    assert CrmAppointment.objects.count() == 1
    assert CrmLeadActivity.objects.count() == 1

    # 3. Exact 'DELETE ALL LEADS' deletes leads/appointments/activities while preserving Contact, Opp, and DNC
    r_ok = client.post(reverse("crm:lead_clear_all"), {"confirm_phrase": "DELETE ALL LEADS"})
    assert r_ok.status_code == 302
    assert CrmLead.objects.count() == 0
    assert CrmAppointment.objects.count() == 0
    assert CrmLeadActivity.objects.count() == 0
    assert CrmContact.objects.filter(pk=contact.pk).exists()
    assert CrmOpportunity.objects.filter(pk=opp.pk).exists()
    assert CrmLeadSuppression.objects.filter(phone="+19175557499").exists()
    assert AuditLog.objects.filter(
        module="crm", record_id="clear_all_leads", action="CRM_LEADS_CLEARED_ALL"
    ).exists()

    # 4. Checking clear_suppressions also wipes DNC table
    r_dnc = client.post(
        reverse("crm:lead_clear_all"),
        {"confirm_phrase": "DELETE ALL LEADS", "clear_suppressions": "1"},
    )
    assert r_dnc.status_code == 302
    assert CrmLeadSuppression.objects.count() == 0


# ============================================================================
# 11. Admin-Editable Lead Sources, Setter '+ Log New Lead' & Rep Availability
# ============================================================================


@pytest.mark.django_db
def test_admin_custom_lead_source_immediately_available_in_setter_log_new_lead(client):
    from apps.crm.lead_services import compute_lead_funnel_metrics
    from apps.crm.models import CrmDropdownOption

    admin = _make_user("src_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    setter = _make_user("src_setter", modules={"crm_leads_setter": ACCESS_EDIT})

    # Admin adds a brand-new Lead Source right from /ops/settings/crm/
    client.force_login(admin)
    r_add = client.post(
        reverse("crm_settings:dropdown_create"),
        {
            "category": CrmDropdownOption.Category.LEAD_SOURCE,
            "label": "Astoria Coffee Shop Flyer",
            "sort_order": "5",
        },
    )
    assert r_add.status_code == 302
    assert CrmDropdownOption.objects.filter(
        category=CrmDropdownOption.Category.LEAD_SOURCE,
        label="Astoria Coffee Shop Flyer",
        is_active=True,
    ).exists()

    # Immediately visible in Setter Call Mode '+ Log New Lead' dropdown (zero deploy)
    client.force_login(setter)
    q_resp = client.get(reverse("crm:lead_queue"))
    assert q_resp.status_code == 200
    assert "Astoria Coffee Shop Flyer" in q_resp.content.decode("utf-8")

    # Setter logs a new inbound lead using that custom source
    r_create = client.post(
        reverse("crm:lead_queue_create"),
        {
            "full_name": "Astoria Driver",
            "phone": "917-555-7501",
            "source": "Astoria Coffee Shop Flyer",
            "preferred_lease_type": "WEEKLY",
            "notes": "Saw flyer at coffee shop",
        },
    )
    assert r_create.status_code == 302
    lead = CrmLead.objects.get(phone="+19175557501")
    assert lead.source == "Astoria Coffee Shop Flyer"
    assert lead.get_source_display() == "Astoria Coffee Shop Flyer"
    assert lead.priority == CrmLead.Priority.HOT
    assert lead.assigned_to_id == setter.pk
    assert f"filter=hot&lead={lead.pk}" in r_create["Location"]

    # Custom source shows up cleanly in conversion funnel breakdown
    funnel = compute_lead_funnel_metrics()
    src_labels = [row["source_label"] for row in funnel["by_source"]]
    assert "Astoria Coffee Shop Flyer" in src_labels


@pytest.mark.django_db
def test_setter_log_new_lead_validation_dnc_active_driver_readonly_and_collision_privacy(
    client, seeded_pos_mirror
):
    setter_a = _make_user("log_setter_a", modules={"crm_leads_setter": ACCESS_EDIT})
    setter_b = _make_user("log_setter_b", modules={"crm_leads_setter": ACCESS_EDIT})
    ro_setter = _make_user("log_ro_setter", modules={"crm_leads_setter": ACCESS_READ_ONLY})

    # 1. READ_ONLY hides '+ Log New Lead' and blocks POST with 403
    client.force_login(ro_setter)
    ro_html = client.get(reverse("crm:lead_queue")).content.decode("utf-8")
    assert "+ Log New Lead" not in ro_html
    assert (
        client.post(
            reverse("crm:lead_queue_create"),
            {"full_name": "Blocked RO", "phone": "9175557601", "source": "Walk-In"},
        ).status_code
        == 403
    )

    # 2. Missing required source is rejected cleanly
    client.force_login(setter_a)
    r_missing = client.post(
        reverse("crm:lead_queue_create"),
        {"full_name": "No Source Driver", "phone": "9175557602", "source": ""},
    )
    assert r_missing.status_code == 302
    assert not CrmLead.objects.filter(phone="+19175557602").exists()

    # 3. DNC suppressed phone is blocked
    CrmLeadSuppression.objects.create(phone="9175557603", reason="Opted out")
    r_dnc = client.post(
        reverse("crm:lead_queue_create"),
        {"full_name": "DNC Driver", "phone": "9175557603", "source": "Bumper Sticker Ad"},
    )
    assert r_dnc.status_code == 302
    assert not CrmLead.objects.filter(phone="+19175557603").exists()

    # 4. Active QML driver in pos_mirror is blocked
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (driver_id, first_name, last_name, cell_phone, hack_license, status_id)
            VALUES (997604, 'Active', 'QMLDriver', '917-555-7604', '5760404', 0)
            ON CONFLICT (driver_id) DO NOTHING
            """
        )
    seeded_pos_mirror.commit()
    try:
        r_active = client.post(
            reverse("crm:lead_queue_create"),
            {
                "full_name": "Active QML Driver",
                "phone": "917-555-7604",
                "hack_license": "5760404",
                "source": "Airport",
            },
        )
        assert r_active.status_code == 302
        assert not CrmLead.objects.filter(phone="+19175557604").exists()
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = 997604")
        seeded_pos_mirror.commit()

    # 5. Cross-setter collision NEVER leaks another setter's lead details or reassigns it
    other_lead = CrmLead.objects.create(
        full_name="Private Setter B Driver",
        phone="917-555-7610",
        hack_license="5761010",
        notes="TOP SECRET NOTES FOR SETTER B",
        assigned_to=setter_b,
        priority=CrmLead.Priority.STANDARD,
    )
    r_coll = client.post(
        reverse("crm:lead_queue_create"),
        {
            "full_name": "Caller Trying Same Phone",
            "phone": "917-555-7610",
            "source": "Facebook",
            "notes": "Called back from FB",
        },
        follow=True,
    )
    assert r_coll.status_code == 200
    coll_html = r_coll.content.decode("utf-8")
    assert "Private Setter B Driver" not in coll_html
    assert "TOP SECRET NOTES FOR SETTER B" not in coll_html
    assert "log_setter_b" not in coll_html
    assert "This phone number is already in the CRM" in coll_html

    other_lead.refresh_from_db()
    assert other_lead.assigned_to_id == setter_b.pk  # Still owned by setter_b
    assert other_lead.priority == CrmLead.Priority.HOT  # Manager/owner sees repeat HOT bump

    # 6. Collision with an UNASSIGNED lead also never leaks details or reassigns it
    unassigned_lead = CrmLead.objects.create(
        full_name="Private Unassigned Prospect",
        phone="917-555-7611",
        hack_license="5761111",
        notes="CONFIDENTIAL UNASSIGNED NOTES",
        assigned_to=None,
        priority=CrmLead.Priority.STANDARD,
    )
    r_unass = client.post(
        reverse("crm:lead_queue_create"),
        {
            "full_name": "Caller Trying Unassigned Phone",
            "phone": "917-555-7611",
            "source": "WhatsApp",
            "notes": "Messaged on WhatsApp",
        },
        follow=True,
    )
    assert r_unass.status_code == 200
    unass_html = r_unass.content.decode("utf-8")
    assert "Private Unassigned Prospect" not in unass_html
    assert "CONFIDENTIAL UNASSIGNED NOTES" not in unass_html
    assert "This phone number is already in the CRM" in unass_html
    unassigned_lead.refresh_from_db()
    assert unassigned_lead.assigned_to_id is None
    assert unassigned_lead.priority == CrmLead.Priority.HOT


@pytest.mark.django_db
def test_sales_rep_availability_zero_pii_double_booking_guard_and_first_available(
    client, django_assert_max_num_queries
):
    from apps.crm.lead_services import book_lead_appointment, get_sales_rep_day_availability

    setter = _make_user("avail_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    unauth = _make_user("avail_unauth", modules={"contracts": ACCESS_EDIT})
    renu = _make_user("renu", is_sales_rep=True)
    renu.first_name = "Renu"
    renu.save(update_fields=["first_name"])
    evan = _make_user("evan", is_sales_rep=True)
    evan.first_name = "Evan"
    evan.save(update_fields=["first_name"])
    tommy = _make_user("tommy", is_sales_rep=True)
    tommy.first_name = "Tommy"
    tommy.save(update_fields=["first_name"])

    target_dt_1000 = timezone.datetime(2026, 12, 29, 10, 0, tzinfo=EASTERN_TZ)
    target_dt_1015 = timezone.datetime(2026, 12, 29, 10, 15, tzinfo=EASTERN_TZ)
    target_dt_1030 = timezone.datetime(2026, 12, 29, 10, 30, tzinfo=EASTERN_TZ)
    target_dt_1400 = timezone.datetime(2026, 12, 29, 14, 0, tzinfo=EASTERN_TZ)

    future_tlc_exp = date.today() + timedelta(days=365)
    lead_secret = CrmLead.objects.create(
        full_name="Confidential Driver XYZ",
        phone="917-555-7701",
        hack_license="5770101",
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        tlc_status_verified=True,
        tlc_expiration_date=future_tlc_exp,
        assigned_to=setter,
    )
    lead_2 = CrmLead.objects.create(
        full_name="Driver Two",
        phone="917-555-7702",
        hack_license="5770202",
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        tlc_status_verified=True,
        tlc_expiration_date=future_tlc_exp,
        assigned_to=setter,
    )
    lead_3 = CrmLead.objects.create(
        full_name="Driver Three",
        phone="917-555-7703",
        hack_license="5770303",
        preferred_lease_type=CrmLead.PreferredLeaseType.SHIFT,
        tlc_status_verified=True,
        tlc_expiration_date=future_tlc_exp,
        assigned_to=setter,
    )
    lead_4 = CrmLead.objects.create(
        full_name="Driver Four",
        phone="917-555-7704",
        hack_license="5770404",
        preferred_lease_type=CrmLead.PreferredLeaseType.LTO,
        tlc_status_verified=True,
        tlc_expiration_date=future_tlc_exp,
        assigned_to=setter,
    )

    # Book Renu 10:00-10:30 ET and Evan 2:00-2:30 PM ET (so Tommy has 0, Evan has 1, Renu has 1)
    CrmAppointment.objects.create(
        lead=lead_secret,
        sales_rep=renu,
        booked_by=setter,
        scheduled_at=target_dt_1000,
        duration_minutes=30,
        status=CrmAppointment.Status.BOOKED,
    )
    CrmAppointment.objects.create(
        lead=lead_secret,
        sales_rep=evan,
        booked_by=setter,
        scheduled_at=target_dt_1400,
        duration_minutes=30,
        status=CrmAppointment.Status.CONFIRMED,
    )

    # 1. Service executes strictly <= 2 SQL queries
    with django_assert_max_num_queries(2):
        avail_data = get_sales_rep_day_availability(date(2026, 12, 29))
    assert len(avail_data) == 3

    # 2. Availability JSON endpoint: 403 for unauthorized, 200 for setter, ZERO driver PII
    client.force_login(unauth)
    assert client.get(reverse("crm:lead_queue_availability") + "?date=2026-12-29").status_code == 403

    client.force_login(setter)
    r_avail = client.get(reverse("crm:lead_queue_availability") + "?date=2026-12-29")
    assert r_avail.status_code == 200
    raw_json = r_avail.content.decode("utf-8")
    assert "Confidential Driver XYZ" not in raw_json
    assert "917-555-7701" not in raw_json
    assert "5770101" not in raw_json
    payload = r_avail.json()
    by_name = {r["name"]: r for r in payload["reps"]}
    assert by_name["Renu"]["busy_slots"][0]["start_et"] == "10:00 AM"
    assert by_name["Renu"]["busy_slots"][0]["end_et"] == "10:30 AM"
    assert by_name["Tommy"]["booked_count"] == 0

    # 3. Double-booking Renu at 10:15 AM (overlaps 10:00-10:30) is blocked & lists free reps
    with pytest.raises(ValueError) as exc_info:
        book_lead_appointment(
            lead_2,
            actor=setter,
            sales_rep=renu,
            scheduled_at=target_dt_1015,
            hack_license="5770202",
            preferred_lease_type="WEEKLY",
        )
    err_msg = str(exc_info.value)
    assert "Renu is already booked" in err_msg
    assert "Evan" in err_msg and "Tommy" in err_msg

    # 4. Back-to-back adjacent slot (10:30 AM for Renu) succeeds cleanly
    with patch("apps.crm.lead_services.dispatch_booking_notifications", return_value={"calendar": {}, "confirmation_sms_queued": False}):
        appt_adj, _ = book_lead_appointment(
            lead_2,
            actor=setter,
            sales_rep=renu,
            scheduled_at=target_dt_1030,
            hack_license="5770202",
            preferred_lease_type="WEEKLY",
        )
    assert appt_adj.sales_rep_id == renu.pk

    # 5. First Available at 10:00 AM picks Tommy (open & fewest appointments that day: 0 vs Evan's 1)
    with patch("apps.crm.lead_services.dispatch_booking_notifications", return_value={"calendar": {}, "confirmation_sms_queued": False}):
        r_auto = client.post(
            reverse("crm:lead_queue_book", args=[lead_3.pk]),
            {
                "sales_rep_id": "FIRST_AVAILABLE",
                "scheduled_at": "2026-12-29T10:00",
                "hack_license": "5770303",
                "preferred_lease_type": "SHIFT",
                "filter": "due",
            },
        )
    assert r_auto.status_code == 302
    appt_auto = CrmAppointment.objects.get(lead=lead_3)
    assert appt_auto.sales_rep_id == tommy.pk

    # 6. Now book Evan at 10:00 AM -> all 3 reps busy at 10:00 AM -> First Available rejects cleanly
    CrmAppointment.objects.create(
        lead=lead_secret,
        sales_rep=evan,
        booked_by=setter,
        scheduled_at=target_dt_1000,
        duration_minutes=30,
        status=CrmAppointment.Status.BOOKED,
    )
    with pytest.raises(ValueError, match="All leasing sales reps are already booked"):
        book_lead_appointment(
            lead_4,
            actor=setter,
            auto_assign_first_available=True,
            scheduled_at=target_dt_1000,
            hack_license="5770404",
            preferred_lease_type="LTO",
        )


# ============================================================================
# 12. Phase 1 Hard Booking Gates, Auto-Cadence, NO_SHOW Bounce-Back & SVG QR
# ============================================================================


@pytest.mark.django_db
def test_hard_booking_gates_tlc_expiration_hack_norm_active_driver_and_source(seeded_pos_mirror):
    from apps.crm.lead_services import book_lead_appointment

    setter = _make_user("gate_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("gate_rep", is_sales_rep=True)
    slot = timezone.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN_TZ)
    future_exp = date.today() + timedelta(days=365)
    past_exp = date.today() - timedelta(days=2)

    # 1. Unverified TLC blocks booking
    lead = CrmLead.objects.create(
        full_name="Gate Driver",
        phone="917-555-8101",
        hack_license="0581001",
        source="Flyer Run",
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        tlc_status_verified=False,
        tlc_expiration_date=future_exp,
        assigned_to=setter,
    )
    with pytest.raises(ValueError, match="Verify TLC"):
        book_lead_appointment(lead, actor=setter, sales_rep=rep, scheduled_at=slot)

    # 2. Verified TLC but missing expiration date blocks booking
    lead.tlc_status_verified = True
    lead.tlc_expiration_date = None
    lead.save(update_fields=["tlc_status_verified", "tlc_expiration_date"])
    with pytest.raises(ValueError, match="Verify TLC"):
        book_lead_appointment(lead, actor=setter, sales_rep=rep, scheduled_at=slot)

    # 3. Verified TLC with expired date blocks booking
    lead.tlc_expiration_date = past_exp
    lead.save(update_fields=["tlc_expiration_date"])
    with pytest.raises(ValueError, match="expired"):
        book_lead_appointment(lead, actor=setter, sales_rep=rep, scheduled_at=slot)

    # 4. Valid TLC, but caller edits hack_license to a DIFFERENT unverified hack -> blocked
    lead.tlc_expiration_date = future_exp
    lead.save(update_fields=["tlc_expiration_date"])
    with pytest.raises(ValueError, match="Verify TLC"):
        book_lead_appointment(
            lead,
            actor=setter,
            sales_rep=rep,
            scheduled_at=slot,
            hack_license="5999999",
        )

    # 5. Blank source blocks booking
    CrmLead.objects.filter(pk=lead.pk).update(source="")
    with pytest.raises(ValueError, match="Lead Source"):
        book_lead_appointment(lead, actor=setter, sales_rep=rep, scheduled_at=slot)
    CrmLead.objects.filter(pk=lead.pk).update(source="Flyer Run")

    # 6. Active pos_mirror driver blocks booking server-side
    active_drv_id = 998102
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s", [active_drv_id])
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers
                    (driver_id, first_name, last_name, cell_phone, hack_license, status_id)
                VALUES (%s, 'Active', 'BookedBlock', '917-555-8102', '5810002', 0)
                """,
                [active_drv_id],
            )
        seeded_pos_mirror.commit()

        active_lead = CrmLead.objects.create(
            full_name="Already Driving",
            phone="917-555-8102",
            hack_license="5810002",
            source="Referral",
            preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
            tlc_status_verified=True,
            tlc_expiration_date=future_exp,
            assigned_to=setter,
        )
        with pytest.raises(ValueError, match="active QML driver"):
            book_lead_appointment(active_lead, actor=setter, sales_rep=rep, scheduled_at=slot)
    finally:
        seeded_pos_mirror.rollback()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = %s", [active_drv_id])
        seeded_pos_mirror.commit()

    # 7. Normalized leading-zero / whitespace hack (' 581001 ' vs '0581001') succeeds cleanly
    with patch(
        "apps.crm.lead_services.dispatch_booking_notifications",
        return_value={"calendar": {}, "confirmation_sms_queued": False},
    ):
        appt, _ = book_lead_appointment(
            lead,
            actor=setter,
            sales_rep=rep,
            scheduled_at=slot,
            hack_license=" 581001 ",
            preferred_lease_type="WEEKLY",
        )
    assert appt.sales_rep_id == rep.pk


@pytest.mark.django_db
def test_self_cleaning_call_cadence_and_no_show_auto_bounce_back(
    client, django_assert_max_num_queries
):
    from apps.crm.lead_services import (
        book_lead_appointment,
        record_lead_disposition,
        update_appointment_outcome,
    )

    setter = _make_user("cadence_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    inactive_setter = _make_user("cadence_inactive", modules={"crm_leads_setter": ACCESS_EDIT})
    mgr = _make_user("cadence_mgr", is_admin=True, modules={"crm": ACCESS_EDIT})
    rep = _make_user("cadence_rep", is_sales_rep=True)

    # 1. Escalating cadence: 1 (+24h) -> 2 (+48h) -> 3 (+72h) -> 4 (LOST + activity note)
    lead = CrmLead.objects.create(
        full_name="Unreachable Driver",
        phone="917-555-8201",
        hack_license="5820101",
        source="Worked at QML (Win-Back)",
        assigned_to=setter,
    )
    t0 = timezone.now()
    l1 = record_lead_disposition(lead, actor=setter, outcome="NO_ANSWER")
    assert l1.status == CrmLead.Status.ATTEMPTING
    assert l1.attempt_count == 1
    assert timedelta(hours=23, minutes=55) <= (l1.next_follow_up_at - t0) <= timedelta(hours=24, minutes=5)

    t1 = timezone.now()
    l2 = record_lead_disposition(l1, actor=setter, outcome="VOICEMAIL")
    assert l2.status == CrmLead.Status.ATTEMPTING
    assert l2.attempt_count == 2
    assert timedelta(hours=47, minutes=55) <= (l2.next_follow_up_at - t1) <= timedelta(hours=48, minutes=5)

    t2 = timezone.now()
    l3 = record_lead_disposition(l2, actor=setter, outcome="NO_ANSWER")
    assert l3.status == CrmLead.Status.ATTEMPTING
    assert l3.attempt_count == 3
    assert timedelta(hours=71, minutes=55) <= (l3.next_follow_up_at - t2) <= timedelta(hours=72, minutes=5)

    # Cold-cache query check on lead_queue when active_lead has attempt_count > 0
    client.force_login(setter)
    with django_assert_max_num_queries(10):
        q_resp = client.get(reverse("crm:lead_queue") + "?filter=all")
    assert q_resp.status_code == 200
    assert "Retire -&gt; Lost" in q_resp.content.decode("utf-8")

    l4 = record_lead_disposition(l3, actor=setter, outcome="NO_ANSWER")
    assert l4.status == CrmLead.Status.LOST
    assert l4.next_follow_up_at is None
    assert l4.attempt_count == 4
    assert CrmLeadActivity.objects.filter(
        lead=l4,
        activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
        notes__icontains="Auto-retired after 4 unreachable attempts",
    ).exists()

    # 2. Manual CALLBACK_REQUESTED preserves exact user-chosen Eastern timestamp
    cb_lead = CrmLead.objects.create(
        full_name="Callback Driver",
        phone="917-555-8202",
        hack_license="5820202",
        source="Referral",
        assigned_to=setter,
    )
    chosen_et = timezone.datetime(2026, 12, 31, 15, 30, tzinfo=EASTERN_TZ)
    cb_done = record_lead_disposition(
        cb_lead, actor=setter, outcome="CALLBACK_REQUESTED", callback_at=chosen_et
    )
    assert cb_done.status == CrmLead.Status.CONTACTED
    assert cb_done.next_follow_up_at == chosen_et

    # 3. NO_SHOW auto-bounce-back: reopens as ATTEMPTING + HOT + +2h, keeps active setter,
    #    logs bounce-back activity, AND resets unreachable streak so next NO_ANSWER is +24h (not LOST)
    future_exp = date.today() + timedelta(days=365)
    ns_lead = CrmLead.objects.create(
        full_name="NoShow Reschedule",
        phone="917-555-8203",
        hack_license="5820303",
        source="Flyer Run",
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        tlc_status_verified=True,
        tlc_expiration_date=future_exp,
        priority=CrmLead.Priority.STANDARD,
        assigned_to=setter,
    )
    # 3 unreachable calls BEFORE booking
    for _ in range(3):
        ns_lead = record_lead_disposition(ns_lead, actor=setter, outcome="NO_ANSWER")
    assert ns_lead.attempt_count == 3

    with patch(
        "apps.crm.lead_services.dispatch_booking_notifications",
        return_value={"calendar": {}, "confirmation_sms_queued": False},
    ):
        appt, _ = book_lead_appointment(
            ns_lead,
            actor=setter,
            sales_rep=rep,
            scheduled_at=timezone.datetime(2026, 12, 30, 14, 0, tzinfo=EASTERN_TZ),
            preferred_lease_type="WEEKLY",
        )
    ns_lead.refresh_from_db()
    assert ns_lead.attempt_count == 4

    t_ns = timezone.now()
    client.force_login(mgr)
    r_ns = client.post(
        reverse("crm:appointment_update_status", args=[appt.pk]),
        {"action": "NO_SHOW", "tab": "today"},
    )
    assert r_ns.status_code == 302
    ns_lead.refresh_from_db()
    assert ns_lead.status == CrmLead.Status.ATTEMPTING
    assert ns_lead.priority == CrmLead.Priority.HOT
    assert ns_lead.assigned_to_id == setter.pk
    assert timedelta(hours=1, minutes=55) <= (ns_lead.next_follow_up_at - t_ns) <= timedelta(hours=2, minutes=5)
    assert CrmLeadActivity.objects.filter(
        lead=ns_lead,
        notes__icontains="Appointment No-Show — bounced back to HOT queue for reschedule",
    ).exists()

    # Next NO_ANSWER after NO_SHOW starts fresh at +24h (does NOT immediately retire to LOST)
    t_after = timezone.now()
    ns_after = record_lead_disposition(ns_lead, actor=setter, outcome="NO_ANSWER")
    assert ns_after.status == CrmLead.Status.ATTEMPTING
    assert ns_after.attempt_count == 5
    assert timedelta(hours=23, minutes=55) <= (ns_after.next_follow_up_at - t_after) <= timedelta(hours=24, minutes=5)

    # 4. NO_SHOW on a lead whose assigned setter was deactivated -> unassigned HOT
    inactive_setter.is_active = False
    inactive_setter.save(update_fields=["is_active"])
    orphaned_lead = CrmLead.objects.create(
        full_name="Inactive Setter Lead",
        phone="917-555-8204",
        hack_license="5820404",
        source="Airport",
        preferred_lease_type=CrmLead.PreferredLeaseType.WAV,
        status=CrmLead.Status.APPOINTMENT_BOOKED,
        priority=CrmLead.Priority.STANDARD,
        assigned_to=inactive_setter,
    )
    orphaned_appt = CrmAppointment.objects.create(
        lead=orphaned_lead,
        sales_rep=rep,
        booked_by=mgr,
        scheduled_at=timezone.now() + timedelta(hours=1),
        status=CrmAppointment.Status.BOOKED,
    )
    update_appointment_outcome(orphaned_appt, actor=mgr, action="NO_SHOW")
    orphaned_lead.refresh_from_db()
    assert orphaned_lead.status == CrmLead.Status.ATTEMPTING
    assert orphaned_lead.priority == CrmLead.Priority.HOT
    assert orphaned_lead.assigned_to_id is None


@pytest.mark.django_db
def test_dynamic_channel_links_svg_qr_print_card_and_public_apply_sources(client, settings):
    from apps.crm.models import CrmDropdownOption

    admin = _make_user("qr_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    crm_ro = _make_user("qr_crm_ro", modules={"crm": ACCESS_READ_ONLY})
    setter = _make_user("qr_setter", modules={"crm_leads_setter": ACCESS_EDIT})

    # 1. Verify 'CSV Import' is seeded in LEAD_SOURCE
    assert CrmDropdownOption.objects.filter(
        category=CrmDropdownOption.Category.LEAD_SOURCE,
        label="CSV Import",
        is_active=True,
    ).exists()

    # 2. Admin adds custom LEAD_SOURCE -> appears in CRM Settings Channel Links & resolves on /apply/
    client.force_login(admin)
    client.post(
        reverse("crm_settings:dropdown_create"),
        {
            "category": CrmDropdownOption.Category.LEAD_SOURCE,
            "label": "JFK Airport Stand",
            "sort_order": "15",
        },
    )
    r_settings = client.get(reverse("crm_settings:crm_settings"))
    assert r_settings.status_code == 200
    settings_html = r_settings.content.decode("utf-8")
    assert "JFK Airport Stand" in settings_html
    assert "Bumper Sticker Ad" in settings_html
    assert "Taxify.com" in settings_html
    assert "NYC Taxi Cab" in settings_html

    # 3. Public /apply/ resolves custom Admin LEAD_SOURCE slug AND seeded Bumper Sticker Ad
    client.logout()
    r_custom = client.post(
        "/apply/?src=jfk_airport_stand&campaign=terminal4",
        {
            "src": "jfk_airport_stand",
            "campaign": "terminal4",
            "full_name": "JFK Driver",
            "phone": "917-555-8301",
            "preferred_lease_type": "WEEKLY",
        },
        REMOTE_ADDR="203.0.113.21",
    )
    assert r_custom.status_code == 200
    lead_custom = CrmLead.objects.get(phone="+19175558301")
    assert lead_custom.source == "JFK Airport Stand"
    assert lead_custom.campaign_tag == "terminal4"
    assert lead_custom.priority == CrmLead.Priority.HOT

    r_bumper = client.post(
        "/apply/?src=bumper_sticker_ad&campaign=lic_cab",
        {
            "src": "bumper_sticker_ad",
            "campaign": "lic_cab",
            "full_name": "Bumper Driver",
            "phone": "917-555-8302",
            "preferred_lease_type": "SHIFT",
        },
        REMOTE_ADDR="203.0.113.22",
    )
    assert r_bumper.status_code == 200
    lead_bumper = CrmLead.objects.get(phone="+19175558302")
    assert lead_bumper.source == "Bumper Sticker Ad"

    # 4. SVG QR & Print Card RBAC: 403 for setter, 200 for CRM staff (including READ_ONLY)
    client.force_login(setter)
    assert client.get(reverse("crm:lead_channel_qr_svg") + "?src=flyer_run").status_code == 403
    assert client.get(reverse("crm:lead_channel_qr_card") + "?src=flyer_run").status_code == 403

    client.force_login(crm_ro)
    r_svg = client.get(
        reverse("crm:lead_channel_qr_svg")
        + "?src=flyer_run&campaign=astoria/../evil%20tag!&download=1"
    )
    assert r_svg.status_code == 200
    assert r_svg["Content-Type"].startswith("image/svg+xml")
    assert r_svg["X-Content-Type-Options"] == "nosniff"
    cd = r_svg["Content-Disposition"]
    assert cd == 'attachment; filename="qml_qr_flyer_run_astoria_evil_tag.svg"'
    assert "<svg" in r_svg.content.decode("utf-8")

    # 5. Printable QR Card renders inline SVG + clean readable URL + PUBLIC_BASE_URL fallback
    settings.PUBLIC_BASE_URL = ""
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "ops.qmlfleet2.com"]
    r_card = client.get(
        reverse("crm:lead_channel_qr_card") + "?src=flyer_run&campaign=astoria",
        HTTP_HOST="ops.qmlfleet2.com",
    )
    assert r_card.status_code == 200
    card_html = r_card.content.decode("utf-8")
    assert "<svg" in card_html
    assert "http://ops.qmlfleet2.com/apply/?src=flyer_run&amp;campaign=astoria" in card_html
    assert "21-03 44th Avenue" in card_html
    assert "917-310-0331" in card_html


# ============================================================================
# CRM Phase 2 Tests: Auto-Win, Replenisher, Self-Pull, Walk-In & Scoreboard
# ============================================================================


@pytest.mark.django_db
def test_pos_mirror_auto_win_hack_phone_preexisting_guard_and_idempotency(
    seeded_pos_mirror, client
):
    from datetime import datetime as dt_cls

    from apps.core.models import AuditLog
    from apps.crm.lead_services import reconcile_crm_leads_against_pos_mirror
    from apps.crm.models import CrmOpportunity

    admin = _make_user("p2_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    rep = _make_user("p2_rep", modules={"crm": ACCESS_EDIT}, is_sales_rep=True)
    setter = _make_user("p2_setter", modules={"crm_leads_setter": ACCESS_EDIT})

    now = timezone.now()
    test_driver_ids = [99601, 99602, 99603, 99604]
    test_hacks = ["596001", "5960002", "5960003", "5960004"]

    # 1. Engaged lead matched by normalized hack # with open opportunity & BOOKED appointment
    opp_open = CrmOpportunity.objects.create(
        driver_hack="596001",
        driver_name="Hack Match Driver",
        phone="917-555-6001",
        stage="Open / Quoted",
        owner=rep.username,
    )
    lead_hack = CrmLead.objects.create(
        full_name="Hack Match Driver",
        phone="+19175556001",
        hack_license="0596001",  # 7-digit leading-zero variant of 6-digit TLC hack
        source=CrmLead.Source.WINBACK_POS,
        status=CrmLead.Status.APPOINTMENT_BOOKED,
        assigned_to=setter,
        converted_opportunity=opp_open,
    )
    appt_open = CrmAppointment.objects.create(
        lead=lead_hack,
        sales_rep=rep,
        booked_by=setter,
        scheduled_at=now - timedelta(hours=1),
        status=CrmAppointment.Status.BOOKED,
    )

    # 2. Engaged lead matched by phone ONLY (no hack # on lead)
    lead_phone = CrmLead.objects.create(
        full_name="Phone Match Driver",
        phone="+19175556002",
        hack_license="",
        source=CrmLead.Source.WEB_FORM,
        status=CrmLead.Status.CONTACTED,
        assigned_to=setter,
    )

    # 3. Untouched cold NEW WINBACK_POS lead (with standard ingest STATUS_CHANGE row) -> MUST NOT auto-win
    lead_cold = CrmLead.objects.create(
        full_name="Untouched Cold Driver",
        phone="+19175556003",
        hack_license="5960003",
        source=CrmLead.Source.WINBACK_POS,
        status=CrmLead.Status.NEW,
    )
    CrmLeadActivity.objects.create(
        lead=lead_cold,
        activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
        notes="Lead ingested via Win-Back (Bekman's).",
    )

    # 4. Already-active QML driver who submits /apply/ today on a PRE-EXISTING lease card (started 10 days ago)
    #    -> MUST NOT be falsely auto-marked as newly signed WON
    lead_preexisting = CrmLead.objects.create(
        full_name="Already Active Driver",
        phone="+19175556004",
        hack_license="5960004",
        source=CrmLead.Source.WEB_FORM,
        status=CrmLead.Status.NEW,
    )

    card_today = dt_cls.now(EASTERN_TZ).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    card_10d_ago = card_today - timedelta(days=10)
    hire_today_et = dt_cls.now(EASTERN_TZ)
    hire_10d_ago_et = hire_today_et - timedelta(days=10)

    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s)",
                [test_hacks],
            )
            cur.execute(
                "DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s) OR hack_license = ANY(%s)",
                [test_driver_ids, test_hacks],
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_drivers
                    (driver_id, first_name, last_name, cell_phone, hack_license, status_id, medallion_no, date_hire)
                VALUES
                    (99601, 'Hack', 'Match', '9175559901', '596001', 0, '7A01', %s),
                    (99602, 'Phone', 'Match', '(917) 555-6002', '5960002', 0, '7B02', %s),
                    (99603, 'Cold', 'Untouched', '9175556003', '5960003', 0, '7C03', %s),
                    (99604, 'Pre', 'Existing', '9175556004', '5960004', 0, '7D04', %s)
                """,
                [hire_today_et, hire_today_et, hire_today_et, hire_10d_ago_et],
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (medallion_no, hack_license, driver_name, card_dated, status_id)
                VALUES
                    ('7A01', '596001', 'Hack Match', %s, 0),
                    ('7C03', '5960003', 'Cold Untouched', %s, 0),
                    ('7D04', '5960004', 'Pre Existing', %s, 0)
                """,
                [card_today, card_today, card_10d_ago],
            )
        seeded_pos_mirror.commit()

        res = reconcile_crm_leads_against_pos_mirror(lookback_days=45)
        assert res["auto_won"] == 2
        assert res["opportunities_closed"] == 1
        assert res["appointments_showed"] == 1
        assert res["skipped_preexisting_lease"] == 1

        lead_hack.refresh_from_db()
        opp_open.refresh_from_db()
        appt_open.refresh_from_db()
        assert lead_hack.status == CrmLead.Status.WON
        assert lead_hack.won_verified_by_pos is True
        assert lead_hack.won_medallion_number == "7A01"
        assert lead_hack.won_at is not None
        assert opp_open.stage == "Closed Won"
        assert opp_open.medallion_no == "7A01"
        assert "Auto-verified WON" in opp_open.note
        assert appt_open.status == CrmAppointment.Status.SHOWED
        assert CrmLeadActivity.objects.filter(
            lead=lead_hack,
            activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
            notes__icontains="7A01",
        ).exists()
        assert AuditLog.objects.filter(
            module="crm",
            record_id=f"lead:{lead_hack.pk}",
            action="CRM_LEAD_AUTO_WON_POS",
        ).exists()

        lead_phone.refresh_from_db()
        assert lead_phone.status == CrmLead.Status.WON
        assert lead_phone.won_verified_by_pos is True
        assert lead_phone.won_medallion_number == "7B02"

        # Untouched cold NEW lead & pre-existing active lease MUST remain NEW
        lead_cold.refresh_from_db()
        lead_preexisting.refresh_from_db()
        assert lead_cold.status == CrmLead.Status.NEW
        assert lead_cold.won_verified_by_pos is False
        assert lead_preexisting.status == CrmLead.Status.NEW
        assert lead_preexisting.won_verified_by_pos is False

        # Idempotent on re-run
        res2 = reconcile_crm_leads_against_pos_mirror(lookback_days=45)
        assert res2["auto_won"] == 0
        assert (
            AuditLog.objects.filter(
                module="crm",
                record_id=f"lead:{lead_hack.pk}",
                action="CRM_LEAD_AUTO_WON_POS",
            ).count()
            == 1
        )

        # Verify green POS Verified badge renders on /ops/crm/leads/ and Origin Lead card
        client.force_login(admin)
        r_list = client.get(reverse("crm:lead_list"))
        assert r_list.status_code == 200
        list_html = r_list.content.decode("utf-8")
        assert "POS Verified" in list_html
        assert "7A01" in list_html

        r_opp = client.get(reverse("crm:opportunity_edit", args=[opp_open.pk]))
        assert r_opp.status_code == 200
        opp_html = r_opp.content.decode("utf-8")
        assert "POS Verified" in opp_html
        assert "7A01" in opp_html
    finally:
        seeded_pos_mirror.rollback()
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = ANY(%s)",
                [test_hacks],
            )
            cur.execute(
                "DELETE FROM pos_mirror.pos_drivers WHERE driver_id = ANY(%s) OR hack_license = ANY(%s)",
                [test_driver_ids, test_hacks],
            )
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_overnight_winback_replenisher_window_floor_once_per_day_and_error_backoff():
    from datetime import datetime as dt_cls

    from django.core.cache import cache

    from apps.core.models import AuditLog
    from apps.crm.lead_services import (
        AUTO_WINBACK_BACKOFF_KEY,
        run_overnight_winback_replenisher,
    )

    cache.clear()
    cfg = CrmSettings.get_solo()
    cfg.auto_winback_enabled = False
    cfg.auto_winback_floor = 5
    cfg.auto_winback_batch_size = 50
    cfg.auto_winback_days_inactive = 60
    cfg.last_auto_winback_run_date = None
    cfg.save()

    t_0315_et = dt_cls(2026, 6, 15, 3, 15, tzinfo=EASTERN_TZ)
    t_0250_et = dt_cls(2026, 6, 15, 2, 50, tzinfo=EASTERN_TZ)
    t_0405_et = dt_cls(2026, 6, 15, 4, 5, tzinfo=EASTERN_TZ)

    # 1. Disabled -> skipped
    assert run_overnight_winback_replenisher(now=t_0315_et)["reason"] == "disabled"

    # 2. Outside 03:00–03:59 ET window -> skipped
    cfg.auto_winback_enabled = True
    cfg.save(update_fields=["auto_winback_enabled"])
    assert run_overnight_winback_replenisher(now=t_0250_et)["reason"] == "outside_window"
    assert run_overnight_winback_replenisher(now=t_0405_et)["reason"] == "outside_window"

    # 3. Error backoff: Socrata error MUST NOT stamp last_auto_winback_run_date, sets 20m backoff
    with patch(
        "apps.crm.lead_services.seed_qml_winback_leads",
        return_value={"created": 0, "would_create": 0, "socrata_calls": 1, "errors": ["HTTP 503"]},
    ) as mock_seed:
        err_res = run_overnight_winback_replenisher(now=t_0315_et)
        assert err_res["status"] == "ERROR"
        cfg.refresh_from_db()
        assert cfg.last_auto_winback_run_date is None
        assert cache.get(AUTO_WINBACK_BACKOFF_KEY)

        # Immediate retry within 20m backoff skips without hitting Socrata again
        backoff_res = run_overnight_winback_replenisher(now=t_0315_et + timedelta(minutes=10))
        assert backoff_res["reason"] == "error_backoff"
        assert mock_seed.call_count == 1

    # 4. Once backoff clears inside 03:00 hour, retry succeeds & stamps last_auto_winback_run_date
    cache.delete(AUTO_WINBACK_BACKOFF_KEY)
    with patch(
        "apps.crm.lead_services.seed_qml_winback_leads",
        return_value={
            "created": 12,
            "would_create": 12,
            "candidates_checked_tlc": 30,
            "socrata_calls": 1,
            "errors": [],
        },
    ) as mock_seed_ok:
        ok_res = run_overnight_winback_replenisher(now=t_0315_et + timedelta(minutes=25))
        assert ok_res["status"] == "REPLENISHED"
        assert ok_res["created"] == 12
        # Verify max_socrata_calls=4 passed to guard timer duration
        assert mock_seed_ok.call_args.kwargs["max_socrata_calls"] == 4
        cfg.refresh_from_db()
        assert cfg.last_auto_winback_run_date == date(2026, 6, 15)
        assert AuditLog.objects.filter(action="CRM_AUTO_WINBACK_REPLENISHED").exists()

        # Second run same day -> already_ran_today
        dup_res = run_overnight_winback_replenisher(now=t_0315_et + timedelta(minutes=35))
        assert dup_res["reason"] == "already_ran_today"

    # 5. Next day above floor -> skipped & stamps date
    for idx in range(5):
        CrmLead.objects.create(
            full_name=f"Pool {idx}",
            phone=f"+1917555710{idx}",
            source=CrmLead.Source.WINBACK_POS,
            status=CrmLead.Status.NEW,
            assigned_to=None,
        )
    t_next_day = dt_cls(2026, 6, 16, 3, 10, tzinfo=EASTERN_TZ)
    with patch("apps.crm.lead_services.seed_qml_winback_leads") as mock_should_not_call:
        abv_res = run_overnight_winback_replenisher(now=t_next_day)
        assert abv_res["reason"] == "above_floor"
        assert mock_should_not_call.call_count == 0
        cfg.refresh_from_db()
        assert cfg.last_auto_winback_run_date == date(2026, 6, 16)


@pytest.mark.django_db
def test_bounded_setter_self_pull_priority_due_filter_caps_and_rbac(client):
    setter1 = _make_user("pull_setter1", modules={"crm_leads_setter": ACCESS_EDIT})
    setter2 = _make_user("pull_setter2", modules={"crm_leads_setter": ACCESS_EDIT})
    setter_ro = _make_user("pull_setter_ro", modules={"crm_leads_setter": ACCESS_READ_ONLY})

    cfg = CrmSettings.get_solo()
    cfg.setter_self_pull_enabled = True
    cfg.setter_pull_batch_size = 5
    cfg.setter_max_open_assigned = 6
    cfg.setter_max_daily_pull = 7
    cfg.save()

    now = timezone.now()
    # Pool: 1 HOT NO_SHOW reschedule, 1 HOT inbound, 1 WARM, 5 NEW win-backs, 1 future-scheduled non-HOT
    lead_hot_noshow = CrmLead.objects.create(
        full_name="Hot NoShow",
        phone="+19175557201",
        status=CrmLead.Status.ATTEMPTING,
        priority=CrmLead.Priority.HOT,
        next_follow_up_at=now + timedelta(hours=2),
    )
    lead_hot_inb = CrmLead.objects.create(
        full_name="Hot Inbound",
        phone="+19175557202",
        source=CrmLead.Source.WEB_FORM,
        status=CrmLead.Status.NEW,
        priority=CrmLead.Priority.HOT,
    )
    lead_warm = CrmLead.objects.create(
        full_name="Warm Lead",
        phone="+19175557203",
        status=CrmLead.Status.CONTACTED,
        priority=CrmLead.Priority.WARM,
        next_follow_up_at=now - timedelta(minutes=10),
    )
    lead_future_skip = CrmLead.objects.create(
        full_name="Future Callback Skip",
        phone="+19175557299",
        status=CrmLead.Status.ATTEMPTING,
        priority=CrmLead.Priority.STANDARD,
        next_follow_up_at=now + timedelta(days=2),
    )
    winbacks = [
        CrmLead.objects.create(
            full_name=f"WinBack {i}",
            phone=f"+1917555721{i}",
            source=CrmLead.Source.WINBACK_POS,
            status=CrmLead.Status.NEW,
            priority=CrmLead.Priority.STANDARD,
        )
        for i in range(6)
    ]

    # READ_ONLY setter -> 403 on POST /ops/crm/leads/queue/pull/
    client.force_login(setter_ro)
    assert client.post(reverse("crm:lead_queue_pull")).status_code == 403

    # EDIT setter sees Get Next Leads button when due_now <= 5
    client.force_login(setter1)
    r_q = client.get(reverse("crm:lead_queue"))
    assert r_q.status_code == 200
    assert "Get Next Leads" in r_q.content.decode("utf-8")

    # Pull #1: batch=5 -> grabs both HOT, WARM, and 2 NEW win-backs; skips future non-HOT
    r_pull1 = client.post(reverse("crm:lead_queue_pull"))
    assert r_pull1.status_code == 302
    s1_ids = set(CrmLead.objects.filter(assigned_to=setter1).values_list("pk", flat=True))
    assert len(s1_ids) == 5
    assert lead_hot_noshow.pk in s1_ids
    assert lead_hot_inb.pk in s1_ids
    assert lead_warm.pk in s1_ids
    assert lead_future_skip.pk not in s1_ids

    # Pull #2: max_open=6 -> only 1 more lead allowed (clamped by remaining_open_cap)
    client.post(reverse("crm:lead_queue_pull"))
    assert CrmLead.objects.filter(assigned_to=setter1).count() == 6

    # Pull #3: open cap reached -> 0 pulled
    client.post(reverse("crm:lead_queue_pull"))
    assert CrmLead.objects.filter(assigned_to=setter1).count() == 6

    # Close 4 of setter1's leads -> now 2 open, 6 pulled today, max_daily=7 -> only 1 more allowed!
    CrmLead.objects.filter(pk__in=list(s1_ids)[:4]).update(status=CrmLead.Status.LOST)
    client.post(reverse("crm:lead_queue_pull"))
    assert CrmLead.objects.filter(assigned_to=setter1).exclude(status=CrmLead.Status.LOST).count() == 3

    # Next pull blocked by daily cap (7/7 pulled today)
    client.post(reverse("crm:lead_queue_pull"))
    assert CrmLead.objects.filter(assigned_to=setter1).exclude(status=CrmLead.Status.LOST).count() == 3

    # Setter2 pulls remaining unassigned due win-backs without overlapping setter1
    client.force_login(setter2)
    client.post(reverse("crm:lead_queue_pull"))
    s2_ids = set(CrmLead.objects.filter(assigned_to=setter2).values_list("pk", flat=True))
    assert len(s2_ids) == 2
    assert not (s2_ids & set(CrmLead.objects.filter(assigned_to=setter1).values_list("pk", flat=True)))
    # Future non-HOT lead remains unassigned
    lead_future_skip.refresh_from_db()
    assert lead_future_skip.assigned_to_id is None


@pytest.mark.django_db
def test_daily_walkin_email_830am_et_and_zero_noise_when_empty():
    from datetime import datetime as dt_cls

    from apps.crm.email_services import run_scheduled_daily_walkin_email
    from apps.crm.models import CrmDigestEmailLog

    _configure_fake_smtp()
    rep_on = _make_user(
        "walkin_rep1", email="renu@qmltaxi.com", modules={"crm": ACCESS_EDIT}, is_sales_rep=True
    )
    _make_user(
        "walkin_nonrep", email="nonrep@qmltaxi.com", modules={"crm": ACCESS_EDIT}, is_sales_rep=False
    )

    cfg = CrmSettings.get_solo()
    cfg.daily_walkin_email_enabled = True
    cfg.daily_walkin_send_hour_et = 8
    cfg.last_daily_walkin_sent_date = None
    cfg.save()

    t_0820 = dt_cls(2026, 7, 10, 8, 20, tzinfo=EASTERN_TZ)
    t_0835 = dt_cls(2026, 7, 10, 8, 35, tzinfo=EASTERN_TZ)

    # 1. Before 8:30 AM ET -> skipped
    with patch("apps.crm.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_early = run_scheduled_daily_walkin_email(now=t_0820)
        assert res_early["status"] == "SKIPPED"
        assert mock_send.call_count == 0

    # 2. At 8:35 AM ET with 0 appointments today -> sends ZERO emails and stamps date
    with patch("apps.crm.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_zero = run_scheduled_daily_walkin_email(now=t_0835)
        assert res_zero["status"] == "SKIPPED"
        assert res_zero["appointments_count"] == 0
        assert mock_send.call_count == 0
        cfg.refresh_from_db()
        assert cfg.last_daily_walkin_sent_date == date(2026, 7, 10)
        assert CrmDigestEmailLog.objects.filter(
            digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
            status=CrmDigestEmailLog.Status.SKIPPED,
        ).exists()

    # 3. Next day with 1 BOOKED appointment -> sends once strictly to enabled sales rep
    lead = CrmLead.objects.create(
        full_name="Walkin Driver",
        phone="+19175557301",
        hack_license="5973001",
        tlc_status_verified=True,
        tlc_expiration_date=date(2027, 12, 31),
        preferred_lease_type=CrmLead.PreferredLeaseType.WEEKLY,
        source=CrmLead.Source.WEB_FORM,
        status=CrmLead.Status.APPOINTMENT_BOOKED,
    )
    t_day2_0835 = dt_cls(2026, 7, 11, 8, 35, tzinfo=EASTERN_TZ)
    CrmAppointment.objects.create(
        lead=lead,
        sales_rep=rep_on,
        scheduled_at=dt_cls(2026, 7, 11, 11, 0, tzinfo=EASTERN_TZ),
        status=CrmAppointment.Status.BOOKED,
    )

    with patch("apps.crm.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_sent = run_scheduled_daily_walkin_email(now=t_day2_0835)
        assert res_sent["status"] == "SENT"
        assert res_sent["recipients"] == ["renu@qmltaxi.com"]
        assert mock_send.call_count == 1
        sent_msg = mock_send.call_args[0][0]
        assert sent_msg.to == ["renu@qmltaxi.com"]
        assert "Walkin Driver" in sent_msg.body
        assert "5973001" in sent_msg.body

        # Re-run same day -> skipped (idempotent)
        res_again = run_scheduled_daily_walkin_email(now=t_day2_0835 + timedelta(minutes=10))
        assert res_again["status"] == "SKIPPED"
        assert mock_send.call_count == 1


@pytest.mark.django_db
def test_scoreboard_bonus_attribution_speed_click_distinct_leads_csv_and_rbac(client):
    from datetime import datetime as dt_cls

    from apps.crm.email_services import run_scheduled_crm_scoreboard_email
    from apps.crm.lead_services import compute_crm_scoreboard_data

    _configure_fake_smtp()
    admin = _make_user("sb_admin", email="kosta@qmltaxi.com", is_admin=True, modules={"crm": ACCESS_EDIT})
    rep = _make_user("sb_rep", modules={"crm": ACCESS_EDIT}, is_sales_rep=True)
    setter_fast = _make_user("setter_fast", modules={"crm_leads_setter": ACCESS_EDIT})
    setter_legit = _make_user("setter_legit", modules={"crm_leads_setter": ACCESS_EDIT})

    cfg = CrmSettings.get_solo()
    cfg.bonus_per_showed_usd = Decimal("20.00")
    cfg.bonus_per_won_lease_usd = Decimal("75.00")
    cfg.bonus_per_driver_referral_usd = Decimal("50.00")
    cfg.scoreboard_email_enabled = True
    cfg.scoreboard_recipients = "kosta@qmltaxi.com, tony@qmltaxi.com"
    cfg.scoreboard_cadence = CrmSettings.ScoreboardCadence.WEEKLY_FRIDAY
    cfg.scoreboard_send_hour_et = 17
    cfg.last_scoreboard_sent_date = None
    cfg.save()

    now = timezone.now()
    base_today = dt_cls.now(EASTERN_TZ).replace(hour=10, minute=0, second=0, microsecond=0)

    # 1. Speed-click setter: 5 CALLs on 5 DISTINCT leads spaced 10s apart -> MUST trigger SPEED-CLICK FLAG
    for idx in range(5):
        ld = CrmLead.objects.create(
            full_name=f"Fast Target {idx}",
            phone=f"+1917555740{idx}",
            assigned_to=setter_fast,
        )
        act = CrmLeadActivity.objects.create(
            lead=ld,
            actor=setter_fast,
            activity_type=CrmLeadActivity.ActivityType.CALL,
            outcome=CrmLeadActivity.Outcome.NO_ANSWER,
        )
        CrmLeadActivity.objects.filter(pk=act.pk).update(created_at=base_today + timedelta(seconds=idx * 10))

    # 2. Legit setter: 5 CALLs on 5 distinct leads spaced 60s apart PLUS a BOOKING 3s after call
    #    and a second CALL 4s later on the SAME lead -> MUST NOT falsely trip SPEED-CLICK FLAG
    legit_leads = []
    for idx in range(5):
        ld = CrmLead.objects.create(
            full_name=f"Legit Target {idx}",
            phone=f"+1917555741{idx}",
            assigned_to=setter_legit,
            source=CrmLead.Source.FLYER_QR,
            campaign_tag="astoria_flyer",
        )
        legit_leads.append(ld)
        call_ts = base_today + timedelta(seconds=idx * 60)
        act = CrmLeadActivity.objects.create(
            lead=ld,
            actor=setter_legit,
            activity_type=CrmLeadActivity.ActivityType.CALL,
            outcome=CrmLeadActivity.Outcome.QUALIFIED,
        )
        CrmLeadActivity.objects.filter(pk=act.pk).update(created_at=call_ts)
        # Same-lead follow-up BOOKING 3s later + same-lead CALL 4s later (must be ignored by distinct-lead gap)
        b_act = CrmLeadActivity.objects.create(
            lead=ld,
            actor=setter_legit,
            activity_type=CrmLeadActivity.ActivityType.BOOKING,
            outcome=CrmLeadActivity.Outcome.BOOKED,
        )
        CrmLeadActivity.objects.filter(pk=b_act.pk).update(created_at=call_ts + timedelta(seconds=3))
        dup_call = CrmLeadActivity.objects.create(
            lead=ld,
            actor=setter_legit,
            activity_type=CrmLeadActivity.ActivityType.CALL,
            outcome=CrmLeadActivity.Outcome.CALLBACK_REQUESTED,
        )
        CrmLeadActivity.objects.filter(pk=dup_call.pk).update(created_at=call_ts + timedelta(seconds=4))

    # 3. Strict Bonus Attribution tests:
    # (a) Lead booked & showed by setter_legit, WON via POS with driver referral -> credits setter_legit ($20 + $75 = $95)
    won_booked_lead = legit_leads[0]
    won_booked_lead.status = CrmLead.Status.WON
    won_booked_lead.won_at = now
    won_booked_lead.won_medallion_number = "8A10"
    won_booked_lead.won_verified_by_pos = True
    won_booked_lead.referred_by_driver_id = "DRV-555"
    won_booked_lead.full_name = "=CMD|'/C calc'!A0"  # also verify formula-safe CSV escaping!
    won_booked_lead.save()
    CrmAppointment.objects.create(
        lead=won_booked_lead,
        sales_rep=rep,
        booked_by=setter_legit,
        scheduled_at=now,
        status=CrmAppointment.Status.SHOWED,
    )

    # (b) Untouched NEW inbound /apply/ lead auto-WON -> counts in Channel ROI, pays $0 setter bonus!
    CrmLead.objects.create(
        full_name="Direct Inbound AutoWon",
        phone="+19175557450",
        source=CrmLead.Source.WEB_FORM,
        campaign_tag="google_direct",
        status=CrmLead.Status.WON,
        assigned_to=setter_fast,  # assigned, but zero booking / live contact!
        won_at=now,
        won_medallion_number="8B20",
        won_verified_by_pos=True,
    )

    # (c) Lead where setter_fast ONLY logged NO_ANSWER -> auto-WON pays $0 to setter_fast!
    no_ans_won = CrmLead.objects.create(
        full_name="NoAnswer Only Won",
        phone="+19175557451",
        source=CrmLead.Source.WINBACK_POS,
        status=CrmLead.Status.WON,
        assigned_to=setter_fast,
        won_at=now,
        won_medallion_number="8C30",
        won_verified_by_pos=True,
    )
    CrmLeadActivity.objects.create(
        lead=no_ans_won,
        actor=setter_fast,
        activity_type=CrmLeadActivity.ActivityType.CALL,
        outcome=CrmLeadActivity.Outcome.NO_ANSWER,
    )

    data = compute_crm_scoreboard_data(period="7d")
    by_user = {row["username"]: row for row in data["setters"]}

    assert by_user["setter_fast"]["speed_click_flag"] is True
    assert by_user["setter_fast"]["median_inter_dial_sec"] == 10.0
    assert by_user["setter_fast"]["won_total"] == 0
    assert by_user["setter_fast"]["estimated_bonus_usd"] == Decimal("0.00")

    assert by_user["setter_legit"]["speed_click_flag"] is False
    assert by_user["setter_legit"]["median_inter_dial_sec"] == 56.0
    assert by_user["setter_legit"]["showed"] == 1
    assert by_user["setter_legit"]["won_total"] == 1
    assert by_user["setter_legit"]["won_pos_verified"] == 1
    assert by_user["setter_legit"]["estimated_bonus_usd"] == Decimal("95.00")

    # Channel ROI still counts all 3 POS-verified WON leases!
    assert data["totals"]["won_total"] == 3
    assert data["totals"]["won_pos_verified"] == 3
    assert data["totals"]["won_unattributed"] == 2
    assert len(data["referrals"]) == 1
    assert data["referrals"][0]["referred_by_driver_id"] == "DRV-555"
    assert data["referrals"][0]["referral_bonus_usd"] == Decimal("50.00")

    # RBAC: crm_leads_setter gets 403 on Scoreboard & CSV Export
    client.force_login(setter_legit)
    assert client.get(reverse("crm:lead_scoreboard")).status_code == 403
    assert client.get(reverse("crm:lead_scoreboard_export")).status_code == 403

    # CRM staff gets 200 on Scoreboard & formula-safe CSV Export
    client.force_login(admin)
    r_sb = client.get(reverse("crm:lead_scoreboard") + "?period=7d")
    assert r_sb.status_code == 200
    sb_html = r_sb.content.decode("utf-8")
    assert "SPEED-CLICK FLAG" in sb_html
    assert "$95.00" in sb_html
    assert "DRV-555" in sb_html

    r_csv = client.get(reverse("crm:lead_scoreboard_export") + "?period=7d")
    assert r_csv.status_code == 200
    csv_text = r_csv.content.decode("utf-8")
    assert "'=CMD|'/C calc'!A0" in csv_text  # formula-escaped!
    assert "SPEED-CLICK FLAG" in csv_text

    # Admin 'Send Test Scoreboard Now' sends email WITHOUT stamping last_scoreboard_sent_date
    with patch("apps.crm.email_services.send_mime_message_via_gmail_api") as mock_send:
        r_test = client.post(reverse("crm_settings:scoreboard_send_test"))
        assert r_test.status_code == 302
        assert mock_send.call_count == 1
        cfg.refresh_from_db()
        assert cfg.last_scoreboard_sent_date is None

    # Scheduled Friday 5:35 PM ET delivery sends once & stamps date
    friday_1735 = dt_cls(2026, 7, 17, 17, 35, tzinfo=EASTERN_TZ)  # 2026-07-17 is Friday
    with patch("apps.crm.email_services.send_mime_message_via_gmail_api") as mock_send:
        sched_res = run_scheduled_crm_scoreboard_email(now=friday_1735)
        assert sched_res["status"] == "SENT"
        assert mock_send.call_count == 1
        cfg.refresh_from_db()
        assert cfg.last_scoreboard_sent_date == date(2026, 7, 17)


@pytest.mark.django_db
def test_phase2_cold_cache_sql_query_budget_under_10(client, django_assert_max_num_queries):
    from django.core.cache import cache

    from apps.core.cache_utils import invalidate_crm_cache

    admin = _make_user("cold_admin", is_admin=True, modules={"crm": ACCESS_EDIT})
    setter = _make_user("cold_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    rep = _make_user("cold_rep", modules={"crm": ACCESS_EDIT}, is_sales_rep=True)

    now = timezone.now()
    for i in range(6):
        ld = CrmLead.objects.create(
            full_name=f"Cold Lead {i}",
            phone=f"+1917555760{i}",
            hack_license=f"597600{i}",
            assigned_to=setter,
            status=CrmLead.Status.WON if i == 0 else CrmLead.Status.NEW,
            won_at=now if i == 0 else None,
            won_verified_by_pos=(i == 0),
            won_medallion_number="9A01" if i == 0 else "",
        )
        CrmLeadActivity.objects.create(
            lead=ld,
            actor=setter,
            activity_type=CrmLeadActivity.ActivityType.CALL,
            outcome=CrmLeadActivity.Outcome.QUALIFIED,
        )
        if i == 0:
            CrmAppointment.objects.create(
                lead=ld,
                sales_rep=rep,
                booked_by=setter,
                scheduled_at=now,
                status=CrmAppointment.Status.SHOWED,
            )

    client.force_login(admin)

    # 1. Cold-cache lead_list <= 10 SQL queries
    cache.clear()
    invalidate_crm_cache()
    with django_assert_max_num_queries(10):
        assert client.get(reverse("crm:lead_list")).status_code == 200

    # 2. Cold-cache appointments_board <= 10 SQL queries
    cache.clear()
    invalidate_crm_cache()
    with django_assert_max_num_queries(10):
        assert client.get(reverse("crm:appointments_board")).status_code == 200

    # 3. Cold-cache lead_scoreboard <= 10 SQL queries
    cache.clear()
    invalidate_crm_cache()
    with django_assert_max_num_queries(10):
        assert client.get(reverse("crm:lead_scoreboard")).status_code == 200

    # 4. Cold-cache lead_queue <= 10 SQL queries (for sandboxed setter)
    client.force_login(setter)
    cache.clear()
    invalidate_crm_cache()
    with django_assert_max_num_queries(10):
        assert client.get(reverse("crm:lead_queue")).status_code == 200






