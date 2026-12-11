from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from apps.core.models import AuditLog, StaffModuleAccess, User


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    list_display = (
        "username",
        "email",
        "user_type",
        "is_staff",
        "is_active",
        "pos_driver_id",
        "pos_owner_id",
    )
    list_filter = ("user_type", "is_staff", "is_superuser", "is_active", "groups")
    fieldsets = UserAdmin.fieldsets + (
        (
            "Fleet 2.0 Identity",
            {"fields": ("user_type", "pos_driver_id", "pos_owner_id")},
        ),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        (
            "Fleet 2.0 Identity",
            {"fields": ("user_type", "pos_driver_id", "pos_owner_id")},
        ),
    )


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("timestamp", "actor", "module", "record_id", "action")
    list_filter = ("module", "action")
    search_fields = ("record_id", "module", "actor__username")
    readonly_fields = (
        "actor",
        "timestamp",
        "module",
        "record_id",
        "action",
        "diff_json",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StaffModuleAccess)
class StaffModuleAccessAdmin(admin.ModelAdmin):
    list_display = ("user", "module_key", "granted_by", "created_at")
    list_filter = ("module_key",)
    search_fields = ("user__username", "module_key")
