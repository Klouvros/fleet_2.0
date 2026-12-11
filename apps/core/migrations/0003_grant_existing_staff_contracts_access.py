from django.db import migrations


def grant_contracts_access_to_existing_staff(apps, schema_editor):
    """Grant 'contracts' module access to existing active non-admin STAFF accounts so deploys never lock them out."""
    User = apps.get_model("core", "User")
    StaffModuleAccess = apps.get_model("core", "StaffModuleAccess")

    existing_non_admin_staff = (
        User.objects.filter(
            user_type="STAFF",
            is_active=True,
            is_superuser=False,
        )
        .exclude(groups__name="Admin")
        .distinct()
    )

    for staff_user in existing_non_admin_staff:
        StaffModuleAccess.objects.get_or_create(
            user=staff_user,
            module_key="contracts",
        )


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0002_staffmoduleaccess"),
    ]

    operations = [
        migrations.RunPython(
            grant_contracts_access_to_existing_staff,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
