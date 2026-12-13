from datetime import datetime

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.driver_requests.models import DriverChangeItem, DriverChangeRequest
from apps.driver_requests.services import (
    enrich_requests_with_live_bekmans,
    lookup_driver_profile,
    lookup_medallion_drivers,
    reconcile_open_driver_requests,
)
from sync_worker.seed_mock_pos import seed_mock_pos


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
        StaffModuleAccess.objects.get_or_create(user=user, module_key=key)
    return user


def _seed_driver_requests_mirror(pg_conn) -> None:
    """
    Seed isolated pos_mirror rows for Add / Remove Drivers testing:
    - Medallion 4D97 (active): 2 active drivers currently:
        - 9601: Primary (status_id=0), Hack 5261583, Jane Existing, DOV
        - 9602: Secondary (status_id=1), Hack 5261584, Mark Second, WKLY
    - Driver 9603: Active Primary on 8K10, Hack 6016706, John Switch (exists in Bekman's)
    - Driver 9604: Inactive/former, Hack 6016707, Former Driver (exists in Bekman's)
    - Hack 7779999: NOT in pos_drivers at all (New Profile)
    """
    with pg_conn.cursor() as cur:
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
            ],
        )
    pg_conn.commit()


def _cleanup_driver_requests_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9601 AND 9609;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9601 AND 9609;")
    pg_conn.commit()


@pytest.mark.django_db
def test_submit_add_remove_and_multi_driver_auto_calculations_and_validation(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    ops_user = _make_user("ops_dr_calc", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # 1. Single ADD (existing Bekman's driver 6016706 onto 4D97 which has 2 active drivers)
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
        assert req_add.bekmans_active_before == 2
        assert req_add.auto_net_change == 1
        assert req_add.auto_lrc_count == 3
        assert req_add.is_urgent is True
        assert req_add.mvr_payment_status == ""  # Pending on Add
        add_item = req_add.items.get()
        assert add_item.action == DriverChangeItem.Action.ADD
        assert add_item.has_bekmans_profile_snapshot is True
        assert add_item.driver_name_snapshot == "John Switch"
        assert add_item.current_medallion_snapshot == "8K10"

        # 2. Single REMOVE (defaults MVR to No Charge when omitted)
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
        assert req_rem.bekmans_active_before == 2
        assert req_rem.auto_net_change == -1
        assert req_rem.auto_lrc_count == 1
        assert req_rem.mvr_payment_status == "No Charge"

        # 3. ADD & REMOVE (1 Add + 1 Remove -> net 0, LRC stays 2)
        resp_both = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": ["7779999"],
                "add_driver_name": ["Brand New Driver"],
                "remove_hack_license": ["5261584"],
                "remove_driver_name": [""],
                "add_timing": "EARLIEST",
                "remove_timing": "EARLIEST",
                "mvr_payment_status": "Cash",
                "notes": "Swap one-for-one",
            },
        )
        assert resp_both.status_code == 302
        req_both = DriverChangeRequest.objects.get(notes="Swap one-for-one")
        assert req_both.request_type == DriverChangeRequest.RequestType.ADD_REMOVE
        assert req_both.bekmans_active_before == 2
        assert req_both.auto_net_change == 0
        assert req_both.auto_lrc_count == 2
        new_add_item = req_both.items.get(action=DriverChangeItem.Action.ADD)
        assert new_add_item.has_bekmans_profile_snapshot is False
        assert new_add_item.driver_name_snapshot == "Brand New Driver"

        # 4. Multi-driver: 2 Adds + 1 Remove -> net +1, LRC 3
        resp_multi = client.post(
            reverse("driver_requests:new"),
            {
                "medallion_no": "4D97",
                "add_hack_license": ["6016706", "7779999"],
                "add_driver_name": ["", "Second New"],
                "remove_hack_license": ["5261583"],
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
        assert req_multi.bekmans_active_before == 2
        assert req_multi.auto_net_change == 1
        assert req_multi.auto_lrc_count == 3
        assert req_multi.items.count() == 3

        # 5. Overlap validation: adding and removing the same hack license is rejected (400)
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
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_live_bekmans_lookup_endpoints_omit_internal_ids_and_reconcile(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    ops_user = _make_user("ops_dr_lookup", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # 1. Service & JSON/HTMX medallion lookup omit driver_id and owner_id
        med_data = lookup_medallion_drivers("4d97")
        assert med_data["found"] is True
        assert med_data["active_count"] == 2
        assert [d["hack_license"] for d in med_data["drivers"]] == ["5261583", "5261584"]
        assert "owner_id" not in med_data
        for d in med_data["drivers"]:
            assert "driver_id" not in d

        med_json = client.get(
            reverse("driver_requests:lookup_medallion") + "?medallion=4D97&format=json"
        ).json()
        assert med_json["active_count"] == 2
        assert "owner_id" not in med_json

        med_html = client.get(
            reverse("driver_requests:lookup_medallion") + "?medallion=4D97"
        ).content.decode()
        assert "Jane Existing" in med_html
        assert "Mark for Removal" in med_html
        assert "9601" not in med_html
        assert "96010" not in med_html

        # 2. Driver lookup (existing vs new profile) omits driver_id
        prof_existing = lookup_driver_profile("6016706")
        assert prof_existing["has_bekmans_profile"] is True
        assert prof_existing["full_name"] == "John Switch"
        assert prof_existing["current_medallion"] == "8K10"
        assert "driver_id" not in prof_existing

        prof_new = lookup_driver_profile("7779999")
        assert prof_new["has_bekmans_profile"] is False
        assert "driver_id" not in prof_new

        drv_html_existing = client.get(
            reverse("driver_requests:lookup_driver") + "?hack=6016706"
        ).content.decode()
        assert "Profile Found in Bekman's" in drv_html_existing
        assert "John Switch" in drv_html_existing
        assert "8K10" in drv_html_existing
        assert "9603" not in drv_html_existing

        drv_html_new = client.get(
            reverse("driver_requests:lookup_driver") + "?hack=7779999"
        ).content.decode()
        assert "Not in Bekman's Yet" in drv_html_new

        # 3. Live reconciliation: ADD 5261583 on 4D97 is already active -> Synced; ADD 6016706 -> Pending
        req_synced = DriverChangeRequest.objects.create(
            medallion_no="4D97", request_type="ADD", add_timing="EARLIEST"
        )
        DriverChangeItem.objects.create(
            request=req_synced, action="ADD", hack_license="5261583"
        )
        req_pending = DriverChangeRequest.objects.create(
            medallion_no="4D97", request_type="ADD", add_timing="EARLIEST"
        )
        DriverChangeItem.objects.create(
            request=req_pending, action="ADD", hack_license="6016706"
        )

        enrich_requests_with_live_bekmans([req_synced, req_pending])
        assert req_synced.live_bekmans_driver_count == 2
        assert req_synced.all_items_synced_in_bekmans is True
        assert req_pending.all_items_synced_in_bekmans is False
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_htmx_fulfillment_toggles_mvr_update_ins_and_transition_to_completed(client):
    ops_user = _make_user("ops_dr_toggle", "Operations", modules=["driver_requests"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    req = DriverChangeRequest.objects.create(
        medallion_no="5K22",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        bekmans_active_before=1,
        auto_net_change=1,
        auto_lrc_count=2,
        bekmans_done=True,
        bekmans_override=True,
        submitted_by=ops_user,
    )
    DriverChangeItem.objects.create(
        request=req, action=DriverChangeItem.Action.ADD, hack_license="6100100"
    )

    # 0. Manual Bekman's toggle & legacy HIC toggle are rejected cleanly
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "bekmans"}),
        {"value": "0", "tab": "open"},
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "hic"}),
        {"value": "1", "tab": "open"},
    ).status_code == 400

    # Zero HIC references on dashboard HTML or CSV export
    dash_html = client.get(reverse("driver_requests:dashboard") + "?tab=open").content.decode()
    assert "HIC" not in dash_html
    assert "Pending INS / Charged" in dash_html
    assert "Missing INS" in dash_html
    csv_text = client.get(reverse("driver_requests:export") + "?tab=open").content.decode()
    assert "HIC" not in csv_text
    assert ",INS," in csv_text

    # 1. Inline MVR Paid HTMX update persists and writes AuditLog
    resp_mvr = client.post(
        reverse("driver_requests:update_mvr", kwargs={"pk": req.pk}),
        {"mvr_payment_status": "Credit Card", "tab": "open"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_mvr.status_code == 200
    req.refresh_from_db()
    assert req.mvr_payment_status == "Credit Card"
    assert AuditLog.objects.filter(
        module="driver_requests",
        record_id=str(req.pk),
        action="DRIVER_REQUEST_MVR_UPDATED",
    ).exists()

    # 2. Curb & Charged toggles return updated <tr> + OOB KPI strip and stay in Open Queue
    for step in ("curb", "charged"):
        resp_step = client.post(
            reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": step}),
            {"value": "1", "tab": "open"},
            HTTP_HX_REQUEST="true",
        )
        assert resp_step.status_code == 200
        html = resp_step.content.decode()
        assert f'id="dr-row-{req.pk}"' in html
        assert 'id="dr-kpi-strip"' in html
        assert 'hx-swap-oob="true"' in html

    req.refresh_from_db()
    assert req.curb_done is True
    assert req.curb_done_by == ops_user
    assert req.curb_done_at is not None
    assert req.charged_done is True
    assert req.ins_done is False
    assert req.completed_at is None
    assert req.is_open is True

    # 3. INS toggle completes the 4th step, stamps completed_at, and removes <tr> from Live Queue
    resp_ins = client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "ins"}),
        {"value": "1", "tab": "open"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_ins.status_code == 200
    html_ins = resp_ins.content.decode()
    assert f'id="dr-row-{req.pk}"' not in html_ins
    assert 'id="dr-kpi-strip"' in html_ins

    req.refresh_from_db()
    assert req.ins_done is True
    assert req.is_completed is True
    assert req.completed_at is not None
    assert req.is_open is False
    assert AuditLog.objects.filter(
        module="driver_requests",
        record_id=str(req.pk),
        action="DRIVER_REQUEST_STEP_TOGGLED",
    ).count() == 3

    # Verify it disappeared from ?tab=open and appears on ?tab=completed
    open_html = client.get(reverse("driver_requests:dashboard") + "?tab=open").content.decode()
    comp_html = client.get(reverse("driver_requests:dashboard") + "?tab=completed").content.decode()
    assert f'id="dr-row-{req.pk}"' not in open_html
    assert f'id="dr-row-{req.pk}"' in comp_html

    # Unchecking INS on Completed tab clears completed_at and moves it back to Open Queue
    resp_reopen = client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "ins"}),
        {"value": "0", "tab": "completed"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_reopen.status_code == 200
    req.refresh_from_db()
    assert req.completed_at is None
    assert req.is_open is True


@pytest.mark.django_db
def test_admin_overrides_rbac_cancel_delete_and_csv_sanitization(client):
    no_access = _make_user("ops_no_dr", "Operations", modules=[])
    ro_user = _make_user("ro_dr", "Read-Only", modules=["driver_requests"])
    ops_user = _make_user("ops_dr_rbac", "Operations", modules=["driver_requests"])
    admin = _make_user("admin_dr_rbac", "Admin")

    req = DriverChangeRequest.objects.create(
        medallion_no="6M33",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        bekmans_active_before=1,
        auto_net_change=1,
        auto_lrc_count=2,
        notes="=Formula Note",
    )
    DriverChangeItem.objects.create(
        request=req, action=DriverChangeItem.Action.ADD, hack_license="6200200"
    )

    # 1. Unauthorized staff without driver_requests module -> 403 everywhere, no sidebar link
    assert client.login(username=no_access.username, password="StrongPass#2026!")
    assert reverse("driver_requests:dashboard") not in client.get("/ops/").content.decode()
    assert client.get(reverse("driver_requests:dashboard")).status_code == 403
    assert client.get(reverse("driver_requests:new")).status_code == 403
    assert client.get(reverse("driver_requests:export")).status_code == 403
    assert client.get(reverse("driver_requests:lookup_medallion") + "?medallion=6M33").status_code == 403
    assert client.get(reverse("driver_requests:lookup_driver") + "?hack=6200200").status_code == 403

    # 2. Read-Only WITH driver_requests -> 200 on read & CSV, 403 on all mutations
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    assert client.get(reverse("driver_requests:dashboard")).status_code == 200
    csv_resp = client.get(reverse("driver_requests:export") + "?tab=open")
    assert csv_resp.status_code == 200
    assert "'=Formula Note" in csv_resp.content.decode()

    assert client.get(reverse("driver_requests:new")).status_code == 403
    assert client.post(reverse("driver_requests:new"), {"medallion_no": "6M33"}).status_code == 403
    assert client.post(
        reverse("driver_requests:toggle_step", kwargs={"pk": req.pk, "step": "bekmans"})
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:update_mvr", kwargs={"pk": req.pk}),
        {"mvr_payment_status": "Cash"},
    ).status_code == 403
    assert client.post(reverse("driver_requests:cancel", kwargs={"pk": req.pk})).status_code == 403
    assert client.post(reverse("driver_requests:override", kwargs={"pk": req.pk})).status_code == 403
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 403

    # 3. Operations gets 403 on Admin overrides (both dedicated endpoint and posting via /edit/) and delete
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")
    assert client.post(
        reverse("driver_requests:override", kwargs={"pk": req.pk}),
        {"net_change_override": "2", "lrc_count_override": "3"},
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:edit", kwargs={"pk": req.pk}),
        {
            "medallion_no": "6M33",
            "add_hack_license": ["6200200"],
            "add_timing": "EARLIEST",
            "net_change_override": "5",
        },
    ).status_code == 403
    assert client.post(
        reverse("driver_requests:edit", kwargs={"pk": req.pk}),
        {
            "medallion_no": "6M33",
            "add_hack_license": ["6200200"],
            "add_timing": "EARLIEST",
            "bekmans_override": "done",
        },
    ).status_code == 403
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 403

    # 4. Admin sets & clears overrides cleanly
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    resp_ov = client.post(
        reverse("driver_requests:override", kwargs={"pk": req.pk}),
        {
            "net_change_override": "0",
            "lrc_count_override": "4",
            "override_reason": "Driver already left prior week",
        },
    )
    assert resp_ov.status_code == 302
    req.refresh_from_db()
    assert req.has_admin_override is True
    assert req.effective_net_change == 0
    assert req.effective_lrc_count == 4
    assert req.overridden_by == admin
    assert AuditLog.objects.filter(
        module="driver_requests", record_id=str(req.pk), action="DRIVER_REQUEST_OVERRIDDEN"
    ).exists()

    # Clear override reverts to auto values (reconciled live LRC = 0 active on 6M33 + 1 pending add = 1)
    resp_clear = client.post(
        reverse("driver_requests:override", kwargs={"pk": req.pk}),
        {"clear_override": "1"},
    )
    assert resp_clear.status_code == 302
    req.refresh_from_db()
    assert req.has_admin_override is False
    assert req.effective_net_change == 1
    assert req.effective_lrc_count == req.auto_lrc_count
    assert req.effective_lrc_count == 1

    # 5. Admin cannot delete an open request (400), but can cancel then delete it
    assert client.post(reverse("driver_requests:delete", kwargs={"pk": req.pk})).status_code == 400
    assert client.post(reverse("driver_requests:cancel", kwargs={"pk": req.pk})).status_code == 302
    req.refresh_from_db()
    assert req.is_cancelled is True
    assert req.is_open is False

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

    # 1. No open requests -> hidden (All Clear)
    resp_none = client.get("/ops/")
    assert resp_none.status_code == 200
    assert "driver_requests" not in {
        c["key"] for c in resp_none.context["attention_cards"]
    }
    assert 'data-dashboard-state="all-clear"' in resp_none.content.decode()

    # 2. Non-urgent open request -> AMBER card
    req = DriverChangeRequest.objects.create(
        medallion_no="9Z10",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
    )
    resp_amber = client.get("/ops/")
    cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
    assert cards_amber["driver_requests"]["title"] == "Add / Remove Drivers"
    assert cards_amber["driver_requests"]["severity"] == "amber"
    assert cards_amber["driver_requests"]["count"] == 1
    assert cards_amber["driver_requests"]["url"] == reverse("driver_requests:dashboard") + "?tab=open"

    # 3. Urgent open request -> RED card
    req.add_timing = DriverChangeRequest.AddTiming.URGENT
    req.save(update_fields=["add_timing"])
    resp_red = client.get("/ops/")
    cards_red = {c["key"]: c for c in resp_red.context["attention_cards"]}
    assert cards_red["driver_requests"]["severity"] == "red"
    assert any("1 urgent add" in d for d in cards_red["driver_requests"]["details"])

    # 4. Cancelling drops it from /ops/ scorecard cleanly (All Clear)
    req.is_cancelled = True
    req.save(update_fields=["is_cancelled"])
    resp_cancelled = client.get("/ops/")
    assert "driver_requests" not in {
        c["key"] for c in resp_cancelled.context["attention_cards"]
    }
    assert 'data-dashboard-state="all-clear"' in resp_cancelled.content.decode()


@pytest.mark.django_db
def test_auto_reconciliation_add_remove_revert_and_auto_complete(seeded_pos_mirror):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    try:
        # 1. Open ADD request (6016706 onto 4D97) starts bekmans_done=False; Curb/Charged/INS already done
        req_add = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.ADD,
            add_timing=DriverChangeRequest.AddTiming.EARLIEST,
            bekmans_active_before=2,
            auto_net_change=1,
            auto_lrc_count=3,
            curb_done=True,
            charged_done=True,
            ins_done=True,
        )
        DriverChangeItem.objects.create(
            request=req_add, action=DriverChangeItem.Action.ADD, hack_license="6016706"
        )

        # Open REMOVE request (5261583 off 4D97) starts bekmans_done=False (not yet complete on other steps)
        req_rem = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
            bekmans_active_before=2,
            auto_net_change=-1,
            auto_lrc_count=1,
        )
        DriverChangeItem.objects.create(
            request=req_rem, action=DriverChangeItem.Action.REMOVE, hack_license="5261583"
        )

        # Before Bekman's changes: both stay bekmans_done=False
        reconcile_open_driver_requests()
        req_add.refresh_from_db()
        req_rem.refresh_from_db()
        assert req_add.bekmans_done is False
        assert req_add.completed_at is None
        assert req_rem.bekmans_done is False

        # 2. Simulate Bekman's adding 6016706 to 4D97 (status_id=1) & archiving 5261583 (status_id=2)
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET medallion_no = '4D97', status_id = 1 WHERE driver_id = 9603;"
            )
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET status_id = 2 WHERE driver_id = 9601;"
            )
        seeded_pos_mirror.commit()

        res = reconcile_open_driver_requests()
        assert res["skipped"] is False
        assert res["auto_completed"] == 1

        req_add.refresh_from_db()
        req_rem.refresh_from_db()
        # req_add had Curb/Charged/INS already done -> auto-reconciles AND auto-completes!
        assert req_add.bekmans_done is True
        assert req_add.bekmans_done_at is not None
        assert req_add.completed_at is not None
        assert req_add.is_completed is True
        assert AuditLog.objects.filter(
            module="driver_requests",
            record_id=str(req_add.pk),
            action="DRIVER_REQUEST_BEKMANS_AUTO_RECONCILED",
        ).exists()
        assert AuditLog.objects.filter(
            module="driver_requests",
            record_id=str(req_add.pk),
            action="DRIVER_REQUEST_AUTO_COMPLETED",
        ).exists()

        # req_rem auto-reconciled Bekman's, still open waiting for Curb/Charged/INS
        assert req_rem.bekmans_done is True
        assert req_rem.completed_at is None

        # 3. Revert 5261583 back to active on 4D97 before req_rem is completed -> bekmans_done reverts to False
        #    Meanwhile remove 6016706 from 4D97 -> req_add is FROZEN (completed_at set) and MUST stay completed!
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET status_id = 0 WHERE driver_id = 9601;"
            )
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET status_id = 2 WHERE driver_id = 9603;"
            )
        seeded_pos_mirror.commit()

        reconcile_open_driver_requests()
        req_rem.refresh_from_db()
        req_add.refresh_from_db()

        assert req_rem.bekmans_done is False
        assert req_rem.bekmans_done_at is None
        assert AuditLog.objects.filter(
            module="driver_requests",
            record_id=str(req_rem.pk),
            action="DRIVER_REQUEST_BEKMANS_RECONCILE_REVERTED",
        ).exists()

        # Frozen completed request MUST remain untouched
        assert req_add.bekmans_done is True
        assert req_add.completed_at is not None
        assert req_add.is_completed is True
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_empty_mirror_safety_guard_prevents_false_remove_reconciliation(seeded_pos_mirror):
    # Temporarily clear all active drivers from pos_drivers (simulating empty/uninitialized mirror)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE status_id IN (0, 1);")
    seeded_pos_mirror.commit()

    try:
        req_rem = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.REMOVE,
            remove_timing=DriverChangeRequest.RemoveTiming.IMMEDIATE,
            bekmans_active_before=2,
            auto_net_change=-1,
            auto_lrc_count=1,
        )
        DriverChangeItem.objects.create(
            request=req_rem, action=DriverChangeItem.Action.REMOVE, hack_license="5261583"
        )

        res = reconcile_open_driver_requests()
        assert res["skipped"] is True
        req_rem.refresh_from_db()
        assert req_rem.bekmans_done is False
        assert req_rem.auto_lrc_count == 1
    finally:
        seed_mock_pos(seeded_pos_mirror)


@pytest.mark.django_db
def test_live_lrc_reconciliation_and_admin_bekmans_override_protection(
    client, seeded_pos_mirror
):
    _seed_driver_requests_mirror(seeded_pos_mirror)
    admin = _make_user("admin_dr_bek_ov", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    try:
        # 4D97 has 2 active drivers (5261583, 5261584); request adds 6016706 -> projected LRC = 3
        req = DriverChangeRequest.objects.create(
            medallion_no="4D97",
            request_type=DriverChangeRequest.RequestType.ADD,
            add_timing=DriverChangeRequest.AddTiming.EARLIEST,
            bekmans_active_before=2,
            auto_net_change=1,
            auto_lrc_count=3,
        )
        DriverChangeItem.objects.create(
            request=req, action=DriverChangeItem.Action.ADD, hack_license="6016706"
        )

        # Another driver (5261584) leaves 4D97 directly in Bekman's -> live_count=1, pending_adds=1 -> auto_lrc_count=2
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_drivers SET status_id = 2 WHERE driver_id = 9602;")
        seeded_pos_mirror.commit()

        reconcile_open_driver_requests()
        req.refresh_from_db()
        assert req.auto_lrc_count == 2
        assert req.effective_lrc_count == 2
        assert req.bekmans_done is False

        # Once 6016706 lands on 4D97 -> live_count=2, pending_adds=0 -> auto_lrc_count stays 2 (no double-count!)
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET medallion_no = '4D97', status_id = 1 WHERE driver_id = 9603;"
            )
        seeded_pos_mirror.commit()

        reconcile_open_driver_requests()
        req.refresh_from_db()
        assert req.auto_lrc_count == 2
        assert req.bekmans_done is True

        # Now move 6016706 off 4D97, then have Admin set bekmans_override=Force Done + lrc_count_override=5
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET medallion_no = '8K10' WHERE driver_id = 9603;"
            )
        seeded_pos_mirror.commit()

        resp_force = client.post(
            reverse("driver_requests:override", kwargs={"pk": req.pk}),
            {
                "bekmans_override": "done",
                "lrc_count_override": "5",
                "override_reason": "Manual exception verified",
            },
        )
        assert resp_force.status_code == 302
        req.refresh_from_db()
        assert req.bekmans_override is True
        assert req.bekmans_done is True
        assert req.bekmans_status_mode == "OVERRIDE_DONE"
        assert req.effective_lrc_count == 5

        # Running reconciliation MUST NOT overwrite Admin's Force Done back to False or lose lrc_count_override
        reconcile_open_driver_requests()
        req.refresh_from_db()
        assert req.bekmans_override is True
        assert req.bekmans_done is True
        assert req.effective_lrc_count == 5

        # Admin resets bekmans_override to Auto (None) -> reconciliation immediately flips bekmans_done to False
        resp_auto = client.post(
            reverse("driver_requests:override", kwargs={"pk": req.pk}),
            {
                "bekmans_override": "auto",
                "lrc_count_override": "",
                "override_reason": "",
            },
        )
        assert resp_auto.status_code == 302
        req.refresh_from_db()
        assert req.bekmans_override is None
        assert req.bekmans_done is False
        assert req.bekmans_status_mode == "AUTO_WAITING"
        assert req.effective_lrc_count == 2
    finally:
        _cleanup_driver_requests_mirror(seeded_pos_mirror)
