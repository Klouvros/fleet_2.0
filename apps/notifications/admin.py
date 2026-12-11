from django.contrib import admin

from apps.notifications.models import (
    MedallionRosterSnapshot,
    NotificationDeliveryLog,
    NotificationRule,
    SmtpSettings,
)


@admin.register(SmtpSettings)
class SmtpSettingsAdmin(admin.ModelAdmin):
    list_display = ("transport_mode", "from_email", "service_account_client_email", "host", "master_enabled", "updated_at")
    exclude = ("encrypted_password", "encrypted_service_account_json")


@admin.register(NotificationRule)
class NotificationRuleAdmin(admin.ModelAdmin):
    list_display = ("name", "rule_key", "is_enabled", "last_checked_at", "last_sent_at")
    list_filter = ("is_enabled",)


@admin.register(MedallionRosterSnapshot)
class MedallionRosterSnapshotAdmin(admin.ModelAdmin):
    list_display = ("medallion_no", "owner_name", "plate", "vehicle_summary", "status", "last_seen_at")
    search_fields = ("medallion_no", "owner_name", "plate")


@admin.register(NotificationDeliveryLog)
class NotificationDeliveryLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "rule_key", "status", "recipients", "subject")
    list_filter = ("status", "rule_key")
    readonly_fields = (
        "rule",
        "rule_key",
        "status",
        "recipients",
        "subject",
        "summary",
        "error_message",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
