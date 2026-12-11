import json
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import models

from apps.notifications.crypto import decrypt_secret, encrypt_secret


def validate_service_account_json(raw_json_str: str) -> dict:
    """Validate Google Service Account JSON payload and return parsed dict."""
    if not raw_json_str or not raw_json_str.strip():
        raise ValueError("Service Account JSON cannot be empty.")
    try:
        data = json.loads(raw_json_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON format: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise ValueError("Service Account JSON must be a JSON object.")
    if data.get("type") != "service_account":
        raise ValueError('JSON must contain "type": "service_account".')

    client_email = str(data.get("client_email") or "").strip()
    if not client_email or "@" not in client_email:
        raise ValueError('Service Account JSON is missing a valid "client_email".')

    private_key = str(data.get("private_key") or "").strip()
    if not private_key:
        raise ValueError('Service Account JSON is missing a valid "private_key".')

    return data


class SmtpSettings(models.Model):
    """Singleton (pk=1) Admin-managed Gmail REST API email configuration stored in the ops schema."""

    master_enabled = models.BooleanField(default=True)
    from_email = models.EmailField(default="kosta@qmltaxi.com", blank=True)
    from_name = models.CharField(max_length=120, default="Fleet 2.0 Alerts", blank=True)
    encrypted_service_account_json = models.TextField(blank=True, default="")
    service_account_client_email = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_smtp_settings",
    )

    class Meta:
        verbose_name = "Email Settings"
        verbose_name_plural = "Email Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "SmtpSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_service_account_json(self, raw_json_str: str) -> None:
        data = validate_service_account_json(raw_json_str)
        self.service_account_client_email = str(data["client_email"]).strip()[:255]
        self.encrypted_service_account_json = encrypt_secret(raw_json_str)

    def get_service_account_info(self) -> dict | None:
        if not self.encrypted_service_account_json:
            return None
        decrypted = decrypt_secret(self.encrypted_service_account_json)
        return json.loads(decrypted)

    @property
    def has_service_account_json(self) -> bool:
        return bool((self.encrypted_service_account_json or "").strip())

    @property
    def is_configured(self) -> bool:
        return bool(self.has_service_account_json and (self.from_email or "").strip())

    def __str__(self) -> str:
        return f"Email Settings (Gmail API: {self.service_account_client_email or 'Not Set'})"


class NotificationRule(models.Model):
    """Configurable automated email alert rule with individual On/Off toggle and recipients."""

    RULE_MEDALLION_ROSTER_CHANGE = "medallion_roster_change"

    rule_key = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    is_enabled = models.BooleanField(default=True)
    recipients = models.TextField(
        default="kosta@qmltaxi.com",
        blank=True,
        help_text="Comma or newline separated email addresses",
    )
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "rule_key"]

    def get_recipient_list(self) -> list[str]:
        """Parse, validate, and case-insensitively deduplicate configured recipient emails."""
        raw_tokens = re.split(r"[,;\r\n]+", self.recipients or "")
        seen: set[str] = set()
        valid: list[str] = []
        for token in raw_tokens:
            addr = token.strip()
            if not addr:
                continue
            try:
                validate_email(addr)
            except ValidationError:
                continue
            lowered = addr.lower()
            if lowered not in seen:
                seen.add(lowered)
                valid.append(addr)
        return valid

    def __str__(self) -> str:
        return f"{self.name} ({self.rule_key})"


class MedallionRosterSnapshot(models.Model):
    """Baseline snapshot of active medallions mirrored from Bekman's pos_mirror.pos_medallions."""

    medallion_no = models.CharField(max_length=50, unique=True)
    owner_name = models.CharField(max_length=255, blank=True, default="")
    plate = models.CharField(max_length=50, blank=True, default="")
    vehicle_summary = models.CharField(max_length=150, blank=True, default="")
    status = models.CharField(max_length=50, blank=True, default="")
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["medallion_no"]

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.owner_name})"


class NotificationDeliveryLog(models.Model):
    """Append-only delivery and check history for automated notifications and test emails."""

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED_DISABLED = "SKIPPED_DISABLED", "Skipped (Disabled)"
        BASELINE_SEEDED = "BASELINE_SEEDED", "Baseline Seeded"
        DRY_RUN = "DRY_RUN", "Dry Run"

    rule = models.ForeignKey(
        NotificationRule,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="delivery_logs",
    )
    rule_key = models.CharField(max_length=80, db_index=True)
    status = models.CharField(max_length=30, choices=Status.choices)
    recipients = models.TextField(blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.rule_key} [{self.status}] @ {self.created_at}"
