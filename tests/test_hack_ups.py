from datetime import date, timedelta

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.hack_ups.models import HackUpVehicle, VehicleModel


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
        ["hack_ups", "contracts", "driver_audit", "savings", "balances", "check_ins", "driver_requests", "sms"]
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


@pytest.mark.django_db
def test_blank_medallion_allowed_active_duplicates_flagged_and_no_agent_or_reserved_tlc(
    client, seeded_pos_mirror
):
    admin = _make_user("admin_hack_dup", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    unassigned = HackUpVehicle.objects.create(
        medallion_no="",
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_year=2025,
        vehicle_model="SIENNA",
        ordered=True,
        ordered_date=date(2026, 4, 1),
    )
    dup_a = HackUpVehicle.objects.create(
        medallion_no=" 1a32 ",
        vin=" 4t1b11hk7pu100001 ",
        vehicle_year=2025,
        vehicle_model="SIENNA",
    )
    dup_b = HackUpVehicle.objects.create(
        medallion_no="1A32",
        vin="4T1B11HK7PU100002",
        vehicle_year=2025,
        vehicle_model="RAV 4",
    )
    assert unassigned.medallion_no == ""
    assert dup_a.medallion_no == "1A32"
    assert dup_a.vin == "4T1B11HK7PU100001"
    assert dup_b.medallion_no == "1A32"

    resp = client.get(reverse("hack_ups:dashboard"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Unassigned" in body
    assert "Duplicate" in body

    # Base page includes self-hosted HTMX + CSRF wiring
    assert "htmx.min.js" in body
    assert "htmx:configRequest" in body
    assert 'meta name="csrf-token"' in body

    # Agent & Reserved TLC License completely removed from board, form, and CSV
    assert "All Agents" not in body
    assert "Reserved TLC" not in body
    assert "reserved_tlc_license" not in body

    create_body = client.get(reverse("hack_ups:create")).content.decode()
    assert 'name="agent"' not in create_body
    assert 'name="reserved_tlc_license"' not in create_body

    csv_body = client.get(reverse("hack_ups:export") + "?tab=active").content.decode()
    header_line = csv_body.splitlines()[0]
    assert "Agent" not in header_line
    assert "Reserved TLC License" not in header_line

    rows_by_pk = {r["vehicle"].pk: r for r in resp.context["active_rows"]}
    assert rows_by_pk[unassigned.pk]["is_duplicate"] is False
    assert rows_by_pk[dup_a.pk]["is_duplicate"] is True
    assert rows_by_pk[dup_b.pk]["is_duplicate"] is True


@pytest.mark.django_db
def test_stage_info_priority_tiers_and_days_to_hack_up_calculations():
    today = date(2026, 6, 15)

    v1 = HackUpVehicle(
        hack_up=True,
        reserved=False,
        delivered_or_rehack=True,
        delivered_or_rehack_date=date(2026, 6, 1),
        hack_up_date=date(2026, 6, 11),
    )
    assert v1.get_stage_info(as_of=today) == (1.0, "On-Site + Not Reserved", "emerald")
    assert v1.get_days_to_hack_up(as_of=today) == 10

    v2 = HackUpVehicle(hack_up=True, reserved=True)
    assert v2.get_stage_info(as_of=today) == (2.0, "On-Site + Reserved", "cyan")

    v3 = HackUpVehicle(
        tlc_appt_date=today - timedelta(days=3),
        delivered_or_rehack=True,
        delivered_or_rehack_date=today - timedelta(days=14),
        hack_up=False,
    )
    assert v3.get_stage_info(as_of=today) == (3.0, "Appt Passed + Not Completed", "red")
    assert v3.get_time_to_tlc(as_of=today) == -3
    assert v3.get_days_to_hack_up(as_of=today) == 14

    v35 = HackUpVehicle(tlc_appt_date=today + timedelta(days=5), reserved=False)
    assert v35.get_stage_info(as_of=today) == (3.5, "Appt Upcoming + Unreserved", "amber")
    assert v35.get_time_to_tlc(as_of=today) == 5

    v4_future = HackUpVehicle(tlc_appt_date=today + timedelta(days=2), reserved=True)
    v4_today = HackUpVehicle(tlc_appt_date=today, reserved=True)
    assert v4_future.get_stage_info(as_of=today) == (4.0, "Appt Upcoming + Reserved", "blue")
    assert v4_today.get_stage_info(as_of=today) == (4.0, "Appt Upcoming + Reserved", "blue")

    v5 = HackUpVehicle(tlc_appt_date=today, reserved=False)
    assert v5.get_stage_info(as_of=today) == (5.0, "Appt Today + Unreserved", "amber")
    assert v5.get_time_to_tlc(as_of=today) == 0

    v6 = HackUpVehicle(ordered=True)
    assert v6.get_stage_info(as_of=today) == (6.0, "In Pipeline", "gray")
    assert v6.get_days_to_hack_up(as_of=today) is None

    v7 = HackUpVehicle(leased=True, hack_up=True, reserved=True)
    assert v7.get_stage_info(as_of=today) == (7.0, "Leased", "slate")


@pytest.mark.django_db
def test_htmx_button_toggles_leased_confirm_oob_kpis_and_row_removal(client, seeded_pos_mirror):
    ops = _make_user("ops_hack_toggle", "Operations", modules=["hack_ups"])
    assert client.login(username=ops.username, password="StrongPass#2026!")

    today = timezone.localdate()
    vehicle = HackUpVehicle.objects.create(
        medallion_no="4H12",
        vehicle_year=2025,
        vehicle_model="SIENNA",
        delivered_or_rehack=True,
        delivered_or_rehack_date=today - timedelta(days=7),
    )

    # 1. Board renders server-driven <button type="button"> toggles (not native checkboxes)
    dash_html = client.get(reverse("hack_ups:dashboard")).content.decode()
    assert f'id="hackup-row-{vehicle.pk}"' in dash_html
    assert 'type="checkbox"' not in dash_html
    assert 'data-milestone-btn="hack_up"' in dash_html
    assert 'data-milestone-btn="leased"' in dash_html
    assert f'hx-target="#hackup-row-{vehicle.pk}"' in dash_html
    assert 'hx-swap="outerHTML"' in dash_html
    assert 'hx-disabled-elt="this"' in dash_html
    assert 'hx-confirm="Mark this vehicle as Leased?' in dash_html
    toggle_url = reverse(
        "hack_ups:toggle_milestone",
        kwargs={"pk": vehicle.pk, "milestone": "hack_up"},
    )
    assert f'hx-post="{toggle_url}"' in dash_html

    # 2. Toggle hack_up ON -> stamps today's date, swaps updated <tr> + OOB KPI strip
    resp_on = client.post(
        toggle_url,
        {"value": "1", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_on.status_code == 200
    vehicle.refresh_from_db()
    assert vehicle.hack_up is True
    assert vehicle.hack_up_date == today
    assert vehicle.updated_by == ops
    html_on = resp_on.content.decode()
    assert f'id="hackup-row-{vehicle.pk}"' in html_on
    assert "On-Site + Not Reserved" in html_on
    assert "7d" in html_on
    assert 'id="hackups-kpi-strip"' in html_on
    assert 'hx-swap-oob="true"' in html_on

    # 3. Toggle hack_up OFF -> clears hack_up_date, reverts Stage to In Pipeline
    resp_off = client.post(
        toggle_url,
        {"value": "0", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_off.status_code == 200
    vehicle.refresh_from_db()
    assert vehicle.hack_up is False
    assert vehicle.hack_up_date is None
    assert "In Pipeline" in resp_off.content.decode()

    # 4. Toggle leased ON from Active tab -> persists leased=True, removes <tr> from Active, updates KPI OOB
    leased_url = reverse(
        "hack_ups:toggle_milestone",
        kwargs={"pk": vehicle.pk, "milestone": "leased"},
    )
    resp_leased = client.post(
        leased_url,
        {"value": "1", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_leased.status_code == 200
    vehicle.refresh_from_db()
    assert vehicle.leased is True
    assert vehicle.leased_date == today
    html_leased = resp_leased.content.decode()
    assert f'id="hackup-row-{vehicle.pk}"' not in html_leased
    assert 'id="hackups-kpi-strip"' in html_leased
    assert 'id="hackups-active-count"' in html_leased
    assert 'id="hackups-leased-count"' in html_leased

    assert AuditLog.objects.filter(
        module="hack_ups",
        record_id=str(vehicle.pk),
        action="HACK_UP_MILESTONE_TOGGLED",
        actor=ops,
    ).count() == 3


@pytest.mark.django_db
def test_hack_ups_rbac_for_readonly_operations_no_access_and_admin(client, seeded_pos_mirror):
    no_access = _make_user("ops_no_hackups", "Operations", modules=[])
    ro_user = _make_user("ro_hackups", "Read-Only", modules=["hack_ups"])
    ops_user = _make_user("ops_hackups", "Operations", modules=["hack_ups"])
    admin = _make_user("admin_hackups", "Admin")

    vehicle = HackUpVehicle.objects.create(
        medallion_no="8R01",
        notes="=SUM(1,2) test note",
    )

    # 1. Non-admin without hack_ups module -> 403 everywhere, no sidebar link
    assert client.login(username=no_access.username, password="StrongPass#2026!")
    assert reverse("hack_ups:dashboard") not in client.get("/ops/").content.decode()
    assert client.get(reverse("hack_ups:dashboard")).status_code == 403
    assert client.get(reverse("hack_ups:export")).status_code == 403
    assert client.get(reverse("hack_ups:create")).status_code == 403
    assert client.get(reverse("hack_ups:edit", kwargs={"pk": vehicle.pk})).status_code == 403
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": vehicle.pk, "milestone": "ordered"}),
        {"value": "1"},
    ).status_code == 403
    assert client.post(reverse("hack_ups:delete", kwargs={"pk": vehicle.pk})).status_code == 403

    # 2. Read-Only WITH hack_ups -> 200 on dashboard & CSV export, 403 on mutations
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    assert client.get(reverse("hack_ups:dashboard")).status_code == 200
    csv_resp = client.get(reverse("hack_ups:export") + "?tab=active")
    assert csv_resp.status_code == 200
    assert "'=SUM(1,2) test note" in csv_resp.content.decode()
    assert client.get(reverse("hack_ups:create")).status_code == 403
    assert client.post(reverse("hack_ups:create"), {"hack_type": "New Car"}).status_code == 403
    assert client.get(reverse("hack_ups:edit", kwargs={"pk": vehicle.pk})).status_code == 403
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": vehicle.pk, "milestone": "ordered"}),
        {"value": "1"},
    ).status_code == 403
    assert client.post(reverse("hack_ups:delete", kwargs={"pk": vehicle.pk})).status_code == 403

    # 3. Operations WITH hack_ups -> can create, edit, toggle, inline-edit TLC appt; 403 on delete
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")
    create_resp = client.post(
        reverse("hack_ups:create"),
        {
            "medallion_no": "9T99",
            "hack_type": "New Car",
            "vehicle_type": "HYB",
            "vehicle_year": "2025",
            "vehicle_model": "RAV 4",
            "ordered": "on",
        },
    )
    assert create_resp.status_code == 302
    created = HackUpVehicle.objects.get(medallion_no="9T99")
    assert created.ordered is True
    assert created.ordered_date == timezone.localdate()
    assert AuditLog.objects.filter(
        module="hack_ups", record_id=str(created.pk), action="HACK_UP_CREATED"
    ).exists()

    edit_resp = client.post(
        reverse("hack_ups:edit", kwargs={"pk": created.pk}),
        {
            "medallion_no": "9T99",
            "hack_type": "New Car",
            "vehicle_type": "HYB",
            "vehicle_year": "2025",
            "vehicle_model": "RAV 4",
            "ordered": "on",
            "ordered_date": "2026-01-10",
            "notes": "Updated by ops",
        },
    )
    assert edit_resp.status_code == 302
    created.refresh_from_db()
    assert created.ordered_date == date(2026, 1, 10)
    assert created.notes == "Updated by ops"

    # Inline HTMX TLC Appt update works for EDIT, updates DB + AuditLog + OOB KPIs, and is 403 for READ_ONLY
    appt_url = reverse("hack_ups:update_tlc_appt", kwargs={"pk": created.pk})
    appt_resp = client.post(
        appt_url,
        {"tlc_appt_date": "2026-05-20", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert appt_resp.status_code == 200
    created.refresh_from_db()
    assert created.tlc_appt_date == date(2026, 5, 20)
    assert 'id="hackups-kpi-strip"' in appt_resp.content.decode()
    assert AuditLog.objects.filter(
        module="hack_ups", record_id=str(created.pk), action="HACK_UP_TLC_APPT_UPDATED"
    ).exists()
    assert client.post(appt_url, {"tlc_appt_date": "bad-date"}).status_code == 400

    # Re-Hack excludes Ord & Del and calculates Days from rehack_start_date
    rehack_resp = client.post(
        reverse("hack_ups:create"),
        {
            "medallion_no": "9R11",
            "hack_type": "Re-Hack",
            "vehicle_type": "WAV",
            "vehicle_year": "2025",
            "vehicle_model": "SIENNA",
            "rehack_start_date": "2026-04-01",
            "ordered": "on",
            "delivered_or_rehack": "on",
        },
    )
    assert rehack_resp.status_code == 302
    rehack = HackUpVehicle.objects.get(medallion_no="9R11")
    assert rehack.ordered is False
    assert rehack.delivered_or_rehack is False
    assert rehack.rehack_start_date == date(2026, 4, 1)
    assert rehack.get_days_to_hack_up(as_of=date(2026, 4, 15)) == 14
    rehack.hack_up = True
    rehack.hack_up_date = date(2026, 4, 10)
    assert rehack.get_days_to_hack_up(as_of=date(2026, 4, 15)) == 9
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": rehack.pk, "milestone": "ordered"}),
        {"value": "1"},
    ).status_code == 400
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": rehack.pk, "milestone": "delivered_or_rehack"}),
        {"value": "1"},
    ).status_code == 400
    # Other milestones (e.g. paint) still toggle normally on Re-Hack
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": rehack.pk, "milestone": "paint"}),
        {"value": "1"},
        HTTP_HX_REQUEST="true",
    ).status_code == 200
    rehack.refresh_from_db()
    assert rehack.paint is True

    # Read-Only blocked from inline TLC Appt update
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    assert client.post(appt_url, {"tlc_appt_date": "2026-06-01"}).status_code == 403
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    assert client.post(reverse("hack_ups:delete", kwargs={"pk": created.pk})).status_code == 403

    # 4. Admin -> automatic access + can delete with AuditLog snapshot
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.get(reverse("hack_ups:dashboard")).status_code == 200
    del_resp = client.post(reverse("hack_ups:delete", kwargs={"pk": created.pk}))
    assert del_resp.status_code == 302
    assert not HackUpVehicle.objects.filter(pk=created.pk).exists()
    assert AuditLog.objects.filter(
        module="hack_ups", record_id=str(created.pk), action="HACK_UP_DELETED"
    ).exists()


@pytest.mark.django_db
def test_ops_scorecard_shows_hack_ups_card_only_for_overdue_or_onsite_unreserved(
    client, seeded_pos_mirror
):
    ops_hack = _make_user("ops_hack_scorecard", "Operations", modules=["hack_ups"])
    assert client.login(username=ops_hack.username, password="StrongPass#2026!")
    today = timezone.localdate()

    # 1. Only In-Pipeline, On-Site Reserved, and Leased vehicles -> card hidden (All Clear)
    HackUpVehicle.objects.create(medallion_no="1P01", ordered=True)
    HackUpVehicle.objects.create(medallion_no="1P02", hack_up=True, reserved=True)
    HackUpVehicle.objects.create(medallion_no="1P03", leased=True)

    resp_clear = client.get("/ops/")
    assert resp_clear.status_code == 200
    cards_clear = {c["key"]: c for c in resp_clear.context["attention_cards"]}
    assert "hack_ups" not in cards_clear
    assert 'data-dashboard-state="all-clear"' in resp_clear.content.decode()

    # 2. Add 1 On-Site Unreserved vehicle -> amber card with count=1
    onsite_v = HackUpVehicle.objects.create(
        medallion_no="1R01", hack_up=True, reserved=False
    )
    resp_amber = client.get("/ops/")
    cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
    assert cards_amber["hack_ups"]["severity"] == "amber"
    assert cards_amber["hack_ups"]["count"] == 1
    assert cards_amber["hack_ups"]["url"] == reverse("hack_ups:dashboard") + "?tab=active"
    assert cards_amber["hack_ups"]["details"] == ["1 On-Site Ready & Unreserved"]

    # 3. Add 1 Overdue TLC Appt vehicle -> red card with count=2 and both detail lines
    HackUpVehicle.objects.create(
        medallion_no="1O01",
        hack_up=False,
        tlc_appt_date=today - timedelta(days=2),
    )
    resp_red = client.get("/ops/")
    cards_red = {c["key"]: c for c in resp_red.context["attention_cards"]}
    assert cards_red["hack_ups"]["severity"] == "red"
    assert cards_red["hack_ups"]["count"] == 2
    assert "1 Overdue TLC Appt" in cards_red["hack_ups"]["details"]
    assert "1 On-Site Ready & Unreserved" in cards_red["hack_ups"]["details"]

    onsite_v.toggle_milestone("reserved", True)
    resp_after = client.get("/ops/")
    assert {c["key"]: c for c in resp_after.context["attention_cards"]}["hack_ups"]["count"] == 1


@pytest.mark.django_db
def test_admin_vehicle_models_settings_crud_inactive_preservation_and_rbac(
    client, seeded_pos_mirror
):
    admin = _make_user("admin_vmodels", "Admin")
    ops = _make_user("ops_vmodels", "Operations", modules=["hack_ups"])
    ro = _make_user("ro_vmodels", "Read-Only", modules=["hack_ups"])

    # 1. Seeded 7 default models exist and populate /ops/hack-ups/create/ dropdown
    seeded_names = set(VehicleModel.objects.values_list("name", flat=True))
    assert {"SIENNA", "RAV 4", "TRANSIT", "ESCAPE", "NV200", "CAMRY", "PRIUS"}.issubset(
        seeded_names
    )

    assert client.login(username=admin.username, password="StrongPass#2026!")
    create_page = client.get(reverse("hack_ups:create")).content.decode()
    for name in ("SIENNA", "RAV 4", "TRANSIT", "PRIUS"):
        assert f'value="{name}"' in create_page

    # Settings nav includes Vehicle Models tab
    settings_resp = client.get(reverse("hack_ups_settings:list"))
    assert settings_resp.status_code == 200
    settings_body = settings_resp.content.decode()
    assert 'data-settings-nav="true"' in settings_body
    assert "Vehicle Models" in settings_body

    # 2. Admin adds a new model (HIGHLANDER) -> normalized uppercase & appears in Hack Ups create dropdown
    add_resp = client.post(
        reverse("hack_ups_settings:create"),
        {"name": " highlander ", "sort_order": "80"},
    )
    assert add_resp.status_code == 302
    highlander = VehicleModel.objects.get(name="HIGHLANDER")
    assert highlander.sort_order == 80
    assert highlander.is_active is True
    assert 'value="HIGHLANDER"' in client.get(reverse("hack_ups:create")).content.decode()

    # 3. Assign HIGHLANDER to a HackUpVehicle -> deletion must be BLOCKED
    car = HackUpVehicle.objects.create(
        medallion_no="5V01",
        vehicle_year=2026,
        vehicle_model="HIGHLANDER",
    )
    blocked_del = client.post(
        reverse("hack_ups_settings:delete", kwargs={"pk": highlander.pk}),
        follow=True,
    )
    assert VehicleModel.objects.filter(pk=highlander.pk).exists()
    assert "deactivate it instead" in blocked_del.content.decode().lower()

    # 4. Deactivate HIGHLANDER -> hidden from create dropdown, preserved as "(Inactive)" on edit form
    toggle_resp = client.post(
        reverse("hack_ups_settings:toggle", kwargs={"pk": highlander.pk})
    )
    assert toggle_resp.status_code == 302
    highlander.refresh_from_db()
    assert highlander.is_active is False

    assert 'value="HIGHLANDER"' not in client.get(reverse("hack_ups:create")).content.decode()

    edit_page = client.get(reverse("hack_ups:edit", kwargs={"pk": car.pk})).content.decode()
    assert "HIGHLANDER (Inactive)" in edit_page

    # Saving the vehicle preserves HIGHLANDER cleanly without failing validation
    save_inactive = client.post(
        reverse("hack_ups:edit", kwargs={"pk": car.pk}),
        {
            "medallion_no": "5V01",
            "hack_type": "New Car",
            "vehicle_type": "WAV",
            "vehicle_year": "2026",
            "vehicle_model": "HIGHLANDER",
            "notes": "Still keeping deactivated model",
        },
    )
    assert save_inactive.status_code == 302
    car.refresh_from_db()
    assert car.vehicle_model == "HIGHLANDER"

    # 5. Rename HIGHLANDER -> HIGHLANDER HYB cascades to existing HackUpVehicle
    rename_resp = client.post(
        reverse("hack_ups_settings:edit", kwargs={"pk": highlander.pk}),
        {"name": "HIGHLANDER HYB", "sort_order": "85"},
    )
    assert rename_resp.status_code == 302
    highlander.refresh_from_db()
    car.refresh_from_db()
    assert highlander.name == "HIGHLANDER HYB"
    assert car.vehicle_model == "HIGHLANDER HYB"

    # 6. Admin can delete an unused model cleanly
    unused = VehicleModel.objects.create(name="TEMP MODEL", sort_order=99)
    del_unused = client.post(
        reverse("hack_ups_settings:delete", kwargs={"pk": unused.pk})
    )
    assert del_unused.status_code == 302
    assert not VehicleModel.objects.filter(pk=unused.pk).exists()

    # Audit logs recorded
    assert AuditLog.objects.filter(module="hack_ups", action="VEHICLE_MODEL_CREATED").exists()
    assert AuditLog.objects.filter(module="hack_ups", action="VEHICLE_MODEL_TOGGLED").exists()
    assert AuditLog.objects.filter(module="hack_ups", action="VEHICLE_MODEL_UPDATED").exists()
    assert AuditLog.objects.filter(module="hack_ups", action="VEHICLE_MODEL_DELETED").exists()

    # 7. Operations & Read-Only receive 403 on all /ops/settings/vehicle-models/ routes
    for non_admin in (ops, ro):
        client.logout()
        assert client.login(username=non_admin.username, password="StrongPass#2026!")
        assert client.get(reverse("hack_ups_settings:list")).status_code == 403
        assert client.post(reverse("hack_ups_settings:create"), {"name": "X"}).status_code == 403
        assert client.get(reverse("hack_ups_settings:edit", kwargs={"pk": highlander.pk})).status_code == 403
        assert client.post(reverse("hack_ups_settings:toggle", kwargs={"pk": highlander.pk})).status_code == 403
        assert client.post(reverse("hack_ups_settings:delete", kwargs={"pk": highlander.pk})).status_code == 403


@pytest.mark.django_db
def test_hack_up_admin_settings_and_rbac(client):
    from apps.hack_ups.models import HackUpSettings

    admin = _make_user("hu_settings_admin", "Admin")
    ops = _make_user("hu_settings_ops", "Operations", modules=["hack_ups"])

    client.force_login(ops)
    assert client.get(reverse("hack_up_admin_settings")).status_code == 403
    assert client.post(reverse("hack_up_admin_settings"), {}).status_code == 403

    client.force_login(admin)
    resp_get = client.get(reverse("hack_up_admin_settings"))
    assert resp_get.status_code == 200
    assert "Hack Ups Settings" in resp_get.content.decode("utf-8")

    resp_post = client.post(
        reverse("hack_up_admin_settings"),
        {
            "default_hack_type": "Re-Hack",
            "default_vehicle_type": "HYB",
            "notes": "Updated workflow defaults",
        },
        follow=True,
    )
    assert resp_post.status_code == 200
    cfg = HackUpSettings.get_solo()
    assert cfg.auto_notify_tif_on_wav_complete is False
    assert cfg.default_hack_type == "Re-Hack"
    assert cfg.default_vehicle_type == "HYB"
    assert AuditLog.objects.filter(
        module="hack_ups", action="HACK_UP_SETTINGS_UPDATED", actor=admin
    ).exists()


@pytest.mark.django_db
def test_hack_ups_workbook_preloader_idempotent_qml_only_and_suppresses_tif_alerts(
    client, tmp_path
):
    from unittest.mock import patch

    from django.core.management import call_command
    from openpyxl import Workbook

    from apps.hack_ups.importers import import_hack_ups_workbook

    wb = Workbook()
    # Sheet 1: Vehicles (must be skipped)
    ws_veh = wb.active
    ws_veh.title = "Vehicles"
    ws_veh.append(["Ignored Sheet Row"])

    # Sheet 2: TLC Appts Live (header on row 2, data row 3+)
    ws = wb.create_sheet("TLC Appts Live")
    ws.append(["Banner Row"])
    headers = [f"H{i}" for i in range(32)]
    headers[25] = "HACK UP "
    ws.append(headers)

    def _make_row(
        *,
        agent="QML",
        med="9H01",
        hack_type="New Car",
        old_med="",
        notes="Priority build",
        tlc_appt=date(2026, 6, 15),
        vtype="WAV",
        vin="5TDKRKEC1PS900001",
        year=2025,
        model="SIENNA",
        ordered=True,
        ordered_date=date(2026, 5, 1),
        delivered=True,
        deliv_date=date(2026, 5, 10),
        hack_up_done=False,
        hack_up_date=None,
        leased=False,
        leased_date=None,
        reserved_lic="",
    ):
        r = [None] * 32
        r[0] = agent
        r[1] = med
        r[2] = hack_type
        r[3] = old_med
        r[4] = notes
        r[5] = tlc_appt
        r[7] = vtype
        r[8] = vin
        r[9] = year
        r[10] = model
        r[11] = ordered
        r[12] = ordered_date
        r[13] = delivered
        r[14] = deliv_date
        r[15] = True  # upholstery
        r[16] = True  # paint
        r[17] = True  # metro
        r[18] = False  # camera
        r[19] = True  # insured
        r[20] = hack_up_done
        r[21] = bool(reserved_lic)
        r[22] = leased
        r[23] = reserved_lic
        r[24] = date(2026, 5, 11)
        r[29] = hack_up_date
        r[31] = leased_date
        return r

    # Active QML row with reserved TLC license
    ws.append(
        _make_row(
            agent="QML",
            med="9H01",
            vtype="WAV",
            vin="5TDKRKEC1PS900001",
            reserved_lic="TLC9988",
            hack_up_done=False,
        )
    )
    # Historical completed & leased QML row
    ws.append(
        _make_row(
            agent="QML",
            med="9H02",
            hack_type="Re-Hack",
            vtype="HYB",
            vin="4T1B11HK1PU900002",
            model="CAMRY",
            hack_up_done=True,
            hack_up_date=date(2026, 4, 20),
            leased=True,
            leased_date=date(2026, 4, 25),
        )
    )
    # QML row without VIN (dedup by medallion+hack_type+ordered_date)
    ws.append(
        _make_row(
            agent="QML",
            med="9H03",
            vin="",
            ordered_date=date(2026, 5, 2),
        )
    )
    # SEP agent row (excluded unless include_all_agents=True)
    ws.append(
        _make_row(
            agent="SEP",
            med="9S01",
            vin="5TDKRKEC1PS999999",
        )
    )
    # Blank MED row (must be skipped)
    ws.append([None] * 32)

    wb_path = tmp_path / "Hack Ups.xlsx"
    wb.save(wb_path)

    # 1. Dry-run writes 0 rows
    dry = import_hack_ups_workbook(wb_path, dry_run=True)
    assert dry["matched_rows"] == 3
    assert dry["active_rows"] == 2
    assert dry["completed_rows"] == 1
    assert dry["skipped_other_agents"] == 1
    assert dry["skipped_blank_med"] == 1
    assert HackUpVehicle.objects.count() == 0

    # 2. Commit via CLI without triggering historical TIF emails/alerts
    with patch("apps.tif.services.handle_hack_up_completed") as mock_tif_notify:
        call_command("import_hack_ups_workbook", str(wb_path))
        assert mock_tif_notify.call_count == 0

    assert HackUpVehicle.objects.count() == 3
    v1 = HackUpVehicle.objects.get(medallion_no="9H01")
    assert v1.upholstery is True and v1.camera is False and v1.reserved is True
    assert "Reserved TLC License: TLC9988" in v1.notes

    v2 = HackUpVehicle.objects.get(medallion_no="9H02")
    assert v2.hack_type == HackUpVehicle.HackType.RE_HACK
    assert v2.hack_up is True and v2.leased is True and v2.leased_date == date(2026, 4, 25)

    # 3. Re-running is idempotent (0 created, 0 updated, 3 unchanged)
    re_run = import_hack_ups_workbook(wb_path, dry_run=False)
    assert re_run["created"] == 0 and re_run["updated"] == 0 and re_run["unchanged"] == 3

    # 4. --include-sep imports SEP row too
    with_sep = import_hack_ups_workbook(wb_path, include_all_agents=True, dry_run=False)
    assert with_sep["created"] == 1
    assert HackUpVehicle.objects.filter(medallion_no="9S01").exists()

    # 5. Superuser-only RBAC on /ops/hack-ups/import-workbook/
    admin = _make_user("hu_non_su_admin", "Admin")
    client.force_login(admin)
    assert client.get(reverse("hack_ups:import_workbook")).status_code == 403

    su = User.objects.create_superuser("hu_su_importer", "su@qml.test", "StrongPass#2026!")
    su.user_type = User.UserType.STAFF
    su.save(update_fields=["user_type"])
    client.force_login(su)
    assert client.get(reverse("hack_ups:import_workbook")).status_code == 200
    assert "Import Workbook" in client.get(reverse("hack_ups:dashboard")).content.decode("utf-8")

    with open(wb_path, "rb") as fh:
        prev_resp = client.post(
            reverse("hack_ups:import_workbook"),
            {"action": "preview", "workbook": fh},
        )
    assert prev_resp.status_code == 200
    html = prev_resp.content.decode("utf-8")
    assert "Dry-Run Preview" in html
    token = client.session["hack_ups_import_staged_token"]
    commit_resp = client.post(
        reverse("hack_ups:import_workbook"),
        {"action": "commit", "staged_token": token, "include_all_present": "1"},
    )
    assert commit_resp.status_code == 302


