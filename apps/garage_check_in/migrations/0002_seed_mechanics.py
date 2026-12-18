from decimal import Decimal

from django.db import migrations

SEED_MECHANICS = [
    ("Abdoul", 1),
    ("Carlos", 2),
    ("Dan", 3),
    ("Duban", 4),
    ("Hugo", 5),
    ("Jose", 6),
    ("Marcelo", 7),
    ("Patricio", 8),
    ("Timmy", 9),
]


def seed_garage_defaults(apps, schema_editor):
    GarageCheckInSettings = apps.get_model("garage_check_in", "GarageCheckInSettings")
    GarageMechanic = apps.get_model("garage_check_in", "GarageMechanic")

    GarageCheckInSettings.objects.get_or_create(
        pk=1,
        defaults={
            "high_installments_threshold": Decimal("1200.00"),
            "high_balance_threshold": Decimal("1200.00"),
            "flag_expired_state_inspection": True,
        },
    )

    for name, sort_order in SEED_MECHANICS:
        GarageMechanic.objects.get_or_create(
            name=name,
            defaults={
                "is_active": True,
                "sort_order": sort_order,
            },
        )


def reverse_seed(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("garage_check_in", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_garage_defaults, reverse_seed),
    ]
