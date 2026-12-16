from datetime import datetime, timedelta

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core.models import DashboardSettings, StaffModuleAccess, User
from apps.core.services import get_fleet_inspection_compliance
from apps.core.time_utils import eastern_today


def _make_user(username: str, role: str, *, modules: list[str] | None = None) -> User:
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
    for key in modules or []:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": StaffModuleAccess.AccessLevel.EDIT},
        )
    return user


def _seed_inspection_medallions(pg_conn) -> None:
    today = eastern_today()
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('9I01', '9I02', '9I03');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9951 AND 9955;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9951 AND 9955;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                status_id, status, owner_id, owner_name,
                tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 9I01: TLC overdue (-5d), Mile Run due soon (+10d), State OK (+60d)
                (
                    9951, "9I01", "Y951C", "VIN9951", "2024", "TOYOTA", "SIENNA",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    today - timedelta(days=5), today + timedelta(days=10), today + timedelta(days=60),
                ),
                # 9I02: TLC OK (+40d), Mile Run overdue (-2d), State overdue (-10d)
                (
                    9952, "9I02", "Y952C", "VIN9952", "2023", "TOYOTA", "CAMRY",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    today + timedelta(days=40), today - timedelta(days=2), today - timedelta(days=10),
                ),
                # 9I03: All dates missing
                (
                    9953, "9I03", "Y953C", "VIN9953", "2023", "TOYOTA", "RAV4",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    None, None, None,
                ),
                # 9I04: INACTIVE — must never appear
                (
                    9954, "9I04", "Y954C", "VIN9954", "2021", "TOYOTA", "CAMRY",
                    2, "INACTIVE", 501, "Fleet Test Owner",
                    today - timedelta(days=30), today - timedelta(days=30), today - timedelta(days=30),
                ),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                cell_phone, email, status_id, medallion_no, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9951, "Carlos", "Mendez", "8951001", datetime(2023, 1, 1), "(212) 555-9951", "carlos@test.com", 0, "9I01"),
                (9952, "Jane", "Doe", "8951002", datetime(2023, 1, 1), "(917) 555-9952", "jane@test.com", 0, "9I02"),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, status_id, synced_at
            )
            VALUES (%s, %s, %s, %s, NOW());
            """,
            [
                ("9I01", "8951001", "Carlos Mendez", 0),
                ("9I02", "8951002", "Jane Doe", 0),
            ],
        )
    pg_conn.commit()


def _cleanup_inspection_medallions(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('9I01', '9I02', '9I03');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9951 AND 9955;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9951 AND 9955;")
    pg_conn.commit()


@pytest.mark.django_db
def test_inspections_dashboard_cards_drilldown_sorting_settings_and_rbac(sync_writer_conn, client):
    _seed_inspection_medallions(sync_writer_conn)
    try:
        # 1. Verify compliance service runs in <= 3 SQL queries (after settings fetch)
        DashboardSettings.get_cached_values()
        with CaptureQueriesContext(connection) as ctx:
            comp = get_fleet_inspection_compliance(as_of=eastern_today())
        assert len(ctx) <= 3
        by_med = {r["medallion_no"]: r for r in comp["rows"]}
        assert "9I04" not in by_med
        assert by_med["9I01"]["tlc_status"] == "OVERDUE"
        assert by_med["9I01"]["mile_run_status"] == "DUE_SOON"
        assert by_med["9I01"]["state_status"] == "OK"
        assert by_med["9I02"]["mile_run_status"] == "OVERDUE"
        assert by_med["9I02"]["state_status"] == "OVERDUE"
        assert by_med["9I03"]["tlc_status"] == "MISSING"

        # 2. Operational user sees Overdue cards on /ops/ linking to /ops/inspections/
        ops = _make_user("insp_ops_user", "Operations", modules=["driver_requests", "sms"])
        client.force_login(ops)
        ops_resp = client.get(reverse("ops_dashboard"))
        assert ops_resp.status_code == 200
        cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        assert cards["inspections_tlc"]["severity"] == "red"
        assert cards["inspections_tlc"]["url"] == reverse("inspections_dashboard") + "?type=tlc&status=overdue"
        assert cards["inspections_mile_run"]["severity"] == "red"
        assert cards["inspections_state"]["severity"] == "red"

        # 3. Non-operational Finance-only user does NOT get inspection alerts / gets 403 on /ops/inspections/
        fin_only = _make_user("insp_fin_only", "Read-Only", modules=["tif"])
        client.force_login(fin_only)
        assert client.get(reverse("inspections_dashboard")).status_code == 403
        assert client.get(reverse("inspections_export_csv")).status_code == 403
        fin_cards = {c["key"]: c for c in client.get(reverse("ops_dashboard")).context["attention_cards"]}
        assert "inspections_tlc" not in fin_cards

        # 4. Operational drill-down filtering, sorting, CSV export & 1-click SMS handoff
        client.force_login(ops)
        tlc_overdue = client.get(reverse("inspections_dashboard"), {"type": "tlc", "status": "overdue"})
        assert tlc_overdue.status_code == 200
        tlc_html = tlc_overdue.content.decode("utf-8")
        assert "9I01" in tlc_html
        assert "Carlos Mendez" in tlc_html
        assert "9I02" not in tlc_html
        assert "/ops/sms/?tab=batch&amp;medallions=" in tlc_html or "/ops/sms/?tab=batch&medallions=" in tlc_html

        due_soon = client.get(reverse("inspections_dashboard"), {"type": "mile_run", "status": "due_soon"})
        assert "9I01" in due_soon.content.decode("utf-8")

        missing = client.get(reverse("inspections_dashboard"), {"type": "all", "status": "missing"})
        assert "9I03" in missing.content.decode("utf-8")

        sorted_desc = client.get(
            reverse("inspections_dashboard"),
            {"type": "all", "status": "all", "sort": "medallion", "dir": "desc"},
        )
        assert sorted_desc.status_code == 200

        csv_resp = client.get(reverse("inspections_export_csv"), {"type": "state", "status": "overdue"})
        assert csv_resp.status_code == 200
        csv_body = csv_resp.content.decode("utf-8")
        assert "9I02" in csv_body and "9I01" not in csv_body

        # 5. Editing DashboardSettings warn days immediately updates Due Soon counts
        admin = _make_user("insp_admin_user", "Admin", modules=["driver_requests", "sms"])
        client.force_login(admin)
        # Currently mile_run_warn_days=14 so 9I01 (+10d) is DUE_SOON. Change warn days to 5 -> 9I01 becomes OK!
        post_cfg = client.post(
            reverse("dashboard_settings"),
            {
                "bekmans_stale_minutes": "15",
                "tlc_inspection_warn_days": "14",
                "mile_run_warn_days": "5",
                "state_inspection_warn_days": "30",
                "show_finance_scorecards": "on",
                "show_operations_scorecards": "on",
            },
        )
        assert post_cfg.status_code == 302
        updated_due = client.get(reverse("inspections_dashboard"), {"type": "mile_run", "status": "due_soon"})
        assert "9I01" not in updated_due.content.decode("utf-8")
    finally:
        _cleanup_inspection_medallions(sync_writer_conn)
