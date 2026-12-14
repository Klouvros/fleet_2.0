from django.contrib import admin

from apps.csuite.models import (
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
)


@admin.register(CsuiteSettings)
class CsuiteSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "target_growth_rate_pct",
        "retirement_years",
        "base_lease_rate_monthly",
        "medallion_market_value",
        "link_live_tif_forecast",
        "last_workbook_import_at",
    )


@admin.register(MedallionLoan)
class MedallionLoanAdmin(admin.ModelAdmin):
    list_display = ("medallion_no", "lender", "loan_number", "initial_note", "monthly_payment", "maturity_date", "is_active")
    list_filter = ("lender", "is_active")
    search_fields = ("medallion_no", "company", "loan_number")


@admin.register(VehicleLoan)
class VehicleLoanAdmin(admin.ModelAdmin):
    list_display = ("vin", "lender", "make", "model", "is_wav", "loan_amount", "maturity_date", "is_active")
    list_filter = ("lender", "is_wav", "is_active")
    search_fields = ("vin", "medallion_override", "holding_corp", "loan_number")


@admin.register(SbaLoan)
class SbaLoanAdmin(admin.ModelAdmin):
    list_display = ("company", "loan_number", "note_a", "monthly_payment", "maturity_date", "is_active")


@admin.register(MedallionDistribution)
class MedallionDistributionAdmin(admin.ModelAdmin):
    list_display = ("medallion_no", "corporation", "monthly_distribution", "lender_override", "is_active")
    search_fields = ("medallion_no", "corporation")


@admin.register(MedallionOwnership)
class MedallionOwnershipAdmin(admin.ModelAdmin):
    list_display = ("medallion_no", "owner", "shares", "beneficial_owner", "corporation")
    list_filter = ("owner",)
    search_fields = ("medallion_no", "owner", "corporation")


@admin.register(RecurringLineItem)
class RecurringLineItemAdmin(admin.ModelAdmin):
    list_display = ("sort_order", "account", "category", "calc_mode", "is_active")
    list_filter = ("category", "calc_mode", "is_active")
    search_fields = ("account", "description")
