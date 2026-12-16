# Generated manually for Fleet 2.0 CRM default settings & dropdown options.

from django.db import migrations

from apps.crm.models import SEED_DROPDOWN_OPTIONS


def seed_crm_defaults(apps, schema_editor):
    CrmSettings = apps.get_model("crm", "CrmSettings")
    CrmDropdownOption = apps.get_model("crm", "CrmDropdownOption")

    CrmSettings.objects.get_or_create(
        pk=1,
        defaults={
            "tlc_api_enabled": True,
            "tlc_api_app_token": "",
            "inventory_alert_days": 14,
        },
    )

    for category, labels in SEED_DROPDOWN_OPTIONS.items():
        for idx, label in enumerate(labels, start=1):
            CrmDropdownOption.objects.get_or_create(
                category=category,
                label=label,
                defaults={
                    "sort_order": idx * 10,
                    "is_active": True,
                },
            )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_crm_defaults, reverse_code=noop_reverse),
    ]
