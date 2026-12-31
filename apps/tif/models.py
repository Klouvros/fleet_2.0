from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


TIF_SETTINGS_CACHE_KEY = "fleet2:tif_settings:v1"


class TifSettings(models.Model):
    """Singleton (pk=1) Admin-managed NYC TLC TIF Payments configuration stored in ops schema."""

    class ForecastScope(models.TextChoices):
        ALL_ACTIVE = "ALL_ACTIVE", "All Active Fleet (WAV Mandate)"
        WAV_ONLY = "WAV_ONLY", "Active WAVs Only"

    # WAV auto-detection & application alert email
    wav_model_keywords = models.CharField(
        max_length=255,
        default="Sienna, Transit, NV200",
    )
    auto_create_on_hack_up = models.BooleanField(default=True)
    app_email_enabled = models.BooleanField(default=True)
    app_notification_recipients = models.TextField(blank=True, default="")

    # Program defaults
    default_hack_up_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("20000.00"),
    )
    default_quarterly_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("625.00"),
    )
    trip_threshold = models.PositiveIntegerField(default=750)
    missing_payment_grace_days = models.PositiveSmallIntegerField(default=75)
    hack_up_payment_overdue_days = models.PositiveSmallIntegerField(default=60)

    # Annual Forecast defaults (all editable)
    operational_miss_rate_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("25.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("100.00"))],
    )
    estimated_growth_rate_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("10.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("200.00"))],
    )
    retirement_years = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal("7.00"),
        validators=[MinValueValidator(Decimal("1.00")), MaxValueValidator(Decimal("30.00"))],
    )
    forecast_fleet_scope = models.CharField(
        max_length=20,
        choices=ForecastScope.choices,
        default=ForecastScope.ALL_ACTIVE,
    )

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_tif_settings",
    )

    class Meta:
        verbose_name = "TIF Settings"
        verbose_name_plural = "TIF Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        self.wav_model_keywords = (self.wav_model_keywords or "").strip() or "Sienna, Transit, NV200"
        self.app_notification_recipients = (self.app_notification_recipients or "").strip()
        super().save(*args, **kwargs)
        self.clear_cache()

    @classmethod
    def clear_cache(cls) -> None:
        from django.core.cache import cache

        cache.delete(TIF_SETTINGS_CACHE_KEY)

    @classmethod
    def get_cached_trip_threshold(cls) -> int:
        from django.core.cache import cache

        cached = cache.get(TIF_SETTINGS_CACHE_KEY)
        if cached is not None and "trip_threshold" in cached:
            return int(cached["trip_threshold"])
        try:
            row = cls.objects.filter(pk=1).values("trip_threshold").first()
            threshold = int(row["trip_threshold"]) if (row and row["trip_threshold"]) else 750
        except Exception:
            threshold = 750
        cache.set(TIF_SETTINGS_CACHE_KEY, {"trip_threshold": threshold}, timeout=300)
        return threshold

    @classmethod
    def get_solo(cls) -> "TifSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def get_wav_keywords(self) -> list[str]:
        return [
            kw.strip()
            for kw in (self.wav_model_keywords or "").split(",")
            if kw.strip()
        ]

    def get_recipient_list(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for raw in (self.app_notification_recipients or "").replace(";", ",").replace("\n", ",").split(","):
            email = raw.strip()
            if email and email.lower() not in seen:
                seen.add(email.lower())
                result.append(email)
        return result

    def __str__(self) -> str:
        return "TIF Payments Settings"


class TifEnrollment(models.Model):
    """Tracks one WAV NYC TLC TIF lifecycle (hack-up grant + 16 quarterly operational payments)."""

    class Status(models.TextChoices):
        PENDING_APP = "PENDING_APP", "Pending Application"
        APP_SENT = "APP_SENT", "Application Sent"
        ACTIVE = "ACTIVE", "Active"
        OWNER_DIRECT = "OWNER_DIRECT", "Owner Direct"
        REMOVED = "REMOVED", "Removed / Replaced"
        EXPIRED = "EXPIRED", "Expired (16 Qtrs)"

    medallion_no = models.CharField(max_length=20, db_index=True)
    vin = models.CharField(max_length=40, blank=True, default="")
    vehicle_model = models.CharField(max_length=100, blank=True, default="")
    hack_up = models.OneToOneField(
        "hack_ups.HackUpVehicle",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tif_enrollment",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING_APP,
        db_index=True,
    )
    initial_hack_up_date = models.DateField(null=True, blank=True, db_index=True)
    expiration_date = models.DateField(null=True, blank=True)

    # Application tracking
    application_email_sent_at = models.DateTimeField(null=True, blank=True)
    application_sent_date = models.DateField(null=True, blank=True)

    # Hack-up payment tracking
    expected_hack_up_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("20000.00"),
    )
    hack_up_paid_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    hack_up_paid_date = models.DateField(null=True, blank=True)

    # Operational payment tier
    expected_quarterly_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("625.00"),
    )
    max_quarters = models.PositiveSmallIntegerField(default=16)

    # Removal / replacement tracking
    removed_date = models.DateField(null=True, blank=True)
    former_medallion = models.CharField(max_length=20, blank=True, default="")
    notes = models.TextField(blank=True, default="")

    # Admin-only Owner Direct TIF Override
    is_owner_direct_override = models.BooleanField(default=False, db_index=True)
    owner_direct_reason = models.CharField(max_length=200, blank=True, default="")
    owner_direct_set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    owner_direct_set_at = models.DateTimeField(null=True, blank=True)

    # Audit metadata
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_tif_enrollments",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_tif_enrollments",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["medallion_no", "-initial_hack_up_date", "-id"]
        verbose_name = "TIF Enrollment"
        verbose_name_plural = "TIF Enrollments"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()[:20]
        self.vin = (self.vin or "").strip().upper()[:40]
        self.vehicle_model = (self.vehicle_model or "").strip()[:100]
        self.former_medallion = (self.former_medallion or "").strip().upper()[:20]
        update_fields = kwargs.get("update_fields")
        if self.initial_hack_up_date and not self.expiration_date:
            self.expiration_date = self.initial_hack_up_date + timedelta(days=1462)
            if update_fields is not None and "expiration_date" not in update_fields:
                kwargs["update_fields"] = list(update_fields) + ["expiration_date"]
        super().save(*args, **kwargs)
        # Auto-generate all 16 quarterly slots as soon as initial_hack_up_date is populated
        if (
            self.initial_hack_up_date is not None
            and (update_fields is None or "initial_hack_up_date" in update_fields)
            and not self.quarters.exists()
        ):
            from apps.tif.services import generate_enrollment_quarters

            generate_enrollment_quarters(self)

    @property
    def hack_up_balance_due(self) -> Decimal:
        if self.is_owner_direct_override or self.status in (
            self.Status.OWNER_DIRECT,
            self.Status.REMOVED,
        ):
            return Decimal("0.00")
        expected = self.expected_hack_up_amount or Decimal("0.00")
        paid = self.hack_up_paid_amount or Decimal("0.00")
        return max(Decimal("0.00"), expected - paid)

    @property
    def is_hack_up_paid(self) -> bool:
        expected = self.expected_hack_up_amount or Decimal("0.00")
        paid = self.hack_up_paid_amount or Decimal("0.00")
        return expected > Decimal("0.00") and paid >= expected

    @property
    def is_eligible_for_ops(self) -> bool:
        if self.is_owner_direct_override or self.status == self.Status.OWNER_DIRECT:
            return False
        return self.status in (
            self.Status.PENDING_APP,
            self.Status.APP_SENT,
            self.Status.ACTIVE,
        )

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.get_status_display()})"


class TifQuarterRecord(models.Model):
    """One quarterly operational payment & trip-count slot (Q1..Q16) for a TifEnrollment."""

    class Status(models.TextChoices):
        UPCOMING = "UPCOMING", "Upcoming / Open"
        PENDING_PAYOUT = "PENDING_PAYOUT", "Pending TLC Payout"
        PAID = "PAID", "Paid"
        SHORT_TRIPS = "SHORT_TRIPS", "Short Trips (<750)"
        MISSING_PAYMENT = "MISSING_PAYMENT", "Missing Payment"
        HELD = "HELD", "Held / Issue"
        NOT_EXPECTED = "NOT_EXPECTED", "No Payment Expected"

    enrollment = models.ForeignKey(
        TifEnrollment,
        on_delete=models.CASCADE,
        related_name="quarters",
    )
    quarter_number = models.PositiveSmallIntegerField()
    year = models.PositiveSmallIntegerField(db_index=True)
    quarter = models.PositiveSmallIntegerField(
        db_index=True,
        validators=[MinValueValidator(1), MaxValueValidator(4)],
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UPCOMING,
        db_index=True,
    )
    paid_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    paid_date = models.DateField(null=True, blank=True)
    curb_trip_count = models.PositiveIntegerField(default=0)
    trip_count_override = models.PositiveIntegerField(null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["year", "quarter"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment", "year", "quarter"],
                name="uq_tif_quarter_enrollment_yr_qtr",
            )
        ]
        verbose_name = "TIF Quarter Record"
        verbose_name_plural = "TIF Quarter Records"

    @property
    def quarter_label(self) -> str:
        return f"Q{self.quarter} {self.year}"

    @property
    def effective_trips(self) -> int:
        if self.trip_count_override is not None:
            return int(self.trip_count_override)
        return int(self.curb_trip_count or 0)

    @property
    def meets_threshold(self) -> bool:
        return self.effective_trips >= TifSettings.get_cached_trip_threshold()

    def __str__(self) -> str:
        return f"{self.enrollment.medallion_no} {self.quarter_label} (#{self.quarter_number})"


class TifPayment(models.Model):
    """Bank ACH TIF payment ledger (1 row per medallion payment)."""

    class PaymentType(models.TextChoices):
        HACK_UP = "HACK_UP", "Hack-Up Grant"
        OPERATIONAL = "OPERATIONAL", "Quarterly Operational"

    payment_date = models.DateField(db_index=True)
    medallion_no = models.CharField(max_length=20, db_index=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_type = models.CharField(
        max_length=20,
        choices=PaymentType.choices,
        db_index=True,
    )
    quarter_year = models.PositiveSmallIntegerField(null=True, blank=True)
    quarter_num = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(4)],
    )
    enrollment = models.ForeignKey(
        TifEnrollment,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payments",
    )
    quarter_record = models.ForeignKey(
        TifQuarterRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payments",
    )
    bank_reference = models.CharField(max_length=120, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True, default="")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recorded_tif_payments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-payment_date", "-id"]
        verbose_name = "TIF Payment"
        verbose_name_plural = "TIF Payments"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()[:20]
        self.bank_reference = (self.bank_reference or "").strip()[:120]
        self.notes = (self.notes or "").strip()[:255]
        super().save(*args, **kwargs)

    @property
    def quarter_display(self) -> str:
        if self.quarter_year and self.quarter_num:
            return f"Q{self.quarter_num} {self.quarter_year}"
        return "—"

    def __str__(self) -> str:
        return f"{self.payment_date} | {self.medallion_no} | ${self.amount:,.2f} ({self.payment_type})"


class TifDailyTripCount(models.Model):
    """Incremental daily Curb trip count cache per medallion."""

    medallion_no = models.CharField(max_length=20, db_index=True)
    trip_date = models.DateField(db_index=True)
    trip_count = models.PositiveIntegerField(default=0)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-trip_date", "medallion_no"]
        constraints = [
            models.UniqueConstraint(
                fields=["medallion_no", "trip_date"],
                name="uq_tif_daily_trip_med_date",
            )
        ]
        verbose_name = "TIF Daily Trip Count"
        verbose_name_plural = "TIF Daily Trip Counts"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()[:20]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no} @ {self.trip_date}: {self.trip_count} trips"
