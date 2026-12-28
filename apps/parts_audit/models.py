from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce

from apps.core.cache_utils import invalidate_parts_audit_cache
from apps.core.time_utils import eastern_today


def _default_excluded_stock_vendor_ids() -> list[int]:
    return [5]


KNOWN_VENDOR_NAMES: dict[int, str] = {
    1: "ARM",
    2: "E&Y",
    3: "QML",
    4: "Cronos",
    5: "Durable Tires",
}


class PartsAuditSettings(models.Model):
    """Singleton (pk=1) thresholds for automated parts pricing, fitment, and vendor audits."""

    price_breach_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("5.00"),
        help_text="Flag billed unit price exceeding quoted price by more than this percentage.",
    )
    wrong_vendor_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("10.00"),
        help_text="Flag orders where another approved vendor is cheaper by at least this percentage.",
    )
    stock_dump_threshold_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("250.00"),
        help_text="Flag STOCK vehicle charges at or above this dollar amount (excluding excluded vendors).",
    )
    repeat_order_days = models.PositiveSmallIntegerField(
        default=14,
        help_text="Flag identical non-consumable SKU reorders on the same vehicle within this many days.",
    )
    warranty_repeat_days = models.PositiveSmallIntegerField(
        default=90,
        help_text="Default warranty lookback window (days) for repeat orders on warranty-covered parts.",
    )
    excluded_stock_vendor_ids = models.JSONField(
        default=_default_excluded_stock_vendor_ids,
        blank=True,
        help_text="Vendor IDs excluded from STOCK_DUMP checks (default [5] for Durable Tires).",
    )
    sku_outlier_multiplier = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("3.00"),
        help_text="Flag SKU unit prices above Xx or below (1/X)x of trailing 12-month median.",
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
        verbose_name = "Parts Audit Settings"
        verbose_name_plural = "Parts Audit Settings"

    @classmethod
    def get_solo(cls) -> "PartsAuditSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def get_excluded_stock_vendor_id_set(self) -> set[int]:
        raw = self.excluded_stock_vendor_ids
        if not isinstance(raw, (list, tuple)):
            return {5}
        result: set[int] = set()
        for item in raw:
            try:
                result.add(int(item))
            except (TypeError, ValueError):
                continue
        return result

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        invalidate_parts_audit_cache()

    def __str__(self) -> str:
        return "Parts Audit Settings"


class PartsCatalogItem(models.Model):
    class PlatformCode(models.TextChoices):
        TRANSIT = "TRANSIT", "Ford Transit"
        NV200 = "NV200", "Nissan NV200"
        RAV4 = "RAV4", "Toyota RAV4"
        ESCAPE = "ESCAPE", "Ford Escape"
        SIENNA = "SIENNA", "Toyota Sienna"
        PRIUS_V = "PRIUS_V", "Toyota Prius V"
        UNIVERSAL = "UNIVERSAL", "Universal / All"

    class Category(models.TextChoices):
        MECH = "MECH", "Mechanical"
        BODY = "BODY", "Body"
        TIRE = "TIRE", "Tire"
        CONSUMABLE = "CONSUMABLE", "Consumable"

    class SpecRule(models.TextChoices):
        AF_APPROVED = "AF_APPROVED", "AF Approved"
        OE_REQUIRED = "OE_REQUIRED", "OE Required"
        CARB_REQUIRED = "CARB_REQUIRED", "CARB Required"

    platform_code = models.CharField(
        max_length=16,
        choices=PlatformCode.choices,
        db_index=True,
    )
    year_min = models.PositiveSmallIntegerField(null=True, blank=True)
    year_max = models.PositiveSmallIntegerField(null=True, blank=True)
    category = models.CharField(
        max_length=16,
        choices=Category.choices,
        db_index=True,
    )
    canonical_name = models.CharField(max_length=160)
    oem_part_no = models.CharField(max_length=80, blank=True, default="")
    approved_af_part_no = models.CharField(max_length=80, blank=True, default="")
    spec_rule = models.CharField(
        max_length=20,
        choices=SpecRule.choices,
        default=SpecRule.AF_APPROVED,
    )
    warranty_days = models.PositiveSmallIntegerField(default=0)
    notes = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["platform_code", "category", "canonical_name", "year_min"]
        constraints = [
            models.UniqueConstraint(
                F("platform_code"),
                Coalesce("year_min", Value(0)),
                Coalesce("year_max", Value(0)),
                F("category"),
                F("canonical_name"),
                name="uq_parts_catalog_platform_yr_cat_name",
            ),
        ]

    @property
    def year_range_label(self) -> str:
        if self.year_min and self.year_max:
            if self.year_min == self.year_max:
                return str(self.year_min)
            return f"{self.year_min}–{self.year_max}"
        if self.year_min:
            return f"{self.year_min}+"
        if self.year_max:
            return f"≤{self.year_max}"
        return "All Years"

    def fits_vehicle(self, platform_code: str, make_year: int | None) -> bool:
        if self.platform_code != self.PlatformCode.UNIVERSAL and self.platform_code != platform_code:
            return False
        if make_year is not None:
            if self.year_min is not None and make_year < self.year_min:
                return False
            if self.year_max is not None and make_year > self.year_max:
                return False
        return True

    def __str__(self) -> str:
        yr = f" ({self.year_range_label})" if (self.year_min or self.year_max) else ""
        return f"[{self.platform_code}{yr} / {self.category}] {self.canonical_name}"


class PartsVendorQuote(models.Model):
    class PartGrade(models.TextChoices):
        OE = "OE", "OE (Original)"
        AF = "AF", "AF (Aftermarket)"

    catalog_item = models.ForeignKey(
        PartsCatalogItem,
        on_delete=models.CASCADE,
        related_name="quotes",
    )
    vendor_id = models.IntegerField(db_index=True)
    vendor_name = models.CharField(max_length=120)
    part_grade = models.CharField(max_length=4, choices=PartGrade.choices)
    quoted_price = models.DecimalField(max_digits=10, decimal_places=2)
    vendor_part_no = models.CharField(max_length=80, blank=True, default="")
    effective_date = models.DateField(default=eastern_today)
    is_current = models.BooleanField(default=True, db_index=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["catalog_item_id", "part_grade", "quoted_price", "vendor_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["catalog_item", "vendor_id", "part_grade"],
                condition=Q(is_current=True),
                name="uq_parts_quote_current_item_vendor_grade",
            ),
        ]

    @classmethod
    def record_quote(
        cls,
        *,
        catalog_item: PartsCatalogItem,
        vendor_id: int,
        vendor_name: str,
        part_grade: str,
        quoted_price: Decimal,
        vendor_part_no: str = "",
        effective_date: date | None = None,
        updated_by=None,
    ) -> tuple["PartsVendorQuote", bool, bool]:
        """
        Idempotently record a current vendor quote.
        - If an active quote matches price & vendor_part_no, returns (existing, False, False).
        - Otherwise archives prior is_current=True row(s) and inserts a new row.
        Returns (quote, created_new, archived_old).
        """
        clean_price = Decimal(quoted_price).quantize(Decimal("0.01"))
        clean_part_no = (vendor_part_no or "").strip()[:80]
        clean_vendor_name = (
            (vendor_name or "").strip() or KNOWN_VENDOR_NAMES.get(int(vendor_id), f"Vendor #{vendor_id}")
        )[:120]
        eff_date = effective_date or eastern_today()

        with transaction.atomic():
            existing = (
                cls.objects.select_for_update()
                .filter(
                    catalog_item=catalog_item,
                    vendor_id=int(vendor_id),
                    part_grade=part_grade,
                    is_current=True,
                )
                .first()
            )
            if (
                existing is not None
                and existing.quoted_price == clean_price
                and (existing.vendor_part_no or "") == clean_part_no
            ):
                if existing.vendor_name != clean_vendor_name:
                    existing.vendor_name = clean_vendor_name
                    existing.save(update_fields=["vendor_name"])
                return existing, False, False

            archived_old = False
            if existing is not None:
                cls.objects.filter(
                    catalog_item=catalog_item,
                    vendor_id=int(vendor_id),
                    part_grade=part_grade,
                    is_current=True,
                ).update(is_current=False)
                archived_old = True

            new_quote = cls.objects.create(
                catalog_item=catalog_item,
                vendor_id=int(vendor_id),
                vendor_name=clean_vendor_name,
                part_grade=part_grade,
                quoted_price=clean_price,
                vendor_part_no=clean_part_no,
                effective_date=eff_date,
                is_current=True,
                updated_by=updated_by,
            )
            return new_quote, True, archived_old

    def __str__(self) -> str:
        cur = "CURRENT" if self.is_current else "ARCHIVED"
        return f"{self.catalog_item.canonical_name} | {self.vendor_name} {self.part_grade} ${self.quoted_price} ({cur})"


class PartsSkuMapping(models.Model):
    class ExpectedGrade(models.TextChoices):
        OE = "OE", "OE (Original)"
        AF = "AF", "AF (Aftermarket)"
        UNKNOWN = "UNKNOWN", "Unknown / Either"

    inventory_id = models.BigIntegerField(unique=True)
    catalog_item = models.ForeignKey(
        PartsCatalogItem,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sku_mappings",
    )
    expected_grade = models.CharField(
        max_length=10,
        choices=ExpectedGrade.choices,
        default=ExpectedGrade.UNKNOWN,
    )
    is_generic_blocked = models.BooleanField(default=False, db_index=True)
    last_seen_desc = models.CharField(max_length=255, blank=True, default="")
    mapped_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    mapped_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["inventory_id"]

    def __str__(self) -> str:
        if self.is_generic_blocked:
            return f"SKU #{self.inventory_id} [GENERIC BLOCKED] ({self.last_seen_desc})"
        target = self.catalog_item.canonical_name if self.catalog_item_id else "Unlinked"
        return f"SKU #{self.inventory_id} -> {target} ({self.expected_grade})"


class PartsAuditException(models.Model):
    class RuleCode(models.TextChoices):
        PRICE_BREACH = "PRICE_BREACH", "Price Breach"
        WRONG_VENDOR = "WRONG_VENDOR", "Wrong Vendor"
        VIN_FITMENT_MISMATCH = "VIN_FITMENT_MISMATCH", "VIN Fitment Mismatch"
        SKU_POLLUTION_TYPO = "SKU_POLLUTION_TYPO", "SKU Pollution / Typo"
        STOCK_DUMP = "STOCK_DUMP", "Stock Dump"
        DUPLICATE_INVOICE = "DUPLICATE_INVOICE", "Duplicate Invoice"
        WARRANTY_REPEAT = "WARRANTY_REPEAT", "Warranty / Repeat Order"

    class Severity(models.TextChoices):
        HIGH = "HIGH", "High"
        MEDIUM = "MEDIUM", "Medium"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CREDIT_REQUESTED = "CREDIT_REQUESTED", "Credit Requested"
        APPROVED_VARIANCE = "APPROVED_VARIANCE", "Approved Variance"
        RESOLVED = "RESOLVED", "Resolved"
        IGNORED = "IGNORED", "Ignored"

    order_detail_id = models.BigIntegerField(db_index=True)
    order_id = models.BigIntegerField(default=0, db_index=True)
    effective_date = models.DateField(null=True, blank=True, db_index=True)
    medallion_no = models.CharField(max_length=20, blank=True, default="", db_index=True)
    vin = models.CharField(max_length=50, blank=True, default="")
    inventory_id = models.BigIntegerField(default=0, db_index=True)
    inventory_desc = models.CharField(max_length=255, blank=True, default="")
    vendor_inv = models.CharField(max_length=80, blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0.0000"))
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    rule_code = models.CharField(max_length=32, choices=RuleCode.choices, db_index=True)
    severity = models.CharField(max_length=10, choices=Severity.choices, default=Severity.MEDIUM)
    vendor_id = models.IntegerField(default=0, db_index=True)
    vendor_name = models.CharField(max_length=120, blank=True, default="")
    platform_code = models.CharField(max_length=16, blank=True, default="", db_index=True)
    is_driver_charged = models.BooleanField(default=False, db_index=True)

    estimated_variance_usd = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    expected_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    actual_unit_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    details_text = models.TextField(blank=True, default="")

    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_parts_exceptions",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order_detail_id", "rule_code"],
                name="uq_parts_exception_detail_rule",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "is_driver_charged", "rule_code"],
                name="idx_parts_exc_status_drv_rule",
            ),
        ]

    def __str__(self) -> str:
        return f"[{self.rule_code}] Detail #{self.order_detail_id} ({self.status})"
