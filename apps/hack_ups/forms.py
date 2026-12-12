from django import forms
from django.utils import timezone

from apps.hack_ups.models import (
    MILESTONE_DEFINITIONS,
    VEHICLE_MODEL_CHOICES,
    HackUpVehicle,
)


class HackUpVehicleForm(forms.ModelForm):
    vehicle_model = forms.ChoiceField(required=False, choices=[])

    class Meta:
        model = HackUpVehicle
        fields = [
            "agent",
            "medallion_no",
            "hack_type",
            "old_med",
            "vehicle_type",
            "vin",
            "vehicle_year",
            "vehicle_model",
            "tlc_appt_date",
            "reserved_tlc_license",
            "notes",
            "ordered",
            "ordered_date",
            "delivered_or_rehack",
            "delivered_or_rehack_date",
            "upholstery",
            "upholstery_date",
            "paint",
            "paint_date",
            "metro",
            "metro_date",
            "camera",
            "camera_date",
            "insured",
            "insured_date",
            "hack_up",
            "hack_up_date",
            "reserved",
            "reserved_date",
            "leased",
            "leased_date",
        ]
        widgets = {
            "tlc_appt_date": forms.DateInput(attrs={"type": "date"}),
            "ordered_date": forms.DateInput(attrs={"type": "date"}),
            "delivered_or_rehack_date": forms.DateInput(attrs={"type": "date"}),
            "upholstery_date": forms.DateInput(attrs={"type": "date"}),
            "paint_date": forms.DateInput(attrs={"type": "date"}),
            "metro_date": forms.DateInput(attrs={"type": "date"}),
            "camera_date": forms.DateInput(attrs={"type": "date"}),
            "insured_date": forms.DateInput(attrs={"type": "date"}),
            "hack_up_date": forms.DateInput(attrs={"type": "date"}),
            "reserved_date": forms.DateInput(attrs={"type": "date"}),
            "leased_date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        model_choices = [("", "— Select Model —")] + [
            (m, m) for m in VEHICLE_MODEL_CHOICES
        ]
        existing_model = ""
        if self.instance and self.instance.pk and self.instance.vehicle_model:
            existing_model = self.instance.vehicle_model.strip().upper()
        if existing_model and existing_model not in VEHICLE_MODEL_CHOICES:
            model_choices.append((existing_model, existing_model))
        self.fields["vehicle_model"].choices = model_choices

        # Allow any historical or custom vehicle_model submitted on edit if already on instance
        if self.data:
            submitted = (self.data.get("vehicle_model") or "").strip().upper()
            if submitted and submitted not in {c[0] for c in model_choices}:
                model_choices.append((submitted, submitted))
                self.fields["vehicle_model"].choices = model_choices

    def clean_medallion_no(self):
        return (self.cleaned_data.get("medallion_no") or "").strip().upper()

    def clean_vin(self):
        return (self.cleaned_data.get("vin") or "").strip().upper()

    def clean_vehicle_model(self):
        return (self.cleaned_data.get("vehicle_model") or "").strip().upper()

    def clean(self):
        cleaned = super().clean()
        today = timezone.localdate()
        for bool_field, date_field, _, _ in MILESTONE_DEFINITIONS:
            is_checked = bool(cleaned.get(bool_field))
            dt = cleaned.get(date_field)
            if is_checked and dt is None:
                cleaned[date_field] = today
            elif not is_checked:
                cleaned[date_field] = None
        return cleaned

    def milestone_field_pairs(self) -> list[dict]:
        """Helper for templates to render the 10 milestone checkbox + date rows cleanly."""
        pairs = []
        for bool_field, date_field, short_label, full_label in MILESTONE_DEFINITIONS:
            pairs.append(
                {
                    "bool_field": self[bool_field],
                    "date_field": self[date_field],
                    "short": short_label,
                    "label": full_label,
                }
            )
        return pairs
