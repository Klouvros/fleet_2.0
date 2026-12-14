from django.contrib import admin

from apps.tif.models import (
    TifDailyTripCount,
    TifEnrollment,
    TifPayment,
    TifQuarterRecord,
    TifSettings,
)


@admin.register(TifSettings)
class TifSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "wav_model_keywords",
        "auto_create_on_hack_up",
        "app_email_enabled",
        "default_hack_up_amount",
        "default_quarterly_rate",
        "trip_threshold",
        "forecast_fleet_scope",
        "updated_at",
    )


@admin.register(TifEnrollment)
class TifEnrollmentAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "vehicle_model",
        "status",
        "initial_hack_up_date",
        "expiration_date",
        "hack_up_paid_amount",
        "expected_quarterly_rate",
    )
    list_filter = ("status",)
    search_fields = ("medallion_no", "vin", "vehicle_model", "notes")


@admin.register(TifQuarterRecord)
class TifQuarterRecordAdmin(admin.ModelAdmin):
    list_display = (
        "enrollment",
        "quarter_number",
        "year",
        "quarter",
        "status",
        "curb_trip_count",
        "trip_count_override",
        "paid_amount",
    )
    list_filter = ("year", "quarter", "status")
    search_fields = ("enrollment__medallion_no", "notes")


@admin.register(TifPayment)
class TifPaymentAdmin(admin.ModelAdmin):
    list_display = (
        "payment_date",
        "medallion_no",
        "payment_type",
        "quarter_year",
        "quarter_num",
        "amount",
        "bank_reference",
    )
    list_filter = ("payment_type", "quarter_year", "quarter_num")
    search_fields = ("medallion_no", "bank_reference", "notes")


@admin.register(TifDailyTripCount)
class TifDailyTripCountAdmin(admin.ModelAdmin):
    list_display = ("medallion_no", "trip_date", "trip_count", "synced_at")
    search_fields = ("medallion_no",)
