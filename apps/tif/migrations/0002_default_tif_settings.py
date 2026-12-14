from decimal import Decimal

from django.db import migrations


def seed_default_tif_settings(apps, schema_editor):
    TifSettings = apps.get_model("tif", "TifSettings")
    TifSettings.objects.get_or_create(
        pk=1,
        defaults={
            "wav_model_keywords": "Sienna, Transit, NV200",
            "auto_create_on_hack_up": True,
            "app_email_enabled": True,
            "app_notification_recipients": "",
            "default_hack_up_amount": Decimal("20000.00"),
            "default_quarterly_rate": Decimal("625.00"),
            "trip_threshold": 750,
            "missing_payment_grace_days": 75,
            "operational_miss_rate_pct": Decimal("25.00"),
            "estimated_growth_rate_pct": Decimal("10.00"),
            "retirement_years": Decimal("7.00"),
            "forecast_fleet_scope": "ALL_ACTIVE",
        },
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("tif", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_default_tif_settings, noop_reverse),
    ]
