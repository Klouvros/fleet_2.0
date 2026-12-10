from django.contrib import admin

from apps.contracts.models import (
    ContractAlertLog,
    ContractDocument,
    OwnerContract,
    OwnerContractExemption,
)
from apps.contracts.permissions import user_is_contract_admin


@admin.register(OwnerContract)
class OwnerContractAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "pos_owner_id",
        "counterparty_name",
        "officer_name",
        "status",
        "effective_date",
        "expiration_date",
        "notice_cutoff_date",
        "auto_renew",
        "auto_email_enabled",
        "updated_at",
    )
    list_filter = ("status", "auto_renew", "auto_email_enabled")
    search_fields = ("pos_owner_id", "counterparty_name", "officer_name", "counterparty_email")
    readonly_fields = ("notice_cutoff_date", "updated_at")

    def has_delete_permission(self, request, obj=None):
        return user_is_contract_admin(request.user)


@admin.register(ContractDocument)
class ContractDocumentAdmin(admin.ModelAdmin):
    """Append-only legal document trail: standalone document deletion is disabled in Admin."""

    list_display = (
        "contract",
        "version_number",
        "doc_type",
        "effective_date",
        "expiration_date",
        "uploaded_by",
        "uploaded_at",
    )
    list_filter = ("doc_type",)
    search_fields = ("contract__pos_owner_id", "contract__counterparty_name", "file_sha256")
    readonly_fields = ("file_sha256", "uploaded_by", "uploaded_at")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ContractAlertLog)
class ContractAlertLogAdmin(admin.ModelAdmin):
    """Strictly read-only audit log of contract renewal/escalation notifications."""

    list_display = (
        "sent_at",
        "contract",
        "cycle_expiration_date",
        "milestone",
        "channel",
        "recipient",
        "delivery_status",
    )
    list_filter = ("milestone", "channel", "delivery_status")
    search_fields = ("contract__pos_owner_id", "contract__counterparty_name", "recipient", "error_message")
    readonly_fields = (
        "contract",
        "document_id",
        "cycle_expiration_date",
        "milestone",
        "channel",
        "recipient",
        "delivery_status",
        "error_message",
        "sent_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OwnerContractExemption)
class OwnerContractExemptionAdmin(admin.ModelAdmin):
    list_display = ("pos_owner_id", "reason", "exempted_by", "exempted_at")
    search_fields = ("pos_owner_id", "reason", "exempted_by__username")
    readonly_fields = ("exempted_at",)
