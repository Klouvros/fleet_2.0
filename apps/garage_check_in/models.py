from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


class GarageCheckInSettings(models.Model):
    """Singleton (pk=1) storing Garage Check-In balance/installment thresholds and flag rules."""

    high_installments_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1200.00"),
    )
    high_balance_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1200.00"),
    )
    wkly_history_duration_hours = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("2.00"),
    )
    flag_expired_state_inspection = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_garage_checkin_settings",
    )

    class Meta:
        verbose_name = "Garage Check-In Settings"
        verbose_name_plural = "Garage Check-In Settings"

    @classmethod
    def get_solo(cls) -> "GarageCheckInSettings":
        obj, _ = cls.objects.get_or_create(
            pk=1,
            defaults={
                "high_installments_threshold": Decimal("1200.00"),
                "high_balance_threshold": Decimal("1200.00"),
                "wkly_history_duration_hours": Decimal("2.00"),
                "flag_expired_state_inspection": True,
            },
        )
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return (
            f"Garage Settings (Inst >= ${self.high_installments_threshold}, "
            f"Bal >= ${self.high_balance_threshold})"
        )


class GarageMechanic(models.Model):
    """Assignable Garage Mechanics for repair/body work/return check-ins."""

    name = models.CharField(max_length=80, unique=True)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=10)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Garage Mechanic"
        verbose_name_plural = "Garage Mechanics"

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class GarageCheckInRecord(models.Model):
    """Garage vehicle check-in, mechanic assignment, alert snapshots, and check-out record."""

    class Reason(models.TextChoices):
        REPAIR = "REPAIR", "Repair"
        BODY_WORK = "BODY WORK", "Body Work"
        RETURN = "RETURN", "Return"

    external_repair_id = models.CharField(
        max_length=40,
        blank=True,
        default="",
        db_index=True,
    )
    checked_in_at = models.DateTimeField(default=timezone.now, db_index=True)
    medallion_no = models.CharField(max_length=20, db_index=True)
    reason = models.CharField(
        max_length=20,
        choices=Reason.choices,
        default=Reason.REPAIR,
        db_index=True,
    )
    issue_description = models.TextField(blank=True, default="")
    is_accident = models.BooleanField(null=True, blank=True)
    mechanic = models.ForeignKey(
        GarageMechanic,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="garage_check_ins",
    )
    checked_out = models.BooleanField(default=False, db_index=True)
    checked_out_at = models.DateTimeField(null=True, blank=True, db_index=True)
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="garage_check_ins_created",
    )
    checked_out_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="garage_check_ins_checked_out",
    )
    resolution_notes = models.TextField(blank=True, default="")

    # Live Bekman's snapshots captured at check-in
    lease_type_snapshot = models.CharField(max_length=30, blank=True, default="")
    installments_snapshot = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    driver_balance_snapshot = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    driver_name_snapshot = models.CharField(max_length=150, blank=True, default="")
    hack_license_snapshot = models.CharField(max_length=40, blank=True, default="")
    cell_phone_snapshot = models.CharField(max_length=40, blank=True, default="")
    tlc_inspection_snapshot = models.DateTimeField(null=True, blank=True)
    mile_run_snapshot = models.DateField(null=True, blank=True)
    state_inspection_snapshot = models.DateField(null=True, blank=True)
    vehicle_year_snapshot = models.CharField(max_length=10, blank=True, default="")
    vehicle_model_snapshot = models.CharField(max_length=40, blank=True, default="")
    agent_snapshot = models.CharField(max_length=30, blank=True, default="")

    # Alert flag snapshots captured at check-in
    flag_expired_tlc = models.BooleanField(default=False, db_index=True)
    flag_expired_mile_run = models.BooleanField(default=False, db_index=True)
    flag_expired_state = models.BooleanField(default=False, db_index=True)
    flag_high_installments = models.BooleanField(default=False, db_index=True)
    flag_high_balance = models.BooleanField(default=False, db_index=True)
    installments_threshold_snapshot = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1200.00"),
    )
    balance_threshold_snapshot = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1200.00"),
    )

    class Meta:
        ordering = ["-checked_in_at", "-id"]
        verbose_name = "Garage Check-In Record"
        verbose_name_plural = "Garage Check-In Records"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.issue_description = (self.issue_description or "").strip()
        self.lease_type_snapshot = (self.lease_type_snapshot or "").strip().upper()
        self.hack_license_snapshot = (self.hack_license_snapshot or "").strip().upper()
        self.driver_name_snapshot = (self.driver_name_snapshot or "").strip()
        self.cell_phone_snapshot = (self.cell_phone_snapshot or "").strip()
        self.vehicle_year_snapshot = (self.vehicle_year_snapshot or "").strip()
        self.vehicle_model_snapshot = (self.vehicle_model_snapshot or "").strip()
        self.agent_snapshot = (self.agent_snapshot or "").strip()
        self.external_repair_id = (self.external_repair_id or "").strip()
        super().save(*args, **kwargs)

    @property
    def has_any_flag(self) -> bool:
        return bool(
            self.flag_expired_tlc
            or self.flag_expired_mile_run
            or self.flag_expired_state
            or self.flag_high_installments
            or self.flag_high_balance
        )

    @property
    def is_wkly(self) -> bool:
        return (self.lease_type_snapshot or "").strip().upper() == "WKLY"

    @property
    def balance_owed(self) -> Decimal:
        if self.driver_balance_snapshot is not None and self.driver_balance_snapshot < 0:
            return abs(self.driver_balance_snapshot).quantize(Decimal("0.01"))
        return Decimal("0.00")

    @property
    def duration_seconds(self) -> int:
        end_time = self.checked_out_at if (self.checked_out and self.checked_out_at) else timezone.now()
        if not self.checked_in_at or not end_time:
            return 0
        return max(0, int((end_time - self.checked_in_at).total_seconds()))

    @property
    def duration_minutes(self) -> int:
        return self.duration_seconds // 60

    def is_wkly_over_duration(self, threshold_hours: Decimal | float | int | None) -> bool:
        """True only for checked-out WKLY records whose duration strictly exceeds threshold_hours (> 0)."""
        if not self.checked_out or not self.checked_out_at or not self.is_wkly:
            return False
        if threshold_hours is None:
            return False
        thresh = Decimal(str(threshold_hours))
        if thresh <= Decimal("0"):
            return False
        return Decimal(self.duration_seconds) > (thresh * Decimal("3600"))

    @property
    def duration_display(self) -> str:
        mins = self.duration_minutes
        if mins < 60:
            return f"{mins}m"
        hours, rem = divmod(mins, 60)
        return f"{hours}h {rem}m"

    @property
    def duration_hours(self) -> int:
        return self.duration_minutes // 60

    @property
    def vehicle_display(self) -> str:
        return " ".join(
            part for part in (self.vehicle_year_snapshot, self.vehicle_model_snapshot) if part
        ).strip()

    @property
    def active_flag_labels(self) -> list[str]:
        labels: list[str] = []
        if self.flag_expired_tlc:
            labels.append("Expired TLC")
        if self.flag_expired_mile_run:
            labels.append("Expired Mile Run")
        if self.flag_expired_state:
            labels.append("Expired State")
        if self.flag_high_installments:
            labels.append("High Installments")
        if self.flag_high_balance:
            labels.append("High Balance")
        return labels

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.reason})"
