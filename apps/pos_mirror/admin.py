from django.contrib import admin

from apps.pos_mirror.models import (
    PosDriver,
    PosDriverBalance,
    PosDriverLiveMetric,
    PosDriverPreset,
    PosMedallion,
    PosOwner,
    PosSavingsTransaction,
    PosSyncHeartbeat,
)


class ReadOnlyPosAdmin(admin.ModelAdmin):
    """Strictly read-only ModelAdmin for unmanaged pos_mirror tables."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PosOwner)
class PosOwnerAdmin(ReadOnlyPosAdmin):
    list_display = (
        "owner_id",
        "owner_name",
        "officer_name",
        "status",
        "tco",
        "corp_email",
        "cell_phone",
        "pos_exp_date",
        "synced_at",
    )
    list_filter = ("status", "sms_enabled")
    search_fields = ("owner_name", "officer_name", "corp_email", "cell_phone", "phone", "a_num")


@admin.register(PosMedallion)
class PosMedallionAdmin(ReadOnlyPosAdmin):
    list_display = (
        "taxi_id",
        "medallion_no",
        "plate",
        "owner_name",
        "company_name",
        "status",
        "dr_manager_lease",
        "tlc_inspection_due",
        "synced_at",
    )
    list_filter = ("status", "wav_accessible")
    search_fields = (
        "medallion_no",
        "plate",
        "vin",
        "owner_name",
        "company_name",
        "owner_email",
    )


@admin.register(PosDriver)
class PosDriverAdmin(ReadOnlyPosAdmin):
    list_display = (
        "driver_id",
        "full_name",
        "hack_license",
        "medallion_no",
        "status_id",
        "balance",
        "synced_at",
    )
    list_filter = ("status_id", "alert", "lease_type_txt")
    search_fields = (
        "first_name",
        "last_name",
        "nickname",
        "email",
        "cell_phone",
        "hack_license",
        "medallion_no",
    )


@admin.register(PosDriverPreset)
class PosDriverPresetAdmin(ReadOnlyPosAdmin):
    list_display = (
        "driver_preset_id",
        "driver_id",
        "expense_type",
        "amount",
        "per_type",
        "amount_left",
        "pause",
        "deleted",
        "synced_at",
    )
    list_filter = ("expense_type", "per_type", "pause", "deleted")
    search_fields = ("expense_type", "per_type", "note")


@admin.register(PosSavingsTransaction)
class PosSavingsTransactionAdmin(ReadOnlyPosAdmin):
    list_display = (
        "id",
        "transaction_date",
        "driver_name",
        "hack_license",
        "amount",
        "receipt_id",
        "synced_at",
    )
    search_fields = ("driver_name", "hack_license", "receipt_id")


@admin.register(PosDriverBalance)
class PosDriverBalanceAdmin(ReadOnlyPosAdmin):
    list_display = (
        "balance_date",
        "medallion_no",
        "driver_name",
        "hack_license",
        "balance",
        "lease_type",
        "synced_at",
    )
    search_fields = ("medallion_no", "driver_name", "hack_license")


@admin.register(PosDriverLiveMetric)
class PosDriverLiveMetricAdmin(ReadOnlyPosAdmin):
    list_display = (
        "hack_license",
        "medallion_no",
        "cc_unsettled_7d",
        "installments_remaining",
        "synced_at",
    )
    search_fields = ("hack_license", "medallion_no")


@admin.register(PosSyncHeartbeat)
class PosSyncHeartbeatAdmin(ReadOnlyPosAdmin):
    list_display = (
        "job_name",
        "status",
        "rows_synced",
        "last_success_at",
    )
    list_filter = ("status",)
    search_fields = ("job_name",)
