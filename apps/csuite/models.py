import re
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import models

WAV_KEYWORDS = ("SIENNA", "TRANSIT", "NV200")


def detect_wav_vehicle(make: str = "", model: str = "") -> bool:
    combined = f"{make or ''} {model or ''}".upper()
    return any(kw in combined for kw in WAV_KEYWORDS)


class PartnerGroup(models.TextChoices):
    MESSADOS = "MESSADOS", "Messados"
    GEORGITON = "GEORGITON", "Georgiton"
    SHARED_50_50 = "SHARED_50_50", "50/50 Shared"
    PUBLIC = "PUBLIC", "Public / 3rd Party"
    OTHER = "OTHER", "Other"
    UNASSIGNED = "UNASSIGNED", "Unassigned"


def normalize_beneficial_owner_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def infer_partner_group(label: str) -> str:
    """Default partner group inference for common Beneficial Owner / Owner labels."""
    norm = normalize_beneficial_owner_key(label)
    if not norm:
        return PartnerGroup.UNASSIGNED
    has_m = "messados" in norm
    has_g = "georgiton" in norm
    if has_m and has_g:
        return PartnerGroup.SHARED_50_50
    if has_m:
        return PartnerGroup.MESSADOS
    if has_g:
        return PartnerGroup.GEORGITON
    if norm == "public" or "public" in norm:
        return PartnerGroup.PUBLIC
    if norm in ("50/50", "50/50 shared", "shared", "joint", "equal"):
        return PartnerGroup.SHARED_50_50
    return PartnerGroup.UNASSIGNED


class CsuiteSettings(models.Model):
    """Singleton (pk=1) storing C-Suite Financials growth, valuation, and trailing assumptions."""

    # Growth & Capex Assumptions
    target_growth_rate_pct = models.DecimalField(
        max_digits=6, decimal_places=3, default=Decimal("10.000")
    )
    retirement_years = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("8.00")
    )
    hybrid_cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("64000.00")
    )
    wav_cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("64000.00")
    )
    wav_weight_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("35.00")
    )
    future_cars_down_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("31.00")
    )
    car_loan_ltv_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("70.00")
    )
    car_loan_interest_rate_pct = models.DecimalField(
        max_digits=6, decimal_places=3, default=Decimal("8.750")
    )
    car_loan_term_months = models.PositiveSmallIntegerField(default=36)

    # Executive & Valuation Assumptions
    base_lease_rate_monthly = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("600.00")
    )
    medallion_market_value = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("105000.00")
    )
    goal_margin_low_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("20.00")
    )
    goal_margin_high_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("30.00")
    )

    # TIF, Insurance & Weekly Trailing Baselines (Phase 1 editable; Phase 2 connects weekly inputs live)
    link_live_tif_forecast = models.BooleanField(default=False)
    link_live_liability_insurance = models.BooleanField(default=False)
    link_live_workers_comp = models.BooleanField(default=False)
    use_live_weekly_baselines = models.BooleanField(default=True)
    average_lease_weekly = models.DecimalField(
        max_digits=14, decimal_places=8, default=Decimal("964.03067020")
    )
    inventory_rate = models.DecimalField(
        max_digits=12, decimal_places=10, default=Decimal("0.0098332034")
    )
    cc_per_med_6wk_avg = models.DecimalField(
        max_digits=14, decimal_places=8, default=Decimal("2765.06386500")
    )
    cc_processing_rate = models.DecimalField(
        max_digits=12, decimal_places=10, default=Decimal("-0.0339898276")
    )
    medallions_1_year_ago = models.PositiveIntegerField(default=550)

    last_workbook_import_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_csuite_settings",
    )

    class Meta:
        verbose_name = "C-Suite Financials Settings"
        verbose_name_plural = "C-Suite Financials Settings"

    @classmethod
    def get_solo(cls) -> "CsuiteSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self) -> str:
        return "C-Suite Financials Settings"


class MedallionLoan(models.Model):
    """Medallion debt obligation (sourced from Medallion_Loans)."""

    medallion_no = models.CharField(max_length=20, db_index=True)
    company = models.CharField(max_length=150, blank=True, default="")
    lender = models.CharField(max_length=80, db_index=True)
    loan_number = models.CharField(max_length=80, blank=True, default="")
    lien_placed = models.CharField(max_length=20, blank=True, default="")
    initial_note = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    note_b = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    term_length = models.PositiveSmallIntegerField(default=0)
    origination_date = models.DateField(null=True, blank=True)
    maturity_date = models.DateField(null=True, blank=True)
    monthly_payment = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    fee_collected = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    note_a_interest_rate = models.DecimalField(
        max_digits=7, decimal_places=5, default=Decimal("0.00000")
    )
    note_b_interest_rate = models.DecimalField(
        max_digits=7, decimal_places=5, default=Decimal("0.00000")
    )
    note_b_balloon = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    accrued_interest = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    principal_transfer = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    manual_balance_override = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_medallion_loans",
    )

    class Meta:
        ordering = ["medallion_no", "lender", "id"]

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.lender = (self.lender or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no} - {self.lender}"


class VehicleLoan(models.Model):
    """Vehicle loan obligation (sourced from Vehicle Loans)."""

    vin = models.CharField(max_length=40, unique=True)
    medallion_override = models.CharField(max_length=20, blank=True, default="")
    vehicle_year = models.PositiveSmallIntegerField(null=True, blank=True)
    make = models.CharField(max_length=60, blank=True, default="")
    model = models.CharField(max_length=80, blank=True, default="")
    is_wav = models.BooleanField(default=False)
    holding_corp = models.CharField(max_length=150, blank=True, default="")
    purchase_price = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    fee_collected = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    loan_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    down_payment = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    lender = models.CharField(max_length=80, db_index=True)
    loan_number = models.CharField(max_length=80, blank=True, default="")
    term_length = models.PositiveSmallIntegerField(default=36)
    origination_date = models.DateField(null=True, blank=True)
    maturity_date = models.DateField(null=True, blank=True)
    interest_rate = models.DecimalField(
        max_digits=7, decimal_places=5, default=Decimal("0.00000")
    )
    manual_payment_override = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    manual_balance_override = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_vehicle_loans",
    )

    class Meta:
        ordering = ["lender", "vin"]

    def save(self, *args, **kwargs):
        self.vin = (self.vin or "").strip().upper()
        self.medallion_override = (self.medallion_override or "").strip().upper()
        self.lender = (self.lender or "").strip()
        if not self.is_wav and detect_wav_vehicle(self.make, self.model):
            self.is_wav = True
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.vin} ({self.lender})"


class SbaLoan(models.Model):
    """SBA loan obligation (sourced from SBA Loans)."""

    company = models.CharField(max_length=120, default="SBA")
    lender = models.CharField(max_length=80, default="SBA")
    loan_number = models.CharField(max_length=80, unique=True)
    note_a = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    term_length = models.PositiveSmallIntegerField(default=300)
    origination_date = models.DateField(null=True, blank=True)
    maturity_date = models.DateField(null=True, blank=True)
    monthly_payment = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    interest_rate = models.DecimalField(
        max_digits=7, decimal_places=5, default=Decimal("0.03000")
    )
    balloon = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    manual_balance_override = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_sba_loans",
    )

    class Meta:
        ordering = ["loan_number"]

    def __str__(self) -> str:
        return f"{self.company} ({self.loan_number})"


class MedallionDistribution(models.Model):
    """Monthly owner distribution per medallion (sourced from Distributions)."""

    medallion_no = models.CharField(max_length=20, unique=True)
    corporation = models.CharField(max_length=150, blank=True, default="")
    monthly_distribution = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    lender_override = models.CharField(max_length=80, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    needs_setup = models.BooleanField(default=False, db_index=True)
    exclude_from_excess = models.BooleanField(default=False, db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_medallion_distributions",
    )

    class Meta:
        ordering = ["medallion_no"]

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.lender_override = (self.lender_override or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no}: ${self.monthly_distribution}/mo"


class MedallionOwnership(models.Model):
    """Medallion cap table ownership split (sourced from Ownership)."""

    medallion_no = models.CharField(max_length=20, db_index=True)
    corporation = models.CharField(max_length=150, blank=True, default="")
    owner = models.CharField(max_length=100, db_index=True)
    shares = models.DecimalField(
        max_digits=7, decimal_places=4, default=Decimal("1.0000")
    )
    beneficial_owner = models.CharField(max_length=100, blank=True, default="")
    note = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_medallion_ownerships",
    )

    class Meta:
        ordering = ["medallion_no", "owner"]
        constraints = [
            models.UniqueConstraint(
                fields=["medallion_no", "owner"],
                name="uniq_csuite_ownership_medallion_owner",
            ),
        ]

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.owner = (self.owner or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.medallion_no} - {self.owner} ({self.shares})"


class BeneficialOwnerGroup(models.Model):
    """Explicit Partner Group mapping for a Beneficial Owner (or fallback Cap-Table Owner) label."""

    normalized_name = models.CharField(max_length=120, unique=True)
    display_name = models.CharField(max_length=120)
    partner_group = models.CharField(
        max_length=20,
        choices=PartnerGroup.choices,
        default=PartnerGroup.UNASSIGNED,
        db_index=True,
    )
    notes = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_beneficial_owner_groups",
    )

    class Meta:
        ordering = ["display_name"]
        verbose_name = "Beneficial Owner Partner Group"
        verbose_name_plural = "Beneficial Owner Partner Groups"

    def save(self, *args, **kwargs):
        self.display_name = re.sub(r"\s+", " ", (self.display_name or "").strip())
        self.normalized_name = normalize_beneficial_owner_key(
            self.normalized_name or self.display_name
        )
        if not self.display_name:
            self.display_name = self.normalized_name
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.display_name} -> {self.get_partner_group_display()}"


class RecurringLineItem(models.Model):
    """Recurring run-rate P&L line item (sourced from Recurring_Expenses)."""

    class CalcMode(models.TextChoices):
        FIXED_MONTHLY = "FIXED_MONTHLY", "Fixed Monthly"
        FIXED_ANNUAL = "FIXED_ANNUAL", "Fixed Annual"
        FIXED_WEEKLY = "FIXED_WEEKLY", "Fixed Weekly"
        PER_CURRENT_CAR = "PER_CURRENT_CAR", "Per Current Car"
        PER_RUNNING_CAR = "PER_RUNNING_CAR", "Per Running Car"
        PCT_OF_ACCOUNT = "PCT_OF_ACCOUNT", "% of Reference Account"
        LINKED_LEASE_INCOME = "LINKED_LEASE_INCOME", "Live: Lease Income"
        LINKED_INVENTORY_LOSS = "LINKED_INVENTORY_LOSS", "Live: Inventory Loss"
        LINKED_TIF = "LINKED_TIF", "Live: TIF Forecast"
        LINKED_MEDALLION_LOAN_LENDER = (
            "LINKED_MEDALLION_LOAN_LENDER",
            "Live: Medallion Loans (Lender)",
        )
        LINKED_VEHICLE_LOANS = "LINKED_VEHICLE_LOANS", "Live: Vehicle Loans"
        LINKED_SBA_LOAN = "LINKED_SBA_LOAN", "Live: SBA Loan"
        LINKED_EXCESS_LEASE = "LINKED_EXCESS_LEASE", "Live: Excess Lease"
        LINKED_BASE_LEASE = "LINKED_BASE_LEASE", "Live: Base Lease / 3rd Party"
        LINKED_CC_PROCESSING = "LINKED_CC_PROCESSING", "Live: CC Processing"
        LINKED_FUTURE_CARS = "LINKED_FUTURE_CARS", "Live: Future Cars Capex"
        LINKED_LIABILITY_INSURANCE = (
            "LINKED_LIABILITY_INSURANCE",
            "Live: Fleet Liability Insurance (Drivers)",
        )
        LINKED_WORKERS_COMP = (
            "LINKED_WORKERS_COMP",
            "Live: Fleet Workers' Comp (Drivers)",
        )

    CATEGORY_CHOICES = [
        ("Medallion Income", "Medallion Income"),
        ("Medallion Expense", "Medallion Expense"),
        ("Overhead", "Overhead"),
        ("Operating Debt Service", "Operating Debt Service"),
        ("Owner Medallion Loans", "Owner Medallion Loans"),
        ("Loans", "Loans"),
        ("Curb", "Curb"),
        ("Inventory", "Inventory"),
        ("Self Insurance Claims", "Self Insurance Claims"),
        ("Excess Medallion Lease over Base", "Excess Medallion Lease over Base"),
        ("Executive Distributions", "Executive Distributions"),
        ("Add Backs", "Add Backs"),
    ]

    sort_order = models.PositiveIntegerField(default=100, db_index=True)
    account = models.CharField(max_length=120, unique=True)
    description = models.CharField(max_length=150, blank=True, default="")
    category = models.CharField(max_length=60, db_index=True)
    occurrence = models.CharField(max_length=40, default="Monthly")
    calc_mode = models.CharField(
        max_length=32,
        choices=CalcMode.choices,
        default=CalcMode.FIXED_MONTHLY,
    )
    per_car_amount = models.DecimalField(
        max_digits=12, decimal_places=4, default=Decimal("0.0000")
    )
    monthly_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    annual_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    weekly_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    linked_lender = models.CharField(max_length=80, blank=True, default="")
    reference_account = models.CharField(max_length=120, blank=True, default="")
    percent_factor = models.DecimalField(
        max_digits=8, decimal_places=5, default=Decimal("0.00000")
    )
    is_active = models.BooleanField(default=True, db_index=True)
    partner_group = models.CharField(
        max_length=20,
        choices=PartnerGroup.choices,
        default=PartnerGroup.UNASSIGNED,
        db_index=True,
    )
    beneficial_owner = models.CharField(max_length=100, blank=True, default="")
    note = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_recurring_lines",
    )

    class Meta:
        ordering = ["sort_order", "account"]

    def __str__(self) -> str:
        return f"{self.account} ({self.category})"


class CurbSettlementDay(models.Model):
    """Daily Curb credit card settlement ledger (Credit Cards Incoming)."""

    class Source(models.TextChoices):
        CURB_API = "CURB_API", "Curb API"
        WORKBOOK = "WORKBOOK", "Workbook"
        MANUAL = "MANUAL", "Manual"

    payment_id = models.CharField(max_length=80, unique=True)
    receipt_date = models.DateField(db_index=True)
    payment_timestamp = models.DateTimeField(null=True, blank=True)
    sub_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    processing_fees = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    deductions = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    raw_api_deductions = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    service_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    disbursement_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    chargebacks = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    processing_rate = models.DecimalField(max_digits=8, decimal_places=6, default=Decimal("0.000000"))
    status = models.CharField(max_length=30, default="Paid")
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.CURB_API)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-receipt_date", "-id"]

    @property
    def service_and_disbursement_fee(self) -> Decimal:
        return (Decimal(self.service_fee or 0) + Decimal(self.disbursement_fee or 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def __str__(self) -> str:
        return f"{self.receipt_date} ({self.payment_id}): ${self.total}"


class CurbChargeback(models.Model):
    """Item-level manual payment / chargeback detail from Curb Get_Manual_Payments."""

    manual_payment_id = models.CharField(max_length=60, unique=True)
    category = models.CharField(max_length=60, blank=True, default="")
    status_name = models.CharField(max_length=40, blank=True, default="")
    chargeback_date = models.DateField(db_index=True)
    original_trans_date = models.DateField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="")
    trip_number = models.CharField(max_length=40, blank=True, default="")
    case_number = models.CharField(max_length=60, blank=True, default="")
    note = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        ordering = ["-chargeback_date", "-id"]

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.chargeback_date} {self.medallion_no} ({self.amount})"


class WeeklyFinancialHistory(models.Model):
    """Archived historical & locked Weekly P&L snapshot rows."""

    class Source(models.TextChoices):
        WORKBOOK = "WORKBOOK", "Archived Workbook"
        SNAPSHOT = "SNAPSHOT", "Locked Snapshot"

    week_start = models.DateField(unique=True)
    week_end = models.DateField(unique=True, db_index=True)
    week_number = models.PositiveSmallIntegerField()
    curb_net = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    total_curb = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    other_income = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    reimbursements = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    ez_pass = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    tickets = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    medallion_expenses = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    overhead = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    loans = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    operating_loans = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    medallion_loans = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    medallion_loan_over_base_weekly = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    self_insurance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    insider_lease_payments = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    exec_distributions = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # Legacy read-only add-back field retained strictly for pre-Add-Backs locked/archived weeks.
    exec_payroll_weekly = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # Frozen weekly sum of Run-Rate P&L "Add Backs" lines (stored as negative cash outflow).
    add_backs_weekly = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    cash_flow = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    meds_paid_out = models.PositiveIntegerField(default=0)
    actual_lease_charged = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal("0.0000"))
    cc_rate = models.DecimalField(max_digits=8, decimal_places=6, default=Decimal("0.000000"))
    current_medallions = models.PositiveIntegerField(default=0)
    avg_total_fares = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    govt_fees_per_med = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.WORKBOOK,
        db_index=True,
    )
    is_locked = models.BooleanField(default=True, db_index=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="locked_csuite_weeks",
    )
    report_snapshot_json = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-week_end"]

    def __str__(self) -> str:
        return f"Week {self.week_number} ({self.week_start} - {self.week_end})"


class WeeklyMedallionPnlSnapshot(models.Model):
    """Frozen Per-Medallion Weekly P&L snapshot tied 1-to-1 to a locked WeeklyFinancialHistory."""

    weekly_history = models.OneToOneField(
        WeeklyFinancialHistory,
        on_delete=models.CASCADE,
        related_name="medallion_pnl_snapshot",
    )
    week_end = models.DateField(unique=True, db_index=True)
    cc_rate = models.DecimalField(
        max_digits=12, decimal_places=10, default=Decimal("0.0000000000")
    )
    medallion_count = models.PositiveIntegerField(default=0)
    rows_json = models.JSONField(default=list, blank=True)
    locked_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-week_end"]

    def __str__(self) -> str:
        return f"Medallion P&L Snapshot {self.week_end} ({self.medallion_count} medallions)"


class CsuiteReportEmailConfig(models.Model):
    """Singleton (pk=1) config for automated & on-demand C-Suite executive report emails."""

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
        max_length=120, default="QML Executive Financials", blank=True
    )
    recipients = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline separated executive email addresses",
    )
    include_weekly_report = models.BooleanField(default=True)
    include_driver_health = models.BooleanField(default=True)
    send_day_of_week = models.PositiveSmallIntegerField(
        choices=DAY_OF_WEEK_CHOICES, default=1
    )
    send_hour_est = models.PositiveSmallIntegerField(default=8)
    require_locked_week = models.BooleanField(default=True)
    subject_template = models.CharField(
        max_length=200,
        default="QML Weekly Executive & Driver Health Report — Week {week_number} ({week_range})",
        blank=True,
    )
    custom_intro = models.TextField(blank=True, default="")
    last_sent_week_end = models.DateField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_csuite_email_configs",
    )

    class Meta:
        verbose_name = "C-Suite Report Email Config"
        verbose_name_plural = "C-Suite Report Email Config"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "CsuiteReportEmailConfig":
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

    def __str__(self) -> str:
        return f"C-Suite Report Email Config ({self.sender_email})"


class CsuiteReportEmailLog(models.Model):
    """Append-only delivery log for C-Suite Weekly Executive & Driver Health emails."""

    class TriggerType(models.TextChoices):
        AUTO = "AUTO", "Scheduled Auto"
        MANUAL = "MANUAL", "Manual Send"

    class Status(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"
        DRY_RUN = "DRY_RUN", "Dry Run"

    week_end = models.DateField(null=True, blank=True, db_index=True)
    week_number = models.PositiveSmallIntegerField(default=0)
    trigger_type = models.CharField(
        max_length=16, choices=TriggerType.choices, default=TriggerType.MANUAL
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    sender_email = models.CharField(max_length=255, blank=True, default="")
    recipients = models.TextField(blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    included_reports = models.CharField(max_length=120, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="triggered_csuite_emails",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Week {self.week_number} ({self.week_end}) [{self.status}]"
