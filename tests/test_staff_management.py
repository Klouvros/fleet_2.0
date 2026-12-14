import json

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.core.forms import StaffEditForm
from apps.core.models import AuditLog, StaffModuleAccess, User


def _make_staff_user(
    username: str,
    role: str,
    *,
    password: str = "StrongPass#2026!",
    is_superuser: bool = False,
    is_active: bool = True,
    first_name: str = "",
    last_name: str = "",
    email: str = "",
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password=password,
        first_name=first_name,
        last_name=last_name,
        email=email,
        user_type=User.UserType.STAFF,
        is_active=is_active,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    return user


def _assert_no_secret_in_audit_logs(secrets: list[str]) -> None:
    all_logs = list(AuditLog.objects.all())
    assert len(all_logs) > 0
    for log in all_logs:
        serialized = json.dumps(
            {
                "module": log.module,
                "record_id": log.record_id,
                "action": log.action,
                "diff_json": log.diff_json,
            }
        )
        for secret in secrets:
            assert secret not in serialized


@pytest.mark.django_db
def test_anonymous_staff_routes_redirect_to_login(client):
    for url in (
        reverse("staff_directory"),
        reverse("staff_create"),
        reverse("account_password_change"),
    ):
        resp = client.get(url)
        assert resp.status_code == 302
        assert resp["Location"].startswith("/login/")


@pytest.mark.django_db
def test_admin_creates_ops_and_readonly_staff_and_they_can_login_without_django_admin(
    client, seeded_pos_mirror
):
    admin = _make_staff_user("admin_mgr", "Admin", first_name="Ada", last_name="Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    # Admin sees Staff & Access link and directory
    dir_resp = client.get(reverse("staff_directory"))
    assert dir_resp.status_code == 200
    dir_body = dir_resp.content.decode()
    assert "Staff &amp; Access" in dir_body
    assert "Change Password" in dir_body

    # Create Operations user (username normalized to lowercase)
    ops_secret = "TempOpsPass#9942!"
    resp_ops = client.post(
        reverse("staff_create"),
        {
            "username": "  JSmith ",
            "first_name": "Jordan",
            "last_name": "Smith",
            "email": "JSMITH@fleet.example",
            "role": "Operations",
            "modules": ["contracts"],
            "password": ops_secret,
        },
    )
    assert resp_ops.status_code == 302
    assert resp_ops["Location"] == reverse("staff_directory")

    jsmith = User.objects.get(username="jsmith")
    assert jsmith.user_type == User.UserType.STAFF
    assert jsmith.is_active is True
    assert jsmith.is_staff is False
    assert jsmith.is_superuser is False
    assert jsmith.email == "jsmith@fleet.example"
    assert list(jsmith.groups.values_list("name", flat=True)) == ["Operations"]

    # Case-insensitive duplicate username must be rejected
    dup_resp = client.post(
        reverse("staff_create"),
        {
            "username": "JSMITH",
            "first_name": "Dup",
            "last_name": "User",
            "email": "dup@fleet.example",
            "role": "Read-Only",
            "password": "AnotherStrongPass#123!",
        },
    )
    assert dup_resp.status_code == 200
    assert "already exists" in dup_resp.content.decode()

    # Create Read-Only user
    ro_secret = "TempReadOnly#7718!"
    resp_ro = client.post(
        reverse("staff_create"),
        {
            "username": "viewer1",
            "first_name": "Vera",
            "last_name": "Viewer",
            "email": "viewer1@fleet.example",
            "role": "Read-Only",
            "modules": ["contracts"],
            "password": ro_secret,
        },
    )
    assert resp_ro.status_code == 302
    viewer1 = User.objects.get(username="viewer1")
    assert viewer1.user_type == User.UserType.STAFF
    assert viewer1.is_staff is False
    assert viewer1.is_superuser is False
    assert list(viewer1.groups.values_list("name", flat=True)) == ["Read-Only"]

    # Verify AuditLog recorded STAFF_CREATED without leaking passwords
    create_logs = AuditLog.objects.filter(module="core", action="STAFF_CREATED")
    assert create_logs.count() == 2
    _assert_no_secret_in_audit_logs([ops_secret, ro_secret])

    # New Operations user logs in at /login/, can access /ops/ & contract upload, cannot access /admin/
    client.logout()
    login_resp = client.post("/login/", {"username": "jsmith", "password": ops_secret})
    assert login_resp.status_code == 302
    assert client.get("/ops/").status_code == 200
    assert client.get(reverse("contracts_upload")).status_code == 200
    admin_panel_resp = client.get("/admin/")
    assert admin_panel_resp.status_code == 302
    assert "/admin/login/" in admin_panel_resp["Location"]

    # New Read-Only user logs in at /login/, can view /ops/ & contracts, gets 403 on upload, cannot access /admin/
    client.logout()
    login_ro = client.post("/login/", {"username": "viewer1", "password": ro_secret})
    assert login_ro.status_code == 302
    assert client.get("/ops/").status_code == 200
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("contracts_upload")).status_code == 403
    ro_admin_resp = client.get("/admin/")
    assert ro_admin_resp.status_code == 302
    assert "/admin/login/" in ro_admin_resp["Location"]


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["Operations", "Read-Only"])
def test_non_admin_staff_get_403_on_all_staff_management_routes_and_no_sidebar_link(
    client, role, seeded_pos_mirror
):
    target = _make_staff_user(f"target_{role.lower().replace('-', '_')}", "Operations")
    non_admin = _make_staff_user(f"user_{role.lower().replace('-', '_')}", role)
    assert client.login(username=non_admin.username, password="StrongPass#2026!")

    # Does NOT see Staff & Access sidebar link, DOES see Change Password link
    ops_resp = client.get("/ops/")
    assert ops_resp.status_code == 200
    ops_body = ops_resp.content.decode()
    assert "Staff &amp; Access" not in ops_body
    assert reverse("staff_directory") not in ops_body
    assert reverse("account_password_change") in ops_body

    # HTTP 403 on every /ops/staff/ endpoint
    assert client.get(reverse("staff_directory")).status_code == 403
    assert client.get(reverse("staff_create")).status_code == 403
    assert client.post(
        reverse("staff_create"),
        {
            "username": "blocked_user",
            "role": "Operations",
            "password": "BlockedPassword#123!",
        },
    ).status_code == 403
    assert client.get(reverse("staff_edit", kwargs={"user_id": target.id})).status_code == 403
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": target.id}),
        {"first_name": "Hack", "role": "Admin"},
    ).status_code == 403
    assert client.get(
        reverse("staff_reset_password", kwargs={"user_id": target.id})
    ).status_code == 403
    assert client.post(
        reverse("staff_reset_password", kwargs={"user_id": target.id}),
        {"new_password": "HackedPassword#123!"},
    ).status_code == 403
    assert client.post(
        reverse("staff_toggle_active", kwargs={"user_id": target.id})
    ).status_code == 403


@pytest.mark.django_db
def test_admin_can_change_role_reset_password_and_disable_reactivate_staff(client):
    admin = _make_staff_user("admin_ops_lifecycle", "Admin")
    worker = _make_staff_user(
        "worker1",
        "Operations",
        password="InitialPassword#2026!",
        first_name="Walt",
        last_name="Worker",
        email="walt@fleet.example",
    )
    assert client.login(username=admin.username, password="StrongPass#2026!")

    # 1. Change role: Operations -> Read-Only (old group removed, new group added)
    edit_resp = client.post(
        reverse("staff_edit", kwargs={"user_id": worker.id}),
        {
            "first_name": "Walter",
            "last_name": "Worker",
            "email": "walter@fleet.example",
            "role": "Read-Only",
        },
    )
    assert edit_resp.status_code == 302
    worker.refresh_from_db()
    assert worker.first_name == "Walter"
    assert worker.email == "walter@fleet.example"
    assert list(worker.groups.values_list("name", flat=True)) == ["Read-Only"]

    role_log = AuditLog.objects.get(
        module="core",
        record_id=str(worker.pk),
        action="STAFF_ROLE_CHANGED",
    )
    assert role_log.actor_id == admin.pk
    assert role_log.diff_json["role"] == {"old": "Operations", "new": "Read-Only"}

    # 2. Admin resets password -> old password stops working, new password works
    new_temp_pass = "ResetTempPass#8821!"
    reset_resp = client.post(
        reverse("staff_reset_password", kwargs={"user_id": worker.id}),
        {"new_password": new_temp_pass},
    )
    assert reset_resp.status_code == 302
    worker.refresh_from_db()
    assert not worker.check_password("InitialPassword#2026!")
    assert worker.check_password(new_temp_pass)
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(worker.pk),
        action="STAFF_PASSWORD_RESET",
        actor=admin,
    ).exists()

    # 3. Disable user -> cannot log in; visible under ?status=disabled
    disable_resp = client.post(reverse("staff_toggle_active", kwargs={"user_id": worker.id}))
    assert disable_resp.status_code == 302
    worker.refresh_from_db()
    assert worker.is_active is False
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(worker.pk),
        action="STAFF_DISABLED",
        actor=admin,
    ).exists()

    disabled_dir = client.get(reverse("staff_directory") + "?status=disabled")
    assert "worker1" in disabled_dir.content.decode()

    client.logout()
    assert client.login(username="worker1", password=new_temp_pass) is False

    # 4. Reactivate user -> can log in again with reset password
    assert client.login(username=admin.username, password="StrongPass#2026!")
    reactivate_resp = client.post(reverse("staff_toggle_active", kwargs={"user_id": worker.id}))
    assert reactivate_resp.status_code == 302
    worker.refresh_from_db()
    assert worker.is_active is True
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(worker.pk),
        action="STAFF_REACTIVATED",
        actor=admin,
    ).exists()

    client.logout()
    assert client.login(username="worker1", password=new_temp_pass) is True

    # No password ever written to AuditLog
    _assert_no_secret_in_audit_logs(["InitialPassword#2026!", new_temp_pass])


@pytest.mark.django_db
def test_admin_self_lockout_and_last_active_admin_guardrails(client):
    sole_admin = _make_staff_user("sole_admin", "Admin")
    inactive_admin = _make_staff_user("inactive_admin", "Admin", is_active=False)
    assert client.login(username=sole_admin.username, password="StrongPass#2026!")

    # 1. Admin cannot disable themselves
    self_disable = client.post(
        reverse("staff_toggle_active", kwargs={"user_id": sole_admin.id}),
        follow=True,
    )
    sole_admin.refresh_from_db()
    assert sole_admin.is_active is True
    assert "cannot disable your own account" in self_disable.content.decode().lower()

    # 2. Admin cannot demote themselves from Admin
    self_demote = client.post(
        reverse("staff_edit", kwargs={"user_id": sole_admin.id}),
        {
            "first_name": "Sole",
            "last_name": "Admin",
            "email": "sole@fleet.example",
            "role": "Operations",
        },
    )
    assert self_demote.status_code == 200
    assert "cannot remove your own admin role" in self_demote.content.decode().lower()
    assert sole_admin.groups.filter(name="Admin").exists()

    # 3. Last active Admin cannot be demoted even by a distinct actor reference (inactive_admin does not count)
    form = StaffEditForm(
        data={
            "first_name": "Sole",
            "last_name": "Admin",
            "email": "sole@fleet.example",
            "role": "Operations",
        },
        actor=inactive_admin,
        target_user=sole_admin,
    )
    assert not form.is_valid()
    assert "last active admin" in " ".join(form.errors["role"]).lower()

    # 4. Once a second active Admin exists, demoting/disabling the other Admin works,
    #    and then the remaining Admin is again protected as the last active Admin.
    second_admin = _make_staff_user("second_admin", "Admin")
    demote_second = client.post(
        reverse("staff_edit", kwargs={"user_id": second_admin.id}),
        {
            "first_name": "Second",
            "last_name": "Admin",
            "email": "",
            "role": "Operations",
        },
    )
    assert demote_second.status_code == 302
    assert list(second_admin.groups.values_list("name", flat=True)) == ["Operations"]

    # Re-promote second_admin and disable them cleanly
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": second_admin.id}),
        {"first_name": "Second", "last_name": "Admin", "email": "", "role": "Admin"},
    ).status_code == 302
    assert client.post(
        reverse("staff_toggle_active", kwargs={"user_id": second_admin.id})
    ).status_code == 302
    second_admin.refresh_from_db()
    assert second_admin.is_active is False


@pytest.mark.django_db
def test_operations_user_can_change_own_password_and_stays_logged_in(client, seeded_pos_mirror):
    old_pass = "OpsOldPassword#2026!"
    new_pass = "OpsNewPassword#9001!"
    ops_user = _make_staff_user("ops_self_pw", "Operations", password=old_pass)
    assert client.login(username=ops_user.username, password=old_pass)

    pw_url = reverse("account_password_change")
    assert client.get(pw_url).status_code == 200

    resp = client.post(
        pw_url,
        {
            "old_password": old_pass,
            "new_password1": new_pass,
            "new_password2": new_pass,
        },
    )
    assert resp.status_code == 302
    assert resp["Location"] == reverse("ops_dashboard")

    # Remains authenticated in current session (update_session_auth_hash)
    assert client.get("/ops/").status_code == 200

    ops_user.refresh_from_db()
    assert not ops_user.check_password(old_pass)
    assert ops_user.check_password(new_pass)

    # Old password fails login, new password succeeds
    client.logout()
    assert client.login(username=ops_user.username, password=old_pass) is False
    assert client.login(username=ops_user.username, password=new_pass) is True

    # SELF_PASSWORD_CHANGED AuditLog recorded without either password
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(ops_user.pk),
        action="SELF_PASSWORD_CHANGED",
        actor=ops_user,
    ).exists()
    _assert_no_secret_in_audit_logs([old_pass, new_pass])


@pytest.mark.django_db
def test_module_level_access_control_admin_ops_readonly_and_promotions(client, seeded_pos_mirror):
    # 1. Superuser automatically accesses /ops/contracts/ even with ZERO StaffModuleAccess rows
    admin = _make_staff_user("admin_mod_ctrl", "Admin", is_superuser=True)
    assert StaffModuleAccess.objects.filter(user=admin).count() == 0
    assert client.login(username=admin.username, password="StrongPass#2026!")

    assert client.get(reverse("contracts_dashboard")).status_code == 200
    ops_admin = client.get("/ops/")
    assert ops_admin.status_code == 200
    assert 'data-attention-card="missing_contracts"' in ops_admin.content.decode()
    assert "All Modules (Superuser)" in client.get(reverse("staff_directory")).content.decode()

    # 2. Admin creates an Operations user WITH NO modules checked
    ops_no_mod_pass = "OpsNoModPass#2026!"
    resp_create_none = client.post(
        reverse("staff_create"),
        {
            "username": "ops_nomod",
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Operations",
            "modules": [],
            "password": ops_no_mod_pass,
        },
    )
    assert resp_create_none.status_code == 302
    ops_nomod = User.objects.get(username="ops_nomod")
    assert StaffModuleAccess.objects.filter(user=ops_nomod).count() == 0
    assert "No Modules" in client.get(reverse("staff_directory")).content.decode()

    # 3. Operations user WITHOUT contracts access gets 403 on contracts & sees neutral /ops/ dashboard
    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 403
    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.get(reverse("contracts_cleanup_export")).status_code == 403

    ops_nomod_home = client.get("/ops/")
    assert ops_nomod_home.status_code == 200
    nomod_body = ops_nomod_home.content.decode()
    assert "Medallion Owner Contracts" not in nomod_body
    assert "Missing Contracts" not in nomod_body
    assert "Bekman's Roster Health" not in nomod_body
    assert "No Operational Modules Assigned" in nomod_body

    # 4. Admin grants 'contracts' module on Edit -> takes effect immediately + writes STAFF_MODULES_UPDATED
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    grant_resp = client.post(
        reverse("staff_edit", kwargs={"user_id": ops_nomod.id}),
        {
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Operations",
            "modules": ["contracts"],
        },
    )
    assert grant_resp.status_code == 302
    mod_log = AuditLog.objects.get(
        module="core",
        record_id=str(ops_nomod.pk),
        action="USER_PERMISSIONS_UPDATED",
    )
    assert mod_log.diff_json["old_operations_modules"] == {}
    assert mod_log.diff_json["new_operations_modules"] == {"contracts": "EDIT"}

    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("contracts_upload")).status_code == 200
    granted_home = client.get("/ops/")
    assert 'data-attention-card="missing_contracts"' in granted_home.content.decode()
    assert "Medallion Owner Contracts" in granted_home.content.decode()

    # 5. Read-Only user WITH 'contracts' can view /ops/contracts/ (200) but gets 403 on POST upload/exempt
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    ro_pass = "ReadOnlyMod#2026!"
    assert client.post(
        reverse("staff_create"),
        {
            "username": "ro_contracts",
            "first_name": "Ray",
            "last_name": "Reader",
            "email": "ray@fleet.example",
            "role": "Read-Only",
            "modules": ["contracts"],
            "password": ro_pass,
        },
    ).status_code == 302
    client.logout()
    assert client.login(username="ro_contracts", password=ro_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.post(reverse("contracts_upload"), {}).status_code == 403
    assert client.post(reverse("contracts_exempt_owner", kwargs={"pos_owner_id": 501})).status_code == 403

    # 6. Admin revokes 'contracts' from ops_nomod -> 403 immediately
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": ops_nomod.id}),
        {
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Operations",
            "mod_contracts": "NONE",
        },
    ).status_code == 302

    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 403

    # 7. Promoting 0-module Operations user to Admin grants full access immediately;
    #    demoting back to Operations enforces ONLY their checked modules.
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": ops_nomod.id}),
        {
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Admin",
            "modules": [],
        },
    ).status_code == 302

    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("staff_directory")).status_code == 200

    # Demote back to Operations with NO modules checked -> contracts blocked again
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": ops_nomod.id}),
        {
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Operations",
            "mod_contracts": "NONE",
        },
    ).status_code == 302

    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 403

    # Demote/edit to Operations WITH 'contracts' checked -> contracts allowed again
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": ops_nomod.id}),
        {
            "first_name": "Nora",
            "last_name": "NoMod",
            "email": "nora@fleet.example",
            "role": "Operations",
            "modules": ["contracts"],
        },
    ).status_code == 302

    client.logout()
    assert client.login(username="ops_nomod", password=ops_no_mod_pass)
    assert client.get(reverse("contracts_dashboard")).status_code == 200
