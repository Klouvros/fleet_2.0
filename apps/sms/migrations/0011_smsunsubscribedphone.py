from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion

_UNSUB_MARKERS = (
    "unsubscrib",
    "opt-out",
    "opted out",
    "opt out",
    "do not message",
    "dnm",
    "blacklist",
    "blocklist",
    "replied stop",
)


def _is_unsub_err(text: str | None) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _UNSUB_MARKERS)


def backfill_unsubscribed_phones(apps, schema_editor):
    SmsMessageLog = apps.get_model("sms", "SmsMessageLog")
    SmsUnsubscribedPhone = apps.get_model("sms", "SmsUnsubscribedPhone")

    # Inspect latest SENT vs FAILED logs per phone
    latest_sent_by_phone = {}
    for phone, created_at in (
        SmsMessageLog.objects.filter(status="SENT")
        .exclude(phone="")
        .values_list("phone", "created_at")
    ):
        prev = latest_sent_by_phone.get(phone)
        if prev is None or created_at > prev:
            latest_sent_by_phone[phone] = created_at

    unsub_by_phone = {}
    for phone, err, created_at in (
        SmsMessageLog.objects.filter(status="FAILED")
        .exclude(phone="")
        .order_by("created_at")
        .values_list("phone", "error_details", "created_at")
    ):
        if not _is_unsub_err(err):
            continue
        sent_at = latest_sent_by_phone.get(phone)
        if sent_at and sent_at > created_at:
            continue
        unsub_by_phone[phone] = (err or "")[:350]

    for phone, err in unsub_by_phone.items():
        SmsUnsubscribedPhone.objects.get_or_create(
            phone=phone,
            defaults={
                "restriction_type": "dnm",
                "last_error": err,
                "is_resolved": False,
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("sms", "0010_monthly_outreach_and_contacts"),
    ]

    operations = [
        migrations.CreateModel(
            name="SmsUnsubscribedPhone",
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
                ("phone", models.CharField(max_length=25, unique=True)),
                (
                    "restriction_type",
                    models.CharField(blank=True, default="dnm", max_length=40),
                ),
                (
                    "last_error",
                    models.CharField(blank=True, default="", max_length=350),
                ),
                ("first_detected_at", models.DateTimeField(auto_now_add=True)),
                ("last_detected_at", models.DateTimeField(auto_now=True)),
                ("last_unblock_attempt_at", models.DateTimeField(blank=True, null=True)),
                (
                    "last_unblock_result",
                    models.CharField(blank=True, default="", max_length=350),
                ),
                ("is_resolved", models.BooleanField(db_index=True, default=False)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                (
                    "resolved_by",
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
                "verbose_name": "Unsubscribed SMS Phone",
                "verbose_name_plural": "Unsubscribed SMS Phones",
                "ordering": ["-last_detected_at", "phone"],
            },
        ),
        migrations.RunPython(backfill_unsubscribed_phones, migrations.RunPython.noop),
    ]
