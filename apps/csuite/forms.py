from decimal import Decimal

from django import forms

from apps.csuite.models import (
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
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
            else:
                field.widget.attrs.setdefault("class", INPUT_CSS)


class CsuiteSettingsForm(_StyledModelForm):
    class Meta:
        model = CsuiteSettings
        fields = [
            "target_growth_rate_pct",
            "retirement_years",
            "hybrid_cost",
            "wav_cost",
            "wav_weight_pct",
            "future_cars_down_pct",
            "car_loan_ltv_pct",
            "car_loan_interest_rate_pct",
            "car_loan_term_months",
            "base_lease_rate_monthly",
            "medallion_market_value",
            "exec_payroll_annual",
            "goal_margin_low_pct",
            "goal_margin_high_pct",
            "link_live_tif_forecast",
            "use_live_weekly_baselines",
            "average_lease_weekly",
            "inventory_rate",
            "cc_per_med_6wk_avg",
            "cc_processing_rate",
            "medallions_1_year_ago",
        ]

    def clean_retirement_years(self):
        val = self.cleaned_data["retirement_years"]
        if val <= Decimal("0"):
            raise forms.ValidationError("Retirement years must be greater than 0.")
        return val


class MedallionLoanForm(_StyledModelForm):
    class Meta:
        model = MedallionLoan
        fields = [
            "medallion_no",
            "company",
            "lender",
            "loan_number",
            "lien_placed",
            "initial_note",
            "note_b",
            "term_length",
            "origination_date",
            "maturity_date",
            "monthly_payment",
            "fee_collected",
            "note_a_interest_rate",
            "note_b_interest_rate",
            "note_b_balloon",
            "accrued_interest",
            "principal_transfer",
            "manual_balance_override",
            "is_active",
            "notes",
        ]
        widgets = {
            "origination_date": forms.DateInput(attrs={"type": "date"}),
            "maturity_date": forms.DateInput(attrs={"type": "date"}),
        }


class VehicleLoanForm(_StyledModelForm):
    class Meta:
        model = VehicleLoan
        fields = [
            "vin",
            "medallion_override",
            "vehicle_year",
            "make",
            "model",
            "is_wav",
            "holding_corp",
            "purchase_price",
            "fee_collected",
            "loan_amount",
            "down_payment",
            "lender",
            "loan_number",
            "term_length",
            "origination_date",
            "maturity_date",
            "interest_rate",
            "manual_payment_override",
            "manual_balance_override",
            "is_active",
            "notes",
        ]
        widgets = {
            "origination_date": forms.DateInput(attrs={"type": "date"}),
            "maturity_date": forms.DateInput(attrs={"type": "date"}),
        }


class SbaLoanForm(_StyledModelForm):
    class Meta:
        model = SbaLoan
        fields = [
            "company",
            "lender",
            "loan_number",
            "note_a",
            "term_length",
            "origination_date",
            "maturity_date",
            "monthly_payment",
            "interest_rate",
            "balloon",
            "manual_balance_override",
            "is_active",
            "notes",
        ]
        widgets = {
            "origination_date": forms.DateInput(attrs={"type": "date"}),
            "maturity_date": forms.DateInput(attrs={"type": "date"}),
        }


class MedallionDistributionForm(_StyledModelForm):
    class Meta:
        model = MedallionDistribution
        fields = [
            "medallion_no",
            "corporation",
            "monthly_distribution",
            "lender_override",
            "is_active",
            "notes",
        ]


class MedallionOwnershipForm(_StyledModelForm):
    class Meta:
        model = MedallionOwnership
        fields = [
            "medallion_no",
            "corporation",
            "owner",
            "shares",
            "beneficial_owner",
            "note",
        ]


class RecurringLineItemForm(_StyledModelForm):
    class Meta:
        model = RecurringLineItem
        fields = [
            "sort_order",
            "account",
            "description",
            "category",
            "occurrence",
            "calc_mode",
            "per_car_amount",
            "monthly_amount",
            "annual_amount",
            "weekly_amount",
            "linked_lender",
            "reference_account",
            "percent_factor",
            "is_active",
            "note",
        ]
