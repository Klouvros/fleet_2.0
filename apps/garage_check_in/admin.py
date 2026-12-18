from django.contrib import admin

from apps.garage_check_in.models import (
    GarageCheckInRecord,
    GarageCheckInSettings,
    GarageMechanic,
)


@admin.register(GarageCheckInSettings)
class GarageCheckInSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "high_installments_threshold",
        "high_balance_threshold",
        "flag_expired_state_inspection",
        "updated_at",
        "updated_by",
    )
    readonly_fields = ("updated_at", "updated_by")

    def has_add_permission(self, request):
        return not GarageCheckInSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GarageMechanic)
class GarageMechanicAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "sort_order")
    list_filter = ("is_active",)
    search_fields = ("name",)


@admin.register(GarageCheckInRecord)
class GarageCheckInRecordAdmin(admin.ModelAdmin):
    list_display = (
        "checked_in_at",
        "medallion_no",
        "reason",
        "mechanic",
        "lease_type_snapshot",
        "installments_snapshot",
        "driver_balance_snapshot",
        "checked_out",
    )
    list_filter = (
        "checked_out",
        "reason",
        "mechanic",
        "flag_expired_tlc",
        "flag_expired_mile_run",
        "flag_expired_state",
        "flag_high_installments",
        "flag_high_balance",
    )
    search_fields = (
        "medallion_no",
        "issue_description",
        "driver_name_snapshot",
        "hack_license_snapshot",
        "external_repair_id",
    )
