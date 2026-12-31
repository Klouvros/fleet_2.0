from django.contrib import admin

from apps.insurance.models import (
    AccidentRecord,
    AticImportRun,
    DdcComplianceItem,
    DriverWatchListEntry,
    HerefordImportRun,
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    NotApprovedDriver,
    SurchargeReason,
    WcPaymentBatch,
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
        "policy_number",
        "carrier",
        "derived_policy",
        "medallion_no",
        "status",
        "classification",
        "insured_name",
        "lease_type",
        "annual_premium",
        "is_active",
    )
    list_filter = ("carrier", "is_active", "status", "classification", "lease_type")
    search_fields = ("derived_policy", "policy_number", "medallion_no", "insured_name")


@admin.register(HerefordImportRun)
class HerefordImportRunAdmin(admin.ModelAdmin):
    list_display = (
        "imported_at",
        "filename",
        "rows_read",
        "created",
        "updated",
        "in_force_count",
        "total_in_force_premium",
        "matched_medallions_count",
        "unmatched_in_force_count",
        "unrecognized_statuses",
        "source",
    )
    list_filter = ("source",)
    search_fields = ("filename",)


@admin.register(AticImportRun)
class AticImportRunAdmin(admin.ModelAdmin):
    list_display = (
        "imported_at",
        "filename",
        "rows_read",
        "created",
        "updated",
        "in_force_count",
        "total_in_force_premium",
        "matched_medallions_count",
        "unmatched_in_force_count",
        "unrecognized_statuses",
        "source",
    )
    list_filter = ("source",)
    search_fields = ("filename",)


@admin.register(WorkersCompPolicy)
class WorkersCompPolicyAdmin(admin.ModelAdmin):
    list_display = (
        "policy_number",
        "insured_name",
        "managing_co",
        "effective_date",
        "pay_plan",
        "payment_schedule_mode",
        "annual_premium",
        "is_active",
    )
    list_filter = ("is_active", "payment_schedule_mode", "managing_co", "pay_plan")
    search_fields = ("policy_number", "insured_name", "managing_co")


@admin.register(WcPaymentBatch)
class WcPaymentBatchAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "batch_type",
        "pay_date",
        "target_amount",
        "status",
        "asof_date",
    )
    list_filter = ("status", "batch_type")
    search_fields = ("name", "notes")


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
        "managing_co",
        "insured_name",
        "asof_due_amt",
        "batch",
        "can_date",
        "is_excluded",
        "is_resolved",
    )
    list_filter = ("is_resolved", "is_excluded", "managing_co", "pay_plan")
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


@admin.register(SurchargeReason)
class SurchargeReasonAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "scope",
        "driver_name",
        "driver_hack",
        "reason_label",
        "is_active",
        "updated_at",
    )
    list_filter = ("is_active", "scope")
    search_fields = ("medallion_no", "driver_name", "driver_hack", "reason_label", "reason_note")


@admin.register(DdcComplianceItem)
class DdcComplianceItemAdmin(admin.ModelAdmin):
    list_display = ("driver_name", "driver_hack", "medallion_no", "status", "last_contacted_date")
    list_filter = ("status",)
    search_fields = ("driver_name", "driver_hack", "medallion_no")


@admin.register(NotApprovedDriver)
class NotApprovedDriverAdmin(admin.ModelAdmin):
    list_display = ("driver_name", "driver_hack", "medallion_no", "disposition", "declined_date")
    list_filter = ("disposition",)
    search_fields = ("driver_name", "driver_hack", "medallion_no", "reason")


@admin.register(AccidentRecord)
class AccidentRecordAdmin(admin.ModelAdmin):
    list_display = ("accident_date", "medallion_no", "driver_name", "driver_hack", "accident_status", "incident_type")
    list_filter = ("accident_status", "lease_type", "driver_role", "source")
    search_fields = ("medallion_no", "driver_name", "driver_hack", "incident_type", "secondary_note")


@admin.register(DriverWatchListEntry)
class DriverWatchListEntryAdmin(admin.ModelAdmin):
    list_display = ("driver_name", "driver_hack", "driver_role", "baseline_accidents", "status")
    list_filter = ("status", "driver_role")
    search_fields = ("driver_name", "driver_hack", "note_1", "note_2", "note_3")
