from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.check_ins.models import CheckInAssignee, CheckInRecord
from apps.contracts.models import OwnerContract
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import get_operations_module_keys
from apps.core.permissions import (
    ACCESS_EDIT,
    ACCESS_NONE,
    ACCESS_READ_ONLY,
    can_edit_module,
    can_manage_tif_settings,
    clear_user_permission_cache,
    get_module_access_level,
    has_module_access,
    user_has_finance_access,
)
from apps.tif.models import TifEnrollment


def _make_user(
    username: str,
    role: str = "Operations",
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    module_levels: dict[str, str] | None = None,
    grant_all_ops: bool = False,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        has_finance_access=has_finance_access,
    )
    user.groups.add(group)
    if grant_all_ops and not is_superuser:
        for key in sorted(get_operations_module_keys()):
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": ACCESS_EDIT},
            )
    for key, level in (module_levels or {}).items():
        if level in (ACCESS_READ_ONLY, ACCESS_EDIT):
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": level},
            )
    return user


@pytest.mark.django_db
def test_finance_gate_isolation_for_superuser_vs_non_superuser_admin(client, seeded_pos_mirror):
    superuser = _make_user("fin_super", "Admin", is_superuser=True)
    non_super_admin = _make_user("fin_admin_no_gate", "Admin", grant_all_ops=True)

    # Create a pending TIF enrollment so /ops/ would surface a TIF Payments alert if visible
    enr = TifEnrollment.objects.create(
        medallion_no="9Z91",
        vin="5TDYRKEC999999991",
        vehicle_model="2026 Toyota Sienna",
        status=TifEnrollment.Status.PENDING_APP,
        initial_hack_up_date=date(2026, 2, 1),
    )

    # 1. Superuser has full Finance access, sees FINANCE nav, TIF Settings tab, and /ops/ TIF alert
    client.force_login(superuser)
    assert user_has_finance_access(superuser) is True
    assert get_module_access_level(superuser, "tif") == ACCESS_EDIT
    assert can_manage_tif_settings(superuser) is True

    ops_super = client.get(reverse("ops_dashboard"))
    assert ops_super.status_code == 200
    ops_super_html = ops_super.content.decode()
    assert 'data-finance-nav="true"' in ops_super_html
    assert "TIF Payments" in ops_super_html
    assert 'data-attention-card="tif_payments"' in ops_super_html

    assert client.get(reverse("tif:dashboard")).status_code == 200
    settings_super = client.get(reverse("tif_settings:tif_settings"))
    assert settings_super.status_code == 200
    assert "TIF Settings" in settings_super.content.decode()

    # 2. Non-superuser Admin WITHOUT has_finance_access is strictly blocked from Finance
    client.force_login(non_super_admin)
    assert user_has_finance_access(non_super_admin) is False
    assert get_module_access_level(non_super_admin, "tif") == ACCESS_NONE
    assert has_module_access(non_super_admin, "tif") is False
    assert can_manage_tif_settings(non_super_admin) is False

    assert client.get(reverse("tif:dashboard")).status_code == 403
    assert client.post(reverse("tif:sync_wavs")).status_code == 403
    assert client.get(reverse("tif:import_workbook")).status_code == 403
    assert client.post(reverse("tif:toggle_owner_direct", args=[enr.pk])).status_code == 403
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403

    ops_admin = client.get(reverse("ops_dashboard"))
    assert ops_admin.status_code == 200
    ops_admin_html = ops_admin.content.decode()
    assert 'data-finance-nav="true"' not in ops_admin_html
    assert 'data-attention-card="tif_payments"' not in ops_admin_html
    assert reverse("tif:dashboard") not in ops_admin_html

    # Settings nav hides TIF Settings tab for non-superuser Admin without Finance Gate
    email_settings_html = client.get(reverse("notifications:email_settings")).content.decode()
    assert reverse("tif_settings:tif_settings") not in email_settings_html

    # 3. Stale DB StaffModuleAccess(module_key="tif") row while has_finance_access=False STILL returns NONE / 403
    StaffModuleAccess.objects.create(
        user=non_super_admin,
        module_key="tif",
        access_level=ACCESS_EDIT,
    )
    clear_user_permission_cache(non_super_admin)
    assert get_module_access_level(non_super_admin, "tif") == ACCESS_NONE
    assert has_module_access(non_super_admin, "tif") is False
    assert client.get(reverse("tif:dashboard")).status_code == 403
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403


@pytest.mark.django_db
def test_superuser_grants_finance_readonly_and_edit_via_staff_ui(client, seeded_pos_mirror):
    superuser = _make_user("fin_su_grant", "Admin", is_superuser=True)
    staff_user = _make_user("fin_analyst", "Operations", module_levels={"contracts": ACCESS_EDIT})
    fin_admin = _make_user("fin_admin_delegated", "Admin", grant_all_ops=True)

    enr = TifEnrollment.objects.create(
        medallion_no="8Z88",
        vin="5TDYRKEC888888888",
        vehicle_model="2026 Toyota Sienna",
        status=TifEnrollment.Status.ACTIVE,
        initial_hack_up_date=date(2026, 1, 15),
    )

    # Superuser grants staff_user has_finance_access=True + tif=READ_ONLY
    client.force_login(superuser)
    edit_page = client.get(reverse("staff_edit", kwargs={"user_id": staff_user.pk}))
    assert edit_page.status_code == 200
    assert 'data-finance-gate-section="true"' in edit_page.content.decode()

    resp = client.post(
        reverse("staff_edit", kwargs={"user_id": staff_user.pk}),
        {
            "first_name": "Fiona",
            "last_name": "Analyst",
            "email": "fiona@fleet.example",
            "role": "Operations",
            "mod_contracts": ACCESS_EDIT,
            "has_finance_access": "1",
            "mod_tif": ACCESS_READ_ONLY,
        },
    )
    assert resp.status_code == 302
    staff_user.refresh_from_db()
    assert staff_user.has_finance_access is True
    assert get_module_access_level(staff_user, "tif") == ACCESS_READ_ONLY
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(staff_user.pk),
        action="USER_FINANCE_ACCESS_CHANGED",
        actor=superuser,
    ).exists()

    # staff_user with tif=READ_ONLY can GET /ops/tif/ & export CSV, sees Read-Only banner, gets 403 on mutations
    client.force_login(staff_user)
    tif_resp = client.get(reverse("tif:dashboard"))
    assert tif_resp.status_code == 200
    tif_html = tif_resp.content.decode()
    assert 'data-finance-nav="true"' in tif_html
    assert 'data-readonly-banner="true"' in tif_html
    assert "Read-Only Access" in tif_html
    assert "Sync WAVs Now" not in tif_html
    assert "Import Workbook" not in tif_html

    csv_resp = client.get(reverse("tif:export_tracker"))
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp["Content-Type"]

    assert client.post(reverse("tif:sync_wavs")).status_code == 403
    assert client.post(reverse("tif:payment_single"), {}).status_code == 403
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403

    # Superuser upgrades staff_user to tif=EDIT -> can perform operational TIF POSTs, still blocked from Admin-only TIF routes
    client.force_login(superuser)
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": staff_user.pk}),
        {
            "first_name": "Fiona",
            "last_name": "Analyst",
            "email": "fiona@fleet.example",
            "role": "Operations",
            "mod_contracts": ACCESS_EDIT,
            "has_finance_access": "1",
            "mod_tif": ACCESS_EDIT,
        },
    ).status_code == 302

    client.force_login(staff_user)
    tif_edit_resp = client.get(reverse("tif:dashboard"))
    assert tif_edit_resp.status_code == 200
    assert 'data-readonly-banner="true"' not in tif_edit_resp.content.decode()
    assert client.post(reverse("tif:sync_wavs")).status_code == 302
    # Still Operations role (not Admin), so Admin-only TIF controls return 403
    assert client.post(reverse("tif:toggle_owner_direct", args=[enr.pk])).status_code == 403
    assert client.get(reverse("tif:import_workbook")).status_code == 403
    assert client.get(reverse("tif_settings:tif_settings")).status_code == 403

    # Superuser grants non-superuser Admin has_finance_access=True + tif=EDIT -> can manage TIF Settings
    client.force_login(superuser)
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": fin_admin.pk}),
        {
            "first_name": "Admin",
            "last_name": "Finance",
            "email": "finadmin@fleet.example",
            "role": "Admin",
            "mod_contracts": ACCESS_EDIT,
            "has_finance_access": "1",
            "mod_tif": ACCESS_EDIT,
        },
    ).status_code == 302
    fin_admin.refresh_from_db()
    assert can_manage_tif_settings(fin_admin) is True

    client.force_login(fin_admin)
    settings_resp = client.get(reverse("tif_settings:tif_settings"))
    assert settings_resp.status_code == 200
    assert reverse("tif_settings:tif_settings") in settings_resp.content.decode()


@pytest.mark.django_db
def test_non_superuser_admin_anti_escalation_rules(client, seeded_pos_mirror):
    superuser = _make_user("su_protected", "Admin", is_superuser=True)
    regular_admin = _make_user("reg_admin", "Admin", grant_all_ops=True)
    target_ops = _make_user("target_worker", "Operations", module_levels={"contracts": ACCESS_EDIT})
    fin_user = _make_user(
        "already_fin",
        "Operations",
        has_finance_access=True,
        module_levels={"contracts": ACCESS_EDIT, "tif": ACCESS_READ_ONLY},
    )

    client.force_login(regular_admin)

    # 1. Non-superuser Admin gets 403 trying to edit, reset password, or disable a Superuser
    assert client.get(reverse("staff_edit", kwargs={"user_id": superuser.pk})).status_code == 403
    assert client.post(
        reverse("staff_edit", kwargs={"user_id": superuser.pk}),
        {"first_name": "Hacked", "role": "Operations"},
    ).status_code == 403
    assert client.get(reverse("staff_reset_password", kwargs={"user_id": superuser.pk})).status_code == 403
    assert client.post(
        reverse("staff_reset_password", kwargs={"user_id": superuser.pk}),
        {"new_password": "HackedPassword#999!"},
    ).status_code == 403
    assert client.post(
        reverse("staff_toggle_active", kwargs={"user_id": superuser.pk})
    ).status_code == 403

    # 2. Finance Gate UI section is NOT rendered for non-superuser Admin
    assert 'data-finance-gate-section="true"' not in client.get(reverse("staff_create")).content.decode()
    assert 'data-finance-gate-section="true"' not in client.get(
        reverse("staff_edit", kwargs={"user_id": target_ops.pk})
    ).content.decode()

    # 3. Raw POST attempting to grant has_finance_access=1 / mod_tif=EDIT / is_superuser=1 on self or others fails silently
    for victim in (regular_admin, target_ops):
        role = "Admin" if victim.pk == regular_admin.pk else "Operations"
        resp = client.post(
            reverse("staff_edit", kwargs={"user_id": victim.pk}),
            {
                "first_name": "Test",
                "last_name": "User",
                "email": "",
                "role": role,
                "is_superuser": "1",
                "has_finance_access": "1",
                "mod_contracts": ACCESS_EDIT,
                "mod_tif": ACCESS_EDIT,
            },
        )
        assert resp.status_code == 302
        victim.refresh_from_db()
        assert victim.is_superuser is False
        assert victim.has_finance_access is False
        assert not StaffModuleAccess.objects.filter(user=victim, module_key="tif").exists()
        assert get_module_access_level(victim, "tif") == ACCESS_NONE

    # 4. Non-superuser Admin creating a new user with forged has_finance_access=1 / mod_tif=EDIT cannot grant Finance
    resp_create = client.post(
        reverse("staff_create"),
        {
            "username": "forged_fin_user",
            "role": "Operations",
            "password": "ForgedUserPass#2026!",
            "is_superuser": "1",
            "has_finance_access": "1",
            "mod_contracts": ACCESS_EDIT,
            "mod_tif": ACCESS_EDIT,
        },
    )
    assert resp_create.status_code == 302
    created = User.objects.get(username="forged_fin_user")
    assert created.is_superuser is False
    assert created.has_finance_access is False
    assert not StaffModuleAccess.objects.filter(user=created, module_key="tif").exists()

    # 5. Non-superuser Admin editing a user who ALREADY has Finance access preserves Finance state untouched
    resp_preserve = client.post(
        reverse("staff_edit", kwargs={"user_id": fin_user.pk}),
        {
            "first_name": "Updated",
            "last_name": "Fin",
            "email": "",
            "role": "Operations",
            "mod_contracts": ACCESS_READ_ONLY,
            # Omitting has_finance_access & mod_tif must NOT wipe existing Finance grants when actor is non-superuser
        },
    )
    assert resp_preserve.status_code == 302
    fin_user.refresh_from_db()
    assert fin_user.has_finance_access is True
    assert get_module_access_level(fin_user, "tif") == ACCESS_READ_ONLY
    assert get_module_access_level(fin_user, "contracts") == ACCESS_READ_ONLY


@pytest.mark.django_db
def test_per_module_mixed_edit_readonly_and_none_permissions(client, seeded_pos_mirror):
    admin = _make_user("mix_admin", "Admin", grant_all_ops=True)
    member = _make_user("mix_member", "Operations")
    assignee = CheckInAssignee.objects.create(
        name="Front Desk Rep",
        is_active=True,
    )

    # Admin assigns check_ins=EDIT, contracts=READ_ONLY, balances=NONE via 3-state matrix
    client.force_login(admin)
    resp = client.post(
        reverse("staff_edit", kwargs={"user_id": member.pk}),
        {
            "first_name": "Morgan",
            "last_name": "Mixed",
            "email": "morgan@fleet.example",
            "role": "Operations",
            "mod_check_ins": ACCESS_EDIT,
            "mod_contracts": ACCESS_READ_ONLY,
            "mod_balances": ACCESS_NONE,
        },
    )
    assert resp.status_code == 302
    assert AuditLog.objects.filter(
        module="core",
        record_id=str(member.pk),
        action="USER_PERMISSIONS_UPDATED",
        actor=admin,
    ).exists()

    # Directory shows concise "1 Edit" / "1 Read-Only" summary
    dir_html = client.get(reverse("staff_directory")).content.decode()
    assert "1 Edit" in dir_html
    assert "1 Read-Only" in dir_html

    # Log in as mixed-permission member
    client.force_login(member)
    assert get_module_access_level(member, "check_ins") == ACCESS_EDIT
    assert get_module_access_level(member, "contracts") == ACCESS_READ_ONLY
    assert get_module_access_level(member, "balances") == ACCESS_NONE
    assert can_edit_module(member, "check_ins") is True
    assert can_edit_module(member, "contracts") is False

    # 1. Check-In (EDIT): GET 200 without Read-Only banner + POST succeeds
    ci_get = client.get(reverse("check_ins:dashboard"))
    assert ci_get.status_code == 200
    assert 'data-readonly-banner="true"' not in ci_get.content.decode()
    assert client.get(reverse("check_ins:dashboard") + "?tab=new").status_code == 200

    ci_post = client.post(
        reverse("check_ins:new"),
        {
            "relationship": CheckInRecord.Relationship.SPEAK_TO_REP_OTHER,
            "visitor_name": "Walk-In Guest",
            "reason_for_visit": "Quick question",
            "assigned_to": str(assignee.pk),
        },
    )
    assert ci_post.status_code == 302
    assert CheckInRecord.objects.filter(visitor_name="Walk-In Guest").exists()

    # 2. Contracts (READ_ONLY): GET 200 + CSV export 200 + Read-Only banner + no Upload CTA + 403 on mutations
    con_get = client.get(reverse("contracts_dashboard"))
    assert con_get.status_code == 200
    con_html = con_get.content.decode()
    assert 'data-readonly-banner="true"' in con_html
    assert "Read-Only Access" in con_html
    assert "Upload Contract" not in con_html

    assert client.get(reverse("contracts_cleanup_export")).status_code == 200
    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.post(reverse("contracts_upload"), {}).status_code == 403
    assert client.post(reverse("contracts_exempt_owner", kwargs={"pos_owner_id": 501})).status_code == 403

    # 3. Driver Balances (NONE): GET 403
    assert client.get(reverse("balances:dashboard")).status_code == 403

    # 4. Admin with contracts=READ_ONLY is also blocked from destructive contract delete
    ro_admin = _make_user("ro_admin_con", "Admin", module_levels={"contracts": ACCESS_READ_ONLY})
    contract = OwnerContract.objects.create(
        pos_owner_id=501,
        counterparty_name="Test Owner LLC",
        counterparty_email="owner@fleet.example",
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        status=OwnerContract.Status.EXECUTED,
        updated_by=admin,
    )
    client.force_login(ro_admin)
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.post(reverse("contracts_delete", kwargs={"contract_id": contract.pk})).status_code == 403
