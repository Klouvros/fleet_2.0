import hashlib
from decimal import Decimal

from django import forms
from django.utils import timezone

from apps.contracts.models import ContractDocument, MedallionContract
from apps.contracts.permissions import user_is_contract_admin


class ContractUploadForm(forms.Form):
    medallion_no = forms.CharField(max_length=20)
    pos_owner_id = forms.IntegerField(required=False)
    doc_type = forms.ChoiceField(
        choices=ContractDocument.DocType.choices,
        initial=ContractDocument.DocType.NEW,
    )
    pdf_file = forms.FileField()
    status = forms.ChoiceField(
        choices=MedallionContract.Status.choices,
        initial=MedallionContract.Status.DRAFT,
        required=False,
    )
    signed_confirmed = forms.BooleanField(required=False)
    counterparty_name = forms.CharField(max_length=150, required=False)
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
    monthly_fee = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
    )
    auto_email_enabled = forms.BooleanField(required=False, initial=False)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    allow_older_date = forms.BooleanField(required=False)

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        self._file_sha256: str | None = None
        super().__init__(*args, **kwargs)

    def clean_medallion_no(self) -> str:
        value = (self.cleaned_data.get("medallion_no") or "").strip().upper()
        if not value:
            raise forms.ValidationError("Medallion number is required.")
        return value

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

        medallion_no = cleaned.get("medallion_no")
        doc_type = cleaned.get("doc_type")
        status = cleaned.get("status") or MedallionContract.Status.DRAFT
        signed_confirmed = bool(cleaned.get("signed_confirmed"))
        effective_date = cleaned.get("effective_date")
        expiration_date = cleaned.get("expiration_date")
        allow_older_date = bool(cleaned.get("allow_older_date"))

        existing = (
            MedallionContract.objects.filter(medallion_no=medallion_no).first()
            if medallion_no
            else None
        )
        cleaned["existing_contract"] = existing

        if doc_type == ContractDocument.DocType.ADDENDUM:
            if not existing:
                self.add_error(
                    "doc_type",
                    "An Addendum requires an existing MedallionContract for this medallion.",
                )
                return cleaned

            # Addendum inherits master dates on ContractDocument; master contract dates stay untouched
            cleaned["doc_effective_date"] = effective_date or timezone.localdate()
            cleaned["doc_expiration_date"] = existing.expiration_date
            cleaned["status"] = existing.status
            if not cleaned.get("counterparty_name"):
                cleaned["counterparty_name"] = existing.counterparty_name
            if not cleaned.get("counterparty_email"):
                cleaned["counterparty_email"] = existing.counterparty_email
            if cleaned.get("monthly_fee") is None:
                cleaned["monthly_fee"] = existing.monthly_fee
            return cleaned

        if doc_type == ContractDocument.DocType.TERMINATION:
            if not existing:
                self.add_error(
                    "doc_type",
                    "A Termination requires an existing MedallionContract for this medallion.",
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
            cleaned["status"] = MedallionContract.Status.TERMINATED
            cleaned["auto_email_enabled"] = False
            if not cleaned.get("counterparty_name"):
                cleaned["counterparty_name"] = existing.counterparty_name
            if not cleaned.get("counterparty_email"):
                cleaned["counterparty_email"] = existing.counterparty_email
            if cleaned.get("monthly_fee") is None:
                cleaned["monthly_fee"] = existing.monthly_fee
            if cleaned.get("notice_days") is None:
                cleaned["notice_days"] = existing.notice_days
            if cleaned.get("renewal_term_months") is None:
                cleaned["renewal_term_months"] = existing.renewal_term_months
            return cleaned

        # NEW or RENEWAL validation
        cleaned["status"] = status
        if not cleaned.get("counterparty_name"):
            self.add_error("counterparty_name", "Counterparty name is required.")
        if not cleaned.get("counterparty_email"):
            self.add_error("counterparty_email", "Counterparty email is required.")
        if cleaned.get("monthly_fee") is None:
            self.add_error("monthly_fee", "Monthly fee is required.")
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

        if status == MedallionContract.Status.EXECUTED and not signed_confirmed:
            self.add_error(
                "signed_confirmed",
                "You must confirm the contract is signed before marking status as EXECUTED.",
            )

        # Backfill date guard when updating an existing contract with an older effective_date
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
