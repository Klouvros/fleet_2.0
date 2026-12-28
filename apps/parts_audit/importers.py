"""Streaming openpyxl preloader for `Parts & Price.xlsx` (`MECHANICAL` & `BODY PARTS`)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any, BinaryIO

from django.db import transaction
import openpyxl

from apps.core.cache_utils import invalidate_parts_audit_cache
from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.parts_audit.models import (
    PartsCatalogItem,
    PartsVendorQuote,
)

VENDOR_COL_MAP: dict[str, tuple[int, str]] = {
    "ARM": (1, "ARM"),
    "EY": (2, "E&Y"),
    "E&Y": (2, "E&Y"),
    "CHR": (4, "Cronos"),
    "CRONOS": (4, "Cronos"),
    "DURABLE": (5, "Durable Tires"),
}

SHEET_DEFAULT_CATEGORY: dict[str, str] = {
    "MECHANICAL": PartsCatalogItem.Category.MECH,
    "BODY PARTS": PartsCatalogItem.Category.BODY,
}

# Verified 0-based column indices for Parts & Price.xlsx (Row 2 headers, Row 3+ data):
# A(0)=MODEL, B(1)=TYPE, C(2)=PART
# OE prices: D(3)=ARM, F(5)=EY, H(7)=CHR (skip % cols E/G/I)
# AF prices: J(9)=ARM, L(11)=EY, N(13)=CHR (skip % cols K/M/O; ignore Q/R MIN PRICE)
DEFAULT_PRICE_COLUMNS: tuple[tuple[int, str, str], ...] = (
    (3, PartsVendorQuote.PartGrade.OE, "ARM"),
    (5, PartsVendorQuote.PartGrade.OE, "EY"),
    (7, PartsVendorQuote.PartGrade.OE, "CHR"),
    (9, PartsVendorQuote.PartGrade.AF, "ARM"),
    (11, PartsVendorQuote.PartGrade.AF, "EY"),
    (13, PartsVendorQuote.PartGrade.AF, "CHR"),
)

_YEAR_RANGE_RE = re.compile(r"\b(?:20)?(\d{2})\s*[-/–]\s*(?:20)?(\d{2})\b")
_YEAR_PLUS_RE = re.compile(r"\b(?:20)?(\d{2})\s*\+")


def _clean_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw)).strip()
    text = str(raw).strip()
    if text.lower() in ("nan", "nat", "none", "null"):
        return ""
    return text


def _parse_positive_price(raw: Any) -> Decimal | None:
    """
    Parse a price cell strictly, ignoring blanks, zero, negative, and formula errors
    so Excel's empty-cell `=MIN(...) == 0` bug can never enter quote history.
    """
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, (int, float)):
        try:
            val = Decimal(str(raw))
        except InvalidOperation:
            return None
    else:
        text = str(raw).strip()
        if not text or text.startswith("#") or text.upper() in ("-", "—", "N/A", "NONE", "NA"):
            return None
        text = text.replace("$", "").replace(",", "").strip()
        if not text or "%" in text:
            return None
        try:
            val = Decimal(text)
        except InvalidOperation:
            return None
    if val <= Decimal("0.00"):
        return None
    return val.quantize(Decimal("0.01"))


def _expand_two_digit_year(two_digit: str) -> int:
    yr = int(two_digit)
    return yr if yr >= 1900 else (2000 + yr)


def parse_model_platform_and_years(raw_model: str) -> tuple[str | None, int | None, int | None]:
    """Map workbook MODEL string to (platform_code, year_min, year_max)."""
    cleaned = re.sub(r"\s+", " ", (raw_model or "").strip().upper())
    if not cleaned:
        return None, None, None

    year_min: int | None = None
    year_max: int | None = None
    m_range = _YEAR_RANGE_RE.search(cleaned)
    if m_range:
        y1 = _expand_two_digit_year(m_range.group(1))
        y2 = _expand_two_digit_year(m_range.group(2))
        if 2000 <= y1 <= 2040 and 2000 <= y2 <= 2040:
            year_min, year_max = min(y1, y2), max(y1, y2)
    else:
        m_plus = _YEAR_PLUS_RE.search(cleaned)
        if m_plus:
            y1 = _expand_two_digit_year(m_plus.group(1))
            if 2000 <= y1 <= 2040:
                year_min = y1

    if "TRANSIT" in cleaned:
        return PartsCatalogItem.PlatformCode.TRANSIT, year_min, year_max
    if "NV200" in cleaned or "NV 200" in cleaned:
        return PartsCatalogItem.PlatformCode.NV200, year_min, year_max
    if "RAV4" in cleaned or "RAV 4" in cleaned or "RAV19" in cleaned:
        return PartsCatalogItem.PlatformCode.RAV4, year_min, year_max
    if "ESCAPE" in cleaned:
        return PartsCatalogItem.PlatformCode.ESCAPE, year_min, year_max
    if "SIENNA" in cleaned:
        return PartsCatalogItem.PlatformCode.SIENNA, year_min, year_max
    if "PRIUS" in cleaned:
        return PartsCatalogItem.PlatformCode.PRIUS_V, year_min, year_max
    if cleaned in ("UNIVERSAL", "ALL", "ALL MODELS", "COMMON"):
        return PartsCatalogItem.PlatformCode.UNIVERSAL, year_min, year_max
    return None, None, None


def parse_category(raw_type: str, default_category: str) -> str:
    cleaned = (raw_type or "").strip().upper()
    if cleaned in ("MECH", "MECHANICAL"):
        return PartsCatalogItem.Category.MECH
    if cleaned in ("BODY", "BODY PART", "BODY PARTS"):
        return PartsCatalogItem.Category.BODY
    if cleaned in ("TIRE", "TIRES"):
        return PartsCatalogItem.Category.TIRE
    if cleaned in ("CONSUMABLE", "CONSUMABLES", "FLUID", "FLUIDS"):
        return PartsCatalogItem.Category.CONSUMABLE
    return default_category


def _detect_price_columns(
    row1: tuple[Any, ...],
    row2: tuple[Any, ...],
) -> tuple[tuple[int, str, str], ...]:
    """
    Detect OE and AF vendor price columns from the 2-row header, falling back cleanly
    to the verified Parts & Price.xlsx layout (OE: D=ARM, F=EY, H=CHR; AF: J=ARM, L=EY, N=CHR).
    """
    af_start_col: int | None = None
    oe_start_col: int | None = None
    for idx, cell in enumerate(row1):
        txt = _clean_text(cell).upper()
        if "ORIGINAL" in txt or txt == "OE":
            oe_start_col = idx
        elif "AFTERMARKET" in txt or txt == "AF":
            af_start_col = idx

    if oe_start_col is None or af_start_col is None:
        return DEFAULT_PRICE_COLUMNS

    detected: list[tuple[int, str, str]] = []
    for idx, cell in enumerate(row2):
        hdr = _clean_text(cell).upper()
        if hdr not in VENDOR_COL_MAP:
            continue
        if oe_start_col <= idx < af_start_col:
            detected.append((idx, PartsVendorQuote.PartGrade.OE, hdr))
        elif idx >= af_start_col:
            # Stop before MIN PRICE summary columns (Q/R)
            if idx < af_start_col + 6:
                detected.append((idx, PartsVendorQuote.PartGrade.AF, hdr))

    return tuple(detected) if detected else DEFAULT_PRICE_COLUMNS


def preload_parts_price_workbook(
    source: Path | str | BinaryIO,
    *,
    dry_run: bool = False,
    actor=None,
) -> dict[str, Any]:
    """
    Stream-parse `Parts & Price.xlsx` (`MECHANICAL` and `BODY PARTS` sheets) using
    openpyxl `read_only=True, data_only=True`.

    - Ignores blank / zero / error cells (eliminates Excel `=MIN(...) == 0` bug).
    - Deterministically disambiguates duplicate `(platform_code, year_min, year_max, category, part)`
      rows as `<PART> (#2)`, `<PART> (#3)` so distinct rows are never overwritten and re-runs
      remain 100% idempotent.
    """
    wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
    counts = {
        "sheets_parsed": 0,
        "rows_scanned": 0,
        "rows_skipped": 0,
        "duplicates_disambiguated": 0,
        "catalog_created": 0,
        "catalog_existing": 0,
        "quotes_created": 0,
        "quotes_archived": 0,
        "quotes_unchanged": 0,
        "blank_or_zero_cells_ignored": 0,
    }
    sheet_summaries: list[dict[str, Any]] = []
    parsed_entries: list[dict[str, Any]] = []
    seen_name_counts: dict[tuple[str, int | None, int | None, str, str], int] = {}

    try:
        for sheet_name in wb.sheetnames:
            norm_sheet = sheet_name.strip().upper()
            if norm_sheet not in SHEET_DEFAULT_CATEGORY:
                continue
            default_cat = SHEET_DEFAULT_CATEGORY[norm_sheet]
            ws = wb[sheet_name]
            counts["sheets_parsed"] += 1
            sheet_rows = 0
            sheet_quotes = 0

            row_iter = ws.iter_rows(values_only=True)
            row1 = next(row_iter, ())
            row2 = next(row_iter, ())
            price_cols = _detect_price_columns(row1, row2)

            for raw_row in row_iter:
                if not raw_row or len(raw_row) < 3:
                    continue
                raw_model = _clean_text(raw_row[0])
                raw_type = _clean_text(raw_row[1])
                raw_part = _clean_text(raw_row[2])

                if not raw_model and not raw_part:
                    continue
                if raw_model.upper() == "MODEL" or raw_part.upper() in ("PART", "MECHANICAL PART", "BODY PART"):
                    continue

                counts["rows_scanned"] += 1
                platform_code, year_min, year_max = parse_model_platform_and_years(raw_model)
                if not platform_code or not raw_part:
                    counts["rows_skipped"] += 1
                    continue

                category = parse_category(raw_type, default_cat)
                base_name = re.sub(r"\s+", " ", raw_part).strip()[:150]
                dup_key = (platform_code, year_min, year_max, category, base_name.upper())
                occ = seen_name_counts.get(dup_key, 0) + 1
                seen_name_counts[dup_key] = occ
                if occ == 1:
                    canonical_name = base_name
                else:
                    canonical_name = f"{base_name} (#{occ})"[:160]
                    counts["duplicates_disambiguated"] += 1

                quotes_for_row: list[dict[str, Any]] = []
                for col_idx, grade, vendor_key in price_cols:
                    cell_val = raw_row[col_idx] if col_idx < len(raw_row) else None
                    price = _parse_positive_price(cell_val)
                    if price is None:
                        counts["blank_or_zero_cells_ignored"] += 1
                        continue
                    vendor_id, vendor_name = VENDOR_COL_MAP[vendor_key]
                    quotes_for_row.append(
                        {
                            "vendor_id": vendor_id,
                            "vendor_name": vendor_name,
                            "part_grade": grade,
                            "quoted_price": price,
                        }
                    )
                    sheet_quotes += 1

                sheet_rows += 1
                parsed_entries.append(
                    {
                        "platform_code": platform_code,
                        "year_min": year_min,
                        "year_max": year_max,
                        "category": category,
                        "canonical_name": canonical_name,
                        "quotes": quotes_for_row,
                    }
                )

            sheet_summaries.append(
                {
                    "sheet": sheet_name,
                    "rows": sheet_rows,
                    "quotes": sheet_quotes,
                }
            )
    finally:
        wb.close()

    eff_date = eastern_today()

    if dry_run:
        existing_keys = {
            (
                item.platform_code,
                item.year_min,
                item.year_max,
                item.category,
                item.canonical_name,
            )
            for item in PartsCatalogItem.objects.all()
        }
        for entry in parsed_entries:
            key = (
                entry["platform_code"],
                entry["year_min"],
                entry["year_max"],
                entry["category"],
                entry["canonical_name"],
            )
            if key in existing_keys:
                counts["catalog_existing"] += 1
            else:
                counts["catalog_created"] += 1
            counts["quotes_created"] += len(entry["quotes"])
        return {
            "dry_run": True,
            "counts": counts,
            "sheets": sheet_summaries,
        }

    with transaction.atomic():
        for entry in parsed_entries:
            item, created = PartsCatalogItem.objects.get_or_create(
                platform_code=entry["platform_code"],
                year_min=entry["year_min"],
                year_max=entry["year_max"],
                category=entry["category"],
                canonical_name=entry["canonical_name"],
                defaults={
                    "spec_rule": PartsCatalogItem.SpecRule.AF_APPROVED,
                    "is_active": True,
                },
            )
            if created:
                counts["catalog_created"] += 1
            else:
                counts["catalog_existing"] += 1

            for q in entry["quotes"]:
                _, q_created, q_archived = PartsVendorQuote.record_quote(
                    catalog_item=item,
                    vendor_id=q["vendor_id"],
                    vendor_name=q["vendor_name"],
                    part_grade=q["part_grade"],
                    quoted_price=q["quoted_price"],
                    effective_date=eff_date,
                    updated_by=actor,
                )
                if q_created:
                    counts["quotes_created"] += 1
                    if q_archived:
                        counts["quotes_archived"] += 1
                else:
                    counts["quotes_unchanged"] += 1

        AuditLog.objects.create(
            actor=actor,
            module="parts_audit",
            record_id="workbook_import",
            action="IMPORT_PARTS_PRICE_WORKBOOK",
            diff_json={"counts": counts, "sheets": sheet_summaries},
        )

    invalidate_parts_audit_cache()
    return {
        "dry_run": False,
        "counts": counts,
        "sheets": sheet_summaries,
    }
