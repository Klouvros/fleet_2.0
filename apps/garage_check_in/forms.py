from decimal import Decimal

from django import forms

from apps.garage_check_in.models import (
    GarageCheckInRecord,
    GarageCheckInSettings,
    GarageMechanic,
)
from apps.garage_check_in.services import normalize_medallion_input


class GarageCheckInCreateForm(forms.ModelForm):
    is_accident = forms.ChoiceField(
        required=False,
        choices=(
            ("", "Not Specified"),
            ("yes", "Yes (Accident)"),
            ("no", "No"),
        ),
    )

    class Meta:
        model = GarageCheckInRecord
        fields = [
            "medallion_no",
            "reason",
            "issue_description",
            "mechanic",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mechanic"].queryset = GarageMechanic.objects.filter(is_active=True)
        self.fields["mechanic"].required = False
        self.fields["issue_description"].required = False

    def clean_medallion_no(self):
        cleaned = normalize_medallion_input(self.cleaned_data.get("medallion_no"))
        if not cleaned:
            raise forms.ValidationError("Enter a Medallion #.")
        return cleaned

    def clean_is_accident(self):
        val = (self.cleaned_data.get("is_accident") or "").strip().lower()
        if val in ("yes", "true", "1"):
            return True
        if val in ("no", "false", "0"):
            return False
        return None

    def clean(self):
        cleaned = super().clean()
        reason = cleaned.get("reason")
        if reason != GarageCheckInRecord.Reason.BODY_WORK:
            cleaned["is_accident"] = None
        if reason == GarageCheckInRecord.Reason.RETURN and not cleaned.get("issue_description"):
            cleaned["issue_description"] = ""
        return cleaned

    def save(self, commit=True):
        instance: GarageCheckInRecord = super().save(commit=False)
        instance.is_accident = self.cleaned_data.get("is_accident")
        if commit:
            instance.save()
        return instance


class GarageCheckInSettingsForm(forms.ModelForm):
    class Meta:
        model = GarageCheckInSettings
        fields = [
            "high_installments_threshold",
            "high_balance_threshold",
            "wkly_history_duration_hours",
            "flag_expired_state_inspection",
        ]

    def clean_high_installments_threshold(self):
        val = self.cleaned_data.get("high_installments_threshold")
        if val is None or val < Decimal("0.00"):
            raise forms.ValidationError("Threshold must be $0.00 or greater.")
        return val.quantize(Decimal("0.01"))

    def clean_high_balance_threshold(self):
        val = self.cleaned_data.get("high_balance_threshold")
        if val is None or val < Decimal("0.00"):
            raise forms.ValidationError("Threshold must be $0.00 or greater.")
        return val.quantize(Decimal("0.01"))

    def clean_wkly_history_duration_hours(self):
        val = self.cleaned_data.get("wkly_history_duration_hours")
        if val is None or val < Decimal("0.00"):
            raise forms.ValidationError("WKLY history duration threshold must be 0 or greater.")
        return val.quantize(Decimal("0.01"))


class GarageMechanicForm(forms.ModelForm):
    class Meta:
        model = GarageMechanic
        fields = ["name", "is_active", "sort_order"]

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Mechanic name is required.")
        return name
