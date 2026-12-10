import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def backfill_statuses_and_alert_cycles(apps, schema_editor):
    OwnerContract = apps.get_model("contracts", "OwnerContract")
    ContractAlertLog = apps.get_model("contracts", "ContractAlertLog")

    # Convert any legacy DRAFT / SENT contracts to EXECUTED before narrowing choices
    OwnerContract.objects.filter(status__in=["DRAFT", "SENT"]).update(status="EXECUTED")

    # Backfill cycle_expiration_date on any existing ContractAlertLog rows
    for log in ContractAlertLog.objects.filter(cycle_expiration_date__isnull=True).select_related("contract"):
        log.cycle_expiration_date = log.contract.expiration_date
        log.save(update_fields=["cycle_expiration_date"])


class Migration(migrations.Migration):

    dependencies = [
        ("contracts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="contractalertlog",
            name="cycle_expiration_date",
            field=models.DateField(db_index=True, null=True),
        ),
        migrations.RunPython(
            backfill_statuses_and_alert_cycles,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="contractalertlog",
            name="cycle_expiration_date",
            field=models.DateField(db_index=True),
        ),
        migrations.RemoveConstraint(
            model_name="contractalertlog",
            name="uniq_contract_alert_sent",
        ),
        migrations.AddConstraint(
            model_name="contractalertlog",
            constraint=models.UniqueConstraint(
                condition=models.Q(("delivery_status", "SENT")),
                fields=("contract", "milestone", "channel", "recipient", "cycle_expiration_date"),
                name="uniq_contract_alert_sent_per_cycle",
            ),
        ),
        migrations.AlterField(
            model_name="ownercontract",
            name="pos_owner_id",
            field=models.IntegerField(db_index=True),
        ),
        migrations.AlterField(
            model_name="ownercontract",
            name="status",
            field=models.CharField(
                choices=[
                    ("EXECUTED", "Executed"),
                    ("EXPIRED", "Expired"),
                    ("TERMINATED", "Terminated"),
                ],
                default="EXECUTED",
                max_length=15,
            ),
        ),
        migrations.AddConstraint(
            model_name="ownercontract",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "EXECUTED")),
                fields=("pos_owner_id",),
                name="uniq_executed_contract_per_owner",
            ),
        ),
        migrations.AlterField(
            model_name="contractdocument",
            name="contract",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="documents",
                to="contracts.ownercontract",
            ),
        ),
        migrations.CreateModel(
            name="OwnerContractExemption",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("pos_owner_id", models.IntegerField(unique=True)),
                (
                    "reason",
                    models.CharField(
                        default="Executive / No Contract Required",
                        max_length=120,
                    ),
                ),
                ("exempted_at", models.DateTimeField(auto_now_add=True)),
                (
                    "exempted_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="contract_exemptions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-exempted_at", "pos_owner_id"],
            },
        ),
    ]
