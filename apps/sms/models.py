import json
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.notifications.crypto import decrypt_secret, encrypt_secret

MAX_SMS_LENGTH = 1600
MMS_SEGMENT_EQUIVALENT = 3
STUCK_SENDING_MINUTES = 5
ALLOWED_MMS_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/gif"})


def _split_media_urls(raw: str) -> list[str]:
    return [u.strip() for u in (raw or "").split(",") if u.strip()]


class SmsMediaAsset(models.Model):
    """Uploaded MMS image asset served publicly via unguessable UUID token."""

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    file = models.FileField(upload_to="sms_media/%Y/%m/")
    original_filename = models.CharField(max_length=200)
    content_type = models.CharField(max_length=60)
    size_bytes = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SMS Media Asset"
        verbose_name_plural = "SMS Media Assets"

    def get_public_url(self, base_url: str | None = None) -> str:
        if base_url is not None:
            base = base_url.rstrip("/")
        else:
            from apps.core.models import TenantConfig

            base = TenantConfig.get_cached_values()["public_base_url"]
        return f"{base}/sms-media/{self.token}/"

    def __str__(self) -> str:
        return f"{self.original_filename} ({self.token})"


class JustCallSettings(models.Model):
    """Singleton (pk=1) Admin-managed JustCall SMS v2.1 configuration stored in ops schema."""

    is_enabled = models.BooleanField(default=True)
    encrypted_api_key = models.TextField(blank=True, default="")
    encrypted_api_secret = models.TextField(blank=True, default="")
    from_number = models.CharField(max_length=25, blank=True, default="")
    pacing_ms = models.PositiveIntegerField(
        default=1100,
        validators=[MinValueValidator(500), MaxValueValidator(5000)],
    )
    max_segments_per_job = models.PositiveIntegerField(
        default=1200,
        validators=[MinValueValidator(1), MaxValueValidator(50000)],
    )
    daily_segment_cap = models.PositiveIntegerField(
        default=1500,
        validators=[MinValueValidator(1), MaxValueValidator(100000)],
    )
    daily_automation_enabled = models.BooleanField(default=False)
    daily_trigger_hour = models.PositiveSmallIntegerField(
        default=8,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
    )
    last_auto_run_at = models.DateTimeField(null=True, blank=True)
    last_auto_run_date = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_justcall_settings",
    )

    class Meta:
        verbose_name = "JustCall Settings"
        verbose_name_plural = "JustCall Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        self.from_number = (self.from_number or "").strip()
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "JustCallSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_api_key(self, raw_key: str) -> None:
        cleaned = (raw_key or "").strip()
        if not cleaned:
            return
        self.encrypted_api_key = encrypt_secret(cleaned)

    def get_api_key(self) -> str:
        if not self.encrypted_api_key:
            return ""
        return decrypt_secret(self.encrypted_api_key)

    def set_api_secret(self, raw_secret: str) -> None:
        cleaned = (raw_secret or "").strip()
        if not cleaned:
            return
        self.encrypted_api_secret = encrypt_secret(cleaned)

    def get_api_secret(self) -> str:
        if not self.encrypted_api_secret:
            return ""
        return decrypt_secret(self.encrypted_api_secret)

    @property
    def has_api_key(self) -> bool:
        return bool((self.encrypted_api_key or "").strip())

    @property
    def has_api_secret(self) -> bool:
        return bool((self.encrypted_api_secret or "").strip())

    @property
    def is_configured(self) -> bool:
        return bool(
            (self.encrypted_api_key or "").strip()
            and (self.encrypted_api_secret or "").strip()
            and (self.from_number or "").strip()
        )

    @property
    def trigger_hour_display(self) -> str:
        hour = int(self.daily_trigger_hour or 0) % 24
        suffix = "AM" if hour < 12 else "PM"
        hour_12 = hour % 12 or 12
        return f"{hour_12}:00 {suffix} ET"

    @property
    def trigger_window_display(self) -> str:
        start_h = int(self.daily_trigger_hour or 0) % 24
        end_h = (start_h + 1) % 24
        start_suffix = "AM" if start_h < 12 else "PM"
        end_suffix = "AM" if end_h < 12 else "PM"
        start_12 = start_h % 12 or 12
        end_12 = end_h % 12 or 12
        return f"{start_12}:00 {start_suffix} – {end_12}:00 {end_suffix} ET"

    def __str__(self) -> str:
        return f"JustCall Settings ({self.from_number or 'Not Configured'})"


class SmsTemplate(models.Model):
    """Reusable SMS message template supporting merge tags."""

    title = models.CharField(max_length=120, unique=True)
    body = models.TextField()
    media_urls = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["title"]
        verbose_name = "SMS Template"
        verbose_name_plural = "SMS Templates"

    def save(self, *args, **kwargs):
        self.title = (self.title or "").strip()[:120]
        self.body = (self.body or "").strip()[:MAX_SMS_LENGTH]
        super().save(*args, **kwargs)

    @property
    def media_url_list(self) -> list[str]:
        return _split_media_urls(self.media_urls)

    def __str__(self) -> str:
        return self.title


class SmsAutomationRule(models.Model):
    """Daily automated reminder rule triggered N days before an inspection / mile run date."""

    class RuleType(models.TextChoices):
        TLC_INSPECTION = "TLC_INSPECTION", "TLC Inspection Date"
        MILE_RUN = "MILE_RUN", "Mile Run Date"
        STATE_INSPECTION = "STATE_INSPECTION", "State Inspection Date"

    title = models.CharField(max_length=120)
    rule_type = models.CharField(
        max_length=30,
        choices=RuleType.choices,
        db_index=True,
    )
    days_before = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(0), MaxValueValidator(90)],
    )
    template_body = models.TextField()
    media_urls = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["rule_type", "days_before", "title"]
        verbose_name = "SMS Automation Rule"
        verbose_name_plural = "SMS Automation Rules"

    def save(self, *args, **kwargs):
        self.title = (self.title or "").strip()[:120]
        self.template_body = (self.template_body or "").strip()[:MAX_SMS_LENGTH]
        super().save(*args, **kwargs)

    @property
    def media_url_list(self) -> list[str]:
        return _split_media_urls(self.media_urls)

    def __str__(self) -> str:
        return f"{self.title} ({self.days_before}d before {self.get_rule_type_display()})"


class SmsBatchJob(models.Model):
    """Queued / running / completed SMS batch dispatch job."""

    class Source(models.TextChoices):
        BATCH = "BATCH", "Batch"
        AUTO = "AUTO", "Automated"

    class Status(models.TextChoices):
        SCHEDULED = "SCHEDULED", "Scheduled"
        QUEUED = "QUEUED", "Queued"
        RUNNING = "RUNNING", "Running"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"
        FAILED = "FAILED", "Failed"

    label = models.CharField(max_length=150, default="Custom Batch")
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.BATCH,
        db_index=True,
    )
    message_template = models.TextField()
    media_urls = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    scheduled_for = models.DateTimeField(null=True, blank=True, db_index=True)
    refresh_recipients_at_send = models.BooleanField(default=True)
    dedupe_by_phone = models.BooleanField(default=True)
    audience_spec = models.JSONField(default=dict, blank=True)
    recipients_refreshed_at = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    total_count = models.PositiveIntegerField(default=0)
    estimated_segments = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    sent_segments = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sms_batch_jobs",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SMS Batch Job"
        verbose_name_plural = "SMS Batch Jobs"

    @property
    def processed_count(self) -> int:
        return self.sent_count + self.failed_count + self.skipped_count

    @property
    def progress_percent(self) -> int:
        if self.total_count <= 0:
            return 100
        return min(100, int((self.processed_count / self.total_count) * 100))

    @property
    def is_active(self) -> bool:
        return self.status in (self.Status.QUEUED, self.Status.RUNNING)

    @property
    def is_scheduled(self) -> bool:
        return self.status == self.Status.SCHEDULED

    @property
    def is_cancellable(self) -> bool:
        return self.status in (
            self.Status.SCHEDULED,
            self.Status.QUEUED,
            self.Status.RUNNING,
        )

    @property
    def media_url_list(self) -> list[str]:
        return _split_media_urls(self.media_urls)

    def __str__(self) -> str:
        return f"#{self.pk} {self.label} ({self.status})"


class SmsBatchRecipient(models.Model):
    """Individual queued recipient belonging to an SmsBatchJob."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENDING = "SENDING", "Sending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"
        CANCELLED = "CANCELLED", "Cancelled"

    job = models.ForeignKey(
        SmsBatchJob,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    medallion_no = models.CharField(max_length=20, blank=True, default="")
    hack_license = models.CharField(max_length=40, blank=True, default="")
    driver_name = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=25)
    rendered_body = models.TextField()
    media_urls = models.TextField(blank=True, default="")
    dedup_key = models.CharField(max_length=160, blank=True, default="", db_index=True)
    body_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    segment_count = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    claimed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    provider_message_id = models.CharField(max_length=80, blank=True, default="")
    error_message = models.CharField(max_length=350, blank=True, default="")
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "SMS Batch Recipient"
        verbose_name_plural = "SMS Batch Recipients"

    def __str__(self) -> str:
        return f"Job #{self.job_id} -> {self.phone} ({self.status})"


class SmsMessageLog(models.Model):
    """Permanent searchable SMS delivery audit log."""

    class Source(models.TextChoices):
        AUTO = "AUTO", "Automated"
        BATCH = "BATCH", "Batch"
        DIRECT = "DIRECT", "Direct / Test"

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE", "Skipped (Duplicate)"
        SKIPPED_DISABLED = "SKIPPED_DISABLED", "Skipped (Disabled)"
        SKIPPED_CAP = "SKIPPED_CAP", "Skipped (Segment Cap)"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        db_index=True,
    )
    label = models.CharField(max_length=150, blank=True, default="")
    batch_job = models.ForeignKey(
        SmsBatchJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="logs",
    )
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    hack_license = models.CharField(max_length=40, blank=True, default="")
    driver_name = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=25, blank=True, default="", db_index=True)
    status = models.CharField(
        max_length=25,
        choices=Status.choices,
        db_index=True,
    )
    provider_message_id = models.CharField(max_length=80, blank=True, default="")
    error_details = models.CharField(max_length=350, blank=True, default="")
    dedup_key = models.CharField(max_length=160, blank=True, default="", db_index=True)
    body_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    segment_count = models.PositiveSmallIntegerField(default=1)
    message_body = models.TextField(blank=True, default="")
    media_urls = models.TextField(blank=True, default="")
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SMS Message Log"
        verbose_name_plural = "SMS Message Logs"
        indexes = [
            models.Index(
                fields=["phone", "body_hash", "status", "created_at"],
                name="sms_log_dup24h_idx",
            ),
        ]

    @property
    def media_url_list(self) -> list[str]:
        return _split_media_urls(self.media_urls)

    def __str__(self) -> str:
        return f"{self.source} | {self.phone or self.medallion_no} | {self.status}"


class DriverEmailSettings(models.Model):
    """Singleton configuration (pk=1) for Driver Emailing via Google Workspace Gmail API (HTTPS 443)."""

    is_enabled = models.BooleanField(default=True)
    from_email = models.EmailField(default="drive@qmltaxi.com", blank=True)
    from_display_name = models.CharField(
        max_length=120,
        default="Queens Medallion Leasing",
    )
    reply_to = models.EmailField(blank=True, default="")
    encrypted_service_account_json = models.TextField(blank=True, default="")
    service_account_client_email = models.CharField(max_length=255, blank=True, default="")
    daily_send_cap = models.PositiveIntegerField(
        default=1500,
        validators=[MinValueValidator(1), MaxValueValidator(2000)],
    )
    batch_size = models.PositiveSmallIntegerField(
        default=25,
        validators=[MinValueValidator(1), MaxValueValidator(200)],
    )
    pacing_ms = models.PositiveIntegerField(
        default=350,
        validators=[MinValueValidator(0), MaxValueValidator(5000)],
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Driver Email Settings"
        verbose_name_plural = "Driver Email Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "DriverEmailSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_service_account_json(self, raw_json_str: str) -> None:
        from apps.notifications.models import validate_service_account_json

        data = validate_service_account_json(raw_json_str)
        self.service_account_client_email = str(data["client_email"]).strip()[:255]
        self.encrypted_service_account_json = encrypt_secret(raw_json_str)

    def clear_service_account_override(self) -> None:
        self.encrypted_service_account_json = ""
        self.service_account_client_email = ""

    def get_own_service_account_info(self) -> dict | None:
        if not (self.encrypted_service_account_json or "").strip():
            return None
        decrypted = decrypt_secret(self.encrypted_service_account_json)
        return json.loads(decrypted)

    @property
    def has_service_account_override(self) -> bool:
        return bool((self.encrypted_service_account_json or "").strip())

    def resolve_service_account_info(self) -> tuple[dict | None, str, str]:
        """
        Return (service_account_info, source, client_email) where source is
        'override', 'inherited' (from Notifications SmtpSettings), or 'none'.
        """
        if self.has_service_account_override:
            info = self.get_own_service_account_info()
            client_email = (
                self.service_account_client_email
                or (info.get("client_email") if isinstance(info, dict) else "")
                or ""
            ).strip()
            return info, "override", client_email

        from apps.notifications.models import SmtpSettings

        smtp = SmtpSettings.get_solo()
        if smtp.has_service_account_json:
            info = smtp.get_service_account_info()
            client_email = (
                smtp.service_account_client_email
                or (info.get("client_email") if isinstance(info, dict) else "")
                or ""
            ).strip()
            return info, "inherited", client_email

        return None, "none", ""

    @property
    def effective_from_email(self) -> str:
        return (self.from_email or "").strip() or "drive@qmltaxi.com"

    @property
    def sender_email(self) -> str:
        return self.effective_from_email

    @property
    def delivery_status(self) -> dict:
        from apps.notifications.models import SmtpSettings

        smtp = SmtpSettings.get_solo()
        sender_email = self.effective_from_email
        if self.has_service_account_override:
            source = "override"
            client_email = (self.service_account_client_email or "").strip()
            has_credentials = True
        elif smtp.has_service_account_json:
            source = "inherited"
            client_email = (smtp.service_account_client_email or "").strip()
            has_credentials = True
        else:
            source = "none"
            client_email = ""
            has_credentials = False

        return {
            "provider_key": "gmail_api",
            "provider_label": "Gmail API (HTTPS 443)",
            "is_ready": bool(has_credentials and sender_email),
            "from_email": sender_email,
            "sender_email": sender_email,
            "credential_source": source,
            "service_account_client_email": client_email,
            "notifications_from_email": (smtp.from_email or "").strip() or "kosta@qmltaxi.com",
            "notifications_has_sa": smtp.has_service_account_json,
            "notifications_client_email": (smtp.service_account_client_email or "").strip(),
        }

    @property
    def is_delivery_ready(self) -> bool:
        return bool(self.delivery_status["is_ready"])

    @property
    def is_smtp_configured(self) -> bool:
        return self.is_delivery_ready

    @property
    def smtp_host(self) -> str:
        return "gmail.googleapis.com"

    @property
    def smtp_user(self) -> str:
        return self.effective_from_email

    @property
    def from_header(self) -> str:
        sender_email = self.effective_from_email
        if "<" in sender_email and ">" in sender_email:
            return sender_email
        display = (self.from_display_name or "").strip()
        if display:
            return f"{display} <{sender_email}>"
        return sender_email

    @property
    def pacing_seconds(self) -> float:
        return max(0.0, float(self.pacing_ms or 0) / 1000.0)

    def __str__(self) -> str:
        state = "Enabled" if self.is_enabled else "Disabled"
        return f"Driver Email Settings ({state} · {self.from_header})"


class InlineImagePosition(models.TextChoices):
    TOP = "TOP", "Top of Message"
    BOTTOM = "BOTTOM", "Bottom of Message"
    PLACEHOLDER = "PLACEHOLDER", "At {image} Placeholder"


class EmailTemplate(models.Model):
    """Reusable driver email template supporting subject & body merge tags."""

    name = models.CharField(max_length=120, unique=True)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    category = models.CharField(max_length=60, blank=True, default="General")
    is_active = models.BooleanField(default=True, db_index=True)
    inline_image = models.FileField(
        upload_to="email_inline/%Y/%m/",
        null=True,
        blank=True,
    )
    inline_image_position = models.CharField(
        max_length=16,
        choices=InlineImagePosition.choices,
        default=InlineImagePosition.BOTTOM,
    )
    inline_image_alt = models.CharField(max_length=160, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Email Template"
        verbose_name_plural = "Email Templates"

    @property
    def has_inline_image(self) -> bool:
        return bool(self.inline_image and self.inline_image.name)

    def __str__(self) -> str:
        return self.name


class EmailCampaign(models.Model):
    """Queued / scheduled / sending / completed driver email campaign."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SCHEDULED = "SCHEDULED", "Scheduled"
        QUEUED = "QUEUED", "Queued"
        SENDING = "SENDING", "Sending"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"
        FAILED = "FAILED", "Failed"

    label = models.CharField(max_length=150, default="Driver Email Campaign")
    subject = models.CharField(max_length=255)
    body = models.TextField()
    inline_image = models.FileField(
        upload_to="email_inline/%Y/%m/",
        null=True,
        blank=True,
    )
    inline_image_position = models.CharField(
        max_length=16,
        choices=InlineImagePosition.choices,
        default=InlineImagePosition.BOTTOM,
    )
    inline_image_alt = models.CharField(max_length=160, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    scheduled_for = models.DateTimeField(null=True, blank=True, db_index=True)
    refresh_recipients_at_send = models.BooleanField(default=True)
    audience_spec = models.JSONField(default=dict, blank=True)
    recipients_refreshed_at = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    total_recipients = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="email_campaigns",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Email Campaign"
        verbose_name_plural = "Email Campaigns"

    @property
    def has_inline_image(self) -> bool:
        return bool(self.inline_image and self.inline_image.name)

    @property
    def processed_count(self) -> int:
        return self.sent_count + self.failed_count + self.skipped_count

    @property
    def progress_percent(self) -> int:
        if self.total_recipients <= 0:
            return 100
        return min(100, int((self.processed_count / self.total_recipients) * 100))

    @property
    def is_active(self) -> bool:
        return self.status in (self.Status.QUEUED, self.Status.SENDING)

    @property
    def is_scheduled(self) -> bool:
        return self.status == self.Status.SCHEDULED

    @property
    def is_cancellable(self) -> bool:
        return self.status in (
            self.Status.SCHEDULED,
            self.Status.QUEUED,
            self.Status.SENDING,
        )

    def __str__(self) -> str:
        return f"Email #{self.pk} {self.label} ({self.status})"


class EmailRecipientLog(models.Model):
    """Per-recipient email queue item & permanent delivery audit log."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENDING = "SENDING", "Sending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"
        CANCELLED = "CANCELLED", "Cancelled"

    campaign = models.ForeignKey(
        EmailCampaign,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150, blank=True, default="")
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    email_address = models.CharField(max_length=254, blank=True, default="", db_index=True)
    rendered_subject = models.CharField(max_length=255, blank=True, default="")
    rendered_body = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    error_message = models.CharField(max_length=350, blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Email Recipient Log"
        verbose_name_plural = "Email Recipient Logs"

    def __str__(self) -> str:
        return f"Email #{self.campaign_id} -> {self.email_address or self.driver_hack} ({self.status})"


def _ordinal_day(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        return f"{day}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def normalize_days_of_month(raw_days) -> list[int]:
    """Normalize an iterable of day-of-month values into sorted unique ints in 1..31."""
    if not raw_days:
        return []
    out: set[int] = set()
    for val in raw_days:
        try:
            d = int(val)
        except (TypeError, ValueError):
            continue
        if 1 <= d <= 31:
            out.add(d)
    return sorted(out)


class OutreachContact(models.Model):
    """Reusable non-driver outreach contact (bosses, owners, office staff) for monthly rules."""

    name = models.CharField(max_length=120)
    role_label = models.CharField(max_length=80, blank=True, default="Management")
    phone = models.CharField(max_length=25, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["name", "id"]
        verbose_name = "Outreach Contact"
        verbose_name_plural = "Outreach Contacts"

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()[:120]
        self.role_label = (self.role_label or "").strip()[:80] or "Management"
        self.phone = (self.phone or "").strip()[:25]
        self.email = (self.email or "").strip().lower()[:254]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        parts = [self.name]
        if self.phone:
            parts.append(self.phone)
        if self.email:
            parts.append(self.email)
        return " · ".join(parts)


class MonthlyOutreachRule(models.Model):
    """Recurring day(s)-of-month + Eastern Time outreach rule for SMS and/or Email."""

    class Channel(models.TextChoices):
        SMS = "SMS", "SMS Only"
        EMAIL = "EMAIL", "Email Only"
        BOTH = "BOTH", "SMS & Email"

    title = models.CharField(max_length=120)
    channel = models.CharField(
        max_length=10,
        choices=Channel.choices,
        default=Channel.SMS,
        db_index=True,
    )
    days_of_month = models.JSONField(default=list)
    trigger_time = models.TimeField()
    audience_spec = models.JSONField(default=dict, blank=True)
    extra_contacts = models.ManyToManyField(
        OutreachContact,
        blank=True,
        related_name="monthly_rules",
    )
    dedupe_by_phone = models.BooleanField(default=True)
    sms_body = models.TextField(blank=True, default="")
    media_urls = models.TextField(blank=True, default="")
    email_subject = models.CharField(max_length=255, blank=True, default="")
    email_body = models.TextField(blank=True, default="")
    inline_image = models.FileField(
        upload_to="email_inline/%Y/%m/",
        null=True,
        blank=True,
    )
    inline_image_position = models.CharField(
        max_length=16,
        choices=InlineImagePosition.choices,
        default=InlineImagePosition.BOTTOM,
    )
    inline_image_alt = models.CharField(max_length=160, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    last_sms_triggered_date = models.DateField(null=True, blank=True)
    last_sms_run_at = models.DateTimeField(null=True, blank=True)
    last_sms_job = models.ForeignKey(
        SmsBatchJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    last_email_triggered_date = models.DateField(null=True, blank=True)
    last_email_run_at = models.DateTimeField(null=True, blank=True)
    last_email_campaign = models.ForeignKey(
        EmailCampaign,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["title", "id"]
        verbose_name = "Monthly Outreach Rule"
        verbose_name_plural = "Monthly Outreach Rules"

    def save(self, *args, **kwargs):
        self.title = (self.title or "").strip()[:120]
        self.days_of_month = normalize_days_of_month(self.days_of_month)
        self.sms_body = (self.sms_body or "").strip()[:MAX_SMS_LENGTH]
        self.email_subject = (self.email_subject or "").strip()[:255]
        self.email_body = (self.email_body or "").strip()
        super().save(*args, **kwargs)

    @property
    def uses_sms(self) -> bool:
        return self.channel in (self.Channel.SMS, self.Channel.BOTH)

    @property
    def uses_email(self) -> bool:
        return self.channel in (self.Channel.EMAIL, self.Channel.BOTH)

    @property
    def media_url_list(self) -> list[str]:
        return _split_media_urls(self.media_urls)

    @property
    def has_inline_image(self) -> bool:
        return bool(self.inline_image and self.inline_image.name)

    @property
    def normalized_days(self) -> list[int]:
        return normalize_days_of_month(self.days_of_month)

    @property
    def days_display(self) -> str:
        days = self.normalized_days
        if not days:
            return "No days selected"
        return ", ".join(_ordinal_day(d) for d in days)

    @property
    def trigger_time_display(self) -> str:
        if not self.trigger_time:
            return ""
        h = self.trigger_time.hour
        suffix = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}:{self.trigger_time.minute:02d} {suffix} ET"

    @property
    def schedule_display(self) -> str:
        return f"{self.days_display} at {self.trigger_time_display}"

    def __str__(self) -> str:
        return f"{self.title} ({self.get_channel_display()} · {self.schedule_display})"


class SmsUnsubscribedPhone(models.Model):
    """
    Tracks active driver phone numbers rejected or restricted by JustCall (DNM / Blacklist / Unsubscribed)
    so staff can run JustCall API unblock attempts and see carrier-level STOP blocks immediately.
    """

    phone = models.CharField(max_length=25, unique=True)
    restriction_type = models.CharField(max_length=40, blank=True, default="dnm")
    last_error = models.CharField(max_length=350, blank=True, default="")
    first_detected_at = models.DateTimeField(auto_now_add=True)
    last_detected_at = models.DateTimeField(auto_now=True)
    last_unblock_attempt_at = models.DateTimeField(null=True, blank=True)
    last_unblock_result = models.CharField(max_length=350, blank=True, default="")
    is_resolved = models.BooleanField(default=False, db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["-last_detected_at", "phone"]
        verbose_name = "Unsubscribed SMS Phone"
        verbose_name_plural = "Unsubscribed SMS Phones"

    def __str__(self) -> str:
        state = "Resolved" if self.is_resolved else self.restriction_type.upper()
        return f"{self.phone} ({state})"

