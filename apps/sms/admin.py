from django.contrib import admin

from apps.sms.models import (
    JustCallSettings,
    MonthlyOutreachRule,
    OutreachContact,
    SmsAutomationRule,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMediaAsset,
    SmsMessageLog,
    SmsTemplate,
)


@admin.register(JustCallSettings)
class JustCallSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "is_enabled",
        "from_number",
        "pacing_ms",
        "daily_automation_enabled",
        "daily_trigger_hour",
        "last_auto_run_at",
        "updated_at",
    )
    exclude = ("encrypted_api_key", "encrypted_api_secret")


@admin.register(SmsTemplate)
class SmsTemplateAdmin(admin.ModelAdmin):
    list_display = ("title", "updated_at", "updated_by")
    search_fields = ("title", "body")


@admin.register(SmsAutomationRule)
class SmsAutomationRuleAdmin(admin.ModelAdmin):
    list_display = ("title", "rule_type", "days_before", "is_active", "updated_at")
    list_filter = ("rule_type", "is_active")
    search_fields = ("title", "template_body")


@admin.register(SmsBatchJob)
class SmsBatchJobAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "label",
        "source",
        "status",
        "total_count",
        "sent_count",
        "failed_count",
        "skipped_count",
        "created_at",
    )
    list_filter = ("source", "status")


@admin.register(SmsBatchRecipient)
class SmsBatchRecipientAdmin(admin.ModelAdmin):
    list_display = ("job", "medallion_no", "driver_name", "phone", "status", "processed_at")
    list_filter = ("status",)
    search_fields = ("medallion_no", "phone", "driver_name")


@admin.register(SmsMessageLog)
class SmsMessageLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "source", "label", "medallion_no", "driver_name", "phone", "status")
    list_filter = ("source", "status")
    search_fields = ("medallion_no", "phone", "driver_name", "message_body")


@admin.register(SmsMediaAsset)
class SmsMediaAssetAdmin(admin.ModelAdmin):
    list_display = ("token", "original_filename", "content_type", "size_bytes", "uploaded_by", "created_at")
    search_fields = ("original_filename", "token")


@admin.register(OutreachContact)
class OutreachContactAdmin(admin.ModelAdmin):
    list_display = ("name", "role_label", "phone", "email", "is_active", "updated_at")
    list_filter = ("is_active", "role_label")
    search_fields = ("name", "phone", "email", "role_label")


@admin.register(MonthlyOutreachRule)
class MonthlyOutreachRuleAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "channel",
        "days_display",
        "trigger_time",
        "is_active",
        "last_sms_run_at",
        "last_email_run_at",
    )
    list_filter = ("channel", "is_active")
    search_fields = ("title", "sms_body", "email_subject", "email_body")
    filter_horizontal = ("extra_contacts",)
