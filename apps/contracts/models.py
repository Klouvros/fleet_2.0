import calendar
from datetime import date, timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import AuditLog


def add_months(d: date, months: int) -> date:
    """Add calendar months to a date, clamping end-of-month dates cleanly (stdlib only)."""
    total_months = (d.year * 12 + (d.month - 1)) + int(months)
    year = total_months // 12
    month = (total_months % 12) + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def contract_document_upload_path(instance: "ContractDocument", filename: str) -> str:
    """Store contract PDFs under contracts/owner_{pos_owner_id}/{YYYY-MM-DD}_{doc_type}_v{version}.pdf."""
    owner_id = instance.contract.pos_owner_id
    doc_date = instance.effective_date or timezone.localdate()
    date_str = doc_date.strftime("%Y-%m-%d")
    return f"contracts/owner_{owner_id}/{date_str}_{instance.doc_type}_v{instance.version_number}.pdf"


class OwnerContract(models.Model):
    class Status(models.TextChoices):
        EXECUTED = "EXECUTED", "Executed"
        EXPIRED = "EXPIRED", "Expired"
        TERMINATED = "TERMINATED", "Terminated"

    # Logical link to pos_mirror.pos_owners.owner_id (no cross-schema PostgreSQL FK)
    pos_owner_id = models.IntegerField(db_index=True)
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.EXECUTED,
    )
    counterparty_name = models.CharField(max_length=150)
    officer_name = models.CharField(max_length=100, blank=True, default="")
    counterparty_email = models.EmailField()
    counterparty_phone = models.CharField(max_length=30, blank=True, default="")
    effective_date = models.DateField()
    expiration_date = models.DateField(db_index=True)
    auto_renew = models.BooleanField(default=True)
    renewal_term_months = models.PositiveSmallIntegerField(default=12)
    notice_days = models.PositiveSmallIntegerField(default=60)
    notice_cutoff_date = models.DateField(db_index=True, editable=False)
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
        ordering = ["notice_cutoff_date", "counterparty_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["pos_owner_id"],
                condition=Q(status="EXECUTED"),
                name="uniq_executed_contract_per_owner",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.expiration_date is not None:
            self.notice_cutoff_date = self.expiration_date - timedelta(days=int(self.notice_days or 0))
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                fields = set(update_fields)
                if "expiration_date" in fields or "notice_days" in fields:
                    fields.add("notice_cutoff_date")
                    kwargs["update_fields"] = list(fields)
        super().save(*args, **kwargs)

    def advance_auto_renewal_if_due(
        self,
        as_of: date | None = None,
        *,
        actor=None,
    ) -> str | None:
        """
        Roll forward an expired auto-renewing EXECUTED contract until expiration_date >= today,
        or transition a non-auto-renewing expired contract to EXPIRED.
        """
        today = as_of or timezone.localdate()
        if self.status != self.Status.EXECUTED or self.expiration_date >= today:
            return None

        if self.auto_renew:
            old_expiration = self.expiration_date
            old_cutoff = self.notice_cutoff_date
            term_months = max(1, int(self.renewal_term_months or 12))
            cycles = 0
            while self.expiration_date < today:
                self.expiration_date = add_months(self.expiration_date, term_months)
                cycles += 1
            self.save(update_fields=["expiration_date", "notice_cutoff_date", "updated_at"])
            AuditLog.objects.create(
                actor=actor,
                module="contracts",
                record_id=str(self.pos_owner_id),
                action="CONTRACT_AUTO_RENEWED",
                diff_json={
                    "contract_id": self.id,
                    "cycles_advanced": cycles,
                    "renewal_term_months": term_months,
                    "expiration_date": {
                        "old": old_expiration.isoformat(),
                        "new": self.expiration_date.isoformat(),
                    },
                    "notice_cutoff_date": {
                        "old": old_cutoff.isoformat(),
                        "new": self.notice_cutoff_date.isoformat(),
                    },
                },
            )
            return "CONTRACT_AUTO_RENEWED"

        old_status = self.status
        old_auto_email = self.auto_email_enabled
        self.status = self.Status.EXPIRED
        self.auto_email_enabled = False
        self.save(update_fields=["status", "auto_email_enabled", "updated_at"])
        AuditLog.objects.create(
            actor=actor,
            module="contracts",
            record_id=str(self.pos_owner_id),
            action="CONTRACT_EXPIRED",
            diff_json={
                "contract_id": self.id,
                "status": {"old": old_status, "new": self.status},
                "auto_email_enabled": {"old": old_auto_email, "new": False},
                "expiration_date": self.expiration_date.isoformat(),
            },
        )
        return "CONTRACT_EXPIRED"

    @property
    def days_to_cutoff(self) -> int:
        return (self.notice_cutoff_date - timezone.localdate()).days

    @property
    def is_in_auto_renew_window(self) -> bool:
        today = timezone.localdate()
        return (
            self.status == self.Status.EXECUTED
            and self.auto_renew
            and self.notice_cutoff_date < today <= self.expiration_date
        )

    @property
    def urgency_level(self) -> str:
        if self.status in (self.Status.EXPIRED, self.Status.TERMINATED):
            return "inactive"
        if self.is_in_auto_renew_window:
            return "auto_renewing"
        days = self.days_to_cutoff
        if days <= 14:
            return "urgent"
        if days <= 60:
            return "review"
        return "safe"

    def __str__(self) -> str:
        return f"Owner {self.pos_owner_id} - {self.counterparty_name} ({self.status})"


class ContractDocument(models.Model):
    class DocType(models.TextChoices):
        NEW = "NEW", "New"
        RENEWAL = "RENEWAL", "Renewal"
        ADDENDUM = "ADDENDUM", "Addendum"
        TERMINATION = "TERMINATION", "Termination"

    contract = models.ForeignKey(
        OwnerContract,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    version_number = models.PositiveIntegerField()
    doc_type = models.CharField(max_length=15, choices=DocType.choices)
    pdf_file = models.FileField(upload_to=contract_document_upload_path)
    file_sha256 = models.CharField(max_length=64, unique=True, db_index=True)
    effective_date = models.DateField()
    expiration_date = models.DateField()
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
        return f"Owner {self.contract.pos_owner_id} v{self.version_number} ({self.doc_type})"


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
        OwnerContract,
        on_delete=models.CASCADE,
        related_name="alert_logs",
    )
    document_id = models.IntegerField(db_index=True)
    cycle_expiration_date = models.DateField(db_index=True)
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
                fields=["contract", "milestone", "channel", "recipient", "cycle_expiration_date"],
                condition=Q(delivery_status="SENT"),
                name="uniq_contract_alert_sent_per_cycle",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Owner {self.contract.pos_owner_id} {self.milestone} "
            f"({self.cycle_expiration_date}) [{self.channel}] -> {self.recipient} ({self.delivery_status})"
        )


class OwnerContractExemption(models.Model):
    """Marks a POS owner as exempt from requiring a management contract (e.g. Executive)."""

    pos_owner_id = models.IntegerField(unique=True)
    reason = models.CharField(
        max_length=120,
        default="Executive / No Contract Required",
    )
    exempted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="contract_exemptions",
    )
    exempted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-exempted_at", "pos_owner_id"]

    def __str__(self) -> str:
        return f"Owner #{self.pos_owner_id} Exempt ({self.reason})"


def _split_recipient_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in str(raw).replace(";", ",").replace("\n", ",").split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


class ContractAlertSettings(models.Model):
    """
    Singleton (pk=1) Admin-managed Medallion Owner Contract alert recipients & windows.
    Stores ZERO API keys/secrets (SMS routes via apps/sms/ JustCallSettings; email via Gmail REST API).
    """

    ops_emails = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline-separated Operations email recipients for contract alerts (falls back to CONTRACTS_OPS_EMAILS env if blank).",
    )
    mgmt_emails = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline-separated Management email recipients for urgent alerts & Monday heartbeat (falls back to CONTRACTS_MGMT_EMAILS env if blank).",
    )
    mgmt_sms_numbers = models.TextField(
        blank=True,
        default="",
        help_text="Comma or newline-separated Management SMS numbers for urgent alerts (falls back to CONTRACTS_MGMT_SMS_NUMBERS env if blank).",
    )
    urgent_window_days = models.PositiveSmallIntegerField(default=14)
    review_window_days = models.PositiveSmallIntegerField(default=60)
    monday_heartbeat_enabled = models.BooleanField(default=True)
    sms_alerts_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Contract Alert Settings"
        verbose_name_plural = "Contract Alert Settings"

    @classmethod
    def get_solo(cls) -> "ContractAlertSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def get_ops_email_list(self) -> list[str]:
        db_vals = _split_recipient_list(self.ops_emails)
        if db_vals:
            return db_vals
        return list(getattr(settings, "CONTRACTS_OPS_EMAILS", []) or [])

    def get_mgmt_email_list(self) -> list[str]:
        db_vals = _split_recipient_list(self.mgmt_emails)
        if db_vals:
            return db_vals
        return list(getattr(settings, "CONTRACTS_MGMT_EMAILS", []) or [])

    def get_mgmt_sms_list(self) -> list[str]:
        db_vals = _split_recipient_list(self.mgmt_sms_numbers)
        if db_vals:
            return db_vals
        return list(getattr(settings, "CONTRACTS_MGMT_SMS_NUMBERS", []) or [])

    def save(self, *args, **kwargs):
        self.pk = 1
        self.urgent_window_days = max(1, min(90, int(self.urgent_window_days or 14)))
        self.review_window_days = max(
            self.urgent_window_days,
            min(365, int(self.review_window_days or 60)),
        )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return "Contract Alert Settings"
