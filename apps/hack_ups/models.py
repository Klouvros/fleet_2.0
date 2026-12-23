from datetime import date

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.time_utils import to_eastern

DEFAULT_VEHICLE_MODELS = (
    ("SIENNA", 10),
    ("RAV 4", 20),
    ("TRANSIT", 30),
    ("ESCAPE", 40),
    ("NV200", 50),
    ("CAMRY", 60),
    ("PRIUS", 70),
)

# (bool_field, date_field, short_label, full_label)
MILESTONE_DEFINITIONS = (
    ("ordered", "ordered_date", "Ord", "Ordered"),
    ("delivered_or_rehack", "delivered_or_rehack_date", "Del", "Delivered / Re-Hack"),
    ("upholstery", "upholstery_date", "Uph", "Upholstery"),
    ("paint", "paint_date", "Pnt", "Paint"),
    ("metro", "metro_date", "Met", "Metro"),
    ("camera", "camera_date", "Cam", "Camera"),
    ("insured", "insured_date", "Ins", "Insured"),
    ("hack_up", "hack_up_date", "Hck", "Hack Up"),
    ("reserved", "reserved_date", "Res", "Reserved"),
    ("leased", "leased_date", "Lsd", "Leased"),
)

MILESTONE_MAP = {
    bool_field: (date_field, short_label, full_label)
    for bool_field, date_field, short_label, full_label in MILESTONE_DEFINITIONS
}

RE_HACK_EXCLUDED_MILESTONES = frozenset({"ordered", "delivered_or_rehack"})


class VehicleModel(models.Model):
    """Admin-managed catalog of vehicle models available in Hack Ups dropdowns."""

    name = models.CharField(max_length=50, unique=True)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Vehicle Model"
        verbose_name_plural = "Vehicle Models"

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class HackUpVehicle(models.Model):
    """Tracks new car and re-hack vehicle build milestones, TLC appointments, and lease handoffs."""

    class HackType(models.TextChoices):
        NEW_CAR = "New Car", "New Car"
        RE_HACK = "Re-Hack", "Re-Hack"

    class VehicleType(models.TextChoices):
        WAV = "WAV", "WAV"
        HYB = "HYB", "HYB"
        TBD = "TBD", "TBD"

    # Core Vehicle & Assignment Fields
    medallion_no = models.CharField(
        max_length=20,
        blank=True,
        default="",
        db_index=True,
    )
    hack_type = models.CharField(
        max_length=20,
        choices=HackType.choices,
        default=HackType.NEW_CAR,
    )
    old_med = models.CharField(max_length=60, blank=True, default="")
    vehicle_type = models.CharField(
        max_length=10,
        choices=VehicleType.choices,
        default=VehicleType.WAV,
    )
    vin = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_index=True,
    )
    vehicle_year = models.PositiveSmallIntegerField(null=True, blank=True)
    vehicle_model = models.CharField(max_length=40, blank=True, default="")
    tlc_appt_date = models.DateField(null=True, blank=True, db_index=True)
    rehack_start_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    # 10 Workflow Milestones (Boolean + Auto-Stamped Date Pair Each)
    ordered = models.BooleanField(default=False)
    ordered_date = models.DateField(null=True, blank=True)

    delivered_or_rehack = models.BooleanField(default=False)
    delivered_or_rehack_date = models.DateField(null=True, blank=True)

    upholstery = models.BooleanField(default=False)
    upholstery_date = models.DateField(null=True, blank=True)

    paint = models.BooleanField(default=False)
    paint_date = models.DateField(null=True, blank=True)

    metro = models.BooleanField(default=False)
    metro_date = models.DateField(null=True, blank=True)

    camera = models.BooleanField(default=False)
    camera_date = models.DateField(null=True, blank=True)

    insured = models.BooleanField(default=False)
    insured_date = models.DateField(null=True, blank=True)

    hack_up = models.BooleanField(default=False, db_index=True)
    hack_up_date = models.DateField(null=True, blank=True)

    reserved = models.BooleanField(default=False, db_index=True)
    reserved_date = models.DateField(null=True, blank=True)

    leased = models.BooleanField(default=False, db_index=True)
    leased_date = models.DateField(null=True, blank=True)

    # Audit Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_hack_up_vehicles",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_hack_up_vehicles",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Hack Up Vehicle"
        verbose_name_plural = "Hack Up Vehicles"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.vin = (self.vin or "").strip().upper()
        self.old_med = (self.old_med or "").strip()
        self.vehicle_model = (self.vehicle_model or "").strip().upper()
        super().save(*args, **kwargs)

    def get_time_to_tlc(self, as_of: date | None = None) -> int | None:
        if not self.tlc_appt_date:
            return None
        today = as_of or timezone.localdate()
        return (self.tlc_appt_date - today).days

    @property
    def time_to_tlc(self) -> int | None:
        return self.get_time_to_tlc()

    @property
    def is_rehack(self) -> bool:
        return self.hack_type == self.HackType.RE_HACK

    def get_rehack_start_date(self) -> date | None:
        if self.rehack_start_date:
            return self.rehack_start_date
        if self.delivered_or_rehack_date:
            return self.delivered_or_rehack_date
        if self.created_at:
            return to_eastern(self.created_at).date()
        return None

    def get_days_to_hack_up(self, as_of: date | None = None) -> int | None:
        if self.is_rehack:
            start = self.get_rehack_start_date()
            if start is None:
                return None
            if self.hack_up:
                if self.hack_up_date:
                    return (self.hack_up_date - start).days
                return None
            today = as_of or timezone.localdate()
            return (today - start).days

        if self.delivered_or_rehack and self.hack_up:
            if self.delivered_or_rehack_date and self.hack_up_date:
                return (self.hack_up_date - self.delivered_or_rehack_date).days
            return None
        if self.delivered_or_rehack and not self.hack_up:
            if self.delivered_or_rehack_date:
                today = as_of or timezone.localdate()
                return (today - self.delivered_or_rehack_date).days
            return None
        return None

    @property
    def days_to_hack_up(self) -> int | None:
        return self.get_days_to_hack_up()

    def get_stage_info(self, as_of: date | None = None) -> tuple[float, str, str]:
        today = as_of or timezone.localdate()
        if self.leased:
            return (7.0, "Leased", "slate")
        if self.hack_up and not self.reserved:
            return (1.0, "On-Site + Not Reserved", "emerald")
        if self.hack_up and self.reserved:
            return (2.0, "On-Site + Reserved", "cyan")
        if self.tlc_appt_date and self.tlc_appt_date < today:
            return (3.0, "Appt Passed + Not Completed", "red")
        if self.tlc_appt_date and self.tlc_appt_date > today and not self.reserved:
            return (3.5, "Appt Upcoming + Unreserved", "amber")
        if self.tlc_appt_date and self.tlc_appt_date >= today and self.reserved:
            return (4.0, "Appt Upcoming + Reserved", "blue")
        if self.tlc_appt_date and self.tlc_appt_date == today and not self.reserved:
            return (5.0, "Appt Today + Unreserved", "amber")
        return (6.0, "In Pipeline", "gray")

    @property
    def stage_info(self) -> tuple[float, str, str]:
        return self.get_stage_info()

    @property
    def stage_sort(self) -> float:
        return self.stage_info[0]

    @property
    def stage_label(self) -> str:
        return self.stage_info[1]

    @property
    def stage_color(self) -> str:
        return self.stage_info[2]

    @property
    def vehicle_summary(self) -> str:
        parts = []
        if self.vehicle_year:
            parts.append(str(self.vehicle_year))
        if self.vehicle_model:
            parts.append(self.vehicle_model)
        return " ".join(parts) or "Vehicle TBD"

    @property
    def short_vin(self) -> str:
        if not self.vin:
            return ""
        if len(self.vin) <= 8:
            return self.vin
        return f"...{self.vin[-8:]}"

    def toggle_milestone(
        self,
        field_name: str,
        value: bool,
        actor=None,
        *,
        as_of: date | None = None,
    ) -> dict:
        """
        Toggle a workflow milestone boolean and auto-stamp or clear its paired date.
        Saves immediately when the instance has a PK, and returns an audit diff dict.
        """
        if field_name not in MILESTONE_MAP:
            raise ValueError(f"Unknown milestone field: {field_name}")

        date_field = MILESTONE_MAP[field_name][0]
        old_bool = bool(getattr(self, field_name))
        old_date = getattr(self, date_field)
        new_bool = bool(value)

        setattr(self, field_name, new_bool)
        if new_bool:
            if old_date is None:
                setattr(self, date_field, as_of or timezone.localdate())
        else:
            setattr(self, date_field, None)

        new_date = getattr(self, date_field)

        update_fields = [field_name, date_field, "updated_at"]
        if actor is not None:
            self.updated_by = actor
            update_fields.append("updated_by")

        if self.pk is not None:
            self.save(update_fields=update_fields)

        return {
            field_name: {"old": old_bool, "new": new_bool},
            date_field: {
                "old": old_date.isoformat() if old_date else None,
                "new": new_date.isoformat() if new_date else None,
            },
        }

    def __str__(self) -> str:
        label = self.medallion_no or "Unassigned"
        return f"{label} ({self.vehicle_summary})"


class HackUpSettings(models.Model):
    """Singleton (pk=1) for Admin-editable Hack Ups workflow defaults & TIF notification behavior."""

    auto_notify_tif_on_wav_complete = models.BooleanField(default=True)
    default_hack_type = models.CharField(
        max_length=20,
        choices=HackUpVehicle.HackType.choices,
        default=HackUpVehicle.HackType.NEW_CAR,
    )
    default_vehicle_type = models.CharField(
        max_length=10,
        choices=HackUpVehicle.VehicleType.choices,
        default=HackUpVehicle.VehicleType.WAV,
    )
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Hack Up Settings"
        verbose_name_plural = "Hack Up Settings"

    @classmethod
    def get_solo(cls) -> "HackUpSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self) -> str:
        return "Hack Up Settings"
