from __future__ import annotations

from django import forms

from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmInventoryReportEmailConfig,
    CrmOpportunity,
    CrmSettings,
)
from apps.crm.services import get_dropdown_choices

INPUT_CLS = (
    "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 "
    "focus:outline-none focus:ring-2 focus:ring-slate-900 bg-white"
)
TEXTAREA_CLS = (
    "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 "
    "focus:outline-none focus:ring-2 focus:ring-slate-900 bg-white"
)
SELECT_CLS = (
    "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 "
    "focus:outline-none focus:ring-2 focus:ring-slate-900 bg-white"
)


class CrmCaseForm(forms.ModelForm):
    return_reason = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    vehicle_model = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    marked = forms.ChoiceField(required=True, widget=forms.Select(attrs={"class": SELECT_CLS}))
    upcoming_status = forms.ChoiceField(required=True, widget=forms.Select(attrs={"class": SELECT_CLS}))

    class Meta:
        model = CrmCase
        fields = [
            "date_added",
            "medallion_no",
            "driver_hack",
            "contact_name",
            "scheduled_return_date",
            "return_reason",
            "note",
            "vehicle_year",
            "vehicle_model",
            "marked",
            "return_date",
            "upcoming_status",
            "lease_date",
            "upcoming_hack",
            "owner",
        ]
        widgets = {
            "date_added": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "medallion_no": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 1A32", "data-autofield-trigger": "Bekman's Lookup"}),
            "driver_hack": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 5410001", "data-autofield": "lookup", "data-autofield-source": "Medallion", "data-autofield-group": "crm-med"}),
            "contact_name": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Driver name", "data-autofield": "lookup", "data-autofield-source": "Medallion / Hack", "data-autofield-group": "crm-med"}),
            "scheduled_return_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "note": forms.Textarea(attrs={"rows": 3, "class": TEXTAREA_CLS}),
            "vehicle_year": forms.NumberInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 2024", "data-autofield": "lookup", "data-autofield-source": "Medallion", "data-autofield-group": "crm-med"}),
            "return_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "lease_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "upcoming_hack": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Upcoming driver hack", "data-autofield-trigger": "TLC Check"}),
            "owner": forms.TextInput(attrs={"class": INPUT_CLS}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance if (self.instance and self.instance.pk) else None
        self._initial_marked = (inst.marked or "").strip().lower() if inst else ""
        self.fields["return_reason"].choices = [("", "--- Select Reason ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.RETURN_REASON,
            include_current=inst.return_reason if inst else "",
        )
        self.fields["vehicle_model"].choices = [("", "--- Select Vehicle Model ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.VEHICLE_MODEL,
            include_current=inst.vehicle_model if inst else "",
        )
        self.fields["vehicle_model"].widget.attrs.update({
            "data-autofield": "lookup",
            "data-autofield-source": "Medallion",
            "data-autofield-group": "crm-med",
        })
        self.fields["marked"].choices = get_dropdown_choices(
            CrmDropdownOption.Category.CASE_MARKED,
            include_current=inst.marked if inst else "",
        )
        self.fields["upcoming_status"].choices = get_dropdown_choices(
            CrmDropdownOption.Category.CASE_UPCOMING,
            include_current=inst.upcoming_status if inst else "",
        )

    def clean(self):
        cleaned_data = super().clean()
        marked_low = (cleaned_data.get("marked") or "").strip().lower()
        is_reverting_to_scheduled = bool(
            self.instance
            and self.instance.pk
            and self._initial_marked
            and self._initial_marked != "scheduled"
            and marked_low == "scheduled"
        )
        if is_reverting_to_scheduled:
            if cleaned_data.get("lease_date") is not None:
                self.add_error(
                    "lease_date",
                    "Clear Re-Leased Date before moving this case back to Scheduled.",
                )
            else:
                cleaned_data["return_date"] = None
                cleaned_data["marked"] = "Scheduled"
        elif cleaned_data.get("return_date") is not None and marked_low == "scheduled":
            cleaned_data["marked"] = "Inventory"
        return cleaned_data


class CrmOpportunityForm(forms.ModelForm):
    source = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    model_looking_for = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    lease_looking_for = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    stage = forms.ChoiceField(required=True, widget=forms.Select(attrs={"class": SELECT_CLS}))
    lost_reason = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    lease_type = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))
    vehicle_model = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))

    class Meta:
        model = CrmOpportunity
        fields = [
            "driver_hack",
            "driver_name",
            "phone",
            "email",
            "source",
            "model_looking_for",
            "lease_looking_for",
            "quoted_amount",
            "stage",
            "lost_reason",
            "follow_up_date",
            "follow_up_notes",
            "note",
            "owner",
            # Closed Won Deal Terms
            "close_date",
            "medallion_no",
            "lease_type",
            "vehicle_year",
            "vehicle_model",
            "lease_amount",
            "deposit",
            "deposit_weekly",
            "deposit_weeks",
            "deposit_notes",
            "discount_amount",
            "discount_term",
            "discount_notes",
            "starting_days_free",
            "starting_discount",
        ]
        widgets = {
            "driver_hack": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 5410001", "data-autofield-trigger": "Bekman's + TLC"}),
            "driver_name": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Driver full name", "data-autofield": "lookup", "data-autofield-source": "Hack #", "data-autofield-group": "crm-opp-driver"}),
            "phone": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 917-555-0199", "data-autofield": "lookup", "data-autofield-source": "Hack #", "data-autofield-group": "crm-opp-driver"}),
            "email": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "driver@example.com", "data-autofield": "lookup", "data-autofield-source": "Hack #", "data-autofield-group": "crm-opp-driver"}),
            "quoted_amount": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
            "follow_up_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "follow_up_notes": forms.Textarea(attrs={"rows": 2, "class": TEXTAREA_CLS}),
            "note": forms.Textarea(attrs={"rows": 3, "class": TEXTAREA_CLS}),
            "owner": forms.TextInput(attrs={"class": INPUT_CLS}),
            "close_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS}),
            "medallion_no": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 1A32", "data-autofield-trigger": "Medallion Fill"}),
            "vehicle_year": forms.NumberInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 2024", "data-autofield": "lookup", "data-autofield-source": "Medallion", "data-autofield-group": "crm-opp-med"}),
            "lease_amount": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
            "deposit": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
            "deposit_weekly": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
            "deposit_weeks": forms.NumberInput(attrs={"class": INPUT_CLS}),
            "deposit_notes": forms.TextInput(attrs={"class": INPUT_CLS}),
            "discount_amount": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
            "discount_term": forms.TextInput(attrs={"class": INPUT_CLS}),
            "discount_notes": forms.TextInput(attrs={"class": INPUT_CLS}),
            "starting_days_free": forms.NumberInput(attrs={"class": INPUT_CLS}),
            "starting_discount": forms.NumberInput(attrs={"step": "0.01", "class": INPUT_CLS}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance if (self.instance and self.instance.pk) else None
        self.fields["source"].choices = [("", "--- Select Source ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.OPPORTUNITY_SOURCE,
            include_current=inst.source if inst else "",
        )
        self.fields["model_looking_for"].choices = [("", "--- Any / Select Model ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.VEHICLE_MODEL,
            include_current=inst.model_looking_for if inst else "",
        )
        self.fields["lease_looking_for"].choices = [("", "--- Select Lease ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.LEASE_TYPE,
            include_current=inst.lease_looking_for if inst else "",
        )
        self.fields["stage"].choices = get_dropdown_choices(
            CrmDropdownOption.Category.OPPORTUNITY_STAGE,
            include_current=inst.stage if inst else "",
        )
        self.fields["lost_reason"].choices = [("", "--- Select Lost Reason ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.LOST_REASON,
            include_current=inst.lost_reason if inst else "",
        )
        self.fields["lease_type"].choices = [("", "--- Select Lease Type ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.LEASE_TYPE,
            include_current=inst.lease_type if inst else "",
        )
        self.fields["vehicle_model"].choices = [("", "--- Select Vehicle Model ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.VEHICLE_MODEL,
            include_current=inst.vehicle_model if inst else "",
        )
        self.fields["vehicle_model"].widget.attrs.update({
            "data-autofield": "lookup",
            "data-autofield-source": "Medallion",
            "data-autofield-group": "crm-opp-med",
        })

    def clean(self):
        cleaned_data = super().clean()
        stage_low = (cleaned_data.get("stage") or "").strip().lower()
        if stage_low != "closed lost":
            cleaned_data["lost_reason"] = ""
        return cleaned_data


class CrmContactForm(forms.ModelForm):
    lead_source = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": SELECT_CLS}))

    class Meta:
        model = CrmContact
        fields = [
            "hack_license",
            "first_name",
            "last_name",
            "phone",
            "email",
            "lead_source",
            "contact_owner",
            "tlc_expiration_date",
            "notes",
        ]
        widgets = {
            "hack_license": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "e.g. 5410001", "data-autofield-trigger": "NYC TLC Lookup"}),
            "first_name": forms.TextInput(attrs={"class": INPUT_CLS}),
            "last_name": forms.TextInput(attrs={"class": INPUT_CLS}),
            "phone": forms.TextInput(attrs={"class": INPUT_CLS}),
            "email": forms.TextInput(attrs={"class": INPUT_CLS}),
            "contact_owner": forms.TextInput(attrs={"class": INPUT_CLS}),
            "tlc_expiration_date": forms.DateInput(attrs={"type": "date", "class": INPUT_CLS, "data-autofield": "lookup", "data-autofield-source": "NYC TLC", "data-autofield-group": "crm-contact-tlc"}),
            "notes": forms.Textarea(attrs={"rows": 3, "class": TEXTAREA_CLS}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance if (self.instance and self.instance.pk) else None
        self.fields["lead_source"].choices = [("", "--- Select Lead Source ---")] + get_dropdown_choices(
            CrmDropdownOption.Category.OPPORTUNITY_SOURCE,
            include_current=inst.lead_source if inst else "",
        )


class CrmSettingsForm(forms.ModelForm):
    new_lead_intake_token = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "class": INPUT_CLS,
                "placeholder": "Leave blank to keep existing token (or use CRM_LEAD_INTAKE_TOKEN env var)",
                "autocomplete": "new-password",
            },
        ),
    )

    class Meta:
        model = CrmSettings
        fields = [
            "tlc_api_enabled",
            "tlc_api_app_token",
            "inventory_alert_days",
            "leasing_callback_phone",
            "winback_exclude_negative_balance",
            "winback_max_debt_threshold",
        ]
        widgets = {
            "tlc_api_app_token": forms.TextInput(
                attrs={
                    "class": INPUT_CLS,
                    "placeholder": "Optional NYC Open Data Socrata X-App-Token",
                }
            ),
            "inventory_alert_days": forms.NumberInput(
                attrs={"class": INPUT_CLS, "min": 1, "max": 365}
            ),
            "leasing_callback_phone": forms.TextInput(
                attrs={"class": INPUT_CLS, "placeholder": "917-310-0331"}
            ),
            "winback_exclude_negative_balance": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "winback_max_debt_threshold": forms.NumberInput(
                attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}
            ),
        }

    def clean_inventory_alert_days(self):
        val = self.cleaned_data.get("inventory_alert_days") or 14
        if val < 1 or val > 365:
            raise forms.ValidationError("Inventory alert threshold must be between 1 and 365 days.")
        return val

    def clean_winback_max_debt_threshold(self):
        val = self.cleaned_data.get("winback_max_debt_threshold")
        if val is None or val < 0:
            raise forms.ValidationError("Max debt threshold must be 0 or greater.")
        return val


HOUR_EST_CHOICES = [
    (h, f"{12 if h % 12 == 0 else h % 12}:00 {'AM' if h < 12 else 'PM'} ET")
    for h in range(24)
]


class CrmInventoryReportEmailConfigForm(forms.ModelForm):
    send_hour_est = forms.TypedChoiceField(
        choices=HOUR_EST_CHOICES,
        coerce=int,
        widget=forms.Select(attrs={"class": SELECT_CLS}),
    )

    class Meta:
        model = CrmInventoryReportEmailConfig
        fields = [
            "is_enabled",
            "sender_email",
            "sender_name",
            "recipients",
            "frequency",
            "send_day_of_week",
            "send_hour_est",
            "subject_template",
            "custom_intro",
        ]
        widgets = {
            "is_enabled": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"}
            ),
            "sender_email": forms.EmailInput(attrs={"class": INPUT_CLS, "placeholder": "kosta@qmltaxi.com"}),
            "sender_name": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "QML Fleet Inventory"}),
            "recipients": forms.Textarea(
                attrs={
                    "rows": 3,
                    "class": TEXTAREA_CLS,
                    "placeholder": "exec@qmltaxi.com, manager@qmltaxi.com",
                }
            ),
            "frequency": forms.Select(attrs={"class": SELECT_CLS}),
            "send_day_of_week": forms.Select(attrs={"class": SELECT_CLS}),
            "subject_template": forms.TextInput(
                attrs={
                    "class": INPUT_CLS,
                    "placeholder": "QML Inventory & Upcoming Returns — {date_label}",
                }
            ),
            "custom_intro": forms.Textarea(
                attrs={
                    "rows": 2,
                    "class": TEXTAREA_CLS,
                    "placeholder": "Optional brief note shown at top of the summary email...",
                }
            ),
        }

    def clean_send_hour_est(self):
        val = int(self.cleaned_data.get("send_hour_est", 8))
        if val < 0 or val > 23:
            raise forms.ValidationError("Send hour must be between 0 and 23.")
        return val
