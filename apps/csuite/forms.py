import re
from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from apps.csuite.finance_math import TWO_PLACES, edate
from apps.csuite.models import (
    CsuiteReportEmailConfig,
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    PartnerGroup,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    detect_wav_vehicle,
)
from apps.csuite.services import is_add_back_category

INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm "
    "text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
)
CHECKBOX_CSS = "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"
HUNDRED = Decimal("100")
RATE_Q = Decimal("0.00001")


def _decimal_rate_to_pct(val: Decimal | None) -> Decimal:
    if val is None:
        return Decimal("0.000")
    return (Decimal(val) * HUNDRED).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def _pct_to_decimal_rate(val: Decimal | None) -> Decimal:
    if val is None:
        return Decimal("0.00000")
    return (Decimal(val) / HUNDRED).quantize(RATE_Q, rounding=ROUND_HALF_UP)


def _normalize_outflow(val: Decimal | None) -> Decimal:
    if val is None:
        return Decimal("0.00")
    d = Decimal(val).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return -d if d > Decimal("0.00") else d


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
            "goal_margin_low_pct",
            "goal_margin_high_pct",
            "link_live_tif_forecast",
            "link_live_liability_insurance",
            "link_live_workers_comp",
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
    note_a_interest_rate = forms.DecimalField(
        label="Note A Interest Rate (%)",
        max_digits=7,
        decimal_places=3,
        required=False,
        initial=Decimal("0.000"),
        help_text="Enter as a percentage (e.g. 4.00 for 4%).",
    )
    note_b_interest_rate = forms.DecimalField(
        label="Note B Interest Rate (%)",
        max_digits=7,
        decimal_places=3,
        required=False,
        initial=Decimal("0.000"),
        help_text="Enter as a percentage (e.g. 4.00 for 4%).",
    )

    PRIMARY_FIELDS = (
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
        "is_active",
        "notes",
    )
    ADVANCED_FIELDS = (
        "note_b_interest_rate",
        "note_b_balloon",
        "accrued_interest",
        "principal_transfer",
        "manual_balance_override",
    )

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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["monthly_payment"].help_text = "Stored as cash outflow (-). Positive entries auto-convert to negative."
        self.fields["maturity_date"].help_text = "Leave blank to auto-calculate via EDATE(Origination, Term)."
        self.fields["medallion_no"].widget.attrs.update({
            "data-autofield-trigger": "Bekman's Lookup",
        })
        self.fields["company"].widget.attrs.update({
            "data-autofield": "lookup",
            "data-autofield-source": "Medallion",
            "data-autofield-group": "csuite-med",
        })
        self.fields["maturity_date"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "EDATE(Orig, Term)",
        })
        for opt_field in ("note_b", "fee_collected", "note_b_balloon", "accrued_interest", "principal_transfer"):
            self.fields[opt_field].required = False
        if not self.is_bound and self.instance and self.instance.pk:
            self.initial["note_a_interest_rate"] = _decimal_rate_to_pct(self.instance.note_a_interest_rate)
            self.initial["note_b_interest_rate"] = _decimal_rate_to_pct(self.instance.note_b_interest_rate)

    def clean_note_a_interest_rate(self):
        return _pct_to_decimal_rate(self.cleaned_data.get("note_a_interest_rate"))

    def clean_note_b_interest_rate(self):
        return _pct_to_decimal_rate(self.cleaned_data.get("note_b_interest_rate"))

    def clean_monthly_payment(self):
        return _normalize_outflow(self.cleaned_data.get("monthly_payment"))

    def clean(self):
        cleaned = super().clean()
        for opt_field in ("note_b", "fee_collected", "note_b_balloon", "accrued_interest", "principal_transfer"):
            if cleaned.get(opt_field) is None:
                cleaned[opt_field] = Decimal("0.00")

        orig = cleaned.get("origination_date")
        term = int(cleaned.get("term_length") or 0)
        if not cleaned.get("maturity_date") and orig and term > 0:
            cleaned["maturity_date"] = edate(orig, term)

        med = (cleaned.get("medallion_no") or "").strip().upper()
        if med and not (cleaned.get("company") or "").strip():
            dist = MedallionDistribution.objects.filter(medallion_no=med).first()
            if dist and dist.corporation:
                cleaned["company"] = dist.corporation
        return cleaned


class VehicleLoanForm(_StyledModelForm):
    interest_rate = forms.DecimalField(
        label="Interest Rate (%)",
        max_digits=7,
        decimal_places=3,
        required=False,
        help_text="Enter as a percentage (e.g. 10.50 for 10.5%). Defaults to C-Suite car loan rate.",
    )
    custom_loan_amount = forms.BooleanField(
        required=False,
        label="Custom Loan Amount (override LTV autofill)",
    )

    PRIMARY_FIELDS = (
        "vin",
        "purchase_price",
        "fee_collected",
        "lender",
        "loan_number",
        "term_length",
        "origination_date",
        "interest_rate",
        "maturity_date",
        "vehicle_year",
        "make",
        "model",
        "is_wav",
        "holding_corp",
        "medallion_override",
        "is_active",
        "notes",
    )
    ADVANCED_FIELDS = (
        "custom_loan_amount",
        "loan_amount",
        "down_payment",
        "manual_payment_override",
        "manual_balance_override",
    )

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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        cfg = CsuiteSettings.get_solo()
        for opt_field in ("fee_collected", "loan_amount", "down_payment", "term_length", "maturity_date"):
            self.fields[opt_field].required = False
        self.fields["maturity_date"].help_text = "Leave blank to auto-calculate via EDATE(Origination, Term)."
        self.fields["loan_amount"].help_text = f"Auto-computed as {cfg.car_loan_ltv_pct:.0f}% LTV × Purchase Price + Fee unless Custom Loan Amount is checked."
        self.fields["down_payment"].help_text = "Auto-computed as Purchase Price − Loan Amount."
        self.fields["manual_payment_override"].help_text = "Optional override; stored as cash outflow (-)."

        self.fields["vin"].widget.attrs.update({
            "data-autofield-trigger": "Bekman's Lookup",
        })
        for vin_field in ("vehicle_year", "make", "model", "is_wav", "holding_corp"):
            self.fields[vin_field].widget.attrs.update({
                "data-autofield": "lookup",
                "data-autofield-source": "VIN",
                "data-autofield-group": "csuite-vin",
            })
        self.fields["maturity_date"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "EDATE(Orig, Term)",
        })
        self.fields["loan_amount"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "LTV × Price + Fee",
        })
        self.fields["down_payment"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "Price − Loan",
        })

        if not self.is_bound:
            if self.instance and self.instance.pk:
                self.initial["interest_rate"] = _decimal_rate_to_pct(self.instance.interest_rate)
                # Detect if existing record has a custom loan amount distinct from default LTV formula
                ltv = Decimal(cfg.car_loan_ltv_pct) / HUNDRED
                expected_amt = (
                    Decimal(self.instance.purchase_price or Decimal("0.00")) * ltv
                    + Decimal(self.instance.fee_collected or Decimal("0.00"))
                ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                if (
                    self.instance.loan_amount
                    and self.instance.purchase_price
                    and abs(self.instance.loan_amount - expected_amt) > Decimal("0.05")
                ):
                    self.initial["custom_loan_amount"] = True
                    self.fields["loan_amount"].widget.attrs["data-autofield-start-unlocked"] = "true"
                    self.fields["down_payment"].widget.attrs["data-autofield-start-unlocked"] = "true"
            else:
                self.initial.setdefault("fee_collected", Decimal("55.00"))
                self.initial.setdefault("term_length", cfg.car_loan_term_months or 36)
                self.initial.setdefault("interest_rate", cfg.car_loan_interest_rate_pct)

    def clean_interest_rate(self):
        val = self.cleaned_data.get("interest_rate")
        if val is None:
            cfg = CsuiteSettings.get_solo()
            return _pct_to_decimal_rate(cfg.car_loan_interest_rate_pct)
        return _pct_to_decimal_rate(val)

    def clean_manual_payment_override(self):
        val = self.cleaned_data.get("manual_payment_override")
        if val is None:
            return None
        return _normalize_outflow(val)

    def clean(self):
        cleaned = super().clean()
        cfg = CsuiteSettings.get_solo()
        price = Decimal(cleaned.get("purchase_price") or Decimal("0.00"))
        fee = Decimal(cleaned.get("fee_collected") or Decimal("0.00"))
        cleaned["fee_collected"] = fee.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        term = int(cleaned.get("term_length") or 0) or (cfg.car_loan_term_months or 36)
        cleaned["term_length"] = term

        use_custom_amt = bool(cleaned.get("custom_loan_amount"))
        raw_loan_amt = cleaned.get("loan_amount")
        if use_custom_amt and raw_loan_amt is not None and raw_loan_amt > Decimal("0.00"):
            loan_amt = Decimal(raw_loan_amt).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        elif not use_custom_amt or raw_loan_amt is None or raw_loan_amt == Decimal("0.00"):
            ltv = Decimal(cfg.car_loan_ltv_pct) / HUNDRED
            loan_amt = (price * ltv + fee).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        else:
            loan_amt = Decimal(raw_loan_amt).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        cleaned["loan_amount"] = loan_amt

        raw_down = cleaned.get("down_payment")
        if not use_custom_amt or raw_down is None:
            cleaned["down_payment"] = (price - loan_amt).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        else:
            cleaned["down_payment"] = Decimal(raw_down).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        orig = cleaned.get("origination_date")
        if not cleaned.get("maturity_date") and orig and term > 0:
            cleaned["maturity_date"] = edate(orig, term)

        make = cleaned.get("make") or ""
        model = cleaned.get("model") or ""
        if detect_wav_vehicle(make, model):
            cleaned["is_wav"] = True
        return cleaned


class SbaLoanForm(_StyledModelForm):
    interest_rate = forms.DecimalField(
        label="Note A Interest Rate (%)",
        max_digits=7,
        decimal_places=3,
        required=False,
        initial=Decimal("3.000"),
        help_text="Enter as a percentage (e.g. 3.00 for 3%).",
    )

    PRIMARY_FIELDS = (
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
        "is_active",
        "notes",
    )
    ADVANCED_FIELDS = ("manual_balance_override",)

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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["monthly_payment"].help_text = "Stored as cash outflow (-). Positive entries auto-convert to negative."
        self.fields["maturity_date"].help_text = "Leave blank to auto-calculate via EDATE(Origination, Term)."
        self.fields["maturity_date"].widget.attrs.update({
            "data-autofield": "calc",
            "data-autofield-formula": "EDATE(Orig, Term)",
        })
        self.fields["balloon"].required = False
        if not self.is_bound and self.instance and self.instance.pk:
            self.initial["interest_rate"] = _decimal_rate_to_pct(self.instance.interest_rate)

    def clean_interest_rate(self):
        return _pct_to_decimal_rate(self.cleaned_data.get("interest_rate"))

    def clean_monthly_payment(self):
        return _normalize_outflow(self.cleaned_data.get("monthly_payment"))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("balloon") is None:
            cleaned["balloon"] = Decimal("0.00")
        orig = cleaned.get("origination_date")
        term = int(cleaned.get("term_length") or 0)
        if not cleaned.get("maturity_date") and orig and term > 0:
            cleaned["maturity_date"] = edate(orig, term)
        return cleaned


class MedallionDistributionForm(_StyledModelForm):
    class Meta:
        model = MedallionDistribution
        fields = [
            "medallion_no",
            "corporation",
            "monthly_distribution",
            "lender_override",
            "exclude_from_excess",
            "is_active",
            "notes",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["exclude_from_excess"].label = "Exclude from Excess Lease"
        self.fields["exclude_from_excess"].help_text = (
            "Treat the entire distribution as a true Base / 3rd-Party operating lease cost "
            "(no Excess Lease or Loan-Over-Base add-back). 100% Public medallions are excluded automatically."
        )

    def save(self, commit=True):
        obj = super().save(commit=False)
        # Confirming or editing a distribution clears the auto-synced needs_setup flag
        obj.needs_setup = False
        if commit:
            obj.save()
        return obj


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
            "partner_group",
            "beneficial_owner",
            "is_active",
            "note",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].widget.attrs["list"] = "csuite-category-options"
        self.fields["category"].help_text = (
            "Use 'Add Backs' for executive salaries & discretionary owner expenses "
            "(auto-saved as negative cash outflows and added back to Net Profit)."
        )
        self.fields["calc_mode"].help_text = (
            "Use Fixed Monthly / Fixed Annual for Office Liability & Office Workers' Comp. "
            "Live Insurance modes apply strictly to Fleet / Driver policies."
        )
        self.fields["partner_group"].required = False
        self.fields["partner_group"].label = "Profit Flow Partner Group"
        self.fields["partner_group"].help_text = (
            "For Executive Distributions & Add Backs: attribute to Messados, Georgiton, or 50/50 Shared."
        )
        self.fields["beneficial_owner"].label = "Profit Flow Beneficial Owner (Optional)"
        self.fields["beneficial_owner"].help_text = (
            "Optional individual/family label (e.g. Messados Family, Georgiton Family) for Profit Flow rollups."
        )

    def clean_partner_group(self):
        return self.cleaned_data.get("partner_group") or PartnerGroup.UNASSIGNED

    def clean(self):
        cleaned = super().clean()
        if is_add_back_category(cleaned.get("category") or ""):
            for fname in ("monthly_amount", "annual_amount", "weekly_amount"):
                val = cleaned.get(fname)
                if val is not None and val > Decimal("0.00"):
                    cleaned[fname] = _normalize_outflow(val)
            per_car = cleaned.get("per_car_amount")
            if per_car is not None and per_car > Decimal("0.0000"):
                cleaned["per_car_amount"] = -Decimal(per_car).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
        return cleaned


HOUR_CHOICES_EST = [
    (h, f"{12 if h % 12 == 0 else h % 12}:00 {'AM' if h < 12 else 'PM'} EST")
    for h in range(24)
]


class CsuiteReportEmailConfigForm(_StyledModelForm):
    send_hour_est = forms.TypedChoiceField(
        label="Send Hour (EST)",
        choices=HOUR_CHOICES_EST,
        coerce=int,
    )

    class Meta:
        model = CsuiteReportEmailConfig
        fields = [
            "is_enabled",
            "sender_email",
            "sender_name",
            "recipients",
            "include_weekly_report",
            "include_driver_health",
            "send_day_of_week",
            "send_hour_est",
            "require_locked_week",
            "subject_template",
            "custom_intro",
        ]
        widgets = {
            "recipients": forms.Textarea(
                attrs={
                    "rows": 2,
                    "placeholder": "exec1@qmltaxi.com, exec2@qmltaxi.com",
                }
            ),
            "custom_intro": forms.Textarea(
                attrs={
                    "rows": 2,
                    "placeholder": "Optional executive summary note included at the top of the email...",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sender_email"].help_text = (
            "Must be a Google Workspace @qmltaxi.com address authorized under Domain-Wide Delegation."
        )
        self.fields["subject_template"].help_text = (
            "Placeholders: {week_number}, {week_start}, {week_end}, {week_range}"
        )

    def clean_sender_email(self):
        email = (self.cleaned_data.get("sender_email") or "").strip()
        if not email:
            raise forms.ValidationError("Sender email is required.")
        validate_email(email)
        return email

    def clean_recipients(self):
        raw = self.cleaned_data.get("recipients") or ""
        tokens = [t.strip() for t in re.split(r"[,;\r\n]+", raw) if t.strip()]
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
                f"Invalid recipient email(s): {', '.join(invalid)}"
            )
        return ", ".join(valid)

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("include_weekly_report") and not cleaned.get("include_driver_health"):
            raise forms.ValidationError(
                "Select at least one report (Weekly Executive Report or Driver Health)."
            )
        if cleaned.get("is_enabled") and not (cleaned.get("recipients") or "").strip():
            self.add_error(
                "recipients",
                "Enter at least one executive recipient before enabling automated emails.",
            )
        return cleaned

