from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.time_utils import eastern_today

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")


def normalize_derived_policy(policy_number: str | None) -> str:
    """Normalize carrier liability policy number to 10-char derived key (workbook LEFT(I2, 10))."""
    cleaned = (policy_number or "").strip().upper()
    return cleaned[:10]


def normalize_lease_type(raw: str | None) -> str:
    """Normalize lease type tokens to canonical DOV / WKLY / MANAGER / MOD or uppercase string."""
    val = (raw or "").strip().upper()
    if not val:
        return ""
    if "MOD" in val:
        return "MOD"
    if "MANAGER" in val or val == "MGR":
        return "MANAGER"
    if "DOV" in val:
        return "DOV"
    if "WKLY" in val or "WEEKLY" in val:
        return "WKLY"
    return val[:30]


class InsuranceSettings(models.Model):
    """Singleton (pk=1) storing editable Liability base rates, commission %, and upload timestamps."""

    base_rate_mod = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("5551.00")
    )
    base_rate_dov = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("9671.00")
    )
    base_rate_manager = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("9671.00")
    )
    base_rate_wkly = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("11102.00")
    )
    base_rate_default = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("12325.00")
    )
    broker_commission_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("9.00")
    )

    last_liability_upload_at = models.DateTimeField(null=True, blank=True)
    last_wc_upload_at = models.DateTimeField(null=True, blank=True)
    last_wc_due_upload_at = models.DateTimeField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_insurance_settings",
    )

    class Meta:
        verbose_name = "Insurance Settings"
        verbose_name_plural = "Insurance Settings"

    @classmethod
    def get_solo(cls) -> "InsuranceSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def net_factor(self) -> Decimal:
        """Commission-removed multiplier: 1 - (broker_commission_pct / 100), default 0.91."""
        return Decimal("1") - (Decimal(self.broker_commission_pct) / HUNDRED)

    def get_regular_rate_for_lease_type(self, lease_type: str | None) -> Decimal:
        lt = normalize_lease_type(lease_type)
        if lt == "MOD":
            return Decimal(self.base_rate_mod)
        if lt == "DOV":
            return Decimal(self.base_rate_dov)
        if lt == "MANAGER":
            return Decimal(self.base_rate_manager)
        if lt == "WKLY":
            return Decimal(self.base_rate_wkly)
        return Decimal(self.base_rate_default)

    def __str__(self) -> str:
        return "Insurance Settings"


class LiabilityPolicy(models.Model):
    """Commercial Auto Liability policy record (sourced from Hereford Liability statement / Insurance Policies)."""

    derived_policy = models.CharField(max_length=20, unique=True)
    policy_number = models.CharField(max_length=40, db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    insured_name = models.CharField(max_length=150, blank=True, default="")
    lease_type = models.CharField(max_length=30, blank=True, default="", db_index=True)
    effective_date = models.DateField(null=True, blank=True)
    annual_premium = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    regular_rate_override = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    statement_as_of = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_liability_policies",
    )

    class Meta:
        ordering = ["medallion_no", "derived_policy"]
        verbose_name = "Liability Policy"
        verbose_name_plural = "Liability Policies"

    def save(self, *args, **kwargs):
        self.policy_number = (self.policy_number or "").strip().upper()
        if not self.derived_policy and self.policy_number:
            self.derived_policy = normalize_derived_policy(self.policy_number)
        else:
            self.derived_policy = normalize_derived_policy(self.derived_policy)
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.lease_type = normalize_lease_type(self.lease_type)
        super().save(*args, **kwargs)

    def resolve_regular_rate(self, cfg: InsuranceSettings | None = None, lease_type_override: str | None = None) -> Decimal:
        if self.regular_rate_override is not None:
            return Decimal(self.regular_rate_override)
        settings_obj = cfg or InsuranceSettings.get_solo()
        effective_lt = lease_type_override if lease_type_override is not None else self.lease_type
        return settings_obj.get_regular_rate_for_lease_type(effective_lt)

    def __str__(self) -> str:
        med = f" ({self.medallion_no})" if self.medallion_no else ""
        return f"{self.derived_policy}{med} - ${self.annual_premium}"


class WorkersCompPolicy(models.Model):
    """Workers' Compensation policy record (sourced from WC WORKSHEET / Hereford WC statement)."""

    policy_number = models.CharField(max_length=40, unique=True)
    insured_name = models.CharField(max_length=150, blank=True, default="")
    pay_plan = models.CharField(max_length=30, blank=True, default="")
    annual_premium = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    medallion_count_override = models.PositiveIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_wc_policies",
    )

    class Meta:
        ordering = ["policy_number"]
        verbose_name = "Workers' Comp Policy"
        verbose_name_plural = "Workers' Comp Policies"

    def save(self, *args, **kwargs):
        self.policy_number = (self.policy_number or "").strip().upper()
        self.pay_plan = (self.pay_plan or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.policy_number} - {self.insured_name or 'WC Policy'}"


class MedallionInsuranceLink(models.Model):
    """
    Per-medallion bridge holding Bekman's insurance policy references, lease type, and driver lease notes,
    with workbook preload fallback when pos_mirror columns are blank or not yet populated.
    """

    class Source(models.TextChoices):
        WORKBOOK = "WORKBOOK", "Workbook"
        BEKMANS = "BEKMANS", "Bekman's"

    medallion_no = models.CharField(max_length=20, unique=True)
    liability_policy_no = models.CharField(max_length=40, blank=True, default="", db_index=True)
    liability_effective_date = models.DateField(null=True, blank=True)
    wc_policy_no = models.CharField(max_length=40, blank=True, default="", db_index=True)
    lease_type = models.CharField(max_length=30, blank=True, default="")
    bekmans_lease_note = models.TextField(blank=True, default="")
    bekmans_primary_driver_name = models.CharField(max_length=150, blank=True, default="")
    bekmans_primary_hack = models.CharField(max_length=40, blank=True, default="")
    source = models.CharField(
        max_length=20, choices=Source.choices, default=Source.WORKBOOK
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["medallion_no"]
        verbose_name = "Medallion Insurance Link"
        verbose_name_plural = "Medallion Insurance Links"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        if self.liability_policy_no:
            self.liability_policy_no = normalize_derived_policy(self.liability_policy_no)
        self.wc_policy_no = (self.wc_policy_no or "").strip().upper()
        self.lease_type = normalize_lease_type(self.lease_type)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no} (Liab: {self.liability_policy_no or '-'} / WC: {self.wc_policy_no or '-'})"


class WorkersCompDueItem(models.Model):
    """Installment due & pending cancellation tracker (sourced from Hereford WC Due statement)."""

    policy_number = models.CharField(max_length=40, db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    broker = models.CharField(max_length=40, blank=True, default="")
    managing_co = models.CharField(max_length=40, blank=True, default="")
    insured_name = models.CharField(max_length=150, blank=True, default="")
    eff_date = models.DateField(null=True, blank=True)
    pay_plan = models.CharField(max_length=30, blank=True, default="")
    pol_annual = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    paid_amt = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    asof_due_amt = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    pol_total_due = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    can_date = models.DateField(null=True, blank=True)
    can_reason = models.CharField(max_length=120, blank=True, default="")
    can_pend = models.CharField(max_length=60, blank=True, default="")
    last_inst_due_dt = models.DateField(null=True, blank=True)
    next_inst_due_dt = models.DateField(null=True, blank=True)
    asof_date = models.DateField(null=True, blank=True)
    is_resolved = models.BooleanField(default=False, db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_wc_due_items",
    )

    class Meta:
        ordering = ["is_resolved", "can_date", "next_inst_due_dt", "policy_number"]
        verbose_name = "Workers' Comp Due Item"
        verbose_name_plural = "Workers' Comp Due Items"

    def save(self, *args, **kwargs):
        self.policy_number = (self.policy_number or "").strip().upper()
        self.medallion_no = (self.medallion_no or "").strip().upper()
        super().save(*args, **kwargs)

    @property
    def computed_due_date(self):
        """
        Match exact workbook formula:
          - eff_date - 1 day if eff_date > today
          - else eff_date + int((paid_amt / pol_annual) * -365) - 15 days
        """
        if self.eff_date is None:
            return self.next_inst_due_dt or self.can_date
        today = eastern_today()
        if self.eff_date > today:
            return self.eff_date - timedelta(days=1)
        if not self.pol_annual or self.pol_annual == ZERO:
            return self.eff_date - timedelta(days=15)
        days_offset = int((Decimal(self.paid_amt) / Decimal(self.pol_annual)) * Decimal("-365"))
        return self.eff_date + timedelta(days=days_offset - 15)

    def __str__(self) -> str:
        return f"{self.policy_number} (Due: ${self.asof_due_amt})"


class MedallionSurcharge(models.Model):
    """Medallion-first structured driver/medallion surcharge ledger (supports stacked surcharges)."""

    REASON_CHOICES = (
        ("INEXPERIENCED", "Inexperienced Driver"),
        ("AT_FAULT_ACCIDENT", "At-Fault Accident"),
        ("PKD", "PKD"),
        ("BKD", "BKD"),
        ("NO_DDC", "No DDC"),
        ("EXCESSIVE_POINTS", "Excessive Points"),
        ("PROBATION", "Probation"),
        ("MULTI_DRIVER", "2+ Drivers"),
        ("MANAGER", "Manager Surcharge"),
        ("NO_WC", "No Workers' Comp"),
        ("OTHER", "Other"),
    )
    REASON_LABELS = dict(REASON_CHOICES)
    VALID_REASON_CODES = frozenset(REASON_LABELS.keys())

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        ENDED = "ENDED", "Ended"

    medallion_no = models.CharField(max_length=20, db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150, blank=True, default="")
    reason_codes = models.JSONField(default=list, blank=True)
    reason_detail = models.CharField(max_length=255, blank=True, default="")
    weekly_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    is_new_quote_pending = models.BooleanField(default=False, db_index=True)
    new_quote_annual = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    effective_date = models.DateField(null=True, blank=True)
    expiration_date = models.DateField(null=True, blank=True, db_index=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True
    )
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_reason = models.CharField(max_length=160, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_medallion_surcharges",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_medallion_surcharges",
    )

    class Meta:
        ordering = ["medallion_no", "status", "-created_at"]
        verbose_name = "Medallion Surcharge"
        verbose_name_plural = "Medallion Surcharges"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.driver_hack = (self.driver_hack or "").strip().upper()
        if isinstance(self.reason_codes, list):
            self.reason_codes = [
                str(c).strip().upper()
                for c in self.reason_codes
                if str(c).strip().upper() in self.VALID_REASON_CODES
            ]
        else:
            self.reason_codes = []
        super().save(*args, **kwargs)

    @property
    def reason_labels(self) -> list[str]:
        return [self.REASON_LABELS.get(code, code) for code in (self.reason_codes or [])]

    @property
    def annual_amount(self) -> Decimal:
        return (Decimal(self.weekly_amount) * Decimal("52")).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        who = self.driver_name or self.driver_hack or "Medallion-Level"
        return f"{self.medallion_no} - {who}: ${self.weekly_amount}/wk ({self.status})"
