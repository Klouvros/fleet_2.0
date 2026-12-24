from django.contrib import admin

from apps.crm.models import (
    CrmAppointment,
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmInventoryReportEmailConfig,
    CrmInventoryReportEmailLog,
    CrmLead,
    CrmLeadActivity,
    CrmLeadSuppression,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
    SalesRepCalendarProfile,
)


@admin.register(CrmSettings)
class CrmSettingsAdmin(admin.ModelAdmin):
    list_display = ("pk", "tlc_api_enabled", "inventory_alert_days", "updated_at", "updated_by")


@admin.register(CrmDropdownOption)
class CrmDropdownOptionAdmin(admin.ModelAdmin):
    list_display = ("category", "label", "sort_order", "is_active")
    list_filter = ("category", "is_active")
    search_fields = ("label",)


@admin.register(CrmContact)
class CrmContactAdmin(admin.ModelAdmin):
    list_display = ("hack_license", "first_name", "last_name", "phone", "lead_source", "tlc_expiration_date")
    search_fields = ("hack_license", "first_name", "last_name", "email", "phone")


@admin.register(CrmTlcStatus)
class CrmTlcStatusAdmin(admin.ModelAdmin):
    list_display = ("hack_license", "status", "tlc_name", "expiration_date", "checked_at")
    list_filter = ("status",)
    search_fields = ("hack_license", "tlc_name")


@admin.register(CrmInventoryReportEmailConfig)
class CrmInventoryReportEmailConfigAdmin(admin.ModelAdmin):
    list_display = ("pk", "is_enabled", "frequency", "send_hour_est", "sender_email", "last_sent_date")


@admin.register(CrmInventoryReportEmailLog)
class CrmInventoryReportEmailLogAdmin(admin.ModelAdmin):
    list_display = ("report_date", "trigger_type", "status", "sender_email", "created_at")
    list_filter = ("status", "trigger_type")
    search_fields = ("recipients", "subject", "summary_snapshot")


@admin.register(CrmOpportunity)
class CrmOpportunityAdmin(admin.ModelAdmin):
    list_display = ("id", "driver_name", "driver_hack", "stage", "source", "medallion_no", "validated", "insurance_validated", "created_datetime")
    list_filter = ("stage", "validated", "insurance_validated", "source")
    search_fields = ("driver_name", "driver_hack", "medallion_no", "external_id")


@admin.register(CrmCase)
class CrmCaseAdmin(admin.ModelAdmin):
    list_display = ("id", "medallion_no", "contact_name", "driver_hack", "marked", "upcoming_status", "return_date", "lease_date", "validated", "insurance_validated")
    list_filter = ("marked", "upcoming_status", "validated", "insurance_validated")
    search_fields = ("medallion_no", "driver_hack", "contact_name", "upcoming_hack", "external_id")


@admin.register(CrmLead)
class CrmLeadAdmin(admin.ModelAdmin):
    list_display = ("id", "full_name", "phone", "hack_license", "source", "campaign_tag", "status", "priority", "assigned_to", "tlc_status_verified", "attempt_count")
    list_filter = ("status", "source", "priority", "tlc_status_verified", "preferred_lease_type")
    search_fields = ("full_name", "phone", "email", "hack_license", "campaign_tag")


@admin.register(CrmLeadSuppression)
class CrmLeadSuppressionAdmin(admin.ModelAdmin):
    list_display = ("phone", "reason", "added_by", "created_at")
    search_fields = ("phone", "reason")


@admin.register(CrmLeadActivity)
class CrmLeadActivityAdmin(admin.ModelAdmin):
    list_display = ("id", "lead", "actor", "activity_type", "outcome", "created_at")
    list_filter = ("activity_type", "outcome")
    search_fields = ("lead__full_name", "lead__phone", "notes")


@admin.register(CrmAppointment)
class CrmAppointmentAdmin(admin.ModelAdmin):
    list_display = ("id", "lead", "sales_rep", "booked_by", "scheduled_at", "status", "external_calendar_provider")
    list_filter = ("status", "external_calendar_provider")
    search_fields = ("lead__full_name", "lead__phone", "lead__hack_license")


@admin.register(SalesRepCalendarProfile)
class SalesRepCalendarProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "is_leasing_sales_rep", "calendar_sync_mode", "google_sync_enabled", "updated_at")
    list_filter = ("is_leasing_sales_rep", "calendar_sync_mode", "google_sync_enabled")
    search_fields = ("user__username", "user__email")
