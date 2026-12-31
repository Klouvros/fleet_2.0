from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("contracts", "0002_contracts_ux_and_rules"),
    ]

    operations = [
        migrations.CreateModel(
            name="ContractAlertSettings",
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
                (
                    "ops_emails",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Comma or newline-separated Operations email recipients for contract alerts (falls back to CONTRACTS_OPS_EMAILS env if blank).",
                    ),
                ),
                (
                    "mgmt_emails",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Comma or newline-separated Management email recipients for urgent alerts & Monday heartbeat (falls back to CONTRACTS_MGMT_EMAILS env if blank).",
                    ),
                ),
                (
                    "mgmt_sms_numbers",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Comma or newline-separated Management SMS numbers for urgent alerts (falls back to CONTRACTS_MGMT_SMS_NUMBERS env if blank).",
                    ),
                ),
                ("urgent_window_days", models.PositiveSmallIntegerField(default=14)),
                ("review_window_days", models.PositiveSmallIntegerField(default=60)),
                ("monday_heartbeat_enabled", models.BooleanField(default=True)),
                ("sms_alerts_enabled", models.BooleanField(default=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Contract Alert Settings",
                "verbose_name_plural": "Contract Alert Settings",
            },
        ),
    ]
