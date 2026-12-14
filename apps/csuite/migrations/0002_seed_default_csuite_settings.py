from django.db import migrations


def seed_csuite_settings(apps, schema_editor):
    CsuiteSettings = apps.get_model("csuite", "CsuiteSettings")
    CsuiteSettings.objects.get_or_create(pk=1)


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("csuite", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_csuite_settings, reverse_noop),
    ]
