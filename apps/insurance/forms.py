from datetime import datetime, time as dt_time, timezone as dt_timezone
from decimal import Decimal
import json

from django import forms

from apps.core.time_utils import EASTERN_TZ
from apps.insurance.models import (
    AccidentRecord,
    DdcComplianceItem,
    DriverWatchListEntry,
    InsuranceSettings,
    LiabilityPolicy,
    MedallionSurcharge,
    NotApprovedDriver,
    WorkersCompPolicy,
    clean_hereford_status_list,
)

INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm "
    "text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
)
CHECKBOX_CSS = "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"


class _StyledModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", CHECKBOX_CSS)
            elif not isinstance(field.widget, forms.CheckboxSelectMultiple):
                field.widget.attrs.setdefault("class", INPUT_CSS)


class StatusListField(forms.CharField):
    """Textarea field storing a list[str] as newline-delimited statuses (also accepts pasted JSON arrays)."""

    def prepare_value(self, value):
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return "\n".join(str(v) for v in value if str(v).strip())
        return str(value)

    def to_python(self, value) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return clean_hereford_status_list(value)
        text = str(value).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return clean_hereford_status_list(parsed)
            except (ValueError, TypeError):
                pass
        return clean_hereford_status_list(text)


HerefordStatusListField = StatusListField


class InsuranceSettingsForm(_StyledModelForm):
    hereford_tier1_statuses = StatusListField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "One status per line, e.g.\nIn Force\nIn Force (Non-Renewed)\nIn Force (Pending Cancellation)",
            }
        ),
    )
    hereford_tier2_statuses = StatusListField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "One status per line, e.g.\nReady for Booking\nUnderwriter approval required",
            }
        ),
    )
    hereford_tier3_statuses = StatusListField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "One status per line, e.g.\nLOCKED - RATING IN PROGRESS\nRating - Suspended",
            }
        ),
    )
    atic_tier1_statuses = StatusListField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "One status per line, e.g.\nINFORCE\nUNDER NOTICE",
            }
        ),
    )
    atic_tier2_statuses = StatusListField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "Optional fallback statuses (leave blank by default)",
            }
        ),
    )

    class Meta:
        model = InsuranceSettings
        fields = [
            "base_rate_mod",
            "base_rate_dov",
            "base_rate_manager",
            "base_rate_wkly",
            "base_rate_default",
            "base_rate_mod_under_2yr",
            "base_rate_dov_under_2yr",
            "base_rate_manager_under_2yr",
            "base_rate_wkly_under_2yr",
            "base_rate_default_under_2yr",
            "broker_commission_pct",
            "bekmans_surcharge_keywords",
            "surcharge_reason_options",
            "wc_excluded_managing_cos",
            "wc_annual_payment_splits",
            "wc_batch_target_override",
            "hereford_tier1_statuses",
            "hereford_tier2_statuses",
            "hereford_tier3_statuses",
            "atic_tier1_statuses",
            "atic_tier2_statuses",
        ]
        widgets = {
            "bekmans_surcharge_keywords": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Comma or newline-separated keywords (e.g. SURCHARGE, EXTRA INS, PROBATION, SAFETY FEE)",
                }
            ),
            "surcharge_reason_options": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Comma or newline-separated surcharge reasons (e.g. Inexperienced Driver, At-Fault Accident, PKD, Probation)",
                }
            ),
        }

    _OPTIONAL_PRESERVE_FIELDS = (
        "base_rate_mod_under_2yr",
        "base_rate_dov_under_2yr",
        "base_rate_manager_under_2yr",
        "base_rate_wkly_under_2yr",
        "base_rate_default_under_2yr",
        "bekmans_surcharge_keywords",
        "surcharge_reason_options",
        "wc_excluded_managing_cos",
        "wc_annual_payment_splits",
        "wc_batch_target_override",
        "hereford_tier1_statuses",
        "hereford_tier2_statuses",
        "hereford_tier3_statuses",
        "atic_tier1_statuses",
        "atic_tier2_statuses",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for fname in self._OPTIONAL_PRESERVE_FIELDS:
            self.fields[fname].required = False

    def _preserve_if_omitted(self, field_name: str):
        val = self.cleaned_data.get(field_name)
        if val in (None, "") and field_name not in self.data:
            return getattr(self.instance, field_name)
        return val

    def clean_hereford_tier1_statuses(self):
        if "hereford_tier1_statuses" not in self.data:
            return self.instance.get_hereford_tier_statuses(1)
        return self.cleaned_data.get("hereford_tier1_statuses") or []

    def clean_hereford_tier2_statuses(self):
        if "hereford_tier2_statuses" not in self.data:
            return self.instance.get_hereford_tier_statuses(2)
        return self.cleaned_data.get("hereford_tier2_statuses") or []

    def clean_hereford_tier3_statuses(self):
        if "hereford_tier3_statuses" not in self.data:
            return self.instance.get_hereford_tier_statuses(3)
        return self.cleaned_data.get("hereford_tier3_statuses") or []

    def clean_atic_tier1_statuses(self):
        if "atic_tier1_statuses" not in self.data:
            return self.instance.get_atic_tier_statuses(1)
        return self.cleaned_data.get("atic_tier1_statuses") or []

    def clean_atic_tier2_statuses(self):
        if "atic_tier2_statuses" not in self.data:
            return self.instance.get_atic_tier_statuses(2)
        return self.cleaned_data.get("atic_tier2_statuses") or []

    def clean_base_rate_mod_under_2yr(self):
        val = self._preserve_if_omitted("base_rate_mod_under_2yr")
        return self.instance.base_rate_mod_under_2yr if val is None else val

    def clean_base_rate_dov_under_2yr(self):
        val = self._preserve_if_omitted("base_rate_dov_under_2yr")
        return self.instance.base_rate_dov_under_2yr if val is None else val

    def clean_base_rate_manager_under_2yr(self):
        val = self._preserve_if_omitted("base_rate_manager_under_2yr")
        return self.instance.base_rate_manager_under_2yr if val is None else val

    def clean_base_rate_wkly_under_2yr(self):
        val = self._preserve_if_omitted("base_rate_wkly_under_2yr")
        return self.instance.base_rate_wkly_under_2yr if val is None else val

    def clean_base_rate_default_under_2yr(self):
        val = self._preserve_if_omitted("base_rate_default_under_2yr")
        return self.instance.base_rate_default_under_2yr if val is None else val

    def clean_bekmans_surcharge_keywords(self):
        val = (self.cleaned_data.get("bekmans_surcharge_keywords") or "").strip()
        if not val and "bekmans_surcharge_keywords" not in self.data:
            return self.instance.bekmans_surcharge_keywords
        return val

    def clean_surcharge_reason_options(self):
        val = (self.cleaned_data.get("surcharge_reason_options") or "").strip()
        if not val and "surcharge_reason_options" not in self.data:
            return self.instance.surcharge_reason_options
        return val

    def clean_broker_commission_pct(self):
        val = self.cleaned_data["broker_commission_pct"]
        if val < Decimal("0.00") or val >= Decimal("100.00"):
            raise forms.ValidationError("Broker commission % must be between 0 and 99.99.")
        return val


class InsuranceBekmansKeywordsForm(_StyledModelForm):
    """Non-finance Admin form for editing Bekman's lease-note surcharge keywords & editable surcharge reasons."""

    class Meta:
        model = InsuranceSettings
        fields = ["bekmans_surcharge_keywords", "surcharge_reason_options"]
        widgets = {
            "bekmans_surcharge_keywords": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Comma or newline-separated keywords (e.g. SURCHARGE, EXTRA INS, PROBATION, SAFETY FEE)",
                }
            ),
            "surcharge_reason_options": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Comma or newline-separated surcharge reasons (e.g. Inexperienced Driver, At-Fault Accident, PKD, Probation)",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["bekmans_surcharge_keywords"].required = False
        self.fields["surcharge_reason_options"].required = False

    def clean_bekmans_surcharge_keywords(self):
        val = (self.cleaned_data.get("bekmans_surcharge_keywords") or "").strip()
        if not val and "bekmans_surcharge_keywords" not in self.data:
            return self.instance.bekmans_surcharge_keywords
        return val

    def clean_surcharge_reason_options(self):
        val = (self.cleaned_data.get("surcharge_reason_options") or "").strip()
        if not val and "surcharge_reason_options" not in self.data:
            return self.instance.surcharge_reason_options
        return val


class LiabilityPolicyForm(_StyledModelForm):
    LEASE_TYPE_CHOICES = [
        ("", "— Default / Unassigned —"),
        ("DOV", "DOV"),
        ("WKLY", "WKLY"),
        ("MANAGER", "MANAGER"),
        ("MOD", "MOD"),
    ]

    lease_type = forms.ChoiceField(choices=LEASE_TYPE_CHOICES, required=False)

    class Meta:
        model = LiabilityPolicy
        fields = [
            "carrier",
            "policy_number",
            "derived_policy",
            "medallion_no",
            "insured_name",
            "lease_type",
            "effective_date",
            "expiration_date",
            "annual_premium",
            "regular_rate_override",
            "statement_as_of",
            "is_active",
            "notes",
        ]
        widgets = {
            "effective_date": forms.DateInput(attrs={"type": "date"}),
            "expiration_date": forms.DateInput(attrs={"type": "date"}),
            "statement_as_of": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["derived_policy"].required = False
        self.fields["derived_policy"].help_text = "Auto-filled from first 10 chars of Policy Number if left blank."
        self.fields["regular_rate_override"].help_text = "Optional override; leave blank to resolve dynamically from Lease Type base rate."
        self.fields["policy_number"].widget.attrs.update({
            "data-autofield-trigger": "Derives Policy",
        })
        self.fields["derived_policy"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "First 10 chars",
        })
        self.fields["regular_rate_override"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "From Lease Type",
        })


class WorkersCompPolicyForm(_StyledModelForm):
    class Meta:
        model = WorkersCompPolicy
        fields = [
            "policy_number",
            "insured_name",
            "managing_co",
            "effective_date",
            "pay_plan",
            "annual_premium",
            "medallion_count_override",
            "payment_schedule_mode",
            "fixed_payment_amount",
            "is_active",
            "notes",
        ]
        widgets = {
            "effective_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fixed_payment_amount"].help_text = (
            "Used for Fixed Weekly policies (e.g., 10000.00 for Elenitsa $10k/week)."
        )
        self.fields["managing_co"].help_text = (
            "Hereford ManagCo code (e.g., QUEEN, EXOWN, SEPTU)."
        )


class MedallionSurchargeForm(_StyledModelForm):
    reason_codes = forms.MultipleChoiceField(
        choices=MedallionSurcharge.REASON_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Reason Codes",
    )

    class Meta:
        model = MedallionSurcharge
        fields = [
            "medallion_no",
            "driver_hack",
            "driver_name",
            "reason_codes",
            "reason_detail",
            "weekly_amount",
            "is_new_quote_pending",
            "new_quote_annual",
            "effective_date",
            "expiration_date",
        ]
        widgets = {
            "effective_date": forms.DateInput(attrs={"type": "date"}),
            "expiration_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound and self.instance and self.instance.pk:
            self.initial["reason_codes"] = list(self.instance.reason_codes or [])

    def clean_weekly_amount(self):
        val = self.cleaned_data.get("weekly_amount")
        if val is None:
            return Decimal("0.00")
        if val < Decimal("0.00"):
            raise forms.ValidationError("Weekly surcharge amount cannot be negative.")
        return val


class DdcComplianceItemForm(_StyledModelForm):
    class Meta:
        model = DdcComplianceItem
        fields = [
            "driver_name",
            "driver_hack",
            "medallion_no",
            "status",
            "first_requested_date",
            "last_contacted_date",
            "contact_history",
            "notes",
        ]
        widgets = {
            "first_requested_date": forms.DateInput(attrs={"type": "date"}),
            "last_contacted_date": forms.DateInput(attrs={"type": "date"}),
            "contact_history": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }


class NotApprovedDriverForm(_StyledModelForm):
    class Meta:
        model = NotApprovedDriver
        fields = [
            "driver_hack",
            "driver_name",
            "medallion_no",
            "declined_date",
            "reason",
            "disposition",
            "notes",
        ]
        widgets = {
            "declined_date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }


class AccidentRecordForm(_StyledModelForm):
    accident_date_input = forms.DateField(
        label="Accident Date (ET)",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    accident_time_input = forms.TimeField(
        label="Accident Time (ET)",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}),
    )

    class Meta:
        model = AccidentRecord
        fields = [
            "medallion_no",
            "driver_hack",
            "driver_name",
            "accident_status",
            "incident_type",
            "secondary_note",
            "lease_type",
            "driver_role",
        ]

    def clean(self):
        cleaned = super().clean()
        d = cleaned.get("accident_date_input")
        t = cleaned.get("accident_time_input") or dt_time(12, 0)
        if d:
            local_dt = datetime.combine(d, t, tzinfo=EASTERN_TZ)
            cleaned["resolved_accident_datetime"] = local_dt.astimezone(dt_timezone.utc)
            cleaned["resolved_accident_date"] = d
        return cleaned


class DriverWatchListEntryForm(_StyledModelForm):
    ROLE_CHOICES = [
        ("", "— Unknown —"),
        ("PRIMARY", "Primary"),
        ("SECONDARY", "Secondary"),
    ]
    driver_role = forms.ChoiceField(choices=ROLE_CHOICES, required=False)

    class Meta:
        model = DriverWatchListEntry
        fields = [
            "driver_hack",
            "driver_name",
            "driver_role",
            "baseline_accidents",
            "baseline_date",
            "status",
            "note_1",
            "note_2",
            "note_3",
        ]
        widgets = {
            "baseline_date": forms.DateInput(attrs={"type": "date"}),
        }
