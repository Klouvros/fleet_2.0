from django import forms

from apps.sms.models import (
    MAX_SMS_LENGTH,
    InlineImagePosition,
    MonthlyOutreachRule,
    OutreachContact,
    SmsAutomationRule,
    normalize_days_of_month,
)
from apps.sms.services import clean_email, clean_phone, parse_pasted_tokens, sanitize_sms_gsm7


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
    max_segments_per_job = forms.IntegerField(
        min_value=1, max_value=50000, required=False, initial=1200
    )
    daily_segment_cap = forms.IntegerField(
        min_value=1, max_value=100000, required=False, initial=1500
    )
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
        body = sanitize_sms_gsm7(self.cleaned_data.get("body")).strip()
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
        body = sanitize_sms_gsm7(self.cleaned_data.get("template_body")).strip()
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
        msg = sanitize_sms_gsm7(self.cleaned_data.get("message")).strip()
        if not msg:
            raise forms.ValidationError("Message text is required.")
        return msg


class DriverEmailSettingsForm(forms.Form):
    """Admin-only configuration form for Driver Emailing (Google Workspace Gmail API)."""

    MAX_SA_FILE_BYTES = 256 * 1024  # 256 KB

    is_enabled = forms.BooleanField(required=False)
    from_email = forms.EmailField(required=True, initial="drive@qmltaxi.com")
    from_display_name = forms.CharField(max_length=120, required=True)
    reply_to = forms.EmailField(required=False)
    daily_send_cap = forms.IntegerField(min_value=1, max_value=2000, initial=1500)
    batch_size = forms.IntegerField(min_value=1, max_value=200, initial=25)
    pacing_ms = forms.IntegerField(min_value=0, max_value=5000, initial=350)
    service_account_json = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    service_account_file = forms.FileField(required=False)
    clear_service_account_override = forms.BooleanField(required=False)

    def clean_from_email(self) -> str:
        val = clean_email(self.cleaned_data.get("from_email"))
        if not val:
            raise forms.ValidationError("Enter a valid delegated sender email address.")
        return val

    def clean_from_display_name(self) -> str:
        val = (self.cleaned_data.get("from_display_name") or "").strip()
        if not val:
            raise forms.ValidationError("Sender display name is required.")
        return val

    def clean_reply_to(self) -> str:
        return clean_email(self.cleaned_data.get("reply_to"))

    def clean_service_account_json(self) -> str:
        from apps.notifications.models import validate_service_account_json

        raw = (self.cleaned_data.get("service_account_json") or "").strip()
        if not raw:
            return ""
        try:
            validate_service_account_json(raw)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return raw

    def clean(self):
        from apps.notifications.models import validate_service_account_json

        cleaned = super().clean()
        raw_json = cleaned.get("service_account_json") or ""
        uploaded_file = cleaned.get("service_account_file")
        if not raw_json and uploaded_file is not None:
            if uploaded_file.size > self.MAX_SA_FILE_BYTES:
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


class OutreachContactForm(forms.Form):
    """Reusable non-driver contact (bosses, owners, office staff) for monthly outreach."""

    name = forms.CharField(max_length=120, required=True)
    role_label = forms.CharField(max_length=80, required=False, initial="Management")
    phone = forms.CharField(max_length=25, required=False)
    email = forms.EmailField(required=False)
    is_active = forms.BooleanField(required=False, initial=True)

    def clean_name(self) -> str:
        val = (self.cleaned_data.get("name") or "").strip()
        if not val:
            raise forms.ValidationError("Contact name is required.")
        return val

    def clean_role_label(self) -> str:
        return (self.cleaned_data.get("role_label") or "").strip()[:80] or "Management"

    def clean_phone(self) -> str:
        raw = (self.cleaned_data.get("phone") or "").strip()
        if not raw:
            return ""
        cleaned = clean_phone(raw)
        if not cleaned:
            raise forms.ValidationError(
                "Enter a valid 10- or 11-digit US phone number (e.g. 718-555-1234)."
            )
        return cleaned

    def clean_email(self) -> str:
        raw = (self.cleaned_data.get("email") or "").strip()
        if not raw:
            return ""
        cleaned = clean_email(raw)
        if not cleaned:
            raise forms.ValidationError("Enter a valid email address.")
        return cleaned

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("phone") and not cleaned.get("email"):
            raise forms.ValidationError(
                "Provide at least a valid phone number or email address for this contact."
            )
        return cleaned


class MonthlyOutreachRuleForm(forms.Form):
    """Recurring day(s)-of-month + Eastern Time outreach rule form for SMS and/or Email."""

    AUDIENCE_MODE_CHOICES = (
        ("none", "Saved Extra Contacts Only (No Fleet Drivers)"),
        ("entire_fleet", "Entire Active Fleet"),
        ("lease_type", "By Lease Type"),
        ("wav_only", "WAV Medallions Only"),
        ("medallions", "Specific Medallions"),
        ("drivers", "Specific Driver Hacks"),
    )
    AUDIENCE_ROLE_CHOICES = (
        ("ALL", "All Drivers (Primary + Secondary)"),
        ("PRIMARY", "Primary Drivers Only"),
        ("SECONDARY", "Secondary Drivers Only"),
    )
    LEASE_TYPE_CHOICES = (
        ("DOV", "DOV"),
        ("WKLY", "WKLY"),
        ("MANAGER", "MANAGER"),
        ("MOD", "MOD"),
    )

    title = forms.CharField(max_length=120, required=True)
    channel = forms.ChoiceField(
        choices=MonthlyOutreachRule.Channel.choices,
        required=True,
        initial=MonthlyOutreachRule.Channel.SMS,
    )
    days_of_month = forms.MultipleChoiceField(
        choices=[(str(d), str(d)) for d in range(1, 32)],
        required=True,
    )
    trigger_time = forms.TimeField(
        required=True,
        input_formats=["%H:%M", "%H:%M:%S"],
    )
    audience_mode = forms.ChoiceField(
        choices=AUDIENCE_MODE_CHOICES,
        required=True,
        initial="entire_fleet",
    )
    audience_role = forms.ChoiceField(
        choices=AUDIENCE_ROLE_CHOICES,
        required=False,
        initial="ALL",
    )
    audience_lease_types = forms.MultipleChoiceField(
        choices=LEASE_TYPE_CHOICES,
        required=False,
    )
    audience_unpaid_only = forms.BooleanField(required=False)
    audience_tokens = forms.CharField(required=False)
    dedupe_by_phone = forms.BooleanField(required=False, initial=True)
    extra_contact_ids = forms.ModelMultipleChoiceField(
        queryset=OutreachContact.objects.all(),
        required=False,
    )
    sms_body = forms.CharField(max_length=MAX_SMS_LENGTH, required=False)
    email_subject = forms.CharField(max_length=255, required=False)
    email_body = forms.CharField(required=False)
    inline_image_position = forms.ChoiceField(
        choices=InlineImagePosition.choices,
        required=False,
        initial=InlineImagePosition.BOTTOM,
    )
    inline_image_alt = forms.CharField(max_length=160, required=False)
    remove_inline_image = forms.BooleanField(required=False)
    is_active = forms.BooleanField(required=False)

    def clean_title(self) -> str:
        val = (self.cleaned_data.get("title") or "").strip()
        if not val:
            raise forms.ValidationError("Rule title is required.")
        return val

    def clean_days_of_month(self) -> list[int]:
        days = normalize_days_of_month(self.cleaned_data.get("days_of_month") or [])
        if not days:
            raise forms.ValidationError("Select at least one day of the month (1–31).")
        return days

    def clean_sms_body(self) -> str:
        return sanitize_sms_gsm7(self.cleaned_data.get("sms_body")).strip()

    def clean_email_subject(self) -> str:
        return (self.cleaned_data.get("email_subject") or "").strip()[:255]

    def clean_email_body(self) -> str:
        return (self.cleaned_data.get("email_body") or "").strip()

    def clean_inline_image_position(self) -> str:
        val = (self.cleaned_data.get("inline_image_position") or "").strip().upper()
        if val not in InlineImagePosition.values:
            return InlineImagePosition.BOTTOM
        return val

    def clean_inline_image_alt(self) -> str:
        return (self.cleaned_data.get("inline_image_alt") or "").strip()[:160]

    def clean(self):
        cleaned = super().clean()
        channel = cleaned.get("channel") or MonthlyOutreachRule.Channel.SMS
        uses_sms = channel in (MonthlyOutreachRule.Channel.SMS, MonthlyOutreachRule.Channel.BOTH)
        uses_email = channel in (MonthlyOutreachRule.Channel.EMAIL, MonthlyOutreachRule.Channel.BOTH)

        if uses_sms and not cleaned.get("sms_body"):
            self.add_error("sms_body", "SMS message body is required when channel includes SMS.")
        if uses_email:
            if not cleaned.get("email_subject"):
                self.add_error(
                    "email_subject",
                    "Email subject is required when channel includes Email.",
                )
            if not cleaned.get("email_body"):
                self.add_error(
                    "email_body",
                    "Email body is required when channel includes Email.",
                )

        mode = cleaned.get("audience_mode") or "none"
        tokens = parse_pasted_tokens(cleaned.get("audience_tokens") or "")
        lease_types = list(cleaned.get("audience_lease_types") or [])
        extra_contacts = cleaned.get("extra_contact_ids")

        if mode == "lease_type" and not lease_types:
            self.add_error(
                "audience_lease_types",
                "Select at least one lease type (DOV, WKLY, MANAGER, MOD).",
            )
        if mode in ("medallions", "drivers") and not tokens:
            self.add_error(
                "audience_tokens",
                f"Enter at least one {'medallion' if mode == 'medallions' else 'driver hack license'}.",
            )
        if mode == "none" and (extra_contacts is None or not extra_contacts.exists()):
            raise forms.ValidationError(
                "Select a fleet audience or check at least one saved Extra Contact."
            )

        cleaned["_parsed_tokens"] = tokens
        return cleaned

    def build_audience_spec(self) -> dict:
        data = self.cleaned_data
        mode = data.get("audience_mode") or "none"
        if mode == "none":
            return {"mode": "none"}
        if mode == "entire_fleet":
            return {
                "mode": "entire_fleet",
                "dedupe_by_phone": bool(data.get("dedupe_by_phone", True)),
            }
        spec: dict = {
            "mode": mode,
            "role": data.get("audience_role") or "ALL",
            "unpaid_only": bool(data.get("audience_unpaid_only")),
            "wav_only": mode == "wav_only",
            "dedupe_by_phone": bool(data.get("dedupe_by_phone", True)),
        }
        if mode == "lease_type":
            spec["lease_types"] = list(data.get("audience_lease_types") or [])
        elif mode == "medallions":
            spec["medallions"] = list(data.get("_parsed_tokens") or [])
        elif mode == "drivers":
            spec["driver_hacks"] = list(data.get("_parsed_tokens") or [])
        return spec
