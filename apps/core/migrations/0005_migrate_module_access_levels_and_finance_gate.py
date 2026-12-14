from django.db import migrations

OPERATIONS_MODULE_KEYS = (
    "contracts",
    "driver_audit",
    "savings",
    "hack_ups",
    "balances",
    "check_ins",
    "driver_requests",
    "sms",
)
FINANCE_MODULE_KEYS = ("tif",)


def migrate_module_access_and_finance_gate(apps, schema_editor):
    User = apps.get_model("core", "User")
    StaffModuleAccess = apps.get_model("core", "StaffModuleAccess")

    # 1. Enforce Finance Gate immediately for ALL non-superuser accounts:
    #    clear has_finance_access and remove any finance-module permission rows.
    non_superusers = User.objects.filter(is_superuser=False)
    non_superusers.update(has_finance_access=False)
    StaffModuleAccess.objects.filter(
        user__is_superuser=False,
        module_key__in=FINANCE_MODULE_KEYS,
    ).delete()

    # 2. Preserve existing Operations module grants with appropriate 3-state access_level.
    for user in non_superusers.filter(user_type="STAFF").prefetch_related("groups"):
        group_names = {g.name for g in user.groups.all()}
        if "Admin" in group_names:
            # Seed explicit EDIT rows for all Operations modules on legacy non-superuser Admins
            StaffModuleAccess.objects.filter(
                user=user,
                module_key__in=OPERATIONS_MODULE_KEYS,
            ).update(access_level="EDIT")
            for key in OPERATIONS_MODULE_KEYS:
                StaffModuleAccess.objects.get_or_create(
                    user=user,
                    module_key=key,
                    defaults={"access_level": "EDIT"},
                )
        elif "Operations" in group_names:
            StaffModuleAccess.objects.filter(
                user=user,
                module_key__in=OPERATIONS_MODULE_KEYS,
            ).update(access_level="EDIT")
        else:
            # Read-Only / Customer Service / Executive / unassigned
            StaffModuleAccess.objects.filter(
                user=user,
                module_key__in=OPERATIONS_MODULE_KEYS,
            ).update(access_level="READ_ONLY")


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0004_finance_gate_and_module_access_level"),
    ]

    operations = [
        migrations.RunPython(migrate_module_access_and_finance_gate, reverse_noop),
    ]
