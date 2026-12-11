from django.db import migrations


def seed_default_smtp_and_rules(apps, schema_editor):
    SmtpSettings = apps.get_model("notifications", "SmtpSettings")
    NotificationRule = apps.get_model("notifications", "NotificationRule")

    SmtpSettings.objects.get_or_create(
        pk=1,
        defaults={
            "master_enabled": True,
            "host": "smtp.gmail.com",
            "port": 587,
            "use_tls": True,
            "use_ssl": False,
            "username": "kosta@qmltaxi.com",
            "encrypted_password": "",
            "from_email": "kosta@qmltaxi.com",
            "from_name": "Fleet 2.0 Alerts",
        },
    )

    NotificationRule.objects.get_or_create(
        rule_key="medallion_roster_change",
        defaults={
            "name": "Medallion Added or Removed",
            "description": (
                "Sends an email whenever an active medallion is added to or "
                "removed from Bekman's active roster."
            ),
            "is_enabled": True,
            "recipients": "kosta@qmltaxi.com",
        },
    )


class Migration(migrations.Migration):

    dependencies = [
        ("notifications", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            seed_default_smtp_and_rules,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
