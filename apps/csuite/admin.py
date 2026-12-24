from django.contrib import admin

from apps.csuite.models import (
    BeneficialOwnerGroup,
    CsuiteReportEmailConfig,
    CsuiteReportEmailLog,
    CsuiteSettings,
    CurbChargeback,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    WeeklyFinancialHistory,
    WeeklyMedallionPnlSnapshot,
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


@admin.register(BeneficialOwnerGroup)
class BeneficialOwnerGroupAdmin(admin.ModelAdmin):
    list_display = ("display_name", "partner_group", "normalized_name", "updated_at")
    list_filter = ("partner_group",)
    search_fields = ("display_name", "normalized_name", "notes")


@admin.register(RecurringLineItem)
class RecurringLineItemAdmin(admin.ModelAdmin):
    list_display = ("sort_order", "account", "category", "calc_mode", "partner_group", "beneficial_owner", "is_active")
    list_filter = ("category", "calc_mode", "partner_group", "is_active")
    search_fields = ("account", "description", "beneficial_owner")


@admin.register(CurbSettlementDay)
class CurbSettlementDayAdmin(admin.ModelAdmin):
    list_display = ("receipt_date", "payment_id", "sub_total", "processing_fees", "deductions", "total", "source")
    list_filter = ("source", "status")
    search_fields = ("payment_id",)


@admin.register(CurbChargeback)
class CurbChargebackAdmin(admin.ModelAdmin):
    list_display = ("chargeback_date", "medallion_no", "driver_hack", "category", "amount", "case_number")
    list_filter = ("category", "status_name")
    search_fields = ("medallion_no", "driver_hack", "case_number", "manual_payment_id")


@admin.register(WeeklyFinancialHistory)
class WeeklyFinancialHistoryAdmin(admin.ModelAdmin):
    list_display = ("week_end", "week_number", "meds_paid_out", "curb_net", "cash_flow", "source", "is_locked", "locked_at")
    list_filter = ("source", "is_locked")


@admin.register(WeeklyMedallionPnlSnapshot)
class WeeklyMedallionPnlSnapshotAdmin(admin.ModelAdmin):
    list_display = ("week_end", "medallion_count", "cc_rate", "locked_at")


@admin.register(CsuiteReportEmailConfig)
class CsuiteReportEmailConfigAdmin(admin.ModelAdmin):
    list_display = (
        "is_enabled",
        "sender_email",
        "send_day_of_week",
        "send_hour_est",
        "last_sent_week_end",
        "last_sent_at",
    )


@admin.register(CsuiteReportEmailLog)
class CsuiteReportEmailLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "week_end", "trigger_type", "status", "sender_email", "included_reports")
    list_filter = ("trigger_type", "status")
    search_fields = ("recipients", "subject")
