from decimal import Decimal

from django.db import migrations


def seed_insurance_settings(apps, schema_editor):
    InsuranceSettings = apps.get_model("insurance", "InsuranceSettings")
    InsuranceSettings.objects.get_or_create(
        pk=1,
        defaults={
            "base_rate_mod": Decimal("5551.00"),
            "base_rate_dov": Decimal("9671.00"),
            "base_rate_manager": Decimal("9671.00"),
            "base_rate_wkly": Decimal("11102.00"),
            "base_rate_default": Decimal("12325.00"),
            "broker_commission_pct": Decimal("9.00"),
        },
    )


def unseed_insurance_settings(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("insurance", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_insurance_settings, unseed_insurance_settings),
    ]
