from django.contrib import admin

from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmOpportunity,
    CrmSettings,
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
