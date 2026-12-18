from django.db import migrations

PREVIOUS_INSPECTION_OPS_KEYS = (
    "check_ins",
    "driver_requests",
    "hack_ups",
    "crm",
    "sms",
    "insurance_ops",
)


def grant_existing_ops_inspections_access(apps, schema_editor):
    User = apps.get_model("core", "User")
    StaffModuleAccess = apps.get_model("core", "StaffModuleAccess")

    eligible_users = (
        User.objects.filter(
            user_type="STAFF",
            is_active=True,
            is_superuser=False,
        )
        .prefetch_related("groups")
        .all()
    )
    for user in eligible_users:
        group_names = {g.name for g in user.groups.all()}
        ops_rows = list(
            StaffModuleAccess.objects.filter(
                user=user,
                module_key__in=PREVIOUS_INSPECTION_OPS_KEYS,
            ).values_list("access_level", flat=True)
        )
        is_admin = "Admin" in group_names
        if not is_admin and not ops_rows:
            continue

        if is_admin or "Operations" in group_names or "EDIT" in ops_rows:
            level = "EDIT"
        else:
            level = "READ_ONLY"

        StaffModuleAccess.objects.get_or_create(
            user=user,
            module_key="inspections",
            defaults={"access_level": level},
        )


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0008_dashboardsettings_sidebar_module_order"),
    ]

    operations = [
        migrations.RunPython(grant_existing_ops_inspections_access, reverse_noop),
    ]
