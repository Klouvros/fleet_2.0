"""Database models for E-ZPass unassigned toll reconciliation (`ops` schema)."""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class TollSettings(models.Model):
    """Admin-configurable settings for unassigned E-ZPass toll tracking (singleton pk=1)."""

    lookback_days = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text="Number of trailing post-date days from Bekman's v_ez_tran10 to track and reconcile (default: 30).",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "toll_settings"
        verbose_name = "Toll Transaction Settings"
        verbose_name_plural = "Toll Transaction Settings"

    @classmethod
    def get_solo(cls) -> "TollSettings":
        obj, _ = cls.objects.get_or_create(pk=1, defaults={"lookback_days": 30})
        return obj

    def __str__(self) -> str:
        return f"Toll Settings ({self.lookback_days}d lookback)"


class TollReconciliation(models.Model):
    """Tracks each unassigned toll crossing from Bekman's `v_ez_tran10` through reconciliation."""

    class Status(models.TextChoices):
        UNRESOLVED = "UNRESOLVED", "Unresolved"
        IN_REVIEW = "IN_REVIEW", "In Review"
        RESOLVED_BEKMANS = "RESOLVED_BEKMANS", "Assigned in Bekman's"
        COMPANY_EXPENSE = "COMPANY_EXPENSE", "Company / Office Expense"
        DISPUTED = "DISPUTED", "Disputed / Waived"

    toll_key = models.CharField(max_length=64, unique=True)
    tag = models.CharField(max_length=40, db_index=True)
    tag_note = models.CharField(max_length=255, blank=True, default="", db_index=True)
    toll_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    tran_datetime = models.DateTimeField(db_index=True)
    post_date = models.DateField(db_index=True)
    suggested_medallion = models.CharField(
        max_length=20,
        blank=True,
        default="",
        db_index=True,
    )
    still_unassigned_in_bekmans = models.BooleanField(default=True, db_index=True)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.UNRESOLVED,
        db_index=True,
    )
    assigned_medallion = models.CharField(max_length=20, blank=True, default="")
    resolution_notes = models.TextField(blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_in_mirror_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "toll_reconciliations"
        ordering = ["-tran_datetime", "tag", "id"]
        indexes = [
            models.Index(fields=["status", "post_date"], name="idx_toll_status_post"),
            models.Index(fields=["tag", "status"], name="idx_toll_tag_status"),
        ]
        verbose_name = "Toll Reconciliation"
        verbose_name_plural = "Toll Reconciliations"

    def save(self, *args, **kwargs):
        self.tag = (self.tag or "").strip()
        self.tag_note = (self.tag_note or "").strip()
        self.suggested_medallion = (self.suggested_medallion or "").strip().upper()
        self.assigned_medallion = (self.assigned_medallion or "").strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_open(self) -> bool:
        return self.status in (self.Status.UNRESOLVED, self.Status.IN_REVIEW)

    def __str__(self) -> str:
        return f"Tag {self.tag} (${self.toll_amount} on {self.post_date}) [{self.status}]"
