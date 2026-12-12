from django.contrib import admin

from apps.hack_ups.models import HackUpVehicle, VehicleModel


@admin.register(VehicleModel)
class VehicleModelAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order", "is_active", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("name",)


@admin.register(HackUpVehicle)
class HackUpVehicleAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "hack_type",
        "vehicle_type",
        "vehicle_year",
        "vehicle_model",
        "vin",
        "tlc_appt_date",
        "hack_up",
        "reserved",
        "leased",
        "updated_at",
    )
    list_filter = ("hack_type", "vehicle_type", "hack_up", "reserved", "leased")
    search_fields = ("medallion_no", "vin", "old_med", "notes")
