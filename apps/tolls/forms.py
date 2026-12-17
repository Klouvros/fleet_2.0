"""Forms for Admin Toll Settings and manual reconciliation updates."""

from django import forms

from apps.tolls.models import TollReconciliation, TollSettings


class TollSettingsForm(forms.ModelForm):
    class Meta:
        model = TollSettings
        fields = ["lookback_days"]
        widgets = {
            "lookback_days": forms.NumberInput(
                attrs={
                    "min": 1,
                    "max": 365,
                    "class": "w-32 rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900",
                }
            )
        }
        labels = {
            "lookback_days": "Unassigned Tolls Lookback Window (Days)",
        }


class TollResolutionForm(forms.ModelForm):
    class Meta:
        model = TollReconciliation
        fields = ["status", "assigned_medallion", "resolution_notes"]

    def clean_assigned_medallion(self):
        return (self.cleaned_data.get("assigned_medallion") or "").strip().upper()

    def clean_resolution_notes(self):
        return (self.cleaned_data.get("resolution_notes") or "").strip()
