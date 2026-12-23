from datetime import date, datetime, timedelta
from decimal import Decimal
import io

from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook
import pytest

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.garage_check_in.importers import (
    import_garage_check_in_workbook,
    recover_excel_medallion,
)
from apps.garage_check_in.models import (
    GarageCheckInRecord,
    GarageCheckInSettings,
    GarageMechanic,
)
from apps.garage_check_in.services import lookup_medallion_for_garage


def _make_user(
    username: str,
    role: str,
    *,
    modules: dict[str, str] | list[str] | None = None,
    is_superuser: bool = False,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    if isinstance(modules, dict):
        for key, level in modules.items():
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": level},
            )
    elif isinstance(modules, list):
        default_level = (
            StaffModuleAccess.AccessLevel.EDIT
            if role in ("Admin", "Operations")
            else StaffModuleAccess.AccessLevel.READ_ONLY
        )
        for key in modules:
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": default_level},
            )
    return user


def _seed_garage_mirror(pg_conn) -> None:
    today = eastern_today()
    past_tlc = datetime(today.year, today.month, today.day, 8, 30, tzinfo=EASTERN_TZ) - timedelta(days=5)
    future_tlc = datetime(today.year, today.month, today.day, 9, 0, tzinfo=EASTERN_TZ) + timedelta(days=60)
    past_date = today - timedelta(days=10)
    future_date = today + timedelta(days=90)

    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 99100 AND 99109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 99100 AND 99109;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license IN ('GAR99101', 'GAR99102', 'GAR99103');")
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license IN ('GAR99101', 'GAR99102', 'GAR99103');")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, model, status_id, status,
                owner_id, owner_name, company_name, tlc_inspection, mile_run, state_inspection,
                tlc_inspection_date, mile_run_date, state_inspection_date, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 0, 'ACTIVE', 1, 'TEST OWNER LLC', 'QML', %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 7P60: Expired TLC, Expired Mile Run, Expired State, WKLY
                (
                    99101, "7P60", "Y200646C", "VIN7P60", "2016", "NV200",
                    past_tlc, past_date, past_date, past_tlc.date(), past_date, past_date,
                ),
                # 9Y71: Valid dates, High Installments ($4,323) & High Balance ($1,500 owed), DOV
                (
                    99102, "9Y71", "9Y71C", "VIN9Y71", "2016", "NV200",
                    future_tlc, future_date, future_date, future_tlc.date(), future_date, future_date,
                ),
                # 1A33: Clean vehicle, low installments ($400), low balance ($200 owed), DOV
                (
                    99103, "1A33", "Y204092C", "VIN1A33", "2026", "SIENNA",
                    future_tlc, future_date, future_date, future_tlc.date(), future_date, future_date,
                ),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, cell_phone, hack_license,
                status_id, medallion_no, lease_type_txt, balance, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, 0, %s, %s, %s, NOW());
            """,
            [
                (99101, "Alex", "Weekly", "917-667-5075", "GAR99101", "7P60", "WKLY", Decimal("0.00")),
                (99102, "Bob", "Owed", "917-724-9171", "GAR99102", "9Y71", "DOV", Decimal("-1500.00")),
                (99103, "Carl", "Clean", "917-345-5674", "GAR99103", "1A33", "DOV", Decimal("-200.00")),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_live_metrics (
                hack_license, medallion_no, cc_unsettled_7d, installments_remaining, synced_at
            )
            VALUES (%s, %s, %s, %s, NOW());
            """,
            [
                ("GAR99101", "7P60", Decimal("0.00"), Decimal("0.00")),
                ("GAR99102", "9Y71", Decimal("0.00"), Decimal("4323.00")),
                ("GAR99103", "1A33", Decimal("0.00"), Decimal("400.00")),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_balances (
                balance_date, medallion_no, driver_name, hack_license, balance, lease_type, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (today, "9Y71", "Bob Owed", "GAR99102", Decimal("-1500.00"), "DOV"),
                (today, "1A33", "Carl Clean", "GAR99103", Decimal("-200.00"), "DOV"),
            ],
        )
    pg_conn.commit()


def _cleanup_garage_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 99100 AND 99109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 99100 AND 99109;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license IN ('GAR99101', 'GAR99102', 'GAR99103');")
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license IN ('GAR99101', 'GAR99102', 'GAR99103');")
    pg_conn.commit()


@pytest.mark.django_db
def test_office_check_in_rename_and_seeded_garage_defaults(client):
    cfg = GarageCheckInSettings.get_solo()
    assert cfg.high_installments_threshold == Decimal("1200.00")
    assert cfg.high_balance_threshold == Decimal("1200.00")
    assert cfg.flag_expired_state_inspection is True

    seeded_names = set(GarageMechanic.objects.values_list("name", flat=True))
    assert {"Abdoul", "Carlos", "Dan", "Duban", "Hugo", "Jose", "Marcelo", "Patricio", "Timmy"} <= seeded_names

    ops_user = _make_user("ops_office_ci", "Operations", modules=["check_ins", "garage_check_in"])
    client.force_login(ops_user)
    ci_html = client.get(reverse("check_ins:dashboard")).content.decode("utf-8")
    assert "Office Check-In" in ci_html
    assert "Garage Check-In" in ci_html


@pytest.mark.django_db
def test_live_medallion_lookup_flags_and_editable_thresholds(client, seeded_pos_mirror):
    _seed_garage_mirror(seeded_pos_mirror)
    try:
        ops_user = _make_user("ops_garage_lookup", "Operations", modules=["garage_check_in"])
        admin = _make_user("admin_garage_thresh", "Admin", modules=["garage_check_in"])

        # 1. 7P60 -> Expired TLC, Expired Mile Run, Expired State, WKLY
        res_7p60 = lookup_medallion_for_garage("7p60")
        assert res_7p60["found"] is True
        assert res_7p60["medallion_no"] == "7P60"
        assert res_7p60["is_wkly"] is True
        assert res_7p60["flag_expired_tlc"] is True
        assert res_7p60["flag_expired_mile_run"] is True
        assert res_7p60["flag_expired_state"] is True
        assert res_7p60["flag_high_installments"] is False
        assert res_7p60["flag_high_balance"] is False

        # 2. 9Y71 -> High Installments ($4,323 >= $1,200) & High Balance ($1,500 >= $1,200)
        res_9y71 = lookup_medallion_for_garage("9Y71")
        assert res_9y71["flag_high_installments"] is True
        assert res_9y71["flag_high_balance"] is True
        assert res_9y71["flag_expired_tlc"] is False

        # 3. 1A33 -> Clean at default $1,200 thresholds
        res_1a33 = lookup_medallion_for_garage("1A33")
        assert res_1a33["has_red_alerts"] is False

        # 4. Admin updates installments threshold to $300, balance threshold to $150, and WKLY history hours to 3.5
        client.force_login(admin)
        resp = client.post(
            reverse("garage_check_in_settings:settings"),
            {
                "high_installments_threshold": "300.00",
                "high_balance_threshold": "150.00",
                "wkly_history_duration_hours": "3.50",
                "flag_expired_state_inspection": "on",
            },
        )
        assert resp.status_code == 302
        cfg = GarageCheckInSettings.get_solo()
        assert cfg.high_installments_threshold == Decimal("300.00")
        assert cfg.high_balance_threshold == Decimal("150.00")
        assert cfg.wkly_history_duration_hours == Decimal("3.50")

        res_1a33_after = lookup_medallion_for_garage("1A33")
        assert res_1a33_after["flag_high_installments"] is True
        assert res_1a33_after["flag_high_balance"] is True

        # 5. HTMX lookup endpoint renders red alert banner (and NO WKLY red card/badge highlight)
        client.force_login(ops_user)
        htmx_resp = client.get(reverse("garage_check_in:lookup_medallion") + "?medallion_no=7P60")
        assert htmx_resp.status_code == 200
        htmx_html = htmx_resp.content.decode("utf-8")
        assert "EXPIRED TLC INSPECTION" in htmx_html
        assert "EXPIRED MILE RUN" in htmx_html
        assert "EXPIRED NY STATE INSPECTION" in htmx_html
        assert "WKLY" in htmx_html
        assert "bg-red-50/40" not in htmx_html
    finally:
        _cleanup_garage_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_garage_checkin_lifecycle_history_csv_and_admin_delete(client, seeded_pos_mirror):
    _seed_garage_mirror(seeded_pos_mirror)
    try:
        ops_user = _make_user(
            "ops_garage_flow",
            "Operations",
            modules=["garage_check_in", "check_ins"],
        )
        admin = _make_user("admin_garage_flow", "Admin", modules=["garage_check_in"])
        hugo = GarageMechanic.objects.get(name="Hugo")

        client.force_login(ops_user)
        # Create WKLY flagged check-in
        create_resp = client.post(
            reverse("garage_check_in:new"),
            {
                "medallion_no": "7P60",
                "reason": GarageCheckInRecord.Reason.BODY_WORK,
                "is_accident": "yes",
                "issue_description": "Front bumper damaged",
                "mechanic": "",
            },
        )
        assert create_resp.status_code == 302
        rec = GarageCheckInRecord.objects.get(medallion_no="7P60")
        assert rec.lease_type_snapshot == "WKLY"
        assert rec.is_accident is True
        assert rec.flag_expired_tlc is True
        assert rec.flag_expired_mile_run is True
        assert rec.flag_expired_state is True
        assert rec.checked_out is False

        # Live table shows compliance flags but NO WKLY row pink/red highlight
        live_html = client.get(reverse("garage_check_in:dashboard") + "?tab=live").content.decode("utf-8")
        assert "7P60" in live_html
        assert "EXPIRED TLC" in live_html
        assert "bg-red-50/75" not in live_html
        assert "Pink rows = WKLY" not in live_html

        # Assign mechanic via HTMX
        assign_resp = client.post(
            reverse("garage_check_in:assign_mechanic", args=[rec.pk]),
            {"mechanic": str(hugo.pk)},
            HTTP_HX_REQUEST="true",
        )
        assert assign_resp.status_code == 200
        rec.refresh_from_db()
        assert rec.mechanic == hugo

        # Check out via HTMX
        co_resp = client.post(
            reverse("garage_check_in:checkout", args=[rec.pk]),
            {},
            HTTP_HX_REQUEST="true",
        )
        assert co_resp.status_code == 200
        rec.refresh_from_db()
        assert rec.checked_out is True
        assert rec.checked_out_at is not None

        # History filter & CSV export
        hist_resp = client.get(
            reverse("garage_check_in:dashboard") + "?tab=history&flagged_only=1&lease_type=WKLY"
        )
        assert hist_resp.status_code == 200
        assert "7P60" in hist_resp.content.decode("utf-8")

        csv_resp = client.get(reverse("garage_check_in:export") + "?scope=history")
        assert csv_resp.status_code == 200
        assert "7P60" in csv_resp.content.decode("utf-8")

        # Non-admin cannot delete history record
        assert client.post(reverse("garage_check_in:delete_record", args=[rec.pk])).status_code == 403

        # Admin can delete completed record
        client.force_login(admin)
        del_resp = client.post(reverse("garage_check_in:delete_record", args=[rec.pk]))
        assert del_resp.status_code == 302
        assert not GarageCheckInRecord.objects.filter(pk=rec.pk).exists()

        # History WKLY duration flag (> editable threshold, default 2h):
        # - short_wkly (90m): NOT flagged
        # - long_wkly (3h): FLAGGED at default 2h threshold, included in flagged_only & CSV
        now = timezone.now()
        short_wkly = GarageCheckInRecord.objects.create(
            medallion_no="2W01",
            lease_type_snapshot="WKLY",
            checked_in_at=now - timedelta(minutes=90),
            checked_out=True,
            checked_out_at=now,
        )
        long_wkly = GarageCheckInRecord.objects.create(
            medallion_no="2W02",
            lease_type_snapshot="WKLY",
            checked_in_at=now - timedelta(hours=3),
            checked_out=True,
            checked_out_at=now,
        )
        long_dov = GarageCheckInRecord.objects.create(
            medallion_no="2D01",
            lease_type_snapshot="DOV",
            checked_in_at=now - timedelta(hours=5),
            checked_out=True,
            checked_out_at=now,
        )
        assert short_wkly.is_wkly_over_duration(Decimal("2.00")) is False
        assert long_wkly.is_wkly_over_duration(Decimal("2.00")) is True
        assert long_dov.is_wkly_over_duration(Decimal("2.00")) is False

        flagged_hist = client.get(
            reverse("garage_check_in:dashboard") + "?tab=history&flagged_only=1"
        ).content.decode("utf-8")
        assert "2W02" in flagged_hist
        assert "WKLY &gt; 2h" in flagged_hist
        assert "2W01" not in flagged_hist
        assert "2D01" not in flagged_hist

        csv_hist = client.get(reverse("garage_check_in:export") + "?scope=history").content.decode("utf-8")
        assert "WKLY > 2h" in csv_hist

        # Raise threshold to 4h -> 3h WKLY is no longer flagged
        cfg = GarageCheckInSettings.get_solo()
        cfg.wkly_history_duration_hours = Decimal("4.00")
        cfg.save()
        flagged_hist_4h = client.get(
            reverse("garage_check_in:dashboard") + "?tab=history&flagged_only=1"
        ).content.decode("utf-8")
        assert "2W02" not in flagged_hist_4h
    finally:
        _cleanup_garage_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_locked_garage_only_user_fullscreen_and_rbac_isolation(client):
    garage_laptop = _make_user(
        "garage_laptop_1",
        "Operations",
        modules={"garage_check_in": StaffModuleAccess.AccessLevel.EDIT},
    )
    client.force_login(garage_laptop)

    # /ops/ redirects directly to /ops/garage-check-in/
    root_resp = client.get("/ops/")
    assert root_resp.status_code == 302
    assert root_resp["Location"] == "/ops/garage-check-in/"

    # Garage dashboard renders locked full-screen kiosk layout (no sidebar, no Exit Full Screen)
    dash_resp = client.get(reverse("garage_check_in:dashboard"))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode("utf-8")
    assert "Dedicated Garage Terminal (Locked Mode)" in dash_html
    assert 'id="app-sidebar"' not in dash_html
    assert "Exit Full Screen" not in dash_html

    # Cannot exit kiosk mode via ?kiosk=0
    still_kiosk = client.get(reverse("garage_check_in:dashboard") + "?kiosk=0").content.decode("utf-8")
    assert "Dedicated Garage Terminal (Locked Mode)" in still_kiosk
    assert 'id="app-sidebar"' not in still_kiosk

    # Blocked from every other route
    for blocked_path in (
        reverse("check_ins:dashboard"),
        reverse("contracts_dashboard"),
        reverse("settings_hub"),
        reverse("garage_check_in_settings:settings"),
        reverse("account_password_change"),
        reverse("missing_contacts_dashboard"),
    ):
        assert client.get(blocked_path).status_code == 403

    # READ_ONLY garage user gets 403 on mutations
    ro_garage = _make_user(
        "garage_ro_1",
        "Read-Only",
        modules={"garage_check_in": StaffModuleAccess.AccessLevel.READ_ONLY},
    )
    client.force_login(ro_garage)
    assert client.get(reverse("garage_check_in:dashboard")).status_code == 200
    assert client.get(reverse("garage_check_in:new")).status_code == 403
    assert client.post(reverse("garage_check_in:new"), {"medallion_no": "7P60"}).status_code == 403

    # Multi-module user CAN toggle kiosk on and exit
    multi_ops = _make_user(
        "ops_multi_kiosk",
        "Operations",
        modules=["garage_check_in", "check_ins"],
    )
    client.force_login(multi_ops)
    kiosk_on = client.get(reverse("garage_check_in:dashboard") + "?kiosk=1").content.decode("utf-8")
    assert "Exit Full Screen" in kiosk_on
    assert 'id="app-sidebar"' not in kiosk_on
    kiosk_off = client.get(reverse("garage_check_in:dashboard") + "?kiosk=0").content.decode("utf-8")
    assert 'id="app-sidebar"' in kiosk_off


@pytest.mark.django_db
def test_garage_workbook_importer_scientific_notation_and_1899_repair(client):
    assert recover_excel_medallion("6.00E+64") == "6E64"
    assert recover_excel_medallion(6e64) == "6E64"
    assert recover_excel_medallion("7p60") == "7P60"

    wb = Workbook()
    ws = wb.active
    ws.title = "Garage Check IN"
    ws.append(
        [
            "Repair ID", "Date", "Medallion", "Installments", "Reason for visit?",
            "What's the issue?", "Mechanic Assigned", "Lease Type", "TLC Inspection",
            "Mile Run", "State Inspection", "Year", "Model", "Agent", "Check Out",
            "Check Out Time", "Duration", "Hours", "Cell Phone", "Date", "Accident?",
        ]
    )
    # Row 1: Scientific notation medallion + typo mechanic + broken 1899 checkout
    ws.append(
        [
            "3cc649d6", datetime(2026, 12, 17, 10, 30), "6.00E+64", 1500, "BODY WORK",
            "Broken door", "timy", "WKLY", datetime(2026, 12, 10, 6, 30),
            date(2026, 12, 1), date(2027, 3, 31), 2019, "RAV 4", "QML", True,
            datetime(1899, 12, 30, 0, 0), "0:00:00", 0, "3475153064", date(2026, 12, 17), True,
        ]
    )
    # Row 2: Open repair row
    ws.append(
        [
            "08f5e652", datetime(2026, 12, 18, 9, 14), "7P60", 0, "REPAIR",
            "Alternator", "Hugo", "DOV", datetime(2027, 12, 23, 5, 30),
            date(2027, 9, 9), date(2027, 4, 30), 2016, "NV200", "QML", False,
            None, "0:17:57", 0, "9176675075", date(2026, 12, 18), None,
        ]
    )

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    # Dry run creates nothing
    dry = import_garage_check_in_workbook(io.BytesIO(xlsx_bytes), dry_run=True)
    assert dry["total_rows"] == 2
    assert dry["created"] == 2
    assert GarageCheckInRecord.objects.count() == 0

    # Non-superuser Admin cannot call web importer (403)
    admin = _make_user("non_su_admin_garage", "Admin", modules=["garage_check_in"])
    client.force_login(admin)
    assert client.post(reverse("garage_check_in_settings:import_workbook"), {}).status_code == 403

    # Superuser previews and commits via web view
    su = _make_user("su_garage", "Admin", is_superuser=True)
    client.force_login(su)
    upload = SimpleUploadedFile(
        "garage.xlsx",
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    preview_resp = client.post(
        reverse("garage_check_in_settings:import_workbook"),
        {"workbook": upload, "mode": "dry_run"},
    )
    assert preview_resp.status_code == 302
    settings_html = client.get(reverse("garage_check_in_settings:settings")).content.decode("utf-8")
    assert "Dry-Run Preview" in settings_html

    # Commit via direct service & verify idempotency
    res1 = import_garage_check_in_workbook(io.BytesIO(xlsx_bytes), dry_run=False, actor=su)
    assert res1["created"] == 2
    assert res1["updated"] == 0

    res2 = import_garage_check_in_workbook(io.BytesIO(xlsx_bytes), dry_run=False, actor=su)
    assert res2["created"] == 0
    assert res2["updated"] == 2

    rec_6e64 = GarageCheckInRecord.objects.get(external_repair_id="3cc649d6")
    assert rec_6e64.medallion_no == "6E64"
    assert rec_6e64.mechanic.name == "Timmy"
    assert rec_6e64.checked_out is True
    assert rec_6e64.checked_out_at == rec_6e64.checked_in_at
    assert rec_6e64.duration_minutes == 0
    assert rec_6e64.flag_expired_tlc is True
    assert rec_6e64.flag_expired_mile_run is True
    assert rec_6e64.flag_high_installments is True
    assert rec_6e64.is_accident is True

    assert AuditLog.objects.filter(
        module="garage_check_in", action="GARAGE_WORKBOOK_IMPORTED", actor=su
    ).exists()
