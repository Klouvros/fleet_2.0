from django.contrib import admin

from apps.driver_requests.models import (
    CurbApiSettings,
    CurbFleetReconciliation,
    CurbFleetSyncRun,
    DriverChangeItem,
    DriverChangeRequest,
)


class DriverChangeItemInline(admin.TabularInline):
    model = DriverChangeItem
    extra = 0


@admin.register(DriverChangeRequest)
class DriverChangeRequestAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "medallion_no",
        "request_type",
        "add_timing",
        "remove_timing",
        "mvr_payment_status",
        "bekmans_done",
        "bekmans_override",
        "curb_done",
        "curb_override",
        "charged_done",
        "ins_done",
        "completed_at",
        "is_cancelled",
    )
    list_filter = (
        "request_type",
        "is_cancelled",
        "bekmans_done",
        "bekmans_override",
        "curb_done",
        "curb_override",
        "charged_done",
        "ins_done",
    )
    search_fields = ("medallion_no", "notes", "items__hack_license", "items__driver_name_snapshot")
    inlines = [DriverChangeItemInline]


@admin.register(DriverChangeItem)
class DriverChangeItemAdmin(admin.ModelAdmin):
    list_display = (
        "request",
        "action",
        "hack_license",
        "driver_name_snapshot",
        "has_bekmans_profile_snapshot",
        "current_medallion_snapshot",
    )
    list_filter = ("action", "has_bekmans_profile_snapshot")
    search_fields = ("hack_license", "driver_name_snapshot", "request__medallion_no")


@admin.register(CurbApiSettings)
class CurbApiSettingsAdmin(admin.ModelAdmin):
    list_display = ("is_enabled", "endpoint_url", "user_id", "merchant", "updated_at", "updated_by")
    exclude = ("encrypted_password",)


@admin.register(CurbFleetReconciliation)
class CurbFleetReconciliationAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "is_in_active_scope",
        "status",
        "mismatch_type",
        "is_excluded",
        "last_checked_at",
        "first_mismatched_at",
    )
    list_filter = ("status", "mismatch_type", "is_in_active_scope", "is_excluded")
    search_fields = ("medallion_no", "curb_error", "exclude_reason")


@admin.register(CurbFleetSyncRun)
class CurbFleetSyncRunAdmin(admin.ModelAdmin):
    list_display = (
        "started_at",
        "run_scope",
        "status",
        "total_medallions",
        "matched_count",
        "mismatch_count",
        "error_count",
        "duration_seconds",
    )
    list_filter = ("run_scope", "status")
