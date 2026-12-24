from __future__ import annotations

import json
import re

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from apps.after_hours.models import (
    CATEGORY_OVERRIDE_KEYS,
    AfterHoursSettings,
    AlertTier,
    normalize_towing_partners,
)
from apps.sms.services import clean_phone


class AfterHoursSettingsForm(forms.ModelForm):
    """Admin settings form for AfterHoursSettings with write-only Retell API key."""

    retell_api_key_input = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "placeholder": "Enter new Retell API key (leave blank to keep existing)",
                "autocomplete": "new-password",
                "class": "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900",
            },
        ),
    )
    clear_retell_api_key = forms.BooleanField(required=False)
    curb_support_dtmf_business = forms.CharField(max_length=10, required=False)
    curb_support_dtmf_after_hours = forms.CharField(max_length=10, required=False)

    class Meta:
        model = AfterHoursSettings
        fields = [
            "is_enabled",
            "retell_agent_id",
            "curb_support_number",
            "curb_support_dtmf_business",
            "curb_support_dtmf_after_hours",
            "curb_support_weekday_open",
            "curb_support_weekday_close",
            "curb_support_weekend_open",
            "curb_support_weekend_close",
            "curb_meter_shop_number",
            "curb_meter_shop_ext",
            "curb_meter_shop_weekday_open",
            "curb_meter_shop_weekday_close",
            "curb_meter_shop_weekend_open",
            "curb_meter_shop_weekend_close",
            "tlc_phone",
            "dmv_phone",
            "office_hours_text",
            "routine_email_recipients",
            "emergency_email_recipients",
            "emergency_sms_recipients",
            "driver_sms_tow_enabled",
            "driver_sms_tow_template",
            "driver_sms_license_suspended_enabled",
            "driver_sms_license_suspended_template",
            "driver_sms_accident_checklist_enabled",
            "driver_sms_accident_checklist_template",
        ]
        widgets = {
            "curb_support_weekday_open": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_support_weekday_close": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_support_weekend_open": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_support_weekend_close": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_meter_shop_weekday_open": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_meter_shop_weekday_close": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_meter_shop_weekend_open": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "curb_meter_shop_weekend_close": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        }

    def _validate_emails(self, raw: str, field_label: str) -> str:
        tokens = [t.strip() for t in re.split(r"[,;\r\n]+", raw or "") if t.strip()]
        invalid: list[str] = []
        valid: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            try:
                validate_email(tok)
            except ValidationError:
                invalid.append(tok)
                continue
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                valid.append(tok)
        if invalid:
            raise forms.ValidationError(
                f"Invalid email address(es) in {field_label}: {', '.join(invalid[:3])}"
            )
        return "\n".join(valid)

    def clean_routine_email_recipients(self) -> str:
        return self._validate_emails(
            self.cleaned_data.get("routine_email_recipients", ""),
            "Routine Email Recipients",
        )

    def clean_emergency_email_recipients(self) -> str:
        return self._validate_emails(
            self.cleaned_data.get("emergency_email_recipients", ""),
            "Emergency Email Recipients",
        )

    def clean_emergency_sms_recipients(self) -> str:
        raw = self.cleaned_data.get("emergency_sms_recipients", "")
        tokens = [t.strip() for t in re.split(r"[,;\r\n]+", raw or "") if t.strip()]
        invalid: list[str] = []
        valid: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            cleaned = clean_phone(tok)
            if not cleaned:
                invalid.append(tok)
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                valid.append(cleaned)
        if invalid:
            raise forms.ValidationError(
                f"Invalid US 10-digit phone number(s): {', '.join(invalid[:3])}"
            )
        return "\n".join(valid)


def parse_dynamic_list_post(post_data, *, array_key: str, fallback_key: str) -> str:
    """Support either dynamic multi-row inputs (`array_key`) or textarea (`fallback_key`)."""
    items = [v.strip() for v in post_data.getlist(array_key) if v and v.strip()]
    if items:
        return "\n".join(items)
    if array_key in post_data and not items:
        return ""
    return (post_data.get(fallback_key) or "").strip()


def parse_towing_partners_from_post(post_data, existing: list[dict]) -> list[dict]:
    """Parse towing partners from hidden JSON payload or parallel form inputs."""
    raw_json = (post_data.get("towing_partners_json") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                return normalize_towing_partners(parsed)
        except json.JSONDecodeError:
            pass

    names = post_data.getlist("partner_name")
    phones_list = post_data.getlist("partner_phones")
    actives = post_data.getlist("partner_active")
    if names or phones_list:
        built: list[dict] = []
        count = max(len(names), len(phones_list))
        for idx in range(count):
            name = names[idx] if idx < len(names) else ""
            phones = phones_list[idx] if idx < len(phones_list) else ""
            active_raw = actives[idx] if idx < len(actives) else "true"
            active = str(active_raw).strip().lower() not in ("0", "false", "no", "off")
            built.append({"name": name, "phones": phones, "active": active})
        return normalize_towing_partners(built)

    return normalize_towing_partners(existing)


def parse_category_overrides_from_post(post_data, existing: dict[str, str]) -> dict[str, str]:
    """Parse per-category AlertTier overrides (`override_<KEY>`) from POST."""
    valid_tiers = {AlertTier.NONE, AlertTier.ROUTINE, AlertTier.EMERGENCY}
    updated = dict(existing)
    for key, _label in CATEGORY_OVERRIDE_KEYS:
        field_name = f"override_{key}"
        if field_name in post_data:
            val = str(post_data.get(field_name) or "").strip().upper()
            if val in valid_tiers:
                updated[key] = val
    return updated
