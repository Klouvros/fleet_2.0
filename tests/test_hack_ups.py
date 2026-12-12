from datetime import date, timedelta

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.hack_ups.models import HackUpVehicle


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


@pytest.mark.django_db
def test_blank_medallion_allowed_and_active_duplicate_medallions_flagged(client, seeded_pos_mirror):
    admin = _make_user("admin_hack_dup", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    unassigned = HackUpVehicle.objects.create(
        agent=HackUpVehicle.Agent.QML,
        medallion_no="",
        vehicle_type=HackUpVehicle.VehicleType.WAV,
        vehicle_year=2025,
        vehicle_model="SIENNA",
        ordered=True,
        ordered_date=date(2026, 4, 1),
    )
    dup_a = HackUpVehicle.objects.create(
        agent=HackUpVehicle.Agent.QML,
        medallion_no=" 1a32 ",
        vin=" 4t1b11hk7pu100001 ",
        vehicle_year=2025,
        vehicle_model="SIENNA",
    )
    dup_b = HackUpVehicle.objects.create(
        agent=HackUpVehicle.Agent.SEP,
        medallion_no="1A32",
        vin="4T1B11HK7PU100002",
        vehicle_year=2025,
        vehicle_model="RAV 4",
    )
    # Leased historical car with same medallion must NOT cause false duplicates when only 1 active exists
    assert unassigned.medallion_no == ""
    assert dup_a.medallion_no == "1A32"
    assert dup_a.vin == "4T1B11HK7PU100001"
    assert dup_b.medallion_no == "1A32"

    resp = client.get(reverse("hack_ups:dashboard"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Unassigned" in body
    assert "Duplicate" in body

    rows_by_pk = {r["vehicle"].pk: r for r in resp.context["active_rows"]}
    assert rows_by_pk[unassigned.pk]["is_duplicate"] is False
    assert rows_by_pk[dup_a.pk]["is_duplicate"] is True
    assert rows_by_pk[dup_b.pk]["is_duplicate"] is True


@pytest.mark.django_db
def test_stage_info_priority_tiers_and_days_to_hack_up_calculations():
    today = date(2026, 6, 15)

    # 1.0: On-Site + Not Reserved
    v1 = HackUpVehicle(
        hack_up=True,
        reserved=False,
        delivered_or_rehack=True,
        delivered_or_rehack_date=date(2026, 6, 1),
        hack_up_date=date(2026, 6, 11),
    )
    assert v1.get_stage_info(as_of=today) == (1.0, "On-Site + Not Reserved", "emerald")
    assert v1.get_days_to_hack_up(as_of=today) == 10

    # 2.0: On-Site + Reserved
    v2 = HackUpVehicle(hack_up=True, reserved=True)
    assert v2.get_stage_info(as_of=today) == (2.0, "On-Site + Reserved", "cyan")

    # 3.0: Appt Passed + Not Completed (also verifies in-progress days_to_hack_up)
    v3 = HackUpVehicle(
        tlc_appt_date=today - timedelta(days=3),
        delivered_or_rehack=True,
        delivered_or_rehack_date=today - timedelta(days=14),
        hack_up=False,
    )
    assert v3.get_stage_info(as_of=today) == (3.0, "Appt Passed + Not Completed", "red")
    assert v3.get_time_to_tlc(as_of=today) == -3
    assert v3.get_days_to_hack_up(as_of=today) == 14

    # 3.5: Appt Upcoming + Unreserved
    v35 = HackUpVehicle(tlc_appt_date=today + timedelta(days=5), reserved=False)
    assert v35.get_stage_info(as_of=today) == (3.5, "Appt Upcoming + Unreserved", "amber")
    assert v35.get_time_to_tlc(as_of=today) == 5

    # 4.0: Appt Upcoming + Reserved (both future and today when reserved)
    v4_future = HackUpVehicle(tlc_appt_date=today + timedelta(days=2), reserved=True)
    v4_today = HackUpVehicle(tlc_appt_date=today, reserved=True)
    assert v4_future.get_stage_info(as_of=today) == (4.0, "Appt Upcoming + Reserved", "blue")
    assert v4_today.get_stage_info(as_of=today) == (4.0, "Appt Upcoming + Reserved", "blue")

    # 5.0: Appt Today + Unreserved
    v5 = HackUpVehicle(tlc_appt_date=today, reserved=False)
    assert v5.get_stage_info(as_of=today) == (5.0, "Appt Today + Unreserved", "amber")
    assert v5.get_time_to_tlc(as_of=today) == 0

    # 6.0: In Pipeline
    v6 = HackUpVehicle(ordered=True)
    assert v6.get_stage_info(as_of=today) == (6.0, "In Pipeline", "gray")
    assert v6.get_days_to_hack_up(as_of=today) is None

    # 7.0: Leased (takes precedence over everything)
    v7 = HackUpVehicle(leased=True, hack_up=True, reserved=True)
    assert v7.get_stage_info(as_of=today) == (7.0, "Leased", "slate")


@pytest.mark.django_db
def test_htmx_milestone_toggle_stamps_clears_date_updates_stage_and_audits(client, seeded_pos_mirror):
    ops = _make_user("ops_hack_toggle", "Operations", modules=["hack_ups"])
    assert client.login(username=ops.username, password="StrongPass#2026!")

    today = timezone.localdate()
    vehicle = HackUpVehicle.objects.create(
        agent=HackUpVehicle.Agent.QML,
        medallion_no="4H12",
        vehicle_year=2025,
        vehicle_model="SIENNA",
        delivered_or_rehack=True,
        delivered_or_rehack_date=today - timedelta(days=7),
    )
    assert vehicle.stage_label == "In Pipeline"

    # Toggle hack_up ON via HTMX -> stamps today's date, updates Stage pill to On-Site + Not Reserved
    resp_on = client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": vehicle.pk, "milestone": "hack_up"}),
        {"value": "1", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_on.status_code == 200
    vehicle.refresh_from_db()
    assert vehicle.hack_up is True
    assert vehicle.hack_up_date == today
    assert vehicle.updated_by == ops
    html_on = resp_on.content.decode()
    assert f'id="hack-up-row-{vehicle.pk}"' in html_on
    assert "On-Site + Not Reserved" in html_on
    assert "7d" in html_on

    # Toggle hack_up OFF via HTMX -> clears hack_up_date, reverts Stage to In Pipeline
    resp_off = client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": vehicle.pk, "milestone": "hack_up"}),
        {"value": "0", "tab": "active"},
        HTTP_HX_REQUEST="true",
    )
    assert resp_off.status_code == 200
    vehicle.refresh_from_db()
    assert vehicle.hack_up is False
    assert vehicle.hack_up_date is None
    assert "In Pipeline" in resp_off.content.decode()

    assert AuditLog.objects.filter(
        module="hack_ups",
        record_id=str(vehicle.pk),
        action="HACK_UP_MILESTONE_TOGGLED",
        actor=ops,
    ).count() == 2


@pytest.mark.django_db
def test_hack_ups_rbac_for_readonly_operations_no_access_and_admin(client, seeded_pos_mirror):
    no_access = _make_user("ops_no_hackups", "Operations", modules=[])
    ro_user = _make_user("ro_hackups", "Read-Only", modules=["hack_ups"])
    ops_user = _make_user("ops_hackups", "Operations", modules=["hack_ups"])
    admin = _make_user("admin_hackups", "Admin")

    vehicle = HackUpVehicle.objects.create(
        agent=HackUpVehicle.Agent.QML,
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

    # 2. Read-Only WITH hack_ups -> 200 on dashboard & CSV export (formula sanitized), 403 on mutations
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    assert client.get(reverse("hack_ups:dashboard")).status_code == 200
    csv_resp = client.get(reverse("hack_ups:export") + "?tab=active")
    assert csv_resp.status_code == 200
    assert "'=SUM(1,2) test note" in csv_resp.content.decode()
    assert client.get(reverse("hack_ups:create")).status_code == 403
    assert client.post(reverse("hack_ups:create"), {"agent": "QML"}).status_code == 403
    assert client.get(reverse("hack_ups:edit", kwargs={"pk": vehicle.pk})).status_code == 403
    assert client.post(
        reverse("hack_ups:toggle_milestone", kwargs={"pk": vehicle.pk, "milestone": "ordered"}),
        {"value": "1"},
    ).status_code == 403
    assert client.post(reverse("hack_ups:delete", kwargs={"pk": vehicle.pk})).status_code == 403

    # 3. Operations WITH hack_ups -> can create, edit, toggle; 403 on delete
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")
    create_resp = client.post(
        reverse("hack_ups:create"),
        {
            "agent": "SEP",
            "medallion_no": "9T99",
            "hack_type": "Re-Hack",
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
            "agent": "SEP",
            "medallion_no": "9T99",
            "hack_type": "Re-Hack",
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
    HackUpVehicle.objects.create(agent="QML", medallion_no="1P01", ordered=True)
    HackUpVehicle.objects.create(agent="QML", medallion_no="1P02", hack_up=True, reserved=True)
    HackUpVehicle.objects.create(agent="QML", medallion_no="1P03", leased=True)

    resp_clear = client.get("/ops/")
    assert resp_clear.status_code == 200
    cards_clear = {c["key"]: c for c in resp_clear.context["attention_cards"]}
    assert "hack_ups" not in cards_clear
    assert 'data-dashboard-state="all-clear"' in resp_clear.content.decode()

    # 2. Add 1 On-Site Unreserved vehicle -> amber card with count=1
    onsite_v = HackUpVehicle.objects.create(
        agent="QML", medallion_no="1R01", hack_up=True, reserved=False
    )
    resp_amber = client.get("/ops/")
    cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
    assert cards_amber["hack_ups"]["severity"] == "amber"
    assert cards_amber["hack_ups"]["count"] == 1
    assert cards_amber["hack_ups"]["url"] == reverse("hack_ups:dashboard") + "?tab=active"
    assert cards_amber["hack_ups"]["details"] == ["1 On-Site Ready & Unreserved"]

    # 3. Add 1 Overdue TLC Appt vehicle -> red card with count=2 and both detail lines
    HackUpVehicle.objects.create(
        agent="SEP",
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

    # Clean up check: marking onsite_v reserved reduces count to 1
    onsite_v.toggle_milestone("reserved", True)
    resp_after = client.get("/ops/")
    assert {c["key"]: c for c in resp_after.context["attention_cards"]}["hack_ups"]["count"] == 1

