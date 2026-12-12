from django.contrib import admin

from apps.hack_ups.models import HackUpVehicle


@admin.register(HackUpVehicle)
class HackUpVehicleAdmin(admin.ModelAdmin):
    list_display = (
        "agent",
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
    list_filter = ("agent", "hack_type", "vehicle_type", "hack_up", "reserved", "leased")
    search_fields = ("medallion_no", "vin", "old_med", "reserved_tlc_license", "notes")
