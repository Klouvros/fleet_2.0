from decimal import Decimal

from django import forms

from apps.tif.models import TifEnrollment, TifPayment, TifQuarterRecord, TifSettings


class TifSettingsForm(forms.ModelForm):
    class Meta:
        model = TifSettings
        fields = [
            "wav_model_keywords",
            "auto_create_on_hack_up",
            "app_email_enabled",
            "app_notification_recipients",
            "default_hack_up_amount",
            "default_quarterly_rate",
            "trip_threshold",
            "missing_payment_grace_days",
            "hack_up_payment_overdue_days",
            "operational_miss_rate_pct",
            "forecast_fleet_scope",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["hack_up_payment_overdue_days"].required = False

    def clean_hack_up_payment_overdue_days(self):
        val = self.cleaned_data.get("hack_up_payment_overdue_days")
        if val in (None, ""):
            return self.instance.hack_up_payment_overdue_days or 60
        if int(val) < 1:
            raise forms.ValidationError("Must be at least 1 day.")
        return int(val)

    def clean_wav_model_keywords(self) -> str:
        val = (self.cleaned_data.get("wav_model_keywords") or "").strip()
        if not val:
            raise forms.ValidationError("Enter at least one WAV model keyword (e.g. Sienna, Transit, NV200).")
        return val


class TifEnrollmentForm(forms.ModelForm):
    class Meta:
        model = TifEnrollment
        fields = [
            "medallion_no",
            "vin",
            "vehicle_model",
            "status",
            "initial_hack_up_date",
            "expiration_date",
            "application_sent_date",
            "expected_hack_up_amount",
            "hack_up_paid_amount",
            "hack_up_paid_date",
            "expected_quarterly_rate",
            "max_quarters",
            "removed_date",
            "former_medallion",
            "notes",
        ]

    def clean_medallion_no(self) -> str:
        val = (self.cleaned_data.get("medallion_no") or "").strip().upper()
        if not val:
            raise forms.ValidationError("Medallion number is required.")
        return val


class TifSinglePaymentForm(forms.Form):
    payment_date = forms.DateField(required=True)
    medallion_no = forms.CharField(max_length=20, required=True)
    amount = forms.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    payment_type = forms.ChoiceField(choices=TifPayment.PaymentType.choices, required=True)
    quarter_year = forms.IntegerField(required=False, min_value=2018, max_value=2050)
    quarter_num = forms.IntegerField(required=False, min_value=1, max_value=4)
    bank_reference = forms.CharField(max_length=120, required=False)
    notes = forms.CharField(max_length=255, required=False)

    def clean_medallion_no(self) -> str:
        return (self.cleaned_data.get("medallion_no") or "").strip().upper()


class TifQuarterUpdateForm(forms.Form):
    status = forms.ChoiceField(choices=TifQuarterRecord.Status.choices, required=True)
    paid_amount = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal("0.00"), required=False
    )
    paid_date = forms.DateField(required=False)
    trip_count_override = forms.IntegerField(required=False, min_value=0)
    notes = forms.CharField(max_length=200, required=False)
