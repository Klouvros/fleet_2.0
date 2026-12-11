import re

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email


class SmtpSettingsForm(forms.Form):
    master_enabled = forms.BooleanField(required=False)
    host = forms.CharField(max_length=255)
    port = forms.IntegerField(min_value=1, max_value=65535)
    use_tls = forms.BooleanField(required=False)
    use_ssl = forms.BooleanField(required=False)
    username = forms.CharField(max_length=255, required=False)
    password = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )
    from_email = forms.EmailField(required=False)
    from_name = forms.CharField(max_length=120, required=False)

    def clean_host(self):
        return (self.cleaned_data.get("host") or "").strip()

    def clean_username(self):
        return (self.cleaned_data.get("username") or "").strip()

    def clean_from_email(self):
        return (self.cleaned_data.get("from_email") or "").strip()

    def clean_from_name(self):
        return (self.cleaned_data.get("from_name") or "").strip()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("use_tls") and cleaned.get("use_ssl"):
            raise forms.ValidationError(
                "Choose either STARTTLS (port 587) or SSL/TLS (port 465), not both."
            )
        return cleaned


class TestEmailForm(forms.Form):
    recipient = forms.EmailField(required=True)

    def clean_recipient(self):
        return (self.cleaned_data.get("recipient") or "").strip()


class NotificationRuleRecipientsForm(forms.Form):
    recipients = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def clean_recipients(self):
        raw = self.cleaned_data.get("recipients") or ""
        tokens = [t.strip() for t in re.split(r"[,;\r\n]+", raw) if t.strip()]
        invalid: list[str] = []
        valid: list[str] = []
        seen: set[str] = set()

        for token in tokens:
            try:
                validate_email(token)
            except ValidationError:
                invalid.append(token)
                continue
            lowered = token.lower()
            if lowered not in seen:
                seen.add(lowered)
                valid.append(token)

        if invalid:
            raise forms.ValidationError(
                f"Invalid email address(es): {', '.join(invalid)}"
            )
        return ", ".join(valid)
