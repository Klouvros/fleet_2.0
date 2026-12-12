from django.db import migrations


SEED_GROUPS = [
    ("Accidents", "U03KDV6S4P3,U047LB8UR7B,U0445DBRCSW", "Maggie, Kelly, Peter", 1),
    ("Customer Service", "", "Configure members in Settings", 2),
]

SEED_REPS = [
    ("Renu", "U018BCQPBB4", 1),
    ("Peter", "U0445DBRCSW", 2),
    ("Evan", "U03PJU2GJLB", 3),
    ("Maggie", "U03KDV6S4P3", 4),
    ("Tommy", "U03F8KKQUSC", 5),
    ("Taisha", "UAEUWJ72B", 6),
    ("Kelly", "U047LB8UR7B", 7),
    ("Salomi", "U01C2MYEAS1", 8),
    ("Monica", "U03E8L48PL1", 9),
]


def seed_check_in_defaults(apps, schema_editor):
    SlackCheckInSettings = apps.get_model("check_ins", "SlackCheckInSettings")
    CheckInAssignee = apps.get_model("check_ins", "CheckInAssignee")

    SlackCheckInSettings.objects.get_or_create(
        pk=1,
        defaults={
            "is_enabled": True,
            "encrypted_webhook_url": "",
            "channel_label": "#check-in",
        },
    )

    for name, slack_ids, labels, sort_order in SEED_GROUPS:
        CheckInAssignee.objects.get_or_create(
            name=name,
            defaults={
                "is_group": True,
                "slack_user_ids": slack_ids,
                "member_labels": labels,
                "is_active": True,
                "sort_order": sort_order,
            },
        )

    for name, slack_ids, sort_order in SEED_REPS:
        CheckInAssignee.objects.get_or_create(
            name=name,
            defaults={
                "is_group": False,
                "slack_user_ids": slack_ids,
                "member_labels": "",
                "is_active": True,
                "sort_order": sort_order,
            },
        )


def reverse_seed(apps, schema_editor):
    # Preserve seeded records safely on reverse; no destructive delete needed.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("check_ins", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_check_in_defaults, reverse_seed),
    ]
