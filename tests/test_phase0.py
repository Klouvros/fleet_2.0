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

    # Scorecard layout & Bekman's branding
    assert "Operations Scorecard" in unescaped_body
    assert "Contract Coverage" in unescaped_body
    assert "Missing Contracts" in unescaped_body
    assert "Expired / Past Cutoff" in unescaped_body
    assert "Coming Due (Next 60 Days)" in unescaped_body
    assert "Active Fleet (Bekman's)" in unescaped_body
    assert "Medallion Owner Contracts" in unescaped_body
    assert 'data-sync-status="fresh"' in body
    assert "Bekman's Synced:" in unescaped_body
    assert "POS Synced:" not in unescaped_body

    # Long synced medallion list must NOT be rendered on /ops/
    assert "Y201432C" not in body
    assert "Y199432C" not in body

    # Active fleet counts on scorecard exclude inactive medallions/owners and 0-active-medallion owners (509)
    scorecard = response.context["scorecard"]
    assert scorecard["active_medallions_count"] == 12
    assert scorecard["active_owners_count"] == 7
    assert scorecard["coverage_covered"] == 0
    assert scorecard["coverage_total"] == 7
    assert scorecard["missing_contracts_count"] == 7
    assert scorecard["expired_or_past_cutoff_count"] == 0
    assert scorecard["coming_due_60d_count"] == 0

    # Roster health bar reflects seeded 0-active-medallion active owner (509) and 0 critical issues
    roster_health = response.context["roster_health"]
    assert roster_health["critical_count"] == 0
    assert roster_health["ready_to_archive_count"] == 1
    assert roster_health["total_issues"] == 1
    assert "1 Active Owner to Archive (0 Meds)" in unescaped_body

    # Missing Contracts action queue prioritizes highest active medallion count first (excludes 509 with 0 active meds)
    missing_top = response.context["missing_owners_top"]
    assert len(missing_top) == 7
    assert missing_top[0]["owner"].owner_name == "Harbor Cab Holdings LLC"
    assert missing_top[0]["active_medallion_count"] == 3
    assert "Gramercy Fleet Associates" not in unescaped_body
    assert [row["active_medallion_count"] for row in missing_top] == sorted(
        [row["active_medallion_count"] for row in missing_top], reverse=True
    )

    # Numeric pos_owner_id labels must not appear on the dashboard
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
def test_ops_scorecard_highlights_coming_due_expired_and_priority_missing(client, seeded_pos_mirror):
    ops_group, _ = Group.objects.get_or_create(name="Operations")
    ops_user = User.objects.create_user(
        username="test_scorecard_ops",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
    )
    ops_user.groups.add(ops_group)
    StaffModuleAccess.objects.get_or_create(user=ops_user, module_key="contracts")

    cs_group, _ = Group.objects.get_or_create(name="Customer Service")
    cs_user = User.objects.create_user(
        username="test_scorecard_cs",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
    )
    cs_user.groups.add(cs_group)
    StaffModuleAccess.objects.get_or_create(user=cs_user, module_key="contracts")

    today = timezone.localdate()

    # 501: EXPIRED contract (must appear FIRST in Left Card)
    OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.EXPIRED,
        counterparty_name="Harbor Cab Holdings LLC",
        counterparty_email="billing@harborcab.example",
        effective_date=today - timedelta(days=400),
        expiration_date=today - timedelta(days=10),
        auto_renew=False,
        notice_days=60,
        updated_by=ops_user,
    )
    # 502: EXECUTED coming due in 10 days to cutoff
    OwnerContract.objects.create(
        pos_owner_id=502,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Midtown Transit Group",
        counterparty_email="ops@midtowntransit.example",
        effective_date=today - timedelta(days=300),
        expiration_date=today + timedelta(days=70),
        auto_renew=False,
        notice_days=60,
        updated_by=ops_user,
    )
    # 503: EXECUTED in auto-renewing window (cutoff passed, expires in 20 days -> Coming Due, NOT Past Cutoff)
    OwnerContract.objects.create(
        pos_owner_id=503,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Queensboro Medallion Corp",
        counterparty_email="admin@queensboro.example",
        effective_date=today - timedelta(days=345),
        expiration_date=today + timedelta(days=20),
        auto_renew=True,
        notice_days=60,
        updated_by=ops_user,
    )
    # 505: EXECUTED safely far out (200 days -> NOT in Coming Due card)
    OwnerContract.objects.create(
        pos_owner_id=505,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Gotham Yellow Partners",
        counterparty_email="info@gotham.example",
        effective_date=today - timedelta(days=30),
        expiration_date=today + timedelta(days=260),
        auto_renew=True,
        notice_days=60,
        updated_by=ops_user,
    )
    # 508: Exempt active owner
    OwnerContractExemption.objects.create(
        pos_owner_id=508,
        exempted_by=ops_user,
    )

    assert client.login(username=ops_user.username, password="testpassword123!")
    resp = client.get("/ops/")
    assert resp.status_code == 200
    body = html.unescape(resp.content.decode())

    scorecard = resp.context["scorecard"]
    # 7 active-medallion owners - 1 exempt (508) = 6 non-exempt; 3 of them have EXECUTED contracts (502, 503, 505)
    assert scorecard["coverage_covered"] == 3
    assert scorecard["coverage_total"] == 6
    # Missing: 6 non-exempt - 4 covered (501 EXPIRED + 502,503,505 EXECUTED) = 2 (504, 510; 509 has 0 active meds)
    assert scorecard["missing_contracts_count"] == 2
    assert scorecard["expired_or_past_cutoff_count"] == 1
    assert scorecard["coming_due_60d_count"] == 2
    assert scorecard["exempt_active_owners_count"] == 1

    # Left Card: EXPIRED (501) first, then Auto-Renewing (503) & Due in 10d (502); 505 excluded
    attention = resp.context["attention_contracts_top"]
    assert len(attention) == 3
    assert attention[0]["contract"].pos_owner_id == 501
    assert attention[0]["badge_label"] == "Expired"
    attention_ids = {r["contract"].pos_owner_id for r in attention}
    assert attention_ids == {501, 502, 503}
    assert "Auto-Renewing" in body
    assert "Due in 10d" in body
    assert "Gotham Yellow Partners" not in body

    # Right Card: 504 (2 active meds) must rank ahead of 510 (1 active med); 509 (0 active meds) excluded
    missing = resp.context["missing_owners_top"]
    assert len(missing) == 2
    assert [row["owner"].owner_id for row in missing] == [504, 510]
    assert missing[0]["active_medallion_count"] == 2
    assert "Add Contract" in body
    assert "Exempt" in body
    assert "Owner #" not in body
    assert "#504" not in body

    # Read-only role cannot see Add Contract / Exempt buttons on scorecard
    client.logout()
    assert client.login(username=cs_user.username, password="testpassword123!")
    cs_resp = client.get("/ops/")
    assert cs_resp.status_code == 200
    cs_body = html.unescape(cs_resp.content.decode())
    assert "Add Contract" not in cs_body
    assert "Read-Only" in cs_body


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
