from django.contrib import admin

from apps.tolls.models import TollReconciliation, TollSettings


@admin.register(TollSettings)
class TollSettingsAdmin(admin.ModelAdmin):
    list_display = ("id", "lookback_days", "updated_by", "updated_at")


@admin.register(TollReconciliation)
class TollReconciliationAdmin(admin.ModelAdmin):
    list_display = (
        "tag",
        "tag_note",
        "suggested_medallion",
        "toll_amount",
        "post_date",
        "status",
        "still_unassigned_in_bekmans",
    )
    list_filter = ("status", "still_unassigned_in_bekmans", "post_date")
    search_fields = ("tag", "tag_note", "suggested_medallion", "assigned_medallion")
