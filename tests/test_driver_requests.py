from datetime import datetime
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.driver_requests.curb import (
    fetch_cab_drivers_from_curb,
    normalize_curb_hack,
    parse_read_cab_drivers_result,
)
from apps.driver_requests.models import (
    CurbApiSettings,
    CurbFleetReconciliation,
    CurbFleetSyncRun,
    DriverChangeItem,
    DriverChangeRequest,
)
from apps.driver_requests.services import (
    enrich_requests_with_live_bekmans,
    get_curb_reconciliation_summary,
    lookup_driver_profile,
    lookup_medallion_drivers,
    reconcile_curb_for_open_requests,
    reconcile_fleet_curb,
    reconcile_open_driver_requests,
)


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
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["driver_requests", "contracts", "driver_audit", "savings", "hack_ups", "balances", "check_ins", "sms"]
        if role == "Admin" and modules is None
        else (modules or [])
    )
    for key in keys:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": level},
        )
    return user


def _soap_response(result_text: str, status_code: int = 200) -> MagicMock:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        '<Read_CabDriversResponse xmlns="https://www.taxitronic.org/VTS_SERVICE/">'
        f"<Read_CabDriversResult>{result_text}</Read_CabDriversResult>"
        "</Read_CabDriversResponse>"
        "</soap:Body>"
        "</soap:Envelope>"
    )
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = xml
    return resp


def _configure_curb_settings(*, is_enabled: bool = True) -> CurbApiSettings:
    cfg = CurbApiSettings.get_solo()
    cfg.is_enabled = is_enabled
    cfg.endpoint_url = "https://api.taxitronic.org/VTS_SERVICE/Taxi_Service.asmx"
    cfg.user_id = "curb_user"
    cfg.merchant = "TEST_MERCHANT"
    cfg.set_password("SuperSecretCurb#99")
    cfg.save()
    return cfg


def _seed_driver_requests_mirror(pg_conn) -> None:
    """
    Seed isolated pos_mirror rows for Add / Remove Drivers testing:
    - Medallion 4D97 (active):
      - pos_drivers has 3 active rows (9601, 9602, and 9605 on vacation/time-off)
      - pos_driver_lease_cards (Bekman's Rate Card) has ONLY 2 currently driving:
          - 5261583 (Jane Existing, status_id=0 Primary, dr_lic=DMV5261583)
          - 5261584 (Mark Second, status_id=1 Secondary, dr_lic=DMV5261584)
      - 9605 (Hack 5920173 C, Sam Vacation) is active in pos_drivers on 4D97
        but ABSENT from pos_driver_lease_cards (simulating vacation/time-off).
    - Driver 9603: Active Primary on 8K10, Hack 6016706, John Switch (exists in Bekman's)
    - Driver 9604: Inactive/former, Hack 6016707, Former Driver (exists in Bekman's)
    - Hack 7779999: NOT in pos_drivers at all (New Profile)
    """
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('4D97', '8K10');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9601 AND 9609;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9601 AND 9609;")

        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name, synced_at
            )
            VALUES (9601, '4D97', 0, 'ACTIVE', 96010, 'Test Fleet LLC', NOW());
            """
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9601, "Jane", "Existing", "5261583", datetime(2022, 1, 1), 0, "4D97", "DOV"),
                (9602, "Mark", "Second", "5261584", datetime(2023, 3, 1), 1, "4D97", "WKLY"),
                (9603, "John", "Switch", "6016706", datetime(2024, 5, 1), 0, "8K10", "DOV"),
                (9604, "Former", "Driver", "6016707", datetime(2020, 2, 1), 2, "1A01", "OLD"),
                (9605, "Sam", "Vacation", "5920173 C", datetime(2023, 8, 1), 1, "4D97", "WKLY"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, dr_lic, card_dated, status_id, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                ("4D97", "5261583", "Jane Existing", "DMV5261583", datetime(2026, 12, 1), 0),
                ("4D97", "5261584", "Mark Second", "DMV5261584", datetime(2026, 12, 2), 1),
                ("8K10", "6016706", "John Switch", "DMV6016706", datetime(2026, 12, 3), 0),
            ],
        )
    pg_conn.commit()


def _cleanup_driver_requests_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('4D97', '8K10');")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9601 AND 9609;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9601 AND 9609;")
    pg_conn.commit()


# ============================================================================
# 1. Bekman's Rate Card Lookup, Request Creation & LRC Complete Removal
# ============================================================================

@pytest.mark.django_db
def test_submit_add_remove_multi_driver_and_lrc_completely_removed(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    admin = _make_user("admin_dr_lrc", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    try:
        # 1. /new/ page omits Live LRC Preview completely
        new_html = client.get(reverse("driver_requests:new")).content.decode()
        assert "LRC" not in new_html
        assert "Projected LRC" not in new_html

        # 2. Single ADD (existing Bekman's driver 6016706 onto 4D97)
        resp_add = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4d97",
                "add_hack_license": ["6016706"],
                "add_driver_name": [""],
                "remove_hack_license": [""],
                "remove_driver_name": [""],
                "add_timing": "URGENT",
                "remove_timing": "",
                "mvr_payment_status": "",
                "notes": "Urgent add",
            },
        )
        assert resp_add.status_code == 302
        req_add = DriverChangeRequest.objects.get(notes="Urgent add")
        assert req_add.medallion_no == "4D97"
        assert req_add.request_type == DriverChangeRequest.RequestType.ADD
        assert req_add.auto_net_change == 1
        assert not hasattr(req_add, "auto_lrc_count")
        assert not hasattr(req_add, "lrc_count_override")
        assert not hasattr(req_add, "bekmans_active_before")
        assert not hasattr(req_add, "effective_lrc_count")
        assert req_add.is_urgent is True
        assert req_add.mvr_payment_status == ""
        add_item = req_add.items.get()
        assert add_item.action == DriverChangeItem.Action.ADD
        assert add_item.has_bekmans_profile_snapshot is True
        assert add_item.driver_name_snapshot == "John Switch"
        assert add_item.current_medallion_snapshot == "8K10"

        # 3. Single REMOVE (defaults MVR to No Charge when omitted)
        resp_rem = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": [""],
                "add_driver_name": [""],
                "remove_hack_license": ["5261583"],
                "remove_driver_name": [""],
                "add_timing": "",
                "remove_timing": "IMMEDIATE",
                "mvr_payment_status": "",
                "notes": "Remove only",
            },
        )
        assert resp_rem.status_code == 302
        req_rem = DriverChangeRequest.objects.get(notes="Remove only")
        assert req_rem.request_type == DriverChangeRequest.RequestType.REMOVE
        assert req_rem.auto_net_change == -1
        assert req_rem.mvr_payment_status == "No Charge"

        # 4. ADD & REMOVE (2 Adds + 1 Remove -> net +1)
        resp_multi = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": ["6016706", "7779999"],
                "add_driver_name": ["", "Brand New Driver"],
                "remove_hack_license": ["5261584"],
                "remove_driver_name": [""],
                "add_timing": "NEXT_WEEK",
                "remove_timing": "NEXT_WEEK",
                "mvr_payment_status": "Charge Account",
                "notes": "Multi 2+1",
            },
        )
        assert resp_multi.status_code == 302
        req_multi = DriverChangeRequest.objects.get(notes="Multi 2+1")
        assert req_multi.request_type == DriverChangeRequest.RequestType.ADD_REMOVE
        assert req_multi.auto_net_change == 1
        assert req_multi.items.count() == 3

        # 5. Overlap validation still rejects same hack license in Add & Remove
        resp_overlap = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": ["5261583"],
                "remove_hack_license": ["5261583"],
                "add_timing": "EARLIEST",
                "remove_timing": "EARLIEST",
            },
        )
        assert resp_overlap.status_code == 400
        assert "same Hack License" in resp_overlap.content.decode()

        # 6. Verify LRC is completely absent from dashboard, edit page, and CSV export
        dash_html = client.get(reverse("driver_requests:dashboard") + "?tab=open").content.decode()
        assert "LRC" not in dash_html
        assert "Bekman's Now:" not in dash_html
        assert "Bekman's Rate Card" in dash_html
        assert "Pending Rate Card / Curb" in dash_html
        assert "Sync Curb Now" in dash_html

        edit_html = client.get(
            reverse("driver_requests:edit", kwargs={"pk": req_add.pk})
        ).content.decode()
        assert "LRC" not in edit_html
        assert "Curb Override" in edit_html
        assert "Bekman's Rate Card Override" in edit_html

        csv_text = client.get(reverse("driver_requests:export") + "?tab=open").content.decode()
        assert "LRC" not in csv_text
        assert "Bekman's Before" not in csv_text
        assert "Live Bekman's Now" not in csv_text
        assert "Bekman's Rate Card" in csv_text
        assert ",Curb," in csv_text
        assert ",INS," in csv_text
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_rate_card_lookup_and_vacation_driver_reconciliation_and_empty_guard(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    ops_user = _make_user("ops_dr_rc", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # 1. Medallion lookup reads PosDriverLeaseCard (excludes 5920173 C who is on vacation in pos_drivers!)
        med_data = lookup_medallion_drivers("4d97")
        assert med_data["found"] is True
        assert med_data["active_count"] == 2
        assert [d["hack_license"] for d in med_data["drivers"]] == ["5261583", "5261584"]
        assert med_data["drivers"][0]["dr_lic"] == "DMV5261583"
        assert med_data["drivers"][0]["role_label"] == "Primary"
        assert med_data["drivers"][1]["role_label"] == "Secondary"
        assert "owner_id" not in med_data
        for d in med_data["drivers"]:
            assert "driver_id" not in d

        med_html = client.get(
            reverse("driver_requests:lookup_medallion") + "?medallion=4D97"
        ).content.decode()
        assert "Currently Driving on Bekman's Rate Card" in med_html
        assert "Jane Existing" in med_html
        assert "DMV5261583" in med_html
        assert "Mark for Removal" in med_html
        assert "Sam Vacation" not in med_html
        assert "9601" not in med_html
        assert "96010" not in med_html

        # 2. lookup_driver_profile still queries PosDriver for profile lookup
        prof = lookup_driver_profile("6016706")
        assert prof["has_bekmans_profile"] is True
        assert prof["full_name"] == "John Switch"
        assert "driver_id" not in prof

        # 3. Vacation / time-off scenario:
        #    Sam Vacation (5920173 C) is ACTIVE in pos_drivers on 4D97,
        #    but NOT in pos_driver_lease_cards -> treated as NOT driving!
        req_rem_vac = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
        )
        DriverChangeItem.objects.create(
            request=req_rem_vac,
            action=DriverChangeItem.Action.REMOVE,
            hack_license="5920173 C",
        )

        req_add_vac = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.ADD,
            add_timing=DriverChangeRequest.AddTiming.EARLIEST,
            curb_done=True,
            charged_done=True,
            ins_done=True,
        )
        DriverChangeItem.objects.create(
            request=req_add_vac,
            action=DriverChangeItem.Action.ADD,
            hack_license="5920173",
        )

        res1 = reconcile_open_driver_requests()
        assert res1["skipped"] is False
        req_rem_vac.refresh_from_db()
        req_add_vac.refresh_from_db()

        # REMOVE reconciles Auto-Synced because 5920173 C is NOT on Rate Card (despite active PosDriver!)
        assert req_rem_vac.bekmans_done is True
        assert req_rem_vac.bekmans_status_mode == "AUTO_SYNCED"
        # ADD stays Waiting until present on Rate Card
        assert req_add_vac.bekmans_done is False
        assert req_add_vac.bekmans_status_mode == "AUTO_WAITING"
        assert req_add_vac.completed_at is None

        # 4. Now add 5920173 C to pos_driver_lease_cards on 4D97 ->
        #    req_add_vac matches via numeric base ("5920173" matches "5920173 C") AND auto-completes!
        #    req_rem_vac reverts to Waiting because 5920173 C is back on the Rate Card!
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards (
                    medallion_no, hack_license, driver_name, dr_lic, card_dated, status_id, synced_at
                )
                VALUES ('4D97', '5920173 C', 'Sam Vacation', 'DMV5920173', NOW(), 1, NOW());
                """
            )
        seeded_pos_mirror.commit()

        res2 = reconcile_open_driver_requests()
        assert res2["auto_completed"] == 1
        req_add_vac.refresh_from_db()
        req_rem_vac.refresh_from_db()

        assert req_add_vac.bekmans_done is True
        assert req_add_vac.completed_at is not None
        assert req_add_vac.is_completed is True
        assert req_rem_vac.bekmans_done is False
        assert req_rem_vac.bekmans_done_at is None

        # 5. Empty PosDriverLeaseCard guard aborts safely without marking REMOVE requests done
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards;")
        seeded_pos_mirror.commit()

        res_empty = reconcile_open_driver_requests()
        assert res_empty["skipped"] is True
        req_rem_vac.refresh_from_db()
        assert req_rem_vac.bekmans_done is False
        # Frozen completed request stays untouched
        req_add_vac.refresh_from_db()
        assert req_add_vac.bekmans_done is True
        assert req_add_vac.completed_at is not None

        # enrich_requests_with_live_bekmans also handles empty table cleanly
        enrich_requests_with_live_bekmans([req_rem_vac])
        assert hasattr(req_rem_vac, "ordered_items")
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


# ============================================================================
# 2. Curb SOAP Parser, Client & Reconciliation Tests
# ============================================================================

def test_curb_hack_normalization_and_soap_result_parser():
    # Letter-suffixed Bekman's hack licenses normalize to leading numeric digits
    assert normalize_curb_hack("5920173 C") == "5920173"
    assert normalize_curb_hack("  5131057 H  ") == "5131057"
    assert normalize_curb_hack("5318178") == "5318178"
    assert normalize_curb_hack("") == ""

    # Single driver
    assert parse_read_cab_drivers_result("DRIVERID=5318178") == (True, {"5318178"}, "")
    # 2 drivers
    assert parse_read_cab_drivers_result("DRIVERID=5431814,5760683") == (
        True,
        {"5431814", "5760683"},
        "",
    )
    # 3 drivers
    assert parse_read_cab_drivers_result("DRIVERID=489154,5532456,5557219") == (
        True,
        {"489154", "5532456", "5557219"},
        "",
    )
    # Empty driver list
    assert parse_read_cab_drivers_result("DRIVERID=") == (True, set(), "")
    # Ignored Curb test driver ID 111333
    assert parse_read_cab_drivers_result("DRIVERID=111333") == (True, set(), "")
    assert parse_read_cab_drivers_result("DRIVERID=111333,5318178") == (
        True,
        {"5318178"},
        "",
    )
    assert parse_read_cab_drivers_result("DRIVERID=5318178, 111333, 5760683") == (
        True,
        {"5318178", "5760683"},
        "",
    )
    # Case-insensitive prefix
    assert parse_read_cab_drivers_result("driverid=5318178") == (True, {"5318178"}, "")
    # Error payloads
    assert parse_read_cab_drivers_result("ERROR CAB NUMBER") == (
        False,
        set(),
        "ERROR CAB NUMBER",
    )
    assert parse_read_cab_drivers_result("   ") == (False, set(), "Empty Curb response")


@pytest.mark.django_db
def test_curb_reconciliation_add_remove_dedup_errors_and_management_command(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    _configure_curb_settings(is_enabled=True)
    ops_user = _make_user("ops_dr_curb", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # Request 1: ADD letter-suffixed hack "5920173 C" onto 8B71 (Bekman's, Charged, INS already done -> Curb completes it!)
        req_add = DriverChangeRequest.objects.create(
            medallion_no="8B71",
            request_type=DriverChangeRequest.RequestType.ADD,
            add_timing=DriverChangeRequest.AddTiming.EARLIEST,
            bekmans_done=True,
            bekmans_override=True,
            charged_done=True,
            ins_done=True,
        )
        DriverChangeItem.objects.create(
            request=req_add, action=DriverChangeItem.Action.ADD, hack_license="5920173 C"
        )

        # Request 2: REMOVE "5131057 H" from SAME medallion 8B71 (verifies medallion dedup!)
        req_rem_same_med = DriverChangeRequest.objects.create(
            medallion_no="8B71",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
        )
        DriverChangeItem.objects.create(
            request=req_rem_same_med,
            action=DriverChangeItem.Action.REMOVE,
            hack_license="5131057 H",
        )

        # Request 3: REMOVE on medallion BAD1 -> Curb returns ERROR CAB NUMBER -> MUST NOT mark curb_done=True
        req_err = DriverChangeRequest.objects.create(
            medallion_no="BAD1",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
        )
        DriverChangeItem.objects.create(
            request=req_err, action=DriverChangeItem.Action.REMOVE, hack_license="5431814"
        )

        # Request 4: REMOVE on medallion TIME1 -> requests.Timeout -> MUST NOT mark curb_done=True
        req_timeout = DriverChangeRequest.objects.create(
            medallion_no="TIME1",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
        )
        DriverChangeItem.objects.create(
            request=req_timeout, action=DriverChangeItem.Action.REMOVE, hack_license="5557219"
        )

        def fake_post(url, data, headers, timeout):
            body = data.decode("utf-8")
            assert headers["SOAPAction"] == '"https://www.taxitronic.org/VTS_SERVICE/Read_CabDrivers"'
            if "<CAB>8B71</CAB>" in body:
                # 5920173 is present (matches ADD 5920173 C), 5131057 is absent (matches REMOVE 5131057 H)
                return _soap_response("DRIVERID=5920173,5760683")
            if "<CAB>BAD1</CAB>" in body:
                return _soap_response("ERROR CAB NUMBER")
            if "<CAB>TIME1</CAB>" in body:
                raise requests.Timeout("timed out")
            return _soap_response("DRIVERID=")

        with patch("apps.driver_requests.curb.requests.post", side_effect=fake_post) as mock_post:
            res = reconcile_curb_for_open_requests()

        # 4 open requests across 3 unique medallions -> Curb queried strictly 3 times (8B71 deduplicated!)
        assert mock_post.call_count == 3
        assert res["skipped"] is False
        assert res["checked_medallions"] == 3
        assert res["synced"] == 2
        assert res["errors"] == 2
        assert res["auto_completed"] == 1

        req_add.refresh_from_db()
        req_rem_same_med.refresh_from_db()
        req_err.refresh_from_db()
        req_timeout.refresh_from_db()

        # ADD 5920173 C matched Curb's 5920173 and auto-completed!
        assert req_add.curb_done is True
        assert req_add.curb_last_drivers == "5760683,5920173"
        assert req_add.curb_last_error == ""
        assert req_add.curb_last_checked_at is not None
        assert req_add.completed_at is not None
        assert req_add.is_completed is True
        assert AuditLog.objects.filter(
            module="driver_requests",
            record_id=str(req_add.pk),
            action="DRIVER_REQUEST_CURB_AUTO_RECONCILED",
        ).exists()

        # REMOVE 5131057 H matched because 5131057 is absent from 8B71's Curb drivers
        assert req_rem_same_med.curb_done is True
        assert req_rem_same_med.curb_last_drivers == "5760683,5920173"
        assert req_rem_same_med.curb_status_mode == "AUTO_SYNCED"

        # ERROR CAB NUMBER recorded error and did NOT falsely mark REMOVE as curb_done=True
        assert req_err.curb_done is False
        assert req_err.curb_last_error == "ERROR CAB NUMBER"
        assert req_err.curb_last_checked_at is not None
        assert req_err.curb_status_mode == "ERROR"

        # Timeout recorded error and did NOT falsely mark REMOVE as curb_done=True
        assert req_timeout.curb_done is False
        assert "timed out" in req_timeout.curb_last_error.lower()
        assert req_timeout.curb_last_checked_at is not None
        assert req_timeout.curb_status_mode == "ERROR"

        # On-demand per-row refresh button works via HTMX
        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID=9999999"),
        ):
            resp_row = client.post(
                reverse("driver_requests:sync_curb_row", kwargs={"pk": req_err.pk}),
                {"tab": "open"},
                HTTP_HX_REQUEST="true",
            )
        assert resp_row.status_code == 200
        req_err.refresh_from_db()
        assert req_err.curb_done is True
        assert req_err.curb_last_error == ""
        assert req_err.curb_last_drivers == "9999999"

        # Top-bar Sync Curb Now button works and flashes summary
        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID="),
        ):
            resp_all = client.post(reverse("driver_requests:sync_curb_all"), {"tab": "open"})
        assert resp_all.status_code == 302

        # Management command runs both Rate Card + Curb sync and outputs 1-line [OK] summary
        out = StringIO()
        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID="),
        ):
            call_command("sync_curb_driver_requests", stdout=out)
        output_text = out.getvalue().strip()
        assert output_text.startswith("[OK]")
        assert "checked_medallions=" in output_text
        assert "auto_completed=" in output_text
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


# ============================================================================
# 3. Manual Toggles (ONLY Charged & INS) + Curb Override Protection
# ============================================================================

@pytest.mark.django_db
def test_only_charged_and_ins_are_manual_toggles_and_curb_override_respected(client):
    _configure_curb_settings(is_enabled=True)
    ops_user = _make_user("ops_dr_toggle2", "Operations", modules=["driver_requests"])
    admin = _make_user("admin_dr_toggle2", "Admin")
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    req = DriverChangeRequest.objects.create(
        medallion_no="5K22",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        auto_net_change=1,
        bekmans_done=True,
        bekmans_override=True,
        curb_done=True,
        curb_override=True,
        submitted_by=ops_user,
    )
    DriverChangeItem.objects.create(
        request=req, action=DriverChangeItem.Action.ADD, hack_license="6100100"
    )

    # 1. Manual POSTs to bekmans, curb, and legacy hic are rejected
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "bekmans"}),
        {"value": "0", "tab": "open"},
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "curb"}),
        {"value": "0", "tab": "open"},
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "hic"}),
        {"value": "1", "tab": "open"},
    ).status_code == 400

    # 2. Inline MVR Paid HTMX update persists and writes AuditLog
    resp_mvr = client.post(
        reverse("driver_requests:update_mvr", kwargs={"pk": req.pk}),
        {"mvr_payment_status": "Credit Card", "tab": "open"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_mvr.status_code == 200
    req.refresh_from_db()
    assert req.mvr_payment_status == "Credit Card"

    # 3. Charged toggle stays open; INS toggle completes the 4th step and removes <tr> from Live Queue
    resp_charged = client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "charged"}),
        {"value": "1", "tab": "open"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_charged.status_code == 200
    assert f'id="dr-row-{req.pk}"' in resp_charged.content.decode()
    assert 'data-step-btn="charged"' in resp_charged.content.decode()
    assert 'data-step-btn="ins"' in resp_charged.content.decode()
    assert 'data-step-btn="curb"' not in resp_charged.content.decode()
    assert 'data-step-btn="bekmans"' not in resp_charged.content.decode()

    resp_ins = client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "ins"}),
        {"value": "1", "tab": "open"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_ins.status_code == 200
    assert f'id="dr-row-{req.pk}"' not in resp_ins.content.decode()
    req.refresh_from_db()
    assert req.is_completed is True
    assert req.completed_at is not None

    # 4. Operations cannot set curb_override on /edit/ or /override/
    req2 = DriverChangeRequest.objects.create(
        medallion_no="5K23",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        auto_net_change=1,
    )
    DriverChangeItem.objects.create(
        request=req2, action=DriverChangeItem.Action.ADD, hack_license="6100101"
    )
    assert client.post(
        reverse("driver_requests:edit", kwargs={"pk": req2.pk}),
        {
            "medallion_no": "5K23",
            "add_hack_license": ["6100101"],
            "add_timing": "EARLIEST",
            "curb_override": "done",
        },
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:override", kwargs={"pk": req2.pk}),
        {"curb_override": "done"},
    ).status_code == 403

    # 5. Admin sets curb_override=Force Done -> Curb sync MUST NOT overwrite it back to False
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")

    resp_ov_done = client.post(
        reverse("driver_requests:override", kwargs={"pk": req2.pk}),
        {"curb_override": "done", "override_reason": "Verified manually in Curb portal"},
    )
    assert resp_ov_done.status_code == 302
    req2.refresh_from_db()
    assert req2.curb_override is True
    assert req2.curb_done is True
    assert req2.curb_status_mode == "OVERRIDE_DONE"
    assert req2.has_admin_override is True

    with patch(
        "apps.driver_requests.curb.requests.post",
        return_value=_soap_response("DRIVERID="),
    ) as mock_post:
        reconcile_curb_for_open_requests([req2.pk])
    assert mock_post.call_count == 0
    req2.refresh_from_db()
    assert req2.curb_done is True
    assert req2.curb_override is True

    # Admin sets curb_override=Force Pending -> Curb sync MUST NOT overwrite it back to True
    resp_ov_pend = client.post(
        reverse("driver_requests:override", kwargs={"pk": req2.pk}),
        {"curb_override": "pending", "override_reason": "Hold pending Curb verification"},
    )
    assert resp_ov_pend.status_code == 302
    req2.refresh_from_db()
    assert req2.curb_override is False
    assert req2.curb_done is False
    assert req2.curb_status_mode == "OVERRIDE_PENDING"

    with patch(
        "apps.driver_requests.curb.requests.post",
        return_value=_soap_response("DRIVERID=6100101"),
    ) as mock_post:
        reconcile_curb_for_open_requests([req2.pk])
    assert mock_post.call_count == 0
    req2.refresh_from_db()
    assert req2.curb_done is False

    # Admin resets curb_override back to Auto -> Curb sync now reconciles it to True!
    client.post(
        reverse("driver_requests:override", kwargs={"pk": req2.pk}),
        {"curb_override": "auto", "override_reason": ""},
    )
    req2.refresh_from_db()
    assert req2.curb_override is None

    with patch(
        "apps.driver_requests.curb.requests.post",
        return_value=_soap_response("DRIVERID=6100101"),
    ) as mock_post:
        reconcile_curb_for_open_requests([req2.pk])
    assert mock_post.call_count == 1
    req2.refresh_from_db()
    assert req2.curb_done is True
    assert req2.curb_status_mode == "AUTO_SYNCED"


# ============================================================================
# 4. Admin Curb API Settings (/ops/settings/curb/) & Encryption Tests
# ============================================================================

@pytest.mark.django_db
def test_admin_curb_api_settings_encryption_test_endpoint_and_rbac(client):
    ops_user = _make_user("ops_curb_cfg", "Operations", modules=["driver_requests"])
    ro_user = _make_user("ro_curb_cfg", "Read-Only", modules=["driver_requests"])
    admin = _make_user("admin_curb_cfg", "Admin")

    settings_url = reverse("driver_requests_settings:curb_settings")
    test_url = reverse("driver_requests_settings:curb_settings_test")

    # 1. Non-Admins get 403 on /ops/settings/curb/ and /ops/settings/curb/test/
    for non_admin in (ops_user, ro_user):
        assert client.login(username=non_admin.username, password="StrongPass#2026!")
        assert client.get(settings_url).status_code == 403
        assert client.post(settings_url, {"user_id": "x"}).status_code == 403
        assert client.post(test_url, {"medallion_no": "8B71"}).status_code == 403
        client.logout()

    # 2. Admin saves credentials -> password Fernet-encrypted, never stored plaintext or rendered in HTML
    assert client.login(username=admin.username, password="StrongPass#2026!")
    secret_pw = "TopSecretCurbPass#2026!"
    resp_save = client.post(
        settings_url,
        {
            "is_enabled": "on",
            "endpoint_url": "https://api.taxitronic.org/VTS_SERVICE/Taxi_Service.asmx",
            "user_id": "fleet_curb_user",
            "merchant": "QML_TAXI",
            "password": secret_pw,
        },
    )
    assert resp_save.status_code == 302

    cfg = CurbApiSettings.get_solo()
    assert cfg.is_enabled is True
    assert cfg.is_configured is True
    assert cfg.user_id == "fleet_curb_user"
    assert cfg.merchant == "QML_TAXI"
    assert cfg.encrypted_password != ""
    assert secret_pw not in cfg.encrypted_password
    assert cfg.get_password() == secret_pw

    # AuditLog recorded without plaintext password
    audit = AuditLog.objects.filter(
        module="driver_requests",
        record_id="curb_api_settings",
        action="CURB_API_SETTINGS_UPDATED",
    ).latest("timestamp")
    assert audit.diff_json.get("password_updated") is True
    assert secret_pw not in str(audit.diff_json)

    # GET page never renders decrypted password, includes Curb API tab
    get_html = client.get(settings_url).content.decode()
    assert secret_pw not in get_html
    assert "Curb API" in get_html
    assert "Leave blank to keep saved password" in get_html

    # Saving again with blank password keeps the saved encrypted password intact
    resp_keep = client.post(
        settings_url,
        {
            "is_enabled": "on",
            "endpoint_url": "https://api.taxitronic.org/VTS_SERVICE/Taxi_Service.asmx",
            "user_id": "fleet_curb_user",
            "merchant": "QML_TAXI_2",
            "password": "",
        },
    )
    assert resp_keep.status_code == 302
    cfg.refresh_from_db()
    assert cfg.merchant == "QML_TAXI_2"
    assert cfg.get_password() == secret_pw

    # 3. Test Curb Lookup endpoint returns parsed active drivers cleanly
    with patch(
        "apps.driver_requests.curb.requests.post",
        return_value=_soap_response("DRIVERID=5431814,5760683"),
    ):
        resp_test_ok = client.post(test_url, {"medallion_no": "8b71"})
    assert resp_test_ok.status_code == 200
    test_ok_html = resp_test_ok.content.decode()
    assert "8B71" in test_ok_html
    assert "5431814" in test_ok_html
    assert "5760683" in test_ok_html
    assert "DRIVERID=5431814,5760683" in test_ok_html
    assert secret_pw not in test_ok_html

    # Test Curb Lookup error case displays Curb error cleanly
    with patch(
        "apps.driver_requests.curb.requests.post",
        return_value=_soap_response("ERROR CAB NUMBER"),
    ):
        resp_test_err = client.post(test_url, {"medallion_no": "ZZZZ"})
    assert resp_test_err.status_code == 200
    assert "ERROR CAB NUMBER" in resp_test_err.content.decode()

    # fetch_cab_drivers_from_curb XML-escapes special characters cleanly
    cfg.set_password("P&ss<word>1")
    cfg.save()
    captured = {}

    def capture_post(url, data, headers, timeout):
        captured["body"] = data.decode("utf-8")
        return _soap_response("DRIVERID=5318178")

    with patch("apps.driver_requests.curb.requests.post", side_effect=capture_post):
        out = fetch_cab_drivers_from_curb("8B71", settings_obj=cfg)
    assert out["ok"] is True
    assert out["drivers"] == {"5318178"}
    assert "<Password>P&amp;ss&lt;word&gt;1</Password>" in captured["body"]


# ============================================================================
# 5. RBAC, Cancel, Delete, CSV Sanitization & Ops Scorecard Tests
# ============================================================================

@pytest.mark.django_db
def test_rbac_cancel_delete_and_csv_sanitization(client):
    no_access = _make_user("ops_no_dr", "Operations", modules=[])
    ro_user = _make_user("ro_dr", "Read-Only", modules=["driver_requests"])
    ops_user = _make_user("ops_dr_rbac", "Operations", modules=["driver_requests"])
    admin = _make_user("admin_dr_rbac", "Admin")

    req = DriverChangeRequest.objects.create(
        medallion_no="6M33",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        auto_net_change=1,
        notes="=Formula Note",
    )
    DriverChangeItem.objects.create(
        request=req, action=DriverChangeItem.Action.ADD, hack_license="6200200"
    )

    # 1. Unauthorized staff -> 403 everywhere, no sidebar link
    assert client.login(username=no_access.username, password="StrongPass#2026!")
    assert reverse("driver_requests:dashboard") not in client.get("/ops/").content.decode()
    assert client.get(reverse("driver_requests:dashboard")).status_code == 403
    assert client.get(reverse("driver_requests:new")).status_code == 403
    assert client.get(reverse("driver_requests:export")).status_code == 403

    # 2. Read-Only -> 200 on read & CSV, 403 on all mutations including Sync Curb
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    assert client.get(reverse("driver_requests:dashboard")).status_code == 200
    csv_resp = client.get(reverse("driver_requests:export") + "?tab=open")
    assert csv_resp.status_code == 200
    assert "'=Formula Note" in csv_resp.content.decode()

    assert client.get(reverse("driver_requests:new")).status_code == 403
    assert client.post(reverse("driver_requests:sync_curb_all")).status_code == 403
    assert client.post(reverse("driver_requests:sync_curb_row", kwargs={"pk": req.pk})).status_code == 403
    assert client.post(reverse("driver_requests:cancel", kwargs={"pk": req.pk})).status_code == 403
    assert client.post(reverse("driver_requests:override", kwargs={"pk": req.pk})).status_code == 403
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 403

    # 3. Operations gets 403 on Admin overrides and delete
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")
    assert client.post(
        reverse("driver_requests:override", kwargs={"pk": req.pk}),
        {"net_change_override": "2"},
    ).status_code == 403
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 403

    # 4. Admin cannot delete an open request (400), but can cancel then delete it
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 400
    assert client.post(reverse("driver_requests:cancel", kwargs={"pk": req.pk})).status_code == 302
    req.refresh_from_db()
    assert req.is_cancelled is True

    req_pk = req.pk
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req_pk})).status_code == 302
    assert not DriverChangeRequest.objects.filter(pk=req_pk).exists()
    assert AuditLog.objects.filter(
        module="driver_requests", record_id=str(req_pk), action="DRIVER_REQUEST_DELETED"
    ).exists()


@pytest.mark.django_db
def test_ops_scorecard_driver_requests_card_visibility_severity_and_cancel(client):
    ops_dr = _make_user("ops_dr_scorecard", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_dr.username, password="StrongPass#2026!")

    resp_none = client.get("/ops/")
    assert resp_none.status_code == 200
    assert "driver_requests" not in {
        c["key"] for c in resp_none.context["attention_cards"]
    }

    req = DriverChangeRequest.objects.create(
        medallion_no="9Z10",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
    )
    resp_amber = client.get("/ops/")
    cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
    assert cards_amber["driver_requests"]["severity"] == "amber"
    assert cards_amber["driver_requests"]["count"] == 1

    req.add_timing = DriverChangeRequest.AddTiming.URGENT
    req.save(update_fields=["add_timing"])
    resp_red = client.get("/ops/")
    cards_red = {c["key"]: c for c in resp_red.context["attention_cards"]}
    assert cards_red["driver_requests"]["severity"] == "red"

    req.is_cancelled = True
    req.save(update_fields=["is_cancelled"])
    resp_cancelled = client.get("/ops/")
    assert "driver_requests" not in {
        c["key"] for c in resp_cancelled.context["attention_cards"]
    }


# ============================================================================
# 6. Fleet-Wide Curb vs. Bekman's Rate Card Reconciliation Tests
# ============================================================================

def _seed_fleet_recon_mirror(pg_conn) -> None:
    """
    Seed 5 active medallions + Rate Card rows + PosDriver rows for fleet reconciliation:
    - 8B71 (active): Rate Card has "5920173 C" (Sam Suffix) -> will MATCH Curb "5920173"
    - 8B72 (active): 0 Rate Card drivers -> Curb has "6016706" (John Switch in PosDriver) -> IN_CURB_ONLY
    - 8B73 (active): Rate Card has "5261583" (Jane Existing) -> Curb has "" -> IN_BEKMANS_ONLY
    - 8B74 (active): Rate Card has "5261584" (Mark Second) -> Curb has "6016706" -> BOTH
    - 8B75 (active): Rate Card has "5261583" -> Curb returns "ERROR CAB NUMBER" -> CURB_ERROR
    """
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9701 AND 9709;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9701 AND 9709;")
        cur.execute("UPDATE pos_mirror.pos_medallions SET status_id = 1, status = 'INACTIVE' WHERE taxi_id < 9700;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name, synced_at
            )
            VALUES (%s, %s, 0, 'ACTIVE', 97010, 'Recon Fleet LLC', NOW());
            """,
            [
                (9701, "8B71"),
                (9702, "8B72"),
                (9703, "8B73"),
                (9704, "8B74"),
                (9705, "8B75"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (9701, "Sam", "Suffix", "5920173 C", datetime(2023, 1, 1), 0, "8B71", "DOV"),
                (9702, "John", "Switch", "6016706", datetime(2024, 5, 1), 0, "8B72", "DOV"),
                (9703, "Jane", "Existing", "5261583", datetime(2022, 1, 1), 0, "8B73", "DOV"),
                (9704, "Mark", "Second", "5261584", datetime(2023, 3, 1), 1, "8B74", "WKLY"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, dr_lic, card_dated, status_id, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                ("8B71", "5920173 C", "Sam Suffix", "DMV5920173", datetime(2026, 12, 1), 0),
                ("8B73", "5261583", "Jane Existing", "DMV5261583", datetime(2026, 12, 2), 0),
                ("8B74", "5261584", "Mark Second", "DMV5261584", datetime(2026, 12, 3), 1),
                ("8B75", "5261583", "Jane Existing", "DMV5261583", datetime(2026, 12, 4), 0),
            ],
        )
    pg_conn.commit()


def _cleanup_fleet_recon_mirror(pg_conn) -> None:
    from sync_worker.seed_mock_pos import seed_mock_pos

    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9701 AND 9709;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9701 AND 9709;")
    pg_conn.commit()
    seed_mock_pos(pg_conn)


@pytest.mark.django_db
def test_fleet_reconciliation_all_5_states_timestamps_and_empty_mirror_guard(seeded_pos_mirror):
    _seed_fleet_recon_mirror(seeded_pos_mirror)
    _configure_curb_settings(is_enabled=True)

    try:
        def fake_post(url, data, headers, timeout):
            body = data.decode("utf-8")
            if "<CAB>8B71</CAB>" in body:
                return _soap_response("DRIVERID=5920173")
            if "<CAB>8B72</CAB>" in body:
                return _soap_response("DRIVERID=6016706")
            if "<CAB>8B73</CAB>" in body:
                return _soap_response("DRIVERID=")
            if "<CAB>8B74</CAB>" in body:
                return _soap_response("DRIVERID=6016706")
            if "<CAB>8B75</CAB>" in body:
                return _soap_response("ERROR CAB NUMBER")
            return _soap_response("DRIVERID=")

        with patch("apps.driver_requests.curb.requests.post", side_effect=fake_post):
            res = reconcile_fleet_curb(run_scope=CurbFleetSyncRun.RunScope.FULL, max_workers=2)

        assert res["skipped"] is False
        assert res["checked"] == 5
        assert res["matched"] == 1
        assert res["mismatches"] == 3
        assert res["errors"] == 1

        # 1. MATCHED (letter-suffixed "5920173 C" == Curb "5920173")
        r1 = CurbFleetReconciliation.objects.get(medallion_no="8B71")
        assert r1.status == CurbFleetReconciliation.Status.MATCHED
        assert r1.mismatch_type == ""
        assert r1.first_mismatched_at is None
        assert r1.in_curb_only == []
        assert r1.in_bekmans_only == []

        # 2. Active medallion with 0 Rate Card drivers and 1 Curb driver -> IN_CURB_ONLY + PosDriver name resolved
        r2 = CurbFleetReconciliation.objects.get(medallion_no="8B72")
        assert r2.status == CurbFleetReconciliation.Status.MISMATCH
        assert r2.mismatch_type == CurbFleetReconciliation.MismatchType.IN_CURB_ONLY
        assert r2.rate_card_drivers == []
        assert r2.in_curb_only == [{"hack": "6016706", "name": "John Switch"}]
        assert r2.first_mismatched_at is not None
        first_ts_r2 = r2.first_mismatched_at

        # 3. IN_BEKMANS_ONLY
        r3 = CurbFleetReconciliation.objects.get(medallion_no="8B73")
        assert r3.status == CurbFleetReconciliation.Status.MISMATCH
        assert r3.mismatch_type == CurbFleetReconciliation.MismatchType.IN_BEKMANS_ONLY
        assert r3.in_bekmans_only == [
            {"hack": "5261583", "raw_hack": "5261583", "name": "Jane Existing"}
        ]
        assert r3.in_curb_only == []

        # 4. BOTH
        r4 = CurbFleetReconciliation.objects.get(medallion_no="8B74")
        assert r4.status == CurbFleetReconciliation.Status.MISMATCH
        assert r4.mismatch_type == CurbFleetReconciliation.MismatchType.BOTH
        assert r4.in_curb_only == [{"hack": "6016706", "name": "John Switch"}]
        assert r4.in_bekmans_only == [
            {"hack": "5261584", "raw_hack": "5261584", "name": "Mark Second"}
        ]

        # 5. CURB_ERROR (ERROR CAB NUMBER) preserves Rate Card drivers and clears curb_drivers
        r5 = CurbFleetReconciliation.objects.get(medallion_no="8B75")
        assert r5.status == CurbFleetReconciliation.Status.CURB_ERROR
        assert r5.curb_error == "ERROR CAB NUMBER"
        assert len(r5.rate_card_drivers) == 1
        assert r5.curb_drivers == []

        # Latest FULL sync run logged cleanly
        latest_run = CurbFleetSyncRun.objects.filter(run_scope="FULL").first()
        assert latest_run is not None
        assert latest_run.status == CurbFleetSyncRun.Status.SUCCESS
        assert latest_run.total_medallions == 5
        assert latest_run.mismatch_count == 3

        # Repeat mismatch preserves first_mismatched_at; resolving to MATCHED clears it
        with patch("apps.driver_requests.curb.requests.post", side_effect=fake_post):
            reconcile_fleet_curb(medallions=["8B72"], run_scope="SINGLE", max_workers=1)
        r2.refresh_from_db()
        assert r2.first_mismatched_at == first_ts_r2

        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID="),
        ):
            reconcile_fleet_curb(medallions=["8B72"], run_scope="SINGLE", max_workers=1)
        r2.refresh_from_db()
        assert r2.status == CurbFleetReconciliation.Status.MATCHED
        assert r2.first_mismatched_at is None

        # Empty PosDriverLeaseCard mirror guard aborts safely without mutating rows
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards;")
        seeded_pos_mirror.commit()

        with patch("apps.driver_requests.curb.requests.post") as mock_post:
            res_empty = reconcile_fleet_curb(run_scope="FULL", max_workers=1)
        assert res_empty["skipped"] is True
        assert "Empty pos_driver_lease_cards mirror" in res_empty["reason"]
        assert mock_post.call_count == 0
        # Existing rows untouched
        r1.refresh_from_db()
        assert r1.status == CurbFleetReconciliation.Status.MATCHED

        # Management command reconcile_fleet_curb prints 1-line [OK] summary
        out = StringIO()
        call_command("reconcile_fleet_curb", "--mismatches-only", stdout=out)
        assert out.getvalue().strip().startswith("[OK]")
    finally:
        _cleanup_fleet_recon_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_fleet_reconciliation_open_request_dedup_ops_scorecard_htmx_and_rbac(
    client, seeded_pos_mirror
):
    _seed_fleet_recon_mirror(seeded_pos_mirror)
    _configure_curb_settings(is_enabled=True)

    ro_user = _make_user("ro_recon", "Read-Only", modules=["driver_requests"])
    ops_user = _make_user("ops_recon", "Operations", modules=["driver_requests"])
    admin = _make_user("admin_recon", "Admin")

    try:
        # Seed 2 mismatches: 8B72 (IN_CURB_ONLY) and 8B73 (IN_BEKMANS_ONLY)
        def fake_post(url, data, headers, timeout):
            body = data.decode("utf-8")
            if "<CAB>8B72</CAB>" in body:
                return _soap_response("DRIVERID=6016706")
            if "<CAB>8B73</CAB>" in body:
                return _soap_response("DRIVERID=")
            return _soap_response("DRIVERID=5920173")

        with patch("apps.driver_requests.curb.requests.post", side_effect=fake_post):
            reconcile_fleet_curb(medallions=["8B71", "8B72", "8B73"], run_scope="FULL", max_workers=1)

        # 1. With 0 open requests and 2 unaddressed mismatches: /ops/ shows RED card -> ?tab=reconciliation
        assert client.login(username=ops_user.username, password="StrongPass#2026!")
        ops_resp = client.get("/ops/")
        cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        assert "driver_requests" in cards
        assert cards["driver_requests"]["severity"] == "red"
        assert cards["driver_requests"]["count"] == 2
        assert cards["driver_requests"]["url"] == reverse("driver_requests:dashboard") + "?tab=reconciliation"
        assert any("2 Curb vs. Bekman's mismatches" in d for d in cards["driver_requests"]["details"])

        # 2. Opening a DriverChangeRequest for 8B72 deduplicates it from unaddressed_mismatch_count
        req_8b72 = DriverChangeRequest.objects.create(
            medallion_no="8B72",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
            submitted_by=ops_user,
        )
        DriverChangeItem.objects.create(
            request=req_8b72, action=DriverChangeItem.Action.REMOVE, hack_license="6016706"
        )
        summary = get_curb_reconciliation_summary()
        assert summary["total_mismatches"] == 2
        assert summary["unaddressed_mismatch_count"] == 1
        assert "8B72" in summary["open_request_medallions"]

        # ?tab=reconciliation shows "Open Request Pending" badge for 8B72 and "+ Request" link for 8B73
        recon_html = client.get(
            reverse("driver_requests:dashboard") + "?tab=reconciliation"
        ).content.decode()
        assert "Open Request Pending" in recon_html
        assert f"{reverse('driver_requests:new')}?medallion=8B73" in recon_html

        # 3. ?medallion=8B71 pre-fills /ops/add-remove-drivers/new/ and renders Rate Card lookup
        new_prefill_html = client.get(
            reverse("driver_requests:new") + "?medallion=8B71"
        ).content.decode()
        assert 'value="8B71"' in new_prefill_html
        assert "Currently Driving on Bekman's Rate Card" in new_prefill_html
        assert "Sam Suffix" in new_prefill_html

        # 4. Single-cab HTMX recheck updates #recon-row-8B73 in place + OOB KPI strip
        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID=5261583"),
        ):
            htmx_resp = client.post(
                reverse("driver_requests:recon_recheck_medallion", kwargs={"medallion": "8B73"}),
                {"recon_filter": "mismatches"},
                HTTP_HX_REQUEST="true",
            )
        assert htmx_resp.status_code == 200
        htmx_html = htmx_resp.content.decode()
        assert 'id="recon-row-8B73"' in htmx_html
        assert 'data-recon-status="MATCHED"' in htmx_html
        assert 'id="recon-kpi-strip"' in htmx_html
        assert 'hx-swap-oob="true"' in htmx_html

        # 5. RBAC checks:
        #    Operations gets 403 on Admin-only toggle-exclude
        assert client.post(
            reverse("driver_requests:recon_toggle_exclude", kwargs={"medallion": "8B72"})
        ).status_code == 403

        #    Read-Only gets 200 on reconciliation tab + CSV export, 403 on recheck & toggle-exclude
        client.logout()
        assert client.login(username=ro_user.username, password="StrongPass#2026!")
        assert client.get(reverse("driver_requests:dashboard") + "?tab=reconciliation").status_code == 200
        csv_resp = client.get(reverse("driver_requests:recon_export") + "?recon_filter=mismatches")
        assert csv_resp.status_code == 200
        assert "8B72" in csv_resp.content.decode()
        assert client.post(reverse("driver_requests:recon_recheck_mismatches")).status_code == 403
        assert client.post(
            reverse("driver_requests:recon_recheck_medallion", kwargs={"medallion": "8B72"})
        ).status_code == 403
        assert client.post(
            reverse("driver_requests:recon_toggle_exclude", kwargs={"medallion": "8B72"})
        ).status_code == 403

        # 6. Admin excludes 8B72 -> drops out of mismatch counts & /ops/ scorecard (once open request cancelled)
        req_8b72.is_cancelled = True
        req_8b72.save(update_fields=["is_cancelled"])

        client.logout()
        assert client.login(username=admin.username, password="StrongPass#2026!")
        resp_excl = client.post(
            reverse("driver_requests:recon_toggle_exclude", kwargs={"medallion": "8B72"}),
            {"action": "exclude", "exclude_reason": "CMT non-Curb cab"},
        )
        assert resp_excl.status_code == 302
        r_8b72 = CurbFleetReconciliation.objects.get(medallion_no="8B72")
        assert r_8b72.is_excluded is True
        assert r_8b72.exclude_reason == "CMT non-Curb cab"
        assert AuditLog.objects.filter(
            module="driver_requests",
            record_id="8B72",
            action="CURB_RECON_EXCLUDED",
        ).exists()

        summary_after = get_curb_reconciliation_summary()
        assert summary_after["total_mismatches"] == 0
        assert summary_after["unaddressed_mismatch_count"] == 0
        assert summary_after["excluded_count"] == 1

        # /ops/ now has 0 open requests AND 0 unaddressed mismatches -> driver_requests card hidden
        ops_clean = client.get("/ops/")
        assert "driver_requests" not in {
            c["key"] for c in ops_clean.context["attention_cards"]
        }
    finally:
        _cleanup_fleet_recon_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_curb_ignores_test_driver_id_111333_in_fleet_and_open_request_reconciliation(
    seeded_pos_mirror,
):
    _seed_fleet_recon_mirror(seeded_pos_mirror)
    _configure_curb_settings(is_enabled=True)

    try:
        # 8B72 has 0 Rate Card drivers; Curb returns only "DRIVERID=111333" -> MATCHED (not IN_CURB_ONLY)
        # 8B73 has Rate Card driver 5261583; Curb returns "DRIVERID=111333,5261583" -> MATCHED
        def fake_post(url, data, headers, timeout):
            body = data.decode("utf-8")
            if "<CAB>8B72</CAB>" in body:
                return _soap_response("DRIVERID=111333")
            if "<CAB>8B73</CAB>" in body:
                return _soap_response("DRIVERID=111333,5261583")
            return _soap_response("DRIVERID=")

        with patch("apps.driver_requests.curb.requests.post", side_effect=fake_post):
            res = reconcile_fleet_curb(
                medallions=["8B72", "8B73"],
                run_scope=CurbFleetSyncRun.RunScope.FULL,
                max_workers=1,
            )

        assert res["skipped"] is False
        assert res["matched"] == 2
        assert res["mismatches"] == 0

        r_empty = CurbFleetReconciliation.objects.get(medallion_no="8B72")
        assert r_empty.status == CurbFleetReconciliation.Status.MATCHED
        assert r_empty.mismatch_type == ""
        assert r_empty.curb_drivers == []
        assert r_empty.in_curb_only == []

        r_with_driver = CurbFleetReconciliation.objects.get(medallion_no="8B73")
        assert r_with_driver.status == CurbFleetReconciliation.Status.MATCHED
        assert r_with_driver.curb_drivers == [{"hack": "5261583", "name": "Jane Existing"}]
        assert r_with_driver.in_curb_only == []

        # Open REMOVE request on 8B72 auto-syncs even when Curb still contains test ID 111333
        req_rem = DriverChangeRequest.objects.create(
            medallion_no="8B72",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
        )
        DriverChangeItem.objects.create(
            request=req_rem,
            action=DriverChangeItem.Action.REMOVE,
            hack_license="6016706",
        )

        with patch(
            "apps.driver_requests.curb.requests.post",
            return_value=_soap_response("DRIVERID=111333"),
        ):
            curb_res = reconcile_curb_for_open_requests([req_rem.pk])

        assert curb_res["synced"] == 1
        req_rem.refresh_from_db()
        assert req_rem.curb_done is True
        assert req_rem.curb_status_mode == "AUTO_SYNCED"
        assert req_rem.curb_last_drivers == ""
        assert req_rem.curb_last_error == ""
    finally:
        _cleanup_fleet_recon_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_primary_driver_request_prefill_creation_and_csv_display(client, seeded_pos_mirror):
    from apps.crm.models import CrmOpportunity

    _seed_driver_requests_mirror(seeded_pos_mirror)
    try:
        ops_user = _make_user("dr_primary_ops", "Operations", modules=["driver_requests", "crm"])
        client.force_login(ops_user)

        opp = CrmOpportunity.objects.create(
            driver_hack="6016706",
            driver_name="John Switch",
            stage="Closed Won",
            medallion_no="4D97",
        )

        # GET prefill shows Primary Driver checked and hidden crm_opp_id
        resp_get = client.get(
            reverse("driver_requests:new"),
            {
                "prefill_action": "ADD",
                "medallion": "4D97",
                "hack": "6016706",
                "driver_name": "John Switch",
                "is_primary": "1",
                "crm_opp_id": str(opp.pk),
                "source": "crm",
            },
        )
        assert resp_get.status_code == 200
        html_get = resp_get.content.decode("utf-8")
        assert f'name="crm_opp_id" value="{opp.pk}"' in html_get
        assert 'name="is_primary_driver"' in html_get

        # POST creates linked Primary DriverChangeRequest
        resp_post = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": ["6016706"],
                "add_driver_name": ["John Switch"],
                "remove_hack_license": [""],
                "remove_driver_name": [""],
                "add_timing": DriverChangeRequest.AddTiming.EARLIEST,
                "remove_timing": "",
                "mvr_payment_status": "",
                "is_primary_driver": "1",
                "crm_opp_id": str(opp.pk),
                "notes": "Handoff from CRM",
            },
        )
        assert resp_post.status_code == 302
        req = DriverChangeRequest.objects.get(crm_opportunity=opp)
        assert req.is_primary_driver is True
        assert req.display_request_type == "Add Primary"

        resp_dash = client.get(reverse("driver_requests:dashboard"), {"tab": "open"})
        assert resp_dash.status_code == 200
        dash_html = resp_dash.content.decode("utf-8")
        assert "Add Primary" in dash_html
        assert "CRM Deal" in dash_html

        resp_csv = client.get(reverse("driver_requests:export"), {"tab": "open"})
        assert resp_csv.status_code == 200
        assert "Add Primary" in resp_csv.content.decode("utf-8")
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)
