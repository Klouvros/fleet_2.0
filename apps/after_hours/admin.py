from django.contrib import admin

from apps.after_hours.models import AfterHoursCallLog, AfterHoursSettings


@admin.register(AfterHoursSettings)
class AfterHoursSettingsAdmin(admin.ModelAdmin):
    list_display = ("id", "is_enabled", "retell_agent_id", "updated_at", "updated_by")
    readonly_fields = ("encrypted_retell_api_key", "updated_at", "updated_by")


@admin.register(AfterHoursCallLog)
class AfterHoursCallLogAdmin(admin.ModelAdmin):
    list_display = (
        "retell_call_id",
        "started_at",
        "from_number",
        "category",
        "alert_tier",
        "is_law_enforcement",
        "matched_medallion",
        "status",
    )
    list_filter = ("status", "alert_tier", "is_law_enforcement", "category")
    search_fields = (
        "retell_call_id",
        "from_number",
        "callback_phone",
        "caller_name",
        "matched_medallion",
        "medallion_reported",
        "hack_license",
    )
    readonly_fields = ("created_at", "updated_at")
