from __future__ import annotations

import os
import re
from datetime import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import models

from apps.notifications.crypto import decrypt_secret, encrypt_secret


class AlertTier(models.TextChoices):
    NONE = "NONE", "None (Log Only)"
    ROUTINE = "ROUTINE", "Routine"
    EMERGENCY = "EMERGENCY", "Emergency"


class CallCategory(models.TextChoices):
    BOOK_TAXI_RIDE = "BOOK_TAXI_RIDE", "Book Taxi Ride"
    VEHICLE_WILL_NOT_RUN_HIGHWAY = "VEHICLE_WILL_NOT_RUN_HIGHWAY", "Vehicle Won't Run (Highway)"
    VEHICLE_WILL_NOT_RUN_TOW = "VEHICLE_WILL_NOT_RUN_TOW", "Vehicle Won't Run (Tow)"
    METER_MED_SUS = "METER_MED_SUS", "Meter — Medallion Suspended"
    METER_DRIVER_NOT_AUTH = "METER_DRIVER_NOT_AUTH", "Meter — Driver Not Authorized"
    METER_PAYMENT_CURB = "METER_PAYMENT_CURB", "Meter — Payment / Curb"
    METER_OTHER_SHOP_OPEN = "METER_OTHER_SHOP_OPEN", "Meter — Other (Shop Open)"
    METER_OTHER_SHOP_CLOSED = "METER_OTHER_SHOP_CLOSED", "Meter — Other (Shop Closed)"
    ADD_REMOVE_DRIVER = "ADD_REMOVE_DRIVER", "Add / Remove Driver"
    ACCIDENT_REPAIR = "ACCIDENT_REPAIR", "Accident / Repair"
    DRIVER_ALL_ELSE = "DRIVER_ALL_ELSE", "Driver — All Else"
    LOST_ITEMS_SOLICITORS = "LOST_ITEMS_SOLICITORS", "Lost Items / Solicitors"
    LEASING_TAXIS = "LEASING_TAXIS", "Leasing Taxis"
    ALL_ELSE = "ALL_ELSE", "All Else"


ALL_ELSE_LAW_ENFORCEMENT_KEY = "ALL_ELSE_LAW_ENFORCEMENT"

CATEGORY_OVERRIDE_KEYS: tuple[tuple[str, str], ...] = (
    (CallCategory.BOOK_TAXI_RIDE, "Book Taxi Ride"),
    (CallCategory.VEHICLE_WILL_NOT_RUN_HIGHWAY, "Vehicle Won't Run (Highway)"),
    (CallCategory.VEHICLE_WILL_NOT_RUN_TOW, "Vehicle Won't Run (Tow)"),
    (CallCategory.METER_MED_SUS, "Meter — Medallion Suspended"),
    (CallCategory.METER_DRIVER_NOT_AUTH, "Meter — Driver Not Authorized"),
    (CallCategory.METER_PAYMENT_CURB, "Meter — Payment / Curb"),
    (CallCategory.METER_OTHER_SHOP_OPEN, "Meter — Other (Shop Open)"),
    (CallCategory.METER_OTHER_SHOP_CLOSED, "Meter — Other (Shop Closed)"),
    (CallCategory.ADD_REMOVE_DRIVER, "Add / Remove Driver"),
    (CallCategory.ACCIDENT_REPAIR, "Accident / Repair"),
    (CallCategory.DRIVER_ALL_ELSE, "Driver — All Else"),
    (CallCategory.LOST_ITEMS_SOLICITORS, "Lost Items / Solicitors"),
    (CallCategory.LEASING_TAXIS, "Leasing Taxis"),
    (CallCategory.ALL_ELSE, "All Else (Non-Law Enforcement)"),
    (ALL_ELSE_LAW_ENFORCEMENT_KEY, "All Else — Law Enforcement"),
)

CATEGORY_LABELS: dict[str, str] = dict(CATEGORY_OVERRIDE_KEYS)

CATEGORY_ALIASES: dict[str, str] = {
    "METER_OTHER_CLOSED": CallCategory.METER_OTHER_SHOP_CLOSED,
    "METER_OTHER_OPEN": CallCategory.METER_OTHER_SHOP_OPEN,
    "DRIVER_NOT_AUTHORIZED": CallCategory.METER_DRIVER_NOT_AUTH,
    "ALL_ELSE_LAW_ENFORCEMENT": ALL_ELSE_LAW_ENFORCEMENT_KEY,
}

DEFAULT_CATEGORY_ALERT_TIERS: dict[str, str] = {
    CallCategory.BOOK_TAXI_RIDE: AlertTier.NONE,
    CallCategory.VEHICLE_WILL_NOT_RUN_HIGHWAY: AlertTier.ROUTINE,
    CallCategory.VEHICLE_WILL_NOT_RUN_TOW: AlertTier.EMERGENCY,
    CallCategory.METER_MED_SUS: AlertTier.ROUTINE,
    CallCategory.METER_DRIVER_NOT_AUTH: AlertTier.ROUTINE,
    CallCategory.METER_PAYMENT_CURB: AlertTier.ROUTINE,
    CallCategory.METER_OTHER_SHOP_OPEN: AlertTier.ROUTINE,
    CallCategory.METER_OTHER_SHOP_CLOSED: AlertTier.EMERGENCY,
    CallCategory.ADD_REMOVE_DRIVER: AlertTier.ROUTINE,
    CallCategory.ACCIDENT_REPAIR: AlertTier.EMERGENCY,
    CallCategory.DRIVER_ALL_ELSE: AlertTier.ROUTINE,
    CallCategory.LOST_ITEMS_SOLICITORS: AlertTier.ROUTINE,
    CallCategory.LEASING_TAXIS: AlertTier.ROUTINE,
    CallCategory.ALL_ELSE: AlertTier.ROUTINE,
    ALL_ELSE_LAW_ENFORCEMENT_KEY: AlertTier.EMERGENCY,
}

DEFAULT_DRIVER_SMS_TOW_TEMPLATE = (
    "QML After-Hours Tow Partners:\n"
    "{towing_partners}\n"
    "If on a highway/parkway, call 911 for NYPD tow."
)

DEFAULT_DRIVER_SMS_LICENSE_TEMPLATE = (
    "QML After-Hours: Meter shows Driver Not Authorized. "
    "Check status with TLC ({tlc_phone}) or DMV ({dmv_phone}). "
    "Office hours: {office_hours_text}."
)

DEFAULT_DRIVER_SMS_ACCIDENT_TEMPLATE = (
    "QML Accident Checklist: 1) Call 911 if injured & get Police Report #. "
    "2) Photo plates, damage, scene & other driver license/ins. "
    "3) Get witness info. 4) Report to QML office next business day."
)


def default_towing_partners() -> list[dict]:
    return [
        {
            "name": "ATA Towing Inc",
            "phones": ["718-361-5831", "718-835-4033", "800-506-4002"],
            "active": True,
        },
        {
            "name": "Sardar Ji Towing",
            "phones": ["718-200-5460", "347-820-5494"],
            "active": True,
        },
        {
            "name": "Superfast Towing",
            "phones": ["917-572-5550"],
            "active": True,
        },
    ]


def default_category_alert_overrides() -> dict[str, str]:
    return dict(DEFAULT_CATEGORY_ALERT_TIERS)


def normalize_towing_partners(raw_partners) -> list[dict]:
    """Sanitize and normalize editable towing partner entries."""
    if not isinstance(raw_partners, list):
        return []
    cleaned: list[dict] = []
    for entry in raw_partners:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()[:120]
        raw_phones = entry.get("phones") or []
        if isinstance(raw_phones, str):
            raw_phones = re.split(r"[,;\r\n]+", raw_phones)
        phones: list[str] = []
        seen_phones: set[str] = set()
        for p in raw_phones:
            p_str = str(p or "").strip()[:32]
            if p_str and p_str not in seen_phones:
                seen_phones.add(p_str)
                phones.append(p_str)
        if not name and not phones:
            continue
        cleaned.append(
            {
                "name": name or "Towing Partner",
                "phones": phones,
                "active": bool(entry.get("active", True)),
            }
        )
    return cleaned


def parse_email_recipients(raw_text: str | None) -> list[str]:
    """Parse, validate, and case-insensitively deduplicate email recipients."""
    tokens = re.split(r"[,;\r\n]+", raw_text or "")
    seen: set[str] = set()
    valid: list[str] = []
    for token in tokens:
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


def parse_sms_recipients(raw_text: str | None) -> list[str]:
    """Parse and deduplicate US E.164 phone numbers (+1XXXXXXXXXX)."""
    from apps.sms.services import clean_phone

    tokens = re.split(r"[,;\r\n]+", raw_text or "")
    seen: set[str] = set()
    valid: list[str] = []
    for token in tokens:
        cleaned = clean_phone(token)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            valid.append(cleaned)
    return valid


class AfterHoursSettings(models.Model):
    """Singleton (pk=1) Admin-editable configuration for Retell AI After-Hours Receptionist."""

    is_enabled = models.BooleanField(default=True)
    encrypted_retell_api_key = models.TextField(blank=True, default="")
    retell_agent_id = models.CharField(max_length=120, blank=True, default="")

    # Editable Contacts
    towing_partners = models.JSONField(default=default_towing_partners, blank=True)
    curb_support_number = models.CharField(max_length=32, default="+18884327031")
    curb_support_dtmf_business = models.CharField(max_length=10, default="0")
    curb_support_dtmf_after_hours = models.CharField(max_length=10, default="1")
    curb_support_weekday_open = models.TimeField(default=time(8, 0))
    curb_support_weekday_close = models.TimeField(default=time(18, 0))
    curb_support_weekend_open = models.TimeField(null=True, blank=True, default=None)
    curb_support_weekend_close = models.TimeField(null=True, blank=True, default=None)

    curb_meter_shop_number = models.CharField(max_length=32, default="+17187888585")
    curb_meter_shop_ext = models.CharField(max_length=10, default="0")
    curb_meter_shop_weekday_open = models.TimeField(default=time(7, 0))
    curb_meter_shop_weekday_close = models.TimeField(default=time(23, 0))
    curb_meter_shop_weekend_open = models.TimeField(default=time(9, 0))
    curb_meter_shop_weekend_close = models.TimeField(default=time(17, 0))

    tlc_phone = models.CharField(max_length=32, default="718-391-5501")
    dmv_phone = models.CharField(max_length=32, default="1-800-698-2931")
    office_hours_text = models.CharField(
        max_length=255,
        default="Monday to Thursday 9:00 AM to 5:30 PM, and Friday 9:00 AM to 3:00 PM",
    )

    # Editable Alert Sets
    routine_email_recipients = models.TextField(blank=True, default="")
    emergency_email_recipients = models.TextField(
        blank=True,
        default="answerforceemergency@qmltaxi.com",
    )
    emergency_sms_recipients = models.TextField(
        blank=True,
        default="+19172246739\n+17187158884",
    )
    category_alert_overrides = models.JSONField(
        default=default_category_alert_overrides,
        blank=True,
    )

    # Editable Driver Auto-SMS Templates (plain GSM-7)
    driver_sms_tow_enabled = models.BooleanField(default=True)
    driver_sms_tow_template = models.TextField(
        blank=True,
        default=DEFAULT_DRIVER_SMS_TOW_TEMPLATE,
    )
    driver_sms_license_suspended_enabled = models.BooleanField(default=True)
    driver_sms_license_suspended_template = models.TextField(
        blank=True,
        default=DEFAULT_DRIVER_SMS_LICENSE_TEMPLATE,
    )
    driver_sms_accident_checklist_enabled = models.BooleanField(default=True)
    driver_sms_accident_checklist_template = models.TextField(
        blank=True,
        default=DEFAULT_DRIVER_SMS_ACCIDENT_TEMPLATE,
    )

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_after_hours_settings",
    )

    class Meta:
        verbose_name = "After-Hours Settings"
        verbose_name_plural = "After-Hours Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        self.retell_agent_id = (self.retell_agent_id or "").strip()[:120]
        self.curb_support_number = (self.curb_support_number or "").strip()[:32]
        self.curb_support_dtmf_business = (self.curb_support_dtmf_business or "").strip()[:10]
        self.curb_support_dtmf_after_hours = (self.curb_support_dtmf_after_hours or "").strip()[:10]
        self.curb_meter_shop_number = (self.curb_meter_shop_number or "").strip()[:32]
        self.curb_meter_shop_ext = (self.curb_meter_shop_ext or "").strip()[:10]
        self.tlc_phone = (self.tlc_phone or "").strip()[:32]
        self.dmv_phone = (self.dmv_phone or "").strip()[:32]
        self.office_hours_text = (self.office_hours_text or "").strip()[:255]
        self.towing_partners = normalize_towing_partners(self.towing_partners)
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "AfterHoursSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_retell_api_key(self, raw_key: str) -> None:
        cleaned = (raw_key or "").strip()
        if not cleaned:
            return
        self.encrypted_retell_api_key = encrypt_secret(cleaned)

    def clear_retell_api_key(self) -> None:
        self.encrypted_retell_api_key = ""

    def get_retell_api_key(self) -> str:
        """Return decrypted DB key if stored, otherwise fall back to RETELL_API_KEY env var."""
        if (self.encrypted_retell_api_key or "").strip():
            return decrypt_secret(self.encrypted_retell_api_key)
        env_key = getattr(settings, "RETELL_API_KEY", "") or os.getenv("RETELL_API_KEY", "")
        return str(env_key).strip()

    @property
    def has_db_retell_api_key(self) -> bool:
        return bool((self.encrypted_retell_api_key or "").strip())

    @property
    def has_env_retell_api_key(self) -> bool:
        env_key = getattr(settings, "RETELL_API_KEY", "") or os.getenv("RETELL_API_KEY", "")
        return bool(str(env_key).strip())

    @property
    def is_configured(self) -> bool:
        return bool(self.has_db_retell_api_key or self.has_env_retell_api_key)

    def get_active_towing_partners(self) -> list[dict]:
        return [
            p
            for p in normalize_towing_partners(self.towing_partners)
            if p.get("active", True) and p.get("phones")
        ]

    def get_routine_email_list(self) -> list[str]:
        return parse_email_recipients(self.routine_email_recipients)

    def get_emergency_email_list(self) -> list[str]:
        return parse_email_recipients(self.emergency_email_recipients)

    def get_emergency_sms_list(self) -> list[str]:
        return parse_sms_recipients(self.emergency_sms_recipients)

    def get_effective_category_overrides(self) -> dict[str, str]:
        merged = dict(DEFAULT_CATEGORY_ALERT_TIERS)
        raw = self.category_alert_overrides
        if isinstance(raw, dict):
            valid_tiers = {AlertTier.NONE, AlertTier.ROUTINE, AlertTier.EMERGENCY}
            for key, val in raw.items():
                norm_key = str(key or "").strip().upper()
                norm_val = str(val or "").strip().upper()
                if norm_key in merged and norm_val in valid_tiers:
                    merged[norm_key] = norm_val
        return merged

    def resolve_alert_tier(self, category: str | None, *, is_law_enforcement: bool = False) -> str:
        """Resolve effective AlertTier (NONE/ROUTINE/EMERGENCY) using editable overrides."""
        overrides = self.get_effective_category_overrides()
        norm_cat = str(category or "").strip().upper()
        norm_cat = CATEGORY_ALIASES.get(norm_cat, norm_cat)

        if norm_cat == ALL_ELSE_LAW_ENFORCEMENT_KEY or (
            norm_cat == CallCategory.ALL_ELSE and is_law_enforcement
        ):
            return overrides.get(ALL_ELSE_LAW_ENFORCEMENT_KEY, AlertTier.EMERGENCY)

        if norm_cat in overrides:
            return overrides[norm_cat]
        return AlertTier.ROUTINE

    def __str__(self) -> str:
        state = "Enabled" if self.is_enabled else "Disabled"
        return f"After-Hours Settings ({state})"


class AfterHoursCallLog(models.Model):
    """Idempotent audit log & morning review queue for Retell AI after-hours calls."""

    class Status(models.TextChoices):
        NEW = "NEW", "New"
        REVIEWED = "REVIEWED", "Reviewed"
        RESOLVED = "RESOLVED", "Resolved"

    retell_call_id = models.CharField(max_length=120, unique=True, db_index=True)
    from_number = models.CharField(max_length=32, blank=True, default="", db_index=True)
    to_number = models.CharField(max_length=32, blank=True, default="")
    callback_phone = models.CharField(max_length=40, blank=True, default="")

    started_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)

    category = models.CharField(max_length=64, blank=True, default="", db_index=True)
    sub_category = models.CharField(max_length=120, blank=True, default="")
    alert_tier = models.CharField(
        max_length=16,
        choices=AlertTier.choices,
        default=AlertTier.NONE,
        db_index=True,
    )
    is_law_enforcement = models.BooleanField(default=False, db_index=True)

    matched_driver_id = models.CharField(max_length=40, null=True, blank=True)
    matched_medallion = models.CharField(
        max_length=30,
        null=True,
        blank=True,
        db_index=True,
    )
    caller_name = models.CharField(max_length=150, blank=True, default="")
    hack_license = models.CharField(max_length=40, blank=True, default="")
    medallion_reported = models.CharField(max_length=30, blank=True, default="")

    summary = models.TextField(blank=True, default="")
    transcript = models.TextField(blank=True, default="")
    recording_url = models.URLField(max_length=500, blank=True, default="")
    transferred_to = models.CharField(max_length=64, blank=True, default="")

    driver_sms_sent = models.BooleanField(default=False)
    alert_email_sent = models.BooleanField(default=False)
    alert_email_claimed_at = models.DateTimeField(null=True, blank=True)
    alert_email_error = models.CharField(max_length=350, blank=True, default="")
    alert_sms_sent = models.BooleanField(default=False)
    ended_event_received_at = models.DateTimeField(null=True, blank=True)
    analyzed_event_received_at = models.DateTimeField(null=True, blank=True)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_after_hours_calls",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.NEW,
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-started_at", "-created_at", "-id"]
        verbose_name = "After-Hours Call Log"
        verbose_name_plural = "After-Hours Call Logs"

    @property
    def category_display(self) -> str:
        if not self.category:
            return "Pending Analysis"
        return CATEGORY_LABELS.get(self.category, self.category.replace("_", " ").title())

    @property
    def effective_medallion(self) -> str:
        return (self.matched_medallion or self.medallion_reported or "").strip()

    @property
    def duration_display(self) -> str:
        if self.duration_seconds is None:
            return "-"
        mins, secs = divmod(int(self.duration_seconds), 60)
        if mins:
            return f"{mins}m {secs:02d}s"
        return f"{secs}s"

    def __str__(self) -> str:
        return f"{self.retell_call_id} ({self.category or 'UNCLASSIFIED'} / {self.alert_tier})"
