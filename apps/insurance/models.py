from datetime import timedelta
from decimal import Decimal
import math
import re
import uuid

from django.conf import settings
from django.db import models

from apps.core.time_utils import EASTERN_TZ, eastern_today

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")

DEFAULT_BEKMANS_SURCHARGE_KEYWORDS = (
    "SURCHARGE, SURCAHRGE, SURCHAGE, EXTRA INS, INSURANCE SUR, "
    "2 OR 3 DRIV, 2+ DRIV, MULTI-DRIV, PROBATION, MANAGER, PKD, BKD"
)

DEFAULT_SURCHARGE_REASON_OPTIONS = (
    "Inexperienced Driver, At-Fault Accident, PKD, BKD, No DDC, "
    "Excessive Points, Probation, 2+ Drivers, Manager Surcharge, "
    "No Workers' Comp, Other"
)

DEFAULT_HEREFORD_TIER1_STATUSES: tuple[str, ...] = (
    "In Force",
    "In Force (Non-Renewed)",
    "In Force (Pending Cancellation)",
)
DEFAULT_HEREFORD_TIER2_STATUSES: tuple[str, ...] = (
    "Ready for Booking",
    "Underwriter approval required",
)
DEFAULT_HEREFORD_TIER3_STATUSES: tuple[str, ...] = (
    "LOCKED - RATING IN PROGRESS",
    "Rating - Suspended",
)
KNOWN_INACTIVE_HEREFORD_STATUSES: frozenset[str] = frozenset(
    {"expired", "cancelled", "canceled"}
)

DEFAULT_ATIC_TIER1_STATUSES: tuple[str, ...] = (
    "INFORCE",
    "UNDER NOTICE",
)
DEFAULT_ATIC_TIER2_STATUSES: tuple[str, ...] = ()
KNOWN_INACTIVE_ATIC_STATUSES: frozenset[str] = frozenset(
    {"terminated", "cancelled", "canceled", "expired"}
)

ATIC_POLICY_PREFIXES: tuple[str, ...] = ("MED", "FPT", "C", "B")


def default_hereford_tier1_statuses() -> list[str]:
    return list(DEFAULT_HEREFORD_TIER1_STATUSES)


def default_hereford_tier2_statuses() -> list[str]:
    return list(DEFAULT_HEREFORD_TIER2_STATUSES)


def default_hereford_tier3_statuses() -> list[str]:
    return list(DEFAULT_HEREFORD_TIER3_STATUSES)


def default_atic_tier1_statuses() -> list[str]:
    return list(DEFAULT_ATIC_TIER1_STATUSES)


def default_atic_tier2_statuses() -> list[str]:
    return list(DEFAULT_ATIC_TIER2_STATUSES)


def normalize_liability_status(status: str | None) -> str:
    """
    Normalize a carrier liability policy status string for case-insensitive matching.
    Collapses whitespace, hyphens, and underscores to single spaces so variants like
    'In-Force' vs 'In Force', 'Rating-Suspended' vs 'Rating - Suspended', and
    'UNDER_NOTICE' vs 'UNDER NOTICE' match identically.
    """
    raw = (status or "").strip().lower()
    if not raw:
        return ""
    return re.sub(r"[\s_-]+", " ", raw).strip()


normalize_hereford_status = normalize_liability_status


def clean_status_list(raw_values) -> list[str]:
    """Normalize a list/iterable/string of carrier status names, preserving order and deduping."""
    if raw_values is None:
        return []
    if isinstance(raw_values, str):
        items = re.split(r"[\r\n]+", raw_values)
    elif isinstance(raw_values, (list, tuple, set)):
        items = list(raw_values)
    else:
        items = [str(raw_values)]
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in items:
        text = re.sub(r"\s+", " ", str(entry or "").strip())
        norm = normalize_liability_status(text)
        if text and norm not in seen:
            seen.add(norm)
            cleaned.append(text[:50])
    return cleaned


clean_hereford_status_list = clean_status_list


_DEFAULT_HEREFORD_NORM_STATUSES: frozenset[str] = frozenset(
    normalize_liability_status(s)
    for s in (
        *DEFAULT_HEREFORD_TIER1_STATUSES,
        *DEFAULT_HEREFORD_TIER2_STATUSES,
        *DEFAULT_HEREFORD_TIER3_STATUSES,
    )
)
_ATIC_ONLY_NORM_STATUSES: frozenset[str] = frozenset({"inforce", "under notice", "terminated"})


def infer_liability_carrier(
    policy_number: str | None,
    *,
    status: str | None = "",
    pos_ins_company: str | None = "",
) -> str:
    """
    Infer LiabilityPolicy carrier code ('HEREFORD', 'ATIC', or 'OTHER') from policy prefix,
    status vocabulary, or Bekman's ins_company fallback.
    """
    pno = (policy_number or "").strip().upper()
    norm_status = normalize_liability_status(status)
    if pno.startswith("PCA") or norm_status in _DEFAULT_HEREFORD_NORM_STATUSES:
        return "HEREFORD"
    if norm_status in _ATIC_ONLY_NORM_STATUSES:
        return "ATIC"
    if pno and pno.startswith(ATIC_POLICY_PREFIXES):
        return "ATIC"
    if "AMERICAN TRANSIT" in (pos_ins_company or "").strip().upper():
        return "ATIC"
    return "OTHER"


def get_liability_status_badge(status: str | None) -> dict | None:
    """
    Return compact pill metadata `{label, tone, raw}` for non-standard active liability statuses
    across Hereford and ATIC policies.
    Returns None for standard 'In Force' / 'INFORCE' or blank statuses.
    """
    raw = (status or "").strip()
    norm = normalize_liability_status(raw)
    if not norm or norm in ("in force", "inforce"):
        return None
    if norm == "under notice":
        return {"label": "Under Notice", "tone": "amber", "raw": raw}
    if norm == "in force (non renewed)":
        return {"label": "Non-Renewed", "tone": "amber", "raw": raw}
    if norm == "in force (pending cancellation)":
        return {"label": "Pending Cancellation", "tone": "rose", "raw": raw}
    if norm == "ready for booking":
        return {"label": "Ready for Booking", "tone": "sky", "raw": raw}
    if norm == "underwriter approval required":
        return {"label": "UW Approval", "tone": "indigo", "raw": raw}
    if norm == "locked rating in progress":
        return {"label": "Rating In Progress", "tone": "violet", "raw": raw}
    if norm == "rating suspended":
        return {"label": "Rating Suspended", "tone": "amber", "raw": raw}
    return {"label": raw[:32], "tone": "slate", "raw": raw}


get_hereford_status_badge = get_liability_status_badge


_CLAIM_NOTE_NEGATED_RE = re.compile(
    r"\b(?:no|non|not\s+a|without)\s*-?\s*claims?\b",
    re.IGNORECASE,
)
_CLAIM_NOTE_WORD_RE = re.compile(r"\bclaims?\b", re.IGNORECASE)


def note_indicates_claim(text: str | None) -> bool:
    """
    Return True when Bekman's ISUR_CL_NOTE (`secondary_note`) labels a claim against us.
    Ignores explicit negations like 'No Claim', 'No Claims', 'Non-claim', 'Not a claim',
    and partial substrings like 'Disclaimer'.
    """
    raw = (text or "").strip()
    if not raw:
        return False
    cleaned = _CLAIM_NOTE_NEGATED_RE.sub(" ", raw)
    return bool(_CLAIM_NOTE_WORD_RE.search(cleaned))


def normalize_medallion_excel(raw: str | None) -> str:
    """
    Normalize medallion numbers, repairing Excel scientific notation corruption
    such as '1.0E60' / '1E+60' / '1.00E+60' -> '1E60'.
    """
    text = (raw or "").strip().upper()
    if not text:
        return ""
    m = re.fullmatch(r"(\d+)(?:\.0+)?E\+?(\d+)", text)
    if m:
        return f"{m.group(1)}E{m.group(2)}"
    return text[:20]


def normalize_hack_license(raw: str | None) -> str:
    """Normalize driver hack license (strip trailing .0 from Excel floats, uppercase)."""
    text = (raw or "").strip().upper()
    if not text:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text[:40]


def normalize_derived_policy(policy_number: str | None) -> str:
    """Normalize carrier liability policy number to 10-char derived key (workbook LEFT(I2, 10))."""
    cleaned = (policy_number or "").strip().upper()
    return cleaned[:10]


def extract_hereford_base_policy(policy_number: str | None) -> str:
    """Extract Hereford base policy prefix before '-' (matches 10-char pos_mirror INSPOLICY)."""
    cleaned = (policy_number or "").strip().upper()
    if not cleaned:
        return ""
    if "-" in cleaned:
        return cleaned.split("-", 1)[0].strip()[:20]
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
    # Non-longevity base rates for medallions with < 2 years tenure as of policy effective date
    base_rate_mod_under_2yr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("5551.00")
    )
    base_rate_dov_under_2yr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("9671.00")
    )
    base_rate_manager_under_2yr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("9671.00")
    )
    base_rate_wkly_under_2yr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("11102.00")
    )
    base_rate_default_under_2yr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("12325.00")
    )
    broker_commission_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("9.00")
    )
    bekmans_surcharge_keywords = models.TextField(
        blank=True,
        default=DEFAULT_BEKMANS_SURCHARGE_KEYWORDS,
    )
    surcharge_reason_options = models.TextField(
        blank=True,
        default=DEFAULT_SURCHARGE_REASON_OPTIONS,
    )
    wc_excluded_managing_cos = models.CharField(
        max_length=200,
        blank=True,
        default="SEPTU",
    )
    wc_annual_payment_splits = models.PositiveSmallIntegerField(default=24)
    wc_batch_target_override = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    hereford_tier1_statuses = models.JSONField(
        default=default_hereford_tier1_statuses,
        blank=True,
    )
    hereford_tier2_statuses = models.JSONField(
        default=default_hereford_tier2_statuses,
        blank=True,
    )
    hereford_tier3_statuses = models.JSONField(
        default=default_hereford_tier3_statuses,
        blank=True,
    )
    atic_tier1_statuses = models.JSONField(
        default=default_atic_tier1_statuses,
        blank=True,
    )
    atic_tier2_statuses = models.JSONField(
        default=default_atic_tier2_statuses,
        blank=True,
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

    def get_regular_rate_for_lease_type(
        self,
        lease_type: str | None,
        *,
        has_longevity: bool = True,
    ) -> Decimal:
        lt = normalize_lease_type(lease_type)
        if has_longevity:
            if lt == "MOD":
                return Decimal(self.base_rate_mod)
            if lt == "DOV":
                return Decimal(self.base_rate_dov)
            if lt == "MANAGER":
                return Decimal(self.base_rate_manager)
            if lt == "WKLY":
                return Decimal(self.base_rate_wkly)
            return Decimal(self.base_rate_default)
        if lt == "MOD":
            return Decimal(self.base_rate_mod_under_2yr)
        if lt == "DOV":
            return Decimal(self.base_rate_dov_under_2yr)
        if lt == "MANAGER":
            return Decimal(self.base_rate_manager_under_2yr)
        if lt == "WKLY":
            return Decimal(self.base_rate_wkly_under_2yr)
        return Decimal(self.base_rate_default_under_2yr)

    def get_bekmans_surcharge_keywords(self) -> list[str]:
        raw = self.bekmans_surcharge_keywords or DEFAULT_BEKMANS_SURCHARGE_KEYWORDS
        seen: set[str] = set()
        terms: list[str] = []
        for token in re.split(r"[,;\n\r]+", raw):
            cleaned = re.sub(r"\s+", " ", (token or "").strip())
            key = cleaned.upper()
            if cleaned and key not in seen:
                seen.add(key)
                terms.append(cleaned)
        return terms

    def get_surcharge_reason_options(self) -> list[str]:
        raw = self.surcharge_reason_options or DEFAULT_SURCHARGE_REASON_OPTIONS
        seen: set[str] = set()
        options: list[str] = []
        for token in re.split(r"[,;\n\r]+", raw):
            cleaned = re.sub(r"\s+", " ", (token or "").strip())
            key = cleaned.upper()
            if cleaned and key not in seen:
                seen.add(key)
                options.append(cleaned)
        return options

    def get_wc_excluded_managing_cos(self) -> set[str]:
        raw = self.wc_excluded_managing_cos or ""
        return {
            token.strip().upper()
            for token in re.split(r"[,;\s]+", raw)
            if token and token.strip()
        }

    def get_hereford_tier_statuses(self, tier: int) -> list[str]:
        """
        Return configured status list for Hereford precedence tier 1, 2, or 3.
        Explicitly empty lists `[]` are honored (disabling that tier); only None falls back to defaults.
        """
        if tier == 1:
            raw = self.hereford_tier1_statuses
            default_vals = DEFAULT_HEREFORD_TIER1_STATUSES
        elif tier == 2:
            raw = self.hereford_tier2_statuses
            default_vals = DEFAULT_HEREFORD_TIER2_STATUSES
        elif tier == 3:
            raw = self.hereford_tier3_statuses
            default_vals = DEFAULT_HEREFORD_TIER3_STATUSES
        else:
            return []
        if raw is None:
            return list(default_vals)
        return clean_hereford_status_list(raw)

    def get_hereford_tier_rank_map(self) -> dict[str, int]:
        """
        Map normalized Hereford status strings to precedence rank:
          Tier 1 -> rank 3 (Confirmed Active)
          Tier 2 -> rank 2 (Fallback Active if no Tier 1 on same derived_policy/medallion)
          Tier 3 -> rank 1 (In-Progress / Pending Rating if no Tier 1/2)
        Higher tier wins if the same status is entered in multiple tiers.
        """
        rank_map: dict[str, int] = {}
        for tier_num, rank in ((3, 1), (2, 2), (1, 3)):
            for status_name in self.get_hereford_tier_statuses(tier_num):
                norm = normalize_hereford_status(status_name)
                if norm:
                    rank_map[norm] = rank
        return rank_map

    def get_hereford_status_tier_rank(self, status: str | None) -> int:
        norm = normalize_hereford_status(status)
        if not norm:
            return 0
        return self.get_hereford_tier_rank_map().get(norm, 0)

    def is_hereford_status_recognized(self, status: str | None) -> bool:
        norm = normalize_hereford_status(status)
        if not norm:
            return True
        if norm in KNOWN_INACTIVE_HEREFORD_STATUSES:
            return True
        return norm in self.get_hereford_tier_rank_map()

    def get_atic_tier_statuses(self, tier: int) -> list[str]:
        """
        Return configured status list for ATIC precedence tier 1 or 2.
        Explicitly empty lists `[]` are honored; only None falls back to defaults.
        """
        if tier == 1:
            raw = self.atic_tier1_statuses
            default_vals = DEFAULT_ATIC_TIER1_STATUSES
        elif tier == 2:
            raw = self.atic_tier2_statuses
            default_vals = DEFAULT_ATIC_TIER2_STATUSES
        else:
            return []
        if raw is None:
            return list(default_vals)
        return clean_status_list(raw)

    def get_atic_tier_rank_map(self) -> dict[str, int]:
        """
        Map normalized ATIC status strings to precedence rank:
          Tier 1 -> rank 2 (Confirmed Active, e.g. INFORCE, UNDER NOTICE)
          Tier 2 -> rank 1 (Fallback Active if no Tier 1 on same derived_policy/medallion)
        Higher tier wins if the same status is entered in both tiers.
        """
        rank_map: dict[str, int] = {}
        for tier_num, rank in ((2, 1), (1, 2)):
            for status_name in self.get_atic_tier_statuses(tier_num):
                norm = normalize_liability_status(status_name)
                if norm:
                    rank_map[norm] = rank
        return rank_map

    def get_atic_status_tier_rank(self, status: str | None) -> int:
        norm = normalize_liability_status(status)
        if not norm:
            return 0
        return self.get_atic_tier_rank_map().get(norm, 0)

    def is_atic_status_recognized(self, status: str | None) -> bool:
        norm = normalize_liability_status(status)
        if not norm:
            return True
        if norm in KNOWN_INACTIVE_ATIC_STATUSES:
            return True
        return norm in self.get_atic_tier_rank_map()

    def __str__(self) -> str:
        return "Insurance Settings"


class LiabilityPolicy(models.Model):
    """Commercial Auto Liability policy record (Hereford PolicyListReport, ATIC Policy_Data.xlsx, or Other)."""

    class Carrier(models.TextChoices):
        HEREFORD = "HEREFORD", "Hereford"
        ATIC = "ATIC", "American Transit (ATIC)"
        OTHER = "OTHER", "Other"

    carrier = models.CharField(
        max_length=20,
        choices=Carrier.choices,
        default=Carrier.OTHER,
        db_index=True,
    )
    derived_policy = models.CharField(max_length=20, db_index=True)
    policy_number = models.CharField(max_length=40, unique=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    classification = models.CharField(max_length=120, blank=True, default="", db_index=True)
    status = models.CharField(max_length=50, blank=True, default="", db_index=True)
    insured_type = models.CharField(max_length=120, blank=True, default="")
    insured_name = models.CharField(max_length=150, blank=True, default="")
    lease_type = models.CharField(max_length=30, blank=True, default="", db_index=True)
    effective_date = models.DateField(null=True, blank=True)
    expiration_date = models.DateField(null=True, blank=True)
    annual_premium = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None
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
        ordering = ["medallion_no", "derived_policy", "policy_number"]
        verbose_name = "Liability Policy"
        verbose_name_plural = "Liability Policies"

    @property
    def base_policy(self) -> str:
        return self.derived_policy

    @property
    def linked_medallion(self) -> str:
        return self.medallion_no

    def save(self, *args, **kwargs):
        self.policy_number = (self.policy_number or "").strip().upper()
        if not self.derived_policy and self.policy_number:
            self.derived_policy = normalize_derived_policy(self.policy_number)
        else:
            self.derived_policy = normalize_derived_policy(self.derived_policy)
        if not self.policy_number and self.derived_policy:
            self.policy_number = self.derived_policy
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.insured_name = (self.insured_name or "").strip()[:150]
        self.classification = (self.classification or "").strip()[:120]
        self.status = (self.status or "").strip()[:50]
        self.insured_type = (self.insured_type or "").strip()[:120]
        self.lease_type = normalize_lease_type(self.lease_type)
        # Strict carrier preservation: never overwrite explicit HEREFORD or ATIC;
        # only auto-infer HEREFORD when carrier is left at default OTHER (e.g. legacy ORM callers).
        if not self.carrier:
            self.carrier = self.Carrier.OTHER
        if self.carrier == self.Carrier.OTHER:
            norm_st = normalize_liability_status(self.status)
            if self.policy_number.startswith("PCA") or norm_st in _DEFAULT_HEREFORD_NORM_STATUSES:
                self.carrier = self.Carrier.HEREFORD
        super().save(*args, **kwargs)

    def resolve_regular_rate(
        self,
        cfg: InsuranceSettings | None = None,
        lease_type_override: str | None = None,
        *,
        has_longevity: bool = True,
    ) -> Decimal:
        if self.regular_rate_override is not None:
            return Decimal(self.regular_rate_override)
        settings_obj = cfg or InsuranceSettings.get_solo()
        effective_lt = lease_type_override if lease_type_override is not None else self.lease_type
        return settings_obj.get_regular_rate_for_lease_type(
            effective_lt,
            has_longevity=has_longevity,
        )

    def __str__(self) -> str:
        med = f" ({self.medallion_no})" if self.medallion_no else ""
        prem = f"${self.annual_premium}" if self.annual_premium is not None else "N/A"
        return f"{self.policy_number}{med} - {prem}"


class HerefordImportRun(models.Model):
    """Audit trail for automated/API Hereford Liability PolicyListReport imports."""

    imported_at = models.DateTimeField(auto_now_add=True, db_index=True)
    filename = models.CharField(max_length=255, blank=True, default="")
    rows_read = models.PositiveIntegerField(default=0)
    created = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    in_force_count = models.PositiveIntegerField(default=0)
    total_in_force_premium = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    matched_medallions_count = models.PositiveIntegerField(default=0)
    unmatched_in_force_count = models.PositiveIntegerField(default=0)
    unrecognized_statuses = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=32, default="API_BEARER")

    class Meta:
        ordering = ["-imported_at", "-id"]
        verbose_name = "Hereford Import Run"
        verbose_name_plural = "Hereford Import Runs"

    def __str__(self) -> str:
        return (
            f"Hereford Import ({self.filename or 'upload'}) - "
            f"{self.rows_read} rows, {self.in_force_count} in-force"
        )


class AticImportRun(models.Model):
    """Audit trail for automated/API and manual ATIC Policy_Data.xlsx imports."""

    imported_at = models.DateTimeField(auto_now_add=True, db_index=True)
    filename = models.CharField(max_length=255, blank=True, default="")
    rows_read = models.PositiveIntegerField(default=0)
    created = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    in_force_count = models.PositiveIntegerField(default=0)
    total_in_force_premium = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    matched_medallions_count = models.PositiveIntegerField(default=0)
    unmatched_in_force_count = models.PositiveIntegerField(default=0)
    unrecognized_statuses = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=32, default="API_BEARER")

    class Meta:
        ordering = ["-imported_at", "-id"]
        verbose_name = "ATIC Import Run"
        verbose_name_plural = "ATIC Import Runs"

    def __str__(self) -> str:
        return (
            f"ATIC Import ({self.filename or 'upload'}) - "
            f"{self.rows_read} rows, {self.in_force_count} active"
        )


class WorkersCompPolicy(models.Model):
    """Workers' Compensation policy record (sourced from WC WORKSHEET / Hereford WC statement)."""

    class PaymentScheduleMode(models.TextChoices):
        SEMI_MONTHLY_POOL = "SEMI_MONTHLY_POOL", "Semi-Monthly Pool (24/yr)"
        FIXED_WEEKLY = "FIXED_WEEKLY", "Fixed Weekly Payment"
        EXCLUDED = "EXCLUDED", "Excluded / Not QML"

    policy_number = models.CharField(max_length=40, unique=True)
    insured_name = models.CharField(max_length=150, blank=True, default="")
    pay_plan = models.CharField(max_length=30, blank=True, default="")
    effective_date = models.DateField(null=True, blank=True)
    managing_co = models.CharField(max_length=40, blank=True, default="", db_index=True)
    annual_premium = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    medallion_count_override = models.PositiveIntegerField(null=True, blank=True)
    payment_schedule_mode = models.CharField(
        max_length=24,
        choices=PaymentScheduleMode.choices,
        default=PaymentScheduleMode.SEMI_MONTHLY_POOL,
        db_index=True,
    )
    fixed_payment_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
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
        self.managing_co = (self.managing_co or "").strip().upper()[:40]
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
    wc_exempt_approved = models.BooleanField(default=False, db_index=True)
    wc_exempt_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    wc_exempt_approved_at = models.DateTimeField(null=True, blank=True)
    wc_exempt_notes = models.CharField(max_length=255, blank=True, default="")
    staff_notes = models.TextField(blank=True, default="")
    staff_notes_updated_at = models.DateTimeField(null=True, blank=True)
    staff_notes_updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    surcharge_exempt = models.BooleanField(default=False, db_index=True)
    surcharge_exempt_note = models.CharField(max_length=255, blank=True, default="")
    surcharge_exempt_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    surcharge_exempt_at = models.DateTimeField(null=True, blank=True)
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


class WcPaymentBatch(models.Model):
    """Grouped Workers' Comp payment batch (ASAP, semi-monthly scheduled, fixed weekly, or excluded)."""

    class BatchType(models.TextChoices):
        ASAP = "ASAP", "ASAP / Overdue"
        SCHEDULED = "SCHEDULED", "Scheduled Semi-Monthly"
        DEFERRED = "DEFERRED", "Deferred / Next Cycle"
        FIXED_WEEKLY = "FIXED_WEEKLY", "Fixed Weekly"
        EXCLUDED = "EXCLUDED", "Excluded / Removed"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PAID = "PAID", "Paid"

    name = models.CharField(max_length=120)
    batch_type = models.CharField(
        max_length=20,
        choices=BatchType.choices,
        default=BatchType.SCHEDULED,
        db_index=True,
    )
    pay_date = models.DateField(null=True, blank=True, db_index=True)
    target_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    asof_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    sort_order = models.PositiveSmallIntegerField(default=0)
    notes = models.CharField(max_length=255, blank=True, default="")
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="paid_wc_batches",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_wc_batches",
    )

    class Meta:
        ordering = ["status", "sort_order", "pay_date", "id"]
        verbose_name = "Workers' Comp Payment Batch"
        verbose_name_plural = "Workers' Comp Payment Batches"

    def __str__(self) -> str:
        dt = f" ({self.pay_date})" if self.pay_date else ""
        return f"{self.name}{dt} [{self.status}]"


class WorkersCompDueItem(models.Model):
    """Installment due & pending cancellation tracker (sourced from Hereford WC Due statement)."""

    class MedallionMatchSource(models.TextChoices):
        NONE = "", "Unmatched"
        BEKMANS_POLICY = "BEKMANS_POLICY", "Bekman's WC Policy"
        LINK_POLICY = "LINK_POLICY", "Medallion Link"
        BEKMANS_OWNER = "BEKMANS_OWNER", "Bekman's Owner Name"
        UPLOAD = "UPLOAD", "Uploaded Sheet"
        MANUAL = "MANUAL", "Manual Override"

    batch = models.ForeignKey(
        WcPaymentBatch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="items",
    )
    policy_number = models.CharField(max_length=40, db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    medallion_match_source = models.CharField(
        max_length=20,
        choices=MedallionMatchSource.choices,
        blank=True,
        default=MedallionMatchSource.NONE,
    )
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
    pay_amount_override = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    pol_total_due = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    can_date = models.DateField(null=True, blank=True)
    can_reason = models.CharField(max_length=120, blank=True, default="")
    can_pend = models.CharField(max_length=60, blank=True, default="")
    last_inst_due_dt = models.DateField(null=True, blank=True)
    next_inst_due_dt = models.DateField(null=True, blank=True)
    due_date_override = models.DateField(null=True, blank=True)
    asof_date = models.DateField(null=True, blank=True)
    is_excluded = models.BooleanField(default=False, db_index=True)
    excluded_reason = models.CharField(max_length=160, blank=True, default="")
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
        ordering = ["is_resolved", "is_excluded", "can_date", "next_inst_due_dt", "policy_number"]
        verbose_name = "Workers' Comp Due Item"
        verbose_name_plural = "Workers' Comp Due Items"

    def save(self, *args, **kwargs):
        self.policy_number = (self.policy_number or "").strip().upper()
        self.medallion_no = normalize_medallion_excel(self.medallion_no)
        self.managing_co = (self.managing_co or "").strip().upper()[:40]
        super().save(*args, **kwargs)

    def get_computed_due_date(self, *, as_of=None):
        """
        Match exact workbook formula:
          =IF(EFF_Date > TODAY(), EFF_Date - 1, FLOOR(((PAID_AMT / POL_ANNUAL) * -365) + EFF_Date - 15))
        """
        if self.eff_date is None:
            return self.next_inst_due_dt or self.can_date
        today = as_of or eastern_today()
        if self.eff_date > today:
            return self.eff_date - timedelta(days=1)
        if not self.pol_annual or self.pol_annual == ZERO:
            return self.eff_date - timedelta(days=15)
        days_offset = math.floor(
            (Decimal(self.paid_amt) / Decimal(self.pol_annual)) * Decimal("-365")
        )
        return self.eff_date + timedelta(days=days_offset - 15)

    @property
    def computed_due_date(self):
        return self.get_computed_due_date()

    @property
    def effective_due_date(self):
        return self.due_date_override or self.computed_due_date

    @property
    def effective_pay_amount(self) -> Decimal:
        if self.pay_amount_override is not None:
            return Decimal(self.pay_amount_override)
        return Decimal(self.asof_due_amt)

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


class SurchargeReason(models.Model):
    """
    Editable surcharge reason scoped strictly to either a specific active Bekman's driver
    on a medallion OR at the medallion level.
    Driver-scoped reasons automatically disappear/end if that driver leaves or moves medallions.
    """

    class Scope(models.TextChoices):
        DRIVER = "DRIVER", "Specific Driver"
        MEDALLION = "MEDALLION", "Medallion-Level"

    medallion_no = models.CharField(max_length=20, db_index=True)
    scope = models.CharField(
        max_length=16, choices=Scope.choices, default=Scope.MEDALLION, db_index=True
    )
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150, blank=True, default="")
    reason_label = models.CharField(max_length=120)
    reason_note = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_reason = models.CharField(max_length=160, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_surcharge_reasons",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_surcharge_reasons",
    )

    class Meta:
        ordering = ["medallion_no", "-is_active", "scope", "driver_name", "id"]
        verbose_name = "Surcharge Reason"
        verbose_name_plural = "Surcharge Reasons"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()[:20]
        if self.scope != self.Scope.DRIVER:
            self.scope = self.Scope.MEDALLION
            self.driver_hack = ""
            self.driver_name = ""
        else:
            self.driver_hack = normalize_hack_license(self.driver_hack)
            self.driver_name = (self.driver_name or "").strip()[:150]
        self.reason_label = (self.reason_label or "").strip()[:120]
        self.reason_note = (self.reason_note or "").strip()[:255]
        super().save(*args, **kwargs)

    @property
    def target_label(self) -> str:
        if self.scope == self.Scope.DRIVER:
            if self.driver_name and self.driver_hack:
                return f"{self.driver_name} ({self.driver_hack})"
            return self.driver_name or self.driver_hack or "Driver"
        return "Medallion-Level"

    @property
    def summary_text(self) -> str:
        base = f"{self.target_label}: {self.reason_label}"
        if self.reason_note:
            return f"{base} — {self.reason_note}"
        return base

    def __str__(self) -> str:
        status = "Active" if self.is_active else "Ended"
        return f"{self.medallion_no} [{self.target_label}] {self.reason_label} ({status})"


# ============================================================================
# Phase 2 Models: DDC List, Not Approved Drivers, Accidents & Peter's Watch List
# ============================================================================

class DdcComplianceItem(models.Model):
    """Defensive Driving Course (DDC) compliance follow-up tracker (DDC LIST)."""

    class Status(models.TextChoices):
        RECEIPT_ONLY = "RECEIPT_ONLY", "Receipt Only on File"
        MESSAGE_SENT = "MESSAGE_SENT", "Message Sent"
        NO_ANSWER = "NO_ANSWER", "No Answer"
        DOES_NOT_DRIVE = "DOES_NOT_DRIVE", "Does Not Drive"
        PENDING = "PENDING", "Pending Follow-Up"
        COMPLETED = "COMPLETED", "DDC Received / Completed"

    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150)
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    first_requested_date = models.DateField(null=True, blank=True)
    last_contacted_date = models.DateField(null=True, blank=True)
    contact_history = models.TextField(blank=True, default="")
    notes = models.TextField(blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_ddc_items",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_ddc_items",
    )

    class Meta:
        ordering = ["status", "-last_contacted_date", "driver_name"]
        verbose_name = "DDC Compliance Item"
        verbose_name_plural = "DDC Compliance Items"

    def save(self, *args, **kwargs):
        self.medallion_no = normalize_medallion_excel(self.medallion_no)
        self.driver_hack = normalize_hack_license(self.driver_hack)
        self.driver_name = (self.driver_name or "").strip()[:150]
        super().save(*args, **kwargs)

    @property
    def is_open(self) -> bool:
        return self.status not in (self.Status.COMPLETED, self.Status.DOES_NOT_DRIVE)

    def __str__(self) -> str:
        return f"{self.driver_name} ({self.driver_hack or self.medallion_no}) - {self.get_status_display()}"


class NotApprovedDriver(models.Model):
    """Carrier-declined driver list with fleet-wide active-driver block alerts."""

    class Disposition(models.TextChoices):
        ACTIVE_BLOCK = "ACTIVE_BLOCK", "Not Approved (Active Block)"
        REMOVED = "REMOVED", "Removed from Fleet"
        REINSTATED = "REINSTATED", "Reinstated / Cleared"

    driver_hack = models.CharField(max_length=40, unique=True)
    driver_name = models.CharField(max_length=150)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    declined_date = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default="")
    disposition = models.CharField(
        max_length=24,
        choices=Disposition.choices,
        default=Disposition.ACTIVE_BLOCK,
        db_index=True,
    )
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_not_approved_drivers",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_not_approved_drivers",
    )

    class Meta:
        ordering = ["disposition", "-declined_date", "driver_name"]
        verbose_name = "Not Approved Driver"
        verbose_name_plural = "Not Approved Drivers"

    def save(self, *args, **kwargs):
        self.driver_hack = normalize_hack_license(self.driver_hack)
        self.medallion_no = normalize_medallion_excel(self.medallion_no)
        self.driver_name = (self.driver_name or "").strip()[:150]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.driver_name} ({self.driver_hack}) - {self.get_disposition_display()}"


class AccidentRecord(models.Model):
    """Fleet accident & claim ledger supporting workbook preload, CSV upload, manual log, and future Bekman's sync."""

    class AccidentStatus(models.TextChoices):
        CLAIM = "CLAIM", "Claim"
        NO_CLAIM = "NO_CLAIM", "No Claim"
        SETTLED = "SETTLED", "Settled"
        DRAFT = "DRAFT", "Draft"
        DEAD = "DEAD", "Dead"

    class Source(models.TextChoices):
        WORKBOOK = "WORKBOOK", "Workbook"
        CSV_UPLOAD = "CSV_UPLOAD", "CSV Upload"
        MANUAL = "MANUAL", "Manual"
        BEKMANS = "BEKMANS", "Bekman's Sync"

    external_key = models.CharField(max_length=120, unique=True)
    accident_datetime = models.DateTimeField(db_index=True)
    accident_date = models.DateField(db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    driver_hack = models.CharField(max_length=40, blank=True, default="", db_index=True)
    driver_name = models.CharField(max_length=150, blank=True, default="")
    accident_status = models.CharField(
        max_length=24,
        choices=AccidentStatus.choices,
        default=AccidentStatus.NO_CLAIM,
        db_index=True,
    )
    incident_type = models.CharField(max_length=120, blank=True, default="", db_index=True)
    secondary_note = models.CharField(max_length=255, blank=True, default="")
    has_claim_note = models.BooleanField(default=False, db_index=True)
    lease_type = models.CharField(max_length=30, blank=True, default="", db_index=True)
    driver_role = models.CharField(max_length=24, blank=True, default="", db_index=True)
    location = models.CharField(max_length=200, blank=True, default="")
    narrative = models.TextField(blank=True, default="")
    police_report = models.BooleanField(default=False)
    injured_count = models.PositiveSmallIntegerField(default=0)
    source = models.CharField(
        max_length=20, choices=Source.choices, default=Source.WORKBOOK
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_accident_records",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-accident_datetime", "-id"]
        verbose_name = "Accident Record"
        verbose_name_plural = "Accident Records"

    def save(self, *args, **kwargs):
        self.medallion_no = normalize_medallion_excel(self.medallion_no)
        self.driver_hack = normalize_hack_license(self.driver_hack)
        self.driver_name = (self.driver_name or "").strip()[:150]
        self.lease_type = normalize_lease_type(self.lease_type)
        self.has_claim_note = note_indicates_claim(self.secondary_note)
        if not self.external_key:
            self.external_key = f"MAN-{uuid.uuid4().hex[:12]}"
        if self.accident_datetime and not self.accident_date:
            self.accident_date = self.accident_datetime.astimezone(EASTERN_TZ).date()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.accident_date} {self.medallion_no} {self.driver_name or self.driver_hack} ({self.get_accident_status_display()})"


class DriverWatchListEntry(models.Model):
    """Peter's High-Risk Accident Watch List (PetersList)."""

    class Status(models.TextChoices):
        WATCHING = "WATCHING", "Watching"
        SURCHARGED = "SURCHARGED", "Surcharged"
        REMOVED = "REMOVED", "Removed from Fleet"
        CLEARED = "CLEARED", "Cleared"

    driver_hack = models.CharField(max_length=40, unique=True)
    driver_name = models.CharField(max_length=150)
    driver_role = models.CharField(max_length=24, blank=True, default="")
    baseline_accidents = models.PositiveSmallIntegerField(default=0)
    baseline_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.WATCHING, db_index=True
    )
    note_1 = models.CharField(max_length=255, blank=True, default="")
    note_2 = models.CharField(max_length=255, blank=True, default="")
    note_3 = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_watch_list_entries",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_watch_list_entries",
    )

    class Meta:
        ordering = ["status", "driver_name"]
        verbose_name = "Driver Watch List Entry"
        verbose_name_plural = "Driver Watch List Entries"

    def save(self, *args, **kwargs):
        self.driver_hack = normalize_hack_license(self.driver_hack)
        self.driver_name = (self.driver_name or "").strip()[:150]
        self.driver_role = (self.driver_role or "").strip().upper()[:24]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.driver_name} ({self.driver_hack}) - Baseline {self.baseline_accidents}"
