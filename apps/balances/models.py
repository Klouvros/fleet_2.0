from datetime import date

from django.conf import settings
from django.db import models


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
