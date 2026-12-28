from __future__ import annotations

from decimal import Decimal

from django import forms

from apps.core.time_utils import eastern_today
from apps.parts_audit.email_services import parse_digest_recipients
from apps.parts_audit.models import (
    KNOWN_VENDOR_NAMES,
    PartsAuditSettings,
    PartsCatalogItem,
    PartsVendorQuote,
)

INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm "
    "text-slate-900 focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900"
)
MAX_WORKBOOK_UPLOAD_BYTES = 15 * 1024 * 1024


class PartsAuditSettingsForm(forms.ModelForm):
    excluded_stock_vendor_ids_csv = forms.CharField(
        label="Excluded Stock Vendor IDs (comma-separated)",
        required=False,
        help_text="Vendor IDs excluded from STOCK_DUMP alerts (e.g., 5 for Durable Tires).",
        widget=forms.TextInput(attrs={"class": INPUT_CSS, "placeholder": "5"}),
    )

    class Meta:
        model = PartsAuditSettings
        fields = [
            "price_breach_pct",
            "wrong_vendor_pct",
            "auto_drift_pct",
            "auto_drift_min_variance_usd",
            "stock_dump_threshold_usd",
            "repeat_order_days",
            "warranty_repeat_days",
            "sku_outlier_multiplier",
            "weekly_digest_enabled",
            "weekly_digest_recipients",
            "weekly_digest_hour_et",
        ]
        widgets = {
            "price_breach_pct": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "0.1", "min": "0"}),
            "wrong_vendor_pct": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "0.1", "min": "0"}),
            "auto_drift_pct": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "0.1", "min": "0"}),
            "auto_drift_min_variance_usd": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "1", "min": "0"}),
            "stock_dump_threshold_usd": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "1", "min": "0"}),
            "repeat_order_days": forms.NumberInput(attrs={"class": INPUT_CSS, "min": "1", "max": "365"}),
            "warranty_repeat_days": forms.NumberInput(attrs={"class": INPUT_CSS, "min": "1", "max": "730"}),
            "sku_outlier_multiplier": forms.NumberInput(attrs={"class": INPUT_CSS, "step": "0.1", "min": "1.1"}),
            "weekly_digest_enabled": forms.CheckboxInput(attrs={"class": "rounded border-slate-400"}),
            "weekly_digest_recipients": forms.Textarea(
                attrs={"class": INPUT_CSS, "rows": 2, "placeholder": "kosta@qmltaxi.com, manager@qmltaxi.com"}
            ),
            "weekly_digest_hour_et": forms.NumberInput(attrs={"class": INPUT_CSS, "min": "0", "max": "23"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            ids = self.instance.get_excluded_stock_vendor_id_set()
            self.fields["excluded_stock_vendor_ids_csv"].initial = ", ".join(
                str(i) for i in sorted(ids)
            )

    def clean_excluded_stock_vendor_ids_csv(self) -> list[int]:
        raw = (self.cleaned_data.get("excluded_stock_vendor_ids_csv") or "").strip()
        if not raw:
            return []
        result: list[int] = []
        for token in raw.split(","):
            t = token.strip()
            if not t:
                continue
            try:
                val = int(t)
            except ValueError as exc:
                raise forms.ValidationError(f"Invalid vendor ID: '{t}'. Use integers only.") from exc
            if val not in result:
                result.append(val)
        return result

    def clean_weekly_digest_hour_et(self) -> int:
        hr = int(self.cleaned_data.get("weekly_digest_hour_et") or 8)
        if hr < 0 or hr > 23:
            raise forms.ValidationError("Hour must be between 0 and 23 (Eastern Time).")
        return hr

    def clean_weekly_digest_recipients(self) -> str:
        raw = (self.cleaned_data.get("weekly_digest_recipients") or "").strip()
        if not raw:
            return ""
        valid = parse_digest_recipients(raw)
        if not valid:
            raise forms.ValidationError("Enter at least one valid email address.")
        return ", ".join(valid)

    def save(self, commit: bool = True):
        instance = super().save(commit=False)
        instance.excluded_stock_vendor_ids = self.cleaned_data["excluded_stock_vendor_ids_csv"]
        if commit:
            instance.save()
        return instance


class CatalogItemCreateForm(forms.ModelForm):
    initial_vendor_id = forms.IntegerField(required=False, min_value=1)
    initial_vendor_name = forms.CharField(required=False, max_length=120)
    initial_part_grade = forms.ChoiceField(
        required=False,
        choices=[("", "---")] + list(PartsVendorQuote.PartGrade.choices),
    )
    initial_quoted_price = forms.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )

    class Meta:
        model = PartsCatalogItem
        fields = [
            "platform_code",
            "year_min",
            "year_max",
            "category",
            "canonical_name",
            "oem_part_no",
            "approved_af_part_no",
            "spec_rule",
            "warranty_days",
            "notes",
        ]

    def clean(self):
        cleaned = super().clean()
        y_min = cleaned.get("year_min")
        y_max = cleaned.get("year_max")
        if y_min and y_max and y_min > y_max:
            self.add_error("year_max", "Year Max must be >= Year Min.")
        return cleaned


class VendorQuoteUpdateForm(forms.Form):
    vendor_id = forms.IntegerField(min_value=1)
    vendor_name = forms.CharField(required=False, max_length=120)
    part_grade = forms.ChoiceField(choices=PartsVendorQuote.PartGrade.choices)
    quoted_price = forms.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    vendor_part_no = forms.CharField(required=False, max_length=80)
    effective_date = forms.DateField(required=False)

    def clean(self):
        cleaned = super().clean()
        vid = cleaned.get("vendor_id")
        vname = (cleaned.get("vendor_name") or "").strip()
        if not vname and vid:
            cleaned["vendor_name"] = KNOWN_VENDOR_NAMES.get(int(vid), f"Vendor #{vid}")
        if not cleaned.get("effective_date"):
            cleaned["effective_date"] = eastern_today()
        return cleaned


class PartsWorkbookUploadForm(forms.Form):
    workbook_file = forms.FileField(
        label="Parts & Price Workbook (.xlsx)",
        help_text="Upload Parts & Price.xlsx containing MECHANICAL and BODY PARTS sheets (max 15 MB).",
    )
    dry_run = forms.BooleanField(
        required=False,
        initial=False,
        label="Dry-Run Preview Only (no database changes)",
    )

    def clean_workbook_file(self):
        f = self.cleaned_data["workbook_file"]
        name = (getattr(f, "name", "") or "").lower()
        if not name.endswith(".xlsx"):
            raise forms.ValidationError("Only .xlsx workbooks are supported.")
        if getattr(f, "size", 0) > MAX_WORKBOOK_UPLOAD_BYTES:
            raise forms.ValidationError("Workbook exceeds the 15 MB upload limit.")
        return f
