"""
Bulk 6-Rule Parts Pricing, Vehicle Fitment & Vendor Audit Engine + Cached Query Builders.

Designed for 2 GB Droplet headroom:
- `reconcile_parts_audit_exceptions()` runs inside `sync_mirror_downstream` in <= 6 SQL queries.
- All UI summary/subnav builders cache in `CACHE_NS_PARTS_AUDIT` and degrade gracefully if
  `pos_mirror.pos_parts_order_lines` has not yet been provisioned by `sync_pos.py`.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
from typing import Any

from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.urls import reverse

from apps.core.cache_utils import (
    CACHE_NS_PARTS_AUDIT,
    cached_call,
    invalidate_parts_audit_cache,
)
from apps.core.time_utils import eastern_today
from apps.parts_audit.models import (
    KNOWN_VENDOR_NAMES,
    PartsAuditException,
    PartsAuditSettings,
    PartsCatalogItem,
    PartsSkuMapping,
    PartsVendorQuote,
)
from apps.pos_mirror.models import PosMedallion, PosPartsOrderLine

ZERO = Decimal("0.00")
TWO_PLACES = Decimal("0.01")

MAKEID_PLATFORM_MAP: dict[int, str] = {
    11: "TRANSIT",
    5: "NV200",
    19: "RAV4",
    10: "ESCAPE",
    9: "SIENNA",
    16: "PRIUS_V",
    20: "STOCK",
}

VIN_PREFIX_PLATFORM_MAP: tuple[tuple[str, str], ...] = (
    ("NM0GS", "TRANSIT"),
    ("NM0GE", "TRANSIT"),
    ("3N8CM", "NV200"),
    ("1FMCU", "ESCAPE"),
    ("JTDZN", "PRIUS_V"),
    ("2T3", "RAV4"),
    ("4T3", "RAV4"),
    ("JTM", "RAV4"),
    ("5TD", "SIENNA"),
)

PLATFORM_LABELS: dict[str, str] = {
    "TRANSIT": "Ford Transit",
    "NV200": "Nissan NV200",
    "RAV4": "Toyota RAV4",
    "ESCAPE": "Ford Escape",
    "SIENNA": "Toyota Sienna",
    "PRIUS_V": "Toyota Prius V",
    "UNIVERSAL": "Universal",
    "STOCK": "Stock",
    "OTHER": "Other",
}

LOCKED_EXCEPTION_STATUSES = frozenset(
    {
        PartsAuditException.Status.RESOLVED,
        PartsAuditException.Status.IGNORED,
        PartsAuditException.Status.CREDIT_REQUESTED,
        PartsAuditException.Status.APPROVED_VARIANCE,
    }
)

# Explicit single-model description token patterns for Rule 3 (VIN_FITMENT_MISMATCH)
_MODEL_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "NV200",
        re.compile(
            r"\bNV\s*200\b|\bNV\s+(?:BUMPER|DOOR|WHEEL|FENDER|MIRROR|HOOD|LAMP|LIGHT|GRILLE|STRUT|AXLE|HUB|ROTOR|PAD|CYLINDER|CONTROL)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RAV4",
        re.compile(r"\bRAV\s*4\b|\bRAV\s*1[3-9]\b|\bRAV\s*2[0-6]\b", re.IGNORECASE),
    ),
    (
        "ESCAPE",
        re.compile(r"\bESCAPE\b|\bESC\s*20\b|\bESC\s*1[3-9]\b", re.IGNORECASE),
    ),
    (
        "TRANSIT",
        re.compile(r"\bTRANSIT\b|\bTRANS\s*19\b|\bTRANS\s*20\b", re.IGNORECASE),
    ),
    (
        "SIENNA",
        re.compile(r"\bSIENNA\b|\bSIEN\b", re.IGNORECASE),
    ),
    (
        "PRIUS_V",
        re.compile(r"\bPRIUS\s*V\b", re.IGNORECASE),
    ),
)

_RAV4_GEN5_RE = re.compile(
    r"\bRAV\s*19\b|\bRAV\s*4\s*(?:20)?19\+|\b(?:20)?19\s*[-/]\s*(?:20)?2\d\s*RAV|\bRAV\s*4\s*(?:20)?19\s*[-/]\s*(?:20)?2\d\b|\bRAV\s*2[0-6]\b",
    re.IGNORECASE,
)
_RAV4_GEN4_RE = re.compile(
    r"\bRAV\s*(?:13|14|15|16|17|18)\b|\b(?:20)?1[3-8]\s*[-/]\s*(?:20)?18\s*RAV|\bRAV\s*4\s*(?:20)?1[3-8]\s*[-/]\s*(?:20)?18\b",
    re.IGNORECASE,
)

# Hardware allowlist excluded from qty > 50 check in Rule 4 (SKU_POLLUTION_TYPO)
_SMALL_HARDWARE_RE = re.compile(
    r"\b(?:WIRE|CLAMP|BULB|CLIP|FUSE|SCREW|BOLT|NUT|WASHER|RIVET|TIE|CAP|FASTENER|TAPE|LOOM|TERMINAL|PIN|GROMMET|ZIP)\b",
    re.IGNORECASE,
)

# Consumables/tax excluded from 14-day repeat-order check in Rule 6b (WARRANTY_REPEAT)
_REPEAT_EXCLUSION_RE = re.compile(
    r"\b(?:TAX|OIL|FLUID|ANTIFREEZE|COOLANT|BULB|WIPER|FILTER|WASHER|SHOP\s*SUPPL|FREIGHT|SHIPPING|CORE|GREASE|CLEANER|LAMP|FUSE)\b",
    re.IGNORECASE,
)


def _q2(val: Decimal | float | int | None) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES)


def derive_platform_from_vehicle(
    *,
    make_id: int | None = None,
    vin: str = "",
    maker: str = "",
    model: str = "",
) -> str:
    """
    Derive normalized platform_code with priority:
      1) PosPartsOrderLine.make_id
      2) VIN prefix mapping (NM0GS/NM0GE -> TRANSIT, 3N8CM -> NV200, etc.)
      3) PosMedallion maker/model fallback
    """
    if make_id is not None and make_id in MAKEID_PLATFORM_MAP:
        return MAKEID_PLATFORM_MAP[make_id]

    clean_vin = (vin or "").strip().upper()
    if clean_vin:
        for prefix, pcode in VIN_PREFIX_PLATFORM_MAP:
            if clean_vin.startswith(prefix):
                return pcode

    combined = f"{maker or ''} {model or ''}".strip().upper()
    if "TRANSIT" in combined:
        return "TRANSIT"
    if "NV200" in combined or "NV 200" in combined:
        return "NV200"
    if "RAV4" in combined or "RAV 4" in combined:
        return "RAV4"
    if "ESCAPE" in combined:
        return "ESCAPE"
    if "SIENNA" in combined:
        return "SIENNA"
    if "PRIUS" in combined:
        return "PRIUS_V"
    return "OTHER"


def lookup_vehicle_fitment(query: str) -> dict[str, Any] | None:
    """
    Resolve a Medallion # or VIN (full or last 6) from `pos_mirror.pos_medallions`
    in 1 SQL query (with lateral lookup of latest `pos_parts_order_lines.make_id`),
    falling back cleanly to VIN prefix mapping and maker/model.
    """
    raw = (query or "").strip().upper()
    if not raw:
        return None

    like_suffix = f"%{raw}" if len(raw) >= 6 else ""
    sql = """
        SELECT
            m.taxi_id,
            m.medallion_no,
            COALESCE(m.vin, '') AS vin,
            COALESCE(m.make_year, '') AS med_year,
            COALESCE(m.maker, '') AS maker,
            COALESCE(m.model, '') AS model,
            COALESCE(m.wav_accessible, FALSE) AS wav_accessible,
            pl.make_id,
            pl.make_year AS parts_year
        FROM pos_mirror.pos_medallions m
        LEFT JOIN LATERAL (
            SELECT p.make_id, p.make_year
            FROM pos_mirror.pos_parts_order_lines p
            WHERE p.make_id IS NOT NULL
              AND (
                  p.taxi_id = m.taxi_id
                  OR (m.vin IS NOT NULL AND TRIM(m.vin) <> '' AND UPPER(TRIM(p.vin)) = UPPER(TRIM(m.vin)))
              )
            ORDER BY p.effective_date DESC NULLS LAST, p.order_detail_id DESC
            LIMIT 1
        ) pl ON TRUE
        WHERE UPPER(TRIM(m.medallion_no)) = %s
           OR (%s <> '' AND UPPER(TRIM(COALESCE(m.vin, ''))) = %s)
           OR (%s <> '' AND UPPER(TRIM(COALESCE(m.vin, ''))) LIKE %s)
        ORDER BY CASE WHEN m.status_id = 0 THEN 0 ELSE 1 END, m.taxi_id DESC
        LIMIT 1;
    """
    row = None
    try:
        with connection.cursor() as cur:
            cur.execute(sql, [raw, raw if len(raw) >= 10 else "", raw, like_suffix, like_suffix])
            row = cur.fetchone()
    except DatabaseError:
        # Fallback if pos_parts_order_lines does not exist yet
        try:
            med_qs = PosMedallion.objects.filter(
                Q(medallion_no__iexact=raw)
                | (Q(vin__iexact=raw) if len(raw) >= 10 else Q(pk__isnull=True))
                | (Q(vin__iendswith=raw) if len(raw) >= 6 else Q(pk__isnull=True))
            ).order_by("status_id", "-taxi_id")
            med = med_qs.first()
            if med is None:
                return None
            row = (
                med.taxi_id,
                med.medallion_no,
                med.vin or "",
                med.make_year or "",
                med.maker or "",
                med.model or "",
                bool(med.wav_accessible),
                None,
                None,
            )
        except DatabaseError:
            return None

    if row is None:
        return None

    taxi_id, med_no, vin_val, med_year_str, maker, model, wav, make_id, parts_year = row
    make_year: int | None = None
    if med_year_str:
        try:
            yr = int(str(med_year_str).strip())
            if 1980 <= yr <= 2099:
                make_year = yr
        except (TypeError, ValueError):
            make_year = None
    if make_year is None and parts_year:
        make_year = int(parts_year)

    platform_code = derive_platform_from_vehicle(
        make_id=make_id,
        vin=vin_val or "",
        maker=maker or "",
        model=model or "",
    )
    return {
        "taxi_id": int(taxi_id),
        "medallion_no": (med_no or "").strip(),
        "vin": (vin_val or "").strip().upper(),
        "make_year": make_year,
        "maker": (maker or "").strip(),
        "model": (model or "").strip(),
        "wav_accessible": bool(wav),
        "platform_code": platform_code,
        "platform_label": PLATFORM_LABELS.get(platform_code, platform_code),
        "drawer_url": reverse("entity_medallion_drawer", args=[med_no.strip()])
        if (med_no or "").strip()
        else "",
    }


def resolve_medallions_for_order_lines(lines: list[PosPartsOrderLine]) -> dict[int, str]:
    """
    Resolve `order_detail_id -> medallion_no` for a page of PosPartsOrderLine rows
    in 1 SQL query against `pos_mirror.pos_medallions` (by `taxi_id`, fallback `vin`).
    """
    if not lines:
        return {}
    taxi_ids = {ln.taxi_id for ln in lines if ln.taxi_id}
    vins = {(ln.vin or "").strip().upper() for ln in lines if (ln.vin or "").strip()}
    if not taxi_ids and not vins:
        return {}

    q = Q()
    if taxi_ids:
        q |= Q(taxi_id__in=taxi_ids)
    if vins:
        q |= Q(vin__in=vins)

    by_taxi: dict[int, str] = {}
    by_vin: dict[str, str] = {}
    try:
        rows = (
            PosMedallion.objects.filter(q)
            .order_by("status_id", "-taxi_id")
            .values_list("taxi_id", "vin", "medallion_no")
        )
        for tid, vin_val, med_no in rows:
            if not med_no:
                continue
            if tid and tid not in by_taxi:
                by_taxi[tid] = med_no
            vkey = (vin_val or "").strip().upper()
            if vkey and vkey not in by_vin:
                by_vin[vkey] = med_no
    except DatabaseError:
        return {}

    resolved: dict[int, str] = {}
    for ln in lines:
        med = ""
        if ln.taxi_id and ln.taxi_id in by_taxi:
            med = by_taxi[ln.taxi_id]
        elif ln.vin:
            med = by_vin.get(ln.vin.strip().upper(), "")
        if med:
            resolved[ln.order_detail_id] = med
    return resolved


def _detect_description_fitment_mismatch(
    inventory_desc: str,
    platform_code: str,
    make_year: int | None,
) -> str | None:
    """Return a concise mismatch description if explicit model/generation tokens conflict with the vehicle."""
    desc = (inventory_desc or "").strip()
    if not desc or platform_code == "STOCK":
        return None

    matched_platforms: list[str] = []
    for pcode, pattern in _MODEL_TOKEN_PATTERNS:
        if pattern.search(desc):
            matched_platforms.append(pcode)

    if matched_platforms and platform_code not in matched_platforms:
        if platform_code != "OTHER" or len(matched_platforms) == 1:
            return (
                f"Part description '{desc[:80]}' specifies "
                f"{'/'.join(matched_platforms)} but billed to {platform_code}."
            )

    if platform_code == "RAV4" and make_year is not None:
        if make_year <= 2018 and _RAV4_GEN5_RE.search(desc) and not _RAV4_GEN4_RE.search(desc):
            return (
                f"Gen-5 RAV4 (2019+) part '{desc[:80]}' billed to {make_year} Gen-4 RAV4."
            )
        if make_year >= 2019 and _RAV4_GEN4_RE.search(desc) and not _RAV4_GEN5_RE.search(desc):
            return (
                f"Gen-4 RAV4 (≤2018) part '{desc[:80]}' billed to {make_year} Gen-5 RAV4."
            )

    return None


def _evaluate_line_exceptions(
    line: dict[str, Any],
    *,
    cfg: PartsAuditSettings,
    excluded_stock_vendors: set[int],
    mapping: PartsSkuMapping | None,
    item_quotes: list[PartsVendorQuote],
) -> list[dict[str, Any]]:
    """Pure Python evaluation of all 6 audit rules for one external order line."""
    findings: list[dict[str, Any]] = []

    qty: Decimal = line["quantity"]
    raw_price: Decimal = line["raw_price"]
    total: Decimal = line["total"]
    eff_sub: Decimal = line["effective_subtotal"]
    eff_unit: Decimal | None = line["effective_unit_price"]
    vendor_id: int = line["vendor_id"]
    platform_code: str = line["platform_code"]
    make_year: int | None = line["make_year"]
    inv_desc: str = line["inventory_desc"]
    catalog_item: PartsCatalogItem | None = (
        mapping.catalog_item if (mapping is not None and not mapping.is_generic_blocked) else None
    )

    # ------------------------------------------------------------------
    # Rule 1: PRICE_BREACH & Rule 2: WRONG_VENDOR (Mapped catalog items)
    # ------------------------------------------------------------------
    if catalog_item is not None and eff_unit is not None and item_quotes:
        spec_rule = catalog_item.spec_rule
        expected_grade = mapping.expected_grade if mapping else PartsSkuMapping.ExpectedGrade.UNKNOWN
        oe_only = spec_rule in (
            PartsCatalogItem.SpecRule.OE_REQUIRED,
            PartsCatalogItem.SpecRule.CARB_REQUIRED,
        )

        # Rule 1: Determine expected quote for this vendor (fallback to best approved grade)
        if oe_only:
            allowed_grades = (PartsVendorQuote.PartGrade.OE,)
        elif expected_grade in (PartsSkuMapping.ExpectedGrade.OE, PartsSkuMapping.ExpectedGrade.AF):
            allowed_grades = (expected_grade,)
        else:
            allowed_grades = (PartsVendorQuote.PartGrade.AF, PartsVendorQuote.PartGrade.OE)

        vendor_grade_quotes = [
            q for q in item_quotes if q.vendor_id == vendor_id and q.part_grade in allowed_grades
        ]
        if vendor_grade_quotes:
            ref_quote = min(vendor_grade_quotes, key=lambda q: q.quoted_price)
            quote_src = f"{ref_quote.vendor_name} {ref_quote.part_grade} quote"
        else:
            fallback_quotes = [q for q in item_quotes if q.part_grade in allowed_grades]
            ref_quote = min(fallback_quotes, key=lambda q: q.quoted_price) if fallback_quotes else None
            quote_src = (
                f"best approved {ref_quote.part_grade} quote ({ref_quote.vendor_name})"
                if ref_quote
                else ""
            )

        if ref_quote is not None and ref_quote.quoted_price > ZERO:
            breach_limit = ref_quote.quoted_price * (
                Decimal("1.00") + (cfg.price_breach_pct / Decimal("100"))
            )
            if eff_unit > breach_limit:
                pct_over = ((eff_unit - ref_quote.quoted_price) / ref_quote.quoted_price) * Decimal("100")
                var_usd = _q2((eff_unit - ref_quote.quoted_price) * qty)
                sev = (
                    PartsAuditException.Severity.HIGH
                    if (var_usd >= Decimal("50.00") or pct_over >= Decimal("15.00"))
                    else PartsAuditException.Severity.MEDIUM
                )
                findings.append(
                    {
                        "rule_code": PartsAuditException.RuleCode.PRICE_BREACH,
                        "severity": sev,
                        "expected_price": _q2(ref_quote.quoted_price),
                        "actual_unit_price": _q2(eff_unit),
                        "estimated_variance_usd": var_usd,
                        "details_text": (
                            f"Billed ${_q2(eff_unit)}/ea vs {quote_src} ${_q2(ref_quote.quoted_price)} "
                            f"(+{_q2(pct_over)}%, qty {qty.normalize()}) for {catalog_item.canonical_name}."
                        ),
                    }
                )

        # Rule 2: WRONG_VENDOR
        # Respect spec_rule: OE_REQUIRED/CARB_REQUIRED -> OE quotes only;
        # expected_grade == OE -> OE quotes only;
        # AF_APPROVED with AF or UNKNOWN -> compare against BOTH AF and OE (catches 20 inverted cases).
        if oe_only or expected_grade == PartsSkuMapping.ExpectedGrade.OE:
            other_candidates = [
                q
                for q in item_quotes
                if q.vendor_id != vendor_id and q.part_grade == PartsVendorQuote.PartGrade.OE
            ]
        else:
            other_candidates = [q for q in item_quotes if q.vendor_id != vendor_id]

        if other_candidates and eff_unit > ZERO:
            best_other = min(other_candidates, key=lambda q: q.quoted_price)
            savings_ratio = (eff_unit - best_other.quoted_price) / eff_unit
            if savings_ratio >= (cfg.wrong_vendor_pct / Decimal("100")):
                pct_save = savings_ratio * Decimal("100")
                var_usd = _q2((eff_unit - best_other.quoted_price) * qty)
                sev = (
                    PartsAuditException.Severity.HIGH
                    if var_usd >= Decimal("50.00")
                    else PartsAuditException.Severity.MEDIUM
                )
                findings.append(
                    {
                        "rule_code": PartsAuditException.RuleCode.WRONG_VENDOR,
                        "severity": sev,
                        "expected_price": _q2(best_other.quoted_price),
                        "actual_unit_price": _q2(eff_unit),
                        "estimated_variance_usd": var_usd,
                        "details_text": (
                            f"Paid ${_q2(eff_unit)}/ea to {line['vendor_name']}; "
                            f"{best_other.vendor_name} ({best_other.part_grade}) quotes "
                            f"${_q2(best_other.quoted_price)} ({_q2(pct_save)}% cheaper) "
                            f"for {catalog_item.canonical_name}."
                        ),
                    }
                )

    # ------------------------------------------------------------------
    # Rule 3: VIN_FITMENT_MISMATCH (Assigned vehicles only)
    # ------------------------------------------------------------------
    if platform_code != "STOCK":
        fitment_reason: str | None = None
        if catalog_item is not None:
            if (
                catalog_item.platform_code != PartsCatalogItem.PlatformCode.UNIVERSAL
                and catalog_item.platform_code != platform_code
            ):
                fitment_reason = (
                    f"Mapped part '{catalog_item.canonical_name}' is for "
                    f"{catalog_item.platform_code}, billed to {platform_code}."
                )
            elif make_year is not None and not catalog_item.fits_vehicle(platform_code, make_year):
                fitment_reason = (
                    f"Mapped part '{catalog_item.canonical_name}' fits "
                    f"{catalog_item.platform_code} ({catalog_item.year_range_label}), "
                    f"billed to {make_year} {platform_code}."
                )
        if fitment_reason is None:
            fitment_reason = _detect_description_fitment_mismatch(
                inv_desc, platform_code, make_year
            )
        if fitment_reason is not None:
            findings.append(
                {
                    "rule_code": PartsAuditException.RuleCode.VIN_FITMENT_MISMATCH,
                    "severity": PartsAuditException.Severity.HIGH,
                    "expected_price": None,
                    "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                    "estimated_variance_usd": _q2(total),
                    "details_text": fitment_reason,
                }
            )

    # ------------------------------------------------------------------
    # Rule 4: SKU_POLLUTION_TYPO
    # ------------------------------------------------------------------
    pollution_reasons: list[str] = []
    if qty > Decimal("50") and not _SMALL_HARDWARE_RE.search(inv_desc):
        pollution_reasons.append(f"Extreme qty ({qty.normalize()}) on non-hardware SKU")

    if raw_price > ZERO and qty > ZERO:
        expected_ext = (raw_price * qty).quantize(TWO_PLACES)
        compare_amt = line["amount"] if line["amount"] != ZERO else eff_sub
        if abs(expected_ext - compare_amt) > Decimal("0.05"):
            pollution_reasons.append(
                f"Price × Qty (${raw_price} × {qty.normalize()} = ${expected_ext}) ≠ subtotal (${compare_amt})"
            )

    prior_cnt = int(line["prior_cnt"] or 0)
    median_price: Decimal | None = line["median_unit_price"]
    mult = cfg.sku_outlier_multiplier if cfg.sku_outlier_multiplier > Decimal("1.00") else Decimal("3.00")
    if (
        eff_unit is not None
        and prior_cnt >= 5
        and median_price is not None
        and median_price > ZERO
    ):
        upper = median_price * mult
        lower = median_price / mult
        if eff_unit > upper or eff_unit < lower:
            pollution_reasons.append(
                f"Unit price ${_q2(eff_unit)} outside {mult.normalize()}× trailing 12m SKU median "
                f"${_q2(median_price)} ({prior_cnt} prior lines)"
            )

    if mapping is not None and mapping.is_generic_blocked and total >= Decimal("250.00"):
        pollution_reasons.append(
            f"Generic/blocked SKU #{line['inventory_id']} used on high-dollar line (${_q2(total)})"
        )

    if pollution_reasons:
        sev = (
            PartsAuditException.Severity.HIGH
            if (total >= Decimal("250.00") or qty > Decimal("50"))
            else PartsAuditException.Severity.MEDIUM
        )
        findings.append(
            {
                "rule_code": PartsAuditException.RuleCode.SKU_POLLUTION_TYPO,
                "severity": sev,
                "expected_price": _q2(median_price) if median_price else None,
                "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                "estimated_variance_usd": (
                    _q2(abs(eff_unit - median_price) * qty)
                    if (eff_unit is not None and median_price is not None and prior_cnt >= 5)
                    else None
                ),
                "details_text": "; ".join(pollution_reasons) + ".",
            }
        )

    # ------------------------------------------------------------------
    # Rule 5: STOCK_DUMP
    # ------------------------------------------------------------------
    if (
        platform_code == "STOCK"
        and total >= cfg.stock_dump_threshold_usd
        and vendor_id not in excluded_stock_vendors
    ):
        sev = (
            PartsAuditException.Severity.HIGH
            if total >= Decimal("500.00")
            else PartsAuditException.Severity.MEDIUM
        )
        findings.append(
            {
                "rule_code": PartsAuditException.RuleCode.STOCK_DUMP,
                "severity": sev,
                "expected_price": None,
                "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                "estimated_variance_usd": _q2(total),
                "details_text": (
                    f"${_q2(total)} billed to STOCK (no vehicle assigned) from {line['vendor_name']} "
                    f"(threshold ${_q2(cfg.stock_dump_threshold_usd)})."
                ),
            }
        )

    # ------------------------------------------------------------------
    # Rule 6a: DUPLICATE_INVOICE
    # ------------------------------------------------------------------
    dup_orders = int(line["dup_distinct_orders"] or 0)
    dup_first_order = line["dup_first_order_id"]
    if dup_orders >= 2 and dup_first_order is not None and line["order_id"] != dup_first_order:
        findings.append(
            {
                "rule_code": PartsAuditException.RuleCode.DUPLICATE_INVOICE,
                "severity": PartsAuditException.Severity.HIGH,
                "expected_price": ZERO,
                "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                "estimated_variance_usd": _q2(total),
                "details_text": (
                    f"Invoice '{line['vendor_inv']}' from {line['vendor_name']} for SKU #{line['inventory_id']} "
                    f"(${_q2(total)}) already billed on Order #{dup_first_order} ({dup_orders} orders)."
                ),
            }
        )

    # ------------------------------------------------------------------
    # Rule 6b: WARRANTY_REPEAT
    # ------------------------------------------------------------------
    prev_order_id = line["prev_repeat_order_id"]
    prev_date: date | None = line["prev_repeat_date"]
    eff_date: date | None = line["effective_date"]
    if (
        platform_code != "STOCK"
        and line["vin_id"] is not None
        and prev_order_id is not None
        and prev_date is not None
        and eff_date is not None
    ):
        days_since = (eff_date - prev_date).days
        warranty_window = (
            int(catalog_item.warranty_days)
            if (catalog_item is not None and catalog_item.warranty_days > 0)
            else 0
        )
        if warranty_window > 0 and 0 <= days_since <= warranty_window:
            findings.append(
                {
                    "rule_code": PartsAuditException.RuleCode.WARRANTY_REPEAT,
                    "severity": PartsAuditException.Severity.HIGH,
                    "expected_price": ZERO,
                    "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                    "estimated_variance_usd": _q2(total),
                    "details_text": (
                        f"Warranty repeat ({days_since}d <= {warranty_window}d warranty): "
                        f"SKU #{line['inventory_id']} previously ordered on {prev_date.isoformat()} "
                        f"(Order #{prev_order_id}) for the same vehicle."
                    ),
                }
            )
        elif (
            0 <= days_since <= int(cfg.repeat_order_days)
            and not _REPEAT_EXCLUSION_RE.search(inv_desc)
        ):
            findings.append(
                {
                    "rule_code": PartsAuditException.RuleCode.WARRANTY_REPEAT,
                    "severity": PartsAuditException.Severity.MEDIUM,
                    "expected_price": ZERO,
                    "actual_unit_price": _q2(eff_unit) if eff_unit is not None else None,
                    "estimated_variance_usd": _q2(total),
                    "details_text": (
                        f"Repeat order ({days_since}d <= {cfg.repeat_order_days}d window): "
                        f"SKU #{line['inventory_id']} previously ordered on {prev_date.isoformat()} "
                        f"(Order #{prev_order_id}) for the same vehicle."
                    ),
                }
            )

    return findings


def reconcile_parts_audit_exceptions(*, lookback_days: int = 45) -> dict[str, Any]:
    """
    Bulk 6-rule audit reconciliation against `pos_mirror.pos_parts_order_lines`.
    Designed for `sync_mirror_downstream`:
      - Runs in <= 6 SQL queries.
      - Scans ONLY external (`is_internal_qml = FALSE`), positive-total (`total > 0`) lines.
      - Idempotent: never overwrites RESOLVED, IGNORED, CREDIT_REQUESTED, or APPROVED_VARIANCE rows.
      - Invalidates `CACHE_NS_PARTS_AUDIT` only when exceptions are created or modified.
    """
    cfg = PartsAuditSettings.get_solo()
    excluded_stock_vendors = cfg.get_excluded_stock_vendor_id_set()

    # Query 2: SKU mappings + catalog items
    mappings = list(PartsSkuMapping.objects.select_related("catalog_item").all())
    mapping_by_inv: dict[int, PartsSkuMapping] = {m.inventory_id: m for m in mappings}

    max_warranty_days = max(
        [int(cfg.warranty_repeat_days or 90), int(cfg.repeat_order_days or 14)]
        + [
            int(m.catalog_item.warranty_days)
            for m in mappings
            if m.catalog_item_id and m.catalog_item.warranty_days
        ]
    )

    # Query 3: Current vendor quotes
    quotes_by_item: dict[int, list[PartsVendorQuote]] = {}
    for q in PartsVendorQuote.objects.filter(is_current=True):
        quotes_by_item.setdefault(q.catalog_item_id, []).append(q)

    today = eastern_today()
    cutoff_date = today - timedelta(days=max(1, int(lookback_days)))
    cutoff_365 = today - timedelta(days=365)

    # Query 4: Single Postgres CTE joining target external lines + medallion resolution +
    #          trailing 12m SKU medians + duplicate invoice counts + prior VIN repeat dates.
    sql = """
        WITH med_by_vin AS (
            SELECT DISTINCT ON (UPPER(TRIM(vin)))
                UPPER(TRIM(vin)) AS vin_key,
                medallion_no
            FROM pos_mirror.pos_medallions
            WHERE vin IS NOT NULL AND TRIM(vin) <> ''
            ORDER BY
                UPPER(TRIM(vin)),
                CASE WHEN status_id = 0 THEN 0 ELSE 1 END,
                taxi_id DESC
        ),
        sku_stats_12m AS (
            SELECT
                inventory_id,
                COUNT(*) AS total_cnt,
                PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY effective_unit_price) AS median_unit_price
            FROM pos_mirror.pos_parts_order_lines
            WHERE is_internal_qml = FALSE
              AND effective_unit_price IS NOT NULL
              AND effective_date >= %s
            GROUP BY inventory_id
        ),
        dup_inv AS (
            SELECT
                vendor_id,
                UPPER(TRIM(vendor_inv)) AS norm_inv,
                inventory_id,
                total,
                COUNT(DISTINCT order_id) AS distinct_orders,
                MIN(order_id) AS first_order_id
            FROM pos_mirror.pos_parts_order_lines
            WHERE is_internal_qml = FALSE
              AND total > 0
              AND TRIM(vendor_inv) <> ''
            GROUP BY vendor_id, UPPER(TRIM(vendor_inv)), inventory_id, total
            HAVING COUNT(DISTINCT order_id) >= 2
        ),
        repeat_prev AS (
            SELECT DISTINCT ON (p.order_detail_id)
                p.order_detail_id,
                prev.order_id AS prev_order_id,
                prev.effective_date AS prev_date
            FROM pos_mirror.pos_parts_order_lines p
            JOIN pos_mirror.pos_parts_order_lines prev
              ON prev.vin_id = p.vin_id
             AND prev.inventory_id = p.inventory_id
             AND prev.order_id <> p.order_id
             AND prev.is_internal_qml = FALSE
             AND prev.total > 0
             AND prev.effective_date IS NOT NULL
             AND p.effective_date IS NOT NULL
             AND prev.effective_date <= p.effective_date
             AND prev.effective_date >= (p.effective_date - make_interval(days => %s))
             AND (prev.effective_date < p.effective_date OR prev.order_id < p.order_id)
            WHERE p.is_internal_qml = FALSE
              AND p.total > 0
              AND p.effective_date >= %s
              AND p.platform_code <> 'STOCK'
              AND p.vin_id IS NOT NULL
            ORDER BY p.order_detail_id, prev.effective_date DESC, prev.order_id DESC
        )
        SELECT
            p.order_detail_id,
            p.order_id,
            p.inventory_id,
            p.inventory_desc,
            p.raw_price,
            p.quantity,
            p.amount,
            p.total,
            p.vendor_id,
            p.vendor_name,
            p.vendor_inv,
            p.effective_date,
            p.vin_id,
            p.vin,
            p.make_year,
            p.platform_code,
            p.is_driver_charged,
            p.effective_subtotal,
            p.effective_unit_price,
            COALESCE(NULLIF(mt.medallion_no, ''), NULLIF(mv.medallion_no, ''), '') AS resolved_medallion,
            CASE
                WHEN ss.total_cnt IS NULL THEN 0
                WHEN p.effective_unit_price IS NOT NULL AND p.effective_date >= %s THEN GREATEST(0, ss.total_cnt - 1)
                ELSE ss.total_cnt
            END AS prior_cnt,
            ss.median_unit_price,
            COALESCE(di.distinct_orders, 0) AS dup_distinct_orders,
            di.first_order_id AS dup_first_order_id,
            rp.prev_order_id AS prev_repeat_order_id,
            rp.prev_date AS prev_repeat_date
        FROM pos_mirror.pos_parts_order_lines p
        LEFT JOIN pos_mirror.pos_medallions mt ON mt.taxi_id = p.taxi_id
        LEFT JOIN med_by_vin mv ON mv.vin_key = UPPER(TRIM(p.vin))
        LEFT JOIN sku_stats_12m ss ON ss.inventory_id = p.inventory_id
        LEFT JOIN dup_inv di
          ON di.vendor_id = p.vendor_id
         AND di.norm_inv = UPPER(TRIM(p.vendor_inv))
         AND di.inventory_id = p.inventory_id
         AND di.total = p.total
        LEFT JOIN repeat_prev rp ON rp.order_detail_id = p.order_detail_id
        WHERE p.is_internal_qml = FALSE
          AND p.total > 0
          AND p.effective_date >= %s
        ORDER BY p.effective_date DESC, p.order_detail_id DESC;
    """
    try:
        with connection.cursor() as cur:
            cur.execute(
                sql,
                [cutoff_365, max_warranty_days, cutoff_date, cutoff_365, cutoff_date],
            )
            raw_rows = cur.fetchall()
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:200]}

    if not raw_rows:
        return {
            "skipped": False,
            "lines_scanned": 0,
            "created_count": 0,
            "updated_count": 0,
        }

    desired_by_key: dict[tuple[int, str], dict[str, Any]] = {}
    scanned_detail_ids: list[int] = []

    for r in raw_rows:
        line = {
            "order_detail_id": int(r[0]),
            "order_id": int(r[1]),
            "inventory_id": int(r[2]),
            "inventory_desc": r[3] or "",
            "raw_price": Decimal(str(r[4])) if r[4] is not None else ZERO,
            "quantity": Decimal(str(r[5])) if r[5] is not None else ZERO,
            "amount": Decimal(str(r[6])) if r[6] is not None else ZERO,
            "total": Decimal(str(r[7])) if r[7] is not None else ZERO,
            "vendor_id": int(r[8] or 0),
            "vendor_name": r[9] or KNOWN_VENDOR_NAMES.get(int(r[8] or 0), ""),
            "vendor_inv": r[10] or "",
            "effective_date": r[11],
            "vin_id": r[12],
            "vin": r[13] or "",
            "make_year": r[14],
            "platform_code": r[15] or "OTHER",
            "is_driver_charged": bool(r[16]),
            "effective_subtotal": Decimal(str(r[17])) if r[17] is not None else ZERO,
            "effective_unit_price": Decimal(str(r[18])) if r[18] is not None else None,
            "medallion_no": (r[19] or "").strip(),
            "prior_cnt": int(r[20] or 0),
            "median_unit_price": Decimal(str(r[21])) if r[21] is not None else None,
            "dup_distinct_orders": int(r[22] or 0),
            "dup_first_order_id": r[23],
            "prev_repeat_order_id": r[24],
            "prev_repeat_date": r[25],
        }
        scanned_detail_ids.append(line["order_detail_id"])
        mapping = mapping_by_inv.get(line["inventory_id"])
        item_quotes = (
            quotes_by_item.get(mapping.catalog_item_id, [])
            if (mapping is not None and mapping.catalog_item_id)
            else []
        )
        line_findings = _evaluate_line_exceptions(
            line,
            cfg=cfg,
            excluded_stock_vendors=excluded_stock_vendors,
            mapping=mapping,
            item_quotes=item_quotes,
        )
        for finding in line_findings:
            key = (line["order_detail_id"], finding["rule_code"])
            desired_by_key[key] = {
                "order_detail_id": line["order_detail_id"],
                "order_id": line["order_id"],
                "effective_date": line["effective_date"],
                "medallion_no": line["medallion_no"],
                "vin": line["vin"],
                "inventory_id": line["inventory_id"],
                "inventory_desc": line["inventory_desc"][:255],
                "vendor_inv": line["vendor_inv"][:80],
                "quantity": line["quantity"],
                "total": line["total"],
                "rule_code": finding["rule_code"],
                "severity": finding["severity"],
                "vendor_id": line["vendor_id"],
                "vendor_name": line["vendor_name"][:120],
                "platform_code": line["platform_code"][:16],
                "is_driver_charged": line["is_driver_charged"],
                "estimated_variance_usd": finding["estimated_variance_usd"],
                "expected_price": finding["expected_price"],
                "actual_unit_price": finding["actual_unit_price"],
                "details_text": finding["details_text"],
            }

    if not desired_by_key:
        return {
            "skipped": False,
            "lines_scanned": len(raw_rows),
            "created_count": 0,
            "updated_count": 0,
        }

    # Query 5: Existing exceptions for the scanned lines
    existing_map: dict[tuple[int, str], PartsAuditException] = {
        (exc.order_detail_id, exc.rule_code): exc
        for exc in PartsAuditException.objects.filter(order_detail_id__in=scanned_detail_ids)
    }

    to_create: list[PartsAuditException] = []
    to_update: list[PartsAuditException] = []

    update_fields = [
        "order_id",
        "effective_date",
        "medallion_no",
        "vin",
        "inventory_id",
        "inventory_desc",
        "vendor_inv",
        "quantity",
        "total",
        "severity",
        "vendor_id",
        "vendor_name",
        "platform_code",
        "is_driver_charged",
        "estimated_variance_usd",
        "expected_price",
        "actual_unit_price",
        "details_text",
    ]

    for key, payload in desired_by_key.items():
        existing = existing_map.get(key)
        if existing is None:
            to_create.append(PartsAuditException(**payload))
            continue
        # Never overwrite triaged / closed statuses
        if existing.status in LOCKED_EXCEPTION_STATUSES:
            continue
        changed = False
        for fld in update_fields:
            if getattr(existing, fld) != payload[fld]:
                setattr(existing, fld, payload[fld])
                changed = True
        if changed:
            to_update.append(existing)

    # Query 6: Bulk write inside atomic block
    if to_create or to_update:
        with transaction.atomic():
            if to_create:
                PartsAuditException.objects.bulk_create(to_create, ignore_conflicts=True)
            if to_update:
                PartsAuditException.objects.bulk_update(to_update, update_fields)
        invalidate_parts_audit_cache()

    return {
        "skipped": False,
        "lines_scanned": len(raw_rows),
        "created_count": len(to_create),
        "updated_count": len(to_update),
    }


def get_parts_audit_subnav_counts() -> dict[str, int]:
    """1-query cached subnav badge counts in CACHE_NS_PARTS_AUDIT."""

    def _build() -> dict[str, int]:
        cutoff_365 = eastern_today() - timedelta(days=365)
        try:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN') AS open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN' AND is_driver_charged = FALSE) AS shop_open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partscatalogitem WHERE is_active = TRUE) AS catalog_cnt,
                        (
                            SELECT COUNT(DISTINCT p.inventory_id)
                            FROM pos_mirror.pos_parts_order_lines p
                            LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                              AND m.id IS NULL
                        ) AS unmapped_cnt
                    """,
                    [cutoff_365],
                )
                row = cur.fetchone()
                return {
                    "open_exceptions": int(row[0] or 0),
                    "shop_open_exceptions": int(row[1] or 0),
                    "catalog_count": int(row[2] or 0),
                    "unmapped_skus": int(row[3] or 0),
                }
        except DatabaseError:
            # Mirror table may not exist yet before Office sync runs
            open_exc = PartsAuditException.objects.filter(
                status=PartsAuditException.Status.OPEN
            ).count()
            shop_open = PartsAuditException.objects.filter(
                status=PartsAuditException.Status.OPEN,
                is_driver_charged=False,
            ).count()
            cat_cnt = PartsCatalogItem.objects.filter(is_active=True).count()
            return {
                "open_exceptions": open_exc,
                "shop_open_exceptions": shop_open,
                "catalog_count": cat_cnt,
                "unmapped_skus": 0,
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, "subnav_counts", _build, timeout=300)


def get_parts_audit_kpis(cost_bearer: str = "shop") -> dict[str, Any]:
    """1-query cached KPI strip for Tab 1 (Exceptions)."""
    norm_bearer = cost_bearer if cost_bearer in ("shop", "all", "driver") else "shop"

    def _build() -> dict[str, Any]:
        cutoff_30 = eastern_today() - timedelta(days=30)
        exc_where = "status = 'OPEN'"
        if norm_bearer == "shop":
            exc_where += " AND is_driver_charged = FALSE"
        elif norm_bearer == "driver":
            exc_where += " AND is_driver_charged = TRUE"

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE {exc_where}) AS open_cnt,
                        (SELECT COALESCE(SUM(estimated_variance_usd), 0) FROM parts_audit_partsauditexception WHERE {exc_where}) AS variance_sum,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE {exc_where} AND rule_code = 'VIN_FITMENT_MISMATCH') AS fitment_cnt,
                        (
                            SELECT COALESCE(SUM(total), 0)
                            FROM pos_mirror.pos_parts_order_lines
                            WHERE is_internal_qml = FALSE
                              AND is_driver_charged = FALSE
                              AND total > 0
                              AND effective_date >= %s
                        ) AS shop_spend_30d,
                        (
                            SELECT COALESCE(SUM(p.total), 0)
                            FROM pos_mirror.pos_parts_order_lines p
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                        ) AS ext_spend_30d,
                        (
                            SELECT COALESCE(SUM(p.total), 0)
                            FROM pos_mirror.pos_parts_order_lines p
                            JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                              AND m.catalog_item_id IS NOT NULL
                              AND m.is_generic_blocked = FALSE
                        ) AS mapped_spend_30d
                    """,
                    [cutoff_30, cutoff_30, cutoff_30],
                )
                row = cur.fetchone()
            ext_30 = Decimal(str(row[4] or 0))
            mapped_30 = Decimal(str(row[5] or 0))
            mapped_pct = (
                ((mapped_30 / ext_30) * Decimal("100")).quantize(Decimal("0.1"))
                if ext_30 > ZERO
                else Decimal("0.0")
            )
            return {
                "open_exceptions": int(row[0] or 0),
                "est_variance_usd": _q2(Decimal(str(row[1] or 0))),
                "fitment_mismatches": int(row[2] or 0),
                "shop_spend_30d": _q2(Decimal(str(row[3] or 0))),
                "mapped_spend_pct": mapped_pct,
                "mirror_available": True,
            }
        except DatabaseError:
            return {
                "open_exceptions": 0,
                "est_variance_usd": ZERO,
                "fitment_mismatches": 0,
                "shop_spend_30d": ZERO,
                "mapped_spend_pct": Decimal("0.0"),
                "mirror_available": False,
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, f"kpis:{norm_bearer}", _build, timeout=300)


def get_parts_audit_tab1_bundle(cost_bearer: str = "shop") -> dict[str, Any]:
    """
    1-query cached bundle returning BOTH subnav counts AND Tab 1 KPI strip so Tab 1
    stays strictly <= 3 business SQL queries even on a completely cold cache.
    """
    norm_bearer = cost_bearer if cost_bearer in ("shop", "all", "driver") else "shop"

    def _build() -> dict[str, Any]:
        today = eastern_today()
        cutoff_30 = today - timedelta(days=30)
        cutoff_365 = today - timedelta(days=365)
        exc_where = "status = 'OPEN'"
        if norm_bearer == "shop":
            exc_where += " AND is_driver_charged = FALSE"
        elif norm_bearer == "driver":
            exc_where += " AND is_driver_charged = TRUE"

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN') AS all_open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN' AND is_driver_charged = FALSE) AS shop_open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partscatalogitem WHERE is_active = TRUE) AS catalog_cnt,
                        (
                            SELECT COUNT(DISTINCT p.inventory_id)
                            FROM pos_mirror.pos_parts_order_lines p
                            LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                              AND m.id IS NULL
                        ) AS unmapped_cnt,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE {exc_where}) AS kpi_open_cnt,
                        (SELECT COALESCE(SUM(estimated_variance_usd), 0) FROM parts_audit_partsauditexception WHERE {exc_where}) AS kpi_var_sum,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE {exc_where} AND rule_code = 'VIN_FITMENT_MISMATCH') AS kpi_fitment_cnt,
                        (
                            SELECT COALESCE(SUM(total), 0)
                            FROM pos_mirror.pos_parts_order_lines
                            WHERE is_internal_qml = FALSE
                              AND is_driver_charged = FALSE
                              AND total > 0
                              AND effective_date >= %s
                        ) AS shop_spend_30d,
                        (
                            SELECT COALESCE(SUM(total), 0)
                            FROM pos_mirror.pos_parts_order_lines
                            WHERE is_internal_qml = FALSE
                              AND total > 0
                              AND effective_date >= %s
                        ) AS ext_spend_30d,
                        (
                            SELECT COALESCE(SUM(p.total), 0)
                            FROM pos_mirror.pos_parts_order_lines p
                            JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                              AND m.catalog_item_id IS NOT NULL
                              AND m.is_generic_blocked = FALSE
                        ) AS mapped_spend_30d
                    """,
                    [cutoff_365, cutoff_30, cutoff_30, cutoff_30],
                )
                row = cur.fetchone()
            ext_30 = Decimal(str(row[8] or 0))
            mapped_30 = Decimal(str(row[9] or 0))
            mapped_pct = (
                ((mapped_30 / ext_30) * Decimal("100")).quantize(Decimal("0.1"))
                if ext_30 > ZERO
                else Decimal("0.0")
            )
            return {
                "subnav": {
                    "open_exceptions": int(row[0] or 0),
                    "shop_open_exceptions": int(row[1] or 0),
                    "catalog_count": int(row[2] or 0),
                    "unmapped_skus": int(row[3] or 0),
                },
                "kpis": {
                    "open_exceptions": int(row[4] or 0),
                    "est_variance_usd": _q2(Decimal(str(row[5] or 0))),
                    "fitment_mismatches": int(row[6] or 0),
                    "shop_spend_30d": _q2(Decimal(str(row[7] or 0))),
                    "mapped_spend_pct": mapped_pct,
                    "mirror_available": True,
                },
            }
        except DatabaseError:
            return {
                "subnav": get_parts_audit_subnav_counts(),
                "kpis": {
                    "open_exceptions": 0,
                    "est_variance_usd": ZERO,
                    "fitment_mismatches": 0,
                    "shop_spend_30d": ZERO,
                    "mapped_spend_pct": Decimal("0.0"),
                    "mirror_available": False,
                },
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, f"tab1_bundle:{norm_bearer}", _build, timeout=300)


def get_parts_audit_subnav_and_vendors() -> dict[str, Any]:
    """1-query cached bundle returning subnav counts + distinct vendor list (for Tabs 3 & 4)."""

    def _build() -> dict[str, Any]:
        cutoff_365 = eastern_today() - timedelta(days=365)
        try:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN') AS open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN' AND is_driver_charged = FALSE) AS shop_open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partscatalogitem WHERE is_active = TRUE) AS catalog_cnt,
                        (
                            SELECT COUNT(DISTINCT p.inventory_id)
                            FROM pos_mirror.pos_parts_order_lines p
                            LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
                            WHERE p.is_internal_qml = FALSE
                              AND p.total > 0
                              AND p.effective_date >= %s
                              AND m.id IS NULL
                        ) AS unmapped_cnt,
                        (
                            SELECT COALESCE(
                                JSON_AGG(JSON_BUILD_ARRAY(v.vendor_id, v.vendor_name) ORDER BY v.vendor_name ASC, v.vendor_id ASC),
                                '[]'::json
                            )
                            FROM (
                                SELECT DISTINCT vendor_id, vendor_name
                                FROM pos_mirror.pos_parts_order_lines
                                WHERE vendor_id IS NOT NULL AND vendor_name <> ''
                            ) v
                        ) AS vendors_json
                    """,
                    [cutoff_365],
                )
                row = cur.fetchone()
            raw_vendors = row[4] or []
            vendors = [(int(v[0]), str(v[1])) for v in raw_vendors]
            if not vendors:
                vendors = [(vid, name) for vid, name in sorted(KNOWN_VENDOR_NAMES.items(), key=lambda kv: kv[1])]
            return {
                "subnav": {
                    "open_exceptions": int(row[0] or 0),
                    "shop_open_exceptions": int(row[1] or 0),
                    "catalog_count": int(row[2] or 0),
                    "unmapped_skus": int(row[3] or 0),
                },
                "vendors": vendors,
            }
        except DatabaseError:
            return {
                "subnav": get_parts_audit_subnav_counts(),
                "vendors": [(vid, name) for vid, name in sorted(KNOWN_VENDOR_NAMES.items(), key=lambda kv: kv[1])],
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, "subnav_and_vendors", _build, timeout=300)


def get_cached_catalog_options() -> list[dict[str, Any]]:
    """Cached compact catalog list for Tab 3 inline SKU mapping dropdowns."""

    def _build() -> list[dict[str, Any]]:
        return list(
            PartsCatalogItem.objects.filter(is_active=True)
            .order_by("platform_code", "category", "canonical_name")
            .values("id", "platform_code", "year_min", "year_max", "category", "canonical_name")
        )

    return cached_call(CACHE_NS_PARTS_AUDIT, "catalog_options", _build, timeout=300)


def get_distinct_parts_vendors() -> list[tuple[int, str]]:
    """Cached vendor dropdown options from `pos_mirror.pos_parts_order_lines`."""
    return get_parts_audit_subnav_and_vendors()["vendors"]


def query_unmapped_high_spend_skus(
    *,
    q: str = "",
    vendor_id: int | None = None,
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """
    1-query Postgres CTE returning external `inventory_id`s not yet in `PartsSkuMapping`,
    ranked descending by trailing 12-month spend with `COUNT(*) OVER()` pagination.
    """
    cutoff_365 = eastern_today() - timedelta(days=365)
    safe_page = max(1, int(page or 1))
    safe_per_page = max(1, int(per_page or 50))
    offset = (safe_page - 1) * safe_per_page

    where_clauses = [
        "p.is_internal_qml = FALSE",
        "p.total > 0",
        "p.effective_date >= %s",
        "m.id IS NULL",
    ]
    params: list[Any] = [cutoff_365]

    if vendor_id is not None:
        where_clauses.append("p.vendor_id = %s")
        params.append(int(vendor_id))

    clean_q = (q or "").strip()
    if clean_q:
        like_pat = f"%{clean_q.replace('%', '\\%').replace('_', '\\_')}%"
        if clean_q.isdigit():
            where_clauses.append("(p.inventory_id = %s OR p.inventory_desc ILIKE %s ESCAPE '\\')")
            params.extend([int(clean_q), like_pat])
        else:
            where_clauses.append("p.inventory_desc ILIKE %s ESCAPE '\\'")
            params.append(like_pat)

    where_sql = " AND ".join(where_clauses)
    sql = f"""
        WITH agg AS (
            SELECT
                p.inventory_id,
                MAX(p.inventory_desc) AS last_seen_desc,
                COUNT(*) AS line_count,
                SUM(p.total) AS spend_12m,
                PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY p.effective_unit_price)
                    FILTER (WHERE p.effective_unit_price IS NOT NULL) AS median_unit_price,
                STRING_AGG(DISTINCT p.vendor_name, ', ' ORDER BY p.vendor_name) AS vendors_str,
                STRING_AGG(DISTINCT p.platform_code, ', ' ORDER BY p.platform_code) AS platforms_str,
                MAX(p.effective_date) AS last_order_date
            FROM pos_mirror.pos_parts_order_lines p
            LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
            WHERE {where_sql}
            GROUP BY p.inventory_id
        )
        SELECT
            inventory_id,
            last_seen_desc,
            line_count,
            spend_12m,
            median_unit_price,
            vendors_str,
            platforms_str,
            last_order_date,
            COUNT(*) OVER() AS total_rows
        FROM agg
        ORDER BY spend_12m DESC, inventory_id ASC
        LIMIT %s OFFSET %s;
    """
    params.extend([safe_per_page, offset])

    try:
        with connection.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    except DatabaseError:
        return {
            "rows": [],
            "total_count": 0,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": 1,
            "mirror_available": False,
        }

    total_count = int(rows[0][8]) if rows else 0
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)
    items = [
        {
            "inventory_id": int(r[0]),
            "last_seen_desc": r[1] or "",
            "line_count": int(r[2] or 0),
            "spend_12m": _q2(Decimal(str(r[3] or 0))),
            "median_unit_price": _q2(Decimal(str(r[4]))) if r[4] is not None else None,
            "vendors_str": r[5] or "",
            "platforms_str": r[6] or "",
            "last_order_date": r[7],
        }
        for r in rows
    ]
    return {
        "rows": items,
        "total_count": total_count,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "mirror_available": True,
    }
