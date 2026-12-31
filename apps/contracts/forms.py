import hashlib

from django import forms
from django.utils import timezone

from apps.contracts.models import (
    ContractAlertSettings,
    ContractDocument,
    OwnerContract,
)
from apps.contracts.permissions import user_is_contract_admin


def get_active_owner_contract(pos_owner_id: int) -> OwnerContract | None:
    """Return the owner's latest non-terminated contract (preferring EXECUTED over EXPIRED)."""
    return (
        OwnerContract.objects.filter(pos_owner_id=pos_owner_id)
        .exclude(status=OwnerContract.Status.TERMINATED)
        .order_by("status", "-updated_at", "-id")
        .first()
    )


class ContractUploadForm(forms.Form):
    pos_owner_id = forms.IntegerField(min_value=1)
    doc_type = forms.ChoiceField(
        choices=ContractDocument.DocType.choices,
        initial=ContractDocument.DocType.NEW,
    )
    pdf_file = forms.FileField()
    status = forms.ChoiceField(
        choices=OwnerContract.Status.choices,
        initial=OwnerContract.Status.EXECUTED,
        required=False,
    )
    counterparty_name = forms.CharField(max_length=150, required=False)
    officer_name = forms.CharField(max_length=100, required=False)
    counterparty_email = forms.EmailField(required=False)
    counterparty_phone = forms.CharField(max_length=30, required=False)
    effective_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    expiration_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    auto_renew = forms.BooleanField(required=False, initial=True)
    renewal_term_months = forms.IntegerField(min_value=1, max_value=120, initial=12, required=False)
    notice_days = forms.IntegerField(min_value=0, max_value=365, initial=60, required=False)
    auto_email_enabled = forms.BooleanField(required=False, initial=False)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    allow_older_date = forms.BooleanField(required=False)

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        self._file_sha256: str | None = None
        super().__init__(*args, **kwargs)

    def clean_pdf_file(self):
        pdf_file = self.cleaned_data.get("pdf_file")
        if not pdf_file:
            raise forms.ValidationError("A PDF file is required.")

        filename = (pdf_file.name or "").strip()
        if not filename.lower().endswith(".pdf"):
            raise forms.ValidationError("Uploaded file must have a .pdf extension.")

        # Validate %PDF magic bytes
        pdf_file.seek(0)
        header = pdf_file.read(4)
        if header != b"%PDF":
            pdf_file.seek(0)
            raise forms.ValidationError(
                "Invalid PDF file: file header must begin with %PDF magic bytes."
            )

        # Compute SHA-256 and rewind stream to prevent 0-byte saves
        pdf_file.seek(0)
        hasher = hashlib.sha256()
        for chunk in pdf_file.chunks():
            hasher.update(chunk)
        pdf_file.seek(0)

        digest = hasher.hexdigest()
        if ContractDocument.objects.filter(file_sha256=digest).exists():
            raise forms.ValidationError(
                "Duplicate PDF detected: an identical document (matching SHA-256) already exists."
            )

        self._file_sha256 = digest
        return pdf_file

    def clean(self):
        cleaned = super().clean()
        if self._file_sha256:
            cleaned["file_sha256"] = self._file_sha256

        pos_owner_id = cleaned.get("pos_owner_id")
        doc_type = cleaned.get("doc_type")
        status = cleaned.get("status") or OwnerContract.Status.EXECUTED
        effective_date = cleaned.get("effective_date")
        expiration_date = cleaned.get("expiration_date")
        allow_older_date = bool(cleaned.get("allow_older_date"))

        existing = (
            get_active_owner_contract(pos_owner_id)
            if pos_owner_id is not None
            else None
        )
        cleaned["existing_contract"] = existing

        if doc_type == ContractDocument.DocType.ADDENDUM:
            if not existing:
                self.add_error(
                    "doc_type",
                    "An Addendum requires an existing active OwnerContract for this owner.",
                )
                return cleaned

            cleaned["doc_effective_date"] = effective_date or timezone.localdate()
            cleaned["doc_expiration_date"] = existing.expiration_date
            cleaned["status"] = existing.status
            if not cleaned.get("counterparty_name"):
                cleaned["counterparty_name"] = existing.counterparty_name
            if not cleaned.get("counterparty_email"):
                cleaned["counterparty_email"] = existing.counterparty_email
            return cleaned

        if doc_type == ContractDocument.DocType.TERMINATION:
            if not existing:
                self.add_error(
                    "doc_type",
                    "A Termination requires an existing active OwnerContract for this owner.",
                )
                return cleaned

            effective_date = effective_date or existing.effective_date
            expiration_date = expiration_date or existing.expiration_date
            if expiration_date < effective_date:
                self.add_error(
                    "expiration_date",
                    "For Termination documents, expiration date must be on or after effective date.",
                )

            cleaned["effective_date"] = effective_date
            cleaned["expiration_date"] = expiration_date
            cleaned["doc_effective_date"] = effective_date
            cleaned["doc_expiration_date"] = expiration_date
            cleaned["status"] = OwnerContract.Status.TERMINATED
            cleaned["auto_email_enabled"] = False
            if not cleaned.get("counterparty_name"):
                cleaned["counterparty_name"] = existing.counterparty_name
            if not cleaned.get("counterparty_email"):
                cleaned["counterparty_email"] = existing.counterparty_email
            if cleaned.get("notice_days") is None:
                cleaned["notice_days"] = existing.notice_days
            if cleaned.get("renewal_term_months") is None:
                cleaned["renewal_term_months"] = existing.renewal_term_months
            return cleaned

        # NEW or RENEWAL validation
        cleaned["status"] = status
        if doc_type == ContractDocument.DocType.RENEWAL and not existing:
            self.add_error(
                "doc_type",
                "A Renewal requires an existing active OwnerContract. Use NEW to create one.",
            )
            return cleaned

        if not cleaned.get("counterparty_name"):
            self.add_error("counterparty_name", "Counterparty / Owner name is required.")
        if not cleaned.get("counterparty_email"):
            self.add_error("counterparty_email", "Counterparty email is required.")
        if cleaned.get("notice_days") is None:
            cleaned["notice_days"] = 60
        if cleaned.get("renewal_term_months") is None:
            cleaned["renewal_term_months"] = 12

        if not effective_date:
            self.add_error("effective_date", "Effective date is required.")
        if not expiration_date:
            self.add_error("expiration_date", "Expiration date is required.")
        if effective_date and expiration_date and expiration_date <= effective_date:
            self.add_error(
                "expiration_date",
                "Expiration date must be strictly after effective date.",
            )

        # Backfill date guard when submitting an older effective_date against an existing contract
        if existing and effective_date and effective_date < existing.effective_date:
            if not allow_older_date:
                self.add_error(
                    "effective_date",
                    f"Effective date ({effective_date}) is older than the existing contract's "
                    f"effective date ({existing.effective_date}). Admin backfill override is required.",
                )
            elif not user_is_contract_admin(self.user):
                self.add_error(
                    "allow_older_date",
                    "Only Admin users may use the older-date backfill override.",
                )

        cleaned["doc_effective_date"] = effective_date
        cleaned["doc_expiration_date"] = expiration_date
        return cleaned


_CONTRACT_SETTINGS_INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm "
    "focus:outline-none focus:ring-2 focus:ring-slate-900"
)
_CONTRACT_SETTINGS_CHECKBOX_CSS = (
    "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"
)


class ContractAlertSettingsForm(forms.ModelForm):
    class Meta:
        model = ContractAlertSettings
        fields = [
            "ops_emails",
            "mgmt_emails",
            "mgmt_sms_numbers",
            "urgent_window_days",
            "review_window_days",
            "monday_heartbeat_enabled",
            "sms_alerts_enabled",
        ]
        widgets = {
            "ops_emails": forms.Textarea(
                attrs={
                    "class": _CONTRACT_SETTINGS_INPUT_CSS,
                    "rows": 2,
                    "placeholder": "ops@company.com, contracts@company.com",
                }
            ),
            "mgmt_emails": forms.Textarea(
                attrs={
                    "class": _CONTRACT_SETTINGS_INPUT_CSS,
                    "rows": 2,
                    "placeholder": "exec@company.com",
                }
            ),
            "mgmt_sms_numbers": forms.Textarea(
                attrs={
                    "class": _CONTRACT_SETTINGS_INPUT_CSS + " font-mono",
                    "rows": 2,
                    "placeholder": "+19175550101, +17185550102",
                }
            ),
            "urgent_window_days": forms.NumberInput(
                attrs={"class": _CONTRACT_SETTINGS_INPUT_CSS, "min": 1, "max": 90}
            ),
            "review_window_days": forms.NumberInput(
                attrs={"class": _CONTRACT_SETTINGS_INPUT_CSS, "min": 1, "max": 365}
            ),
            "monday_heartbeat_enabled": forms.CheckboxInput(
                attrs={"class": _CONTRACT_SETTINGS_CHECKBOX_CSS}
            ),
            "sms_alerts_enabled": forms.CheckboxInput(
                attrs={"class": _CONTRACT_SETTINGS_CHECKBOX_CSS}
            ),
        }

    def clean(self):
        cleaned = super().clean()
        urgent = int(cleaned.get("urgent_window_days") or 14)
        review = int(cleaned.get("review_window_days") or 60)
        if urgent < 1 or urgent > 90:
            self.add_error("urgent_window_days", "Urgent window must be between 1 and 90 days.")
        if review < urgent or review > 365:
            self.add_error(
                "review_window_days",
                "Review window must be >= Urgent window and <= 365 days.",
            )
        return cleaned
