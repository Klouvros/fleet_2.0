from django.contrib import admin

from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings


@admin.register(StatementSettings)
class StatementSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "shadow_mode_enabled",
        "shadow_recipient_email",
        "auto_send_enabled",
        "auto_send_hour_et",
        "auto_send_cutoff_date",
        "batch_size_per_tick",
        "updated_at",
    )


@admin.register(StatementRecord)
class StatementRecordAdmin(admin.ModelAdmin):
    list_display = (
        "receipt_id",
        "receipt_date",
        "medallion_no",
        "primary_driver_name",
        "cc_earnings_total",
        "total_charges",
        "payment_amount",
        "reconciliation_status",
        "driver_count",
    )
    list_filter = ("reconciliation_status", "receipt_date")
    search_fields = ("receipt_id", "medallion_no", "primary_driver_name", "primary_driver_hack")


@admin.register(StatementDelivery)
class StatementDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "statement",
        "driver_id",
        "driver_name",
        "recipient_role",
        "recipient_email",
        "status",
        "is_shadow",
        "sent_at",
    )
    list_filter = ("recipient_role", "status", "is_shadow")
    search_fields = ("driver_name", "driver_hack", "recipient_email", "gmail_message_id")
