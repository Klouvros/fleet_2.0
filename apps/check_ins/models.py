import re

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.notifications.crypto import decrypt_secret, encrypt_secret

REDUNDANT_REASON_RELATIONSHIPS = frozenset(
    {
        "Looking to Buy/Sell a Medallion",
        "Driver Looking to Lease",
        "Current Medallion Owner Leasing to QML",
        "New Medallion Owner Looking to Lease to QML",
    }
)


class SlackCheckInSettings(models.Model):
    """Singleton (pk=1) storing Admin-managed Slack Incoming Webhook configuration."""

    is_enabled = models.BooleanField(default=True)
    encrypted_webhook_url = models.TextField(blank=True, default="")
    channel_label = models.CharField(max_length=80, blank=True, default="#check-in")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_slack_checkin_settings",
    )

    class Meta:
        verbose_name = "Check-In Slack Settings"
        verbose_name_plural = "Check-In Slack Settings"

    @classmethod
    def get_solo(cls) -> "SlackCheckInSettings":
        obj, _ = cls.objects.get_or_create(
            pk=1,
            defaults={
                "is_enabled": True,
                "channel_label": "#check-in",
            },
        )
        return obj

    def set_webhook_url(self, raw_url: str) -> None:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            self.encrypted_webhook_url = ""
            return
        if not cleaned.startswith("https://"):
            raise ValueError("Slack Incoming Webhook URL must start with https://")
        self.encrypted_webhook_url = encrypt_secret(cleaned)

    def get_webhook_url(self) -> str:
        if not self.encrypted_webhook_url:
            return ""
        return decrypt_secret(self.encrypted_webhook_url)

    @property
    def has_webhook_url(self) -> bool:
        return bool((self.encrypted_webhook_url or "").strip())

    def __str__(self) -> str:
        status = "Enabled" if self.is_enabled else "Disabled"
        return f"Check-In Slack ({self.channel_label or '#check-in'} — {status})"


class CheckInAssignee(models.Model):
    """Assignable Check-In Reps and Groups with Slack Member ID tagging."""

    name = models.CharField(max_length=80, unique=True)
    is_group = models.BooleanField(default=False)
    slack_user_ids = models.CharField(max_length=255, blank=True, default="")
    member_labels = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["is_group", "sort_order", "name"]
        verbose_name = "Check-In Assignee"
        verbose_name_plural = "Check-In Assignees"

    def clean_slack_id_list(self) -> list[str]:
        raw = (self.slack_user_ids or "").strip()
        if not raw:
            return []
        tokens = re.split(r"[,\s]+", raw)
        cleaned: list[str] = []
        seen: set[str] = set()
        for token in tokens:
            uid = token.strip().lstrip("<@").rstrip(">").strip()
            if uid and uid not in seen:
                seen.add(uid)
                cleaned.append(uid)
        return cleaned

    def format_slack_mentions(self) -> str:
        ids = self.clean_slack_id_list()
        if not ids:
            return self.name
        return " ".join(f"<@{uid}>" for uid in ids)

    def __str__(self) -> str:
        return f"{self.name} (Group)" if self.is_group else self.name


class CheckInRecord(models.Model):
    """Visitor check-in, rep assignment, and service completion record."""

    class Relationship(models.TextChoices):
        CURRENT_QML_DRIVER = "Current QML Driver", "Current QML Driver"
        NEW_DRIVER = "New Driver", "New Driver"
        DRIVER_LOOKING_TO_LEASE = "Driver Looking to Lease", "Driver Looking to Lease"
        BUY_SELL_MEDALLION = (
            "Looking to Buy/Sell a Medallion",
            "Looking to Buy/Sell a Medallion",
        )
        CURRENT_OWNER_LEASING = (
            "Current Medallion Owner Leasing to QML",
            "Current Medallion Owner Leasing to QML",
        )
        NEW_OWNER_LEASING = (
            "New Medallion Owner Looking to Lease to QML",
            "New Medallion Owner Looking to Lease to QML",
        )
        SPEAK_TO_REP_OTHER = (
            "Speak to Specific Rep/Other",
            "Speak to Specific Rep/Other",
        )

    MEDALLION_OWNER_RELATIONSHIPS = frozenset(
        {
            Relationship.BUY_SELL_MEDALLION,
            Relationship.CURRENT_OWNER_LEASING,
            Relationship.NEW_OWNER_LEASING,
        }
    )

    checked_in_at = models.DateTimeField(default=timezone.now, db_index=True)
    relationship = models.CharField(
        max_length=60,
        choices=Relationship.choices,
        db_index=True,
    )

    # Visitor / Driver fields
    hack_license = models.CharField(max_length=40, blank=True, default="", db_index=True)
    medallion_no = models.CharField(max_length=40, blank=True, default="", db_index=True)
    visitor_name = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    email = models.CharField(max_length=150, blank=True, default="")
    driver_role_snapshot = models.CharField(max_length=40, blank=True, default="")
    lease_type_snapshot = models.CharField(max_length=30, blank=True, default="")
    reason_for_visit = models.TextField(blank=True, default="")
    how_heard = models.CharField(max_length=120, blank=True, default="")

    # Medallion Owner / Buy-Sell conditional fields
    buy_or_sell = models.CharField(max_length=30, blank=True, default="")
    owner_medallions_or_corp = models.CharField(max_length=150, blank=True, default="")
    has_medallion_loan = models.BooleanField(null=True, blank=True)
    loan_payoff_estimate = models.CharField(max_length=60, blank=True, default="")

    # Assignment & Service lifecycle
    assigned_to = models.ForeignKey(
        CheckInAssignee,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="check_ins",
    )
    assigned_at = models.DateTimeField(null=True, blank=True)
    serviced = models.BooleanField(default=False, db_index=True)
    serviced_at = models.DateTimeField(null=True, blank=True)
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="check_ins_created",
    )
    serviced_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="check_ins_serviced",
    )
    resolution_notes = models.TextField(blank=True, default="")
    last_slack_status = models.CharField(max_length=25, blank=True, default="")

    class Meta:
        ordering = ["-checked_in_at", "-id"]
        verbose_name = "Check-In Record"
        verbose_name_plural = "Check-In Records"

    def save(self, *args, **kwargs):
        self.hack_license = (self.hack_license or "").strip().upper()
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.visitor_name = (self.visitor_name or "").strip()
        self.phone = (self.phone or "").strip()
        self.email = (self.email or "").strip()
        self.reason_for_visit = (self.reason_for_visit or "").strip()
        super().save(*args, **kwargs)

    @property
    def wait_minutes(self) -> int:
        end_time = self.serviced_at if (self.serviced and self.serviced_at) else timezone.now()
        if not self.checked_in_at or not end_time:
            return 0
        delta_seconds = max(0, int((end_time - self.checked_in_at).total_seconds()))
        return delta_seconds // 60

    @property
    def wait_display(self) -> str:
        mins = self.wait_minutes
        if mins < 60:
            return f"{mins}m"
        hours, rem = divmod(mins, 60)
        return f"{hours}h {rem}m"

    @property
    def wait_severity(self) -> str:
        mins = self.wait_minutes
        if mins >= 20:
            return "red"
        if mins >= 10:
            return "amber"
        return "green"

    @property
    def is_medallion_owner_inquiry(self) -> bool:
        return self.relationship in self.MEDALLION_OWNER_RELATIONSHIPS

    @property
    def display_medallion(self) -> str:
        return (self.medallion_no or "").strip() or (self.owner_medallions_or_corp or "").strip()

    def __str__(self) -> str:
        label = self.visitor_name or self.hack_license or "Visitor"
        return f"{label} ({self.relationship})"


class CheckInSlackLog(models.Model):
    """Append-only delivery audit log for Check-In Slack webhook notifications."""

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED_DISABLED = "SKIPPED_DISABLED", "Skipped (Disabled)"
        TEST_SENT = "TEST_SENT", "Test Sent"
        TEST_FAILED = "TEST_FAILED", "Test Failed"

    check_in = models.ForeignKey(
        CheckInRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="slack_logs",
    )
    assignee_name = models.CharField(max_length=80, blank=True, default="")
    status = models.CharField(max_length=30, choices=Status.choices)
    payload_preview = models.TextField(blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Check-In Slack Log"
        verbose_name_plural = "Check-In Slack Logs"

    def __str__(self) -> str:
        return f"{self.status} | {self.assignee_name or 'Test'} @ {self.created_at}"
