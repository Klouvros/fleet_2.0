from django import forms

from apps.sms.models import MAX_SMS_LENGTH, SmsAutomationRule
from apps.sms.services import clean_phone


def _hour_choices() -> list[tuple[int, str]]:
    choices = []
    for h in range(24):
        next_h = (h + 1) % 24
        s_suffix = "AM" if h < 12 else "PM"
        e_suffix = "AM" if next_h < 12 else "PM"
        h12 = h % 12 or 12
        nh12 = next_h % 12 or 12
        choices.append((h, f"{h12}:00 {s_suffix} – {nh12}:00 {e_suffix} ET"))
    return choices


class JustCallSettingsForm(forms.Form):
    """Admin-only configuration form for JustCall SMS v2.1 API."""

    is_enabled = forms.BooleanField(required=False)
    api_key = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )
    api_secret = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )
    from_number = forms.CharField(max_length=25, required=False)
    pacing_ms = forms.IntegerField(min_value=500, max_value=5000, initial=1100)
    daily_automation_enabled = forms.BooleanField(required=False)
    daily_trigger_hour = forms.TypedChoiceField(
        choices=_hour_choices(),
        coerce=int,
        initial=8,
    )

    def clean_from_number(self) -> str:
        raw = (self.cleaned_data.get("from_number") or "").strip()
        if not raw:
            return ""
        cleaned = clean_phone(raw)
        if not cleaned:
            raise forms.ValidationError(
                "Enter a valid 10- or 11-digit US phone number (e.g. +12125551234)."
            )
        return cleaned


class SmsTemplateForm(forms.Form):
    title = forms.CharField(max_length=120, required=True)
    body = forms.CharField(max_length=MAX_SMS_LENGTH, required=True)

    def clean_title(self) -> str:
        return (self.cleaned_data.get("title") or "").strip()

    def clean_body(self) -> str:
        body = (self.cleaned_data.get("body") or "").strip()
        if not body:
            raise forms.ValidationError("Message body is required.")
        return body


class SmsAutomationRuleForm(forms.Form):
    title = forms.CharField(max_length=120, required=True)
    rule_type = forms.ChoiceField(choices=SmsAutomationRule.RuleType.choices, required=True)
    days_before = forms.IntegerField(min_value=0, max_value=90, initial=3)
    template_body = forms.CharField(max_length=MAX_SMS_LENGTH, required=True)
    is_active = forms.BooleanField(required=False)

    def clean_title(self) -> str:
        return (self.cleaned_data.get("title") or "").strip()

    def clean_template_body(self) -> str:
        body = (self.cleaned_data.get("template_body") or "").strip()
        if not body:
            raise forms.ValidationError("Message template body is required.")
        return body


class SmsOptOutForm(forms.Form):
    phone = forms.CharField(max_length=25, required=True)
    driver_name = forms.CharField(max_length=150, required=False)
    hack_license = forms.CharField(max_length=40, required=False)
    medallion_no = forms.CharField(max_length=20, required=False)
    reason = forms.CharField(max_length=200, required=False)

    def clean_phone(self) -> str:
        cleaned = clean_phone(self.cleaned_data.get("phone"))
        if not cleaned:
            raise forms.ValidationError("Enter a valid 10- or 11-digit US phone number.")
        return cleaned


class DirectSmsForm(forms.Form):
    to_phone = forms.CharField(max_length=25, required=True)
    message = forms.CharField(max_length=MAX_SMS_LENGTH, required=True)

    def clean_to_phone(self) -> str:
        cleaned = clean_phone(self.cleaned_data.get("to_phone"))
        if not cleaned:
            raise forms.ValidationError("Enter a valid 10- or 11-digit US phone number.")
        return cleaned

    def clean_message(self) -> str:
        msg = (self.cleaned_data.get("message") or "").strip()
        if not msg:
            raise forms.ValidationError("Message text is required.")
        return msg
