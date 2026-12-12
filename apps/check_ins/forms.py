import re

from django import forms

from apps.check_ins.models import (
    REDUNDANT_REASON_RELATIONSHIPS,
    CheckInAssignee,
    CheckInRecord,
)

BUY_OR_SELL_CHOICES = (
    ("", "Select..."),
    ("Buy", "Buy"),
    ("Sell", "Sell"),
    ("Buy/Sell", "Buy / Sell"),
)

HAS_LOAN_CHOICES = (
    ("", "Not specified"),
    ("yes", "Yes"),
    ("no", "No"),
)


class CheckInCreateForm(forms.ModelForm):
    has_medallion_loan = forms.ChoiceField(
        choices=HAS_LOAN_CHOICES,
        required=False,
    )
    buy_or_sell = forms.ChoiceField(
        choices=BUY_OR_SELL_CHOICES,
        required=False,
    )
    assigned_to = forms.ModelChoiceField(
        queryset=CheckInAssignee.objects.filter(is_active=True),
        required=False,
        empty_label="Leave Unassigned (Assign Later)",
    )

    class Meta:
        model = CheckInRecord
        fields = [
            "relationship",
            "hack_license",
            "medallion_no",
            "visitor_name",
            "phone",
            "email",
            "driver_role_snapshot",
            "lease_type_snapshot",
            "reason_for_visit",
            "how_heard",
            "buy_or_sell",
            "owner_medallions_or_corp",
            "has_medallion_loan",
            "loan_payoff_estimate",
            "assigned_to",
        ]

    def clean_has_medallion_loan(self):
        val = (self.cleaned_data.get("has_medallion_loan") or "").strip().lower()
        if val in ("yes", "true", "1"):
            return True
        if val in ("no", "false", "0"):
            return False
        return None

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("relationship") in REDUNDANT_REASON_RELATIONSHIPS:
            cleaned["reason_for_visit"] = ""
        visitor_name = (cleaned.get("visitor_name") or "").strip()
        hack_license = (cleaned.get("hack_license") or "").strip()
        owner_corp = (cleaned.get("owner_medallions_or_corp") or "").strip()
        if not visitor_name and not hack_license and not owner_corp:
            raise forms.ValidationError(
                "Please enter at least a Visitor Name, Hack License, or Medallion / Corp Name."
            )
        return cleaned


class SlackCheckInSettingsForm(forms.Form):
    is_enabled = forms.BooleanField(required=False)
    channel_label = forms.CharField(max_length=80, required=False)
    webhook_url = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "new-password",
                "placeholder": "Leave blank to keep saved webhook URL",
            }
        ),
    )

    def clean_channel_label(self) -> str:
        return (self.cleaned_data.get("channel_label") or "").strip() or "#check-in"

    def clean_webhook_url(self) -> str:
        raw = (self.cleaned_data.get("webhook_url") or "").strip()
        if raw and not raw.startswith("https://"):
            raise forms.ValidationError(
                "Slack Incoming Webhook URL must begin with https://"
            )
        return raw


class CheckInAssigneeForm(forms.ModelForm):
    class Meta:
        model = CheckInAssignee
        fields = [
            "name",
            "is_group",
            "slack_user_ids",
            "member_labels",
            "sort_order",
            "is_active",
        ]

    def clean_name(self) -> str:
        return (self.cleaned_data.get("name") or "").strip()

    def clean_slack_user_ids(self) -> str:
        raw = (self.cleaned_data.get("slack_user_ids") or "").strip()
        if not raw:
            return ""
        tokens = re.split(r"[,\s]+", raw)
        cleaned: list[str] = []
        seen: set[str] = set()
        for token in tokens:
            uid = token.strip().lstrip("<@").rstrip(">").strip()
            if uid and uid not in seen:
                seen.add(uid)
                cleaned.append(uid)
        return ",".join(cleaned)

    def clean_member_labels(self) -> str:
        return (self.cleaned_data.get("member_labels") or "").strip()
