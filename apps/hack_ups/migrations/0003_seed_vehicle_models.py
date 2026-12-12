from django.db import migrations

INITIAL_VEHICLE_MODELS = (
    ("SIENNA", 10),
    ("RAV 4", 20),
    ("TRANSIT", 30),
    ("ESCAPE", 40),
    ("NV200", 50),
    ("CAMRY", 60),
    ("PRIUS", 70),
)


def seed_vehicle_models(apps, schema_editor):
    VehicleModel = apps.get_model("hack_ups", "VehicleModel")
    for name, sort_order in INITIAL_VEHICLE_MODELS:
        VehicleModel.objects.get_or_create(
            name=name,
            defaults={
                "is_active": True,
                "sort_order": sort_order,
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hack_ups", "0002_remove_agent_reserved_tlc_add_vehicle_model"),
    ]

    operations = [
        migrations.RunPython(
            seed_vehicle_models,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
