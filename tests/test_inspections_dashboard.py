from datetime import datetime, timedelta

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core.models import DashboardSettings, StaffModuleAccess, User
from apps.core.services import (
    build_missing_driver_contacts_report,
    get_fleet_inspection_compliance,
)
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.crm.models import CrmContact


def _make_user(
    username: str,
    role: str,
    *,
    modules: list[str] | None = None,
    access_level: str = StaffModuleAccess.AccessLevel.EDIT,
) -> User:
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
            defaults={"access_level": access_level},
        )
    return user


def _seed_inspection_medallions(pg_conn) -> None:
    today = eastern_today()
    tlc_overdue_dt = datetime(
        (today - timedelta(days=5)).year,
        (today - timedelta(days=5)).month,
        (today - timedelta(days=5)).day,
        9,
        30,
        0,
        tzinfo=EASTERN_TZ,
    )
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('9I01', '9I02', '9I03');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9951 AND 9955;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9951 AND 9955;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                status_id, status, owner_id, owner_name,
                tlc_inspection, tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 9I01: TLC overdue (-5d at 9:30 AM ET), Mile Run due soon (+10d), State OK (+60d)
                (
                    9951, "9I01", "Y951C", "VIN9951", "2024", "TOYOTA", "SIENNA",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    tlc_overdue_dt, today - timedelta(days=5), today + timedelta(days=10), today + timedelta(days=60),
                ),
                # 9I02: TLC OK (+40d), Mile Run overdue (-2d), State overdue (-10d)
                (
                    9952, "9I02", "Y952C", "VIN9952", "2023", "TOYOTA", "CAMRY",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    None, today + timedelta(days=40), today - timedelta(days=2), today - timedelta(days=10),
                ),
                # 9I03: All dates missing
                (
                    9953, "9I03", "Y953C", "VIN9953", "2023", "TOYOTA", "RAV4",
                    0, "ACTIVE", 501, "Fleet Test Owner",
                    None, None, None, None,
                ),
                # 9I04: INACTIVE — must never appear
                (
                    9954, "9I04", "Y954C", "VIN9954", "2021", "TOYOTA", "CAMRY",
                    2, "INACTIVE", 501, "Fleet Test Owner",
                    None, today - timedelta(days=30), today - timedelta(days=30), today - timedelta(days=30),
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
                (9955, "Elena", "Vega", "8951005", datetime(2024, 1, 1), "(646) 555-9955", "elena@test.com", 1, "9I01"),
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
                ("9I01", "8951005", "Elena Vega", 1),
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

        # 2. User with `inspections` module sees sidebar item AND ONE consolidated Inspections & Mile Runs card on /ops/
        ops = _make_user("insp_ops_user", "Operations", modules=["inspections", "driver_requests", "sms"])
        client.force_login(ops)
        ops_resp = client.get(reverse("ops_dashboard"))
        assert ops_resp.status_code == 200
        cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        assert "inspections_tlc" not in cards
        assert "inspections_mile_run" not in cards
        assert "inspections_state" not in cards
        combined = cards["inspections_combined"]
        assert combined["title"] == "Inspections & Mile Runs"
        assert combined["severity"] == "red"
        assert combined["count"] == 3
        assert "3 overdue items across 2 cabs" in combined["subtext"]
        sub_urls = [s["url"] for s in combined["sub_links"]]
        assert reverse("inspections:dashboard") + "?type=tlc&status=overdue" in sub_urls
        assert reverse("inspections:dashboard") + "?type=mile_run&status=overdue" in sub_urls
        assert reverse("inspections:dashboard") + "?type=state&status=overdue" in sub_urls
        ops_html = ops_resp.content.decode("utf-8")
        assert 'data-nav-module="inspections"' in ops_html
        assert "Inspections &amp; Mile Runs" in ops_html
        assert "?type=tlc&amp;status=overdue" in ops_html
        assert "?type=mile_run&amp;status=overdue" in ops_html
        assert "?type=state&amp;status=overdue" in ops_html

        # 3. RBAC isolation: Finance-only user AND Ops user WITHOUT `inspections` get 403 on inspections,
        # while Ops user with other ops modules STILL retains Missing Contacts access.
        fin_only = _make_user("insp_fin_only", "Read-Only", modules=["tif"])
        client.force_login(fin_only)
        assert client.get(reverse("inspections:dashboard")).status_code == 403
        assert client.get(reverse("inspections:export_csv")).status_code == 403
        assert client.get(reverse("missing_contacts_dashboard")).status_code == 403
        fin_cards = {c["key"]: c for c in client.get(reverse("ops_dashboard")).context["attention_cards"]}
        assert "inspections_combined" not in fin_cards
        assert "missing_driver_contacts" not in fin_cards

        ops_no_insp = _make_user("insp_no_mod", "Operations", modules=["driver_requests", "sms"])
        client.force_login(ops_no_insp)
        assert client.get(reverse("inspections:dashboard")).status_code == 403
        assert client.get(reverse("inspections:export_csv")).status_code == 403
        assert client.get(reverse("missing_contacts_dashboard")).status_code == 200
        no_insp_resp = client.get(reverse("ops_dashboard"))
        assert "inspections_combined" not in {c["key"]: c for c in no_insp_resp.context["attention_cards"]}
        assert 'data-nav-module="inspections"' not in no_insp_resp.content.decode("utf-8")

        ro_insp = _make_user(
            "insp_ro_only",
            "Read-Only",
            modules=["inspections"],
            access_level=StaffModuleAccess.AccessLevel.READ_ONLY,
        )
        client.force_login(ro_insp)
        ro_resp = client.get(reverse("inspections:dashboard"))
        assert ro_resp.status_code == 200
        assert "Send SMS" not in ro_resp.content.decode("utf-8")

        # 4. Operational drill-down filtering, window pills, secondary drivers, TLC time, CSV export & SMS/Email handoff
        client.force_login(ops)
        tlc_overdue = client.get(reverse("inspections:dashboard"), {"type": "tlc", "status": "overdue"})
        assert tlc_overdue.status_code == 200
        tlc_html = tlc_overdue.content.decode("utf-8")
        assert "9I01" in tlc_html
        assert "Carlos Mendez" in tlc_html
        assert "Elena Vega" in tlc_html
        assert "9:30 AM ET" in tlc_html
        assert "9I02" not in tlc_html
        assert "/ops/sms/?tab=batch&amp;due_filter=TLC_OVERDUE" in tlc_html
        assert "/ops/sms/?tab=email&amp;due_filter=TLC_OVERDUE" in tlc_html
        assert "/ops/sms/?tab=automations" in tlc_html

        due_soon = client.get(reverse("inspections:dashboard"), {"type": "mile_run", "status": "due_soon"})
        assert "9I01" in due_soon.content.decode("utf-8")

        win_7d = client.get(reverse("inspections:dashboard"), {"type": "all", "status": "7d"})
        assert "9I01" not in win_7d.content.decode("utf-8")
        win_14d = client.get(reverse("inspections:dashboard"), {"type": "mile_run", "status": "14d"})
        win_14d_html = win_14d.content.decode("utf-8")
        assert "9I01" in win_14d_html
        assert "/ops/sms/?tab=batch&amp;due_filter=MILE_14D" in win_14d_html

        sec_search = client.get(reverse("inspections:dashboard"), {"type": "all", "status": "all", "q": "Elena"})
        sec_html = sec_search.content.decode("utf-8")
        assert "9I01" in sec_html
        assert "/ops/sms/?tab=batch&amp;medallions=9I01" in sec_html

        missing = client.get(reverse("inspections:dashboard"), {"type": "all", "status": "missing"})
        assert "9I03" in missing.content.decode("utf-8")

        sorted_desc = client.get(
            reverse("inspections:dashboard"),
            {"type": "all", "status": "all", "sort": "medallion", "dir": "desc"},
        )
        assert sorted_desc.status_code == 200

        csv_resp = client.get(reverse("inspections:export_csv"), {"type": "tlc", "status": "overdue"})
        assert csv_resp.status_code == 200
        csv_body = csv_resp.content.decode("utf-8")
        assert "9I01" in csv_body and "9I02" not in csv_body
        assert "9:30 AM ET" in csv_body
        assert "Elena Vega" in csv_body

        # 5. Editing DashboardSettings warn days immediately updates Due Soon counts
        admin = _make_user("insp_admin_user", "Admin", modules=["inspections", "driver_requests", "sms"])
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
        updated_due = client.get(reverse("inspections:dashboard"), {"type": "mile_run", "status": "due_soon"})
        assert "9I01" not in updated_due.content.decode("utf-8")
    finally:
        _cleanup_inspection_medallions(sync_writer_conn)


@pytest.mark.django_db
def test_missing_driver_contacts_report_dashboard_card_filters_sorting_csv_and_rbac(
    sync_writer_conn, client
):
    today = eastern_today()
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('9M01', '9M02', '9M03', '9M04', '9M05');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9961 AND 9966;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9961 AND 9966;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name,
                tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9961, "9M01", 0, "ACTIVE", 501, "Contact Test Owner", today + timedelta(days=60), today + timedelta(days=60), today + timedelta(days=60)),
                (9962, "9M02", 0, "ACTIVE", 501, "Contact Test Owner", today + timedelta(days=60), today + timedelta(days=60), today + timedelta(days=60)),
                (9963, "9M03", 0, "ACTIVE", 501, "Contact Test Owner", today + timedelta(days=60), today + timedelta(days=60), today + timedelta(days=60)),
                (9964, "9M04", 0, "ACTIVE", 501, "Contact Test Owner", today + timedelta(days=60), today + timedelta(days=60), today + timedelta(days=60)),
                (9965, "9M05", 2, "INACTIVE", 501, "Contact Test Owner", today + timedelta(days=60), today + timedelta(days=60), today + timedelta(days=60)),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                cell_phone, email, lease_type_txt, status_id, medallion_no, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 8961001: Multi-medallion active driver missing email only
                (9961, "Marco", "Reyes", "8961001", datetime(2023, 1, 1), "(718) 555-1234", "bad-email", "DOV", 0, "9M01"),
                # 8961002: Missing phone ("N/A") and email (blank) -> CRM has fallback!
                (9962, "=Formula", "Khan", "8961002", datetime(2023, 1, 1), "N/A", "", "WKLY", 0, "9M03"),
                # 8961003: Valid phone and email -> must NOT be flagged
                (9963, "Clean", "Driver", "8961003", datetime(2023, 1, 1), "212-555-8888", "clean@qmltest.com", "MOD", 0, "9M04"),
                # 8961004: Inactive medallion 9M05 -> must NOT be flagged
                (9964, "Inactive", "Cab", "8961004", datetime(2023, 1, 1), "", "", "DOV", 0, "9M05"),
            ],
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, status_id, synced_at
            ) VALUES (%s, %s, %s, %s, NOW());
            """,
            [
                ("9M01", "8961001", "Marco Reyes", 0),
                ("9M02", "8961001", "Marco Reyes", 0),
                ("9M03", "8961002", "=Formula Khan", 0),
                ("9M04", "8961003", "Clean Driver", 0),
                ("9M05", "8961004", "Inactive Cab", 0),
            ],
        )
    sync_writer_conn.commit()

    try:
        # CRM has valid phone/email for 8961002 -> still flagged because Bekman's lacks it, with In CRM badge
        CrmContact.objects.update_or_create(
            hack_license="8961002",
            defaults={"phone": "9175554321", "email": "khan.crm@qmltest.com"},
        )

        # Query count guard: <= 4 SQL queries
        with CaptureQueriesContext(connection) as ctx:
            report = build_missing_driver_contacts_report(bypass_cache=True)
        assert len(ctx) <= 4

        assert report["active_drivers_checked"] == 3
        assert report["total_flagged_drivers"] == 2
        assert report["missing_phone_count"] == 1
        assert report["missing_email_count"] == 2
        assert report["missing_both_count"] == 1

        by_hack = {r["hack_license"]: r for r in report["rows"]}
        assert "8961003" not in by_hack
        assert "8961004" not in by_hack
        assert by_hack["8961001"]["medallions"] == ["9M01", "9M02"]
        assert by_hack["8961001"]["missing_phone"] is False
        assert by_hack["8961001"]["missing_email"] is True
        assert by_hack["8961002"]["missing_both"] is True
        assert by_hack["8961002"]["crm_phone_fallback"] == "+19175554321"
        assert by_hack["8961002"]["crm_email_fallback"] == "khan.crm@qmltest.com"

        # /ops/ card & drill-down RBAC
        ops = _make_user("mc_ops", "Operations", modules=["driver_requests"])
        fin = _make_user("mc_fin", "Read-Only", modules=["tif"])

        client.force_login(fin)
        assert client.get(reverse("missing_contacts_dashboard")).status_code == 403
        assert client.get(reverse("missing_contacts_export_csv")).status_code == 403

        client.force_login(ops)
        ops_resp = client.get(reverse("ops_dashboard"))
        cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        mc_card = cards["missing_driver_contacts"]
        assert mc_card["title"] == "Missing Driver Contact Info"
        assert mc_card["count"] == 2
        assert mc_card["severity"] == "red"
        pill_urls = [p["url"] for p in mc_card["pills"]]
        assert reverse("missing_contacts_dashboard") + "?filter=phone" in pill_urls
        assert reverse("missing_contacts_dashboard") + "?filter=email" in pill_urls
        assert reverse("missing_contacts_dashboard") + "?filter=both" in pill_urls

        # Filter phone -> shows 8961002 (and CRM fallback), excludes 8961001
        phone_html = client.get(reverse("missing_contacts_dashboard"), {"filter": "phone"}).content.decode("utf-8")
        assert "8961002" in phone_html
        assert "In CRM:" in phone_html
        assert "+19175554321" in phone_html
        assert "8961001" not in phone_html

        # Sort & search
        sorted_resp = client.get(
            reverse("missing_contacts_dashboard"),
            {"filter": "all", "q": "9M02", "sort": "driver", "dir": "desc"},
        )
        assert sorted_resp.status_code == 200
        sorted_html = sorted_resp.content.decode("utf-8")
        assert "8961001" in sorted_html

        # Regression guard: sort_th already renders <th>; never emit nested <th><th>
        thead_section = sorted_html.split("<thead", 1)[1].split("</thead>", 1)[0]
        assert thead_section.count("<th") == 6
        assert thead_section.count("</th>") == 6
        assert "<th" not in thead_section.split("<th", 1)[1].split("</th>", 1)[0]

        # CSV export sanitizes leading formula character (=Formula Khan -> '=Formula Khan)
        csv_resp = client.get(reverse("missing_contacts_export_csv"), {"filter": "both"})
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode("utf-8")
        assert "'=Formula Khan" in csv_text
        assert "8961001" not in csv_text
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('9M01', '9M02', '9M03', '9M04', '9M05');")
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9961 AND 9966;")
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9961 AND 9966;")
        sync_writer_conn.commit()
