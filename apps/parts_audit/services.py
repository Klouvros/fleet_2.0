"""
Zero-Setup Autopilot Parts Audit Engine + Cached Query Builders.

Designed for 2 GB Droplet headroom:
- `reconcile_parts_audit_exceptions()` refreshes 365-day (excl. last 7d) auto-baselines,
  evaluates all 7 rules (incl. zero-mapping `AUTO_PRICE_DRIFT`), and runs 1-to-1
  Bekman's credit-memo auto-closing inside `sync_mirror_downstream`.
- `refresh_parts_sku_suggestions()` scores unmapped >= $500 SKUs against `PartsCatalogItem`
  with hard directional conflict vetoes (LH/RH, FR/RR, UPPER/LOWER).
- All UI tabs use single-query Postgres CTE/JSON aggregations so cold-cache query
  counts stay comfortably <= 9 (inside the <= 10 ceiling).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
from typing import Any

from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.core.cache_utils import (
    CACHE_NS_PARTS_AUDIT,
    cached_call,
    invalidate_parts_audit_cache,
)
from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.parts_audit.models import (
    KNOWN_VENDOR_NAMES,
    PartsAuditException,
    PartsAuditSettings,
    PartsAutoGuideItem,
    PartsCatalogItem,
    PartsSkuBaseline,
    PartsSkuMapping,
    PartsSkuSuggestion,
    PartsVendorQuote,
)
from apps.pos_mirror.models import PosMedallion, PosPartsOrderLine

ZERO = Decimal("0.00")
TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")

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

# Non-part lines excluded from Auto Order Guide & 180d Actuals
_NON_PART_ACTUALS_RE = re.compile(
    r"\b(?:TAX|SALES\s*TAX|CORE|CORE\s*PRICE|CORE\s*CHARGE|SHIPPING|FREIGHT|LABOR|DISCOUNT|CREDIT|SHOP\s*SUPPL|FEE|DELIVERY|MISC)\b",
    re.IGNORECASE,
)

ASSIGNED_VEHICLE_PLATFORMS = frozenset({"TRANSIT", "NV200", "RAV4", "ESCAPE", "SIENNA", "PRIUS_V"})

# Auto-Suggester stopwords, canonicalizations & hard directional conflict sets
_SUGGEST_STOPWORDS = frozenset(
    {
        "FORD", "NISSAN", "TOYOTA", "TRANSIT", "CONNECT", "NV200", "NV", "RAV4", "RAV",
        "ESCAPE", "ESC", "SIENNA", "SIEN", "PRIUS", "HYBRID", "WAV", "TAXI",
        "ASSY", "ASY", "ASSEMBLY", "OEM", "OE", "AF", "AFTERMARKET", "NEW", "PART",
        "PARTS", "KIT", "SET", "FOR", "WITH", "AND", "THE", "OF", "TO", "IN", "A", "W",
        "EA", "EACH", "PR", "BX", "BOX", "PC", "PCS",
    }
)
_TOKEN_SYNONYMS: dict[str, str] = {
    "LEFT": "LH", "L": "LH", "LS": "LH", "DRIVER": "LH", "DRVR": "LH",
    "RIGHT": "RH", "R": "RH", "RS": "RH", "PASS": "RH", "PASSENGER": "RH",
    "FRONT": "FRT", "FR": "FRT", "F": "FRT",
    "REAR": "RR", "BACK": "RR",
    "UPPER": "UPR", "TOP": "UPR",
    "LOWER": "LWR", "BOT": "LWR", "BOTTOM": "LWR",
    "PADS": "PAD", "ROTORS": "ROTOR", "BEARINGS": "BEARING", "SENSORS": "SENSOR",
    "SHOCKS": "SHOCK", "STRUTS": "STRUT", "FILTERS": "FILTER", "ALTERNATORS": "ALTERNATOR",
    "STARTERS": "STARTER", "CALIPERS": "CALIPER", "BLADES": "BLADE", "MOUNTS": "MOUNT",
    "MOUNTING": "MOUNT", "BUMPERS": "BUMPER", "LIGHTS": "LIGHT", "LAMPS": "LAMP",
    "HEADLIGHTS": "HEADLIGHT", "HEADLAMP": "HEADLIGHT", "HEADLAMPS": "HEADLIGHT",
    "TAILLIGHTS": "TAILLIGHT", "TAILLAMP": "TAILLIGHT", "MIRRORS": "MIRROR",
    "HUBS": "HUB", "AXLES": "AXLE", "ARMS": "ARM", "LINKS": "LINK", "COILS": "COIL",
    "PLUGS": "PLUG", "PUMPS": "PUMP", "BELTS": "BELT", "HOSES": "HOSE",
    "TENSIONERS": "TENSIONER", "CYLINDERS": "CYLINDER", "SHOES": "SHOE",
    "DRUMS": "DRUM", "DOORS": "DOOR", "FENDERS": "FENDER", "GRILLES": "GRILLE",
}
_SIDE_LEFT = frozenset({"LH", "LEFT", "LS", "DRIVER", "DRVR"})
_SIDE_RIGHT = frozenset({"RH", "RIGHT", "RS", "PASS", "PASSENGER"})
_END_FRONT = frozenset({"FRT", "FR", "FRONT"})
_END_REAR = frozenset({"RR", "REAR", "BACK"})
_VERT_UPPER = frozenset({"UPR", "UPPER", "TOP"})
_VERT_LOWER = frozenset({"LWR", "LOWER", "BOT", "BOTTOM"})
_YEAR_TOKEN_RE = re.compile(r"^(?:19|20)\d{2}$|^\d{2}[-/]\d{2}$|^\d{2}\+$")
_PART_NO_TOKEN_RE = re.compile(r"^(?=.*[A-Z])(?=.*\d)[A-Z0-9-]{6,}$")


def _q2(val: Decimal | float | int | None) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES)


def resolve_effective_platform(platform_code: str | None, inventory_desc: str | None) -> str:
    """
    Shared deterministic platform resolver used by BOTH `refresh_parts_auto_guide()`
    and `reconcile_parts_audit_exceptions()` so stock-billed model parts (e.g.,
    `NV200 Catalytic Converter`) reliably map to the exact same `effective_platform`.
    """
    norm = (platform_code or "OTHER").strip().upper()
    if norm in ASSIGNED_VEHICLE_PLATFORMS:
        return norm
    desc = (inventory_desc or "").strip()
    if desc and norm in ("STOCK", "OTHER"):
        matched: list[str] = []
        for pcode, pat in _MODEL_TOKEN_PATTERNS:
            if pat.search(desc):
                matched.append(pcode)
        if len(matched) == 1:
            return matched[0]
    return norm or "OTHER"


def _percentile_cont(sorted_vals: list[Decimal], q: float) -> Decimal:
    """Exact linear-interpolated percentile matching PostgreSQL PERCENTILE_CONT."""
    n = len(sorted_vals)
    if n == 0:
        return ZERO
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = Decimal(str(pos - lo))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def refresh_parts_auto_guide() -> dict[str, Any]:
    """
    Rebuild/upsert `PartsAutoGuideItem` in <= 2 SQL queries over trailing 365 days
    of positive external `pos_mirror.pos_parts_order_lines`:
      - Excludes non-part junk (TAX, CORE, SHIPPING, LABOR, MISC, DISCOUNT, CREDIT).
      - Routes STOCK lines uniquely naming 1 fleet platform into that platform via
        shared `resolve_effective_platform()`.
      - Computes clean baseline stats (`baseline_median_price`, `p25`, `p75`, `iqr_ratio`)
        strictly over `[today - 365d, today - 7d)` so this week's hike never pollutes itself.
      - Preserves staff overrides (`approved_price_cap`, `approved_as_of`, `approved_by`, `is_hidden`).
    """
    today = eastern_today()
    cutoff_365 = today - timedelta(days=365)
    cutoff_7 = today - timedelta(days=7)

    sql = """
        SELECT
            order_detail_id,
            vendor_id,
            vendor_name,
            inventory_id,
            inventory_desc,
            platform_code,
            make_year,
            effective_date,
            quantity,
            total,
            effective_unit_price
        FROM pos_mirror.pos_parts_order_lines
        WHERE is_internal_qml = FALSE
          AND total > 0
          AND effective_unit_price IS NOT NULL
          AND effective_unit_price > 0
          AND effective_date >= %s
        ORDER BY effective_date ASC, order_detail_id ASC;
    """
    try:
        with connection.cursor() as cur:
            cur.execute(sql, [cutoff_365])
            raw_rows = cur.fetchall()
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:200]}

    buckets: dict[tuple[str, int, int], dict[str, Any]] = {}
    for r in raw_rows:
        detail_id = int(r[0])
        vid = int(r[1] or 0)
        vname = (r[2] or KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")).strip()[:120]
        inv_id = int(r[3] or 0)
        desc = (r[4] or "").strip()[:255]
        raw_plat = (r[5] or "OTHER").strip().upper()
        make_year = r[6]
        eff_date: date | None = r[7]
        qty = Decimal(str(r[8] or 0))
        tot = Decimal(str(r[9] or 0))
        unit_p = Decimal(str(r[10]))

        if not desc or _NON_PART_ACTUALS_RE.search(desc):
            continue

        eff_plat = resolve_effective_platform(raw_plat, desc)
        key = (eff_plat, vid, inv_id)
        b = buckets.get(key)
        if b is None:
            b = {
                "vendor_name": vname,
                "inventory_desc": desc,
                "all_prices": [],
                "baseline_prices": [],
                "years": [],
                "total_qty": ZERO,
                "spend": ZERO,
                "last_paid_price": None,
                "last_order_date": None,
                "last_detail_id": -1,
            }
            buckets[key] = b

        b["vendor_name"] = vname or b["vendor_name"]
        b["inventory_desc"] = desc or b["inventory_desc"]
        b["all_prices"].append(unit_p)
        if eff_date is not None and eff_date < cutoff_7:
            b["baseline_prices"].append(unit_p)
        if raw_plat != "STOCK" and make_year is not None and 1980 <= int(make_year) <= 2099:
            b["years"].append(int(make_year))
        b["total_qty"] += qty
        b["spend"] += tot
        if eff_date is not None and (
            b["last_order_date"] is None
            or eff_date > b["last_order_date"]
            or (eff_date == b["last_order_date"] and detail_id > b["last_detail_id"])
        ):
            b["last_order_date"] = eff_date
            b["last_detail_id"] = detail_id
            b["last_paid_price"] = unit_p

    existing_map: dict[tuple[str, int, int], PartsAutoGuideItem] = {
        (g.effective_platform, g.vendor_id, g.inventory_id): g
        for g in PartsAutoGuideItem.objects.all()
    }

    to_create: list[PartsAutoGuideItem] = []
    to_update: list[PartsAutoGuideItem] = []
    update_fields = [
        "vendor_name",
        "inventory_desc",
        "observed_year_min",
        "observed_year_max",
        "buy_count_365d",
        "buy_count_baseline",
        "total_qty_365d",
        "spend_365d",
        "baseline_median_price",
        "p25_price",
        "p75_price",
        "iqr_ratio",
        "min_price_365d",
        "max_price_365d",
        "last_paid_price",
        "last_order_date",
        "is_stable",
        "is_polluted",
        "price_trend_pct",
    ]

    for (eff_plat, vid, inv_id), b in buckets.items():
        all_sorted = sorted(b["all_prices"])
        base_sorted = sorted(b["baseline_prices"])
        buy_365 = len(all_sorted)
        buy_base = len(base_sorted)

        stats_source = base_sorted if buy_base > 0 else all_sorted
        p25 = _q2(_percentile_cont(stats_source, 0.25))
        median = _q2(_percentile_cont(stats_source, 0.50))
        p75 = _q2(_percentile_cont(stats_source, 0.75))
        min_p = _q2(all_sorted[0])
        max_p = _q2(all_sorted[-1])
        last_p = _q2(b["last_paid_price"]) if b["last_paid_price"] is not None else median

        iqr_ratio: Decimal | None = None
        if buy_base > 0 and median > ZERO:
            iqr_ratio = ((p75 - p25) / median).quantize(FOUR_PLACES)

        is_stable = bool(buy_base >= 3 and iqr_ratio is not None and iqr_ratio < Decimal("0.2500"))
        is_polluted = bool(buy_365 >= 3 and median > ZERO and max_p > (median * Decimal("2.50")))
        trend_pct: Decimal | None = None
        if median > ZERO and last_p is not None:
            raw_trend = ((last_p - median) / median) * Decimal("100")
            # Clamp extreme display trends within Decimal(7, 2)
            raw_trend = max(Decimal("-9999.99"), min(Decimal("9999.99"), raw_trend))
            trend_pct = raw_trend.quantize(TWO_PLACES)

        y_min = min(b["years"]) if b["years"] else None
        y_max = max(b["years"]) if b["years"] else None

        payload = {
            "vendor_name": b["vendor_name"],
            "inventory_desc": b["inventory_desc"],
            "observed_year_min": y_min,
            "observed_year_max": y_max,
            "buy_count_365d": buy_365,
            "buy_count_baseline": buy_base,
            "total_qty_365d": _q2(b["total_qty"]),
            "spend_365d": _q2(b["spend"]),
            "baseline_median_price": median,
            "p25_price": p25,
            "p75_price": p75,
            "iqr_ratio": iqr_ratio,
            "min_price_365d": min_p,
            "max_price_365d": max_p,
            "last_paid_price": last_p,
            "last_order_date": b["last_order_date"],
            "is_stable": is_stable,
            "is_polluted": is_polluted,
            "price_trend_pct": trend_pct,
        }

        existing = existing_map.get((eff_plat, vid, inv_id))
        if existing is None:
            to_create.append(
                PartsAutoGuideItem(
                    effective_platform=eff_plat,
                    vendor_id=vid,
                    inventory_id=inv_id,
                    **payload,
                )
            )
        else:
            changed = False
            for fld in update_fields:
                if getattr(existing, fld) != payload[fld]:
                    setattr(existing, fld, payload[fld])
                    changed = True
            if changed:
                to_update.append(existing)

    if to_create or to_update:
        with transaction.atomic():
            if to_create:
                PartsAutoGuideItem.objects.bulk_create(to_create, ignore_conflicts=True, batch_size=500)
            if to_update:
                PartsAutoGuideItem.objects.bulk_update(to_update, update_fields, batch_size=500)

    return {
        "skipped": False,
        "guide_items_total": len(buckets),
        "created_count": len(to_create),
        "updated_count": len(to_update),
    }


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


def parse_unified_buying_guide_query(
    raw_query: str,
    explicit_vehicle: str = "",
) -> tuple[dict[str, Any] | None, str, str]:
    """
    Parse the Smart Buying Guide unified search bar.
    Accepts Medallion #, VIN (full/last 6), Part Keyword, or "<Medallion/VIN> <Keyword>".
    Returns (resolved_vehicle, part_keyword, unmatched_vehicle_token).
    """
    if explicit_vehicle.strip():
        veh = lookup_vehicle_fitment(explicit_vehicle.strip())
        return veh, (raw_query or "").strip(), (explicit_vehicle.strip() if veh is None else "")

    cleaned = (raw_query or "").strip()
    if not cleaned:
        return None, "", ""

    tokens = cleaned.split()
    first = tokens[0]

    # Only probe DB for vehicle lookup if the token looks like a medallion (<=6 alnum w/ digit) or VIN (>=6 alnum w/ digit)
    looks_like_vehicle = any(ch.isdigit() for ch in first) and len(first) <= 17
    if looks_like_vehicle:
        veh = lookup_vehicle_fitment(first)
        if veh is not None:
            remaining_kw = " ".join(tokens[1:]).strip()
            return veh, remaining_kw, ""

    # No vehicle match — treat full input as part keyword
    return None, cleaned, ""


def detect_description_fitment_mismatch(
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


# ============================================================================
# 1. Zero-Mapping Auto-Baseline Refresh (`PartsSkuBaseline`)
# ============================================================================


def _refresh_parts_sku_baselines_internal(
    *,
    cfg: PartsAuditSettings | None = None,
    window_days_override: int | None = None,
) -> dict[str, Any]:
    """
    Rebuild/upsert `(vendor_id, inventory_id)` price baselines & recent drift stats in <= 2 SQL queries:
      - Prior 365-day baseline window: `[today - drift_window_days - 365d, today - drift_window_days)`
      - Recent window: `[today - drift_window_days, today]`
      - Hard anti-junk filters applied to BOTH windows:
        external only, total > 0, 0 < qty <= 50, non-part junk descriptions excluded,
        and entry arithmetic typos (`raw_price > 0 and |raw_price * qty - subtotal| > 0.05`) excluded.
      - Extreme bundle/wrong-SKU outliers (`> prior_median * drift_max_multiplier`) excluded from
        recent metrics AND from `last_paid_price` / `last_order_date` so typos never pollute prices.
      - Preserves staff overrides (`approved_unit_price`, `approved_as_of`, `approved_by`, `is_hidden`).
    """
    if cfg is None:
        cfg = PartsAuditSettings.get_solo()

    drift_window_days = (
        max(1, int(window_days_override))
        if window_days_override is not None
        else max(1, int(cfg.drift_window_days or 90))
    )
    drift_max_mult = (
        Decimal(cfg.drift_max_multiplier)
        if cfg.drift_max_multiplier and cfg.drift_max_multiplier > Decimal("1.00")
        else Decimal("2.20")
    )

    today = eastern_today()
    recent_start = today - timedelta(days=drift_window_days)
    prior_start = recent_start - timedelta(days=365)
    cutoff_365 = today - timedelta(days=365)
    cutoff_180 = today - timedelta(days=180)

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
        )
        SELECT
            p.order_detail_id,
            p.order_id,
            p.vendor_id,
            p.vendor_name,
            p.vendor_inv,
            p.inventory_id,
            p.inventory_desc,
            p.platform_code,
            p.make_year,
            p.effective_date,
            p.quantity,
            p.total,
            p.effective_unit_price,
            p.is_driver_charged,
            p.vin,
            COALESCE(NULLIF(mt.medallion_no, ''), NULLIF(mv.medallion_no, ''), '') AS resolved_medallion
        FROM pos_mirror.pos_parts_order_lines p
        LEFT JOIN pos_mirror.pos_medallions mt ON mt.taxi_id = p.taxi_id
        LEFT JOIN med_by_vin mv ON mv.vin_key = UPPER(TRIM(p.vin))
        WHERE p.is_internal_qml = FALSE
          AND p.total > 0
          AND p.effective_unit_price IS NOT NULL
          AND p.effective_unit_price > 0
          AND p.quantity > 0
          AND p.quantity <= 50
          AND p.effective_date >= %s
          AND NOT (
              p.raw_price IS NOT NULL
              AND p.raw_price > 0
              AND ABS(p.raw_price * p.quantity - p.effective_subtotal) > 0.05
          )
        ORDER BY p.effective_date ASC, p.order_detail_id ASC;
    """
    try:
        with connection.cursor() as cur:
            cur.execute(sql, [prior_start])
            raw_rows = cur.fetchall()
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:200]}

    buckets: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for r in raw_rows:
        desc = (r[6] or "").strip()[:255]
        if not desc or _NON_PART_ACTUALS_RE.search(desc):
            continue
        vid = int(r[2] or 0)
        inv_id = int(r[5] or 0)
        eff_date: date | None = r[9]
        if eff_date is None:
            continue
        raw_plat = (r[7] or "OTHER").strip().upper()
        buckets.setdefault((vid, inv_id), []).append(
            {
                "order_detail_id": int(r[0]),
                "order_id": int(r[1]),
                "vendor_id": vid,
                "vendor_name": (r[3] or KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")).strip()[:120],
                "vendor_inv": (r[4] or "").strip()[:80],
                "inventory_id": inv_id,
                "inventory_desc": desc,
                "raw_platform": raw_plat,
                "effective_platform": resolve_effective_platform(raw_plat, desc),
                "make_year": int(r[8]) if (r[8] is not None and 1980 <= int(r[8]) <= 2099) else None,
                "effective_date": eff_date,
                "quantity": Decimal(str(r[10] or 0)),
                "total": Decimal(str(r[11] or 0)),
                "unit_price": _q2(Decimal(str(r[12]))),
                "is_driver_charged": bool(r[13]),
                "vin": (r[14] or "").strip()[:32],
                "medallion_no": (r[15] or "").strip()[:24],
            }
        )

    existing_map: dict[tuple[int, int], PartsSkuBaseline] = {
        (b.vendor_id, b.inventory_id): b for b in PartsSkuBaseline.objects.all()
    }

    to_create: list[PartsSkuBaseline] = []
    to_update: list[PartsSkuBaseline] = []
    update_fields = [
        "vendor_name",
        "inventory_desc",
        "primary_platform",
        "observed_platforms",
        "observed_year_min",
        "observed_year_max",
        "clean_median_price",
        "p25_price",
        "p75_price",
        "iqr_ratio",
        "is_stable",
        "buy_count",
        "buy_count_12m",
        "spend_180d",
        "spend_12m",
        "recent_median_price",
        "recent_buy_count",
        "recent_qty",
        "recent_overpay_usd",
        "price_change_pct",
        "last_paid_price",
        "last_order_date",
        "cross_vendor_best_price",
        "cross_vendor_best_vendor",
    ]

    computed_payloads: dict[tuple[int, int], dict[str, Any]] = {}
    clean_recent_by_key: dict[tuple[int, int], list[dict[str, Any]]] = {}

    for (vid, inv_id), all_rows in buckets.items():
        prior_rows = [r for r in all_rows if r["effective_date"] < recent_start]
        recent_rows = [r for r in all_rows if r["effective_date"] >= recent_start]

        prior_prices = sorted(r["unit_price"] for r in prior_rows)
        prior_buy_count = len(prior_prices)

        if prior_buy_count > 0:
            p25 = _q2(_percentile_cont(prior_prices, 0.25))
            clean_median = _q2(_percentile_cont(prior_prices, 0.50))
            p75 = _q2(_percentile_cont(prior_prices, 0.75))
            iqr_ratio = (
                ((p75 - p25) / clean_median).quantize(FOUR_PLACES)
                if clean_median > ZERO
                else None
            )
            is_stable = bool(
                prior_buy_count >= 3
                and iqr_ratio is not None
                and iqr_ratio < Decimal("0.2000")
            )
            max_allowed = (clean_median * drift_max_mult).quantize(TWO_PLACES)
            clean_recent = [r for r in recent_rows if r["unit_price"] <= max_allowed]
            clean_all = [r for r in all_rows if r["unit_price"] <= max_allowed] or prior_rows
        else:
            rec_sorted = sorted(r["unit_price"] for r in recent_rows)
            if not rec_sorted:
                continue
            p25 = _q2(_percentile_cont(rec_sorted, 0.25))
            clean_median = _q2(_percentile_cont(rec_sorted, 0.50))
            p75 = _q2(_percentile_cont(rec_sorted, 0.75))
            iqr_ratio = (
                ((p75 - p25) / clean_median).quantize(FOUR_PLACES)
                if clean_median > ZERO
                else None
            )
            is_stable = False
            clean_recent = recent_rows
            clean_all = all_rows

        clean_recent_by_key[(vid, inv_id)] = clean_recent

        # Clean latest price & date strictly from non-outlier rows (Guardrail #4)
        latest_row = max(clean_all, key=lambda r: (r["effective_date"], r["order_detail_id"]))
        last_paid = latest_row["unit_price"]
        last_date = latest_row["effective_date"]
        vname = latest_row["vendor_name"]
        desc = latest_row["inventory_desc"]

        recent_sorted = sorted(r["unit_price"] for r in clean_recent)
        recent_buy_count = len(recent_sorted)
        recent_median = (
            _q2(_percentile_cont(recent_sorted, 0.50)) if recent_sorted else None
        )
        recent_qty = _q2(sum((r["quantity"] for r in clean_recent), ZERO))

        existing = existing_map.get((vid, inv_id))
        ref_price = (
            existing.approved_unit_price
            if (existing is not None and existing.approved_unit_price is not None and existing.approved_unit_price > ZERO)
            else clean_median
        )

        recent_overpay = ZERO
        if ref_price > ZERO and clean_recent:
            recent_overpay = _q2(
                sum(
                    ((r["unit_price"] - ref_price) * r["quantity"] for r in clean_recent if r["unit_price"] > ref_price),
                    ZERO,
                )
            )

        price_change_pct: Decimal | None = None
        if ref_price > ZERO and last_paid is not None:
            raw_pct = ((last_paid - ref_price) / ref_price) * Decimal("100")
            raw_pct = max(Decimal("-9999.99"), min(Decimal("9999.99"), raw_pct))
            price_change_pct = raw_pct.quantize(TWO_PLACES)

        clean_12m = [r for r in clean_all if r["effective_date"] >= cutoff_365]
        clean_180 = [r for r in clean_all if r["effective_date"] >= cutoff_180]
        buy_count_12m = len(clean_12m)
        spend_12m = _q2(sum((r["total"] for r in clean_12m), ZERO))
        spend_180d = _q2(sum((r["total"] for r in clean_180), ZERO))

        plat_source = clean_12m or clean_all
        plat_counts: dict[str, int] = {}
        veh_plat_counts: dict[str, int] = {}
        years: list[int] = []
        for r in plat_source:
            ep = r["effective_platform"]
            plat_counts[ep] = plat_counts.get(ep, 0) + 1
            if ep in ASSIGNED_VEHICLE_PLATFORMS:
                veh_plat_counts[ep] = veh_plat_counts.get(ep, 0) + 1
            if r["raw_platform"] != "STOCK" and r["make_year"] is not None:
                years.append(r["make_year"])

        if veh_plat_counts:
            primary_plat = sorted(veh_plat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        elif plat_counts:
            primary_plat = sorted(plat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        else:
            primary_plat = "OTHER"

        # Stable deterministic platform list (assigned vehicle platforms first, then STOCK/OTHER)
        obs_sorted = sorted(
            plat_counts.keys(),
            key=lambda p: (0 if p in ASSIGNED_VEHICLE_PLATFORMS else 1, p),
        )
        observed_platforms = ",".join(obs_sorted)[:120]

        computed_payloads[(vid, inv_id)] = {
            "vendor_name": vname,
            "inventory_desc": desc,
            "primary_platform": primary_plat[:16],
            "observed_platforms": observed_platforms,
            "observed_year_min": min(years) if years else None,
            "observed_year_max": max(years) if years else None,
            "clean_median_price": clean_median,
            "p25_price": p25,
            "p75_price": p75,
            "iqr_ratio": iqr_ratio,
            "is_stable": is_stable,
            "buy_count": prior_buy_count,
            "buy_count_12m": buy_count_12m,
            "spend_180d": spend_180d,
            "spend_12m": spend_12m,
            "recent_median_price": recent_median,
            "recent_buy_count": recent_buy_count,
            "recent_qty": recent_qty,
            "recent_overpay_usd": recent_overpay,
            "price_change_pct": price_change_pct,
            "last_paid_price": last_paid,
            "last_order_date": last_date,
            "cross_vendor_best_price": None,
            "cross_vendor_best_vendor": "",
        }

    # Compute cross-vendor lowest clean price per inventory_id across non-hidden baselines
    best_by_inv: dict[int, tuple[int, Decimal, int, str]] = {}
    for (vid, inv_id), p in computed_payloads.items():
        ex = existing_map.get((vid, inv_id))
        if ex is not None and ex.is_hidden:
            continue
        rank_key = (0 if p["is_stable"] else 1, p["clean_median_price"], vid, p["vendor_name"])
        prev = best_by_inv.get(inv_id)
        if prev is None or rank_key[:3] < prev[:3]:
            best_by_inv[inv_id] = rank_key

    baselines_by_key: dict[tuple[int, int], PartsSkuBaseline] = {}
    for (vid, inv_id), payload in computed_payloads.items():
        best = best_by_inv.get(inv_id)
        if best is not None:
            payload["cross_vendor_best_price"] = best[1]
            payload["cross_vendor_best_vendor"] = best[3][:120]

        existing = existing_map.get((vid, inv_id))
        if existing is None:
            obj = PartsSkuBaseline(vendor_id=vid, inventory_id=inv_id, **payload)
            to_create.append(obj)
            baselines_by_key[(vid, inv_id)] = obj
        else:
            changed = False
            for fld in update_fields:
                if getattr(existing, fld) != payload[fld]:
                    setattr(existing, fld, payload[fld])
                    changed = True
            if changed:
                to_update.append(existing)
            baselines_by_key[(vid, inv_id)] = existing

    if to_create or to_update:
        with transaction.atomic():
            if to_create:
                PartsSkuBaseline.objects.bulk_create(to_create, ignore_conflicts=True, batch_size=500)
            if to_update:
                PartsSkuBaseline.objects.bulk_update(to_update, update_fields, batch_size=500)

    return {
        "skipped": False,
        "lines_scanned": len(raw_rows),
        "baselines_total": len(computed_payloads),
        "created_count": len(to_create),
        "updated_count": len(to_update),
        "baselines_by_key": baselines_by_key,
        "clean_recent_by_key": clean_recent_by_key,
    }


def refresh_parts_sku_baselines(*, cfg: PartsAuditSettings | None = None) -> dict[str, Any]:
    """Public wrapper returning summary counts for `(vendor_id, inventory_id)` baseline refresh."""
    res = _refresh_parts_sku_baselines_internal(cfg=cfg)
    if res.get("skipped"):
        return res
    return {
        "skipped": False,
        "baselines_total": res["baselines_total"],
        "created_count": res["created_count"],
        "updated_count": res["updated_count"],
    }


# ============================================================================
# 2. 1-to-1 Bekman's Credit-Memo Auto-Closer
# ============================================================================


def auto_close_credit_memo_exceptions() -> dict[str, Any]:
    """
    Auto-close `CREDIT_REQUESTED` exceptions when a matching negative external
    `PosPartsOrderLine` (`total < 0`) appears in Bekman's within 60 days.
    Guardrails:
      1) Match exact `(vendor_id, UPPER(TRIM(vendor_inv)))` first.
      2) Fallback `(vendor_id, inventory_id)` requires `ABS(credit.total) >= 80%` of
         `exc.estimated_variance_usd` (or within 10% of `exc.total`).
      3) Strict 1-to-1 consumption: each negative `order_detail_id` closes AT MOST ONE
         (oldest) matching `CREDIT_REQUESTED` exception.
    """
    open_credits = list(
        PartsAuditException.objects.filter(
            status=PartsAuditException.Status.CREDIT_REQUESTED
        ).order_by("effective_date", "id")
    )
    if not open_credits:
        return {"skipped": False, "auto_closed_count": 0}

    vendor_ids = sorted({exc.vendor_id for exc in open_credits if exc.vendor_id})
    dates = [
        exc.effective_date or (exc.created_at.date() if exc.created_at else eastern_today())
        for exc in open_credits
    ]
    min_date = min(dates)
    max_date = max(dates) + timedelta(days=60)

    try:
        credit_lines = list(
            PosPartsOrderLine.objects.filter(
                is_internal_qml=False,
                total__lt=ZERO,
                vendor_id__in=vendor_ids,
                effective_date__gte=min_date,
                effective_date__lte=max_date,
            )
            .order_by("effective_date", "order_detail_id")
            .values(
                "order_detail_id",
                "order_id",
                "vendor_id",
                "vendor_inv",
                "inventory_id",
                "effective_date",
                "total",
            )
        )
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:200], "auto_closed_count": 0}

    if not credit_lines:
        return {"skipped": False, "auto_closed_count": 0}

    consumed_credit_ids: set[int] = set()
    matched_updates: list[tuple[PartsAuditException, dict[str, Any], str]] = []

    def _credit_in_window(exc_date: date, c_date: date | None) -> bool:
        if c_date is None:
            return False
        delta = (c_date - exc_date).days
        return 0 <= delta <= 60

    for exc in open_credits:
        exc_date = exc.effective_date or (exc.created_at.date() if exc.created_at else eastern_today())
        exc_inv_norm = (exc.vendor_inv or "").strip().upper()
        matched_credit: dict[str, Any] | None = None
        match_type = ""

        # Pass 1: Exact (vendor_id, UPPER(TRIM(vendor_inv))) match
        if exc_inv_norm:
            for cl in credit_lines:
                if cl["order_detail_id"] in consumed_credit_ids:
                    continue
                if cl["vendor_id"] != exc.vendor_id:
                    continue
                if not _credit_in_window(exc_date, cl["effective_date"]):
                    continue
                if (cl["vendor_inv"] or "").strip().upper() == exc_inv_norm:
                    matched_credit = cl
                    match_type = "invoice"
                    break

        # Pass 2: Fallback (vendor_id, inventory_id) + dollar amount guardrail
        if matched_credit is None and exc.inventory_id:
            target_var = exc.estimated_variance_usd if (exc.estimated_variance_usd and exc.estimated_variance_usd > ZERO) else ZERO
            target_tot = exc.total if (exc.total and exc.total > ZERO) else ZERO
            for cl in credit_lines:
                if cl["order_detail_id"] in consumed_credit_ids:
                    continue
                if cl["vendor_id"] != exc.vendor_id or cl["inventory_id"] != exc.inventory_id:
                    continue
                if not _credit_in_window(exc_date, cl["effective_date"]):
                    continue
                abs_credit = abs(Decimal(cl["total"] or ZERO))
                matches_var = target_var > ZERO and abs_credit >= (target_var * Decimal("0.80"))
                matches_tot = target_tot > ZERO and abs(abs_credit - target_tot) <= (target_tot * Decimal("0.10"))
                if matches_var or matches_tot:
                    matched_credit = cl
                    match_type = "sku_amount"
                    break

        if matched_credit is not None:
            consumed_credit_ids.add(matched_credit["order_detail_id"])
            matched_updates.append((exc, matched_credit, match_type))

    if not matched_updates:
        return {"skipped": False, "auto_closed_count": 0}

    now = timezone.now()
    to_save: list[PartsAuditException] = []
    audit_logs: list[AuditLog] = []
    for exc, cl, match_type in matched_updates:
        abs_amt = abs(Decimal(cl["total"] or ZERO)).quantize(TWO_PLACES)
        inv_lbl = (cl["vendor_inv"] or "").strip() or f"Order #{cl['order_id']}"
        exc.status = PartsAuditException.Status.RESOLVED
        exc.resolved_at = now
        exc.resolution_note = (
            f"Auto-closed: matching vendor credit memo detected in Bekman's "
            f"(Detail #{cl['order_detail_id']}, Inv {inv_lbl}, -${abs_amt})"
        )
        to_save.append(exc)
        audit_logs.append(
            AuditLog(
                actor=None,
                module="parts_audit",
                record_id=str(exc.pk),
                action="AUTO_CLOSE_CREDIT_MEMO",
                diff_json={
                    "order_detail_id": exc.order_detail_id,
                    "rule_code": exc.rule_code,
                    "credit_order_detail_id": cl["order_detail_id"],
                    "credit_order_id": cl["order_id"],
                    "credit_vendor_inv": cl["vendor_inv"],
                    "credit_amount": str(abs_amt),
                    "match_type": match_type,
                },
            )
        )

    with transaction.atomic():
        PartsAuditException.objects.bulk_update(
            to_save, ["status", "resolved_at", "resolution_note", "updated_at"]
        )
        AuditLog.objects.bulk_create(audit_logs)

    invalidate_parts_audit_cache()
    return {"skipped": False, "auto_closed_count": len(to_save)}


# ============================================================================
# 3. Core Audit Rule Evaluator & Reconciliation Orchestrator
# ============================================================================


def _evaluate_line_exceptions(
    line: dict[str, Any],
    *,
    cfg: PartsAuditSettings,
    excluded_stock_vendors: set[int],
    mapping: PartsSkuMapping | None,
    item_quotes: list[PartsVendorQuote],
    guide_item: PartsAutoGuideItem | None = None,
    is_hidden_sku: bool = False,
) -> list[dict[str, Any]]:
    """Pure Python evaluation of all audit rules (including zero-mapping AUTO_PRICE_DRIFT)."""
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
    is_generic_blocked = bool(mapping is not None and mapping.is_generic_blocked)
    catalog_item: PartsCatalogItem | None = (
        mapping.catalog_item if (mapping is not None and not is_generic_blocked) else None
    )

    triggered_price_breach = False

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
                triggered_price_breach = True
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
    # Rule 1b: AUTO_PRICE_DRIFT (Purchase-driven PartsAutoGuideItem; skips PRICE_BREACH, hidden & generic-blocked)
    # ------------------------------------------------------------------
    if (
        not triggered_price_breach
        and not is_generic_blocked
        and not is_hidden_sku
        and eff_unit is not None
        and guide_item is not None
        and not guide_item.is_hidden
    ):
        ref_base = guide_item.drift_reference_price
        if ref_base is not None and ref_base > ZERO:
            drift_threshold = ref_base * (Decimal("1.00") + (cfg.auto_drift_pct / Decimal("100")))
            var_usd = _q2((eff_unit - ref_base) * qty)
            if eff_unit >= drift_threshold and var_usd >= cfg.auto_drift_min_variance_usd:
                pct_over = ((eff_unit - ref_base) / ref_base) * Decimal("100")
                sev = (
                    PartsAuditException.Severity.HIGH
                    if (var_usd >= Decimal("50.00") or pct_over >= Decimal("25.00"))
                    else PartsAuditException.Severity.MEDIUM
                )
                ref_label = (
                    "approved price cap"
                    if (guide_item.approved_price_cap is not None and guide_item.approved_price_cap > ZERO)
                    else f"clean 365d baseline ({guide_item.buy_count_baseline} prior buys)"
                )
                findings.append(
                    {
                        "rule_code": PartsAuditException.RuleCode.AUTO_PRICE_DRIFT,
                        "severity": sev,
                        "expected_price": _q2(ref_base),
                        "actual_unit_price": _q2(eff_unit),
                        "estimated_variance_usd": var_usd,
                        "details_text": (
                            f"Billed ${_q2(eff_unit)}/ea vs {line['vendor_name']} {ref_label} "
                            f"${_q2(ref_base)} (+{_q2(pct_over)}%, qty {qty.normalize()})."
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
            fitment_reason = detect_description_fitment_mismatch(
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

    if is_generic_blocked and total >= Decimal("250.00"):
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


def reconcile_parts_audit_exceptions(*, lookback_days: int | None = None) -> dict[str, Any]:
    """
    Focused, reliable `(vendor_id, inventory_id)` Price Drift reconciliation:
      0. Defensively clears any lingering OPEN non-drift exceptions (all 7 non-drift rules retired).
      1. Refreshes `PartsSkuBaseline` (Recent `drift_window_days` vs. Prior 365-day baseline,
         applying anti-junk, entry typo, and `<= drift_max_multiplier` outlier guards).
      2. Evaluates ONLY `AUTO_PRICE_DRIFT` using the 4 strict gates:
           (a) `recent_median_price >= ref_price * (1 + auto_drift_pct / 100)`
           (b) `recent_median_price - ref_price >= auto_drift_min_unit_diff_usd` ($5.00)
           (c) `last_paid_price >= ref_price * (1 + auto_drift_pct / 100)` (still elevated)
           (d) total recent overpay across qualifying lines >= `auto_drift_min_variance_usd` ($15.00)
      3. Preserves locked statuses (`RESOLVED`, `IGNORED`, `CREDIT_REQUESTED`, `APPROVED_VARIANCE`).
      4. Auto-clears `OPEN` `AUTO_PRICE_DRIFT` rows whose latest price reverted back to baseline.
      5. Runs 1-to-1 Bekman's negative credit-memo auto-closer for `CREDIT_REQUESTED` rows.
    """
    cfg = PartsAuditSettings.get_solo()
    now = timezone.now()

    # Step 0: Defensively clear any pre-existing OPEN non-drift exceptions
    non_drift_cleared = (
        PartsAuditException.objects.filter(status=PartsAuditException.Status.OPEN)
        .exclude(rule_code=PartsAuditException.RuleCode.AUTO_PRICE_DRIFT)
        .update(
            status=PartsAuditException.Status.RESOLVED,
            resolved_at=now,
            resolution_note="Auto-cleared: non-drift audit rules retired",
            updated_at=now,
        )
    )

    # Step 1: Refresh (vendor_id, inventory_id) baselines & recent clean lines in <= 2 queries
    base_res = _refresh_parts_sku_baselines_internal(
        cfg=cfg,
        window_days_override=lookback_days,
    )
    if base_res.get("skipped"):
        return {
            "skipped": True,
            "reason": base_res.get("reason", "pos_parts_order_lines unavailable"),
        }

    baselines_by_key: dict[tuple[int, int], PartsSkuBaseline] = base_res["baselines_by_key"]
    clean_recent_by_key: dict[tuple[int, int], list[dict[str, Any]]] = base_res["clean_recent_by_key"]
    generic_blocked_inv_ids = set(
        PartsSkuMapping.objects.filter(is_generic_blocked=True).values_list(
            "inventory_id", flat=True
        )
    )

    drift_pct = Decimal(cfg.auto_drift_pct or Decimal("8.00"))
    min_unit_diff = Decimal(cfg.auto_drift_min_unit_diff_usd or Decimal("5.00"))
    min_variance_usd = Decimal(cfg.auto_drift_min_variance_usd or Decimal("15.00"))
    pct_factor = Decimal("1.00") + (drift_pct / Decimal("100"))

    # Step 2: Evaluate the 4 strict AUTO_PRICE_DRIFT gates per (vendor_id, inventory_id)
    desired_by_detail_id: dict[int, dict[str, Any]] = {}
    for (vid, inv_id), base in baselines_by_key.items():
        if base.is_hidden or inv_id in generic_blocked_inv_ids:
            continue
        has_cap = bool(base.approved_unit_price is not None and base.approved_unit_price > ZERO)
        if not has_cap and not base.is_stable:
            continue

        ref_price = base.approved_unit_price if has_cap else base.clean_median_price
        if ref_price is None or ref_price <= ZERO:
            continue
        if base.recent_median_price is None or base.last_paid_price is None:
            continue

        threshold_price = ref_price * pct_factor
        # Gate 1: Recent median >= ref * (1 + pct)
        if base.recent_median_price < threshold_price:
            continue
        # Gate 2: Per-unit dollar diff >= $5.00
        if (base.recent_median_price - ref_price) < min_unit_diff:
            continue
        # Gate 3: Still elevated on latest clean non-outlier buy
        if base.last_paid_price < threshold_price:
            continue

        recent_lines = clean_recent_by_key.get((vid, inv_id), [])
        qualifying_lines = [
            ln for ln in recent_lines if ln["unit_price"] >= threshold_price
        ]
        if not qualifying_lines:
            continue

        # Gate 4: Total overpay across qualifying recent lines >= $15.00
        total_overpay = _q2(
            sum(((ln["unit_price"] - ref_price) * ln["quantity"] for ln in qualifying_lines), ZERO)
        )
        if total_overpay < min_variance_usd:
            continue

        pct_over_median = _q2(((base.recent_median_price - ref_price) / ref_price) * Decimal("100"))
        ref_label = (
            "accepted price cap"
            if has_cap
            else f"prior 365d median ({base.buy_count} buys)"
        )

        for ln in qualifying_lines:
            line_var = _q2((ln["unit_price"] - ref_price) * ln["quantity"])
            line_pct = _q2(((ln["unit_price"] - ref_price) / ref_price) * Decimal("100"))
            sev = (
                PartsAuditException.Severity.HIGH
                if (total_overpay >= Decimal("75.00") or pct_over_median >= Decimal("20.00"))
                else PartsAuditException.Severity.MEDIUM
            )
            desired_by_detail_id[ln["order_detail_id"]] = {
                "order_detail_id": ln["order_detail_id"],
                "order_id": ln["order_id"],
                "effective_date": ln["effective_date"],
                "medallion_no": ln["medallion_no"],
                "vin": ln["vin"],
                "inventory_id": inv_id,
                "inventory_desc": ln["inventory_desc"][:255],
                "vendor_inv": ln["vendor_inv"][:80],
                "quantity": ln["quantity"],
                "total": ln["total"],
                "rule_code": PartsAuditException.RuleCode.AUTO_PRICE_DRIFT,
                "severity": sev,
                "vendor_id": vid,
                "vendor_name": ln["vendor_name"][:120],
                "platform_code": ln["effective_platform"][:16],
                "is_driver_charged": ln["is_driver_charged"],
                "estimated_variance_usd": line_var,
                "expected_price": _q2(ref_price),
                "actual_unit_price": _q2(ln["unit_price"]),
                "details_text": (
                    f"Billed ${_q2(ln['unit_price'])}/ea vs {ln['vendor_name']} {ref_label} "
                    f"${_q2(ref_price)} (+{line_pct}%, qty {ln['quantity'].normalize()})."
                ),
            }

    # Step 3: Upsert qualifying AUTO_PRICE_DRIFT rows & auto-clear reverted OPEN rows
    to_create: list[PartsAuditException] = []
    to_update: list[PartsAuditException] = []
    reverted_ids: list[int] = []

    existing_drift_rows = list(
        PartsAuditException.objects.filter(
            rule_code=PartsAuditException.RuleCode.AUTO_PRICE_DRIFT
        )
    )
    existing_by_detail: dict[int, PartsAuditException] = {
        exc.order_detail_id: exc for exc in existing_drift_rows
    }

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

    for detail_id, payload in desired_by_detail_id.items():
        existing = existing_by_detail.get(detail_id)
        if existing is None:
            to_create.append(PartsAuditException(**payload))
            continue
        if existing.status in LOCKED_EXCEPTION_STATUSES:
            continue
        changed = False
        for fld in update_fields:
            if getattr(existing, fld) != payload[fld]:
                setattr(existing, fld, payload[fld])
                changed = True
        if changed:
            to_update.append(existing)

    # Auto-clear OPEN AUTO_PRICE_DRIFT rows that reverted to baseline or no longer qualify
    for exc in existing_drift_rows:
        if exc.status == PartsAuditException.Status.OPEN and exc.order_detail_id not in desired_by_detail_id:
            reverted_ids.append(exc.pk)

    if to_create or to_update or reverted_ids:
        with transaction.atomic():
            if to_create:
                PartsAuditException.objects.bulk_create(to_create, ignore_conflicts=True, batch_size=500)
            if to_update:
                PartsAuditException.objects.bulk_update(to_update, update_fields, batch_size=500)
            if reverted_ids:
                PartsAuditException.objects.filter(pk__in=reverted_ids).update(
                    status=PartsAuditException.Status.RESOLVED,
                    resolved_at=now,
                    resolution_note="Auto-cleared: latest price reverted to baseline",
                    updated_at=now,
                )

    if (
        non_drift_cleared
        or base_res["created_count"]
        or base_res["updated_count"]
        or to_create
        or to_update
        or reverted_ids
    ):
        invalidate_parts_audit_cache()

    # Step 4: Auto-close CREDIT_REQUESTED exceptions matched 1-to-1 by negative credit memos
    cm_res = auto_close_credit_memo_exceptions()

    return {
        "skipped": False,
        "lines_scanned": base_res["lines_scanned"],
        "baselines_refreshed": base_res["baselines_total"],
        "guide_items_refreshed": base_res["baselines_total"],
        "created_count": len(to_create),
        "updated_count": len(to_update),
        "cleared_count": non_drift_cleared + len(reverted_ids),
        "credit_memos_closed": cm_res.get("auto_closed_count", 0),
    }


# ============================================================================
# 4. Automated Parts & Price -> Bekman's SKU Auto-Suggester
# ============================================================================


def _extract_directions(text: str) -> tuple[set[str], set[str], set[str]]:
    raw_tokens = re.findall(r"[A-Z0-9]+", (text or "").upper())
    sides: set[str] = set()
    ends: set[str] = set()
    verts: set[str] = set()
    for t in raw_tokens:
        if t in _SIDE_LEFT:
            sides.add("LH")
        elif t in _SIDE_RIGHT:
            sides.add("RH")
        if t in _END_FRONT:
            ends.add("FRT")
        elif t in _END_REAR:
            ends.add("RR")
        if t in _VERT_UPPER:
            verts.add("UPR")
        elif t in _VERT_LOWER:
            verts.add("LWR")
    return sides, ends, verts


def _has_directional_conflict(sku_text: str, cat_text: str) -> bool:
    """Hard veto if Bekman's SKU and candidate Catalog Item specify opposing positions."""
    s1, e1, v1 = _extract_directions(sku_text)
    s2, e2, v2 = _extract_directions(cat_text)
    if s1 and s2 and s1.isdisjoint(s2):
        return True
    if e1 and e2 and e1.isdisjoint(e2):
        return True
    if v1 and v2 and v1.isdisjoint(v2):
        return True
    return False


def _normalize_match_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"\(#\d+\)", " ", (text or "").upper())
    raw_tokens = re.findall(r"[A-Z0-9]+", cleaned)
    result: set[str] = set()
    for t in raw_tokens:
        if len(t) <= 1 and t not in ("L", "R", "F"):
            continue
        if _YEAR_TOKEN_RE.match(t):
            continue
        if _PART_NO_TOKEN_RE.match(t):
            continue
        if t in _SUGGEST_STOPWORDS:
            continue
        canon = _TOKEN_SYNONYMS.get(t, t)
        if canon in _SUGGEST_STOPWORDS:
            continue
        result.add(canon)
    return result


def score_sku_to_catalog_match(
    *,
    sku_desc: str,
    sku_platform: str,
    sku_median_price: Decimal | None,
    cat_item: PartsCatalogItem,
    cat_quotes: list[PartsVendorQuote],
) -> tuple[Decimal, str, str]:
    """
    Deterministic confidence scorer (0.000..1.000) returning `(score, suggested_grade, reason)`.
    Enforces hard directional veto (LH/RH, FRT/RR, UPR/LWR) and platform alignment.
    """
    if _has_directional_conflict(sku_desc, cat_item.canonical_name):
        return Decimal("0.000"), PartsSkuMapping.ExpectedGrade.UNKNOWN, "directional_conflict"

    # Platform alignment
    cat_plat = cat_item.platform_code
    plat_bonus = Decimal("0.000")
    if cat_plat == PartsCatalogItem.PlatformCode.UNIVERSAL:
        plat_bonus = Decimal("0.080")
    elif sku_platform == cat_plat:
        plat_bonus = Decimal("0.150")
    else:
        # Allow description-explicit platform match if SKU billed primarily to STOCK/OTHER
        desc_upper = (sku_desc or "").upper()
        explicit_hit = False
        for pcode, pat in _MODEL_TOKEN_PATTERNS:
            if pcode == cat_plat and pat.search(desc_upper):
                explicit_hit = True
                break
        if explicit_hit and sku_platform in ("STOCK", "OTHER"):
            plat_bonus = Decimal("0.120")
        else:
            return Decimal("0.000"), PartsSkuMapping.ExpectedGrade.UNKNOWN, "platform_mismatch"

    sku_tokens = _normalize_match_tokens(sku_desc)
    cat_tokens = _normalize_match_tokens(cat_item.canonical_name)
    if not sku_tokens or not cat_tokens:
        return Decimal("0.000"), PartsSkuMapping.ExpectedGrade.UNKNOWN, "no_tokens"

    overlap = sku_tokens & cat_tokens
    if not overlap:
        return Decimal("0.000"), PartsSkuMapping.ExpectedGrade.UNKNOWN, "no_overlap"

    recall_cat = Decimal(len(overlap)) / Decimal(len(cat_tokens))
    precision_sku = Decimal(len(overlap)) / Decimal(len(sku_tokens))
    dice = (Decimal("2") * Decimal(len(overlap))) / Decimal(len(sku_tokens) + len(cat_tokens))
    token_score = (Decimal("0.45") * dice) + (Decimal("0.25") * recall_cat) + (Decimal("0.10") * precision_sku)

    # Price proximity & grade inference
    price_adj = Decimal("0.000")
    suggested_grade = PartsSkuMapping.ExpectedGrade.UNKNOWN
    price_note = "no quote range"
    if sku_median_price is not None and sku_median_price > ZERO and cat_quotes:
        prices = [q.quoted_price for q in cat_quotes if q.quoted_price > ZERO]
        if prices:
            min_p = min(prices)
            max_p = max(prices)
            if (min_p * Decimal("0.50")) <= sku_median_price <= (max_p * Decimal("2.00")):
                price_adj = Decimal("0.150")
                price_note = f"price ${sku_median_price} in ${min_p}–${max_p}"
            else:
                price_adj = Decimal("-0.300")
                price_note = f"price ${sku_median_price} outside ${min_p}–${max_p}"

            oe_prices = [q.quoted_price for q in cat_quotes if q.part_grade == PartsVendorQuote.PartGrade.OE]
            af_prices = [q.quoted_price for q in cat_quotes if q.part_grade == PartsVendorQuote.PartGrade.AF]
            if oe_prices and af_prices:
                oe_avg = sum(oe_prices, ZERO) / Decimal(len(oe_prices))
                af_avg = sum(af_prices, ZERO) / Decimal(len(af_prices))
                if abs(sku_median_price - oe_avg) < abs(sku_median_price - af_avg):
                    suggested_grade = PartsSkuMapping.ExpectedGrade.OE
                else:
                    suggested_grade = PartsSkuMapping.ExpectedGrade.AF
            elif oe_prices:
                suggested_grade = PartsSkuMapping.ExpectedGrade.OE
            elif af_prices:
                suggested_grade = PartsSkuMapping.ExpectedGrade.AF

    total = max(Decimal("0.000"), min(Decimal("1.000"), token_score + plat_bonus + price_adj)).quantize(
        Decimal("0.001")
    )
    reason = f"Tokens: {', '.join(sorted(overlap))} · {cat_plat} · {price_note}"
    return total, suggested_grade, reason[:255]


def refresh_parts_sku_suggestions(
    *,
    min_spend_12m: Decimal = Decimal("500.00"),
    min_confidence: Decimal = Decimal("0.600"),
) -> dict[str, Any]:
    """
    Refresh `PartsSkuSuggestion` in bulk for unmapped external SKUs with trailing 12m
    spend >= $500. Preserves `DISMISSED` and `APPROVED` rows; deletes stale `PENDING`
    suggestions once a SKU has been mapped.
    """
    catalog_items = list(PartsCatalogItem.objects.filter(is_active=True))
    if not catalog_items:
        return {"skipped": False, "suggestions_pending": 0, "created_count": 0, "updated_count": 0}

    quotes_by_item: dict[int, list[PartsVendorQuote]] = {}
    for q in PartsVendorQuote.objects.filter(is_current=True):
        quotes_by_item.setdefault(q.catalog_item_id, []).append(q)

    cutoff_365 = eastern_today() - timedelta(days=365)
    sql = """
        SELECT
            p.inventory_id,
            MAX(p.inventory_desc) AS inventory_desc,
            SUM(p.total) AS spend_12m,
            PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY p.effective_unit_price)
                FILTER (WHERE p.effective_unit_price IS NOT NULL) AS median_unit_price,
            COALESCE(
                MODE() WITHIN GROUP (ORDER BY p.platform_code) FILTER (WHERE p.platform_code <> 'STOCK'),
                'OTHER'
            ) AS primary_platform
        FROM pos_mirror.pos_parts_order_lines p
        LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = p.inventory_id
        WHERE p.is_internal_qml = FALSE
          AND p.total > 0
          AND p.effective_date >= %s
          AND m.id IS NULL
        GROUP BY p.inventory_id
        HAVING SUM(p.total) >= %s
        ORDER BY SUM(p.total) DESC;
    """
    try:
        with connection.cursor() as cur:
            cur.execute(sql, [cutoff_365, min_spend_12m])
            unmapped_rows = cur.fetchall()
    except DatabaseError as exc:
        return {"skipped": True, "reason": str(exc)[:200]}

    existing_by_inv: dict[int, PartsSkuSuggestion] = {
        s.inventory_id: s for s in PartsSkuSuggestion.objects.all()
    }
    mapped_inv_ids = set(PartsSkuMapping.objects.values_list("inventory_id", flat=True))

    stale_pending_ids = [
        s.pk
        for s in existing_by_inv.values()
        if s.status == PartsSkuSuggestion.Status.PENDING and s.inventory_id in mapped_inv_ids
    ]

    to_create: list[PartsSkuSuggestion] = []
    to_update: list[PartsSkuSuggestion] = []
    update_fields = [
        "inventory_desc",
        "spend_12m",
        "median_unit_price",
        "primary_platform",
        "suggested_catalog_item",
        "suggested_grade",
        "confidence_score",
        "match_reason",
    ]

    for row in unmapped_rows:
        inv_id = int(row[0])
        desc = (row[1] or "").strip()
        spend = _q2(Decimal(str(row[2] or 0)))
        med_price = _q2(Decimal(str(row[3]))) if row[3] is not None else None
        plat = (row[4] or "OTHER").strip()

        if not desc or _NON_PART_ACTUALS_RE.search(desc):
            continue

        existing = existing_by_inv.get(inv_id)
        if existing is not None and existing.status in (
            PartsSkuSuggestion.Status.DISMISSED,
            PartsSkuSuggestion.Status.APPROVED,
        ):
            continue

        best_score = Decimal("0.000")
        best_item: PartsCatalogItem | None = None
        best_grade = PartsSkuMapping.ExpectedGrade.UNKNOWN
        best_reason = ""

        for cat in catalog_items:
            score, grade, reason = score_sku_to_catalog_match(
                sku_desc=desc,
                sku_platform=plat,
                sku_median_price=med_price,
                cat_item=cat,
                cat_quotes=quotes_by_item.get(cat.pk, []),
            )
            if score > best_score:
                best_score = score
                best_item = cat
                best_grade = grade
                best_reason = reason

        if best_item is None or best_score < min_confidence:
            continue

        if existing is None:
            to_create.append(
                PartsSkuSuggestion(
                    inventory_id=inv_id,
                    inventory_desc=desc[:255],
                    spend_12m=spend,
                    median_unit_price=med_price,
                    primary_platform=plat[:16],
                    suggested_catalog_item=best_item,
                    suggested_grade=best_grade,
                    confidence_score=best_score,
                    match_reason=best_reason,
                    status=PartsSkuSuggestion.Status.PENDING,
                )
            )
        else:
            changed = (
                existing.suggested_catalog_item_id != best_item.pk
                or existing.confidence_score != best_score
                or existing.spend_12m != spend
                or existing.median_unit_price != med_price
            )
            if changed:
                existing.inventory_desc = desc[:255]
                existing.spend_12m = spend
                existing.median_unit_price = med_price
                existing.primary_platform = plat[:16]
                existing.suggested_catalog_item = best_item
                existing.suggested_grade = best_grade
                existing.confidence_score = best_score
                existing.match_reason = best_reason
                to_update.append(existing)

    if stale_pending_ids or to_create or to_update:
        with transaction.atomic():
            if stale_pending_ids:
                PartsSkuSuggestion.objects.filter(pk__in=stale_pending_ids).delete()
            if to_create:
                PartsSkuSuggestion.objects.bulk_create(to_create, ignore_conflicts=True)
            if to_update:
                PartsSkuSuggestion.objects.bulk_update(to_update, update_fields)
        invalidate_parts_audit_cache()

    return {
        "skipped": False,
        "created_count": len(to_create),
        "updated_count": len(to_update),
        "cleaned_count": len(stale_pending_ids),
    }


# ============================================================================
# 5. Cached UI Query Builders (<= 9 Total Queries Cold-Cache Per Tab)
# ============================================================================


def get_parts_audit_subnav_counts() -> dict[str, int]:
    """1-query cached subnav badge counts in CACHE_NS_PARTS_AUDIT."""

    def _build() -> dict[str, int]:
        try:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        (
                            SELECT COUNT(DISTINCT (vendor_id, inventory_id))
                            FROM parts_audit_partsauditexception
                            WHERE status = 'OPEN' AND rule_code = 'AUTO_PRICE_DRIFT'
                        ) AS open_drift_groups,
                        (
                            SELECT COUNT(*)
                            FROM parts_audit_partsskubaseline
                            WHERE is_hidden = FALSE
                        ) AS price_lookup_cnt
                    """
                )
                row = cur.fetchone()
                return {
                    "open_drift_groups": int(row[0] or 0),
                    "open_exceptions": int(row[0] or 0),
                    "price_lookup_count": int(row[1] or 0),
                }
        except DatabaseError:
            return {
                "open_drift_groups": 0,
                "open_exceptions": 0,
                "price_lookup_count": 0,
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, "subnav_counts_v4", _build, timeout=300)


def get_parts_audit_drift_bundle(cost_bearer: str = "all") -> dict[str, Any]:
    """1-query cached bundle returning subnav counts AND the 3 Price Drift KPIs."""
    norm_bearer = cost_bearer if cost_bearer in ("all", "shop", "driver") else "all"

    def _build() -> dict[str, Any]:
        exc_where = "status = 'OPEN' AND rule_code = 'AUTO_PRICE_DRIFT'"
        if norm_bearer == "shop":
            exc_where += " AND is_driver_charged = FALSE"
        elif norm_bearer == "driver":
            exc_where += " AND is_driver_charged = TRUE"

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        (
                            SELECT COUNT(DISTINCT (vendor_id, inventory_id))
                            FROM parts_audit_partsauditexception
                            WHERE status = 'OPEN' AND rule_code = 'AUTO_PRICE_DRIFT'
                        ) AS nav_drift_groups,
                        (
                            SELECT COUNT(*)
                            FROM parts_audit_partsskubaseline
                            WHERE is_hidden = FALSE
                        ) AS nav_lookup_cnt,
                        (
                            SELECT COUNT(DISTINCT (vendor_id, inventory_id))
                            FROM parts_audit_partsauditexception
                            WHERE {exc_where}
                        ) AS kpi_active_hikes,
                        (
                            SELECT COALESCE(SUM(COALESCE(estimated_variance_usd, 0)), 0)
                            FROM parts_audit_partsauditexception
                            WHERE {exc_where}
                        ) AS kpi_total_overpay,
                        (
                            SELECT COUNT(DISTINCT vendor_id)
                            FROM parts_audit_partsauditexception
                            WHERE {exc_where}
                        ) AS kpi_vendors_with_hikes
                    """
                )
                row = cur.fetchone()
            return {
                "subnav": {
                    "open_drift_groups": int(row[0] or 0),
                    "open_exceptions": int(row[0] or 0),
                    "price_lookup_count": int(row[1] or 0),
                },
                "kpis": {
                    "active_hikes": int(row[2] or 0),
                    "total_overpay_usd": _q2(Decimal(str(row[3] or 0))),
                    "vendors_with_hikes": int(row[4] or 0),
                },
            }
        except DatabaseError:
            return {
                "subnav": get_parts_audit_subnav_counts(),
                "kpis": {
                    "active_hikes": 0,
                    "total_overpay_usd": ZERO,
                    "vendors_with_hikes": 0,
                },
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, f"drift_bundle_v4:{norm_bearer}", _build, timeout=300)


def _format_platform_year_badge(
    observed_platforms: str,
    primary_platform: str,
    y_min: int | None,
    y_max: int | None,
) -> tuple[str, str]:
    """Return concise `(platforms_label, year_label)` for Price Lookup / Price Drift pills."""
    tokens = [t.strip() for t in (observed_platforms or "").split(",") if t.strip()]
    if not tokens and primary_platform:
        tokens = [primary_platform]
    short_names = {
        "TRANSIT": "Transit",
        "NV200": "NV200",
        "RAV4": "RAV4",
        "ESCAPE": "Escape",
        "SIENNA": "Sienna",
        "PRIUS_V": "Prius V",
        "STOCK": "Stock",
        "OTHER": "Other",
        "UNIVERSAL": "Universal",
    }
    labels = [short_names.get(t, t) for t in tokens[:3]]
    if len(tokens) > 3:
        labels.append(f"+{len(tokens) - 3}")
    plat_lbl = " · ".join(labels) if labels else "Other"

    if y_min and y_max:
        yr_lbl = str(y_min) if y_min == y_max else f"{y_min}–{y_max}"
    elif y_min:
        yr_lbl = f"{y_min}+"
    elif y_max:
        yr_lbl = f"≤{y_max}"
    else:
        yr_lbl = ""
    return plat_lbl, yr_lbl


def query_price_lookup(
    *,
    resolved_vehicle: dict[str, Any] | None = None,
    platform_filter: str = "",
    keyword: str = "",
    repeat_only: bool = True,
    show_hidden: bool = False,
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """
    1-query paginated Postgres CTE over `PartsSkuBaseline` (1 row per `(vendor_id, inventory_id)`):
      - Uses exact token match `ANY(string_to_array(observed_platforms, ','))` so multi-platform
        SKUs never duplicate rows or collide on substrings.
      - Includes NULL `observed_year_min`/`observed_year_max` when filtering by Medallion/VIN year.
      - When `approved_unit_price` is set (`Accept` / `Set Price Cap`), compares `Current Price`
        against `approved_unit_price` so accepted prices display cleanly as `Steady`.
    """
    safe_page = max(1, int(page or 1))
    safe_per_page = max(1, int(per_page or 50))
    offset = (safe_page - 1) * safe_per_page

    active_platform = (
        resolved_vehicle["platform_code"]
        if resolved_vehicle is not None
        else (platform_filter if platform_filter in PLATFORM_LABELS else "")
    )
    active_year = resolved_vehicle["make_year"] if resolved_vehicle is not None else None
    clean_kw = (keyword or "").strip()

    where_clauses = ["1=1"]
    params: list[Any] = []

    if not show_hidden:
        where_clauses.append("b.is_hidden = FALSE")

    if active_platform:
        where_clauses.append(
            "(%s = ANY(string_to_array(b.observed_platforms, ',')) OR b.primary_platform = %s)"
        )
        params.extend([active_platform, active_platform])

    if active_year is not None:
        where_clauses.append("(b.observed_year_min IS NULL OR b.observed_year_min <= %s)")
        where_clauses.append("(b.observed_year_max IS NULL OR b.observed_year_max >= %s)")
        params.extend([int(active_year), int(active_year)])

    if repeat_only:
        where_clauses.append("GREATEST(b.buy_count_12m, b.buy_count) >= 2")

    if clean_kw:
        like_pat = f"%{clean_kw.replace('%', '\\%').replace('_', '\\_')}%"
        if clean_kw.isdigit():
            where_clauses.append(
                "(b.inventory_id = %s OR b.inventory_desc ILIKE %s ESCAPE '\\' OR b.vendor_name ILIKE %s ESCAPE '\\')"
            )
            params.extend([int(clean_kw), like_pat, like_pat])
        else:
            where_clauses.append(
                "(b.inventory_desc ILIKE %s ESCAPE '\\' OR b.vendor_name ILIKE %s ESCAPE '\\')"
            )
            params.extend([like_pat, like_pat])

    where_sql = " AND ".join(where_clauses)
    sql = f"""
        WITH cfg AS (
            SELECT
                COALESCE((SELECT auto_drift_pct FROM parts_audit_partsauditsettings WHERE id = 1 LIMIT 1), 8.00) AS drift_pct,
                COALESCE((SELECT auto_drift_min_unit_diff_usd FROM parts_audit_partsauditsettings WHERE id = 1 LIMIT 1), 5.00) AS min_unit_diff
        )
        SELECT
            b.id,
            b.vendor_id,
            b.vendor_name,
            b.inventory_id,
            b.inventory_desc,
            b.primary_platform,
            b.observed_platforms,
            b.observed_year_min,
            b.observed_year_max,
            b.clean_median_price,
            b.iqr_ratio,
            b.is_stable,
            b.buy_count,
            b.buy_count_12m,
            b.spend_12m,
            b.recent_median_price,
            b.last_paid_price,
            b.last_order_date,
            b.approved_unit_price,
            b.approved_as_of,
            b.is_hidden,
            cfg.drift_pct,
            cfg.min_unit_diff,
            COUNT(*) OVER () AS total_rows
        FROM parts_audit_partsskubaseline b
        CROSS JOIN cfg
        WHERE {where_sql}
        ORDER BY b.spend_12m DESC, b.buy_count_12m DESC, b.vendor_name ASC, b.id ASC
        LIMIT %s OFFSET %s;
    """
    with connection.cursor() as cur:
        cur.execute(sql, params + [safe_per_page, offset])
        raw_rows = cur.fetchall()

    total_count = int(raw_rows[0][23]) if raw_rows else 0
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)

    items: list[dict[str, Any]] = []
    for r in raw_rows:
        vid = int(r[1])
        vname = r[2] or KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")
        inv_id = int(r[3])
        clean_med = _q2(Decimal(str(r[9])))
        iqr_ratio = Decimal(str(r[10])) if r[10] is not None else None
        prior_buys = int(r[12] or 0)
        buys_12m = int(r[13] or 0)
        last_paid = _q2(Decimal(str(r[16]))) if r[16] is not None else clean_med
        approved_cap = _q2(Decimal(str(r[18]))) if r[18] is not None else None
        drift_pct = Decimal(str(r[21] or "8.00"))
        min_unit_diff = Decimal(str(r[22] or "5.00"))

        has_cap = approved_cap is not None and approved_cap > ZERO
        ref_price = approved_cap if has_cap else clean_med
        current_price = last_paid

        movement_state = "steady"
        movement_pct = ZERO
        if has_cap:
            diff = current_price - ref_price
            movement_pct = _q2((diff / ref_price) * Decimal("100"))
            if movement_pct >= drift_pct and diff >= min_unit_diff:
                movement_state = "up"
            elif movement_pct <= -drift_pct:
                movement_state = "down"
            else:
                movement_state = "steady"
        elif iqr_ratio is not None and iqr_ratio >= Decimal("0.2000"):
            movement_state = "varies"
        elif prior_buys >= 3 and ref_price > ZERO:
            diff = current_price - ref_price
            movement_pct = _q2((diff / ref_price) * Decimal("100"))
            if movement_pct >= drift_pct and diff >= min_unit_diff:
                movement_state = "up"
            elif movement_pct <= -drift_pct:
                movement_state = "down"
            else:
                movement_state = "steady"

        plat_lbl, yr_lbl = _format_platform_year_badge(r[6] or "", r[5] or "", r[7], r[8])

        items.append(
            {
                "id": int(r[0]),
                "vendor_id": vid,
                "vendor_name": vname,
                "inventory_id": inv_id,
                "inventory_desc": r[4] or f"SKU #{inv_id}",
                "platform_badge": plat_lbl,
                "year_badge": yr_lbl,
                "ref_price": ref_price,
                "clean_median_price": clean_med,
                "current_price": current_price,
                "last_order_date": r[17],
                "approved_unit_price": approved_cap,
                "approved_as_of": r[19],
                "has_cap": has_cap,
                "is_hidden": bool(r[20]),
                "buy_count_12m": buys_12m,
                "spend_12m": _q2(Decimal(str(r[14] or 0))),
                "movement_state": movement_state,
                "movement_pct": movement_pct,
                "history_url": reverse("parts_audit:sku_history", args=[vid, inv_id]),
            }
        )

    fitment_warning = None
    if resolved_vehicle is not None and clean_kw:
        fitment_warning = detect_description_fitment_mismatch(
            clean_kw,
            resolved_vehicle["platform_code"],
            resolved_vehicle["make_year"],
        )

    return {
        "rows": items,
        "total_count": total_count,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "fitment_warning": fitment_warning,
    }


def query_price_drift_groups(
    *,
    cost_bearer: str = "all",
    status_filter: str = "OPEN",
    q: str = "",
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """
    1-query paginated Postgres builder for the streamlined `Price Drift` tab & Monday Digest.
    Strictly queries `AUTO_PRICE_DRIFT` grouped by `(vendor_id, inventory_id)` joined to
    `PartsSkuBaseline` (no eager child-line query — price history expands lazily via HTMX).
    """
    safe_page = max(1, int(page or 1))
    safe_per_page = max(1, int(per_page or 50))
    offset = (safe_page - 1) * safe_per_page

    where_clauses = ["e.rule_code = 'AUTO_PRICE_DRIFT'"]
    params: list[Any] = []

    if cost_bearer == "shop":
        where_clauses.append("e.is_driver_charged = FALSE")
    elif cost_bearer == "driver":
        where_clauses.append("e.is_driver_charged = TRUE")

    if status_filter and status_filter != "ALL":
        where_clauses.append("e.status = %s")
        params.append(status_filter)

    clean_q = (q or "").strip()
    if clean_q:
        like_pat = f"%{clean_q.replace('%', '\\%').replace('_', '\\_')}%"
        if clean_q.isdigit():
            where_clauses.append(
                "(e.inventory_id = %s OR e.vendor_name ILIKE %s ESCAPE '\\' OR e.inventory_desc ILIKE %s ESCAPE '\\')"
            )
            params.extend([int(clean_q), like_pat, like_pat])
        else:
            where_clauses.append(
                "(e.vendor_name ILIKE %s ESCAPE '\\' OR e.inventory_desc ILIKE %s ESCAPE '\\' OR e.vendor_inv ILIKE %s ESCAPE '\\')"
            )
            params.extend([like_pat, like_pat, like_pat])

    where_sql = " AND ".join(where_clauses)
    sql = f"""
        WITH grouped AS (
            SELECT
                e.vendor_id,
                MAX(e.vendor_name) AS vendor_name,
                e.inventory_id,
                MAX(e.inventory_desc) AS inventory_desc,
                COUNT(*) AS buy_count,
                COALESCE(SUM(e.quantity), 0) AS total_qty,
                COALESCE(SUM(COALESCE(e.estimated_variance_usd, 0)), 0) AS total_overpay_usd,
                MIN(e.expected_price) AS expected_price,
                MAX(e.actual_unit_price) AS max_actual_price,
                MAX(e.effective_date) AS latest_date,
                BOOL_OR(e.is_driver_charged = FALSE) AS has_shop,
                BOOL_OR(e.is_driver_charged = TRUE) AS has_driver
            FROM parts_audit_partsauditexception e
            WHERE {where_sql}
            GROUP BY e.vendor_id, e.inventory_id
        )
        SELECT
            g.vendor_id,
            g.vendor_name,
            g.inventory_id,
            g.inventory_desc,
            g.buy_count,
            g.total_qty,
            g.total_overpay_usd,
            g.expected_price,
            g.max_actual_price,
            g.latest_date,
            g.has_shop,
            g.has_driver,
            b.recent_median_price,
            b.last_paid_price,
            b.observed_platforms,
            b.primary_platform,
            b.observed_year_min,
            b.observed_year_max,
            COUNT(*) OVER () AS total_groups
        FROM grouped g
        LEFT JOIN parts_audit_partsskubaseline b
          ON b.vendor_id = g.vendor_id AND b.inventory_id = g.inventory_id
        ORDER BY g.total_overpay_usd DESC, g.buy_count DESC, g.latest_date DESC NULLS LAST
        LIMIT %s OFFSET %s;
    """
    with connection.cursor() as cur:
        cur.execute(sql, params + [safe_per_page, offset])
        rows = cur.fetchall()

    total_count = int(rows[0][18]) if rows else 0
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)

    groups: list[dict[str, Any]] = []
    for r in rows:
        vid = int(r[0])
        vname = r[1] or KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")
        inv_id = int(r[2])
        desc = r[3] or f"SKU #{inv_id}"
        buy_cnt = int(r[4] or 0)
        tot_qty = _q2(Decimal(str(r[5] or 0)))
        tot_overpay = _q2(Decimal(str(r[6] or 0)))
        prior_price = _q2(Decimal(str(r[7]))) if r[7] is not None else ZERO
        max_actual = _q2(Decimal(str(r[8]))) if r[8] is not None else ZERO
        recent_med = _q2(Decimal(str(r[12]))) if r[12] is not None else max_actual
        last_paid = _q2(Decimal(str(r[13]))) if r[13] is not None else max_actual
        display_new_price = recent_med if recent_med > ZERO else max_actual

        pct_hike = ZERO
        if prior_price > ZERO and display_new_price > ZERO:
            pct_hike = _q2(((display_new_price - prior_price) / prior_price) * Decimal("100"))

        has_shop = bool(r[10])
        has_driver = bool(r[11])
        if has_shop and has_driver:
            bearer_label = "Mixed"
        elif has_driver:
            bearer_label = "Driver"
        else:
            bearer_label = "Shop"

        plat_lbl, yr_lbl = _format_platform_year_badge(r[14] or "", r[15] or "", r[16], r[17])
        buy_word = "buy" if buy_cnt == 1 else "buys"

        groups.append(
            {
                "group_key": f"{vid}:AUTO_PRICE_DRIFT:{inv_id}",
                "vendor_id": vid,
                "vendor_name": vname,
                "rule_code": PartsAuditException.RuleCode.AUTO_PRICE_DRIFT,
                "inventory_id": inv_id,
                "inventory_desc": desc,
                "platform_badge": plat_lbl,
                "year_badge": yr_lbl,
                "buy_count": buy_cnt,
                "buy_word": buy_word,
                "total_qty": tot_qty,
                "total_overpay_usd": tot_overpay,
                "prior_price": prior_price,
                "recent_price": display_new_price,
                "last_paid_price": last_paid,
                "max_actual_price": max_actual,
                "pct_hike": pct_hike,
                "latest_date": r[9],
                "bearer_label": bearer_label,
                "history_url": reverse("parts_audit:sku_history", args=[vid, inv_id]),
            }
        )

    return {
        "groups": groups,
        "total_count": total_count,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


def query_sku_price_movement_timeline(vendor_id: int, inventory_id: int) -> dict[str, Any]:
    """
    1-query cached Postgres CTE returning the collapsed Price Movement Timeline over trailing 18 months
    for `(vendor_id, inventory_id)`:
      - Applies exact same anti-junk, entry-typo, and `<= drift_max_multiplier` outlier filters.
      - Uses `LAG(ROUND(effective_unit_price, 2))` to collapse consecutive identical-price buys
        into distinct price steps (most recent 8 tiers, newest first).
    """

    def _build() -> dict[str, Any]:
        cutoff_18m = eastern_today() - timedelta(days=548)
        sql = """
            WITH cfg AS (
                SELECT COALESCE(
                    (SELECT drift_max_multiplier FROM parts_audit_partsauditsettings WHERE id = 1 LIMIT 1),
                    2.20
                ) AS max_mult
            ),
            base AS (
                SELECT clean_median_price, buy_count, vendor_name, inventory_desc
                FROM parts_audit_partsskubaseline
                WHERE vendor_id = %s AND inventory_id = %s
                LIMIT 1
            ),
            clean_lines AS (
                SELECT
                    p.order_detail_id,
                    p.order_id,
                    p.effective_date,
                    p.vendor_inv,
                    ROUND(p.effective_unit_price, 2) AS unit_price,
                    p.quantity
                FROM pos_mirror.pos_parts_order_lines p
                CROSS JOIN cfg
                LEFT JOIN base b ON TRUE
                WHERE p.vendor_id = %s
                  AND p.inventory_id = %s
                  AND p.is_internal_qml = FALSE
                  AND p.total > 0
                  AND p.effective_unit_price IS NOT NULL
                  AND p.effective_unit_price > 0
                  AND p.quantity > 0
                  AND p.quantity <= 50
                  AND p.effective_date >= %s
                  AND NOT (
                      p.raw_price IS NOT NULL
                      AND p.raw_price > 0
                      AND ABS(p.raw_price * p.quantity - p.effective_subtotal) > 0.05
                  )
                  AND (
                      b.clean_median_price IS NULL
                      OR b.buy_count = 0
                      OR b.clean_median_price <= 0
                      OR p.effective_unit_price <= (b.clean_median_price * cfg.max_mult)
                  )
            ),
            stepped AS (
                SELECT
                    cl.*,
                    LAG(cl.unit_price) OVER (ORDER BY cl.effective_date ASC, cl.order_detail_id ASC) AS prev_price
                FROM clean_lines cl
            ),
            grouped AS (
                SELECT
                    s.*,
                    SUM(CASE WHEN s.prev_price IS DISTINCT FROM s.unit_price THEN 1 ELSE 0 END)
                        OVER (ORDER BY s.effective_date ASC, s.order_detail_id ASC) AS tier_grp
                FROM stepped s
            ),
            tiers AS (
                SELECT
                    tier_grp,
                    MIN(effective_date) AS start_date,
                    MAX(effective_date) AS end_date,
                    MAX(unit_price) AS unit_price,
                    COUNT(*) AS buy_count,
                    COALESCE(SUM(quantity), 0) AS total_qty,
                    (ARRAY_AGG(vendor_inv ORDER BY effective_date DESC, order_detail_id DESC))[1] AS latest_vendor_inv,
                    (ARRAY_AGG(order_id ORDER BY effective_date DESC, order_detail_id DESC))[1] AS latest_order_id
                FROM grouped
                GROUP BY tier_grp
            ),
            with_prev AS (
                SELECT
                    t.*,
                    LAG(t.unit_price) OVER (ORDER BY t.tier_grp ASC) AS prev_tier_price
                FROM tiers t
            )
            SELECT
                start_date,
                end_date,
                unit_price,
                prev_tier_price,
                buy_count,
                total_qty,
                latest_vendor_inv,
                latest_order_id
            FROM with_prev
            ORDER BY tier_grp DESC
            LIMIT 8;
        """
        try:
            with connection.cursor() as cur:
                cur.execute(sql, [vendor_id, inventory_id, vendor_id, inventory_id, cutoff_18m])
                raw_rows = cur.fetchall()
        except DatabaseError:
            return {"steps": [], "mirror_available": False}

        steps: list[dict[str, Any]] = []
        for r in raw_rows:
            s_date: date | None = r[0]
            e_date: date | None = r[1]
            unit_p = _q2(Decimal(str(r[2])))
            prev_p = _q2(Decimal(str(r[3]))) if r[3] is not None else None
            buy_cnt = int(r[4] or 0)
            tot_qty = _q2(Decimal(str(r[5] or 0)))
            latest_inv = (r[6] or "").strip()
            latest_oid = int(r[7] or 0)

            if s_date and e_date:
                if s_date == e_date:
                    period_lbl = s_date.strftime("%b %d, %Y")
                elif s_date.year == e_date.year:
                    period_lbl = f"{s_date.strftime('%b %d')} – {e_date.strftime('%b %d, %Y')}"
                else:
                    period_lbl = f"{s_date.strftime('%b %d, %Y')} – {e_date.strftime('%b %d, %Y')}"
            else:
                period_lbl = "—"

            change_usd: Decimal | None = None
            change_pct: Decimal | None = None
            direction = "initial"
            if prev_p is not None and prev_p > ZERO:
                change_usd = (unit_p - prev_p).quantize(TWO_PLACES)
                change_pct = _q2((change_usd / prev_p) * Decimal("100"))
                if change_usd > ZERO:
                    direction = "up"
                elif change_usd < ZERO:
                    direction = "down"
                else:
                    direction = "flat"

            steps.append(
                {
                    "start_date": s_date,
                    "end_date": e_date,
                    "period_label": period_lbl,
                    "unit_price": unit_p,
                    "prev_price": prev_p,
                    "change_usd": change_usd,
                    "change_pct": change_pct,
                    "direction": direction,
                    "buy_count": buy_cnt,
                    "total_qty": tot_qty,
                    "latest_inv_label": latest_inv or (f"Order #{latest_oid}" if latest_oid else "—"),
                }
            )

        return {"steps": steps, "mirror_available": True}

    return cached_call(
        CACHE_NS_PARTS_AUDIT,
        f"sku_timeline:{int(vendor_id)}:{int(inventory_id)}",
        _build,
        timeout=300,
    )


def get_parts_audit_tab1_bundle(cost_bearer: str = "all") -> dict[str, Any]:
    """Backwards-compatible alias delegating to `get_parts_audit_drift_bundle()`."""
    return get_parts_audit_drift_bundle(cost_bearer=cost_bearer)


def query_auto_order_guide(
    *,
    resolved_vehicle: dict[str, Any] | None = None,
    platform_filter: str = "",
    keyword: str = "",
    repeat_only: bool = True,
    hide_polluted: bool = False,
    show_hidden: bool = False,
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """
    1-query paginated Postgres builder over `PartsAutoGuideItem`:
      - Medallion/VIN filtering includes NULL `observed_year_min`/`observed_year_max`
        so stock-routed model parts are never excluded (Guardrail #3).
      - Computes `is_lowest_paid` strictly across non-polluted, non-hidden rows
        (never awarded to `is_polluted=True` or `is_hidden=True`).
    """
    safe_page = max(1, int(page or 1))
    safe_per_page = max(1, int(per_page or 50))
    offset = (safe_page - 1) * safe_per_page

    active_platform = (
        resolved_vehicle["platform_code"]
        if resolved_vehicle is not None
        else (platform_filter if platform_filter in PLATFORM_LABELS else "")
    )
    active_year = resolved_vehicle["make_year"] if resolved_vehicle is not None else None
    clean_kw = (keyword or "").strip()

    where_clauses = ["1=1"]
    params: list[Any] = []

    if not show_hidden:
        where_clauses.append("is_hidden = FALSE")

    if active_platform:
        where_clauses.append("effective_platform = %s")
        params.append(active_platform)

    if active_year is not None:
        # Guardrail #3: always keep NULL observed years so stock-routed parts stay visible
        where_clauses.append("(observed_year_min IS NULL OR observed_year_min <= %s)")
        where_clauses.append("(observed_year_max IS NULL OR observed_year_max >= %s)")
        params.extend([int(active_year), int(active_year)])

    if repeat_only:
        where_clauses.append("buy_count_365d >= 2")

    if hide_polluted:
        where_clauses.append("is_polluted = FALSE")

    if clean_kw:
        like_pat = f"%{clean_kw.replace('%', '\\%').replace('_', '\\_')}%"
        if clean_kw.isdigit():
            where_clauses.append(
                "(inventory_id = %s OR inventory_desc ILIKE %s ESCAPE '\\' OR vendor_name ILIKE %s ESCAPE '\\')"
            )
            params.extend([int(clean_kw), like_pat, like_pat])
        else:
            where_clauses.append(
                "(inventory_desc ILIKE %s ESCAPE '\\' OR vendor_name ILIKE %s ESCAPE '\\')"
            )
            params.extend([like_pat, like_pat])

    where_sql = " AND ".join(where_clauses)
    sql = f"""
        WITH filtered AS (
            SELECT
                id,
                effective_platform,
                vendor_id,
                vendor_name,
                inventory_id,
                inventory_desc,
                observed_year_min,
                observed_year_max,
                buy_count_365d,
                buy_count_baseline,
                total_qty_365d,
                spend_365d,
                baseline_median_price,
                min_price_365d,
                max_price_365d,
                last_paid_price,
                last_order_date,
                is_stable,
                is_polluted,
                price_trend_pct,
                approved_price_cap,
                approved_as_of,
                is_hidden,
                COALESCE(last_paid_price, baseline_median_price) AS compare_price
            FROM parts_audit_partsautoguideitem
            WHERE {where_sql}
        ),
        ranked AS (
            SELECT
                f.*,
                MIN(f.compare_price) FILTER (WHERE f.is_polluted = FALSE AND f.is_hidden = FALSE)
                    OVER (PARTITION BY f.effective_platform, f.inventory_id) AS inv_clean_min,
                COUNT(*) FILTER (WHERE f.is_polluted = FALSE AND f.is_hidden = FALSE)
                    OVER (PARTITION BY f.effective_platform, f.inventory_id) AS inv_clean_cnt,
                MIN(f.compare_price) FILTER (WHERE f.is_polluted = FALSE AND f.is_hidden = FALSE)
                    OVER () AS result_clean_min,
                COUNT(*) FILTER (WHERE f.is_polluted = FALSE AND f.is_hidden = FALSE)
                    OVER () AS result_clean_cnt,
                COUNT(*) OVER () AS total_rows
            FROM filtered f
        )
        SELECT
            id,
            effective_platform,
            vendor_id,
            vendor_name,
            inventory_id,
            inventory_desc,
            observed_year_min,
            observed_year_max,
            buy_count_365d,
            buy_count_baseline,
            total_qty_365d,
            spend_365d,
            baseline_median_price,
            min_price_365d,
            max_price_365d,
            last_paid_price,
            last_order_date,
            is_stable,
            is_polluted,
            price_trend_pct,
            approved_price_cap,
            approved_as_of,
            is_hidden,
            compare_price,
            inv_clean_min,
            inv_clean_cnt,
            result_clean_min,
            result_clean_cnt,
            total_rows
        FROM ranked
        ORDER BY spend_365d DESC, buy_count_365d DESC, compare_price ASC, id ASC
        LIMIT %s OFFSET %s;
    """
    with connection.cursor() as cur:
        cur.execute(sql, params + [safe_per_page, offset])
        raw_rows = cur.fetchall()

    total_count = int(raw_rows[0][28]) if raw_rows else 0
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)
    kw_active = bool(clean_kw)

    items: list[dict[str, Any]] = []
    for r in raw_rows:
        y_min = r[6]
        y_max = r[7]
        if y_min and y_max:
            yr_label = str(y_min) if y_min == y_max else f"{y_min}–{y_max}"
        elif y_min:
            yr_label = f"{y_min}+"
        elif y_max:
            yr_label = f"≤{y_max}"
        else:
            yr_label = "All Years"

        is_polluted = bool(r[18])
        is_hidden = bool(r[22])
        comp_price = _q2(Decimal(str(r[23])))
        inv_min = _q2(Decimal(str(r[24]))) if r[24] is not None else None
        inv_cnt = int(r[25] or 0)
        res_min = _q2(Decimal(str(r[26]))) if r[26] is not None else None
        res_cnt = int(r[27] or 0)

        # Guardrail #3: NEVER award Lowest Paid pill to polluted or hidden rows
        is_lowest_paid = False
        if not is_polluted and not is_hidden:
            if inv_cnt >= 2 and inv_min is not None and comp_price == inv_min:
                is_lowest_paid = True
            elif kw_active and res_cnt >= 2 and res_min is not None and comp_price == res_min:
                is_lowest_paid = True

        trend = _q2(Decimal(str(r[19]))) if r[19] is not None else ZERO
        if trend >= Decimal("5.00"):
            trend_state = "up"
        elif trend <= Decimal("-5.00"):
            trend_state = "down"
        else:
            trend_state = "stable"

        items.append(
            {
                "id": int(r[0]),
                "effective_platform": r[1],
                "vendor_id": int(r[2]),
                "vendor_name": r[3] or KNOWN_VENDOR_NAMES.get(int(r[2]), f"Vendor #{r[2]}"),
                "inventory_id": int(r[4]),
                "inventory_desc": r[5],
                "observed_year_label": yr_label,
                "buy_count_365d": int(r[8] or 0),
                "buy_count_baseline": int(r[9] or 0),
                "total_qty_365d": _q2(Decimal(str(r[10] or 0))),
                "spend_365d": _q2(Decimal(str(r[11] or 0))),
                "baseline_median_price": _q2(Decimal(str(r[12]))),
                "min_price_365d": _q2(Decimal(str(r[13]))) if r[13] is not None else None,
                "max_price_365d": _q2(Decimal(str(r[14]))) if r[14] is not None else None,
                "last_paid_price": _q2(Decimal(str(r[15]))) if r[15] is not None else None,
                "last_order_date": r[16],
                "is_stable": bool(r[17]),
                "is_polluted": is_polluted,
                "price_trend_pct": trend,
                "trend_state": trend_state,
                "approved_price_cap": _q2(Decimal(str(r[20]))) if r[20] is not None else None,
                "approved_as_of": r[21],
                "is_hidden": is_hidden,
                "is_lowest_paid": is_lowest_paid,
            }
        )

    fitment_warning = None
    if resolved_vehicle is not None and clean_kw:
        fitment_warning = detect_description_fitment_mismatch(
            clean_kw,
            resolved_vehicle["platform_code"],
            resolved_vehicle["make_year"],
        )

    return {
        "rows": items,
        "total_count": total_count,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "fitment_warning": fitment_warning,
    }


def query_grouped_exceptions(
    *,
    cost_bearer: str = "shop",
    status_filter: str = "OPEN",
    rule_filter: str = "",
    q: str = "",
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """
    2-query Grouped Action Center builder:
      Query 1: Paginated Postgres GROUP BY (vendor_id, rule_code, inventory_id) ordered by
               highest total variance descending with COUNT(*) OVER().
      Query 2: Fetch child PartsAuditException lines for ONLY the <= 50 displayed cards.
    """
    safe_page = max(1, int(page or 1))
    safe_per_page = max(1, int(per_page or 50))
    offset = (safe_page - 1) * safe_per_page

    where_clauses = ["1=1"]
    params: list[Any] = []

    if cost_bearer == "shop":
        where_clauses.append("is_driver_charged = FALSE")
    elif cost_bearer == "driver":
        where_clauses.append("is_driver_charged = TRUE")

    if status_filter and status_filter != "ALL":
        where_clauses.append("status = %s")
        params.append(status_filter)

    if rule_filter:
        where_clauses.append("rule_code = %s")
        params.append(rule_filter)

    clean_q = (q or "").strip()
    if clean_q:
        like_pat = f"%{clean_q.replace('%', '\\%').replace('_', '\\_')}%"
        if clean_q.isdigit():
            where_clauses.append(
                "(order_id = %s OR order_detail_id = %s OR inventory_id = %s OR "
                "medallion_no ILIKE %s ESCAPE '\\' OR vendor_name ILIKE %s ESCAPE '\\' OR "
                "vendor_inv ILIKE %s ESCAPE '\\' OR inventory_desc ILIKE %s ESCAPE '\\' OR "
                "details_text ILIKE %s ESCAPE '\\')"
            )
            num = int(clean_q)
            params.extend([num, num, num, like_pat, like_pat, like_pat, like_pat, like_pat])
        else:
            where_clauses.append(
                "(medallion_no ILIKE %s ESCAPE '\\' OR vin ILIKE %s ESCAPE '\\' OR "
                "vendor_name ILIKE %s ESCAPE '\\' OR vendor_inv ILIKE %s ESCAPE '\\' OR "
                "inventory_desc ILIKE %s ESCAPE '\\' OR details_text ILIKE %s ESCAPE '\\')"
            )
            params.extend([like_pat, like_pat, like_pat, like_pat, like_pat, like_pat])

    where_sql = " AND ".join(where_clauses)
    group_sql = f"""
        WITH grouped AS (
            SELECT
                vendor_id,
                MAX(vendor_name) AS vendor_name,
                rule_code,
                inventory_id,
                MAX(inventory_desc) AS inventory_desc,
                COUNT(*) AS line_count,
                COALESCE(SUM(COALESCE(estimated_variance_usd, total)), 0) AS total_variance_usd,
                COALESCE(SUM(total), 0) AS total_spend_usd,
                MAX(actual_unit_price) AS max_actual_unit_price,
                MIN(expected_price) AS expected_price,
                MAX(effective_date) AS latest_date,
                MIN(effective_date) AS earliest_date,
                BOOL_OR(severity = 'HIGH') AS has_high,
                BOOL_OR(is_driver_charged = TRUE) AS has_driver,
                BOOL_OR(is_driver_charged = FALSE) AS has_shop,
                STRING_AGG(DISTINCT platform_code, ', ' ORDER BY platform_code) AS platforms_str
            FROM parts_audit_partsauditexception
            WHERE {where_sql}
            GROUP BY vendor_id, rule_code, inventory_id
        )
        SELECT
            vendor_id,
            vendor_name,
            rule_code,
            inventory_id,
            inventory_desc,
            line_count,
            total_variance_usd,
            total_spend_usd,
            max_actual_unit_price,
            expected_price,
            latest_date,
            earliest_date,
            has_high,
            has_driver,
            has_shop,
            platforms_str,
            COUNT(*) OVER() AS total_groups
        FROM grouped
        ORDER BY total_variance_usd DESC, line_count DESC, latest_date DESC NULLS LAST
        LIMIT %s OFFSET %s;
    """
    with connection.cursor() as cur:
        cur.execute(group_sql, params + [safe_per_page, offset])
        group_rows = cur.fetchall()

    if not group_rows:
        return {
            "groups": [],
            "total_count": 0,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": 1,
        }

    total_count = int(group_rows[0][16])
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)
    rule_labels = dict(PartsAuditException.RuleCode.choices)

    # Query 2: Fetch child exceptions for only the displayed group keys
    key_q = Q()
    for gr in group_rows:
        key_q |= Q(vendor_id=int(gr[0]), rule_code=str(gr[2]), inventory_id=int(gr[3]))

    child_qs = PartsAuditException.objects.filter(key_q)
    if cost_bearer == "shop":
        child_qs = child_qs.filter(is_driver_charged=False)
    elif cost_bearer == "driver":
        child_qs = child_qs.filter(is_driver_charged=True)
    if status_filter and status_filter != "ALL":
        child_qs = child_qs.filter(status=status_filter)

    children_by_key: dict[tuple[int, str, int], list[PartsAuditException]] = {}
    for exc in child_qs.order_by("-effective_date", "-id"):
        children_by_key.setdefault((exc.vendor_id, exc.rule_code, exc.inventory_id), []).append(exc)

    groups: list[dict[str, Any]] = []
    for gr in group_rows:
        vid = int(gr[0])
        vname = gr[1] or KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")
        rcode = str(gr[2])
        inv_id = int(gr[3])
        desc = gr[4] or f"SKU #{inv_id}"
        line_cnt = int(gr[5] or 0)
        tot_var = _q2(Decimal(str(gr[6] or 0)))
        tot_spend = _q2(Decimal(str(gr[7] or 0)))
        max_actual = _q2(Decimal(str(gr[8]))) if gr[8] is not None else None
        exp_price = _q2(Decimal(str(gr[9]))) if gr[9] is not None else None
        has_high = bool(gr[12])
        has_driver = bool(gr[13])
        has_shop = bool(gr[14])

        if has_shop and has_driver:
            bearer_label = "Mixed"
        elif has_driver:
            bearer_label = "Driver-Charged"
        else:
            bearer_label = "Shop-Absorbed"

        order_word = "order" if line_cnt == 1 else "orders"
        if rcode == PartsAuditException.RuleCode.PRICE_BREACH:
            headline_tail = f"+${tot_var:,.2f} over quote"
        elif rcode == PartsAuditException.RuleCode.AUTO_PRICE_DRIFT:
            headline_tail = f"+${tot_var:,.2f} above clean baseline"
        elif rcode == PartsAuditException.RuleCode.WRONG_VENDOR:
            headline_tail = f"${tot_var:,.2f} cheaper at another vendor"
        elif rcode == PartsAuditException.RuleCode.VIN_FITMENT_MISMATCH:
            headline_tail = f"${tot_spend:,.2f} vehicle fitment mismatch"
        elif rcode == PartsAuditException.RuleCode.STOCK_DUMP:
            headline_tail = f"${tot_spend:,.2f} billed to STOCK"
        elif rcode == PartsAuditException.RuleCode.DUPLICATE_INVOICE:
            headline_tail = f"${tot_var:,.2f} duplicate vendor invoice"
        elif rcode == PartsAuditException.RuleCode.WARRANTY_REPEAT:
            headline_tail = f"${tot_var:,.2f} repeat/warranty reorder"
        else:
            headline_tail = f"${tot_spend:,.2f} SKU/typo anomaly"

        groups.append(
            {
                "group_key": f"{vid}:{rcode}:{inv_id}",
                "vendor_id": vid,
                "vendor_name": vname,
                "rule_code": rcode,
                "rule_label": rule_labels.get(rcode, rcode),
                "inventory_id": inv_id,
                "inventory_desc": desc,
                "line_count": line_cnt,
                "total_variance_usd": tot_var,
                "total_spend_usd": tot_spend,
                "max_actual_unit_price": max_actual,
                "expected_price": exp_price,
                "latest_date": gr[10],
                "earliest_date": gr[11],
                "severity": "HIGH" if has_high else "MEDIUM",
                "bearer_label": bearer_label,
                "platforms_str": gr[15] or "",
                "headline": f"{vname} · {desc} · {line_cnt} {order_word} · {headline_tail}",
                "can_accept_new_price": rcode in (
                    PartsAuditException.RuleCode.AUTO_PRICE_DRIFT,
                    PartsAuditException.RuleCode.PRICE_BREACH,
                ),
                "can_block_generic": rcode in (
                    PartsAuditException.RuleCode.VIN_FITMENT_MISMATCH,
                    PartsAuditException.RuleCode.SKU_POLLUTION_TYPO,
                ),
                "lines": children_by_key.get((vid, rcode, inv_id), []),
            }
        )

    return {
        "groups": groups,
        "total_count": total_count,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


def build_smart_buying_guide(
    *,
    resolved_vehicle: dict[str, Any] | None = None,
    platform_filter: str = "",
    category_filter: str = "",
    keyword: str = "",
    inverted_only: bool = False,
) -> dict[str, Any]:
    """
    1-query Postgres CTE blending Contract Quotes (`PartsCatalogItem` + current quotes)
    AND Auto-Learned 180d Actuals (`PartsSkuBaseline`, excluding generic-blocked SKUs,
    already-mapped catalog SKUs, and non-part tax/core/shipping/labor lines).
    Works immediately for ALL 6 fleet platforms (incl. RAV4 & Escape Hybrid with 0 catalog quotes).
    """
    active_platform = (
        resolved_vehicle["platform_code"]
        if resolved_vehicle is not None
        else (platform_filter if platform_filter in PLATFORM_LABELS else "")
    )
    active_year = resolved_vehicle["make_year"] if resolved_vehicle is not None else None
    clean_kw = (keyword or "").strip()
    like_kw = f"%{clean_kw.replace('%', '\\%').replace('_', '\\_')}%" if clean_kw else ""

    sql = """
        WITH cat_rows AS (
            SELECT
                c.id,
                c.platform_code,
                c.year_min,
                c.year_max,
                c.category,
                c.canonical_name,
                c.oem_part_no,
                c.approved_af_part_no,
                c.spec_rule,
                c.warranty_days,
                COALESCE(
                    (
                        SELECT JSON_AGG(
                            JSON_BUILD_OBJECT(
                                'vendor_id', q.vendor_id,
                                'vendor_name', q.vendor_name,
                                'part_grade', q.part_grade,
                                'quoted_price', q.quoted_price::text
                            )
                            ORDER BY q.part_grade ASC, q.quoted_price ASC, q.vendor_id ASC
                        )
                        FROM parts_audit_partsvendorquote q
                        WHERE q.catalog_item_id = c.id AND q.is_current = TRUE
                    ),
                    '[]'::json
                ) AS quotes_json
            FROM parts_audit_partscatalogitem c
            WHERE c.is_active = TRUE
              AND (
                  %s = ''
                  OR c.platform_code = %s
                  OR (%s = TRUE AND c.platform_code = 'UNIVERSAL')
              )
              AND (%s::int IS NULL OR c.year_min IS NULL OR c.year_min <= %s::int)
              AND (%s::int IS NULL OR c.year_max IS NULL OR c.year_max >= %s::int)
              AND (%s = '' OR c.category = %s)
              AND (
                  %s = ''
                  OR c.canonical_name ILIKE %s ESCAPE '\\'
                  OR c.oem_part_no ILIKE %s ESCAPE '\\'
                  OR c.approved_af_part_no ILIKE %s ESCAPE '\\'
              )
            ORDER BY c.platform_code ASC, c.category ASC, c.canonical_name ASC
        ),
        actual_rows AS (
            SELECT
                b.inventory_id,
                MAX(b.inventory_desc) AS inventory_desc,
                MAX(b.primary_platform) AS primary_platform,
                SUM(b.buy_count) AS total_buys,
                SUM(b.spend_180d) AS total_spend_180d,
                MAX(b.last_order_date) AS last_order_date,
                JSON_AGG(
                    JSON_BUILD_OBJECT(
                        'vendor_id', b.vendor_id,
                        'vendor_name', b.vendor_name,
                        'median_price', b.clean_median_price::text,
                        'last_paid', COALESCE(b.last_paid_price, b.clean_median_price)::text,
                        'buy_count', b.buy_count,
                        'is_stable', b.is_stable
                    )
                    ORDER BY b.clean_median_price ASC, b.vendor_id ASC
                ) AS vendor_actuals_json
            FROM parts_audit_partsskubaseline b
            LEFT JOIN parts_audit_partsskumapping m ON m.inventory_id = b.inventory_id
            WHERE (m.id IS NULL OR (m.catalog_item_id IS NULL AND m.is_generic_blocked = FALSE))
              AND b.clean_median_price > 0
              AND b.inventory_desc <> ''
              AND (%s = '' OR b.primary_platform = %s)
              AND (%s = '' OR b.inventory_desc ILIKE %s ESCAPE '\\')
              AND (%s = '' OR %s = 'MECH')
            GROUP BY b.inventory_id
            ORDER BY SUM(b.spend_180d) DESC, b.inventory_id ASC
            LIMIT 150
        )
        SELECT
            COALESCE((SELECT JSON_AGG(cat_rows) FROM cat_rows), '[]'::json) AS catalog_json,
            COALESCE((SELECT JSON_AGG(actual_rows) FROM actual_rows), '[]'::json) AS actuals_json;
    """
    include_univ = resolved_vehicle is not None
    params = [
        active_platform, active_platform, include_univ,
        active_year, active_year,
        active_year, active_year,
        category_filter, category_filter,
        like_kw, like_kw, like_kw, like_kw,
        # actual_rows params
        active_platform if active_platform != "UNIVERSAL" else "",
        active_platform if active_platform != "UNIVERSAL" else "",
        like_kw, like_kw,
        category_filter, category_filter,
    ]
    with connection.cursor() as cur:
        cur.execute(sql, params)
        cat_json, act_json = cur.fetchone()

    cat_labels = dict(PartsCatalogItem.Category.choices)
    spec_labels = dict(PartsCatalogItem.SpecRule.choices)

    blended_rows: list[dict[str, Any]] = []
    inverted_count = 0

    for c in (cat_json or []):
        quotes = c.get("quotes_json") or []
        oe_quotes = [
            {
                "vendor_id": int(q["vendor_id"]),
                "vendor_name": q["vendor_name"],
                "part_grade": "OE",
                "quoted_price": _q2(Decimal(q["quoted_price"])),
            }
            for q in quotes
            if q.get("part_grade") == "OE"
        ]
        af_quotes = [
            {
                "vendor_id": int(q["vendor_id"]),
                "vendor_name": q["vendor_name"],
                "part_grade": "AF",
                "quoted_price": _q2(Decimal(q["quoted_price"])),
            }
            for q in quotes
            if q.get("part_grade") == "AF"
        ]
        best_oe = min(oe_quotes, key=lambda q: q["quoted_price"]) if oe_quotes else None
        best_af = min(af_quotes, key=lambda q: q["quoted_price"]) if af_quotes else None
        oe_cheaper = bool(
            best_oe is not None
            and best_af is not None
            and best_oe["quoted_price"] < best_af["quoted_price"]
        )
        if oe_cheaper:
            inverted_count += 1
        if inverted_only and not oe_cheaper:
            continue

        spec_rule = c["spec_rule"]
        if spec_rule in ("OE_REQUIRED", "CARB_REQUIRED"):
            rec = best_oe
        elif best_oe and best_af:
            rec = best_oe if best_oe["quoted_price"] <= best_af["quoted_price"] else best_af
        else:
            rec = best_af or best_oe

        y_min = c.get("year_min")
        y_max = c.get("year_max")
        if y_min and y_max:
            yr_label = str(y_min) if y_min == y_max else f"{y_min}–{y_max}"
        elif y_min:
            yr_label = f"{y_min}+"
        elif y_max:
            yr_label = f"≤{y_max}"
        else:
            yr_label = "All Years"

        blended_rows.append(
            {
                "source_type": "CONTRACT",
                "source_label": "Contract Quote",
                "catalog_id": int(c["id"]),
                "inventory_id": None,
                "platform_code": c["platform_code"],
                "year_range_label": yr_label,
                "category_label": cat_labels.get(c["category"], c["category"]),
                "canonical_name": c["canonical_name"],
                "oem_part_no": c.get("oem_part_no") or "",
                "approved_af_part_no": c.get("approved_af_part_no") or "",
                "spec_rule": spec_rule,
                "spec_rule_label": spec_labels.get(spec_rule, spec_rule),
                "warranty_days": int(c.get("warranty_days") or 0),
                "oe_quotes": oe_quotes,
                "af_quotes": af_quotes,
                "best_oe": best_oe,
                "best_af": best_af,
                "oe_cheaper_than_af": oe_cheaper,
                "oe_savings_vs_af": (
                    (best_af["quoted_price"] - best_oe["quoted_price"]).quantize(TWO_PLACES)
                    if oe_cheaper
                    else None
                ),
                "rec_vendor": rec["vendor_name"] if rec else "",
                "rec_price": rec["quoted_price"] if rec else None,
                "rec_grade": rec["part_grade"] if rec else "",
                "vendor_actuals": [],
                "buy_count": None,
                "last_order_date": None,
            }
        )

    # Blend 180d Actuals (skip non-part tax/core/shipping/labor lines and skip when inverted_only)
    if not inverted_only:
        for a in (act_json or []):
            desc = (a.get("inventory_desc") or "").strip()
            if not desc or _NON_PART_ACTUALS_RE.search(desc):
                continue
            v_actuals = [
                {
                    "vendor_id": int(v["vendor_id"]),
                    "vendor_name": v["vendor_name"],
                    "median_price": _q2(Decimal(v["median_price"])),
                    "last_paid": _q2(Decimal(v["last_paid"])),
                    "buy_count": int(v["buy_count"] or 0),
                    "is_stable": bool(v["is_stable"]),
                }
                for v in (a.get("vendor_actuals_json") or [])
            ]
            if not v_actuals:
                continue
            best_act = min(v_actuals, key=lambda v: v["median_price"])
            blended_rows.append(
                {
                    "source_type": "ACTUALS",
                    "source_label": "180d Actuals",
                    "catalog_id": None,
                    "inventory_id": int(a["inventory_id"]),
                    "platform_code": a["primary_platform"],
                    "year_range_label": "Recent History",
                    "category_label": "Observed SKU",
                    "canonical_name": desc,
                    "oem_part_no": "",
                    "approved_af_part_no": "",
                    "spec_rule": "",
                    "spec_rule_label": "Auto-Learned",
                    "warranty_days": 0,
                    "oe_quotes": [],
                    "af_quotes": [],
                    "best_oe": None,
                    "best_af": None,
                    "oe_cheaper_than_af": False,
                    "oe_savings_vs_af": None,
                    "rec_vendor": best_act["vendor_name"],
                    "rec_price": best_act["median_price"],
                    "rec_grade": "ACTUAL",
                    "vendor_actuals": v_actuals,
                    "buy_count": int(a.get("total_buys") or 0),
                    "last_order_date": a.get("last_order_date"),
                }
            )

    fitment_warning = None
    if resolved_vehicle is not None and clean_kw:
        fitment_warning = detect_description_fitment_mismatch(
            clean_kw,
            resolved_vehicle["platform_code"],
            resolved_vehicle["make_year"],
        )

    return {
        "rows": blended_rows,
        "inverted_count": inverted_count,
        "fitment_warning": fitment_warning,
    }


def get_unmapped_tab_suggestions_and_catalog() -> dict[str, Any]:
    """
    1-query Postgres bundle for Tab 3 returning BOTH pending `PartsSkuSuggestion` rows
    AND active `PartsCatalogItem` dropdown options (keeps Tab 3 <= 9 queries cold-cache).
    """

    def _build() -> dict[str, Any]:
        sql = """
            SELECT
                COALESCE(
                    (
                        SELECT JSON_AGG(
                            JSON_BUILD_OBJECT(
                                'id', s.id,
                                'inventory_id', s.inventory_id,
                                'inventory_desc', s.inventory_desc,
                                'spend_12m', s.spend_12m::text,
                                'median_unit_price', COALESCE(s.median_unit_price::text, ''),
                                'primary_platform', s.primary_platform,
                                'suggested_catalog_item_id', s.suggested_catalog_item_id,
                                'catalog_name', c.canonical_name,
                                'catalog_platform', c.platform_code,
                                'catalog_category', c.category,
                                'suggested_grade', s.suggested_grade,
                                'confidence_score', s.confidence_score::text,
                                'match_reason', s.match_reason
                            )
                            ORDER BY s.confidence_score DESC, s.spend_12m DESC, s.inventory_id ASC
                        )
                        FROM parts_audit_partsskusuggestion s
                        JOIN parts_audit_partscatalogitem c ON c.id = s.suggested_catalog_item_id
                        WHERE s.status = 'PENDING'
                    ),
                    '[]'::json
                ) AS suggestions_json,
                COALESCE(
                    (
                        SELECT JSON_AGG(
                            JSON_BUILD_OBJECT(
                                'id', c.id,
                                'platform_code', c.platform_code,
                                'year_min', c.year_min,
                                'year_max', c.year_max,
                                'category', c.category,
                                'canonical_name', c.canonical_name
                            )
                            ORDER BY c.platform_code ASC, c.category ASC, c.canonical_name ASC
                        )
                        FROM parts_audit_partscatalogitem c
                        WHERE c.is_active = TRUE
                    ),
                    '[]'::json
                ) AS catalog_json;
        """
        with connection.cursor() as cur:
            cur.execute(sql)
            sugg_json, cat_json = cur.fetchone()

        suggestions: list[dict[str, Any]] = []
        high_conf_count = 0
        for s in (sugg_json or []):
            conf = Decimal(s["confidence_score"])
            is_high = conf >= Decimal("0.850")
            if is_high:
                high_conf_count += 1
            suggestions.append(
                {
                    "id": int(s["id"]),
                    "inventory_id": int(s["inventory_id"]),
                    "inventory_desc": s["inventory_desc"],
                    "spend_12m": _q2(Decimal(s["spend_12m"])),
                    "median_unit_price": _q2(Decimal(s["median_unit_price"])) if s.get("median_unit_price") else None,
                    "primary_platform": s["primary_platform"],
                    "suggested_catalog_item_id": int(s["suggested_catalog_item_id"]),
                    "catalog_name": s["catalog_name"],
                    "catalog_platform": s["catalog_platform"],
                    "catalog_category": s["catalog_category"],
                    "suggested_grade": s["suggested_grade"],
                    "confidence_score": conf,
                    "confidence_pct": int((conf * Decimal("100")).quantize(Decimal("1"))),
                    "is_high_confidence": is_high,
                    "match_reason": s["match_reason"],
                }
            )
        return {
            "suggestions": suggestions,
            "high_conf_count": high_conf_count,
            "catalog_options": list(cat_json or []),
        }

    return cached_call(CACHE_NS_PARTS_AUDIT, "unmapped_sugg_and_cat", _build, timeout=300)


def get_parts_audit_subnav_and_vendors() -> dict[str, Any]:
    """1-query cached bundle returning subnav counts + distinct vendor list (for Tab 3 Orders Ledger)."""

    def _build() -> dict[str, Any]:
        try:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN') AS open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partsauditexception WHERE status = 'OPEN' AND is_driver_charged = FALSE) AS shop_open_exc,
                        (SELECT COUNT(*) FROM parts_audit_partsautoguideitem WHERE is_hidden = FALSE) AS guide_cnt,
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
                    """
                )
                row = cur.fetchone()
            raw_vendors = row[3] or []
            vendors = [(int(v[0]), str(v[1])) for v in raw_vendors]
            if not vendors:
                vendors = [(vid, name) for vid, name in sorted(KNOWN_VENDOR_NAMES.items(), key=lambda kv: kv[1])]
            return {
                "subnav": {
                    "open_exceptions": int(row[0] or 0),
                    "shop_open_exceptions": int(row[1] or 0),
                    "order_guide_count": int(row[2] or 0),
                },
                "vendors": vendors,
            }
        except DatabaseError:
            return {
                "subnav": get_parts_audit_subnav_counts(),
                "vendors": [(vid, name) for vid, name in sorted(KNOWN_VENDOR_NAMES.items(), key=lambda kv: kv[1])],
            }

    return cached_call(CACHE_NS_PARTS_AUDIT, "subnav_and_vendors", _build, timeout=300)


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
