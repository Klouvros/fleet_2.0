from django.contrib import admin

from apps.contracts.models import ContractAlertLog, ContractDocument, MedallionContract


@admin.register(MedallionContract)
class MedallionContractAdmin(admin.ModelAdmin):
    list_display = (
        "medallion_no",
        "counterparty_name",
        "status",
        "monthly_fee",
        "effective_date",
        "expiration_date",
        "notice_cutoff_date",
        "auto_email_enabled",
        "updated_at",
    )
    list_filter = ("status", "auto_renew", "auto_email_enabled")
    search_fields = ("medallion_no", "counterparty_name", "counterparty_email")
    readonly_fields = ("notice_cutoff_date", "updated_at")


@admin.register(ContractDocument)
class ContractDocumentAdmin(admin.ModelAdmin):
    """Append-only legal document trail: deletion is disabled in Admin."""

    list_display = (
        "contract",
        "version_number",
        "doc_type",
        "effective_date",
        "expiration_date",
        "monthly_fee",
        "uploaded_by",
        "uploaded_at",
    )
    list_filter = ("doc_type",)
    search_fields = ("contract__medallion_no", "file_sha256")
    readonly_fields = ("file_sha256", "uploaded_by", "uploaded_at")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ContractAlertLog)
class ContractAlertLogAdmin(admin.ModelAdmin):
    """Strictly read-only audit log of contract renewal/escalation notifications."""

    list_display = (
        "sent_at",
        "contract",
        "document_id",
        "milestone",
        "channel",
        "recipient",
        "delivery_status",
    )
    list_filter = ("milestone", "channel", "delivery_status")
    search_fields = ("contract__medallion_no", "recipient", "error_message")
    readonly_fields = (
        "contract",
        "document_id",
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
