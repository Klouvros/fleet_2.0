from django.db import migrations, models
from django.db.models import F


def backfill_completed_at(apps, schema_editor):
    DriverChangeRequest = apps.get_model("driver_requests", "DriverChangeRequest")
    DriverChangeRequest.objects.filter(
        is_cancelled=False,
        bekmans_done=True,
        curb_done=True,
        charged_done=True,
        ins_done=True,
        completed_at__isnull=True,
    ).update(completed_at=F("updated_at"))


def reverse_backfill(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("driver_requests", "0001_initial"),
    ]

    operations = [
        migrations.RenameField(
            model_name="driverchangerequest",
            old_name="hic_done",
            new_name="ins_done",
        ),
        migrations.RenameField(
            model_name="driverchangerequest",
            old_name="hic_done_at",
            new_name="ins_done_at",
        ),
        migrations.RenameField(
            model_name="driverchangerequest",
            old_name="hic_done_by",
            new_name="ins_done_by",
        ),
        migrations.AddField(
            model_name="driverchangerequest",
            name="bekmans_override",
            field=models.BooleanField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="driverchangerequest",
            name="completed_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        migrations.RunPython(backfill_completed_at, reverse_backfill),
    ]
