import re

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from apps.notifications.models import SmtpSettings, validate_service_account_json

MAX_SERVICE_ACCOUNT_FILE_BYTES = 256 * 1024  # 256 KB


class SmtpSettingsForm(forms.Form):
    master_enabled = forms.BooleanField(required=False)
    transport_mode = forms.ChoiceField(
        choices=SmtpSettings.TransportMode.choices,
        initial=SmtpSettings.TransportMode.GMAIL_API,
    )
    from_email = forms.EmailField(required=False)
    from_name = forms.CharField(max_length=120, required=False)

    # Gmail API (HTTPS 443) fields
    service_account_json = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 5}),
    )
    service_account_file = forms.FileField(required=False)

    # SMTP fallback fields
    host = forms.CharField(max_length=255, required=False)
    port = forms.IntegerField(min_value=1, max_value=65535, required=False)
    use_tls = forms.BooleanField(required=False)
    use_ssl = forms.BooleanField(required=False)
    username = forms.CharField(max_length=255, required=False)
    password = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )

    def clean_host(self):
        return (self.cleaned_data.get("host") or "").strip()

    def clean_username(self):
        return (self.cleaned_data.get("username") or "").strip()

    def clean_from_email(self):
        return (self.cleaned_data.get("from_email") or "").strip()

    def clean_from_name(self):
        return (self.cleaned_data.get("from_name") or "").strip()

    def clean_service_account_json(self):
        raw = (self.cleaned_data.get("service_account_json") or "").strip()
        if not raw:
            return ""
        try:
            validate_service_account_json(raw)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return raw

    def clean(self):
        cleaned = super().clean()
        transport_mode = cleaned.get("transport_mode") or SmtpSettings.TransportMode.GMAIL_API

        # Support direct file upload fallback if textarea was left empty
        raw_json = cleaned.get("service_account_json") or ""
        uploaded_file = cleaned.get("service_account_file")
        if not raw_json and uploaded_file is not None:
            if uploaded_file.size > MAX_SERVICE_ACCOUNT_FILE_BYTES:
                self.add_error(
                    "service_account_json",
                    "Service Account JSON file is too large (max 256 KB).",
                )
            else:
                try:
                    file_text = uploaded_file.read().decode("utf-8").strip()
                except UnicodeDecodeError:
                    self.add_error(
                        "service_account_json",
                        "Uploaded file must be a valid UTF-8 JSON file.",
                    )
                else:
                    try:
                        validate_service_account_json(file_text)
                    except ValueError as exc:
                        self.add_error("service_account_json", str(exc))
                    else:
                        cleaned["service_account_json"] = file_text

        if transport_mode == SmtpSettings.TransportMode.SMTP:
            if not cleaned.get("host"):
                self.add_error("host", "SMTP host is required in SMTP mode.")
            if not cleaned.get("port"):
                self.add_error("port", "SMTP port is required in SMTP mode.")
            if cleaned.get("use_tls") and cleaned.get("use_ssl"):
                raise forms.ValidationError(
                    "Choose either STARTTLS (port 587) or SSL/TLS (port 465), not both."
                )
        else:
            # Gmail API mode: require delegated sender email, keep SMTP fields valid in DB
            if not cleaned.get("from_email") and not cleaned.get("username"):
                self.add_error(
                    "from_email",
                    "From Email is required for Gmail API delegated sending.",
                )
            if not cleaned.get("host"):
                cleaned["host"] = "smtp.gmail.com"
            if not cleaned.get("port"):
                cleaned["port"] = 587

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
