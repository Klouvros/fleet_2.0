import html
from datetime import timedelta
from decimal import Decimal

import psycopg
import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import ProgrammingError, connection, transaction
from django.utils import timezone

from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.core.models import StaffModuleAccess, User
from apps.pos_mirror.models import PosDriver, PosDriverPreset, PosMedallion, PosOwner


@pytest.mark.django_db
def test_unauthenticated_ops_redirects_to_login(client):
    response = client.get("/ops/")
    assert response.status_code == 302
    assert response["Location"] == "/login/?next=/ops/"


@pytest.mark.django_db
def test_driver_user_gets_403_on_ops(client):
    driver = User.objects.create_user(
        username="test_driver",
        password="testpassword123!",
        user_type=User.UserType.DRIVER,
        pos_driver_id="1001",
    )
    assert client.login(username=driver.username, password="testpassword123!")

    response = client.get("/ops/")
    assert response.status_code == 403


@pytest.mark.django_db
def test_staff_user_can_view_ops_and_synced_medallions(client, seeded_pos_mirror):
    ops_group, _ = Group.objects.get_or_create(name="Operations")
    staff_user = User.objects.create_user(
        username="test_ops_staff",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
        is_staff=False,
        is_superuser=False,
    )
    staff_user.groups.add(ops_group)
    StaffModuleAccess.objects.get_or_create(user=staff_user, module_key="contracts")
    assert client.login(username=staff_user.username, password="testpassword123!")

    response = client.get("/ops/")
    assert response.status_code == 200
    body = response.content.decode()
    unescaped_body = html.unescape(body)

    # Exception-only Operations Dashboard & Bekman's branding (zero embedded tables)
    assert "Operations Dashboard" in unescaped_body
    assert "<table" not in body
    assert "Medallion Owner Contracts" in unescaped_body
    assert 'data-sync-status="fresh"' in body
    assert "Bekman's Synced:" in unescaped_body
    assert "POS Synced:" not in unescaped_body

    # Collapsible sidebar toggle & localStorage persistence key, and NO duplicate nav links in <header>
    assert 'id="sidebar-toggle-btn"' in body
    assert "fleet2_sidebar_collapsed" in body
    assert "Upcoming Modules" not in unescaped_body
    assert ">Onboarding<" not in body
    assert ">Insights<" not in body
    sidebar_tag = body.split('<aside id="app-sidebar"', 1)[1].split(">", 1)[0]
    assert "md:sticky" in sidebar_tag
    assert "md:top-0" in sidebar_tag
    assert "md:h-screen" in sidebar_tag
    assert "Change Password" in unescaped_body
    assert "Log Out" in unescaped_body
    header_html = body.split("<header", 1)[1].split("</header>", 1)[0]
    assert "/ops/contracts/" not in header_html
    assert "/ops/driver-audit/" not in header_html
    assert "/ops/staff/" not in header_html

    # Seeded state has 7 missing contracts (excluding 509 with 0 active meds),
    # 1 roster hygiene issue (509 ready to archive), and 0 expired/coming-due contracts (card hidden)
    cards_by_key = {c["key"]: c for c in response.context["attention_cards"]}
    assert set(cards_by_key.keys()) == {"missing_contracts", "bekmans_roster_health"}
    assert cards_by_key["missing_contracts"]["count"] == 7
    assert cards_by_key["missing_contracts"]["url"] == "/ops/contracts/?tab=missing"
    assert cards_by_key["bekmans_roster_health"]["count"] == 1
    assert cards_by_key["bekmans_roster_health"]["severity"] == "amber"
    assert cards_by_key["bekmans_roster_health"]["details"] == ["1 Active w/ 0 Meds to Archive"]
    assert "contracts_due_no_renewal" not in cards_by_key
    assert "driver_lease_audit" not in cards_by_key  # staff_user only has 'contracts'

    # Numeric pos_owner_id labels and raw medallion tables must not appear on /ops/
    assert "Y201432C" not in body
    assert "Owner #" not in unescaped_body
    assert "#501" not in unescaped_body
    assert "#502" not in unescaped_body

    # Verify mirror tables remain readable via web_app
    assert PosOwner.objects.count() == 10
    assert PosOwner.objects.active().count() == 8
    assert PosOwner.objects.with_active_medallions().count() == 7
    harbor_owner = PosOwner.objects.get(owner_id=501)
    assert harbor_owner.tco == 3
    assert PosDriver.objects.filter(status_id=1).count() == 16
    assert PosDriver.objects.count() == 20
    sample_driver = PosDriver.objects.get(driver_id=1001)
    assert sample_driver.full_name == "Marcus J Alvarez"
    assert PosDriverPreset.objects.filter(deleted=False).count() == 25


@pytest.mark.django_db
def test_exception_dashboard_auto_renew_exclusion_roster_health_and_all_clear(
    client, seeded_pos_mirror
):
    ops_group, _ = Group.objects.get_or_create(name="Operations")
    ops_user = User.objects.create_user(
        username="test_exc_ops",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
    )
    ops_user.groups.add(ops_group)
    StaffModuleAccess.objects.get_or_create(user=ops_user, module_key="contracts")
    StaffModuleAccess.objects.get_or_create(user=ops_user, module_key="driver_audit")

    today = timezone.localdate()

    # Cover all 7 active-medallion owners (501, 502, 503, 504, 505, 508, 510):
    # - 501: EXECUTED with auto_renew=True expiring in 25 days -> MUST NOT trigger Coming Due (No Renewal)
    OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Harbor Cab Holdings LLC",
        counterparty_email="billing@harborcab.example",
        effective_date=today - timedelta(days=340),
        expiration_date=today + timedelta(days=25),
        auto_renew=True,
        notice_days=60,
        updated_by=ops_user,
    )
    # - Remaining 6 owners: EXECUTED far out (>180d)
    for oid, name in (
        (502, "Midtown Transit Group"),
        (503, "Queensboro Medallion Corp"),
        (504, "East River Mobility LLC"),
        (505, "Brooklyn Yellow Fleet Inc"),
        (508, "Bronx River Cab Co"),
        (510, "Flatiron Medallion Trust"),
    ):
        OwnerContract.objects.create(
            pos_owner_id=oid,
            status=OwnerContract.Status.EXECUTED,
            counterparty_name=name,
            counterparty_email=f"owner{oid}@example.com",
            effective_date=today - timedelta(days=30),
            expiration_date=today + timedelta(days=300),
            auto_renew=True,
            notice_days=60,
            updated_by=ops_user,
        )

    assert client.login(username=ops_user.username, password="testpassword123!")

    # 1. Auto-renew=True expiring in 25d must NOT trigger Coming Due (No Renewal) card
    resp1 = client.get("/ops/")
    cards1 = {c["key"]: c for c in resp1.context["attention_cards"]}
    assert "missing_contracts" not in cards1
    assert "contracts_due_no_renewal" not in cards1
    # Seeded 509 (0 active meds) still triggers Bekman's Roster Health card
    assert "bekmans_roster_health" in cards1

    # 2. Switch 502 to auto_renew=False expiring in 30 days -> triggers Coming Due (No Renewal) (amber)
    c502 = OwnerContract.objects.get(pos_owner_id=502)
    c502.auto_renew = False
    c502.expiration_date = today + timedelta(days=30)
    c502.save()

    resp2 = client.get("/ops/")
    cards2 = {c["key"]: c for c in resp2.context["attention_cards"]}
    assert "contracts_due_no_renewal" in cards2
    assert cards2["contracts_due_no_renewal"]["count"] == 1
    assert cards2["contracts_due_no_renewal"]["severity"] == "amber"
    assert cards2["contracts_due_no_renewal"]["details"] == ["1 Coming Due (No Auto-Renew)"]

    # 3. Mark 503 EXPIRED -> upgrades severity to red and shows both sub-counts
    c503 = OwnerContract.objects.get(pos_owner_id=503)
    c503.status = OwnerContract.Status.EXPIRED
    c503.expiration_date = today - timedelta(days=5)
    c503.save()

    resp3 = client.get("/ops/")
    cards3 = {c["key"]: c for c in resp3.context["attention_cards"]}
    assert cards3["contracts_due_no_renewal"]["count"] == 2
    assert cards3["contracts_due_no_renewal"]["severity"] == "red"
    assert cards3["contracts_due_no_renewal"]["details"] == [
        "1 Expired",
        "1 Coming Due (No Auto-Renew)",
    ]

    # 4. Resolve all issues across Contracts, Bekman's Roster, and Driver Lease Audit -> All Clear state!
    c502.auto_renew = True
    c502.expiration_date = today + timedelta(days=300)
    c502.save()
    c503.status = OwnerContract.Status.EXECUTED
    c503.expiration_date = today + timedelta(days=300)
    c503.save()

    try:
        with seeded_pos_mirror.cursor() as cur:
            # Archive 509 (0 active meds) so Bekman's Roster Health is 100% clean
            cur.execute(
                "UPDATE pos_mirror.pos_owners SET status_id = 1, status = 'INACTIVE' WHERE owner_id = 509;"
            )
            # Clear status_id=0 drivers without leases so Driver Lease Audit is 100% clean
            cur.execute("UPDATE pos_mirror.pos_drivers SET status_id = 1 WHERE status_id = 0;")
        seeded_pos_mirror.commit()

        clean_resp = client.get("/ops/")
        assert clean_resp.status_code == 200
        assert clean_resp.context["attention_cards"] == []
        clean_body = html.unescape(clean_resp.content.decode())
        assert 'data-dashboard-state="all-clear"' in clean_body
        assert "All clear. No open items need attention right now." in clean_body
        assert "Missing Contracts" not in clean_body
        assert "Bekman's Roster Health" not in clean_body
        assert "<table" not in clean_body
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_owners SET status_id = 0, status = 'ACTIVE' WHERE owner_id = 509;"
            )
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_web_app_cannot_insert_or_update_pos_mirror(seeded_pos_mirror):
    # Attempting INSERT on pos_owners via Django ORM (connected as web_app) must fail at PostgreSQL
    with pytest.raises(ProgrammingError) as owner_insert_exc:
        with transaction.atomic():
            PosOwner.objects.create(
                owner_id=99999,
                owner_name="Unauthorized Owner",
                status="ACTIVE",
                synced_at=timezone.now(),
            )
    assert isinstance(owner_insert_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)

    # Attempting UPDATE on pos_owners via Django's web_app DB connection must fail at PostgreSQL
    with pytest.raises(ProgrammingError) as owner_update_exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE pos_mirror.pos_owners SET status = %s WHERE owner_id = %s;",
                    ["INACTIVE", 501],
                )
    assert isinstance(owner_update_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)

    # Attempting INSERT on pos_medallions via Django ORM (connected as web_app) must fail at PostgreSQL
    with pytest.raises(ProgrammingError) as med_insert_exc:
        with transaction.atomic():
            PosMedallion.objects.create(
                taxi_id=99999,
                medallion_no="9Z99",
                plate="Y999999C",
                status_id=1,
                status="ACTIVE",
                owner_id=999,
                owner_name="Unauthorized Write",
                company_name="Blocked Corp",
                owner_email="nope@example.com",
                dr_manager_lease=Decimal("0.00"),
                synced_at=timezone.now(),
            )
    assert isinstance(med_insert_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)

    # Attempting UPDATE on pos_medallions via Django's web_app DB connection must fail at PostgreSQL
    with pytest.raises(ProgrammingError) as med_update_exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE pos_mirror.pos_medallions SET status = %s WHERE medallion_no = %s;",
                    ["STORAGE", "1A32"],
                )
    assert isinstance(med_update_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)

    # Attempting INSERT on pos_driver_presets via Django ORM must also fail at PostgreSQL
    with pytest.raises(ProgrammingError) as preset_insert_exc:
        with transaction.atomic():
            PosDriverPreset.objects.create(
                driver_preset_id=99999,
                driver_id=1001,
                expense_type_id=10,
                expense_type="Unauthorized Charge",
                amount=Decimal("99.00"),
                per_type="WEEKLY",
                deleted=False,
                synced_at=timezone.now(),
            )
    assert isinstance(preset_insert_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)

    # Attempting UPDATE on pos_driver_presets via Django's web_app DB connection must fail at PostgreSQL
    with pytest.raises(ProgrammingError) as preset_update_exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE pos_mirror.pos_driver_presets SET amount = %s WHERE driver_preset_id = %s;",
                    [Decimal("1.00"), 5001],
                )
    assert isinstance(preset_update_exc.value.__cause__, psycopg.errors.InsufficientPrivilege)


@pytest.mark.django_db
def test_sync_badge_turns_stale_when_heartbeat_is_20_minutes_old(client, seeded_pos_mirror):
    staff_user = User.objects.create_user(
        username="test_badge_staff",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
    )
    assert client.login(username=staff_user.username, password="testpassword123!")

    # Confirm fresh state first
    fresh_response = client.get("/ops/")
    assert fresh_response.status_code == 200
    fresh_body = fresh_response.content.decode()
    assert 'data-sync-status="fresh"' in fresh_body
    assert "pos-sync-warning-banner" not in fresh_body

    # Move heartbeat 20 minutes into the past using sync_writer
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            UPDATE pos_mirror.pos_sync_heartbeat
            SET last_success_at = NOW() - INTERVAL '20 minutes'
            WHERE job_name = 'pos_full_sync';
            """
        )
    seeded_pos_mirror.commit()

    stale_response = client.get("/ops/")
    assert stale_response.status_code == 200
    stale_body = stale_response.content.decode()
    unescaped_stale = html.unescape(stale_body)
    assert 'data-sync-status="stale"' in stale_body
    assert "bg-red-50" in stale_body
    assert "pos-sync-warning-banner" in stale_body
    assert "Bekman's Sync Stale:" in unescaped_stale
    assert "Bekman's mirror data is stale" in unescaped_stale
    assert "20m ago" in stale_body


@pytest.mark.django_db
def test_seed_phase0_is_idempotent_and_enforces_admin_flags(settings):
    settings.DEBUG = True
    call_command("seed_phase0")
    call_command("seed_phase0")

    expected_groups = {"Admin", "Operations", "Customer Service", "Executive"}
    assert expected_groups.issubset(set(Group.objects.values_list("name", flat=True)))

    admin_dev = User.objects.get(username="admin_dev")
    assert admin_dev.user_type == User.UserType.STAFF
    assert admin_dev.is_staff is True
    assert admin_dev.is_superuser is True

    for username in ("ops_dev", "cs_dev", "exec_dev"):
        user = User.objects.get(username=username)
        assert user.user_type == User.UserType.STAFF
        assert user.is_staff is False
        assert user.is_superuser is False

    driver_dev = User.objects.get(username="driver_dev")
    assert driver_dev.user_type == User.UserType.DRIVER
    assert driver_dev.is_staff is False
    assert driver_dev.is_superuser is False
