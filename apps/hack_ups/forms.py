from django import forms
from django.utils import timezone

from apps.hack_ups.models import (
    MILESTONE_DEFINITIONS,
    RE_HACK_EXCLUDED_MILESTONES,
    HackUpSettings,
    HackUpVehicle,
    VehicleModel,
)


class HackUpVehicleForm(forms.ModelForm):
    vehicle_model = forms.ChoiceField(required=False, choices=[])

    class Meta:
        model = HackUpVehicle
        fields = [
            "medallion_no",
            "hack_type",
            "old_med",
            "vehicle_type",
            "vin",
            "vehicle_year",
            "vehicle_model",
            "tlc_appt_date",
            "rehack_start_date",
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
            "rehack_start_date": forms.DateInput(attrs={"type": "date"}),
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
        active_names = list(
            VehicleModel.objects.filter(is_active=True)
            .order_by("sort_order", "name")
            .values_list("name", flat=True)
        )
        model_choices = [("", "— Select Model —")] + [
            (name, name) for name in active_names
        ]
        existing_model = ""
        if self.instance and self.instance.pk and self.instance.vehicle_model:
            existing_model = self.instance.vehicle_model.strip().upper()
        if existing_model and existing_model not in active_names:
            model_choices.append((existing_model, f"{existing_model} (Inactive)"))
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
        is_rehack = cleaned.get("hack_type") == HackUpVehicle.HackType.RE_HACK
        if is_rehack and not cleaned.get("rehack_start_date"):
            if self.instance and self.instance.pk and self.instance.delivered_or_rehack_date:
                cleaned["rehack_start_date"] = self.instance.delivered_or_rehack_date
            else:
                cleaned["rehack_start_date"] = today

        for bool_field, date_field, _, _ in MILESTONE_DEFINITIONS:
            if is_rehack and bool_field in RE_HACK_EXCLUDED_MILESTONES:
                cleaned[bool_field] = False
                cleaned[date_field] = None
                continue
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
                    "field": bool_field,
                    "bool_field": self[bool_field],
                    "date_field": self[date_field],
                    "short": short_label,
                    "label": full_label,
                    "rehack_excluded": bool_field in RE_HACK_EXCLUDED_MILESTONES,
                }
            )
        return pairs


class VehicleModelForm(forms.ModelForm):
    sort_order = forms.IntegerField(min_value=0, max_value=32767, required=False, initial=0)

    class Meta:
        model = VehicleModel
        fields = ["name", "sort_order"]

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip().upper()
        if not name:
            raise forms.ValidationError("Vehicle model name is required.")
        qs = VehicleModel.objects.filter(name__iexact=name)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError(f"Vehicle model '{name}' already exists.")
        return name

    def clean_sort_order(self):
        val = self.cleaned_data.get("sort_order")
        return 0 if val is None else int(val)


class HackUpSettingsForm(forms.ModelForm):
    class Meta:
        model = HackUpSettings
        fields = [
            "auto_notify_tif_on_wav_complete",
            "default_hack_type",
            "default_vehicle_type",
            "notes",
        ]
        widgets = {
            "auto_notify_tif_on_wav_complete": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "default_hack_type": forms.Select(
                attrs={
                    "class": "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
                }
            ),
            "default_vehicle_type": forms.Select(
                attrs={
                    "class": "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
                }
            ),
            "notes": forms.TextInput(
                attrs={
                    "class": "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900",
                    "placeholder": "Optional internal note for Hack Ups workflow",
                }
            ),
        }
