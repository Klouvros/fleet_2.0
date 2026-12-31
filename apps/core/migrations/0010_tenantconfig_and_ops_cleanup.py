from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def seed_default_tenant_config(apps, schema_editor):
    TenantConfig = apps.get_model("core", "TenantConfig")
    TenantConfig.objects.get_or_create(
        pk=1,
        defaults={
            "company_name": "Queens Medallion Leasing",
            "short_name": "QML",
            "public_base_url": "https://ops.qmlfleet2.com",
            "support_phone": "(718) 784-9292",
            "leasing_phone": "917-310-0331",
            "office_address_full": "21-03 44th Avenue, Long Island City, NY 11101",
            "office_address_short": "21-03 44th Ave LIC",
            "default_system_email": "kosta@qmltaxi.com",
            "default_driver_email": "drive@qmltaxi.com",
            "emergency_alert_email": "answerforceemergency@qmltaxi.com",
            "otp_totp_issuer": "Fleet 2.0 (QML)",
            "emergency_sms_prefix": "QML",
            "logo_path": "",
        },
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0009_grant_existing_ops_inspections_access"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="opsmodulesettings",
            name="require_audit_notes_on_override",
        ),
        migrations.CreateModel(
            name="TenantConfig",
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
                    "company_name",
                    models.CharField(default="Queens Medallion Leasing", max_length=120),
                ),
                (
                    "support_phone",
                    models.CharField(default="(718) 784-9292", max_length=40),
                ),
                (
                    "leasing_phone",
                    models.CharField(default="917-310-0331", max_length=40),
                ),
                (
                    "office_address_full",
                    models.CharField(
                        default="21-03 44th Avenue, Long Island City, NY 11101",
                        max_length=255,
                    ),
                ),
                (
                    "office_address_short",
                    models.CharField(default="21-03 44th Ave LIC", max_length=120),
                ),
                (
                    "emergency_alert_email",
                    models.EmailField(
                        default="answerforceemergency@qmltaxi.com", max_length=254
                    ),
                ),
                (
                    "emergency_sms_prefix",
                    models.CharField(
                        default="QML",
                        help_text="Strict GSM-7 ASCII tag used in emergency SMS headers (e.g. [QML EMERGENCY]).",
                        max_length=24,
                    ),
                ),
                (
                    "logo_path",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Optional relative image path under static/ (e.g. icons/icon-192.png) for Typst PDFs and print headers.",
                        max_length=255,
                    ),
                ),
                ("short_name", models.CharField(default="QML", max_length=24)),
                (
                    "public_base_url",
                    models.URLField(
                        default="https://ops.qmlfleet2.com", max_length=255
                    ),
                ),
                (
                    "default_system_email",
                    models.EmailField(default="kosta@qmltaxi.com", max_length=254),
                ),
                (
                    "default_driver_email",
                    models.EmailField(default="drive@qmltaxi.com", max_length=254),
                ),
                (
                    "otp_totp_issuer",
                    models.CharField(default="Fleet 2.0 (QML)", max_length=64),
                ),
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
                "verbose_name": "Tenant Configuration",
                "verbose_name_plural": "Tenant Configuration",
            },
        ),
        migrations.RunPython(seed_default_tenant_config, noop_reverse),
    ]
