from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

DEFAULT_AT_RISK_SMS_TEMPLATE = (
    "Hi {NAME}, med {MEDALLION} has {OPEN_CC} open CC vs {WEEKLY_CHARGES} weekly due "
    "(short {SHORTFALL}). Please cover before Mon to avoid a balance. - QML"
)


def format_week_title(week_date: date) -> str:
    return f"Week of {week_date.strftime('%b')} {week_date.day}, {week_date.year}"


class WeeklyBalanceSheet(models.Model):
    """Frozen weekly snapshot of negative-balance active Bekman's drivers (ops schema)."""

    week_date = models.DateField(unique=True, db_index=True)
    title = models.CharField(max_length=80)
    pulled_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_balance_sheets",
    )
    is_auto_created = models.BooleanField(default=False)

    class Meta:
        ordering = ["-week_date"]
        verbose_name = "Weekly Balance Sheet"
        verbose_name_plural = "Weekly Balance Sheets"

    def save(self, *args, **kwargs):
        if not (self.title or "").strip() and self.week_date:
            self.title = format_week_title(self.week_date)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.title} ({self.week_date.isoformat()})"


class WeeklyBalanceEntry(models.Model):
    """Individual driver balance row on a WeeklyBalanceSheet with inline staff collection tracking."""

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIAL = "PARTIAL", "Partial"
        PAID_FULL = "PAID_FULL", "Paid Full"

    sheet = models.ForeignKey(
        WeeklyBalanceSheet,
        on_delete=models.CASCADE,
        related_name="entries",
    )

    # Frozen Monday snapshot fields (never overwritten by 5-minute sync)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150)
    hack_license = models.CharField(max_length=40, db_index=True)
    monday_balance = models.DecimalField(max_digits=12, decimal_places=2)
    lease_type = models.CharField(max_length=30, blank=True, default="")

    # Staff collection tracking fields (editable inline all week)
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.UNPAID,
        db_index=True,
    )
    amount_paid_note = models.CharField(max_length=60, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_balance_entries",
    )

    class Meta:
        ordering = ["monday_balance", "medallion_no"]
        constraints = [
            models.UniqueConstraint(
                fields=["sheet", "hack_license", "medallion_no"],
                name="uniq_balance_entry_sheet_hack_med",
            ),
        ]
        verbose_name = "Weekly Balance Entry"
        verbose_name_plural = "Weekly Balance Entries"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.hack_license = (self.hack_license or "").strip().upper()
        self.driver_name = " ".join((self.driver_name or "").split())[:150]
        self.lease_type = (self.lease_type or "").strip()
        self.amount_paid_note = (self.amount_paid_note or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no or '-'} · {self.driver_name} ({self.monday_balance})"


class BalanceRiskSettings(models.Model):
    """Singleton (pk=1) Admin-managed thresholds & SMS template for At-Risk Next Week balances."""

    min_shortfall_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("150.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    high_risk_pace_pct = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    watch_pace_pct = models.PositiveSmallIntegerField(
        default=85,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    include_savings_presets = models.BooleanField(default=False)
    excluded_lease_types = models.CharField(max_length=120, blank=True, default="")
    default_sms_template = models.TextField(default=DEFAULT_AT_RISK_SMS_TEMPLATE)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_balance_risk_settings",
    )

    class Meta:
        verbose_name = "Balance Risk Settings"
        verbose_name_plural = "Balance Risk Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        if self.min_shortfall_threshold is None or self.min_shortfall_threshold < Decimal("0.00"):
            self.min_shortfall_threshold = Decimal("0.00")
        self.high_risk_pace_pct = max(1, min(100, int(self.high_risk_pace_pct or 60)))
        self.watch_pace_pct = max(
            self.high_risk_pace_pct,
            min(100, int(self.watch_pace_pct or 85)),
        )
        cleaned_excluded = [
            tok.strip().upper()
            for tok in (self.excluded_lease_types or "").split(",")
            if tok.strip()
        ]
        self.excluded_lease_types = ",".join(dict.fromkeys(cleaned_excluded))[:120]
        if not (self.default_sms_template or "").strip():
            self.default_sms_template = DEFAULT_AT_RISK_SMS_TEMPLATE
        else:
            self.default_sms_template = self.default_sms_template.strip()
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "BalanceRiskSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def excluded_lease_type_set(self) -> set[str]:
        return {
            tok.strip().upper()
            for tok in (self.excluded_lease_types or "").split(",")
            if tok.strip()
        }

    def __str__(self) -> str:
        return (
            f"Balance Risk Settings (Shortfall >= ${self.min_shortfall_threshold}, "
            f"High < {self.high_risk_pace_pct}%, Watch < {self.watch_pace_pct}%)"
        )
