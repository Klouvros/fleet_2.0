from django.db import migrations


DEFAULT_TEMPLATES = (
    (
        "TLC Inspection Notice",
        "Hi {NAME}, reminder: TLC Inspection for Medallion {MEDALLION} is scheduled for {INSPECTION}. Please arrive on time.",
    ),
    (
        "Mile Run Due Notice",
        "Hi {NAME}, reminder: Vehicle {MEDALLION} is due for a Mile Run by {MILERUN}. Please complete this promptly.",
    ),
    (
        "State Inspection Due Notice",
        "Hi {NAME}, reminder: NYS State Inspection for Medallion {MEDALLION} expires on {STATE_INSPECTION}. Please get this completed before expiration.",
    ),
    (
        "Urgent Garage Alert",
        "Hi {NAME}, please contact dispatch immediately regarding Medallion {MEDALLION}.",
    ),
)

DEFAULT_RULES = (
    (
        "TLC Inspection (3-Day Notice)",
        "TLC_INSPECTION",
        3,
        "Hi {NAME}, reminder: TLC Inspection for Medallion {MEDALLION} is scheduled for {INSPECTION}. Please arrive on time.",
    ),
    (
        "Mile Run (7-Day Notice)",
        "MILE_RUN",
        7,
        "Hi {NAME}, reminder: Vehicle {MEDALLION} is due for a Mile Run by {MILERUN}. Please complete this promptly.",
    ),
    (
        "State Inspection (14-Day Notice)",
        "STATE_INSPECTION",
        14,
        "Hi {NAME}, reminder: NYS State Inspection for Medallion {MEDALLION} expires on {STATE_INSPECTION}. Please get this completed before expiration.",
    ),
)


def seed_defaults(apps, schema_editor):
    SmsTemplate = apps.get_model("sms", "SmsTemplate")
    SmsAutomationRule = apps.get_model("sms", "SmsAutomationRule")

    for title, body in DEFAULT_TEMPLATES:
        SmsTemplate.objects.get_or_create(
            title=title,
            defaults={"body": body},
        )

    for title, rule_type, days_before, template_body in DEFAULT_RULES:
        SmsAutomationRule.objects.get_or_create(
            title=title,
            defaults={
                "rule_type": rule_type,
                "days_before": days_before,
                "template_body": template_body,
                "is_active": True,
            },
        )


def reverse_seed(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("sms", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_defaults, reverse_seed),
    ]
