from django.contrib import admin

from apps.check_ins.models import (
    CheckInAssignee,
    CheckInRecord,
    CheckInSlackLog,
    SlackCheckInSettings,
)


@admin.register(SlackCheckInSettings)
class SlackCheckInSettingsAdmin(admin.ModelAdmin):
    list_display = ("channel_label", "is_enabled", "has_webhook_url", "updated_at", "updated_by")
    exclude = ("encrypted_webhook_url",)
    readonly_fields = ("updated_at", "updated_by")

    def has_add_permission(self, request):
        return not SlackCheckInSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CheckInAssignee)
class CheckInAssigneeAdmin(admin.ModelAdmin):
    list_display = ("name", "is_group", "slack_user_ids", "member_labels", "is_active", "sort_order")
    list_filter = ("is_group", "is_active")
    search_fields = ("name", "slack_user_ids", "member_labels")


@admin.register(CheckInRecord)
class CheckInRecordAdmin(admin.ModelAdmin):
    list_display = (
        "checked_in_at",
        "visitor_name",
        "hack_license",
        "medallion_no",
        "relationship",
        "assigned_to",
        "serviced",
        "last_slack_status",
    )
    list_filter = ("serviced", "relationship", "assigned_to", "last_slack_status")
    search_fields = ("visitor_name", "hack_license", "medallion_no", "reason_for_visit", "phone")


@admin.register(CheckInSlackLog)
class CheckInSlackLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "assignee_name", "status", "error_message")
    list_filter = ("status",)
    readonly_fields = (
        "check_in",
        "assignee_name",
        "status",
        "payload_preview",
        "error_message",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
