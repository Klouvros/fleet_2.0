"""Tests for Global Ctrl+K Omni-Search and Unified 360° Medallion & Driver Drawer."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.after_hours.models import AfterHoursCallLog, AlertTier, CallCategory
from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.core.models import StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.time_utils import eastern_today
from apps.crm.models import CrmAppointment, CrmContact, CrmLead, CrmOpportunity
from apps.garage_check_in.models import GarageCheckInRecord, GarageMechanic
from apps.hack_ups.models import HackUpVehicle
from apps.insurance.models import (
    AccidentRecord,
    DriverWatchListEntry,
    LiabilityPolicy,
    MedallionInsuranceLink,
    NotApprovedDriver,
    SurchargeReason,
    WorkersCompPolicy,
)
from apps.sms.models import SmsMessageLog
from apps.tolls.models import TollReconciliation, TollSettings
from sync_worker.seed_mock_pos import seed_mock_pos

pytestmark = pytest.mark.django_db


def _make_staff(
    username: str,
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    modules: dict[str, str] | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@qmltaxi.example",
        password="TestPassword123!",
        user_type=User.UserType.STAFF,
        is_superuser=is_superuser,
        is_staff=is_superuser,
        has_finance_access=has_finance_access,
    )
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.create(
            user=user,
            module_key=mod_key,
            access_level=level,
        )
    return user


@pytest.fixture
def drawer_pos_enrichment(seeded_pos_mirror, sync_writer_conn):
    """
    Add overdue inspection date, secondary lease card, and missing-contact driver
    to pos_mirror, and cleanly restore pos_mirror on teardown so subsequent tests
    never see leaked mirror rows.
    """
    today_ny = eastern_today()
    overdue_date = today_ny - timedelta(days=5)
    soon_date = today_ny + timedelta(days=4)
    ok_date = today_ny + timedelta(days=90)

    with sync_writer_conn.cursor() as cur:
        # Make medallion 1A32 (taxi_id=101) have an overdue TLC inspection and MOD primary driver
        cur.execute(
            """
            UPDATE pos_mirror.pos_medallions
            SET tlc_inspection_date = %s,
                mile_run_date = %s,
                state_inspection_date = %s,
                ins_policy = 'HF1A320001',
                wcomp_policy = ''
            WHERE taxi_id = 101
            """,
            (overdue_date, soon_date, ok_date),
        )
        # Ensure primary driver 1001 is on 1A32 with MOD lease type and known hack/phone
        cur.execute(
            """
            UPDATE pos_mirror.pos_drivers
            SET medallion_no = '1A32',
                status_id = 0,
                lease_type_txt = 'MOD',
                hack_license = '5901001',
                cell_phone = '718-555-9901',
                email = 'marcus1001@example.com',
                balance = -425.50
            WHERE driver_id = 1001
            """
        )
        # Add a secondary driver 1002 onto 1A32 via lease card (triggers MOD 1-driver violation)
        cur.execute(
            """
            UPDATE pos_mirror.pos_drivers
            SET hack_license = '5901002',
                cell_phone = '',
                email = ''
            WHERE driver_id = 1002
            """
        )
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no = '1A32'")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards
                (medallion_no, hack_license, driver_name, status_id, synced_at)
            VALUES
                ('1A32', '5901001', 'Marcus Alvarez', 0, NOW()),
                ('1A32', '5901002', 'Priya Patel', 1, NOW())
            """
        )
        # Upsert live metric for driver 1001
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_live_metrics
                (hack_license, medallion_no, cc_unsettled_7d, installments_remaining, synced_at)
            VALUES ('5901001', '1A32', 310.25, 180.00, NOW())
            ON CONFLICT (hack_license) DO UPDATE
            SET medallion_no = EXCLUDED.medallion_no,
                cc_unsettled_7d = EXCLUDED.cc_unsettled_7d,
                installments_remaining = EXCLUDED.installments_remaining
            """
        )
    sync_writer_conn.commit()
    try:
        yield sync_writer_conn
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pos_mirror.pos_medallions
                SET tlc_inspection_date = NULL,
                    mile_run_date = NULL,
                    state_inspection_date = NULL
                WHERE taxi_id = 101
                """
            )
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no = '1A32'")
            cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license = '5901001'")
        sync_writer_conn.commit()
        seed_mock_pos(sync_writer_conn)


def _seed_full_cross_module_ops_data(rep_user: User):
    """Populate cross-module ops records for medallion 1A32 & driver 1001 (hack 5901001)."""
    today_ny = eastern_today()
    now = timezone.now()

    MedallionInsuranceLink.objects.update_or_create(
        medallion_no="1A32",
        defaults={
            "liability_policy_no": "HF1A320001",
            "wc_policy_no": "",
            "lease_type": "MOD",
            "wc_exempt_approved": True,
        },
    )
    LiabilityPolicy.objects.update_or_create(
        policy_number="HF1A320001-01",
        defaults={
            "derived_policy": "HF1A320001",
            "medallion_no": "1A32",
            "status": "In Force",
            "insured_name": "Harbor Cab Holdings LLC",
            "lease_type": "MOD",
            "effective_date": today_ny - timedelta(days=30),
            "annual_premium": Decimal("13456.78"),
            "is_active": True,
        },
    )
    # Unlinked WC policy to verify policy search link isolation
    WorkersCompPolicy.objects.update_or_create(
        policy_number="WC-UNLINKED-99",
        defaults={
            "insured_name": "Unlinked Fleet Corp",
            "managing_co": "QML",
            "annual_premium": Decimal("4321.00"),
            "is_active": True,
        },
    )
    SurchargeReason.objects.create(
        medallion_no="1A32",
        scope=SurchargeReason.Scope.DRIVER,
        driver_hack="5901001",
        driver_name="Marcus Alvarez",
        reason_label="At-Fault Accident",
        reason_note="Review at renewal",
        is_active=True,
    )
    NotApprovedDriver.objects.update_or_create(
        driver_hack="5901001",
        defaults={
            "driver_name": "Marcus Alvarez",
            "medallion_no": "1A32",
            "declined_date": today_ny - timedelta(days=10),
            "reason": "Excessive MVR points",
            "disposition": NotApprovedDriver.Disposition.ACTIVE_BLOCK,
        },
    )
    DriverWatchListEntry.objects.update_or_create(
        driver_hack="5901001",
        defaults={
            "driver_name": "Marcus Alvarez",
            "baseline_accidents": 2,
            "status": DriverWatchListEntry.Status.WATCHING,
        },
    )
    AccidentRecord.objects.update_or_create(
        external_key="TEST-ACC-1A32-1",
        defaults={
            "accident_datetime": now - timedelta(days=20),
            "accident_date": today_ny - timedelta(days=20),
            "medallion_no": "1A32",
            "driver_hack": "5901001",
            "driver_name": "Marcus Alvarez",
            "secondary_note": "Claim open against QML",
            "accident_status": AccidentRecord.AccidentStatus.CLAIM,
        },
    )

    # Hack-up + Garage
    HackUpVehicle.objects.create(
        medallion_no="1A32",
        hack_type=HackUpVehicle.HackType.RE_HACK,
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_year=2025,
        vehicle_model="SIENNA",
        tlc_appt_date=today_ny + timedelta(days=7),
        leased=False,
    )
    mech = GarageMechanic.objects.create(name="Carlos Tech")
    GarageCheckInRecord.objects.create(
        medallion_no="1A32",
        reason=GarageCheckInRecord.Reason.REPAIR,
        issue_description="Check engine light",
        mechanic=mech,
        checked_out=False,
    )

    # Tolls (Finance Gate)
    TollSettings.objects.update_or_create(pk=1, defaults={"lookback_days": 30})
    TollReconciliation.objects.update_or_create(
        toll_key="TOLL-1A32-OPEN-1",
        defaults={
            "tag": "00812340101",
            "tag_note": "1A32",
            "toll_amount": Decimal("87.50"),
            "tran_datetime": now - timedelta(days=2),
            "post_date": today_ny - timedelta(days=2),
            "suggested_medallion": "1A32",
            "status": TollReconciliation.Status.UNRESOLVED,
        },
    )

    # Balances sheet entry
    sheet = WeeklyBalanceSheet.objects.create(
        week_date=today_ny - timedelta(days=today_ny.weekday()),
        title="Week Test",
    )
    WeeklyBalanceEntry.objects.create(
        sheet=sheet,
        medallion_no="1A32",
        driver_name="Marcus Alvarez",
        hack_license="5901001",
        monday_balance=Decimal("-425.50"),
        lease_type="MOD",
        payment_status=WeeklyBalanceEntry.PaymentStatus.UNPAID,
    )

    # After-Hours + SMS
    AfterHoursCallLog.objects.create(
        retell_call_id="retell-test-1a32",
        from_number="+17185559901",
        started_at=now - timedelta(hours=3),
        category=CallCategory.VEHICLE_WILL_NOT_RUN_TOW,
        alert_tier=AlertTier.EMERGENCY,
        matched_driver_id="1001",
        matched_medallion="1A32",
        caller_name="Marcus Alvarez",
        hack_license="5901001",
        summary="Battery dead on Northern Blvd; tow requested.",
    )
    SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="TLC Reminder",
        medallion_no="1A32",
        hack_license="5901001",
        driver_name="Marcus Alvarez",
        phone="+17185559901",
        status=SmsMessageLog.Status.SENT,
        message_body="Please bring cab 1A32 for TLC inspection.",
    )

    # CRM Lead, Appointment, Opportunity, Contact
    lead = CrmLead.objects.create(
        full_name="Marcus Alvarez",
        phone="+17185559901",
        hack_license="5901001",
        source=CrmLead.Source.WINBACK_POS,
        status=CrmLead.Status.WON,
        won_verified_by_pos=True,
        won_medallion_number="1A32",
    )
    CrmAppointment.objects.create(
        lead=lead,
        sales_rep=rep_user,
        scheduled_at=now + timedelta(days=1),
        status=CrmAppointment.Status.BOOKED,
    )
    CrmOpportunity.objects.create(
        driver_hack="5901001",
        driver_name="Marcus Alvarez",
        phone="+17185559901",
        stage="Closed Won",
        medallion_no="1A32",
        lease_type="MOD",
    )
    CrmContact.objects.create(
        hack_license="5901001",
        first_name="Marcus",
        last_name="Alvarez",
        phone="+17185559901",
        lead_source="Win-Back",
    )


# ============================================================================
# 1. RBAC Lockdown Tests
# ============================================================================


def test_sandboxed_kiosk_and_zero_module_users_blocked_403_and_no_trigger(
    client, seeded_pos_mirror
):
    setter = _make_staff("setter_only", modules={"crm_leads_setter": ACCESS_EDIT})
    garage = _make_staff("garage_only", modules={"garage_check_in": ACCESS_EDIT})
    zero_mod = _make_staff("zero_mod_staff", modules={})

    endpoints = [
        reverse("global_omni_search") + "?q=1A32",
        reverse("entity_medallion_drawer", args=["1A32"]),
        reverse("entity_driver_drawer", args=[1001]),
    ]

    # Unauthenticated -> 302 login redirect
    for url in endpoints:
        assert client.get(url).status_code == 302

    # Lead setter only -> 403 on all 3 + no Ctrl+K trigger on queue page
    client.force_login(setter)
    for url in endpoints:
        assert client.get(url).status_code == 403
        assert client.get(url, HTTP_HX_REQUEST="true").status_code == 403
    q_resp = client.get(reverse("crm:lead_queue"))
    assert q_resp.status_code == 200
    assert b"omni-search-trigger" not in q_resp.content
    assert b"omni-search-modal" not in q_resp.content

    # Garage kiosk only -> 403 on all 3 + no Ctrl+K trigger on garage page
    client.force_login(garage)
    for url in endpoints:
        assert client.get(url).status_code == 403
        assert client.get(url, HTTP_HX_REQUEST="true").status_code == 403
    g_resp = client.get(reverse("garage_check_in:dashboard"))
    assert g_resp.status_code == 200
    assert b"omni-search-trigger" not in g_resp.content

    # Zero-module staff -> 403 on all 3 + no Ctrl+K trigger on /ops/
    client.force_login(zero_mod)
    for url in endpoints:
        assert client.get(url).status_code == 403
    d_resp = client.get(reverse("ops_dashboard"))
    assert d_resp.status_code == 200
    assert b"omni-search-trigger" not in d_resp.content


def test_authorized_ops_user_sees_search_trigger_and_back_button_chrome(
    client, seeded_pos_mirror
):
    ops_user = _make_staff("ops_viewer", modules={"inspections": ACCESS_READ_ONLY})
    client.force_login(ops_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    assert b"omni-search-trigger" in resp.content
    assert b"omni-search-modal" in resp.content
    assert b"entity-drawer-back-btn" in resp.content


# ============================================================================
# 2. Omni-Search Results, Guardrails & Policy Routing Isolation
# ============================================================================


def test_omni_search_guardrails_wildcards_and_policy_routing(
    client, drawer_pos_enrichment
):
    su = _make_staff("su_search", is_superuser=True, has_finance_access=True)
    _seed_full_cross_module_ops_data(su)

    # 1) Too-short query (<2 chars) executes 0 search queries
    client.force_login(su)
    short_resp = client.get(reverse("global_omni_search") + "?q=a", HTTP_HX_REQUEST="true")
    assert short_resp.status_code == 200
    assert b"2 characters" in short_resp.content

    # 2) Escaped wildcard `%` does NOT dump fleet rows
    pct_resp = client.get(reverse("global_omni_search") + "?q=%%", HTTP_HX_REQUEST="true")
    assert pct_resp.status_code == 200
    assert b"No matches found" in pct_resp.content

    # 3) Medallion search deduplicates 1A32 active-first and displays overdue inspection alert
    med_resp = client.get(reverse("global_omni_search") + "?q=1A32", HTTP_HX_REQUEST="true")
    assert med_resp.status_code == 200
    body = med_resp.content.decode()
    assert body.count('data-omni-item="medallion"') == 1
    assert "Overdue (TLC)" in body
    assert "MOD" in body

    # 4) Driver last-4 phone match works cleanly on pure-digit query
    phone_resp = client.get(reverse("global_omni_search") + "?q=9901", HTTP_HX_REQUEST="true")
    assert phone_resp.status_code == 200
    assert b"Marcus Alvarez" in phone_resp.content

    # 5) Unlinked policy routes insurance_ops-only user to /ops/insurance/ (NEVER /ops/finance/insurance/)
    ins_ops_only = _make_staff("ins_ops_only", modules={"insurance_ops": ACCESS_READ_ONLY})
    client.force_login(ins_ops_only)
    pol_ops_resp = client.get(
        reverse("global_omni_search") + "?q=WC-UNLINKED-99",
        HTTP_HX_REQUEST="true",
    )
    assert pol_ops_resp.status_code == 200
    pol_ops_html = pol_ops_resp.content.decode()
    assert "WC-UNLINKED-99" in pol_ops_html
    assert "/ops/insurance/" in pol_ops_html
    assert "/ops/finance/insurance/" not in pol_ops_html
    assert "4,321.00" not in pol_ops_html

    # 6) Finance-authorized insurance_finance user routes unlinked WC policy to /ops/finance/insurance/
    fin_user = _make_staff(
        "fin_ins_user",
        has_finance_access=True,
        modules={"insurance_finance": ACCESS_READ_ONLY},
    )
    client.force_login(fin_user)
    pol_fin_resp = client.get(
        reverse("global_omni_search") + "?q=WC-UNLINKED-99",
        HTTP_HX_REQUEST="true",
    )
    assert pol_fin_resp.status_code == 200
    assert "/ops/finance/insurance/" in pol_fin_resp.content.decode()


# ============================================================================
# 3. Finance Gate Isolation on Medallion 360° Drawer
# ============================================================================


def test_medallion_drawer_finance_gate_isolation_and_flags(
    client, drawer_pos_enrichment
):
    su = _make_staff("su_med", is_superuser=True, has_finance_access=True)
    _seed_full_cross_module_ops_data(su)

    # Operations user with insurance_ops + inspections (NO Finance Gate, NO insurance_finance, NO tolls)
    ops_user = _make_staff(
        "ops_ins_only",
        has_finance_access=False,
        modules={
            "insurance_ops": ACCESS_READ_ONLY,
            "inspections": ACCESS_READ_ONLY,
        },
    )
    client.force_login(ops_user)
    resp = client.get(
        reverse("entity_medallion_drawer", args=["1A32"]),
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    html = resp.content.decode()

    # Allowed ops data IS visible
    assert "HF1A320001-01" in html
    assert "In Force" in html
    assert "EXEMPTION VIOLATION" in html
    assert "At-Fault Accident" in html
    assert "Not Approved Driver" in html
    assert "Watch List" in html
    assert "Accidents (12m): 1" in html
    assert "Overdue (5d)" in html

    # Finance figures & Tolls are STRICTLY absent
    assert "13,456.78" not in html
    assert "4,321.00" not in html
    assert "87.50" not in html
    assert 'data-finance-section="insurance"' not in html
    assert 'data-drawer-card="tolls"' not in html

    # Finance-authorized user sees Hereford annual premium and Unassigned Tolls
    fin_user = _make_staff(
        "fin_full",
        has_finance_access=True,
        modules={
            "insurance_ops": ACCESS_READ_ONLY,
            "insurance_finance": ACCESS_READ_ONLY,
            "tolls": ACCESS_READ_ONLY,
        },
    )
    client.force_login(fin_user)
    fin_resp = client.get(
        reverse("entity_medallion_drawer", args=["1A32"]),
        HTTP_HX_REQUEST="true",
    )
    assert fin_resp.status_code == 200
    fin_html = fin_resp.content.decode()
    assert "$13,456.78" in fin_html
    assert "$87.50" in fin_html
    assert 'data-finance-section="insurance"' in fin_html
    assert 'data-drawer-card="tolls"' in fin_html


# ============================================================================
# 4. Module Isolation & Red Flags on Driver 360° Drawer
# ============================================================================


def test_driver_drawer_module_isolation_and_not_approved_banner(
    client, drawer_pos_enrichment, django_assert_max_num_queries
):
    su = _make_staff("su_drv", is_superuser=True, has_finance_access=True)
    _seed_full_cross_module_ops_data(su)

    # User with ONLY inspections (balances=NONE, crm=NONE, sms=NONE, after_hours=NONE, insurance_ops=NONE)
    minimal_user = _make_staff(
        "insp_only_user",
        modules={"inspections": ACCESS_READ_ONLY},
    )
    client.force_login(minimal_user)
    cache.clear()
    # Auth (2) + RBAC (2) + Q1 only (1) = 5 SQL queries (0 for balances, crm, comms)
    with django_assert_max_num_queries(5):
        min_resp = client.get(
            reverse("entity_driver_drawer", args=[1001]),
            HTTP_HX_REQUEST="true",
        )
    assert min_resp.status_code == 200
    min_html = min_resp.content.decode()
    assert "Marcus Alvarez" in min_html
    assert 'data-drawer-card="balances"' not in min_html
    assert 'data-drawer-card="crm"' not in min_html
    assert 'data-drawer-card="comms"' not in min_html
    assert 'data-not-approved-banner="true"' not in min_html

    # READ_ONLY user with crm + balances + sms sees cards & NotApproved banner, hides SMS Composer write CTA
    ro_user = _make_staff(
        "ro_crm_bal_sms",
        modules={
            "crm": ACCESS_READ_ONLY,
            "balances": ACCESS_READ_ONLY,
            "sms": ACCESS_READ_ONLY,
            "after_hours": ACCESS_READ_ONLY,
        },
    )
    client.force_login(ro_user)
    ro_resp = client.get(
        reverse("entity_driver_drawer", args=[1001]),
        HTTP_HX_REQUEST="true",
    )
    assert ro_resp.status_code == 200
    ro_html = ro_resp.content.decode()
    assert 'data-not-approved-banner="true"' in ro_html
    assert "Excessive MVR points" in ro_html
    assert 'data-drawer-card="balances"' in ro_html
    assert "-$425.50" in ro_html
    assert "$310.25" in ro_html
    assert 'data-drawer-card="crm"' in ro_html
    assert "POS Verified" in ro_html
    assert "EMERGENCY" in ro_html
    assert "SMS Composer" not in ro_html
    assert "SMS Logs" in ro_html

    # Driver 1002 with blank phone/email displays Missing Phone / Missing Email badges
    miss_resp = client.get(
        reverse("entity_driver_drawer", args=[1002]),
        HTTP_HX_REQUEST="true",
    )
    assert miss_resp.status_code == 200
    miss_html = miss_resp.content.decode()
    assert "Missing Phone" in miss_html
    assert "Missing Email" in miss_html


# ============================================================================
# 5. Cold-Cache Query Budget & Dual HTMX / Full-Page Rendering Assertions
# ============================================================================


def test_cold_cache_query_budgets_and_dual_rendering(
    client, drawer_pos_enrichment, django_assert_max_num_queries
):
    su = _make_staff("su_budget", is_superuser=True, has_finance_access=True)
    _seed_full_cross_module_ops_data(su)
    client.force_login(su)

    # 1) /ops/search/ <= 4 SQL queries (cold cache)
    cache.clear()
    with django_assert_max_num_queries(4):
        s_resp = client.get(
            reverse("global_omni_search") + "?q=1A32",
            HTTP_HX_REQUEST="true",
        )
    assert s_resp.status_code == 200
    assert b"1A32" in s_resp.content

    # 2) HTMX Medallion 360° Drawer <= 8 SQL queries (cold cache, all modules active)
    cache.clear()
    with django_assert_max_num_queries(8):
        m_htmx = client.get(
            reverse("entity_medallion_drawer", args=["1A32"]),
            HTTP_HX_REQUEST="true",
        )
    assert m_htmx.status_code == 200
    assert b"data-entity-drawer=\"medallion\"" in m_htmx.content
    assert b"<html" not in m_htmx.content

    # 3) HTMX Driver 360° Drawer <= 8 SQL queries (cold cache, all modules active)
    cache.clear()
    with django_assert_max_num_queries(8):
        d_htmx = client.get(
            reverse("entity_driver_drawer", args=[1001]),
            HTTP_HX_REQUEST="true",
        )
    assert d_htmx.status_code == 200
    assert b"data-entity-drawer=\"driver\"" in d_htmx.content
    assert b"<html" not in d_htmx.content

    # 4) Direct full-page GET Medallion 360° <= 10 SQL queries (cold cache)
    cache.clear()
    with django_assert_max_num_queries(10):
        m_full = client.get(reverse("entity_medallion_drawer", args=["1A32"]))
    assert m_full.status_code == 200
    assert b"<html" in m_full.content
    assert b"360&deg; Full-Page View" in m_full.content
    assert b"1A32" in m_full.content

    # 5) Direct full-page GET Driver 360° <= 10 SQL queries (cold cache)
    cache.clear()
    with django_assert_max_num_queries(10):
        d_full = client.get(reverse("entity_driver_drawer", args=[1001]))
    assert d_full.status_code == 200
    assert b"<html" in d_full.content
    assert b"Marcus Alvarez" in d_full.content

    # 6) Missing entities return clean 404 on both HTMX and direct GET
    assert client.get(reverse("entity_medallion_drawer", args=["NOPE99"])).status_code == 404
    assert (
        client.get(
            reverse("entity_medallion_drawer", args=["NOPE99"]),
            HTTP_HX_REQUEST="true",
        ).status_code
        == 404
    )
    assert client.get(reverse("entity_driver_drawer", args=[999999])).status_code == 404
    assert (
        client.get(
            reverse("entity_driver_drawer", args=[999999]),
            HTTP_HX_REQUEST="true",
        ).status_code
        == 404
    )
