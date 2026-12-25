from __future__ import annotations

import os
import re
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import models
from django.utils import timezone

from apps.core.time_utils import eastern_today
from apps.notifications.crypto import decrypt_secret, encrypt_secret


def normalize_lead_phone(raw: str | None) -> str:
    """Normalize US 10-digit phone numbers to canonical E.164 (+1XXXXXXXXXX), or '' if invalid."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return ""


def format_lead_phone_display(raw: str | None) -> str:
    """Format normalized phone as XXX-XXX-XXXX for UI readability."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        last10 = digits[-10:]
        return f"{last10[:3]}-{last10[3:6]}-{last10[6:]}"
    return str(raw or "").strip()


def normalize_crm_hack(raw: str | None) -> str:
    """Normalize TLC hack license (strip whitespace/trailing .0 from Excel, uppercase)."""
    text = str(raw or "").strip().upper()
    if not text or text in ("NONE", "NAN", "NULL", "-"):
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    cleaned = re.sub(r"[^A-Z0-9]", "", text)
    return cleaned[:40]


def normalize_crm_medallion(raw: str | None) -> str:
    """Normalize NYC medallion number cleanly (handling Excel scientific notation like 1.0E60 -> 1E60)."""
    text = str(raw or "").strip().upper()
    if not text or text in ("NONE", "NAN", "NULL", "-"):
        return ""
    sci_match = re.fullmatch(r"(\d+)\.0+E\+?(\d+)", text)
    if sci_match:
        text = f"{sci_match.group(1)}E{sci_match.group(2)}"
    elif re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text.replace(" ", "")[:20]


SEED_DROPDOWN_OPTIONS: dict[str, list[str]] = {
    "OPPORTUNITY_STAGE": [
        "Wait List",
        "Open / Quoted",
        "Closed Won",
        "Closed Lost",
    ],
    "OPPORTUNITY_SOURCE": [
        "Worked at QML",
        "Referral",
        "Drove By Building",
        "Clubhouse",
        "Facebook",
        "Google",
        "Text Blast",
        "Flyer",
        "Other",
    ],
    "LEAD_SOURCE": [
        "Worked at QML (Win-Back)",
        "After-Hours AI",
        "Bumper Sticker Ad",
        "Referral",
        "Facebook",
        "WhatsApp",
        "Flyer Run",
        "Taxi School",
        "Airport",
        "Taxify.com",
        "NYC Taxi Cab",
        "Social Video",
        "Website Form",
        "Walk-In",
        "CSV Import",
        "Other",
    ],
    "LOST_REASON": [
        "Price",
        "Chose Uber / Lyft",
        "No Vehicle Available",
        "Not Approved by Insurance",
        "No Response",
        "Other",
    ],
    "LEASE_TYPE": [
        "DOV",
        "Weekly",
        "MOD",
        "Manager",
        "Weekly-DOV",
    ],
    "VEHICLE_MODEL": [
        "Toyota Sienna",
        "Toyota RAV4",
        "Nissan NV200",
        "Ford Transit Connect",
        "Ford Escape",
        "Hybrid",
        "Any",
    ],
    "RETURN_REASON": [
        "Switch",
        "Vacation",
        "New",
        "Repossession",
        "Emergency",
        "We Pick Up",
        "Price",
        "Other",
    ],
    "CASE_MARKED": [
        "Scheduled",
        "Inventory",
        "Unavailable",
        "Medallion Returned",
        "Medallion Returned to Owner",
        "New",
    ],
    "CASE_UPCOMING": [
        "Available",
        "Reserved",
        "Leased",
    ],
}

INVENTORY_MARKED_LOWER = frozenset(
    {"inventory", "medallion returned", "new", "unavailable"}
)
CONFIRMED_RETURN_MARKED_LOWER = frozenset(
    {"inventory", "medallion returned", "medallion returned to owner", "new", "unavailable"}
)
ALWAYS_HANDOFF_MARKED_LOWER = frozenset(
    {"inventory", "medallion returned", "medallion returned to owner"}
)
DRIVER_GATED_HANDOFF_MARKED_LOWER = frozenset({"new", "unavailable"})


def is_case_in_inventory(
    marked: str | None, upcoming_status: str | None, lease_date
) -> bool:
    marked_low = (marked or "").strip().lower()
    up_low = (upcoming_status or "").strip().lower()
    return (
        up_low != "leased"
        and lease_date is None
        and marked_low in INVENTORY_MARKED_LOWER
    )


def is_case_confirmed_return(marked: str | None, return_date) -> bool:
    marked_low = (marked or "").strip().lower()
    return bool(return_date is not None or marked_low in CONFIRMED_RETURN_MARKED_LOWER)


def is_case_insurance_handoff(
    marked: str | None,
    return_date,
    driver_hack: str | None,
    contact_name: str | None,
) -> bool:
    marked_low = (marked or "").strip().lower()
    has_driver = bool((driver_hack or "").strip() or (contact_name or "").strip())
    if marked_low in ALWAYS_HANDOFF_MARKED_LOWER:
        return True
    if marked_low in DRIVER_GATED_HANDOFF_MARKED_LOWER:
        return has_driver
    return bool(return_date is not None)


class CrmSettings(models.Model):
    """Singleton (pk=1) CRM operational, TLC API, and Leasing Leads settings."""

    class ScoreboardCadence(models.TextChoices):
        DAILY_WEEKDAYS = "DAILY_WEEKDAYS", "Daily (Mon–Fri)"
        WEEKLY_FRIDAY = "WEEKLY_FRIDAY", "Weekly (Fridays)"

    tlc_api_enabled = models.BooleanField(default=True)
    tlc_api_app_token = models.CharField(max_length=120, blank=True, default="")
    inventory_alert_days = models.PositiveSmallIntegerField(default=14)
    encrypted_lead_intake_token = models.TextField(blank=True, default="")
    leasing_callback_phone = models.CharField(
        max_length=32,
        blank=True,
        default="917-310-0331",
    )
    winback_exclude_negative_balance = models.BooleanField(
        default=False,
        help_text="When enabled, dormant win-back seeder skips drivers with negative Bekman's debt beyond threshold.",
    )
    winback_max_debt_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("500.00"),
        help_text="Maximum negative balance allowed (e.g. 500.00 skips balance < -500.00; 0.00 skips any negative balance).",
    )
    # Phase 2: Overnight Win-Back Auto-Replenisher
    auto_winback_enabled = models.BooleanField(
        default=False,
        help_text="When enabled, tops up unassigned NEW win-back leads once nightly (03:00–03:59 ET) when below floor.",
    )
    auto_winback_floor = models.PositiveIntegerField(
        default=150,
        help_text="Top up when unassigned NEW WINBACK_POS leads fall below this floor.",
    )
    auto_winback_batch_size = models.PositiveIntegerField(
        default=100,
        help_text="Number of win-back leads to seed per overnight run (clamped 20–200).",
    )
    auto_winback_days_inactive = models.PositiveIntegerField(
        default=60,
        help_text="Minimum days inactive in Bekman's for overnight win-back seeding.",
    )
    last_auto_winback_run_date = models.DateField(null=True, blank=True)

    # Phase 2: Bounded Setter Self-Pull
    setter_self_pull_enabled = models.BooleanField(
        default=True,
        help_text="Allow setters to pull bounded batches of unassigned open leads from Call Mode.",
    )
    setter_pull_batch_size = models.PositiveIntegerField(
        default=15,
        help_text="Leads assigned per 'Get Next Leads' click (clamped 5–50).",
    )
    setter_max_open_assigned = models.PositiveIntegerField(
        default=30,
        help_text="Hard ceiling on open leads a setter can hold assigned at once.",
    )
    setter_max_daily_pull = models.PositiveIntegerField(
        default=75,
        help_text="Hard Eastern-day ceiling on self-pulled leads per setter.",
    )

    # Phase 2: Setter Bonuses & Automated Digests (Walk-In + Executive Scoreboard)
    bonus_per_showed_usd = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("20.00"),
    )
    bonus_per_won_lease_usd = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("75.00"),
    )
    bonus_per_driver_referral_usd = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    daily_walkin_email_enabled = models.BooleanField(default=True)
    daily_walkin_send_hour_et = models.PositiveSmallIntegerField(
        default=8,
        help_text="Eastern hour for :30 send window (e.g. 8 = 8:30 AM ET).",
    )
    last_daily_walkin_sent_date = models.DateField(null=True, blank=True)

    scoreboard_email_enabled = models.BooleanField(default=False)
    scoreboard_recipients = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline separated executive emails for Scoreboard & Bonus digest.",
    )
    scoreboard_cadence = models.CharField(
        max_length=20,
        choices=ScoreboardCadence.choices,
        default=ScoreboardCadence.WEEKLY_FRIDAY,
    )
    scoreboard_send_hour_et = models.PositiveSmallIntegerField(
        default=17,
        help_text="Eastern hour for :30 send window (e.g. 17 = 5:30 PM ET).",
    )
    last_scoreboard_sent_date = models.DateField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "CRM Settings"
        verbose_name_plural = "CRM Settings"

    @classmethod
    def get_solo(cls) -> "CrmSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_lead_intake_token(self, raw_token: str) -> None:
        cleaned = (raw_token or "").strip()
        if not cleaned:
            return
        self.encrypted_lead_intake_token = encrypt_secret(cleaned)

    def clear_lead_intake_token(self) -> None:
        self.encrypted_lead_intake_token = ""

    def get_lead_intake_token(self) -> str:
        """Return decrypted DB intake token if stored, else fallback to CRM_LEAD_INTAKE_TOKEN env var."""
        if (self.encrypted_lead_intake_token or "").strip():
            return decrypt_secret(self.encrypted_lead_intake_token)
        env_tok = getattr(settings, "CRM_LEAD_INTAKE_TOKEN", "") or os.getenv("CRM_LEAD_INTAKE_TOKEN", "")
        return str(env_tok).strip()

    @property
    def has_db_lead_intake_token(self) -> bool:
        return bool((self.encrypted_lead_intake_token or "").strip())

    @property
    def has_env_lead_intake_token(self) -> bool:
        env_tok = getattr(settings, "CRM_LEAD_INTAKE_TOKEN", "") or os.getenv("CRM_LEAD_INTAKE_TOKEN", "")
        return bool(str(env_tok).strip())

    @property
    def effective_leasing_callback_phone(self) -> str:
        return (self.leasing_callback_phone or "").strip() or "917-310-0331"

    def get_scoreboard_recipient_list(self) -> list[str]:
        """Parse, validate, and case-insensitively deduplicate scoreboard recipient emails."""
        raw_tokens = re.split(r"[,;\r\n]+", self.scoreboard_recipients or "")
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
        return f"CRM Settings (TLC API={'On' if self.tlc_api_enabled else 'Off'}, Alert>={self.inventory_alert_days}d)"


class CrmDropdownOption(models.Model):
    """Admin-customizable dropdown options across all CRM forms and workflows."""

    class Category(models.TextChoices):
        OPPORTUNITY_STAGE = "OPPORTUNITY_STAGE", "Opportunity Stage"
        OPPORTUNITY_SOURCE = "OPPORTUNITY_SOURCE", "Opportunity / Lead Source"
        LEAD_SOURCE = "LEAD_SOURCE", "Leasing Lead Source"
        LOST_REASON = "LOST_REASON", "Lost Reason"
        LEASE_TYPE = "LEASE_TYPE", "Lease Type"
        VEHICLE_MODEL = "VEHICLE_MODEL", "Vehicle Model"
        RETURN_REASON = "RETURN_REASON", "Return Reason"
        CASE_MARKED = "CASE_MARKED", "Case Marked Status"
        CASE_UPCOMING = "CASE_UPCOMING", "Case Upcoming Status"

    category = models.CharField(max_length=32, choices=Category.choices, db_index=True)
    label = models.CharField(max_length=80)
    sort_order = models.PositiveSmallIntegerField(default=10)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        unique_together = [("category", "label")]
        ordering = ["category", "sort_order", "label"]
        verbose_name = "CRM Dropdown Option"
        verbose_name_plural = "CRM Dropdown Options"

    def save(self, *args, **kwargs):
        self.label = (self.label or "").strip()[:80]
        super().save(*args, **kwargs)

    @classmethod
    def get_active_labels(cls, category: str) -> list[str]:
        labels = list(
            cls.objects.filter(category=category, is_active=True)
            .order_by("sort_order", "label")
            .values_list("label", flat=True)
        )
        return labels or list(SEED_DROPDOWN_OPTIONS.get(category, []))

    def __str__(self) -> str:
        return f"{self.get_category_display()}: {self.label}"


class CrmContact(models.Model):
    """Prospects and CRM lead metadata supplementing pos_mirror.pos_drivers."""

    hack_license = models.CharField(max_length=40, unique=True)
    first_name = models.CharField(max_length=80, blank=True, default="")
    last_name = models.CharField(max_length=80, blank=True, default="")
    email = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    lead_source = models.CharField(max_length=80, blank=True, default="")
    contact_owner = models.CharField(max_length=120, blank=True, default="")
    tlc_expiration_date = models.DateField(null=True, blank=True)
    tlc_last_checked_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "hack_license"]
        verbose_name = "CRM Contact"
        verbose_name_plural = "CRM Contacts"

    def save(self, *args, **kwargs):
        self.hack_license = normalize_crm_hack(self.hack_license)
        self.first_name = (self.first_name or "").strip()[:80]
        self.last_name = (self.last_name or "").strip()[:80]
        self.email = (self.email or "").strip()[:150]
        self.phone = (self.phone or "").strip()[:40]
        self.lead_source = (self.lead_source or "").strip()[:80]
        self.contact_owner = (self.contact_owner or "").strip()[:120]
        super().save(*args, **kwargs)

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p).strip()

    def __str__(self) -> str:
        name = self.full_name or self.hack_license
        return f"{name} ({self.hack_license})"


class CrmOpportunity(models.Model):
    """Driver leasing pipeline & Closed Won deal terms."""

    external_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150, blank=True, default="")
    email = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    created_datetime = models.DateTimeField(default=timezone.now, db_index=True)
    source = models.CharField(max_length=80, blank=True, default="", db_index=True)
    model_looking_for = models.CharField(max_length=80, blank=True, default="")
    lease_looking_for = models.CharField(max_length=80, blank=True, default="")
    quoted_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    stage = models.CharField(max_length=60, default="Open / Quoted", db_index=True)
    lost_reason = models.CharField(max_length=160, blank=True, default="")
    note = models.TextField(blank=True, default="")
    follow_up_date = models.DateField(null=True, blank=True, db_index=True)
    follow_up_notes = models.TextField(blank=True, default="")
    owner = models.CharField(max_length=120, blank=True, default="", db_index=True)
    validated = models.BooleanField(default=False, db_index=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    insurance_validated = models.BooleanField(default=False, db_index=True)
    insurance_validated_at = models.DateTimeField(null=True, blank=True)
    insurance_validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    # Closed Won Deal Terms
    close_date = models.DateField(null=True, blank=True, db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    lease_type = models.CharField(max_length=60, blank=True, default="")
    vehicle_model = models.CharField(max_length=80, blank=True, default="")
    vehicle_year = models.PositiveSmallIntegerField(null=True, blank=True)
    lease_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    deposit = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    deposit_weekly = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    deposit_weeks = models.PositiveSmallIntegerField(null=True, blank=True)
    deposit_notes = models.CharField(max_length=255, blank=True, default="")
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    discount_term = models.CharField(max_length=80, blank=True, default="")
    discount_notes = models.CharField(max_length=255, blank=True, default="")
    starting_days_free = models.PositiveSmallIntegerField(null=True, blank=True)
    starting_discount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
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
        ordering = ["-created_datetime", "-id"]
        verbose_name = "CRM Opportunity"
        verbose_name_plural = "CRM Opportunities"

    def save(self, *args, **kwargs):
        self.driver_hack = normalize_crm_hack(self.driver_hack)
        self.medallion_no = normalize_crm_medallion(self.medallion_no)
        self.driver_name = (self.driver_name or "").strip()[:150]
        self.email = (self.email or "").strip()[:150]
        self.phone = (self.phone or "").strip()[:40]
        self.stage = (self.stage or "Open / Quoted").strip()[:60]
        super().save(*args, **kwargs)

    @property
    def is_closed_won(self) -> bool:
        return (self.stage or "").strip().lower() == "closed won"

    @property
    def is_closed_lost(self) -> bool:
        return (self.stage or "").strip().lower() == "closed lost"

    @property
    def is_open_pipeline(self) -> bool:
        return not self.is_closed_won and not self.is_closed_lost

    def __str__(self) -> str:
        who = self.driver_name or self.driver_hack or f"Opp #{self.pk}"
        return f"{who} [{self.stage}]"


class CrmCase(models.Model):
    """Vehicle returns, inventory turnover, and upcoming driver re-leasing cases."""

    external_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    date_added = models.DateField(default=eastern_today, db_index=True)
    medallion_no = models.CharField(max_length=20, db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    contact_name = models.CharField(max_length=150, blank=True, default="")
    scheduled_return_date = models.DateField(null=True, blank=True, db_index=True)
    return_reason = models.CharField(max_length=80, blank=True, default="")
    note = models.TextField(blank=True, default="")
    vehicle_year = models.PositiveSmallIntegerField(null=True, blank=True)
    vehicle_model = models.CharField(max_length=80, blank=True, default="")
    marked = models.CharField(max_length=60, default="Scheduled", db_index=True)
    return_datetime = models.DateTimeField(null=True, blank=True)
    return_date = models.DateField(null=True, blank=True, db_index=True)
    validated = models.BooleanField(default=False, db_index=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    insurance_validated = models.BooleanField(default=False, db_index=True)
    insurance_validated_at = models.DateTimeField(null=True, blank=True)
    insurance_validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    upcoming_status = models.CharField(max_length=40, default="Available", db_index=True)
    lease_date = models.DateField(null=True, blank=True, db_index=True)
    upcoming_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    owner = models.CharField(max_length=120, blank=True, default="", db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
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
        ordering = ["-date_added", "-id"]
        verbose_name = "CRM Case"
        verbose_name_plural = "CRM Cases"

    def save(self, *args, **kwargs):
        self.medallion_no = normalize_crm_medallion(self.medallion_no)
        self.driver_hack = normalize_crm_hack(self.driver_hack)
        self.upcoming_hack = normalize_crm_hack(self.upcoming_hack)
        self.contact_name = (self.contact_name or "").strip()[:150]
        self.marked = (self.marked or "Scheduled").strip()[:60]
        self.upcoming_status = (self.upcoming_status or "Available").strip()[:40]
        super().save(*args, **kwargs)

    @property
    def days_in_inventory(self) -> int | None:
        if self.return_date is None:
            return None
        end_date = self.lease_date or eastern_today()
        return max(0, (end_date - self.return_date).days)

    @property
    def is_in_inventory(self) -> bool:
        return is_case_in_inventory(self.marked, self.upcoming_status, self.lease_date)

    @property
    def is_confirmed_return(self) -> bool:
        return is_case_confirmed_return(self.marked, self.return_date)

    @property
    def is_insurance_handoff_candidate(self) -> bool:
        return is_case_insurance_handoff(
            self.marked, self.return_date, self.driver_hack, self.contact_name
        )

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.marked} / {self.upcoming_status})"


class CrmTlcStatus(models.Model):
    """Persisted NYC Open Data TLC license verification cache per normalized hack license."""

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        EXPIRED = "EXPIRED", "Expired"
        NOT_FOUND = "NOT_FOUND", "Not Found"
        ERROR = "ERROR", "API Error"

    hack_license = models.CharField(max_length=40, unique=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.NOT_FOUND,
        db_index=True,
    )
    tlc_name = models.CharField(max_length=150, blank=True, default="")
    expiration_date = models.DateField(null=True, blank=True, db_index=True)
    source_last_updated = models.DateField(null=True, blank=True)
    checked_at = models.DateTimeField(default=timezone.now, db_index=True)
    error_message = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-checked_at", "hack_license"]
        verbose_name = "CRM TLC Status"
        verbose_name_plural = "CRM TLC Statuses"

    def save(self, *args, **kwargs):
        self.hack_license = normalize_crm_hack(self.hack_license)
        self.tlc_name = (self.tlc_name or "").strip()[:150]
        self.error_message = (self.error_message or "").strip()[:255]
        super().save(*args, **kwargs)

    @property
    def is_active(self) -> bool:
        return self.status == self.Status.ACTIVE and (
            self.expiration_date is None or self.expiration_date >= eastern_today()
        )

    def __str__(self) -> str:
        return f"{self.hack_license}: {self.status}"


class CrmInventoryReportEmailConfig(models.Model):
    """Singleton (pk=1) config for automated & on-demand CRM inventory summary emails."""

    class Frequency(models.TextChoices):
        WEEKDAYS = "WEEKDAYS", "Weekdays (Mon–Fri)"
        DAILY = "DAILY", "Every Day (Mon–Sun)"
        WEEKLY = "WEEKLY", "Weekly (Selected Day)"

    DAY_OF_WEEK_CHOICES = [
        (0, "Monday"),
        (1, "Tuesday"),
        (2, "Wednesday"),
        (3, "Thursday"),
        (4, "Friday"),
        (5, "Saturday"),
        (6, "Sunday"),
    ]

    is_enabled = models.BooleanField(default=False)
    sender_email = models.EmailField(default="kosta@qmltaxi.com")
    sender_name = models.CharField(
        max_length=120, default="QML Fleet Inventory", blank=True
    )
    recipients = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline separated executive/manager email addresses",
    )
    frequency = models.CharField(
        max_length=16,
        choices=Frequency.choices,
        default=Frequency.WEEKDAYS,
    )
    send_day_of_week = models.PositiveSmallIntegerField(
        choices=DAY_OF_WEEK_CHOICES,
        default=0,
    )
    send_hour_est = models.PositiveSmallIntegerField(default=8)
    subject_template = models.CharField(
        max_length=200,
        default="QML Inventory & Upcoming Returns — {date_label}",
        blank=True,
    )
    custom_intro = models.TextField(blank=True, default="")
    last_sent_date = models.DateField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "CRM Inventory Report Email Config"
        verbose_name_plural = "CRM Inventory Report Email Config"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "CrmInventoryReportEmailConfig":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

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

    def schedule_summary(self) -> str:
        hr = int(self.send_hour_est or 0)
        suffix = "AM" if hr < 12 else "PM"
        hr_12 = 12 if (hr % 12 == 0) else (hr % 12)
        time_lbl = f"{hr_12}:00 {suffix} ET"
        if self.frequency == self.Frequency.DAILY:
            return f"Daily {time_lbl}"
        if self.frequency == self.Frequency.WEEKLY:
            return f"{self.get_send_day_of_week_display()}s {time_lbl}"
        return f"Weekdays {time_lbl}"

    def __str__(self) -> str:
        return f"CRM Inventory Report Config ({self.sender_email})"


class CrmInventoryReportEmailLog(models.Model):
    """Append-only delivery log for CRM inventory executive summary emails."""

    class TriggerType(models.TextChoices):
        AUTO = "AUTO", "Scheduled Auto"
        MANUAL = "MANUAL", "Manual Send"

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"
        DRY_RUN = "DRY_RUN", "Dry Run"

    report_date = models.DateField(null=True, blank=True, db_index=True)
    trigger_type = models.CharField(
        max_length=16,
        choices=TriggerType.choices,
        default=TriggerType.MANUAL,
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    sender_email = models.CharField(max_length=255, blank=True, default="")
    recipients = models.TextField(blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    summary_snapshot = models.CharField(max_length=200, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "CRM Inventory Report Email Log"
        verbose_name_plural = "CRM Inventory Report Email Logs"

    def __str__(self) -> str:
        return f"Inventory Report {self.report_date} [{self.status}]"


# ============================================================================
# QML Driver Leasing Leads, Suppression, Activity, Appointments & Calendar Sync
# ============================================================================

DEFAULT_QML_OFFICE_LOCATION = "21-03 44th Avenue, Long Island City, NY 11101"


class CrmLeadSuppression(models.Model):
    """Global Do-Not-Call suppression table blocking outbound seeding, intake, and SMS."""

    phone = models.CharField(max_length=20, unique=True, db_index=True)
    reason = models.CharField(max_length=255, blank=True, default="")
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="added_crm_suppressions",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "CRM Lead Suppression (DNC)"
        verbose_name_plural = "CRM Lead Suppressions (DNC)"

    def save(self, *args, **kwargs):
        norm = normalize_lead_phone(self.phone)
        if norm:
            self.phone = norm
        else:
            self.phone = (self.phone or "").strip()[:20]
        self.reason = (self.reason or "").strip()[:255]
        super().save(*args, **kwargs)

    @property
    def phone_display(self) -> str:
        return format_lead_phone_display(self.phone)

    def __str__(self) -> str:
        return f"DNC {self.phone_display}"


class CrmLead(models.Model):
    """QML Driver Leasing lead record powering Setter Power Queue & conversion funnel."""

    class Source(models.TextChoices):
        WINBACK_POS = "WINBACK_POS", "Win-Back (Bekman's)"
        AFTER_HOURS_AI = "AFTER_HOURS_AI", "After-Hours AI"
        WEB_FORM = "WEB_FORM", "Website Form"
        REFERRAL = "REFERRAL", "Driver Referral"
        WALK_IN = "WALK_IN", "Walk-In"
        PAID_ADS = "PAID_ADS", "Paid Ads"
        CSV_IMPORT = "CSV_IMPORT", "CSV Import"
        FB_GROUP = "FB_GROUP", "Facebook Group"
        WHATSAPP = "WHATSAPP", "WhatsApp"
        FLYER_QR = "FLYER_QR", "Flyer / QR Code"
        TAXI_SCHOOL = "TAXI_SCHOOL", "Taxi School"
        LISTING_SITE = "LISTING_SITE", "Listing Site"
        SOCIAL_VIDEO = "SOCIAL_VIDEO", "Social Video"

    class Status(models.TextChoices):
        NEW = "NEW", "New"
        ATTEMPTING = "ATTEMPTING", "Attempting"
        CONTACTED = "CONTACTED", "Contacted"
        QUALIFIED = "QUALIFIED", "Qualified"
        APPOINTMENT_BOOKED = "APPOINTMENT_BOOKED", "Appointment Booked"
        SHOWED = "SHOWED", "Showed"
        WON = "WON", "Won"
        LOST = "LOST", "Lost"
        DO_NOT_CALL = "DO_NOT_CALL", "Do Not Call"

    class Priority(models.TextChoices):
        HOT = "HOT", "Hot"
        WARM = "WARM", "Warm"
        STANDARD = "STANDARD", "Standard"

    class PreferredLeaseType(models.TextChoices):
        SHIFT = "SHIFT", "Shift"
        WEEKLY = "WEEKLY", "Weekly"
        LTO = "LTO", "LTO"
        WAV = "WAV", "WAV"
        UNDECIDED = "UNDECIDED", "Undecided"

    full_name = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=20, unique=True, db_index=True)
    email = models.CharField(max_length=150, blank=True, default="")
    hack_license = models.CharField(max_length=40, blank=True, default="", db_index=True)

    source = models.CharField(
        max_length=80,
        default=Source.WEB_FORM,
        db_index=True,
    )
    campaign_tag = models.CharField(
        max_length=80,
        blank=True,
        default="",
        db_index=True,
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.NEW,
        db_index=True,
    )
    priority = models.CharField(
        max_length=16,
        choices=Priority.choices,
        default=Priority.STANDARD,
        db_index=True,
    )
    preferred_lease_type = models.CharField(
        max_length=16,
        choices=PreferredLeaseType.choices,
        default=PreferredLeaseType.UNDECIDED,
    )

    tlc_status_verified = models.BooleanField(default=False, db_index=True)
    tlc_expiration_date = models.DateField(null=True, blank=True)
    tlc_verified_at = models.DateTimeField(null=True, blank=True)
    tlc_license_type = models.CharField(max_length=60, blank=True, default="")

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_crm_leads",
        db_index=True,
    )
    next_follow_up_at = models.DateTimeField(null=True, blank=True, db_index=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)

    source_after_hours_call = models.ForeignKey(
        "after_hours.AfterHoursCallLog",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="crm_leads",
    )
    referred_by_driver_id = models.CharField(max_length=40, blank=True, default="")
    converted_contact = models.ForeignKey(
        CrmContact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="source_leads",
    )
    converted_opportunity = models.ForeignKey(
        CrmOpportunity,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="source_leads",
    )
    won_at = models.DateTimeField(null=True, blank=True, db_index=True)
    won_medallion_number = models.CharField(max_length=20, blank=True, default="")
    won_verified_by_pos = models.BooleanField(default=False, db_index=True)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "CRM Leasing Lead"
        verbose_name_plural = "CRM Leasing Leads"
        indexes = [
            models.Index(
                fields=["assigned_to", "status", "priority", "next_follow_up_at"],
                name="crm_lead_queue_idx",
            ),
            models.Index(
                fields=["status", "source"],
                name="crm_lead_status_src_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        norm_phone = normalize_lead_phone(self.phone)
        if norm_phone:
            self.phone = norm_phone
        else:
            self.phone = (self.phone or "").strip()[:20]
        self.full_name = (self.full_name or "").strip()[:150]
        self.email = (self.email or "").strip()[:150]
        self.hack_license = normalize_crm_hack(self.hack_license)
        self.source = (self.source or self.Source.WEB_FORM).strip()[:80]
        self.campaign_tag = (self.campaign_tag or "").strip()[:80]
        self.tlc_license_type = (self.tlc_license_type or "").strip()[:60]
        self.referred_by_driver_id = (self.referred_by_driver_id or "").strip()[:40]
        self.won_medallion_number = normalize_crm_medallion(self.won_medallion_number)
        super().save(*args, **kwargs)
        if self.status == self.Status.DO_NOT_CALL and self.phone:
            CrmLeadSuppression.objects.get_or_create(
                phone=self.phone,
                defaults={"reason": "Lead marked Do Not Call"},
            )

    @property
    def phone_display(self) -> str:
        return format_lead_phone_display(self.phone)

    def get_source_display(self) -> str:
        """Map legacy CrmLead.Source codes cleanly while displaying Admin-added custom labels verbatim."""
        legacy_map = dict(self.Source.choices)
        return legacy_map.get(self.source, self.source or "Other")

    def __str__(self) -> str:
        who = self.full_name or self.phone_display
        return f"{who} [{self.status}]"


class CrmLeadActivity(models.Model):
    """Append-only audit trail for setter calls, SMS, TLC checks, status changes, and bookings."""

    class ActivityType(models.TextChoices):
        CALL = "CALL", "Call"
        SMS = "SMS", "SMS"
        NOTE = "NOTE", "Note"
        STATUS_CHANGE = "STATUS_CHANGE", "Status Change"
        TLC_CHECK = "TLC_CHECK", "TLC Verification"
        BOOKING = "BOOKING", "Appointment Booked"

    class Outcome(models.TextChoices):
        NO_ANSWER = "NO_ANSWER", "No Answer"
        VOICEMAIL = "VOICEMAIL", "Voicemail"
        BUSY = "BUSY", "Busy"
        WRONG_NUMBER = "WRONG_NUMBER", "Wrong Number"
        CALLBACK_REQUESTED = "CALLBACK_REQUESTED", "Callback Requested"
        QUALIFIED = "QUALIFIED", "Qualified"
        NOT_INTERESTED = "NOT_INTERESTED", "Not Interested"
        DNC = "DNC", "Do Not Call"
        BOOKED = "BOOKED", "Booked"

    lead = models.ForeignKey(
        CrmLead,
        on_delete=models.CASCADE,
        related_name="activities",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="crm_lead_activities",
    )
    activity_type = models.CharField(
        max_length=20,
        choices=ActivityType.choices,
        db_index=True,
    )
    outcome = models.CharField(
        max_length=24,
        choices=Outcome.choices,
        blank=True,
        default="",
        db_index=True,
    )
    notes = models.TextField(blank=True, default="")
    source_event_key = models.CharField(
        max_length=140,
        blank=True,
        default="",
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "CRM Lead Activity"
        verbose_name_plural = "CRM Lead Activities"
        constraints = [
            models.UniqueConstraint(
                fields=["source_event_key"],
                condition=~models.Q(source_event_key=""),
                name="uniq_crm_lead_activity_source_event_key",
            ),
        ]

    def __str__(self) -> str:
        return f"Lead #{self.lead_id} · {self.activity_type} ({self.outcome or '-'})"


class CrmAppointment(models.Model):
    """In-office QML leasing appointment booked by setters for Sales Reps."""

    class Status(models.TextChoices):
        BOOKED = "BOOKED", "Booked"
        CONFIRMED = "CONFIRMED", "Confirmed"
        SHOWED = "SHOWED", "Showed"
        NO_SHOW = "NO_SHOW", "No-Show"
        RESCHEDULED = "RESCHEDULED", "Rescheduled"
        CANCELLED = "CANCELLED", "Cancelled"

    class ExternalCalendarProvider(models.TextChoices):
        NONE = "NONE", "None"
        GOOGLE = "GOOGLE", "Google Calendar"

    lead = models.ForeignKey(
        CrmLead,
        on_delete=models.CASCADE,
        related_name="appointments",
    )
    sales_rep = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="leasing_sales_appointments",
    )
    booked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="booked_leasing_appointments",
    )
    scheduled_at = models.DateTimeField(db_index=True)
    duration_minutes = models.PositiveSmallIntegerField(default=30)
    location = models.CharField(
        max_length=255,
        default=DEFAULT_QML_OFFICE_LOCATION,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.BOOKED,
        db_index=True,
    )
    confirmation_sms_sent_at = models.DateTimeField(null=True, blank=True)
    reminder_2h_sms_sent_at = models.DateTimeField(null=True, blank=True)

    # Future-proof calendar integration fields (zero migrations needed later)
    external_calendar_provider = models.CharField(
        max_length=16,
        choices=ExternalCalendarProvider.choices,
        default=ExternalCalendarProvider.NONE,
    )
    external_calendar_event_id = models.CharField(max_length=255, blank=True, default="")
    external_calendar_synced_at = models.DateTimeField(null=True, blank=True)
    external_calendar_sync_error = models.CharField(max_length=255, blank=True, default="")

    sales_outcome_notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scheduled_at", "id"]
        verbose_name = "CRM Leasing Appointment"
        verbose_name_plural = "CRM Leasing Appointments"
        indexes = [
            models.Index(
                fields=["status", "scheduled_at"],
                name="crm_appt_status_sched_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        self.location = (self.location or DEFAULT_QML_OFFICE_LOCATION).strip()[:255]
        self.external_calendar_event_id = (self.external_calendar_event_id or "").strip()[:255]
        self.external_calendar_sync_error = (self.external_calendar_sync_error or "").strip()[:255]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Appt #{self.pk} · {self.lead.full_name or self.lead.phone_display} ({self.status})"


class SalesRepCalendarProfile(models.Model):
    """Per-user leasing sales rep eligibility and calendar sync preferences."""

    class CalendarSyncMode(models.TextChoices):
        NONE = "NONE", "None (Email Notice Only)"
        ICS_EMAIL_INVITE = "ICS_EMAIL_INVITE", "ICS Email Calendar Invite (.ics)"
        GOOGLE_CALENDAR_API = "GOOGLE_CALENDAR_API", "Google Calendar API (Opt-In)"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sales_rep_calendar_profile",
    )
    is_leasing_sales_rep = models.BooleanField(default=False, db_index=True)
    calendar_sync_mode = models.CharField(
        max_length=24,
        choices=CalendarSyncMode.choices,
        default=CalendarSyncMode.ICS_EMAIL_INVITE,
    )
    google_calendar_id = models.CharField(max_length=255, blank=True, default="primary")
    encrypted_google_refresh_token = models.TextField(blank=True, default="")
    google_connected_email = models.EmailField(blank=True, default="")
    google_sync_enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["user__username"]
        verbose_name = "Sales Rep Calendar Profile"
        verbose_name_plural = "Sales Rep Calendar Profiles"

    def save(self, *args, **kwargs):
        self.google_calendar_id = (self.google_calendar_id or "primary").strip()[:255]
        self.google_connected_email = (self.google_connected_email or "").strip()
        super().save(*args, **kwargs)

    def set_google_refresh_token(self, raw_token: str) -> None:
        cleaned = (raw_token or "").strip()
        if not cleaned:
            return
        self.encrypted_google_refresh_token = encrypt_secret(cleaned)

    def clear_google_refresh_token(self) -> None:
        self.encrypted_google_refresh_token = ""

    def get_google_refresh_token(self) -> str:
        if not (self.encrypted_google_refresh_token or "").strip():
            return ""
        return decrypt_secret(self.encrypted_google_refresh_token)

    @property
    def has_google_refresh_token(self) -> bool:
        return bool((self.encrypted_google_refresh_token or "").strip())

    def __str__(self) -> str:
        return f"{self.user.username} (SalesRep={self.is_leasing_sales_rep}, Mode={self.calendar_sync_mode})"


class CrmDigestEmailLog(models.Model):
    """Append-only delivery log for CRM Daily Walk-In and Executive Scoreboard digest emails."""

    class DigestType(models.TextChoices):
        DAILY_WALKIN = "DAILY_WALKIN", "Daily Walk-In Sheet"
        SCOREBOARD = "SCOREBOARD", "Executive Scoreboard"

    class TriggerType(models.TextChoices):
        AUTO = "AUTO", "Scheduled Auto"
        MANUAL = "MANUAL", "Manual / Test Send"

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"
        DRY_RUN = "DRY_RUN", "Dry Run"

    digest_type = models.CharField(
        max_length=24,
        choices=DigestType.choices,
        db_index=True,
    )
    report_date = models.DateField(null=True, blank=True, db_index=True)
    trigger_type = models.CharField(
        max_length=16,
        choices=TriggerType.choices,
        default=TriggerType.AUTO,
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    sender_email = models.CharField(max_length=255, blank=True, default="")
    recipients = models.TextField(blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    summary_snapshot = models.CharField(max_length=255, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "CRM Digest Email Log"
        verbose_name_plural = "CRM Digest Email Logs"

    def __str__(self) -> str:
        return f"{self.get_digest_type_display()} {self.report_date} [{self.status}]"
