import re

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from apps.notifications.models import validate_service_account_json

MAX_SERVICE_ACCOUNT_FILE_BYTES = 256 * 1024  # 256 KB


class SmtpSettingsForm(forms.Form):
    master_enabled = forms.BooleanField(required=False)
    from_email = forms.EmailField(required=True)
    from_name = forms.CharField(max_length=120, required=False)
    service_account_json = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 5}),
    )
    service_account_file = forms.FileField(required=False)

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

        # Support direct .json file upload fallback if textarea was left empty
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
