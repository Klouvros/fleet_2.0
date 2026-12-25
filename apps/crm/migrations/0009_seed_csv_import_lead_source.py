from django.db import migrations


def seed_csv_import_lead_source(apps, schema_editor):
    CrmDropdownOption = apps.get_model("crm", "CrmDropdownOption")
    CrmDropdownOption.objects.get_or_create(
        category="LEAD_SOURCE",
        label="CSV Import",
        defaults={
            "sort_order": 145,
            "is_active": True,
        },
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0008_crmlead_dynamic_source_and_seed_lead_sources"),
    ]

    operations = [
        migrations.RunPython(seed_csv_import_lead_source, reverse_code=noop_reverse),
    ]
