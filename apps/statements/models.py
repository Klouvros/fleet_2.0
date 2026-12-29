from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class StatementSettings(models.Model):
    """Singleton (pk=1) operational configuration for Weekly Driver & Medallion Statements."""

    shadow_mode_enabled = models.BooleanField(
        default=True,
        help_text="When ON, all statement emails are strictly redirected to the Shadow Recipient Email.",
    )
    shadow_recipient_email = models.EmailField(
        default="kosta@qmltaxi.com",
        help_text="Destination email for all statement deliveries while Shadow Mode is enabled.",
    )
    auto_send_enabled = models.BooleanField(
        default=False,
        help_text="Enable automated daily 3:00 PM ET dispatch of reconciled statements.",
    )
    auto_send_hour_et = models.PositiveSmallIntegerField(
        default=15,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
        help_text="Eastern Time hour (0-23) when daily statement auto-dispatch starts (default 15 = 3:00 PM ET).",
    )
    auto_send_cutoff_date = models.DateField(
        null=True,
        blank=True,
        help_text="HARD GUARD: Auto-send NEVER queues any receipt dated before this date.",
    )
    mismatch_alert_recipients = models.TextField(
        default="kosta@qmltaxi.com",
        help_text="Comma- or newline-separated admin emails notified via kosta@qmltaxi.com on reconciliation mismatches.",
    )
    send_secondary_statements = models.BooleanField(
        default=True,
        help_text="When ON, also generate and email driver-only Secondary statements.",
    )
    batch_size_per_tick = models.PositiveSmallIntegerField(
        default=40,
        validators=[MinValueValidator(1), MaxValueValidator(200)],
        help_text="Maximum queued statement emails dispatched per 5-minute notification tick.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "statements_settings"
        verbose_name = "Statement Settings"
        verbose_name_plural = "Statement Settings"

    @classmethod
    def get_solo(cls) -> "StatementSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self) -> str:
        mode = "SHADOW" if self.shadow_mode_enabled else "LIVE"
        auto = "AUTO-ON" if self.auto_send_enabled else "AUTO-OFF"
        return f"Statement Settings ({mode}, {auto})"


class StatementRecord(models.Model):
    """Reconciled Weekly Statement snapshot (1 per Bekman's receipt_id)."""

    class ReconciliationStatus(models.TextChoices):
        MATCHED = "MATCHED", "Matched"
        MISMATCH_HELD = "MISMATCH_HELD", "Mismatch Held"

    receipt_id = models.BigIntegerField(unique=True)
    medallion_no = models.CharField(max_length=20, default="", db_index=True)
    taxi_id = models.IntegerField(null=True, blank=True, db_index=True)
    primary_driver_id = models.BigIntegerField(default=0, db_index=True)
    primary_driver_name = models.CharField(max_length=150, default="", blank=True)
    primary_driver_hack = models.CharField(max_length=40, default="", blank=True)

    receipt_date = models.DateField(db_index=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    previous_balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cc_trips_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    curb_credits_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cc_earnings_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    total_charges = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    net_payout_or_due = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    payment_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    ending_balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )

    reconciliation_status = models.CharField(
        max_length=20,
        choices=ReconciliationStatus.choices,
        default=ReconciliationStatus.MATCHED,
    )
    reconciliation_diff = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    reconciliation_notes = models.TextField(default="", blank=True)
    mismatch_alert_sent_at = models.DateTimeField(null=True, blank=True)

    driver_count = models.PositiveSmallIntegerField(default=1)
    reconciled_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "statements_record"
        ordering = ["-receipt_date", "-receipt_id"]
        indexes = [
            models.Index(
                fields=["receipt_date", "reconciliation_status"],
                name="idx_stmt_rec_date_status",
            ),
            models.Index(
                fields=["medallion_no", "-receipt_date"],
                name="idx_stmt_rec_med_date",
            ),
            models.Index(
                fields=["primary_driver_id", "-receipt_date"],
                name="idx_stmt_rec_drv_date",
            ),
        ]

    def __str__(self) -> str:
        return f"Statement #{self.receipt_id} ({self.medallion_no or 'N/A'} · {self.receipt_date})"


class StatementDelivery(models.Model):
    """Per-driver delivery audit & queue state for a StatementRecord."""

    class RecipientRole(models.TextChoices):
        PRIMARY = "PRIMARY", "Primary"
        SECONDARY = "SECONDARY", "Secondary"

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        SENDING = "SENDING", "Sending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED_NO_EMAIL = "SKIPPED_NO_EMAIL", "Skipped (No Email)"
        HELD_MISMATCH = "HELD_MISMATCH", "Held (Mismatch)"

    statement = models.ForeignKey(
        StatementRecord,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    driver_id = models.BigIntegerField(db_index=True)
    driver_name = models.CharField(max_length=150, default="", blank=True)
    driver_hack = models.CharField(max_length=40, default="", blank=True)
    recipient_role = models.CharField(
        max_length=16,
        choices=RecipientRole.choices,
        default=RecipientRole.PRIMARY,
    )
    recipient_email = models.CharField(max_length=255, default="", blank=True)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    is_shadow = models.BooleanField(default=False)
    gmail_message_id = models.CharField(max_length=128, default="", blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_error = models.TextField(default="", blank=True)
    resend_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "statements_delivery"
        ordering = ["recipient_role", "driver_name", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["statement", "driver_id", "recipient_role"],
                name="uq_statement_delivery_stmt_driver_role",
            )
        ]
        indexes = [
            models.Index(
                fields=["status", "created_at"],
                name="idx_stmt_deliv_status_created",
            ),
            models.Index(
                fields=["driver_id", "-created_at"],
                name="idx_stmt_deliv_driver_created",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Delivery #{self.pk} · Receipt #{self.statement.receipt_id} · "
            f"{self.recipient_role} Driver {self.driver_id} ({self.status})"
        )
