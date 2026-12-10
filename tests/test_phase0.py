import html
from decimal import Decimal

import psycopg
import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import ProgrammingError, connection, transaction
from django.utils import timezone

from apps.core.models import User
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
    assert client.login(username=staff_user.username, password="testpassword123!")

    response = client.get("/ops/")
    assert response.status_code == 200
    body = response.content.decode()
    unescaped_body = html.unescape(body)

    assert "1A32" in body
    assert "Y201432C" in body
    assert "Harbor Cab Holdings" in body
    assert "6R81" in body
    assert 'data-sync-status="fresh"' in body
    assert "Bekman's Synced:" in unescaped_body
    assert "Bekman's Medallions" in unescaped_body
    assert "Medallion Owner Contracts" in unescaped_body
    assert "POS Synced:" not in unescaped_body

    # Inactive medallions and historical duplicate 1A32 (Y199432C) must be excluded from /ops/
    assert "7G61" not in body
    assert "2L90" not in body
    assert "5P04" not in body
    assert "Y199432C" not in body
    assert response.context["active_medallions_count"] == 12
    assert response.context["total_medallions_count"] == 16

    # Verify owners synced and multi-medallion owner present
    assert PosOwner.objects.count() == 10
    assert PosOwner.objects.active().count() == 8
    harbor_owner = PosOwner.objects.get(owner_id=501)
    assert harbor_owner.tco == 3

    # Verify active drivers count uses status_id=1 and PosDriver.full_name works
    assert response.context["active_drivers_count"] == 16
    assert response.context["total_drivers_count"] == 20
    sample_driver = PosDriver.objects.get(driver_id=1001)
    assert sample_driver.full_name == "Marcus J Alvarez"

    # Verify active presets were synced and are readable via web_app
    assert PosDriverPreset.objects.filter(deleted=False).count() == 25

    # Verify search filters the medallions table (including HTMX partial response)
    filtered = client.get("/ops/?q=Harbor", HTTP_HX_REQUEST="true")
    assert filtered.status_code == 200
    filtered_body = filtered.content.decode()
    assert "1A32" in filtered_body
    assert "2B14" not in filtered_body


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
