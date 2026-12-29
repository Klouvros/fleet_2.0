from django import forms

from apps.statements.models import StatementSettings


class StatementSettingsForm(forms.ModelForm):
    class Meta:
        model = StatementSettings
        fields = [
            "shadow_mode_enabled",
            "shadow_recipient_email",
            "auto_send_enabled",
            "auto_send_hour_et",
            "auto_send_cutoff_date",
            "send_secondary_statements",
            "batch_size_per_tick",
            "mismatch_alert_recipients",
        ]
        widgets = {
            "shadow_mode_enabled": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "shadow_recipient_email": forms.EmailInput(
                attrs={
                    "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-base sm:text-sm focus:border-slate-900 focus:outline-none",
                    "placeholder": "kosta@qmltaxi.com",
                }
            ),
            "auto_send_enabled": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "auto_send_hour_et": forms.NumberInput(
                attrs={
                    "min": 0,
                    "max": 23,
                    "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-base sm:text-sm focus:border-slate-900 focus:outline-none",
                }
            ),
            "auto_send_cutoff_date": forms.DateInput(
                attrs={
                    "type": "date",
                    "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-base sm:text-sm focus:border-slate-900 focus:outline-none",
                }
            ),
            "send_secondary_statements": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "batch_size_per_tick": forms.NumberInput(
                attrs={
                    "min": 1,
                    "max": 200,
                    "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-base sm:text-sm focus:border-slate-900 focus:outline-none",
                }
            ),
            "mismatch_alert_recipients": forms.Textarea(
                attrs={
                    "rows": 2,
                    "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-base sm:text-sm focus:border-slate-900 focus:outline-none",
                    "placeholder": "kosta@qmltaxi.com",
                }
            ),
        }
