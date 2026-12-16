from django import forms

from apps.sms.models import MAX_SMS_LENGTH, InlineImagePosition, SmsAutomationRule
from apps.sms.services import clean_email, clean_phone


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


class DriverEmailSettingsForm(forms.Form):
    """Admin-only configuration form for Driver Emailing (Google Workspace SMTP)."""

    is_enabled = forms.BooleanField(required=False)
    from_display_name = forms.CharField(max_length=120, required=True)
    reply_to = forms.EmailField(required=False)
    daily_send_cap = forms.IntegerField(min_value=1, max_value=2000, initial=1500)
    batch_size = forms.IntegerField(min_value=1, max_value=200, initial=25)
    pacing_ms = forms.IntegerField(min_value=0, max_value=5000, initial=350)

    def clean_from_display_name(self) -> str:
        val = (self.cleaned_data.get("from_display_name") or "").strip()
        if not val:
            raise forms.ValidationError("Sender display name is required.")
        return val

    def clean_reply_to(self) -> str:
        return clean_email(self.cleaned_data.get("reply_to"))


class DriverTestEmailForm(forms.Form):
    to_email = forms.EmailField(required=True)

    def clean_to_email(self) -> str:
        cleaned = clean_email(self.cleaned_data.get("to_email"))
        if not cleaned:
            raise forms.ValidationError("Enter a valid destination email address.")
        return cleaned


class EmailTemplateForm(forms.Form):
    name = forms.CharField(max_length=120, required=True)
    subject = forms.CharField(max_length=255, required=True)
    body = forms.CharField(required=True)
    category = forms.CharField(max_length=60, required=False, initial="General")
    is_active = forms.BooleanField(required=False)
    inline_image_position = forms.ChoiceField(
        choices=InlineImagePosition.choices,
        required=False,
        initial=InlineImagePosition.BOTTOM,
    )
    inline_image_alt = forms.CharField(max_length=160, required=False)
    remove_inline_image = forms.BooleanField(required=False)

    def clean_name(self) -> str:
        val = (self.cleaned_data.get("name") or "").strip()
        if not val:
            raise forms.ValidationError("Template name is required.")
        return val

    def clean_subject(self) -> str:
        val = (self.cleaned_data.get("subject") or "").strip()
        if not val:
            raise forms.ValidationError("Email subject is required.")
        return val

    def clean_body(self) -> str:
        val = (self.cleaned_data.get("body") or "").strip()
        if not val:
            raise forms.ValidationError("Email body is required.")
        return val

    def clean_category(self) -> str:
        return (self.cleaned_data.get("category") or "").strip()[:60] or "General"

    def clean_inline_image_position(self) -> str:
        val = (self.cleaned_data.get("inline_image_position") or "").strip().upper()
        if val not in InlineImagePosition.values:
            return InlineImagePosition.BOTTOM
        return val

    def clean_inline_image_alt(self) -> str:
        return (self.cleaned_data.get("inline_image_alt") or "").strip()[:160]
