from django.contrib import admin

from apps.balances.models import (
    BalanceRiskSettings,
    WeeklyBalanceEntry,
    WeeklyBalanceSheet,
)


@admin.register(WeeklyBalanceSheet)
class WeeklyBalanceSheetAdmin(admin.ModelAdmin):
    list_display = ("week_date", "title", "is_auto_created", "created_by", "pulled_at")
    list_filter = ("is_auto_created",)
    search_fields = ("title",)


@admin.register(WeeklyBalanceEntry)
class WeeklyBalanceEntryAdmin(admin.ModelAdmin):
    list_display = (
        "sheet",
        "medallion_no",
        "driver_name",
        "hack_license",
        "lease_type",
        "monday_balance",
        "payment_status",
        "amount_paid_note",
        "updated_at",
    )
    list_filter = ("payment_status", "lease_type", "sheet")
    search_fields = ("medallion_no", "driver_name", "hack_license", "notes", "amount_paid_note")


@admin.register(BalanceRiskSettings)
class BalanceRiskSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "min_shortfall_threshold",
        "high_risk_pace_pct",
        "watch_pace_pct",
        "include_savings_presets",
        "excluded_lease_types",
        "updated_at",
    )
