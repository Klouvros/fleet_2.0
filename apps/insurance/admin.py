from django.contrib import admin

from apps.insurance.models import (
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    WorkersCompDueItem,
    WorkersCompPolicy,
)


@admin.register(InsuranceSettings)
class InsuranceSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "base_rate_dov",
        "base_rate_wkly",
        "base_rate_mod",
        "broker_commission_pct",
        "updated_at",
    )


@admin.register(LiabilityPolicy)
class LiabilityPolicyAdmin(admin.ModelAdmin):
    list_display = (
        "derived_policy",
        "medallion_no",
        "insured_name",
        "lease_type",
        "annual_premium",
        "is_active",
    )
    list_filter = ("is_active", "lease_type")
    search_fields = ("derived_policy", "policy_number", "medallion_no", "insured_name")


@admin.register(WorkersCompPolicy)
class WorkersCompPolicyAdmin(admin.ModelAdmin):
    list_display = (
        "policy_number",
        "insured_name",
        "pay_plan",
        "annual_premium",
        "is_active",
    )
    list_filter = ("is_active", "pay_plan")
    search_fields = ("policy_number", "insured_name")


@admin.register(MedallionInsuranceLink)
class MedallionInsuranceLinkAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "liability_policy_no",
        "wc_policy_no",
        "lease_type",
        "source",
    )
    list_filter = ("source", "lease_type")
    search_fields = ("medallion_no", "liability_policy_no", "wc_policy_no")


@admin.register(WorkersCompDueItem)
class WorkersCompDueItemAdmin(admin.ModelAdmin):
    list_display = (
        "policy_number",
        "medallion_no",
        "insured_name",
        "asof_due_amt",
        "can_date",
        "is_resolved",
    )
    list_filter = ("is_resolved", "pay_plan")
    search_fields = ("policy_number", "medallion_no", "insured_name")


@admin.register(MedallionSurcharge)
class MedallionSurchargeAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "driver_name",
        "driver_hack",
        "weekly_amount",
        "status",
        "expiration_date",
    )
    list_filter = ("status", "is_new_quote_pending")
    search_fields = ("medallion_no", "driver_name", "driver_hack", "reason_detail")
