from django.contrib import admin

from apps.parts_audit.models import (
    PartsAuditException,
    PartsAuditSettings,
    PartsAutoGuideItem,
    PartsCatalogItem,
    PartsSkuBaseline,
    PartsSkuMapping,
    PartsSkuSuggestion,
    PartsVendorQuote,
)


@admin.register(PartsAuditSettings)
class PartsAuditSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "price_breach_pct",
        "wrong_vendor_pct",
        "stock_dump_threshold_usd",
        "repeat_order_days",
        "warranty_repeat_days",
        "sku_outlier_multiplier",
        "updated_at",
    )


@admin.register(PartsCatalogItem)
class PartsCatalogItemAdmin(admin.ModelAdmin):
    list_display = (
        "platform_code",
        "year_min",
        "year_max",
        "category",
        "canonical_name",
        "spec_rule",
        "warranty_days",
        "is_active",
    )
    list_filter = ("platform_code", "category", "spec_rule", "is_active")
    search_fields = ("canonical_name", "oem_part_no", "approved_af_part_no")


@admin.register(PartsVendorQuote)
class PartsVendorQuoteAdmin(admin.ModelAdmin):
    list_display = (
        "catalog_item",
        "vendor_id",
        "vendor_name",
        "part_grade",
        "quoted_price",
        "effective_date",
        "is_current",
    )
    list_filter = ("part_grade", "is_current", "vendor_name")
    search_fields = ("catalog_item__canonical_name", "vendor_name", "vendor_part_no")


@admin.register(PartsSkuMapping)
class PartsSkuMappingAdmin(admin.ModelAdmin):
    list_display = (
        "inventory_id",
        "last_seen_desc",
        "catalog_item",
        "expected_grade",
        "is_generic_blocked",
        "mapped_at",
    )
    list_filter = ("expected_grade", "is_generic_blocked")
    search_fields = ("inventory_id", "last_seen_desc", "catalog_item__canonical_name")


@admin.register(PartsAuditException)
class PartsAuditExceptionAdmin(admin.ModelAdmin):
    list_display = (
        "order_detail_id",
        "effective_date",
        "rule_code",
        "severity",
        "vendor_name",
        "platform_code",
        "is_driver_charged",
        "estimated_variance_usd",
        "status",
    )
    list_filter = ("rule_code", "severity", "status", "is_driver_charged", "platform_code")
    search_fields = ("order_detail_id", "medallion_no", "vendor_name", "vendor_inv", "inventory_desc")


@admin.register(PartsSkuBaseline)
class PartsSkuBaselineAdmin(admin.ModelAdmin):
    list_display = (
        "inventory_id",
        "vendor_name",
        "primary_platform",
        "clean_median_price",
        "iqr_ratio",
        "is_stable",
        "buy_count",
        "spend_180d",
        "approved_unit_price",
    )
    list_filter = ("primary_platform", "is_stable")
    search_fields = ("inventory_id", "inventory_desc", "vendor_name")


@admin.register(PartsSkuSuggestion)
class PartsSkuSuggestionAdmin(admin.ModelAdmin):
    list_display = (
        "inventory_id",
        "inventory_desc",
        "suggested_catalog_item",
        "suggested_grade",
        "confidence_score",
        "spend_12m",
        "status",
    )
    list_filter = ("status", "suggested_grade", "primary_platform")
    search_fields = ("inventory_id", "inventory_desc", "suggested_catalog_item__canonical_name")


@admin.register(PartsAutoGuideItem)
class PartsAutoGuideItemAdmin(admin.ModelAdmin):
    list_display = (
        "effective_platform",
        "inventory_id",
        "inventory_desc",
        "vendor_name",
        "baseline_median_price",
        "last_paid_price",
        "buy_count_365d",
        "spend_365d",
        "is_stable",
        "is_polluted",
        "approved_price_cap",
        "is_hidden",
    )
    list_filter = ("effective_platform", "is_stable", "is_polluted", "is_hidden")
    search_fields = ("inventory_id", "inventory_desc", "vendor_name")
