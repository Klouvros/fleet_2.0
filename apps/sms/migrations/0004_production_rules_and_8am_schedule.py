from django.db import migrations


PLACEHOLDER_RULE_TITLES = (
    "TLC Inspection (3-Day Notice)",
    "Mile Run (7-Day Notice)",
    "State Inspection (14-Day Notice)",
)

TLC_BODY = (
    "Hi {NAME}, reminder: TLC Inspection for Medallion {MEDALLION} is scheduled for {INSPECTION}. "
    "Go to 24-55 BQE WEST WOODSIDE. Yes, bring your car to QML garage to get checked out Weds-Friday "
    "before your TLC inspection date. Please ensure the vehicle is brought in on that date and time "
    "to avoid receiving a $100 ticket."
)

MILE_RUN_BODY = (
    "Hi {NAME}, reminder: Vehicle {MEDALLION} is due for a Mile Run by {MILERUN}. "
    "Go to 11-11 34th Avenue -YES, You may go early before the date to get this done, "
    "failure to get this done on time will result in a Ticket."
)

STATE_INSP_BODY = (
    "Hi {NAME}. NYS State Inspection for Medallion {MEDALLION} expires {STATE_INSPECTION}. "
    "Get it done before expiration."
)

PRODUCTION_RULES = (
    ("TLC Inspection 2 Week Notice", "TLC_INSPECTION", 14, TLC_BODY),
    ("TLC Inspection 7 Days Notice", "TLC_INSPECTION", 7, TLC_BODY),
    ("TLC Inspection 1 Day Notice", "TLC_INSPECTION", 1, TLC_BODY),
    ("Mile Run 30 Day Notice", "MILE_RUN", 30, MILE_RUN_BODY),
    ("Mile Run 15 Days Notice", "MILE_RUN", 15, MILE_RUN_BODY),
    ("Mile Run 7 Days Notice", "MILE_RUN", 7, MILE_RUN_BODY),
    ("State Inspection 30 Days Notice", "STATE_INSPECTION", 30, STATE_INSP_BODY),
    ("State Inspection 15 day Notice", "STATE_INSPECTION", 15, STATE_INSP_BODY),
    ("State Inspection 7 Day Notice", "STATE_INSPECTION", 7, STATE_INSP_BODY),
)


def apply_production_rules_and_schedule(apps, schema_editor):
    JustCallSettings = apps.get_model("sms", "JustCallSettings")
    SmsAutomationRule = apps.get_model("sms", "SmsAutomationRule")

    cfg, _ = JustCallSettings.objects.get_or_create(pk=1)
    cfg.daily_trigger_hour = 8
    cfg.save(update_fields=["daily_trigger_hour"])

    SmsAutomationRule.objects.filter(title__in=PLACEHOLDER_RULE_TITLES).delete()

    for title, rule_type, days_before, template_body in PRODUCTION_RULES:
        SmsAutomationRule.objects.update_or_create(
            title=title,
            defaults={
                "rule_type": rule_type,
                "days_before": days_before,
                "template_body": template_body,
                "is_active": True,
            },
        )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("sms", "0003_mms_media_and_trigger_hour_default"),
    ]

    operations = [
        migrations.RunPython(apply_production_rules_and_schedule, noop_reverse),
    ]
