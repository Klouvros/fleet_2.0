# Generated for Fleet 2.0 Theme & Dark Mode System (ops schema only)

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0010_tenantconfig_and_ops_cleanup"),
    ]

    operations = [
        migrations.AddField(
            model_name="tenantconfig",
            name="default_theme",
            field=models.CharField(
                choices=[
                    ("fleet_blue", "Fleet Blue"),
                    ("nyc_taxi", "NYC Taxi"),
                    ("emerald_ops", "Emerald Ops"),
                    ("steel_slate", "Steel Slate"),
                    ("crimson_dispatch", "Crimson Dispatch"),
                    ("ocean_teal", "Ocean Teal"),
                ],
                default="fleet_blue",
                help_text="Org-wide default color theme inherited by login, /apply/, kiosk, QR cards, and first-time staff sessions.",
                max_length=32,
            ),
        ),
    ]
