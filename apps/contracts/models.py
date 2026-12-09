from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


def contract_document_upload_path(instance: "ContractDocument", filename: str) -> str:
    """Store contract PDFs under contracts/{medallion_no}/{YYYY-MM-DD}_{doc_type}_v{version}.pdf."""
    medallion_no = instance.contract.medallion_no.strip().upper().replace("/", "_").replace("\\", "_")
    doc_date = instance.effective_date or timezone.localdate()
    date_str = doc_date.strftime("%Y-%m-%d")
    return f"contracts/{medallion_no}/{date_str}_{instance.doc_type}_v{instance.version_number}.pdf"


class MedallionContract(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SENT = "SENT", "Sent"
        EXECUTED = "EXECUTED", "Executed"
        EXPIRED = "EXPIRED", "Expired"
        TERMINATED = "TERMINATED", "Terminated"

    # Logical link to pos_mirror.pos_medallions (no cross-schema PostgreSQL FK)
    medallion_no = models.CharField(max_length=20, unique=True, db_index=True)
    pos_owner_id = models.IntegerField(null=True, blank=True, db_index=True)
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    counterparty_name = models.CharField(max_length=150)
    counterparty_email = models.EmailField()
    counterparty_phone = models.CharField(max_length=30, blank=True, default="")
    effective_date = models.DateField()
    expiration_date = models.DateField(db_index=True)
    auto_renew = models.BooleanField(default=True)
    renewal_term_months = models.PositiveSmallIntegerField(default=12)
    notice_days = models.PositiveSmallIntegerField(default=60)
    notice_cutoff_date = models.DateField(db_index=True, editable=False)
    monthly_fee = models.DecimalField(max_digits=10, decimal_places=2)
    auto_email_enabled = models.BooleanField(default=False)
    current_doc = models.ForeignKey(
        "ContractDocument",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    notes = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_contracts",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["notice_cutoff_date", "medallion_no"]

    def save(self, *args, **kwargs):
        if self.medallion_no:
            self.medallion_no = self.medallion_no.strip().upper()
        if self.expiration_date is not None:
            self.notice_cutoff_date = self.expiration_date - timedelta(days=int(self.notice_days or 0))
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                fields = set(update_fields)
                if "expiration_date" in fields or "notice_days" in fields:
                    fields.add("notice_cutoff_date")
                    kwargs["update_fields"] = list(fields)
        super().save(*args, **kwargs)

    @property
    def days_to_cutoff(self) -> int:
        return (self.notice_cutoff_date - timezone.localdate()).days

    @property
    def urgency_level(self) -> str:
        if self.status in (self.Status.EXPIRED, self.Status.TERMINATED):
            return "inactive"
        days = self.days_to_cutoff
        if days <= 14:
            return "urgent"
        if days <= 60:
            return "review"
        return "safe"

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.status})"


class ContractDocument(models.Model):
    class DocType(models.TextChoices):
        NEW = "NEW", "New"
        RENEWAL = "RENEWAL", "Renewal"
        ADDENDUM = "ADDENDUM", "Addendum"
        TERMINATION = "TERMINATION", "Termination"

    contract = models.ForeignKey(
        MedallionContract,
        on_delete=models.PROTECT,
        related_name="documents",
    )
    version_number = models.PositiveIntegerField()
    doc_type = models.CharField(max_length=15, choices=DocType.choices)
    pdf_file = models.FileField(upload_to=contract_document_upload_path)
    file_sha256 = models.CharField(max_length=64, unique=True, db_index=True)
    effective_date = models.DateField()
    expiration_date = models.DateField()
    monthly_fee = models.DecimalField(max_digits=10, decimal_places=2)
    notes = models.TextField(blank=True, default="")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_contract_docs",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "version_number"],
                name="uniq_contract_document_version",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.contract.medallion_no} v{self.version_number} ({self.doc_type})"


class ContractAlertLog(models.Model):
    class Milestone(models.TextChoices):
        M90 = "90D", "90 Days"
        M60 = "60D", "60 Days"
        M30 = "30D", "30 Days"
        M14 = "14D", "14 Days"
        M7 = "7D", "7 Days"
        OVERDUE = "OVERDUE", "Overdue"

    class Channel(models.TextChoices):
        EMAIL = "email", "Email"
        SMS = "sms", "SMS"

    class DeliveryStatus(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        DRY_RUN = "DRY_RUN", "Dry Run"

    contract = models.ForeignKey(
        MedallionContract,
        on_delete=models.CASCADE,
        related_name="alert_logs",
    )
    document_id = models.IntegerField(db_index=True)
    milestone = models.CharField(max_length=15, choices=Milestone.choices)
    channel = models.CharField(max_length=10, choices=Channel.choices)
    recipient = models.CharField(max_length=150)
    delivery_status = models.CharField(
        max_length=15,
        choices=DeliveryStatus.choices,
    )
    error_message = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "document_id", "milestone", "channel", "recipient"],
                condition=Q(delivery_status="SENT"),
                name="uniq_contract_alert_sent",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.contract.medallion_no} {self.milestone} [{self.channel}] -> {self.recipient} ({self.delivery_status})"
