from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from django.core.paginator import Paginator
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

from apps.core.cache_utils import (
    CACHE_NS_INSURANCE,
    cached_call,
    invalidate_insurance_cache,
)
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.insurance.models import (
    AccidentRecord,
    AticImportRun,
    DEFAULT_BEKMANS_SURCHARGE_KEYWORDS,
    DdcComplianceItem,
    DriverWatchListEntry,
    HerefordImportRun,
    InsuranceSettings,
    KNOWN_INACTIVE_ATIC_STATUSES,
    KNOWN_INACTIVE_HEREFORD_STATUSES,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    NotApprovedDriver,
    SurchargeReason,
    WcPaymentBatch,
    WorkersCompDueItem,
    WorkersCompPolicy,
    extract_hereford_base_policy,
    get_liability_status_badge,
    normalize_derived_policy,
    normalize_hack_license,
    normalize_hereford_status,
    normalize_lease_type,
    normalize_liability_status,
    normalize_medallion_excel,
    note_indicates_claim,
)
from apps.pos_mirror.models import (
    PosAccident,
    PosDriver,
    PosDriverLeaseCard,
    PosDriverPreset,
    PosMedallion,
)

ZERO = Decimal("0.00")
TWELVE = Decimal("12")
FIFTY_TWO = Decimal("52")
HUNDRED = Decimal("100")
TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")


def _q2(val) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _q4(val) -> Decimal:
    return Decimal(val or ZERO).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


def _add_years_safe(d: date, years: int) -> date:
    """Add calendar years cleanly, clamping Feb 29 -> Feb 28 on non-leap target years."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def _coerce_eastern_date(raw) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not hasattr(raw, "hour"):
        return raw
    dt_et = to_eastern(raw)
    return dt_et.date() if dt_et is not None else None


def resolve_medallion_longevity(
    date_hire,
    *,
    effective_date: date | None = None,
    fallback_as_of: date | None = None,
    min_years: int = 2,
) -> tuple[bool, date | None, date]:
    """
    Determine whether a medallion qualifies for the 2+ year longevity base rate discount.
    Rule:
      - Compare medallion `date_hire` (`V_MEDALLIONS.DATEHIRE`) against policy `effective_date`
        (falling back to `eastern_today()` when `effective_date` is blank).
      - If `date_hire` is blank/NULL, default to longevity-eligible (> 2 years).
    Returns `(has_longevity, hire_date_et, anchor_date)`.
    """
    anchor = effective_date or fallback_as_of or eastern_today()
    hire_d = _coerce_eastern_date(date_hire)
    if hire_d is None:
        return True, None, anchor
    cutoff = _add_years_safe(hire_d, min_years)
    return (anchor >= cutoff), hire_d, anchor


def _load_valid_surcharge_reasons_by_med(
    drivers_by_med: dict[str, list[dict]],
    *,
    has_live_mirror: bool,
) -> dict[str, list[SurchargeReason]]:
    """
    Bulk-load active SurchargeReason rows grouped by medallion_no.
    - MEDALLION-scoped reasons remain active on the medallion until edited/removed.
    - DRIVER-scoped reasons are returned ONLY while that driver_hack is currently
      an active Bekman's driver on that exact medallion. If the driver left the fleet
      or moved to another medallion, the reason disappears immediately.
    """
    grouped: dict[str, list[SurchargeReason]] = defaultdict(list)
    active_reasons = list(
        SurchargeReason.objects.filter(is_active=True).order_by(
            "medallion_no", "scope", "driver_name", "id"
        )
    )
    if not active_reasons:
        return grouped

    hacks_by_med: dict[str, set[str]] = {
        med: {d["hack"].upper() for d in drvs if d.get("hack")}
        for med, drvs in drivers_by_med.items()
    }
    for sr in active_reasons:
        med = sr.medallion_no.upper()
        if sr.scope == SurchargeReason.Scope.MEDALLION:
            grouped[med].append(sr)
            continue
        # DRIVER-scoped reason: require driver to still be active on this exact medallion
        if not has_live_mirror:
            grouped[med].append(sr)
            continue
        hk = normalize_hack_license(sr.driver_hack)
        if hk and hk in hacks_by_med.get(med, set()):
            grouped[med].append(sr)
    return grouped


def reconcile_departed_driver_surcharge_reasons(*, actor=None) -> dict:
    """
    Background reconciliation (called from `sync_mirror_downstream`) that permanently ends
    active DRIVER-scoped SurchargeReason rows whose driver has left the fleet or moved
    to another medallion, so historical reasons never resurrect if the driver returns later.
    Guarded against empty/unavailable `pos_mirror`.
    """
    active_driver_reasons = list(
        SurchargeReason.objects.filter(
            is_active=True,
            scope=SurchargeReason.Scope.DRIVER,
        )
    )
    if not active_driver_reasons:
        return {"skipped": False, "ended_count": 0}

    maps = _load_bekmans_insurance_maps()
    if not maps.get("has_live_mirror"):
        return {"skipped": True, "reason": "pos_mirror unavailable or empty", "ended_count": 0}

    drivers_by_med = maps["drivers_by_med"]
    hacks_by_med: dict[str, set[str]] = {
        med: {d["hack"].upper() for d in drvs if d.get("hack")}
        for med, drvs in drivers_by_med.items()
    }

    now_ts = timezone.now()
    to_end: list[SurchargeReason] = []
    ended_details: list[dict] = []
    for sr in active_driver_reasons:
        med = sr.medallion_no.upper()
        hk = normalize_hack_license(sr.driver_hack)
        if not hk or hk not in hacks_by_med.get(med, set()):
            sr.is_active = False
            sr.ended_at = now_ts
            sr.ended_reason = "Driver left or moved medallion"
            sr.updated_at = now_ts
            to_end.append(sr)
            ended_details.append(
                {
                    "id": sr.pk,
                    "medallion_no": med,
                    "driver_hack": hk,
                    "driver_name": sr.driver_name,
                    "reason_label": sr.reason_label,
                }
            )

    if to_end:
        with transaction.atomic():
            SurchargeReason.objects.bulk_update(
                to_end,
                fields=["is_active", "ended_at", "ended_reason", "updated_at"],
                batch_size=500,
            )
            AuditLog.objects.create(
                actor=actor,
                module="insurance_ops",
                record_id="surcharge_reasons_reconcile",
                action="INSURANCE_SURCHARGE_REASONS_AUTO_ENDED",
                diff_json={
                    "ended_count": len(to_end),
                    "items": ended_details[:50],
                },
            )
        invalidate_insurance_cache()

    return {"skipped": False, "ended_count": len(to_end)}


# ============================================================================
# 1. Bekman's Primary Driver Note (`pos_note`) Surcharge Parser
# ============================================================================

# Realistic ceiling for any single weekly insurance surcharge line item.
# Blocks full weekly lease rates ($550-$1,000+, e.g. "2 OR 3 DRIVERS $906")
# and security deposits ($500-$1,500) from being miscounted as surcharges.
MAX_WEEKLY_SURCHARGE_AMOUNT = Decimal("300.00")
_MAX_KEYWORD_GAP_CHARS = 32

# Split notes into independent clauses without breaking decimal amounts ($35.50)
# or common abbreviations ("INS.", "SUR.", "WK.", "DEP.", "MGR.", "DR.").
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:\r?\n|\||;|,|(?<!\bINS)(?<!\bSUR)(?<!\bSURCH)(?<!\bDR)(?<!\bWK)(?<!\bMO)(?<!\bYR)(?<!\bINC)(?<!\bINCL)(?<!\bDEP)(?<!\bMGR)(?<!\bNO)\.(?=\s+|$))",
    re.IGNORECASE,
)

_DOLLAR_AMOUNT_RE = re.compile(r"\$\s*(?P<num>\d{1,5}(?:,\d{3})*(?:\.\d{1,2})?)")

# Built-in surcharge keyword tokens (including common typos like SURCAHRGE / SURCHAGE).
_BUILTIN_KEYWORD_PATTERNS = (
    ("SURCHARGE", re.compile(r"(?<!\w)SURC[AH]{1,3}R?G\w*", re.IGNORECASE)),
    ("EXTRA INS", re.compile(r"(?<!\w)EXTRA\s+INS(?:URANCE|\.)?\w*", re.IGNORECASE)),
    ("INSURANCE SUR", re.compile(r"(?<!\w)INS(?:URANCE|\.)?\s+SUR\w*", re.IGNORECASE)),
    ("2 OR 3 DRIV", re.compile(r"(?<!\w)2\s*OR\s*3\s*DRIV\w*", re.IGNORECASE)),
    ("2+ DRIV", re.compile(r"(?<!\w)2\+\s*DRIV\w*", re.IGNORECASE)),
    ("MULTI-DRIV", re.compile(r"(?<!\w)MULTI[- ]?DRIV\w*", re.IGNORECASE)),
    ("PKD", re.compile(r"(?<!\w)PKD(?!\w)", re.IGNORECASE)),
    ("BKD", re.compile(r"(?<!\w)BKD(?!\w)", re.IGNORECASE)),
)

# Narrow fallback for phrasing like "INCLUDES $30 INSURANCE FOR PROBATION" / "INCLUDES $35 MANAGER INSURANCE"
_INCLUDES_INSURANCE_RE = re.compile(
    r"\bINCL(?:UDES|\.)?\s+(?P<amt>\$\s*\d+(?:\.\d{1,2})?)\s*(?:/\s*WK|WK|WEEKLY)?\s*"
    r"(?:[A-Z0-9+/&.-]+\s+){0,3}?INS(?:URANCE|\.)?(?!\s*(?:DEPOSIT|DEP\b|DEDUCTIBLE))",
    re.IGNORECASE,
)

# Explicit negation / removal / superseded phrases right before an amount or keyword
_AMT_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:NO|NOT|WITHOUT|REMOVED?|WAIVED?|STOP(?:PED)?|ENDED?|CANCEL(?:LED|ED)?|DROP(?:PED)?|"
    r"NO\s+LONGER|WAS|OLD|FORMERLY|PREVIOUSLY|FROM)\s*[:=-]?\s*$",
    re.IGNORECASE,
)
_KW_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:NO|NOT|WITHOUT|REMOVED?|WAIVED?|STOP(?:PED)?|ENDED?|CANCEL(?:LED|ED)?|DROP(?:PED)?|NO\s+LONGER)\s*[:=-]?\s*$",
    re.IGNORECASE,
)
_KW_NEGATION_AFTER_RE = re.compile(
    r"^\s*[-:/]?\s*(?:WAS\s+)?(?:REMOVED?|WAIVED?|STOP(?:PED)?|ENDED?|CANCEL(?:LED|ED)?|DROP(?:PED)?)\b",
    re.IGNORECASE,
)

# Non-weekly units immediately following an amount (e.g. "$1560/YR", "$200/MO")
_NON_WEEKLY_UNIT_AFTER_RE = re.compile(
    r"^\s*(?:/\s*(?:YR|YEAR|YRS|MO|MON|MONTH|MOS)\b|ANNUAL(?:LY)?\b|YEARLY\b|MONTHLY\b|PER\s+(?:YEAR|YR|MONTH|MO)\b)",
    re.IGNORECASE,
)

# Explicit non-surcharge labels immediately before or after an amount
_NON_SURCHARGE_LABEL_BEFORE_RE = re.compile(
    r"\b(?:WEEKLY\s+LEASE|DOV\s+LEASE|WKLY\s+LEASE|MOD\s+LEASE|MANAGER\s+LEASE|LEASE(?:\s+(?:IS|AT|RATE|OF))?|"
    r"TOTAL(?:\s+(?:IS|LEASE|RATE|WEEKLY))?|NEW\s+RATE|BASE\s+RATE|DEPOSIT|DEP\.?|DEDUCTIBLE|"
    r"BALANCE|BAL\.?|SAVINGS|EZ[- ]?PASS|TICKET|RENT|CHECKOUT)\s*[:=-]?\s*$",
    re.IGNORECASE,
)
_NON_SURCHARGE_LABEL_AFTER_RE = re.compile(
    r"^\s*(?:/\s*WK|WK|WEEKLY)?\s*(?:(?:DOV|WKLY|MOD|MANAGER)\s+)?(?:WEEKLY\s+LEASE|LEASE|TOTAL|DEPOSIT|DEP\.?|DEDUCTIBLE|BALANCE|SAVINGS|EZ[- ]?PASS|TICKET)\b(?!\s*SURC)",
    re.IGNORECASE,
)
_CHAINED_PLUS_RE = re.compile(r"^\s*(?:/\s*WK|WK|WEEKLY)?\s*(?:\+|&|\bAND\b)\s*$", re.IGNORECASE)


def _split_surcharge_keywords(raw_text: str | None) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for token in re.split(r"[,;\n\r]+", raw_text or ""):
        cleaned = re.sub(r"\s+", " ", (token or "").strip())
        key = cleaned.upper()
        if cleaned and key not in seen:
            seen.add(key)
            terms.append(cleaned)
    return terms


def get_configured_bekmans_surcharge_keywords() -> list[str]:
    """Load Admin-configured surcharge keywords from DB with safe fallback for non-DB tests."""
    try:
        return InsuranceSettings.get_solo().get_bekmans_surcharge_keywords()
    except Exception:  # noqa: BLE001
        return _split_surcharge_keywords(DEFAULT_BEKMANS_SURCHARGE_KEYWORDS)


def compile_bekmans_keyword_patterns(
    keywords: list[str] | None = None,
) -> list[tuple[str, re.Pattern]]:
    kw_list = (
        _split_surcharge_keywords(",".join(keywords))
        if keywords is not None
        else get_configured_bekmans_surcharge_keywords()
    )
    compiled: list[tuple[str, re.Pattern]] = []
    for term in kw_list:
        parts = [re.escape(part) for part in term.split() if part]
        if not parts:
            continue
        kw_pat = r"\s+".join(parts)
        prefix = r"(?<!\w)" if term[0].isalnum() else ""
        compiled.append((term, re.compile(rf"{prefix}{kw_pat}", re.IGNORECASE)))
    return compiled


def parse_bekmans_surcharge_note(
    note_text: str | None,
    *,
    keywords: list[str] | None = None,
    _compiled_keywords: list[tuple[str, re.Pattern]] | None = None,
    max_weekly_amount: Decimal = MAX_WEEKLY_SURCHARGE_AMOUNT,
) -> dict:
    """
    Extract weekly surcharge dollar amounts from Bekman's Primary driver `pos_note`
    using clause-scoped matching with built-in patterns and Admin-editable keywords.

    Guards against common false positives:
    - Never crosses clause boundaries (`\\n`, `|`, `;`, `,`, sentence `. `).
    - Rejects amounts above `max_weekly_amount` (default $300/wk) so full weekly
      leases (e.g. "2 OR 3 DRIVERS $906") and deposits are never summed as surcharges.
    - Skips negated/removed/superseded phrases ("NO SURCHARGE", "REMOVED $50", "WAS $35 NOW $50").
    - Skips amounts labeled as non-surcharge items (LEASE, TOTAL, DEPOSIT, /YR, /MO).
    - Binds each keyword occurrence to at most its closest adjacent `$amount` (unless
      chained directly with `+` / `AND`), preventing a single keyword from grabbing
      both a surcharge before it and an unrelated amount after it.
    """
    text = (note_text or "").strip()
    if not text or "$" not in text:
        return {
            "detected": False,
            "total_weekly": ZERO,
            "amounts": [],
            "matched_snippets": [],
            "matched_keywords": [],
            "ignored_snippets": [],
        }

    compiled_kws = (
        _compiled_keywords
        if _compiled_keywords is not None
        else compile_bekmans_keyword_patterns(keywords)
    )

    matched_items: list[tuple[Decimal, str]] = []
    matched_keywords: list[str] = []
    seen_kw: set[str] = set()
    ignored_snippets: list[str] = []

    def _add_ignored(snippet: str, reason: str) -> None:
        clean = " ".join(snippet.split())[:80]
        entry = f"{clean} ({reason})"
        if entry not in ignored_snippets:
            ignored_snippets.append(entry)

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]
    for clause in clauses:
        if "$" not in clause:
            continue

        # 1. Extract and validate all $amount tokens in this clause
        raw_amts: list[dict] = []
        for m in _DOLLAR_AMOUNT_RE.finditer(clause):
            raw_num = m.group("num").replace(",", "").strip()
            try:
                val = _q2(Decimal(raw_num))
            except (InvalidOperation, ValueError):
                continue
            if val <= ZERO:
                continue
            start, end = m.start(), m.end()
            # Slice local context without crossing another '$' token
            prev_dollar = clause.rfind("$", 0, start)
            ctx_before = clause[(prev_dollar + 1 if prev_dollar >= 0 else 0) : start]
            next_dollar = clause.find("$", end)
            ctx_after = clause[end : (next_dollar if next_dollar >= 0 else len(clause))]

            is_non_weekly = bool(_NON_WEEKLY_UNIT_AFTER_RE.search(ctx_after[:24]))
            ignore_reason = ""
            if is_non_weekly:
                ignore_reason = "non-weekly period"
            elif val > max_weekly_amount:
                ignore_reason = f"above ${max_weekly_amount:,.0f}/wk cap"
            elif _AMT_NEGATION_BEFORE_RE.search(ctx_before[-28:]):
                ignore_reason = "negated/superseded"
            elif _NON_SURCHARGE_LABEL_BEFORE_RE.search(ctx_before[-24:]) or _NON_SURCHARGE_LABEL_AFTER_RE.search(ctx_after[:28]):
                ignore_reason = "non-surcharge label"

            raw_amts.append(
                {
                    "idx": len(raw_amts),
                    "val": val,
                    "start": start,
                    "end": end,
                    "raw": m.group(0),
                    "is_non_weekly": is_non_weekly,
                    "ignore_reason": ignore_reason,
                }
            )

        if not raw_amts:
            continue

        # 2. Collect non-negated keyword occurrences in this clause
        kw_hits: list[dict] = []
        seen_kw_spans: set[tuple[int, int]] = set()

        def _collect_kw(term: str, pat: re.Pattern, *, is_configured: bool) -> None:
            for km in pat.finditer(clause):
                ks, ke = km.start(), km.end()
                if (ks, ke) in seen_kw_spans:
                    continue
                before_kw = clause[max(0, ks - 24) : ks]
                after_kw = clause[ke : min(len(clause), ke + 24)]
                if _KW_NEGATION_BEFORE_RE.search(before_kw) or _KW_NEGATION_AFTER_RE.search(after_kw):
                    continue
                seen_kw_spans.add((ks, ke))
                kw_hits.append(
                    {
                        "term": term,
                        "start": ks,
                        "end": ke,
                        "is_configured": is_configured,
                    }
                )

        for term, pat in compiled_kws:
            _collect_kw(term, pat, is_configured=True)
        for term, pat in _BUILTIN_KEYWORD_PATTERNS:
            _collect_kw(term, pat, is_configured=False)

        # 3. Record why ignored amounts near a keyword were skipped (for staff visibility)
        for a in raw_amts:
            if not a["ignore_reason"]:
                continue
            for kh in kw_hits:
                gap = (
                    kh["start"] - a["end"]
                    if a["end"] <= kh["start"]
                    else (a["start"] - kh["end"] if kh["end"] <= a["start"] else 0)
                )
                if 0 <= gap <= _MAX_KEYWORD_GAP_CHARS:
                    s_lo = min(a["start"], kh["start"])
                    s_hi = max(a["end"], kh["end"])
                    _add_ignored(clause[s_lo:s_hi], a["ignore_reason"])
                    break

        valid_amts = [a for a in raw_amts if not a["ignore_reason"]]
        if not valid_amts:
            continue

        # 4. Bind each keyword occurrence to at most its single closest valid $amount
        #    (never crossing another '$' amount except an ignored non-weekly conversion
        #    like "($1560/YR)"; ties prefer amount before keyword).
        bound_by_amt_idx: dict[int, tuple[Decimal, str]] = {}

        def _has_blocking_amount_between(lo: int, hi: int) -> bool:
            for other in raw_amts:
                if lo <= other["start"] and other["end"] <= hi:
                    if not other["is_non_weekly"]:
                        return True
            return False

        for kh in sorted(kw_hits, key=lambda item: (item["start"], item["end"])):
            best_amt = None
            best_score = None
            for a in valid_amts:
                if a["end"] <= kh["start"]:
                    if _has_blocking_amount_between(a["end"], kh["start"]):
                        continue
                    gap = kh["start"] - a["end"]
                    side_tiebreak = 0  # prefer "$50 SURCHARGE" over "SURCHARGE ... $50"
                elif kh["end"] <= a["start"]:
                    if _has_blocking_amount_between(kh["end"], a["start"]):
                        continue
                    gap = a["start"] - kh["end"]
                    side_tiebreak = 1
                else:
                    continue
                if gap > _MAX_KEYWORD_GAP_CHARS:
                    continue
                score = (gap, side_tiebreak)
                if best_score is None or score < best_score:
                    best_score = score
                    best_amt = a

            if best_amt is not None:
                s_lo = min(best_amt["start"], kh["start"])
                s_hi = max(best_amt["end"], kh["end"])
                snippet = " ".join(clause[s_lo:s_hi].split())[:100]
                if best_amt["idx"] not in bound_by_amt_idx:
                    bound_by_amt_idx[best_amt["idx"]] = (best_amt["val"], snippet)
                if kh["is_configured"]:
                    ku = kh["term"].upper()
                    if ku not in seen_kw:
                        seen_kw.add(ku)
                        matched_keywords.append(kh["term"])

        # 5. Narrow built-in fallback for "INCLUDES $30 INSURANCE ..."
        for im in _INCLUDES_INSURANCE_RE.finditer(clause):
            amt_start = im.start("amt")
            a = next((x for x in valid_amts if x["start"] == amt_start), None)
            if a is not None and a["idx"] not in bound_by_amt_idx:
                bound_by_amt_idx[a["idx"]] = (a["val"], " ".join(im.group(0).split())[:100])

        # 6. Handle directly chained stacked amounts like "SURCHARGE $50 + $35"
        if bound_by_amt_idx:
            changed = True
            while changed:
                changed = False
                for a in valid_amts:
                    if a["idx"] in bound_by_amt_idx:
                        continue
                    prev_idx = a["idx"] - 1
                    if prev_idx in bound_by_amt_idx:
                        prev_a = raw_amts[prev_idx]
                        between = clause[prev_a["end"] : a["start"]]
                        if _CHAINED_PLUS_RE.match(between):
                            bound_by_amt_idx[a["idx"]] = (
                                a["val"],
                                " ".join(clause[prev_a["start"] : a["end"]].split())[:100],
                            )
                            changed = True

        for amt_idx in sorted(bound_by_amt_idx.keys()):
            matched_items.append(bound_by_amt_idx[amt_idx])

    amounts = [item[0] for item in matched_items]
    snippets = [item[1] for item in matched_items]
    total = _q2(sum(amounts, ZERO))
    return {
        "detected": bool(amounts),
        "total_weekly": total,
        "amounts": amounts,
        "matched_snippets": snippets,
        "matched_keywords": matched_keywords,
        "ignored_snippets": ignored_snippets,
    }


# ============================================================================
# 2. Live Bekman's + Fallback MedallionInsuranceLink Loader (Zero N+1)
# ============================================================================

def _norm_hack(raw: str | None) -> str:
    return (raw or "").strip().upper()


def _load_bekmans_insurance_maps() -> dict:
    """
    Bulk-load active Bekman's medallions, drivers, lease cards, active lease preset notes,
    and MedallionInsuranceLink fallback records inside safe savepoints.
    """
    active_pos_meds: dict[str, PosMedallion] = {}
    all_pos_meds: dict[str, PosMedallion] = {}
    drivers_by_med: dict[str, list[dict]] = defaultdict(list)
    active_meds_by_hack: dict[str, set[str]] = defaultdict(set)
    lease_type_by_med: dict[str, str] = {}
    notes_by_med: dict[str, list[str]] = defaultdict(list)

    try:
        with transaction.atomic():
            pms = list(PosMedallion.objects.all().order_by("medallion_no", "-taxi_id"))
        for pm in pms:
            med = (pm.medallion_no or "").strip().upper()
            if not med:
                continue
            is_act = pm.is_active
            if is_act and med not in active_pos_meds:
                active_pos_meds[med] = pm
            if med not in all_pos_meds or is_act:
                all_pos_meds[med] = pm
    except DatabaseError:
        pass

    CANONICAL_LEASE_TYPES = frozenset({"DOV", "WKLY", "MANAGER", "MOD"})
    driver_by_hack: dict[str, PosDriver] = {}
    driver_by_id: dict[int, PosDriver] = {}
    primary_drivers_by_med: dict[str, list[PosDriver]] = defaultdict(list)
    try:
        with transaction.atomic():
            active_drivers = list(
                PosDriver.objects.filter(status_id__in=(0, 1)).order_by("status_id", "driver_id")
            )
        for drv in active_drivers:
            driver_by_id[drv.driver_id] = drv
            hk = _norm_hack(drv.hack_license)
            if hk and hk not in driver_by_hack:
                driver_by_hack[hk] = drv
            med = (drv.medallion_no or "").strip().upper()
            if med:
                if drv.lease_type_txt:
                    cand_lt = normalize_lease_type(drv.lease_type_txt)
                    existing_lt = lease_type_by_med.get(med, "")
                    if not existing_lt or (
                        cand_lt in CANONICAL_LEASE_TYPES and existing_lt not in CANONICAL_LEASE_TYPES
                    ):
                        lease_type_by_med[med] = cand_lt
                if drv.status_id == 0:
                    primary_drivers_by_med[med].append(drv)
    except DatabaseError:
        pass

    # Bekman's surcharge notes are read STRICTLY from Primary driver `pos_note`
    # (status_id == 0) — never from PosDriverPreset, Secondary drivers, or medallion notes.
    note_sources_by_med: dict[str, list[dict]] = defaultdict(list)

    def _collect_primary_driver_notes(med_key: str, drv: PosDriver | None) -> None:
        if drv is None:
            return
        note_txt = (drv.pos_note or "").strip()
        if note_txt:
            notes_by_med[med_key].append(note_txt)
            note_sources_by_med[med_key].append(
                {
                    "source": "Primary Driver Note",
                    "driver_name": (drv.full_name or drv.nickname or "").strip(),
                    "driver_hack": _norm_hack(drv.hack_license),
                    "note": note_txt,
                }
            )

    # Primary source of truth for currently driving drivers: pos_driver_lease_cards
    seen_med_hack: set[tuple[str, str]] = set()
    primary_found_meds: set[str] = set()
    try:
        with transaction.atomic():
            lease_cards = list(PosDriverLeaseCard.objects.all().order_by("medallion_no", "status_id", "driver_name"))
        for lc in lease_cards:
            med = (lc.medallion_no or "").strip().upper()
            hk = _norm_hack(lc.hack_license)
            if not med:
                continue
            key = (med, hk)
            if key in seen_med_hack:
                continue
            seen_med_hack.add(key)
            drv = driver_by_hack.get(hk)
            if drv and drv.lease_type_txt and med not in lease_type_by_med:
                lease_type_by_med[med] = normalize_lease_type(drv.lease_type_txt)
            if lc.status_id == 0:
                primary_found_meds.add(med)
                _collect_primary_driver_notes(med, drv)
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": (lc.driver_name or (drv.full_name if drv else "") or "").strip(),
                    "role": lc.role_label,
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)
    except DatabaseError:
        pass

    # Fallback: if lease_cards didn't populate a medallion's drivers or primary notes,
    # use active pos_drivers on that medallion (notes strictly from status_id == 0 Primary drivers).
    for drv in driver_by_id.values():
        med = (drv.medallion_no or "").strip().upper()
        hk = _norm_hack(drv.hack_license)
        if not med:
            continue
        if (med, hk) not in seen_med_hack and not drivers_by_med.get(med):
            seen_med_hack.add((med, hk))
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": drv.full_name or drv.nickname or hk,
                    "role": "Primary" if drv.status_id == 0 else "Secondary",
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)

    for med, prim_list in primary_drivers_by_med.items():
        if med not in primary_found_meds:
            primary_found_meds.add(med)
            for p_drv in prim_list:
                _collect_primary_driver_notes(med, p_drv)

    # Load MedallionInsuranceLink fallback map
    link_by_med: dict[str, MedallionInsuranceLink] = {
        lnk.medallion_no.upper(): lnk for lnk in MedallionInsuranceLink.objects.all()
    }
    for med, lnk in link_by_med.items():
        if not lease_type_by_med.get(med) and lnk.lease_type:
            lease_type_by_med[med] = normalize_lease_type(lnk.lease_type)
        if (
            lnk.bekmans_lease_note
            and lnk.bekmans_lease_note.strip()
            and med not in primary_found_meds
            and not drivers_by_med.get(med)
        ):
            fb_note = lnk.bekmans_lease_note.strip()
            notes_by_med[med].append(fb_note)
            note_sources_by_med[med].append(
                {
                    "source": "Workbook Fallback",
                    "driver_name": (lnk.bekmans_primary_driver_name or "").strip(),
                    "driver_hack": _norm_hack(lnk.bekmans_primary_hack),
                    "note": fb_note,
                }
            )
        if not drivers_by_med.get(med) and (lnk.bekmans_primary_driver_name or lnk.bekmans_primary_hack):
            hk = _norm_hack(lnk.bekmans_primary_hack)
            drivers_by_med[med].append(
                {
                    "hack": hk,
                    "name": lnk.bekmans_primary_driver_name or hk,
                    "role": "Primary",
                }
            )
            if hk:
                active_meds_by_hack[hk].add(med)

    # Deduplicate notes per medallion preserving order
    combined_note_by_med: dict[str, str] = {}
    for med, parts in notes_by_med.items():
        deduped = list(dict.fromkeys(p for p in parts if p))
        combined_note_by_med[med] = " | ".join(deduped)

    # Map live derived liability policy & WC policy candidate lists per medallion
    # (prefer Bekman's pos_medallions first, then MedallionInsuranceLink fallback)
    liab_policy_candidates_by_med: dict[str, list[str]] = {}
    liab_policy_no_by_med: dict[str, str] = {}
    med_by_derived_liab: dict[str, str] = {}
    wc_policy_candidates_by_med: dict[str, list[str]] = {}
    wc_policy_no_by_med: dict[str, str] = {}

    universe_meds = sorted(set(active_pos_meds.keys()) | set(link_by_med.keys()))
    for med in universe_meds:
        pm = active_pos_meds.get(med)
        lnk = link_by_med.get(med)
        pm_liab = normalize_derived_policy(pm.ins_policy) if (pm and pm.ins_policy) else ""
        lnk_liab = normalize_derived_policy(lnk.liability_policy_no) if (lnk and lnk.liability_policy_no) else ""
        liab_cands = list(dict.fromkeys(c for c in (pm_liab, lnk_liab) if c))
        if liab_cands:
            liab_policy_candidates_by_med[med] = liab_cands
            liab_policy_no_by_med[med] = liab_cands[0]
            for c in liab_cands:
                med_by_derived_liab.setdefault(c, med)

        pm_wc = (pm.wcomp_policy or "").strip().upper() if (pm and pm.wcomp_policy) else ""
        lnk_wc = (lnk.wc_policy_no or "").strip().upper() if (lnk and lnk.wc_policy_no) else ""
        wc_cands = list(dict.fromkeys(c for c in (pm_wc, lnk_wc) if c))
        if wc_cands:
            wc_policy_candidates_by_med[med] = wc_cands
            wc_policy_no_by_med[med] = wc_cands[0]

    hire_date_by_med: dict[str, date | None] = {}
    for med, pm in all_pos_meds.items():
        hire_d = _coerce_eastern_date(pm.date_hire)
        if hire_d is not None:
            hire_date_by_med[med] = hire_d
    for med, pm in active_pos_meds.items():
        hire_d = _coerce_eastern_date(pm.date_hire)
        if hire_d is not None:
            hire_date_by_med[med] = hire_d

    return {
        "active_pos_meds": active_pos_meds,
        "all_pos_meds": all_pos_meds,
        "has_live_mirror": bool(active_pos_meds or drivers_by_med),
        "hire_date_by_med": hire_date_by_med,
        "link_by_med": link_by_med,
        "drivers_by_med": drivers_by_med,
        "active_meds_by_hack": active_meds_by_hack,
        "lease_type_by_med": lease_type_by_med,
        "combined_note_by_med": combined_note_by_med,
        "note_sources_by_med": dict(note_sources_by_med),
        "liab_policy_no_by_med": liab_policy_no_by_med,
        "liab_policy_candidates_by_med": liab_policy_candidates_by_med,
        "med_by_derived_liab": med_by_derived_liab,
        "wc_policy_no_by_med": wc_policy_no_by_med,
        "wc_policy_candidates_by_med": wc_policy_candidates_by_med,
    }


# ============================================================================
# 2B. Shared Multi-Carrier Tiered Status Precedence & Active Policy Re-Evaluators
# ============================================================================

def load_active_pos_liability_policy_maps() -> dict:
    """
    Shared 1-query bulk loader of active Bekman's pos_mirror medallion INSPOLICY links
    plus MedallionInsuranceLink fallback (ignoring PosMedallion.ins_company and
    never matching on insured_name or multi-medallion policy collisions).

    Uses a single SQL UNION ALL across pos_medallions and insurance_medallioninsurancelink
    so Hereford/ATIC importers and recomputes stay strictly within O(1) query ceilings.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT 'POS' AS src, medallion_no, ins_policy AS policy_no, status_id, status
            FROM pos_medallions
            UNION ALL
            SELECT 'LINK' AS src, medallion_no, liability_policy_no AS policy_no, NULL::integer AS status_id, '' AS status
            FROM insurance_medallioninsurancelink
            WHERE liability_policy_no <> ''
            """
        )
        rows = cur.fetchall()

    active_pos_meds: set[str] = set()
    inactive_pos_meds: set[str] = set()
    pos_meds_with_policy: set[str] = set()
    exact_cands: dict[str, set[str]] = {}
    base_cands: dict[str, set[str]] = {}
    link_rows: list[tuple[str, str]] = []

    for src, med_raw, pol_raw, status_id, status_txt in rows:
        med = (med_raw or "").strip().upper()[:20]
        if not med:
            continue
        if src == "LINK":
            pol_clean = (pol_raw or "").strip().upper()
            if pol_clean:
                link_rows.append((med, pol_clean))
            continue

        is_pos_active = (status_id == 0) or ((status_txt or "").strip().upper() == "ACTIVE")
        if not is_pos_active:
            inactive_pos_meds.add(med)
            continue
        active_pos_meds.add(med)
        pol_clean = (pol_raw or "").strip().upper()
        if not pol_clean:
            continue
        pos_meds_with_policy.add(med)
        exact_cands.setdefault(pol_clean, set()).add(med)
        base_pol = extract_hereford_base_policy(pol_clean)
        if base_pol:
            base_cands.setdefault(base_pol, set()).add(med)

    med_by_exact: dict[str, str] = {
        k: next(iter(v)) for k, v in exact_cands.items() if len(v) == 1
    }
    med_by_base: dict[str, str] = {
        k: next(iter(v)) for k, v in base_cands.items() if len(v) == 1
    }

    # Secondary fallback from MedallionInsuranceLink when active PosMedallion.ins_policy is blank
    # (or when pos_mirror is empty in isolated unit tests). Never reactivates inactive POS medallions.
    has_pos_universe = bool(active_pos_meds or inactive_pos_meds)
    fb_exact_cands: dict[str, set[str]] = {}
    fb_base_cands: dict[str, set[str]] = {}
    for med, pol_clean in link_rows:
        if med in pos_meds_with_policy:
            continue
        if has_pos_universe and med not in active_pos_meds:
            continue
        if med in inactive_pos_meds and med not in active_pos_meds:
            continue
        fb_exact_cands.setdefault(pol_clean, set()).add(med)
        base_pol = extract_hereford_base_policy(pol_clean)
        if base_pol:
            fb_base_cands.setdefault(base_pol, set()).add(med)

    for k, v in fb_exact_cands.items():
        if len(v) == 1 and k not in exact_cands:
            med_by_exact[k] = next(iter(v))
    for k, v in fb_base_cands.items():
        if len(v) == 1 and k not in base_cands:
            med_by_base[k] = next(iter(v))

    return {
        "med_by_exact": med_by_exact,
        "med_by_base": med_by_base,
    }


def resolve_liability_linked_medallion(
    policy_number: str | None,
    base_policy: str | None,
    pos_maps: dict,
) -> str:
    """Resolve an active Bekman's medallion strictly from policy_number or base_policy."""
    pno = (policy_number or "").strip().upper()
    bpol = (base_policy or "").strip().upper() or extract_hereford_base_policy(pno)
    return pos_maps["med_by_exact"].get(pno) or pos_maps["med_by_base"].get(bpol) or ""


resolve_hereford_linked_medallion = resolve_liability_linked_medallion


def select_carrier_winning_policies(
    candidates: list[dict],
    *,
    rank_map: dict[str, int],
    known_inactive_statuses: frozenset[str],
) -> dict:
    """
    Deterministically select winning active carrier policies using tiered status precedence.
    Each candidate dict requires:
      policy_number, base_policy, linked_medallion, status, effective_date, annual_premium
    Guarantees:
      1. Strictly ONE winning policy per derived_policy/base_policy ranked by
         (tier_rank, effective_date or date.min, policy_number).
      2. Strictly ONE winning policy per linked_medallion across all derived_policy values
         (logging any cross-policy medallion collisions).
      3. Unmatched policies (linked_medallion == "") NEVER win active status, but are
         deduplicated per base_policy for accurate unmatched_in_force_count metrics.
      4. Tracks any unrecognized status outside configured active tiers and known inactive statuses.
    """
    matched_by_base: dict[str, tuple[tuple[int, date, str], dict]] = {}
    unmatched_by_base: dict[str, tuple[tuple[int, date, str], dict]] = {}
    unrecognized_raw: dict[str, str] = {}

    for cand in candidates:
        pno = (cand["policy_number"] or "").strip().upper()
        bpol = (cand["base_policy"] or "").strip().upper() or extract_hereford_base_policy(pno)
        raw_status = (cand.get("status") or "").strip()
        norm_status = normalize_liability_status(raw_status)
        if not norm_status:
            continue

        tier_rank = rank_map.get(norm_status, 0)
        if tier_rank <= 0:
            if norm_status not in known_inactive_statuses:
                unrecognized_raw.setdefault(norm_status, raw_status)
            continue

        rank_key = (tier_rank, cand.get("effective_date") or date.min, pno)
        cand_enriched = {
            **cand,
            "policy_number": pno,
            "base_policy": bpol,
            "tier_rank": tier_rank,
        }
        linked_med = (cand.get("linked_medallion") or "").strip().upper()
        if linked_med:
            prev = matched_by_base.get(bpol)
            if prev is None or rank_key > prev[0]:
                matched_by_base[bpol] = (rank_key, cand_enriched)
        else:
            prev_u = unmatched_by_base.get(bpol)
            if prev_u is None or rank_key > prev_u[0]:
                unmatched_by_base[bpol] = (rank_key, cand_enriched)

    # Second pass: enforce strictly ONE winning active policy per linked medallion
    winning_by_med: dict[str, tuple[tuple[int, date, str], dict]] = {}
    medallion_collisions: list[dict] = []
    for _bpol in sorted(matched_by_base.keys()):
        rank_key, cand = matched_by_base[_bpol]
        med = cand["linked_medallion"]
        prev = winning_by_med.get(med)
        if prev is None:
            winning_by_med[med] = (rank_key, cand)
            continue
        prev_key, prev_cand = prev
        if rank_key > prev_key:
            medallion_collisions.append(
                {
                    "medallion_no": med,
                    "winner_policy": cand["policy_number"],
                    "winner_status": cand["status"],
                    "winner_tier_rank": cand["tier_rank"],
                    "displaced_policy": prev_cand["policy_number"],
                    "displaced_status": prev_cand["status"],
                    "displaced_tier_rank": prev_cand["tier_rank"],
                }
            )
            winning_by_med[med] = (rank_key, cand)
        else:
            medallion_collisions.append(
                {
                    "medallion_no": med,
                    "winner_policy": prev_cand["policy_number"],
                    "winner_status": prev_cand["status"],
                    "winner_tier_rank": prev_cand["tier_rank"],
                    "displaced_policy": cand["policy_number"],
                    "displaced_status": cand["status"],
                    "displaced_tier_rank": cand["tier_rank"],
                }
            )

    winning_policies: dict[str, dict] = {
        cand["policy_number"]: cand for _rk, cand in winning_by_med.values()
    }
    winning_bases: set[str] = {cand["base_policy"] for cand in winning_policies.values()}
    winning_medallions: set[str] = set(winning_by_med.keys())
    unmatched_winning_by_base: dict[str, dict] = {
        bpol: cand for bpol, (_rk, cand) in unmatched_by_base.items()
    }
    unrecognized_statuses = sorted(unrecognized_raw.values(), key=lambda s: s.lower())

    return {
        "winning_policies": winning_policies,
        "winning_bases": winning_bases,
        "winning_medallions": winning_medallions,
        "unmatched_winning_by_base": unmatched_winning_by_base,
        "medallion_collisions": medallion_collisions,
        "unrecognized_statuses": unrecognized_statuses,
    }


def select_hereford_winning_policies(
    candidates: list[dict],
    *,
    rank_map: dict[str, int],
) -> dict:
    return select_carrier_winning_policies(
        candidates,
        rank_map=rank_map,
        known_inactive_statuses=KNOWN_INACTIVE_HEREFORD_STATUSES,
    )


def select_atic_winning_policies(
    candidates: list[dict],
    *,
    rank_map: dict[str, int],
) -> dict:
    return select_carrier_winning_policies(
        candidates,
        rank_map=rank_map,
        known_inactive_statuses=KNOWN_INACTIVE_ATIC_STATUSES,
    )


def recompute_hereford_active_policies(
    *,
    cfg: InsuranceSettings | None = None,
    actor=None,
    dry_run: bool = False,
    write_audit: bool = True,
) -> dict:
    """
    Re-evaluate `is_active` strictly across `carrier="HEREFORD"` non-blank-status
    LiabilityPolicy rows using InsuranceSettings tier rules and active pos_mirror links.

    Guarantees:
      - Scopes evaluation strictly to `carrier="HEREFORD"` rows (leaving `carrier="ATIC"`
        and `carrier="OTHER"` active rows completely untouched unless superseded on the
        exact same derived_policy or medallion_no by a winning active Hereford policy).
      - Keeps unmatched (`linked_med == ""`) Hereford rows `is_active=False`.
      - Enforces at most ONE active LiabilityPolicy per derived_policy AND per medallion_no.
    """
    settings_obj = cfg or InsuranceSettings.get_solo()
    rank_map = settings_obj.get_hereford_tier_rank_map()

    try:
        pos_maps = load_active_pos_liability_policy_maps()
    except DatabaseError:
        return {
            "skipped": True,
            "reason": "pos_mirror unavailable",
            "dry_run": dry_run,
            "evaluated_hereford": 0,
            "active_hereford": 0,
            "activated": 0,
            "deactivated": 0,
            "legacy_deactivated": 0,
            "preserved_blank_status": 0,
            "preserved_other_carrier": 0,
            "unchanged": 0,
            "medallion_collisions": [],
            "unrecognized_statuses": [],
        }

    all_policies = list(LiabilityPolicy.objects.all())
    hereford_rows: list[LiabilityPolicy] = []
    non_hereford_or_blank_rows: list[LiabilityPolicy] = []
    candidates: list[dict] = []
    linked_med_by_pno: dict[str, str] = {}

    for pol in all_policies:
        if pol.carrier == LiabilityPolicy.Carrier.HEREFORD and (pol.status or "").strip():
            hereford_rows.append(pol)
            pno = pol.policy_number.upper()
            bpol = pol.derived_policy.upper() or extract_hereford_base_policy(pno)
            linked_med = resolve_liability_linked_medallion(pno, bpol, pos_maps)
            linked_med_by_pno[pno] = linked_med
            candidates.append(
                {
                    "policy_number": pno,
                    "base_policy": bpol,
                    "linked_medallion": linked_med,
                    "status": pol.status,
                    "effective_date": pol.effective_date,
                    "annual_premium": pol.annual_premium,
                }
            )
        else:
            non_hereford_or_blank_rows.append(pol)

    selection = select_hereford_winning_policies(candidates, rank_map=rank_map)
    winning_policies = selection["winning_policies"]
    winning_bases = selection["winning_bases"]
    winning_medallions = selection["winning_medallions"]

    now_ts = timezone.now()
    to_update: list[LiabilityPolicy] = []
    activated_list: list[str] = []
    deactivated_list: list[str] = []
    legacy_deactivated_list: list[str] = []
    preserved_blank_active = 0
    preserved_other_carrier = 0
    unchanged = 0

    for pol in hereford_rows:
        pno = pol.policy_number.upper()
        should_be_active = pno in winning_policies
        linked_med = linked_med_by_pno.get(pno, "")
        was_active = bool(pol.is_active)
        if was_active != should_be_active or pol.medallion_no != linked_med:
            if not was_active and should_be_active:
                activated_list.append(pno)
            elif was_active and not should_be_active:
                deactivated_list.append(pno)
            pol.is_active = should_be_active
            pol.medallion_no = linked_med
            pol.updated_at = now_ts
            to_update.append(pol)
        else:
            unchanged += 1

    for pol in non_hereford_or_blank_rows:
        if not pol.is_active:
            unchanged += 1
            continue
        bpol = pol.derived_policy.upper()
        med_u = (pol.medallion_no or "").strip().upper()
        superseded = (bpol in winning_bases) or (bool(med_u) and med_u in winning_medallions)
        if superseded:
            legacy_deactivated_list.append(pol.policy_number.upper())
            pol.is_active = False
            pol.updated_at = now_ts
            to_update.append(pol)
        else:
            if not (pol.status or "").strip():
                preserved_blank_active += 1
            if pol.carrier != LiabilityPolicy.Carrier.HEREFORD:
                preserved_other_carrier += 1
            unchanged += 1

    if not dry_run:
        with transaction.atomic():
            if to_update:
                LiabilityPolicy.objects.bulk_update(
                    to_update,
                    fields=["medallion_no", "is_active", "updated_at"],
                    batch_size=2000,
                )
            if write_audit and (to_update or selection["medallion_collisions"]):
                AuditLog.objects.create(
                    actor=actor,
                    module="insurance_finance",
                    record_id="hereford_active_recompute",
                    action="HEREFORD_ACTIVE_POLICIES_RECOMPUTED",
                    diff_json={
                        "evaluated_hereford": len(hereford_rows),
                        "active_hereford": len(winning_policies),
                        "activated": len(activated_list),
                        "deactivated": len(deactivated_list),
                        "legacy_deactivated": len(legacy_deactivated_list),
                        "preserved_blank_status": preserved_blank_active,
                        "preserved_other_carrier": preserved_other_carrier,
                        "activated_sample": activated_list[:25],
                        "deactivated_sample": deactivated_list[:25],
                        "legacy_deactivated_sample": legacy_deactivated_list[:25],
                        "medallion_collisions": selection["medallion_collisions"][:25],
                        "unrecognized_statuses": selection["unrecognized_statuses"],
                    },
                )
            transaction.on_commit(invalidate_insurance_cache)

    return {
        "skipped": False,
        "dry_run": dry_run,
        "evaluated_hereford": len(hereford_rows),
        "active_hereford": len(winning_policies),
        "activated": len(activated_list),
        "deactivated": len(deactivated_list),
        "legacy_deactivated": len(legacy_deactivated_list),
        "preserved_blank_status": preserved_blank_active,
        "preserved_other_carrier": preserved_other_carrier,
        "unchanged": unchanged,
        "activated_policies": activated_list,
        "deactivated_policies": deactivated_list,
        "legacy_deactivated_policies": legacy_deactivated_list,
        "medallion_collisions": selection["medallion_collisions"],
        "unrecognized_statuses": selection["unrecognized_statuses"],
    }


def recompute_atic_active_policies(
    *,
    cfg: InsuranceSettings | None = None,
    actor=None,
    dry_run: bool = False,
    write_audit: bool = True,
) -> dict:
    """
    Re-evaluate `is_active` strictly across `carrier="ATIC"` non-blank-status
    LiabilityPolicy rows using InsuranceSettings ATIC tier rules and active pos_mirror links.

    Uses <= 4 bulk SQL queries (excluding optional AuditLog / get_solo):
      1. PosMedallion values_list (inside load_active_pos_liability_policy_maps)
      2. MedallionInsuranceLink values_list (inside load_active_pos_liability_policy_maps)
      3. LiabilityPolicy.objects.all()
      4. LiabilityPolicy.objects.bulk_update() (when changed & not dry_run)

    Guarantees:
      - Never touches `carrier="HEREFORD"` or `carrier="OTHER"` active rows unless superseded
        on the exact same derived_policy or medallion_no by a winning active ATIC policy.
      - Never deactivates active blank-status ATIC rows absent from QMB001's Policy_Data.xlsx
        (e.g. C105420 / 2M34 under another broker code) unless superseded on the same
        derived_policy or medallion_no.
      - Deactivates explicit inactive ATIC rows (TERMINATED/CANCELLED/CANCELED/EXPIRED) and
        keeps unmatched (`linked_med == ""`) ATIC rows strictly `is_active=False`.
    """
    settings_obj = cfg or InsuranceSettings.get_solo()
    rank_map = settings_obj.get_atic_tier_rank_map()

    try:
        pos_maps = load_active_pos_liability_policy_maps()
    except DatabaseError:
        return {
            "skipped": True,
            "reason": "pos_mirror unavailable",
            "dry_run": dry_run,
            "evaluated_atic": 0,
            "active_atic": 0,
            "activated": 0,
            "deactivated": 0,
            "legacy_deactivated": 0,
            "preserved_blank_status": 0,
            "preserved_other_carrier": 0,
            "unchanged": 0,
            "medallion_collisions": [],
            "unrecognized_statuses": [],
        }

    all_policies = list(LiabilityPolicy.objects.all())
    atic_rows: list[LiabilityPolicy] = []
    other_or_blank_rows: list[LiabilityPolicy] = []
    candidates: list[dict] = []
    linked_med_by_pno: dict[str, str] = {}

    for pol in all_policies:
        if pol.carrier == LiabilityPolicy.Carrier.ATIC and (pol.status or "").strip():
            atic_rows.append(pol)
            pno = pol.policy_number.upper()
            bpol = pol.derived_policy.upper() or normalize_derived_policy(pno)
            linked_med = resolve_liability_linked_medallion(pno, bpol, pos_maps)
            linked_med_by_pno[pno] = linked_med
            candidates.append(
                {
                    "policy_number": pno,
                    "base_policy": bpol,
                    "linked_medallion": linked_med,
                    "status": pol.status,
                    "effective_date": pol.effective_date,
                    "annual_premium": pol.annual_premium,
                }
            )
        else:
            other_or_blank_rows.append(pol)

    selection = select_atic_winning_policies(candidates, rank_map=rank_map)
    winning_policies = selection["winning_policies"]
    winning_bases = selection["winning_bases"]
    winning_medallions = selection["winning_medallions"]

    now_ts = timezone.now()
    to_update: list[LiabilityPolicy] = []
    activated_list: list[str] = []
    deactivated_list: list[str] = []
    legacy_deactivated_list: list[str] = []
    preserved_blank_active = 0
    preserved_other_carrier = 0
    unchanged = 0

    for pol in atic_rows:
        pno = pol.policy_number.upper()
        should_be_active = pno in winning_policies
        linked_med = linked_med_by_pno.get(pno, "")
        was_active = bool(pol.is_active)
        if was_active != should_be_active or pol.medallion_no != linked_med:
            if not was_active and should_be_active:
                activated_list.append(pno)
            elif was_active and not should_be_active:
                deactivated_list.append(pno)
            pol.is_active = should_be_active
            pol.medallion_no = linked_med
            pol.updated_at = now_ts
            to_update.append(pol)
        else:
            unchanged += 1

    for pol in other_or_blank_rows:
        if not pol.is_active:
            unchanged += 1
            continue
        bpol = pol.derived_policy.upper()
        med_u = (pol.medallion_no or "").strip().upper()
        superseded = (bpol in winning_bases) or (bool(med_u) and med_u in winning_medallions)
        if superseded:
            legacy_deactivated_list.append(pol.policy_number.upper())
            pol.is_active = False
            pol.updated_at = now_ts
            to_update.append(pol)
        else:
            if not (pol.status or "").strip():
                preserved_blank_active += 1
            if pol.carrier != LiabilityPolicy.Carrier.ATIC:
                preserved_other_carrier += 1
            unchanged += 1

    if not dry_run:
        with transaction.atomic():
            if to_update:
                LiabilityPolicy.objects.bulk_update(
                    to_update,
                    fields=["medallion_no", "is_active", "updated_at"],
                    batch_size=2000,
                )
            if write_audit and (to_update or selection["medallion_collisions"]):
                AuditLog.objects.create(
                    actor=actor,
                    module="insurance_finance",
                    record_id="atic_active_recompute",
                    action="ATIC_ACTIVE_POLICIES_RECOMPUTED",
                    diff_json={
                        "evaluated_atic": len(atic_rows),
                        "active_atic": len(winning_policies),
                        "activated": len(activated_list),
                        "deactivated": len(deactivated_list),
                        "legacy_deactivated": len(legacy_deactivated_list),
                        "preserved_blank_status": preserved_blank_active,
                        "preserved_other_carrier": preserved_other_carrier,
                        "activated_sample": activated_list[:25],
                        "deactivated_sample": deactivated_list[:25],
                        "legacy_deactivated_sample": legacy_deactivated_list[:25],
                        "medallion_collisions": selection["medallion_collisions"][:25],
                        "unrecognized_statuses": selection["unrecognized_statuses"],
                    },
                )
            transaction.on_commit(invalidate_insurance_cache)

    return {
        "skipped": False,
        "dry_run": dry_run,
        "evaluated_atic": len(atic_rows),
        "active_atic": len(winning_policies),
        "activated": len(activated_list),
        "deactivated": len(deactivated_list),
        "legacy_deactivated": len(legacy_deactivated_list),
        "preserved_blank_status": preserved_blank_active,
        "preserved_other_carrier": preserved_other_carrier,
        "unchanged": unchanged,
        "activated_policies": activated_list,
        "deactivated_policies": deactivated_list,
        "legacy_deactivated_policies": legacy_deactivated_list,
        "medallion_collisions": selection["medallion_collisions"],
        "unrecognized_statuses": selection["unrecognized_statuses"],
    }


def get_latest_hereford_import_run() -> HerefordImportRun | None:
    """Cached single-row lookup of the latest HerefordImportRun (0 warm queries even when None)."""
    wrapped = cached_call(
        CACHE_NS_INSURANCE,
        "latest_hereford_import_run_v2",
        lambda: {"run": HerefordImportRun.objects.first()},
        timeout=600,
    )
    return wrapped.get("run")


def get_latest_atic_import_run() -> AticImportRun | None:
    """Cached single-row lookup of the latest AticImportRun (0 warm queries even when None)."""
    wrapped = cached_call(
        CACHE_NS_INSURANCE,
        "latest_atic_import_run",
        lambda: {"run": AticImportRun.objects.first()},
        timeout=600,
    )
    return wrapped.get("run")


# ============================================================================
# 3. Liability Financials Summary (Finance-Gated)
# ============================================================================

def compute_liability_summary(
    cfg: InsuranceSettings | None = None,
    *,
    lease_type_filter: str = "",
    flag_filter: str = "",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Compute fleet Liability Insurance totals, commission-adjusted net per-car monthly cost
    (for C-Suite Run-Rate P&L), per-policy carrier surcharge vs. billed QML surcharges,
    and active fleet coverage gaps.
    """
    is_default = (
        cfg is None
        and not lease_type_filter
        and not flag_filter
        and not query
        and bekmans_maps is None
    )
    if is_default:
        return cached_call(
            CACHE_NS_INSURANCE,
            "liability_summary_default",
            lambda: _compute_liability_summary_uncached(),
            timeout=600,
        )
    return _compute_liability_summary_uncached(
        cfg=cfg,
        lease_type_filter=lease_type_filter,
        flag_filter=flag_filter,
        query=query,
        bekmans_maps=bekmans_maps,
    )


def _compute_liability_summary_uncached(
    cfg: InsuranceSettings | None = None,
    *,
    lease_type_filter: str = "",
    flag_filter: str = "",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    settings_obj = cfg or InsuranceSettings.get_solo()
    maps = bekmans_maps or _load_bekmans_insurance_maps()
    compiled_keywords = compile_bekmans_keyword_patterns(
        settings_obj.get_bekmans_surcharge_keywords()
    )

    # Surcharges are read from Bekman's Primary driver `pos_note` (not Fleet 2.0 MedallionSurcharge).
    note_by_med = maps["combined_note_by_med"]
    link_by_med = maps["link_by_med"]
    billed_weekly_by_med: dict[str, Decimal] = {}
    parsed_note_by_med: dict[str, dict] = {}
    for med, raw_note in note_by_med.items():
        if raw_note:
            parsed = parse_bekmans_surcharge_note(
                raw_note, _compiled_keywords=compiled_keywords
            )
            parsed_note_by_med[med] = parsed
            if parsed["total_weekly"] > ZERO:
                billed_weekly_by_med[med] = parsed["total_weekly"]

    active_policies = list(LiabilityPolicy.objects.filter(is_active=True))
    med_by_derived = maps["med_by_derived_liab"]
    lt_by_med = maps["lease_type_by_med"]
    hire_date_by_med = maps.get("hire_date_by_med", {})
    drivers_by_med = maps.get("drivers_by_med", {})
    reasons_by_med = _load_valid_surcharge_reasons_by_med(
        drivers_by_med,
        has_live_mirror=bool(maps.get("has_live_mirror")),
    )

    rows: list[dict] = []
    total_annual = ZERO
    priced_total_annual = ZERO
    priced_active_count = 0
    pending_premium_count = 0
    total_carrier_surcharge_annual = ZERO
    total_unrecovered_surcharge_annual = ZERO
    total_no_reason_surcharge_annual = ZERO
    surcharged_count = 0
    carrier_surcharged_any_count = 0
    under_billed_count = 0
    no_reason_count = 0
    covered_meds: set[str] = set()
    covered_derived: set[str] = set()
    hereford_rank_map = settings_obj.get_hereford_tier_rank_map()
    atic_rank_map = settings_obj.get_atic_tier_rank_map()

    for pol in active_policies:
        derived = pol.derived_policy.upper()
        covered_derived.add(derived)
        resolved_med = med_by_derived.get(derived) or pol.medallion_no.upper()
        if resolved_med:
            covered_meds.add(resolved_med)
        resolved_lt = pol.lease_type or (lt_by_med.get(resolved_med, "") if resolved_med else "")
        med_hire_date = hire_date_by_med.get(resolved_med) if resolved_med else None
        has_longevity, hire_date_et, longevity_anchor = resolve_medallion_longevity(
            med_hire_date,
            effective_date=pol.effective_date,
        )
        regular_rate = pol.resolve_regular_rate(
            settings_obj,
            lease_type_override=resolved_lt,
            has_longevity=has_longevity,
        )
        is_premium_pending = pol.annual_premium is None
        if is_premium_pending:
            premium = ZERO
            pending_premium_count += 1
            carrier_surcharge_annual = ZERO
            carrier_surcharge_weekly = ZERO
        else:
            premium = _q2(pol.annual_premium)
            priced_active_count += 1
            priced_total_annual += premium
            carrier_surcharge_annual = _q2(premium - regular_rate)
            carrier_surcharge_weekly = (
                _q2(carrier_surcharge_annual / FIFTY_TWO) if carrier_surcharge_annual > ZERO else ZERO
            )

        lnk = link_by_med.get(resolved_med) if resolved_med else None
        surcharge_exempt = bool(lnk and lnk.surcharge_exempt)
        surcharge_exempt_note = (lnk.surcharge_exempt_note or "") if lnk else ""
        billed_wk = _q2(billed_weekly_by_med.get(resolved_med, ZERO)) if resolved_med else ZERO
        billed_yr = _q2(billed_wk * FIFTY_TWO)
        gap_annual = _q2(carrier_surcharge_annual - billed_yr) if carrier_surcharge_annual > ZERO else ZERO
        is_surcharged = bool(not is_premium_pending and carrier_surcharge_annual > Decimal("100.00"))
        is_surcharged_any = bool(not is_premium_pending and carrier_surcharge_annual > ZERO)
        is_under_billed = bool(
            not is_premium_pending
            and not surcharge_exempt
            and carrier_surcharge_annual > billed_yr + Decimal("52.00")
        )
        active_reasons = reasons_by_med.get(resolved_med, []) if resolved_med else []
        has_reason = bool(active_reasons)
        surcharged_no_reason = bool(
            is_surcharged_any and not has_reason and not surcharge_exempt
        )

        total_annual += premium
        if carrier_surcharge_annual > ZERO:
            total_carrier_surcharge_annual += carrier_surcharge_annual
            carrier_surcharged_any_count += 1
        if is_surcharged:
            surcharged_count += 1
        if is_under_billed:
            under_billed_count += 1
            total_unrecovered_surcharge_annual += max(ZERO, gap_annual)
        if surcharged_no_reason:
            no_reason_count += 1
            total_no_reason_surcharge_annual += carrier_surcharge_annual

        status_badge = get_liability_status_badge(pol.status)
        active_rank_map = (
            atic_rank_map
            if pol.carrier == LiabilityPolicy.Carrier.ATIC
            else hereford_rank_map
        )
        status_tier_rank = active_rank_map.get(normalize_liability_status(pol.status), 0)

        rows.append(
            {
                "obj": pol,
                "id": pol.pk,
                "carrier": pol.carrier,
                "carrier_label": pol.get_carrier_display(),
                "derived_policy": derived,
                "policy_number": pol.policy_number,
                "medallion_no": resolved_med,
                "insured_name": pol.insured_name,
                "status": pol.status,
                "status_tier_rank": status_tier_rank,
                "status_badge": status_badge,
                "is_premium_pending": is_premium_pending,
                "lease_type": resolved_lt,
                "effective_date": pol.effective_date,
                "expiration_date": pol.expiration_date,
                "hire_date": hire_date_et,
                "has_longevity": has_longevity,
                "longevity_anchor": longevity_anchor,
                "is_rate_overridden": pol.regular_rate_override is not None,
                "drivers": drivers_by_med.get(resolved_med, []) if resolved_med else [],
                "annual_premium": premium,
                "regular_rate": regular_rate,
                "carrier_surcharge_annual": carrier_surcharge_annual,
                "carrier_surcharge_weekly": carrier_surcharge_weekly,
                "billed_weekly": billed_wk,
                "billed_annual": billed_yr,
                "raw_bekmans_note": note_by_med.get(resolved_med, "") if resolved_med else "",
                "parsed_bekmans_note": parsed_note_by_med.get(resolved_med) if resolved_med else None,
                "gap_annual": gap_annual,
                "is_surcharged": is_surcharged,
                "is_surcharged_any": is_surcharged_any,
                "is_under_billed": is_under_billed,
                "active_reasons": active_reasons,
                "has_reason": has_reason,
                "surcharged_no_reason": surcharged_no_reason,
                "surcharge_exempt": surcharge_exempt,
                "surcharge_exempt_note": surcharge_exempt_note,
                "statement_as_of": pol.statement_as_of,
                "notes": pol.notes,
            }
        )

    active_count = len(active_policies)
    total_annual = _q2(total_annual)
    priced_total_annual = _q2(priced_total_annual)
    net_factor = settings_obj.net_factor
    total_annual_net = _q2(total_annual * net_factor)
    # Exclude unpriced (annual_premium=None) policies from BOTH numerator and denominator
    # of avg_annual_premium & C-Suite monthly_net_per_car so pending rating locks do not distort fleet averages.
    if priced_active_count > 0:
        raw_avg_annual = priced_total_annual / Decimal(priced_active_count)
        avg_annual_premium = _q2(raw_avg_annual)
        avg_monthly_gross = _q2(raw_avg_annual / TWELVE)
        avg_annual_net = _q2(raw_avg_annual * net_factor)
        monthly_net_per_car = _q4((raw_avg_annual * net_factor) / TWELVE)
    else:
        avg_annual_premium = ZERO
        avg_monthly_gross = ZERO
        avg_annual_net = ZERO
        monthly_net_per_car = Decimal("0.0000")

    # Identify active fleet medallions missing a Liability policy
    fleet_meds = sorted(maps["active_pos_meds"].keys() or maps["link_by_med"].keys())
    missing_liability_meds: list[str] = []
    for med in fleet_meds:
        pol_cands = maps.get("liab_policy_candidates_by_med", {}).get(med, [])
        if med not in covered_meds and not any(c in covered_derived for c in pol_cands):
            missing_liability_meds.append(med)

    # Fleet-wide Surcharges Collected from Drivers (Bekman's Primary `pos_note`) vs. Carrier Surcharges
    collection_universe = set(fleet_meds) | covered_meds
    total_driver_surcharge_weekly = ZERO
    driver_surcharged_count = 0
    for med in collection_universe:
        wk = billed_weekly_by_med.get(med, ZERO)
        if wk > ZERO:
            total_driver_surcharge_weekly += wk
            driver_surcharged_count += 1
    total_driver_surcharge_weekly = _q2(total_driver_surcharge_weekly)
    total_driver_surcharge_annual = _q2(total_driver_surcharge_weekly * FIFTY_TWO)

    total_carrier_surcharge_annual = _q2(total_carrier_surcharge_annual)
    total_carrier_surcharge_weekly = (
        _q2(total_carrier_surcharge_annual / FIFTY_TWO)
        if total_carrier_surcharge_annual > ZERO
        else ZERO
    )
    net_surcharge_recovery_annual = _q2(
        total_driver_surcharge_annual - total_carrier_surcharge_annual
    )
    net_surcharge_recovery_weekly = _q2(
        total_driver_surcharge_weekly - total_carrier_surcharge_weekly
    )
    if total_carrier_surcharge_annual > ZERO:
        surcharge_recovery_pct = round(
            float((total_driver_surcharge_annual / total_carrier_surcharge_annual) * HUNDRED),
            1,
        )
    elif total_driver_surcharge_annual > ZERO:
        surcharge_recovery_pct = 100.0
    else:
        surcharge_recovery_pct = 0.0
    surcharge_recovery_bar_pct = min(100.0, max(0.0, surcharge_recovery_pct))

    # Apply UI filters
    filtered = rows
    lt_f = normalize_lease_type(lease_type_filter) if lease_type_filter else ""
    if lt_f:
        filtered = [r for r in filtered if r["lease_type"] == lt_f]
    ff = (flag_filter or "").strip().lower()
    if ff == "surcharged":
        filtered = [r for r in filtered if r["is_surcharged"]]
    elif ff == "under_billed":
        filtered = [r for r in filtered if r["is_under_billed"]]
    elif ff == "no_reason":
        filtered = [r for r in filtered if r["surcharged_no_reason"]]
    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["derived_policy"].lower()
            or q_low in r["policy_number"].lower()
            or q_low in r["insured_name"].lower()
            or any(q_low in (d["name"].lower() + " " + d["hack"].lower()) for d in r["drivers"])
            or any(
                q_low in (sr.reason_label.lower() + " " + sr.reason_note.lower() + " " + sr.driver_name.lower())
                for sr in r["active_reasons"]
            )
        ]

    flagged_no_reason_rows = [r for r in rows if r["surcharged_no_reason"]]
    if lt_f:
        flagged_no_reason_rows = [r for r in flagged_no_reason_rows if r["lease_type"] == lt_f]
    if q_low:
        flagged_no_reason_rows = [
            r
            for r in flagged_no_reason_rows
            if q_low in r["medallion_no"].lower()
            or q_low in r["derived_policy"].lower()
            or q_low in r["policy_number"].lower()
            or q_low in r["insured_name"].lower()
            or any(q_low in (d["name"].lower() + " " + d["hack"].lower()) for d in r["drivers"])
        ]

    return {
        "active_count": active_count,
        "priced_active_count": priced_active_count,
        "pending_premium_count": pending_premium_count,
        "total_annual_premium": total_annual,
        "total_annual_net": total_annual_net,
        "avg_annual_premium": avg_annual_premium,
        "avg_monthly_gross": avg_monthly_gross,
        "broker_commission_pct": Decimal(settings_obj.broker_commission_pct),
        "net_factor": net_factor,
        "avg_annual_net": avg_annual_net,
        "monthly_net_per_car": monthly_net_per_car,
        "surcharged_count": surcharged_count,
        "carrier_surcharged_any_count": carrier_surcharged_any_count,
        "under_billed_count": under_billed_count,
        "no_reason_count": no_reason_count,
        "total_carrier_surcharge_annual": total_carrier_surcharge_annual,
        "total_carrier_surcharge_weekly": total_carrier_surcharge_weekly,
        "total_driver_surcharge_weekly": total_driver_surcharge_weekly,
        "total_driver_surcharge_annual": total_driver_surcharge_annual,
        "driver_surcharged_count": driver_surcharged_count,
        "net_surcharge_recovery_annual": net_surcharge_recovery_annual,
        "net_surcharge_recovery_weekly": net_surcharge_recovery_weekly,
        "surcharge_recovery_pct": surcharge_recovery_pct,
        "surcharge_recovery_bar_pct": surcharge_recovery_bar_pct,
        "total_unrecovered_surcharge_annual": _q2(total_unrecovered_surcharge_annual),
        "total_no_reason_surcharge_annual": _q2(total_no_reason_surcharge_annual),
        "missing_liability_medallions": missing_liability_meds,
        "missing_liability_count": len(missing_liability_meds),
        "rows": filtered,
        "flagged_no_reason_rows": flagged_no_reason_rows,
        "all_rows_count": active_count,
    }


# ============================================================================
# 4. Workers' Comp Summary & Due Tracker (Finance-Gated)
# ============================================================================

def compute_wc_summary(
    *,
    filter_mode: str = "all",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Compute active Workers' Comp policies, per-medallion cost allocation, active fleet
    medallions missing a WC policy, and open WC Due / Pending Cancellations.
    """
    is_default = (
        (filter_mode or "all").strip().lower() == "all"
        and not query
        and bekmans_maps is None
    )
    if is_default:
        return cached_call(
            CACHE_NS_INSURANCE,
            "wc_summary_default",
            lambda: _compute_wc_summary_uncached(),
            timeout=600,
        )
    return _compute_wc_summary_uncached(
        filter_mode=filter_mode,
        query=query,
        bekmans_maps=bekmans_maps,
    )


def evaluate_wc_compliance(
    *,
    has_wc_policy: bool,
    lease_type: str | None,
    active_driver_count: int,
    wc_exempt_approved: bool,
) -> dict:
    """
    Evaluate Workers' Comp compliance for an active medallion:
    - COVERED: has an active WC policy.
    - EXEMPT_APPROVED: Admin-approved exemption, lease_type == MOD, active_driver_count <= 1.
    - EXEMPTION_VIOLATION: Admin-approved exemption BUT >=2 active drivers or lease_type != MOD.
    - EXEMPT_ELIGIBLE: lease_type == MOD and active_driver_count == 1 (needs Admin approval).
    - MISSING_WC: no WC policy and not eligible/approved.
    """
    lt = normalize_lease_type(lease_type)
    if has_wc_policy:
        return {
            "status": "COVERED",
            "label": "Covered",
            "is_compliant": True,
            "is_missing": False,
            "is_violation": False,
            "reason": "",
        }
    if wc_exempt_approved:
        if lt == "MOD" and active_driver_count <= 1:
            return {
                "status": "EXEMPT_APPROVED",
                "label": "MOD 1-Driver Exempt",
                "is_compliant": True,
                "is_missing": False,
                "is_violation": False,
                "reason": "",
            }
        if lt != "MOD":
            reason = f"Lease type changed from MOD ({lt or 'Unknown'})"
        else:
            reason = f"MOD WC Exemption Violated: {active_driver_count} active drivers (max 1)"
        return {
            "status": "EXEMPTION_VIOLATION",
            "label": "Exemption Violated",
            "is_compliant": False,
            "is_missing": True,
            "is_violation": True,
            "reason": reason,
        }
    if lt == "MOD" and active_driver_count == 1:
        return {
            "status": "EXEMPT_ELIGIBLE",
            "label": "Exempt Eligible (Needs Approval)",
            "is_compliant": False,
            "is_missing": True,
            "is_violation": False,
            "reason": "1 active driver on MOD lease — awaiting Admin approval",
        }
    return {
        "status": "MISSING_WC",
        "label": "Missing WC Policy",
        "is_compliant": False,
        "is_missing": True,
        "is_violation": False,
        "reason": "",
    }


def _compute_wc_summary_uncached(
    *,
    filter_mode: str = "all",
    query: str = "",
    bekmans_maps: dict | None = None,
) -> dict:
    maps = bekmans_maps or _load_bekmans_insurance_maps()
    active_policies = list(WorkersCompPolicy.objects.filter(is_active=True))
    wc_policy_by_num = {p.policy_number.upper(): p for p in active_policies}

    # Anchor fleet medallions: active PosMedallion rows (or MedallionInsuranceLink if mirror empty)
    fleet_meds = sorted(maps["active_pos_meds"].keys() or maps["link_by_med"].keys())
    meds_by_wc_pol: dict[str, list[str]] = defaultdict(list)
    resolved_wc_pol_no_by_med: dict[str, str] = {}
    allocation_rows: list[dict] = []
    missing_wc_meds: list[str] = []
    exempt_approved_meds: list[str] = []
    exempt_eligible_meds: list[str] = []
    violation_meds: list[str] = []

    for med in fleet_meds:
        wc_cands = maps.get("wc_policy_candidates_by_med", {}).get(med, [])
        wc_pol = None
        matched_pol_no = ""
        for cand in wc_cands:
            if cand in wc_policy_by_num:
                wc_pol = wc_policy_by_num[cand]
                matched_pol_no = cand
                break
        if wc_pol is not None:
            resolved_wc_pol_no_by_med[med] = matched_pol_no
            meds_by_wc_pol[wc_pol.policy_number.upper()].append(med)
        else:
            resolved_wc_pol_no_by_med[med] = wc_cands[0] if wc_cands else ""

        lnk = maps["link_by_med"].get(med)
        lease_type = maps["lease_type_by_med"].get(med, "")
        drivers_list = maps.get("drivers_by_med", {}).get(med, [])
        active_driver_count = len(drivers_list)
        wc_exempt_approved = bool(lnk and lnk.wc_exempt_approved)
        comp = evaluate_wc_compliance(
            has_wc_policy=(wc_pol is not None),
            lease_type=lease_type,
            active_driver_count=active_driver_count,
            wc_exempt_approved=wc_exempt_approved,
        )
        if comp["is_missing"]:
            missing_wc_meds.append(med)
        if comp["status"] == "EXEMPT_APPROVED":
            exempt_approved_meds.append(med)
        elif comp["status"] == "EXEMPT_ELIGIBLE":
            exempt_eligible_meds.append(med)
        elif comp["status"] == "EXEMPTION_VIOLATION":
            violation_meds.append(med)

    policy_rows: list[dict] = []
    total_wc_annual = ZERO
    price_per_med_by_pol: dict[str, Decimal] = {}

    for pol in active_policies:
        pnum = pol.policy_number.upper()
        linked_meds = meds_by_wc_pol.get(pnum, [])
        med_count = len(linked_meds) or (pol.medallion_count_override or 0)
        prem = _q2(pol.annual_premium)
        total_wc_annual += prem
        price_per_med = _q2(prem / Decimal(med_count)) if med_count > 0 else ZERO
        price_per_med_by_pol[pnum] = price_per_med
        policy_rows.append(
            {
                "obj": pol,
                "id": pol.pk,
                "policy_number": pnum,
                "insured_name": pol.insured_name,
                "managing_co": pol.managing_co,
                "effective_date": pol.effective_date,
                "pay_plan": pol.pay_plan,
                "payment_schedule_mode": pol.payment_schedule_mode,
                "payment_schedule_label": pol.get_payment_schedule_mode_display(),
                "fixed_payment_amount": pol.fixed_payment_amount,
                "annual_premium": prem,
                "linked_medallion_count": med_count,
                "linked_medallions": linked_meds,
                "price_per_medallion": price_per_med,
                "notes": pol.notes,
            }
        )

    for med in fleet_meds:
        pol_no = resolved_wc_pol_no_by_med.get(med, "")
        wc_pol = wc_policy_by_num.get(pol_no) if pol_no else None
        pm = maps["active_pos_meds"].get(med)
        lnk = maps["link_by_med"].get(med)
        lease_type = maps["lease_type_by_med"].get(med, "")
        drivers_list = maps.get("drivers_by_med", {}).get(med, [])
        active_driver_count = len(drivers_list)
        wc_exempt_approved = bool(lnk and lnk.wc_exempt_approved)
        comp = evaluate_wc_compliance(
            has_wc_policy=(wc_pol is not None),
            lease_type=lease_type,
            active_driver_count=active_driver_count,
            wc_exempt_approved=wc_exempt_approved,
        )
        allocation_rows.append(
            {
                "medallion_no": med,
                "owner_name": (pm.owner_name or "").strip() if pm else "",
                "lease_type": lease_type,
                "active_driver_count": active_driver_count,
                "drivers": drivers_list,
                "wc_policy_no": pol_no,
                "wc_policy": wc_pol,
                "insured_name": wc_pol.insured_name if wc_pol else "",
                "price_per_medallion": price_per_med_by_pol.get(pol_no, ZERO) if wc_pol else ZERO,
                "is_missing": comp["is_missing"],
                "wc_compliance_status": comp["status"],
                "wc_compliance_label": comp["label"],
                "wc_compliance_reason": comp["reason"],
                "is_exempt_approved": comp["status"] == "EXEMPT_APPROVED",
                "is_exempt_eligible": comp["status"] == "EXEMPT_ELIGIBLE",
                "is_exemption_violation": comp["is_violation"],
                "wc_exempt_approved": wc_exempt_approved,
                "wc_exempt_approved_at": lnk.wc_exempt_approved_at if lnk else None,
                "wc_exempt_notes": lnk.wc_exempt_notes if lnk else "",
            }
        )

    total_wc_annual = _q2(total_wc_annual)
    linked_medallions_count = sum(len(v) for v in meds_by_wc_pol.values())
    if linked_medallions_count == 0:
        linked_medallions_count = sum(r["linked_medallion_count"] for r in policy_rows)

    avg_per_med_annual = (
        _q2(total_wc_annual / Decimal(linked_medallions_count))
        if linked_medallions_count > 0
        else ZERO
    )
    avg_per_med_monthly = _q2(avg_per_med_annual / TWELVE) if avg_per_med_annual > ZERO else ZERO

    # Open WC Due, Cancellations & Batch Invoice Board
    from apps.insurance.wc_batches import (
        BATCH_TOLERANCE_HIGH,
        BATCH_TOLERANCE_LOW,
        DEFAULT_ELENITSA_WEEKLY_AMOUNT,
        compute_wc_batch_target,
        is_default_fixed_weekly_policy,
        next_semi_monthly_date,
    )

    today = eastern_today()
    cfg = InsuranceSettings.get_solo()
    target_info = compute_wc_batch_target(cfg, policies=active_policies)
    open_due_qs = list(
        WorkersCompDueItem.objects.filter(is_resolved=False).select_related("batch")
    )
    resolved_due_count = WorkersCompDueItem.objects.filter(is_resolved=True).count()
    due_rows: list[dict] = []
    total_asof_due = ZERO
    pending_cancellations_count = 0
    unmatched_medallions_count = 0

    for item in open_due_qs:
        has_cancel = bool(item.can_date or (item.can_pend or "").strip())
        linked_med = item.medallion_no
        if not linked_med:
            meds_on_pol = meds_by_wc_pol.get(item.policy_number.upper(), [])
            if len(meds_on_pol) == 1:
                linked_med = meds_on_pol[0]
            elif len(meds_on_pol) > 1:
                linked_med = f"{meds_on_pol[0]} (+{len(meds_on_pol) - 1})"
        eff_due = item.due_date_override or item.get_computed_due_date(as_of=today)
        eff_pay = _q2(item.effective_pay_amount)
        pol_obj = wc_policy_by_num.get(item.policy_number.upper())
        is_fixed_weekly = bool(
            (item.batch and item.batch.batch_type == WcPaymentBatch.BatchType.FIXED_WEEKLY)
            or (
                pol_obj is not None
                and pol_obj.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
            )
            or is_default_fixed_weekly_policy(item.policy_number, item.insured_name)
        )
        is_excluded = bool(
            item.is_excluded
            or (item.batch and item.batch.batch_type == WcPaymentBatch.BatchType.EXCLUDED)
        )
        if not is_excluded:
            total_asof_due += _q2(item.asof_due_amt)
            if has_cancel:
                pending_cancellations_count += 1
            if not is_fixed_weekly and not linked_med:
                unmatched_medallions_count += 1

        pay_dt = item.batch.pay_date if item.batch else None
        is_late_risk = bool(
            item.batch
            and item.batch.batch_type == WcPaymentBatch.BatchType.SCHEDULED
            and pay_dt is not None
            and eff_due is not None
            and pay_dt > eff_due
        )
        fixed_wk_amt = (
            _q2(pol_obj.fixed_payment_amount)
            if (pol_obj and pol_obj.fixed_payment_amount and pol_obj.fixed_payment_amount > ZERO)
            else DEFAULT_ELENITSA_WEEKLY_AMOUNT
        )
        est_weeks = (
            round(float(item.pol_total_due) / float(fixed_wk_amt), 1)
            if is_fixed_weekly and fixed_wk_amt > ZERO and item.pol_total_due > ZERO
            else None
        )

        due_rows.append(
            {
                "obj": item,
                "id": item.pk,
                "batch_id": item.batch_id,
                "batch_name": item.batch.name if item.batch else "",
                "batch_type": item.batch.batch_type if item.batch else "",
                "policy_number": item.policy_number,
                "managing_co": item.managing_co,
                "medallion_no": linked_med,
                "medallion_match_source": item.medallion_match_source,
                "is_unmatched": not bool(linked_med),
                "insured_name": item.insured_name,
                "pay_plan": item.pay_plan,
                "eff_date": item.eff_date,
                "pol_annual": _q2(item.pol_annual),
                "paid_amt": _q2(item.paid_amt),
                "asof_due_amt": _q2(item.asof_due_amt),
                "effective_pay_amount": eff_pay,
                "pay_amount_override": item.pay_amount_override,
                "pol_total_due": _q2(item.pol_total_due),
                "can_date": item.can_date,
                "can_reason": item.can_reason,
                "can_pend": item.can_pend,
                "has_cancel": has_cancel,
                "last_inst_due_dt": item.last_inst_due_dt,
                "next_inst_due_dt": item.next_inst_due_dt,
                "computed_due_date": item.get_computed_due_date(as_of=today),
                "due_date_override": item.due_date_override,
                "effective_due_date": eff_due,
                "is_late_risk": is_late_risk,
                "is_fixed_weekly": is_fixed_weekly,
                "fixed_payment_amount": fixed_wk_amt,
                "est_weeks_remaining": est_weeks,
                "is_excluded": is_excluded,
                "excluded_reason": item.excluded_reason,
                "asof_date": item.asof_date,
            }
        )

    due_rows.sort(
        key=lambda r: (
            0 if r["has_cancel"] else 1,
            r["can_date"] or date(2099, 12, 31),
            r["effective_due_date"] or date(2099, 12, 31),
            r["policy_number"],
        )
    )

    # Apply UI filters to policies, allocations, and due items
    q_low = (query or "").strip().lower()
    filtered_policies = policy_rows
    filtered_allocations = allocation_rows
    filtered_due = due_rows

    f_mode = (filter_mode or "").strip().lower()
    if f_mode == "missing_wc":
        filtered_allocations = [r for r in filtered_allocations if r["is_missing"]]
    elif f_mode == "exempt":
        filtered_allocations = [
            r
            for r in filtered_allocations
            if r["is_exempt_approved"] or r["is_exempt_eligible"] or r["is_exemption_violation"]
        ]
    elif f_mode == "violation":
        filtered_allocations = [r for r in filtered_allocations if r["is_exemption_violation"]]

    if q_low:
        filtered_policies = [
            r
            for r in filtered_policies
            if q_low in r["policy_number"].lower()
            or q_low in r["insured_name"].lower()
            or q_low in (r.get("managing_co") or "").lower()
            or any(q_low in m.lower() for m in r["linked_medallions"])
        ]
        filtered_allocations = [
            r
            for r in filtered_allocations
            if q_low in r["medallion_no"].lower()
            or q_low in r["wc_policy_no"].lower()
            or q_low in r["owner_name"].lower()
            or q_low in r["insured_name"].lower()
            or q_low in r["wc_compliance_label"].lower()
        ]
        filtered_due = [
            r
            for r in filtered_due
            if q_low in r["policy_number"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["insured_name"].lower()
            or q_low in r["managing_co"].lower()
            or q_low in r["can_reason"].lower()
        ]

    # Build grouped Batch Invoice Board from filtered_due
    draft_batches = list(
        WcPaymentBatch.objects.filter(status=WcPaymentBatch.Status.DRAFT).order_by(
            "sort_order", "pay_date", "id"
        )
    )
    paid_batches_qs = list(
        WcPaymentBatch.objects.filter(status=WcPaymentBatch.Status.PAID)
        .select_related("paid_by")
        .annotate(item_count=Count("items"))
        .order_by("-paid_at", "-id")[:10]
    )

    rows_by_batch_id: dict[int, list[dict]] = defaultdict(list)
    unassigned_rows: list[dict] = []
    fixed_weekly_rows: list[dict] = []
    excluded_rows: list[dict] = []

    for r in filtered_due:
        if r["is_excluded"]:
            excluded_rows.append(r)
        elif r["is_fixed_weekly"]:
            fixed_weekly_rows.append(r)
        elif r["batch_id"] is not None:
            rows_by_batch_id[r["batch_id"]].append(r)
        else:
            unassigned_rows.append(r)

    asap_batches: list[dict] = []
    scheduled_batches: list[dict] = []
    deferred_rows: list[dict] = []
    draft_batch_choices: list[dict] = []

    for b in draft_batches:
        if b.batch_type in (
            WcPaymentBatch.BatchType.ASAP,
            WcPaymentBatch.BatchType.SCHEDULED,
            WcPaymentBatch.BatchType.DEFERRED,
        ):
            draft_batch_choices.append({"id": b.pk, "name": b.name, "pay_date": b.pay_date})
        b_items = rows_by_batch_id.get(b.pk, [])
        if b.batch_type == WcPaymentBatch.BatchType.ASAP:
            b_items.sort(
                key=lambda e: (
                    0 if e["has_cancel"] else 1,
                    e["can_date"] or date(2099, 12, 31),
                    e["effective_due_date"] or date(2099, 12, 31),
                    e["policy_number"],
                )
            )
            if b_items or not q_low:
                asap_batches.append(
                    {
                        "id": b.pk,
                        "name": b.name,
                        "pay_date": b.pay_date,
                        "target_amount": b.target_amount,
                        "items": b_items,
                        "total": _q2(sum((e["effective_pay_amount"] for e in b_items), ZERO)),
                        "unmatched_count": sum(1 for e in b_items if e["is_unmatched"]),
                        "late_risk_count": 0,
                    }
                )
        elif b.batch_type == WcPaymentBatch.BatchType.SCHEDULED:
            b_items.sort(
                key=lambda e: (
                    e["effective_due_date"] or date(2099, 12, 31),
                    e["policy_number"],
                )
            )
            if b_items or not q_low:
                b_total = _q2(sum((e["effective_pay_amount"] for e in b_items), ZERO))
                b_target = _q2(b.target_amount) if b.target_amount else target_info["effective_target"]
                b_low = _q2(b_target * BATCH_TOLERANCE_LOW)
                b_high = _q2(b_target * BATCH_TOLERANCE_HIGH)
                pct_of_target = (
                    round(float((b_total / b_target) * Decimal("100")), 1)
                    if b_target > ZERO
                    else 100.0
                )
                scheduled_batches.append(
                    {
                        "id": b.pk,
                        "name": b.name,
                        "pay_date": b.pay_date,
                        "target_amount": b_target,
                        "items": b_items,
                        "total": b_total,
                        "pct_of_target": pct_of_target,
                        "variance_pct": round(pct_of_target - 100.0, 1),
                        "within_tolerance": bool(b_low <= b_total <= b_high) if b_target > ZERO else True,
                        "unmatched_count": sum(1 for e in b_items if e["is_unmatched"]),
                        "late_risk_count": sum(1 for e in b_items if e["is_late_risk"]),
                    }
                )
        elif b.batch_type == WcPaymentBatch.BatchType.DEFERRED:
            b_items.sort(
                key=lambda e: (
                    e["effective_due_date"] or date(2099, 12, 31),
                    e["policy_number"],
                )
            )
            deferred_rows.extend(b_items)

    batch_board = {
        "target_info": target_info,
        "default_start_pay_date": next_semi_monthly_date(today),
        "asap_batches": asap_batches,
        "scheduled_batches": scheduled_batches,
        "deferred_items": deferred_rows,
        "deferred_total": _q2(sum((e["effective_pay_amount"] for e in deferred_rows), ZERO)),
        "unassigned_items": unassigned_rows,
        "fixed_weekly_items": fixed_weekly_rows,
        "fixed_weekly_total_asof": _q2(sum((e["asof_due_amt"] for e in fixed_weekly_rows), ZERO)),
        "excluded_items": excluded_rows,
        "excluded_total_asof": _q2(sum((e["asof_due_amt"] for e in excluded_rows), ZERO)),
        "paid_batches": paid_batches_qs,
        "draft_batch_choices": draft_batch_choices,
        "unmatched_count": unmatched_medallions_count,
    }

    exemption_violation_rows = [r for r in allocation_rows if r["is_exemption_violation"]]
    active_open_due_count = sum(1 for r in due_rows if not r["is_excluded"])

    return {
        "active_count": len(active_policies),
        "total_wc_annual": total_wc_annual,
        "linked_medallions_count": linked_medallions_count,
        "fleet_medallions_count": len(fleet_meds),
        "missing_wc_medallions": missing_wc_meds,
        "missing_wc_count": len(missing_wc_meds),
        "exempt_approved_count": len(exempt_approved_meds),
        "exempt_eligible_count": len(exempt_eligible_meds),
        "exemption_violation_count": len(violation_meds),
        "exemption_violation_rows": exemption_violation_rows,
        "avg_per_medallion_annual": avg_per_med_annual,
        "avg_per_medallion_monthly": avg_per_med_monthly,
        "open_due_count": active_open_due_count,
        "resolved_due_count": resolved_due_count,
        "total_asof_due": _q2(total_asof_due),
        "pending_cancellations_count": pending_cancellations_count,
        "unmatched_medallions_count": unmatched_medallions_count,
        "policy_rows": filtered_policies,
        "allocation_rows": filtered_allocations,
        "due_rows": [r for r in filtered_due if not r["is_excluded"]],
        "batch_board": batch_board,
    }


def get_wc_exemption_violation_summary() -> dict:
    """
    Lightweight query helper returning active medallions with an approved MOD 1-driver WC
    exemption that are currently in violation (>=2 active drivers or lease_type != MOD).
    """
    try:
        approved_links = list(
            MedallionInsuranceLink.objects.filter(wc_exempt_approved=True).values(
                "medallion_no", "wc_policy_no", "lease_type"
            )
        )
        if not approved_links:
            return {"violation_count": 0, "violated_medallions": []}

        approved_meds = {lnk["medallion_no"].strip().upper(): lnk for lnk in approved_links if lnk["medallion_no"]}
        med_list = list(approved_meds.keys())
        active_wc_nums = set(
            WorkersCompPolicy.objects.filter(is_active=True).values_list("policy_number", flat=True)
        )
        active_wc_nums = {p.upper() for p in active_wc_nums if p}

        pos_med_map: dict[str, str] = {}
        try:
            with transaction.atomic():
                for m_no, wp_no in (
                    PosMedallion.objects.filter(
                        medallion_no__in=med_list, status__iexact="ACTIVE"
                    )
                    .order_by("medallion_no", "-taxi_id")
                    .values_list("medallion_no", "wcomp_policy")
                ):
                    mk = (m_no or "").strip().upper()
                    if mk and mk not in pos_med_map:
                        pos_med_map[mk] = (wp_no or "").strip().upper()
        except DatabaseError:
            pos_med_map = {}

        driver_hacks_by_med: dict[str, set[str]] = defaultdict(set)
        try:
            with transaction.atomic():
                for m_no, hk in PosDriverLeaseCard.objects.filter(
                    medallion_no__in=med_list
                ).values_list("medallion_no", "hack_license"):
                    mk = (m_no or "").strip().upper()
                    if mk:
                        driver_hacks_by_med[mk].add(_norm_hack(hk) or str(len(driver_hacks_by_med[mk])))
        except DatabaseError:
            pass

        lease_type_by_med: dict[str, str] = {}
        try:
            with transaction.atomic():
                for m_no, hk, lt_txt in (
                    PosDriver.objects.filter(
                        medallion_no__in=med_list, status_id__in=(0, 1)
                    )
                    .order_by("status_id", "-driver_id")
                    .values_list("medallion_no", "hack_license", "lease_type_txt")
                ):
                    mk = (m_no or "").strip().upper()
                    if not mk:
                        continue
                    if mk not in driver_hacks_by_med:
                        driver_hacks_by_med[mk].add(_norm_hack(hk) or str(len(driver_hacks_by_med[mk])))
                    if mk not in lease_type_by_med and lt_txt:
                        lease_type_by_med[mk] = normalize_lease_type(lt_txt)
        except DatabaseError:
            pass

        violated: list[dict] = []
        for med, lnk in sorted(approved_meds.items()):
            if pos_med_map and med not in pos_med_map:
                continue
            pm_wc = pos_med_map.get(med, "")
            lnk_wc = (lnk["wc_policy_no"] or "").strip().upper()
            has_wc = bool((pm_wc and pm_wc in active_wc_nums) or (lnk_wc and lnk_wc in active_wc_nums))
            lt = lease_type_by_med.get(med) or normalize_lease_type(lnk["lease_type"])
            drv_cnt = len(driver_hacks_by_med.get(med, set()))
            comp = evaluate_wc_compliance(
                has_wc_policy=has_wc,
                lease_type=lt,
                active_driver_count=drv_cnt,
                wc_exempt_approved=True,
            )
            if comp["is_violation"]:
                violated.append(
                    {
                        "medallion_no": med,
                        "active_driver_count": drv_cnt,
                        "lease_type": lt,
                        "reason": comp["reason"],
                    }
                )
        return {"violation_count": len(violated), "violated_medallions": violated}
    except Exception:  # noqa: BLE001
        return {"violation_count": 0, "violated_medallions": []}


# ============================================================================
# 5. Medallion-First Surcharges Board (Operations-Safe — Zero Finance Secrets)
# ============================================================================

_NON_CARRIER_NOTE_RE = re.compile(
    r"(?:\bMANAGER\b|2\s*OR\s*3\s*DRIV\w*|2\+\s*DRIV\w*|MULTI[- ]?DRIV\w*|\bNO\s+WC\b)",
    re.IGNORECASE,
)


def _build_surcharge_medallion_board_base(
    today: date,
    *,
    bekmans_maps: dict | None = None,
) -> dict:
    """Uncached builder for the Medallion-First Surcharges dataset driven by Bekman's Primary driver notes."""
    settings_obj = InsuranceSettings.get_solo()
    compiled_keywords = compile_bekmans_keyword_patterns(
        settings_obj.get_bekmans_surcharge_keywords()
    )
    maps = bekmans_maps or _load_bekmans_insurance_maps()

    # Map active liability policies cleanly (carrier surcharge ONLY — never expose fleet financials)
    liab_by_derived: dict[str, LiabilityPolicy] = {}
    liab_by_med: dict[str, LiabilityPolicy] = {}
    for lp in LiabilityPolicy.objects.filter(is_active=True):
        liab_by_derived[lp.derived_policy.upper()] = lp
        if lp.medallion_no:
            liab_by_med[lp.medallion_no.upper()] = lp

    active_pos_meds = maps["active_pos_meds"]
    link_by_med = maps["link_by_med"]
    base_universe = set(active_pos_meds.keys()) if active_pos_meds else set(link_by_med.keys())
    universe = sorted(base_universe)

    drivers_by_med = maps["drivers_by_med"]
    lt_by_med = maps["lease_type_by_med"]
    note_by_med = maps["combined_note_by_med"]
    hire_date_by_med = maps.get("hire_date_by_med", {})
    reasons_by_med = _load_valid_surcharge_reasons_by_med(
        drivers_by_med,
        has_live_mirror=bool(maps.get("has_live_mirror")),
    )
    reason_options = settings_obj.get_surcharge_reason_options()

    # Phase 2 cross-linked signals (zero N+1 bulk queries)
    open_ddc_meds: set[str] = set()
    open_ddc_hacks: set[str] = set()
    for d_med, d_hack in (
        DdcComplianceItem.objects.exclude(
            status__in=[
                DdcComplianceItem.Status.COMPLETED,
                DdcComplianceItem.Status.DOES_NOT_DRIVE,
            ]
        ).values_list("medallion_no", "driver_hack")
    ):
        if d_med:
            open_ddc_meds.add(d_med.upper())
        if d_hack:
            open_ddc_hacks.add(normalize_hack_license(d_hack))

    blocked_hacks: set[str] = {
        normalize_hack_license(h)
        for h in NotApprovedDriver.objects.exclude(
            disposition=NotApprovedDriver.Disposition.REINSTATED
        ).values_list("driver_hack", flat=True)
        if h
    }

    acc_counts_by_hack: dict[str, int] = {
        normalize_hack_license(r["driver_hack"]): int(r["cnt"])
        for r in AccidentRecord.objects.exclude(driver_hack="")
        .values("driver_hack")
        .annotate(cnt=Count("id"))
    }
    watch_new_hacks: set[str] = set()
    for w_hack, w_base in DriverWatchListEntry.objects.exclude(
        status__in=[DriverWatchListEntry.Status.REMOVED, DriverWatchListEntry.Status.CLEARED]
    ).values_list("driver_hack", "baseline_accidents"):
        hk = normalize_hack_license(w_hack)
        if hk and acc_counts_by_hack.get(hk, 0) > int(w_base or 0):
            watch_new_hacks.add(hk)

    all_rows: list[dict] = []
    kpis = {
        "active_fleet": len(base_universe),
        "carrier_surcharged": 0,
        "bekmans_surcharged": 0,
        "qml_surcharged": 0,
        "under_charged_count": 0,
        "under_charged_gap_annual": ZERO,
        "should_not_count": 0,
        "no_reason_count": 0,
        "admin_exempt_count": 0,
    }

    for med in universe:
        is_active_med = med in base_universe
        lease_type = lt_by_med.get(med, "")
        drivers = drivers_by_med.get(med, [])
        current_hacks_on_med = {d["hack"] for d in drivers if d.get("hack")}
        lnk = link_by_med.get(med)
        pm = active_pos_meds.get(med)

        pol_cands = maps.get("liab_policy_candidates_by_med", {}).get(med, [])
        liab_pol = None
        for cand in pol_cands:
            if cand in liab_by_derived:
                liab_pol = liab_by_derived[cand]
                break
        if liab_pol is None:
            liab_pol = liab_by_med.get(med)
        if liab_pol is not None:
            canonical_lts = ("DOV", "WKLY", "MANAGER", "MOD")
            eff_lt = (
                lease_type
                if lease_type in canonical_lts
                else (liab_pol.lease_type or lease_type)
            )
            has_longevity, hire_date_et, longevity_anchor = resolve_medallion_longevity(
                hire_date_by_med.get(med),
                effective_date=liab_pol.effective_date,
                fallback_as_of=today,
            )
            regular_rate = liab_pol.resolve_regular_rate(
                settings_obj,
                lease_type_override=eff_lt,
                has_longevity=has_longevity,
            )
            is_premium_pending = liab_pol.annual_premium is None
            annual_premium = (
                _q2(liab_pol.annual_premium) if not is_premium_pending else None
            )
            carrier_surcharge_annual = (
                max(ZERO, _q2(annual_premium - regular_rate))
                if not is_premium_pending and annual_premium is not None
                else ZERO
            )
            effective_date = liab_pol.effective_date
            is_rate_overridden = liab_pol.regular_rate_override is not None
            liability_status_badge = get_liability_status_badge(liab_pol.status)
            insured_name = (liab_pol.insured_name or "").strip() or (
                (pm.owner_name or "").strip() if pm else ""
            )
        else:
            eff_lt = lease_type
            has_longevity, hire_date_et, longevity_anchor = resolve_medallion_longevity(
                hire_date_by_med.get(med),
                effective_date=None,
                fallback_as_of=today,
            )
            regular_rate = None
            is_premium_pending = False
            annual_premium = None
            carrier_surcharge_annual = ZERO
            effective_date = None
            is_rate_overridden = False
            liability_status_badge = None
            insured_name = (pm.owner_name or "").strip() if pm else ""
        carrier_surcharge_weekly = (
            _q2(carrier_surcharge_annual / FIFTY_TWO) if carrier_surcharge_annual > ZERO else ZERO
        )

        # Bekman's Primary driver `pos_note` is the source of truth for active QML surcharges
        raw_note = note_by_med.get(med, "")
        parsed_note = parse_bekmans_surcharge_note(
            raw_note, _compiled_keywords=compiled_keywords
        )
        bekmans_weekly = parsed_note["total_weekly"]
        bekmans_annual = _q2(bekmans_weekly * FIFTY_TWO)
        bekmans_note_sources = maps.get("note_sources_by_med", {}).get(med, [])
        gap_annual = (
            _q2(carrier_surcharge_annual - bekmans_annual)
            if carrier_surcharge_annual > ZERO
            else ZERO
        )

        staff_notes = (lnk.staff_notes or "").strip() if lnk else ""
        surcharge_exempt = bool(lnk and lnk.surcharge_exempt)
        surcharge_exempt_note = (lnk.surcharge_exempt_note or "").strip() if lnk else ""
        surcharge_exempt_at = lnk.surcharge_exempt_at if lnk else None
        active_reasons = reasons_by_med.get(med, [])
        has_reason = bool(active_reasons)
        surcharged_no_reason = bool(
            carrier_surcharge_annual > ZERO and not has_reason and not surcharge_exempt
        )

        # Compare Carrier Surcharge vs Bekman's Primary Driver Note Surcharge
        under_charged = bool(
            not surcharge_exempt and carrier_surcharge_annual > bekmans_annual + Decimal("52.00")
        )
        under_charged_gap = (
            max(ZERO, _q2(carrier_surcharge_annual - bekmans_annual)) if under_charged else ZERO
        )

        has_non_carrier_note = bool(_NON_CARRIER_NOTE_RE.search(raw_note))
        should_not_be_surcharged = bool(
            not surcharge_exempt
            and bekmans_weekly > ZERO
            and carrier_surcharge_annual <= Decimal("100.00")
            and not has_non_carrier_note
        )

        if surcharge_exempt:
            cross_check_status = "ADMIN_EXEMPT"
        elif carrier_surcharge_annual > Decimal("100.00") and bekmans_weekly > ZERO:
            if under_charged:
                cross_check_status = "UNDER_CHARGED"
            else:
                cross_check_status = "MATCHED"
        elif carrier_surcharge_annual > Decimal("100.00") and bekmans_weekly == ZERO:
            cross_check_status = "UNDER_CHARGED"
        elif bekmans_weekly > ZERO:
            cross_check_status = "SHOULD_NOT_SURCHARGE" if should_not_be_surcharged else "BEKMANS_ONLY"
        else:
            cross_check_status = "NONE"

        # Roll up KPIs
        if carrier_surcharge_annual > Decimal("100.00"):
            kpis["carrier_surcharged"] += 1
        if bekmans_weekly > ZERO:
            kpis["bekmans_surcharged"] += 1
            kpis["qml_surcharged"] += 1
        if under_charged:
            kpis["under_charged_count"] += 1
            kpis["under_charged_gap_annual"] = _q2(kpis["under_charged_gap_annual"] + under_charged_gap)
        if should_not_be_surcharged:
            kpis["should_not_count"] += 1
        if surcharged_no_reason:
            kpis["no_reason_count"] += 1
        if surcharge_exempt:
            kpis["admin_exempt_count"] += 1

        liab_policy_no = (
            (liab_pol.policy_number if liab_pol else "")
            or maps.get("liab_policy_no_by_med", {}).get(med, "")
        )
        derived_liab_pol = (
            (liab_pol.derived_policy if liab_pol else "")
            or (
                maps.get("liab_policy_candidates_by_med", {}).get(med, [""])[0]
                if maps.get("liab_policy_candidates_by_med", {}).get(med)
                else ""
            )
        )

        all_rows.append(
            {
                "medallion_no": med,
                "is_active_med": is_active_med,
                "lease_type": eff_lt,
                "insured_name": insured_name,
                "effective_date": effective_date,
                "hire_date": hire_date_et,
                "has_longevity": has_longevity,
                "longevity_anchor": longevity_anchor,
                "is_rate_overridden": is_rate_overridden,
                "annual_premium": annual_premium,
                "is_premium_pending": is_premium_pending,
                "liability_status_badge": liability_status_badge,
                "regular_rate": regular_rate,
                "liability_policy_no": liab_policy_no,
                "derived_liability_policy": derived_liab_pol,
                "drivers": drivers,
                "carrier_surcharge_annual": carrier_surcharge_annual,
                "carrier_surcharge_weekly": carrier_surcharge_weekly,
                "qml_weekly": bekmans_weekly,
                "qml_annual": bekmans_annual,
                "raw_bekmans_note": raw_note,
                "parsed_bekmans_note": parsed_note,
                "bekmans_note_sources": bekmans_note_sources,
                "bekmans_weekly": bekmans_weekly,
                "bekmans_annual": bekmans_annual,
                "gap_annual": gap_annual,
                "cross_check_status": cross_check_status,
                "under_charged": under_charged,
                "under_charged_gap": under_charged_gap,
                "should_not_be_surcharged": should_not_be_surcharged,
                "active_reasons": active_reasons,
                "has_reason": has_reason,
                "surcharged_no_reason": surcharged_no_reason,
                "staff_notes": staff_notes,
                "surcharge_exempt": surcharge_exempt,
                "surcharge_exempt_note": surcharge_exempt_note,
                "surcharge_exempt_at": surcharge_exempt_at,
                "has_open_ddc": bool(
                    med in open_ddc_meds or bool(current_hacks_on_med & open_ddc_hacks)
                ),
                "has_not_approved_driver": bool(current_hacks_on_med & blocked_hacks),
                "has_watch_list_new_accidents": bool(current_hacks_on_med & watch_new_hacks),
            }
        )

    return {
        "all_rows": all_rows,
        "kpis": kpis,
        "today": today,
        "reason_options": reason_options,
    }


def build_surcharge_medallion_board(
    *,
    filter_mode: str = "all",
    lease_type_filter: str = "",
    query: str = "",
    as_of: date | None = None,
    bekmans_maps: dict | None = None,
) -> dict:
    """
    Build the Medallion-First Surcharges board for /ops/insurance/.
    Unfiltered base dataset is version-cached for 600s under `insurance`;
    `filter_mode`, `lease_type_filter`, and `query` slice cleanly in memory.
    NOTE: Strictly omits broker commission %, net per-car cost, total fleet liability spend, and WC spend.
    """
    today = as_of or eastern_today()
    if bekmans_maps is None:
        base = cached_call(
            CACHE_NS_INSURANCE,
            f"surcharge_board:{today.isoformat()}",
            lambda: _build_surcharge_medallion_board_base(today),
            timeout=600,
        )
    else:
        base = _build_surcharge_medallion_board_base(today, bekmans_maps=bekmans_maps)

    all_rows = base["all_rows"]
    kpis = base["kpis"]
    today = base["today"]
    reason_options = base.get("reason_options") or InsuranceSettings.get_solo().get_surcharge_reason_options()

    mode = (filter_mode or "all").strip().lower()
    if mode == "active":
        filtered = [r for r in all_rows if r["bekmans_weekly"] > ZERO]
    elif mode == "under_charged":
        filtered = [r for r in all_rows if r["under_charged"]]
    elif mode == "should_not":
        filtered = [r for r in all_rows if r["should_not_be_surcharged"]]
    elif mode == "no_reason":
        filtered = [r for r in all_rows if r["surcharged_no_reason"]]
    elif mode == "admin_exempt":
        filtered = [r for r in all_rows if r["surcharge_exempt"]]
    else:
        filtered = all_rows

    lt_f = normalize_lease_type(lease_type_filter) if lease_type_filter else ""
    if lt_f:
        filtered = [r for r in filtered if r["lease_type"] == lt_f]

    q_low = (query or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["medallion_no"].lower()
            or q_low in r["lease_type"].lower()
            or q_low in (r.get("insured_name") or "").lower()
            or q_low in r.get("liability_policy_no", "").lower()
            or q_low in r.get("derived_liability_policy", "").lower()
            or q_low in r["raw_bekmans_note"].lower()
            or q_low in r["staff_notes"].lower()
            or q_low in r["surcharge_exempt_note"].lower()
            or any(
                q_low in (sr.reason_label.lower() + " " + sr.reason_note.lower() + " " + sr.driver_name.lower() + " " + sr.driver_hack.lower())
                for sr in r.get("active_reasons", [])
            )
            or any(q_low in (d["name"].lower() + " " + d["hack"].lower()) for d in r["drivers"])
        ]

    return {
        "rows": filtered,
        "kpis": kpis,
        "filter_mode": mode,
        "lease_type_filter": lt_f,
        "today": today,
        "reason_options": reason_options,
    }


def get_medallion_drawer_context(medallion_no: str) -> dict:
    """Return focused medallion surcharge detail for the slide-over drawer/modal."""
    med = (medallion_no or "").strip().upper()
    board = build_surcharge_medallion_board(filter_mode="all", query=med)
    row = next((r for r in board["rows"] if r["medallion_no"] == med), None)
    if row is None:
        # Ad-hoc medallion not currently in active universe
        lnk = MedallionInsuranceLink.objects.filter(medallion_no=med).first()
        active_reasons = list(
            SurchargeReason.objects.filter(medallion_no=med, is_active=True).order_by(
                "scope", "driver_name", "id"
            )
        )
        row = {
            "medallion_no": med,
            "is_active_med": False,
            "lease_type": lnk.lease_type if lnk else "",
            "insured_name": "",
            "effective_date": None,
            "hire_date": None,
            "has_longevity": True,
            "longevity_anchor": eastern_today(),
            "is_rate_overridden": False,
            "annual_premium": None,
            "is_premium_pending": False,
            "liability_status_badge": None,
            "regular_rate": None,
            "liability_policy_no": lnk.liability_policy_no if lnk else "",
            "derived_liability_policy": lnk.liability_policy_no if lnk else "",
            "drivers": [],
            "carrier_surcharge_annual": ZERO,
            "carrier_surcharge_weekly": ZERO,
            "qml_weekly": ZERO,
            "qml_annual": ZERO,
            "raw_bekmans_note": (lnk.bekmans_lease_note if lnk else ""),
            "parsed_bekmans_note": parse_bekmans_surcharge_note(lnk.bekmans_lease_note if lnk else ""),
            "bekmans_note_sources": [],
            "bekmans_weekly": ZERO,
            "bekmans_annual": ZERO,
            "gap_annual": ZERO,
            "cross_check_status": "NONE",
            "under_charged": False,
            "under_charged_gap": ZERO,
            "should_not_be_surcharged": False,
            "active_reasons": active_reasons,
            "has_reason": bool(active_reasons),
            "surcharged_no_reason": False,
            "staff_notes": (lnk.staff_notes or "").strip() if lnk else "",
            "surcharge_exempt": bool(lnk and lnk.surcharge_exempt),
            "surcharge_exempt_note": (lnk.surcharge_exempt_note or "").strip() if lnk else "",
            "surcharge_exempt_at": lnk.surcharge_exempt_at if lnk else None,
            "has_open_ddc": False,
            "has_not_approved_driver": False,
            "has_watch_list_new_accidents": False,
        }
    return {
        "row": row,
        "board": board,
        "reason_options": board["reason_options"],
        "reason_choices": MedallionSurcharge.REASON_CHOICES,
        "today_iso": eastern_today().isoformat(),
    }


# ============================================================================
# 6. Phase 2 Services: DDC, Not Approved Drivers, Accidents & Peter's Watch List
# ============================================================================

def _load_active_driver_lookup_by_hack() -> dict[str, dict]:
    """
    Bulk-load live Bekman's driver metadata keyed by normalized hack_license using lightweight
    values_list() queries (no full model instantiation, 0 savepoints in production autocommit).
    `is_active_in_fleet` is True when the driver appears on an active PosDriverLeaseCard
    OR as an active PosDriver (status_id IN (0, 1)) attached to an active PosMedallion.
    """
    active_med_set: set[str] = set()
    driver_rows: list[tuple] = []
    lc_rows: list[tuple] = []

    def _fetch_all():
        meds = list(PosMedallion.objects.active().values_list("medallion_no", flat=True))
        drvs = list(
            PosDriver.objects.all()
            .order_by("status_id", "-driver_id")
            .values_list(
                "hack_license",
                "first_name",
                "last_name",
                "nickname",
                "cell_phone",
                "home_phone",
                "medallion_no",
                "status_id",
            )
        )
        lcs = list(
            PosDriverLeaseCard.objects.all()
            .order_by("status_id", "medallion_no")
            .values_list("hack_license", "medallion_no", "driver_name", "status_id")
        )
        return meds, drvs, lcs

    if connection.in_atomic_block:
        try:
            with transaction.atomic():
                meds_raw, driver_rows, lc_rows = _fetch_all()
                active_med_set = {m.strip().upper() for m in meds_raw if m}
        except DatabaseError:
            for fn_name in ("meds", "drvs", "lcs"):
                try:
                    with transaction.atomic():
                        if fn_name == "meds":
                            active_med_set = {
                                m.strip().upper()
                                for m in PosMedallion.objects.active().values_list("medallion_no", flat=True)
                                if m
                            }
                        elif fn_name == "drvs":
                            driver_rows = list(
                                PosDriver.objects.all()
                                .order_by("status_id", "-driver_id")
                                .values_list(
                                    "hack_license",
                                    "first_name",
                                    "last_name",
                                    "nickname",
                                    "cell_phone",
                                    "home_phone",
                                    "medallion_no",
                                    "status_id",
                                )
                            )
                        else:
                            lc_rows = list(
                                PosDriverLeaseCard.objects.all()
                                .order_by("status_id", "medallion_no")
                                .values_list("hack_license", "medallion_no", "driver_name", "status_id")
                            )
                except DatabaseError:
                    pass
    else:
        try:
            active_med_set = {
                m.strip().upper()
                for m in PosMedallion.objects.active().values_list("medallion_no", flat=True)
                if m
            }
        except DatabaseError:
            pass
        try:
            driver_rows = list(
                PosDriver.objects.all()
                .order_by("status_id", "-driver_id")
                .values_list(
                    "hack_license",
                    "first_name",
                    "last_name",
                    "nickname",
                    "cell_phone",
                    "home_phone",
                    "medallion_no",
                    "status_id",
                )
            )
        except DatabaseError:
            pass
        try:
            lc_rows = list(
                PosDriverLeaseCard.objects.all()
                .order_by("status_id", "medallion_no")
                .values_list("hack_license", "medallion_no", "driver_name", "status_id")
            )
        except DatabaseError:
            pass

    info: dict[str, dict] = {}
    for hack_lic, fn, ln, nick, cell, home, med_raw, status_id in driver_rows:
        hk = normalize_hack_license(hack_lic)
        if not hk or hk in info:
            continue
        med = (med_raw or "").strip().upper()
        is_active = bool(status_id in (0, 1) and med and (not active_med_set or med in active_med_set))
        full_name = " ".join(p for p in ((fn or "").strip(), (ln or "").strip()) if p)
        info[hk] = {
            "hack": hk,
            "name": full_name or (nick or "").strip(),
            "phone": (cell or home or "").strip(),
            "medallions": [med] if (is_active and med) else [],
            "primary_medallion": med if is_active else "",
            "last_medallion": med,
            "is_active_in_fleet": is_active,
            "role": "Primary" if status_id == 0 else ("Secondary" if status_id == 1 else "Inactive"),
        }

    # Overlay live PosDriverLeaseCard (authoritative source of truth for currently driving drivers)
    for hack_lic, med_raw, drv_name, status_id in lc_rows:
        hk = normalize_hack_license(hack_lic)
        med = (med_raw or "").strip().upper()
        if not hk or not med:
            continue
        if active_med_set and med not in active_med_set:
            continue
        role_label = "Primary" if status_id == 0 else ("Secondary" if status_id == 1 else "Driver")
        rec = info.setdefault(
            hk,
            {
                "hack": hk,
                "name": (drv_name or "").strip(),
                "phone": "",
                "medallions": [],
                "primary_medallion": "",
                "last_medallion": med,
                "is_active_in_fleet": True,
                "role": role_label,
            },
        )
        rec["is_active_in_fleet"] = True
        if med not in rec["medallions"]:
            rec["medallions"].append(med)
        if not rec["primary_medallion"]:
            rec["primary_medallion"] = med
        if not rec["name"] and drv_name:
            rec["name"] = drv_name.strip()

    return info


def get_not_approved_driver_alert(hack_license: str | None) -> dict | None:
    """
    Lightweight cross-module guardrail for driver_requests and check_ins.
    Returns alert dict if `hack_license` is on NotApprovedDriver with disposition != REINSTATED.
    """
    hk = normalize_hack_license(hack_license)
    if not hk:
        return None
    try:
        with transaction.atomic():
            rec = (
                NotApprovedDriver.objects.exclude(
                    disposition=NotApprovedDriver.Disposition.REINSTATED
                )
                .filter(driver_hack=hk)
                .first()
            )
    except DatabaseError:
        return None
    if rec is None:
        return None
    return {
        "id": rec.pk,
        "driver_hack": rec.driver_hack,
        "driver_name": rec.driver_name,
        "reason": rec.reason or "Carrier declined",
        "declined_date": rec.declined_date,
        "disposition": rec.disposition,
        "disposition_label": rec.get_disposition_display(),
        "medallion_no": rec.medallion_no,
    }


def get_not_approved_alerts_map(hack_licenses) -> dict[str, dict]:
    """Bulk version of get_not_approved_driver_alert() for queue views (zero N+1)."""
    cleaned = {normalize_hack_license(h) for h in hack_licenses if h}
    cleaned.discard("")
    if not cleaned:
        return {}
    try:
        with transaction.atomic():
            rows = list(
                NotApprovedDriver.objects.exclude(
                    disposition=NotApprovedDriver.Disposition.REINSTATED
                ).filter(driver_hack__in=cleaned)
            )
    except DatabaseError:
        return {}
    return {
        rec.driver_hack.upper(): {
            "id": rec.pk,
            "driver_hack": rec.driver_hack,
            "driver_name": rec.driver_name,
            "reason": rec.reason or "Carrier declined",
            "declined_date": rec.declined_date,
            "disposition": rec.disposition,
            "disposition_label": rec.get_disposition_display(),
            "medallion_no": rec.medallion_no,
        }
        for rec in rows
    }


def build_ddc_board(*, filter_mode: str = "open", q: str = "") -> dict:
    """Build DDC List workspace joined in bulk with live Bekman's driver/phone & NO_DDC surcharge state."""
    drv_lookup = _load_active_driver_lookup_by_hack()
    no_ddc_meds: set[str] = set()
    for sc in MedallionSurcharge.objects.filter(status=MedallionSurcharge.Status.ACTIVE):
        if "NO_DDC" in (sc.reason_codes or []):
            no_ddc_meds.add(sc.medallion_no.upper())

    all_items = list(DdcComplianceItem.objects.all())
    kpis = {
        "total_count": len(all_items),
        "open_count": 0,
        "receipt_only_count": 0,
        "contacted_no_answer_count": 0,
        "does_not_drive_count": 0,
        "completed_count": 0,
        "left_fleet_count": 0,
    }
    rows: list[dict] = []

    for item in all_items:
        hk = normalize_hack_license(item.driver_hack)
        drv = drv_lookup.get(hk) if hk else None
        live_med = (drv["primary_medallion"] if drv else "") or item.medallion_no
        is_active_driver = bool(drv and drv["is_active_in_fleet"])
        phone = drv["phone"] if drv else ""
        has_no_ddc_surcharge = bool(live_med and live_med.upper() in no_ddc_meds)

        if item.is_open:
            kpis["open_count"] += 1
        if item.status == DdcComplianceItem.Status.RECEIPT_ONLY:
            kpis["receipt_only_count"] += 1
        if item.status in (DdcComplianceItem.Status.MESSAGE_SENT, DdcComplianceItem.Status.NO_ANSWER):
            kpis["contacted_no_answer_count"] += 1
        if item.status == DdcComplianceItem.Status.DOES_NOT_DRIVE:
            kpis["does_not_drive_count"] += 1
        if item.status == DdcComplianceItem.Status.COMPLETED:
            kpis["completed_count"] += 1
        if item.is_open and hk and not is_active_driver:
            kpis["left_fleet_count"] += 1

        rows.append(
            {
                "obj": item,
                "id": item.pk,
                "medallion_no": item.medallion_no,
                "live_medallion": live_med,
                "driver_hack": hk,
                "driver_name": item.driver_name,
                "phone": phone,
                "is_active_driver": is_active_driver,
                "status": item.status,
                "status_label": item.get_status_display(),
                "is_open": item.is_open,
                "first_requested_date": item.first_requested_date,
                "last_contacted_date": item.last_contacted_date,
                "contact_history": item.contact_history,
                "notes": item.notes,
                "completed_at": item.completed_at,
                "has_no_ddc_surcharge": has_no_ddc_surcharge,
            }
        )

    mode = (filter_mode or "open").strip().lower()
    if mode == "open":
        filtered = [r for r in rows if r["is_open"]]
    elif mode == "receipt_only":
        filtered = [r for r in rows if r["status"] == DdcComplianceItem.Status.RECEIPT_ONLY]
    elif mode == "message_no_answer":
        filtered = [
            r
            for r in rows
            if r["status"] in (DdcComplianceItem.Status.MESSAGE_SENT, DdcComplianceItem.Status.NO_ANSWER)
        ]
    elif mode == "does_not_drive":
        filtered = [r for r in rows if r["status"] == DdcComplianceItem.Status.DOES_NOT_DRIVE]
    elif mode == "completed":
        filtered = [r for r in rows if r["status"] == DdcComplianceItem.Status.COMPLETED]
    else:
        filtered = rows

    q_low = (q or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["driver_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["live_medallion"].lower()
            or q_low in r["notes"].lower()
            or q_low in r["contact_history"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": kpis,
        "filter_mode": mode,
    }


def build_not_approved_board(*, filter_mode: str = "all", q: str = "") -> dict:
    """Build Not Approved Drivers board with live Bekman's active-driver cross-check."""
    drv_lookup = _load_active_driver_lookup_by_hack()
    all_items = list(NotApprovedDriver.objects.all())

    kpis = {
        "total_count": len(all_items),
        "still_active_count": 0,
        "active_block_count": 0,
        "removed_count": 0,
        "reinstated_count": 0,
    }
    rows: list[dict] = []

    for item in all_items:
        hk = normalize_hack_license(item.driver_hack)
        drv = drv_lookup.get(hk) if hk else None
        live_meds = drv["medallions"] if (drv and drv["is_active_in_fleet"]) else []
        is_still_active = bool(
            item.disposition != NotApprovedDriver.Disposition.REINSTATED and live_meds
        )

        if is_still_active:
            kpis["still_active_count"] += 1
        if item.disposition == NotApprovedDriver.Disposition.ACTIVE_BLOCK:
            kpis["active_block_count"] += 1
        elif item.disposition == NotApprovedDriver.Disposition.REMOVED:
            kpis["removed_count"] += 1
        elif item.disposition == NotApprovedDriver.Disposition.REINSTATED:
            kpis["reinstated_count"] += 1

        rows.append(
            {
                "obj": item,
                "id": item.pk,
                "driver_hack": hk,
                "driver_name": item.driver_name,
                "medallion_no": item.medallion_no,
                "live_medallions": live_meds,
                "live_medallion": live_meds[0] if live_meds else "",
                "is_still_active_in_fleet": is_still_active,
                "declined_date": item.declined_date,
                "reason": item.reason,
                "disposition": item.disposition,
                "disposition_label": item.get_disposition_display(),
                "notes": item.notes,
            }
        )

    # Always bubble still-active declined drivers to the top
    rows.sort(
        key=lambda r: (
            0 if r["is_still_active_in_fleet"] else 1,
            0 if r["disposition"] == NotApprovedDriver.Disposition.ACTIVE_BLOCK else 1,
            r["driver_name"].lower(),
        )
    )

    mode = (filter_mode or "all").strip().lower()
    if mode == "still_active":
        filtered = [r for r in rows if r["is_still_active_in_fleet"]]
    elif mode == "active_block":
        filtered = [r for r in rows if r["disposition"] == NotApprovedDriver.Disposition.ACTIVE_BLOCK]
    elif mode == "removed":
        filtered = [r for r in rows if r["disposition"] == NotApprovedDriver.Disposition.REMOVED]
    elif mode == "reinstated":
        filtered = [r for r in rows if r["disposition"] == NotApprovedDriver.Disposition.REINSTATED]
    else:
        filtered = rows

    q_low = (q or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["driver_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["medallion_no"].lower()
            or q_low in r["live_medallion"].lower()
            or q_low in r["reason"].lower()
            or q_low in r["notes"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": kpis,
        "filter_mode": mode,
    }


def build_accidents_analytics(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    status_filter: str = "",
    claim_against_us_filter: str = "",
    lease_filter: str = "",
    role_filter: str = "",
    cause_filter: str = "",
    q: str = "",
    page_number: int = 1,
    log_sort_fn=None,
) -> dict:
    """
    Dynamic Accidents Analytics replacing Accidents Summary & Accidents pivots via ORM aggregations.
    """
    qs = AccidentRecord.objects.all()
    if date_from:
        qs = qs.filter(accident_date__gte=date_from)
    if date_to:
        qs = qs.filter(accident_date__lte=date_to)
    if status_filter:
        qs = qs.filter(accident_status=status_filter.strip().upper())
    cau_norm = (claim_against_us_filter or "").strip().lower()
    if cau_norm == "yes":
        qs = qs.filter(has_claim_note=True)
    elif cau_norm == "no":
        qs = qs.filter(has_claim_note=False)
    if lease_filter:
        lt_norm = normalize_lease_type(lease_filter)
        qs = qs.filter(lease_type=lt_norm)
    if role_filter:
        qs = qs.filter(driver_role__iexact=role_filter.strip())
    if cause_filter:
        qs = qs.filter(incident_type__iexact=cause_filter.strip())
    if q:
        q_s = q.strip()
        qs = qs.filter(
            Q(medallion_no__icontains=q_s)
            | Q(driver_hack__icontains=q_s)
            | Q(driver_name__icontains=q_s)
            | Q(incident_type__icontains=q_s)
            | Q(secondary_note__icontains=q_s)
        )

    def _compute_analytics_summary() -> dict:
        # KPI totals via single aggregate query
        status_counts = {
            r["accident_status"]: int(r["cnt"])
            for r in qs.values("accident_status").annotate(cnt=Count("id"))
        }
        total_accidents = sum(status_counts.values())
        open_claims = status_counts.get(AccidentRecord.AccidentStatus.CLAIM, 0)
        settled_count = status_counts.get(AccidentRecord.AccidentStatus.SETTLED, 0)
        no_claim_count = status_counts.get(AccidentRecord.AccidentStatus.NO_CLAIM, 0)
        claim_total = open_claims + settled_count
        claim_rate_pct = (
            _q2((Decimal(claim_total) / Decimal(total_accidents)) * HUNDRED)
            if total_accidents > 0
            else ZERO
        )
        claims_against_us_count = qs.filter(has_claim_note=True).count()
        claims_against_us_rate_pct = (
            _q2((Decimal(claims_against_us_count) / Decimal(total_accidents)) * HUNDRED)
            if total_accidents > 0
            else ZERO
        )
        unique_drivers = qs.exclude(driver_hack="").values("driver_hack").distinct().count()

        # Watch-list drivers with new accidents (global all-time vs baseline)
        all_acc_by_hack = {
            normalize_hack_license(r["driver_hack"]): int(r["cnt"])
            for r in AccidentRecord.objects.exclude(driver_hack="")
            .values("driver_hack")
            .annotate(cnt=Count("id"))
        }
        watch_entries = list(DriverWatchListEntry.objects.all())
        watch_hack_set = {normalize_hack_license(w.driver_hack) for w in watch_entries}
        watch_new_count = sum(
            1
            for w in watch_entries
            if w.status not in (DriverWatchListEntry.Status.REMOVED, DriverWatchListEntry.Status.CLEARED)
            and all_acc_by_hack.get(normalize_hack_license(w.driver_hack), 0) > int(w.baseline_accidents or 0)
        )

        # 1. Monthly trend table (YYYY-MM)
        month_buckets: dict[str, dict] = {}
        for acc_date, acc_status, has_claim_note in qs.values_list(
            "accident_date", "accident_status", "has_claim_note"
        ):
            if not acc_date:
                continue
            m_key = f"{acc_date.year:04d}-{acc_date.month:02d}"
            b = month_buckets.setdefault(
                m_key,
                {
                    "month": m_key,
                    "total": 0,
                    "claim": 0,
                    "no_claim": 0,
                    "settled": 0,
                    "dead_draft": 0,
                    "claims_against_us": 0,
                },
            )
            b["total"] += 1
            if acc_status == AccidentRecord.AccidentStatus.CLAIM:
                b["claim"] += 1
            elif acc_status == AccidentRecord.AccidentStatus.NO_CLAIM:
                b["no_claim"] += 1
            elif acc_status == AccidentRecord.AccidentStatus.SETTLED:
                b["settled"] += 1
            else:
                b["dead_draft"] += 1
            if has_claim_note:
                b["claims_against_us"] += 1

        monthly_trend: list[dict] = []
        for m_key in sorted(month_buckets.keys(), reverse=True):
            b = month_buckets[m_key]
            c_sum = b["claim"] + b["settled"]
            b["claim_pct"] = _q2((Decimal(c_sum) / Decimal(b["total"])) * HUNDRED) if b["total"] else ZERO
            b["claims_against_us_pct"] = (
                _q2((Decimal(b["claims_against_us"]) / Decimal(b["total"])) * HUNDRED)
                if b["total"]
                else ZERO
            )
            monthly_trend.append(b)

        # 2. By Lease Type vs. Active Fleet Lease Mix
        fleet_lt_counts: dict[str, int] = defaultdict(int)
        for lt in MedallionInsuranceLink.objects.values_list("lease_type", flat=True):
            norm = normalize_lease_type(lt) or "Other"
            fleet_lt_counts[norm if norm in ("DOV", "WKLY", "MANAGER", "MOD") else "Other"] += 1
        if not fleet_lt_counts:
            for lt in LiabilityPolicy.objects.filter(is_active=True).values_list("lease_type", flat=True):
                norm = normalize_lease_type(lt) or "Other"
                fleet_lt_counts[norm if norm in ("DOV", "WKLY", "MANAGER", "MOD") else "Other"] += 1
        fleet_lt_total = sum(fleet_lt_counts.values())

        acc_lt_counts: dict[str, int] = defaultdict(int)
        acc_lt_cau: dict[str, int] = defaultdict(int)
        for row in qs.values("lease_type").annotate(
            cnt=Count("id"),
            cau=Count("id", filter=Q(has_claim_note=True)),
        ):
            norm = normalize_lease_type(row["lease_type"]) or "Other"
            bucket = norm if norm in ("DOV", "WKLY", "MANAGER", "MOD") else "Other"
            acc_lt_counts[bucket] += int(row["cnt"])
            acc_lt_cau[bucket] += int(row["cau"])

        by_lease_type: list[dict] = []
        for bucket in ("DOV", "WKLY", "MANAGER", "MOD", "Other"):
            cnt = acc_lt_counts.get(bucket, 0)
            flt_cnt = fleet_lt_counts.get(bucket, 0)
            if cnt == 0 and flt_cnt == 0:
                continue
            by_lease_type.append(
                {
                    "lease_type": bucket,
                    "count": cnt,
                    "claims_against_us": acc_lt_cau.get(bucket, 0),
                    "pct": _q2((Decimal(cnt) / Decimal(total_accidents)) * HUNDRED) if total_accidents else ZERO,
                    "fleet_count": flt_cnt,
                    "fleet_pct": _q2((Decimal(flt_cnt) / Decimal(fleet_lt_total)) * HUNDRED) if fleet_lt_total else ZERO,
                }
            )

        # 3. By Driver Role
        role_counts: dict[str, int] = defaultdict(int)
        role_cau: dict[str, int] = defaultdict(int)
        for row in qs.values("driver_role").annotate(
            cnt=Count("id"),
            cau=Count("id", filter=Q(has_claim_note=True)),
        ):
            raw_r = (row["driver_role"] or "").strip().upper()
            if raw_r == "PRIMARY":
                role_lbl = "Primary"
            elif raw_r == "SECONDARY":
                role_lbl = "Secondary"
            else:
                role_lbl = "Unknown"
            role_counts[role_lbl] += int(row["cnt"])
            role_cau[role_lbl] += int(row["cau"])
        by_driver_role = [
            {
                "role": lbl,
                "count": role_counts.get(lbl, 0),
                "claims_against_us": role_cau.get(lbl, 0),
                "pct": _q2((Decimal(role_counts.get(lbl, 0)) / Decimal(total_accidents)) * HUNDRED)
                if total_accidents
                else ZERO,
            }
            for lbl in ("Primary", "Secondary", "Unknown")
            if role_counts.get(lbl, 0) > 0
        ]

        # 4. By Incident Type / Cause
        cause_rows_raw = (
            qs.values("incident_type")
            .annotate(
                total=Count("id"),
                claims=Count(
                    "id",
                    filter=Q(
                        accident_status__in=[
                            AccidentRecord.AccidentStatus.CLAIM,
                            AccidentRecord.AccidentStatus.SETTLED,
                        ]
                    ),
                ),
                claims_against_us=Count("id", filter=Q(has_claim_note=True)),
            )
            .order_by("-total", "incident_type")
        )
        by_incident_type = [
            {
                "incident_type": (r["incident_type"] or "Unspecified"),
                "count": int(r["total"]),
                "claims": int(r["claims"]),
                "claims_against_us": int(r["claims_against_us"]),
                "pct": _q2((Decimal(r["total"]) / Decimal(total_accidents)) * HUNDRED)
                if total_accidents
                else ZERO,
            }
            for r in cause_rows_raw
        ]

        # 5. Worst Drivers Leaderboard (top 50)
        drv_lookup = _load_active_driver_lookup_by_hack()
        active_surcharge_hacks: set[str] = set()
        active_surcharge_meds: set[str] = set()
        for sc_med, sc_hack in MedallionSurcharge.objects.filter(
            status=MedallionSurcharge.Status.ACTIVE
        ).values_list("medallion_no", "driver_hack"):
            if sc_med:
                active_surcharge_meds.add(sc_med.upper())
            if sc_hack:
                hk_norm = normalize_hack_license(sc_hack)
                if hk_norm:
                    active_surcharge_hacks.add(hk_norm)
        not_approved_hacks = {
            normalize_hack_license(h)
            for h in NotApprovedDriver.objects.exclude(
                disposition=NotApprovedDriver.Disposition.REINSTATED
            ).values_list("driver_hack", flat=True)
        }

        driver_agg = list(
            qs.exclude(driver_hack="")
            .values("driver_hack")
            .annotate(
                total_accidents=Count("id"),
                claims=Count(
                    "id",
                    filter=Q(
                        accident_status__in=[
                            AccidentRecord.AccidentStatus.CLAIM,
                            AccidentRecord.AccidentStatus.SETTLED,
                        ]
                    ),
                ),
                claims_against_us=Count("id", filter=Q(has_claim_note=True)),
                last_accident_date=Max("accident_date"),
                driver_name=Max("driver_name"),
                last_medallion=Max("medallion_no"),
            )
            .order_by("-total_accidents", "-claims", "driver_hack")[:50]
        )

        worst_drivers: list[dict] = []
        for row in driver_agg:
            hk = normalize_hack_license(row["driver_hack"])
            drv = drv_lookup.get(hk)
            cur_med = (drv["primary_medallion"] if drv else "") or (row["last_medallion"] or "")
            worst_drivers.append(
                {
                    "driver_hack": hk,
                    "driver_name": (drv["name"] if (drv and drv["name"]) else "") or (row["driver_name"] or hk),
                    "current_medallion": cur_med,
                    "is_active_in_fleet": bool(drv and drv["is_active_in_fleet"]),
                    "total_accidents": int(row["total_accidents"]),
                    "claims": int(row["claims"]),
                    "claims_against_us": int(row["claims_against_us"]),
                    "last_accident_date": row["last_accident_date"],
                    "on_peters_list": hk in watch_hack_set,
                    "has_active_surcharge": bool(hk in active_surcharge_hacks or (cur_med and cur_med in active_surcharge_meds)),
                    "is_not_approved": hk in not_approved_hacks,
                }
            )

        distinct_causes = list(
            AccidentRecord.objects.exclude(incident_type="")
            .values_list("incident_type", flat=True)
            .distinct()
            .order_by("incident_type")
        )

        return {
            "kpis": {
                "total_accidents": total_accidents,
                "open_claims": open_claims,
                "settled_count": settled_count,
                "no_claim_count": no_claim_count,
                "claim_rate_pct": claim_rate_pct,
                "claims_against_us_count": claims_against_us_count,
                "claims_against_us_rate_pct": claims_against_us_rate_pct,
                "unique_drivers": unique_drivers,
                "watch_list_new_count": watch_new_count,
            },
            "monthly_trend": monthly_trend,
            "by_lease_type": by_lease_type,
            "by_driver_role": by_driver_role,
            "by_incident_type": by_incident_type,
            "worst_drivers": worst_drivers,
            "distinct_causes": distinct_causes,
        }

    if not q:
        cache_key = (
            f"accidents_analytics:{date_from}:{date_to}:"
            f"{status_filter.strip().upper()}:{cau_norm}:{lease_filter.strip().upper()}:"
            f"{role_filter.strip().upper()}:{cause_filter.strip().upper()}"
        )
        summary = cached_call(CACHE_NS_INSURANCE, cache_key, _compute_analytics_summary, timeout=600)
    else:
        summary = _compute_analytics_summary()

    # 6. Paginated Accident Log (50/page)
    log_qs = qs.order_by("-accident_datetime", "-id")
    log_sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    if log_sort_fn is not None:
        log_qs, log_sort_state = log_sort_fn(log_qs)
    paginator = Paginator(log_qs, 50)
    page_obj = paginator.get_page(page_number)

    return {
        **summary,
        "page_obj": page_obj,
        "log_sort_state": log_sort_state,
    }


def _build_peters_watch_list_base() -> dict:
    """Uncached builder for Peter's High-Risk Accident Watch List base dataset."""
    drv_lookup = _load_active_driver_lookup_by_hack()

    # Single aggregate query across AccidentRecord grouped by driver_hack
    acc_by_hack: dict[str, dict] = {}
    for row in (
        AccidentRecord.objects.exclude(driver_hack="")
        .values("driver_hack")
        .annotate(
            total_accidents=Count("id"),
            total_claims=Count(
                "id",
                filter=Q(
                    accident_status__in=[
                        AccidentRecord.AccidentStatus.CLAIM,
                        AccidentRecord.AccidentStatus.SETTLED,
                    ]
                ),
            ),
            claims_against_us=Count("id", filter=Q(has_claim_note=True)),
            last_accident_date=Max("accident_date"),
            last_medallion=Max("medallion_no"),
        )
    ):
        acc_by_hack[normalize_hack_license(row["driver_hack"])] = row

    active_surcharge_hacks = {
        normalize_hack_license(h)
        for h in MedallionSurcharge.objects.filter(status=MedallionSurcharge.Status.ACTIVE)
        .exclude(driver_hack="")
        .values_list("driver_hack", flat=True)
    }
    active_surcharge_meds = {
        m.upper()
        for m in MedallionSurcharge.objects.filter(status=MedallionSurcharge.Status.ACTIVE)
        .values_list("medallion_no", flat=True)
    }
    not_approved_map = {
        normalize_hack_license(r.driver_hack): r
        for r in NotApprovedDriver.objects.exclude(
            disposition=NotApprovedDriver.Disposition.REINSTATED
        )
    }

    entries = list(DriverWatchListEntry.objects.all())
    kpis = {
        "total_count": len(entries),
        "new_accidents_count": 0,
        "high_alert_count": 0,
        "active_in_fleet_count": 0,
        "removed_cleared_count": 0,
    }
    rows: list[dict] = []

    for entry in entries:
        hk = normalize_hack_license(entry.driver_hack)
        acc = acc_by_hack.get(hk, {})
        total_acc = int(acc.get("total_accidents", 0))
        total_claims = int(acc.get("total_claims", 0))
        claims_against_us = int(acc.get("claims_against_us", 0))
        new_acc = max(0, total_acc - int(entry.baseline_accidents or 0))
        drv = drv_lookup.get(hk)
        is_active = bool(drv and drv["is_active_in_fleet"])
        cur_med = (drv["primary_medallion"] if is_active else "") or (acc.get("last_medallion") or "")
        has_surcharge = bool(hk in active_surcharge_hacks or (cur_med and cur_med in active_surcharge_meds))
        not_app = not_approved_map.get(hk)

        if new_acc > 0:
            kpis["new_accidents_count"] += 1
        if new_acc >= 3:
            kpis["high_alert_count"] += 1
        if is_active:
            kpis["active_in_fleet_count"] += 1
        if entry.status in (DriverWatchListEntry.Status.REMOVED, DriverWatchListEntry.Status.CLEARED):
            kpis["removed_cleared_count"] += 1

        rows.append(
            {
                "obj": entry,
                "id": entry.pk,
                "driver_hack": hk,
                "driver_name": entry.driver_name,
                "driver_role": entry.driver_role,
                "baseline_accidents": int(entry.baseline_accidents or 0),
                "baseline_date": entry.baseline_date,
                "total_accidents": total_acc,
                "new_accidents": new_acc,
                "total_claims": total_claims,
                "claims_against_us": claims_against_us,
                "last_accident_date": acc.get("last_accident_date"),
                "current_medallion": cur_med,
                "is_active_in_fleet": is_active,
                "has_active_surcharge": has_surcharge,
                "not_approved": not_app,
                "status": entry.status,
                "status_label": entry.get_status_display(),
                "note_1": entry.note_1,
                "note_2": entry.note_2,
                "note_3": entry.note_3,
            }
        )

    rows.sort(key=lambda r: (-r["new_accidents"], -r["total_accidents"], r["driver_name"].lower()))

    return {
        "rows": rows,
        "kpis": kpis,
    }


def build_peters_watch_list(*, filter_mode: str = "all", q: str = "") -> dict:
    """
    Build Peter's High-Risk Accident Watch List with dynamic:
      new_accidents = max(0, total_accidents - entry.baseline_accidents)
    Base dataset is version-cached for 600s under `insurance`; `filter_mode` and `q` slice in memory.
    """
    base = cached_call(
        CACHE_NS_INSURANCE,
        "peters_watch_list_base",
        _build_peters_watch_list_base,
        timeout=600,
    )
    rows = base["rows"]
    kpis = base["kpis"]

    mode = (filter_mode or "all").strip().lower()
    if mode == "new_accidents":
        filtered = [r for r in rows if r["new_accidents"] > 0]
    elif mode == "high_alert":
        filtered = [r for r in rows if r["new_accidents"] >= 3]
    elif mode == "active_in_fleet":
        filtered = [r for r in rows if r["is_active_in_fleet"]]
    elif mode == "removed_cleared":
        filtered = [
            r
            for r in rows
            if r["status"] in (DriverWatchListEntry.Status.REMOVED, DriverWatchListEntry.Status.CLEARED)
        ]
    else:
        filtered = rows

    q_low = (q or "").strip().lower()
    if q_low:
        filtered = [
            r
            for r in filtered
            if q_low in r["driver_name"].lower()
            or q_low in r["driver_hack"].lower()
            or q_low in r["current_medallion"].lower()
            or q_low in r["note_1"].lower()
            or q_low in r["note_2"].lower()
            or q_low in r["note_3"].lower()
        ]

    return {
        "rows": filtered,
        "kpis": kpis,
        "filter_mode": mode,
    }


_VALID_ACCIDENT_STATUSES = {choice[0] for choice in AccidentRecord.AccidentStatus.choices}


def get_bekmans_accidents_sync_status() -> dict:
    """Return mirror row count and last sync timestamp for the UI status pill."""
    bekmans_records = AccidentRecord.objects.filter(source=AccidentRecord.Source.BEKMANS).count()
    total_records = AccidentRecord.objects.count()
    pos_count = 0
    last_synced_at = None
    try:
        agg = PosAccident.objects.aggregate(
            cnt=Count("accident_id"),
            last_sync=Max("synced_at"),
        )
        pos_count = int(agg.get("cnt") or 0)
        last_synced_at = agg.get("last_sync")
    except DatabaseError:
        pass
    return {
        "pos_count": pos_count,
        "bekmans_records": bekmans_records,
        "total_records": total_records,
        "last_synced_at": last_synced_at,
    }


def sync_accidents_from_bekmans(*, actor=None, write_audit: bool = False) -> dict:
    """
    Idempotently sync `pos_mirror.pos_accidents` into `ops.insurance_accidentrecord`:
      - Case 1: `BEK-<id>` already exists -> update live fields (never wiping non-empty secondary_note).
      - Case 2: Matches an existing `WORKBOOK` row on `(accident_date, medallion_no, driver_hack)`
                (or `(accident_date, medallion_no)` when `driver_hack` is blank) -> upgrade in-place
                to `external_key = BEK-<id>`, `source = BEKMANS` with zero duplicates.
      - Case 3: New Bekman's accident -> create `AccidentRecord` with auto-resolved lease_type & role.
    """
    try:
        pos_rows = list(PosAccident.objects.all().order_by("accident_id"))
    except DatabaseError:
        return {
            "skipped": True,
            "reason": "pos_accidents mirror unavailable",
            "pos_total": 0,
            "created": 0,
            "updated": 0,
            "upgraded": 0,
            "unchanged": 0,
        }

    if not pos_rows:
        return {
            "skipped": True,
            "reason": "pos_accidents mirror empty",
            "pos_total": 0,
            "created": 0,
            "updated": 0,
            "upgraded": 0,
            "unchanged": 0,
        }

    # Bulk-load existing AccidentRecord rows (zero N+1)
    existing_by_key: dict[str, AccidentRecord] = {}
    workbook_by_triple: dict[tuple[date, str, str], list[AccidentRecord]] = defaultdict(list)
    workbook_by_med_date: dict[tuple[date, str], list[AccidentRecord]] = defaultdict(list)

    for rec in AccidentRecord.objects.all().order_by("id"):
        existing_by_key[rec.external_key] = rec
        if rec.source == AccidentRecord.Source.WORKBOOK:
            med_k = normalize_medallion_excel(rec.medallion_no)
            hack_k = normalize_hack_license(rec.driver_hack)
            workbook_by_triple[(rec.accident_date, med_k, hack_k)].append(rec)
            workbook_by_med_date[(rec.accident_date, med_k)].append(rec)

    # Bulk-load lease_type map (MedallionInsuranceLink -> active LiabilityPolicy -> PosDriver)
    lease_type_by_med: dict[str, str] = {}
    for med_no, lt in MedallionInsuranceLink.objects.values_list("medallion_no", "lease_type"):
        norm_lt = normalize_lease_type(lt)
        if med_no and norm_lt:
            lease_type_by_med[med_no.strip().upper()] = norm_lt
    for med_no, lt in LiabilityPolicy.objects.filter(is_active=True).values_list("medallion_no", "lease_type"):
        med_k = (med_no or "").strip().upper()
        norm_lt = normalize_lease_type(lt)
        if med_k and norm_lt and med_k not in lease_type_by_med:
            lease_type_by_med[med_k] = norm_lt

    # Bulk-load active driver role map from PosDriverLeaseCard & PosDriverPreset (zero N+1)
    role_by_med_hack: dict[tuple[str, str], str] = {}
    role_by_hack: dict[str, str] = {}
    try:
        for med_no, hack_lic, status_id in PosDriverLeaseCard.objects.values_list(
            "medallion_no", "hack_license", "status_id"
        ):
            med_k = normalize_medallion_excel(med_no)
            hack_k = normalize_hack_license(hack_lic)
            if not hack_k:
                continue
            role = "Primary" if status_id == 0 else ("Secondary" if status_id == 1 else "")
            if not role:
                continue
            if med_k:
                if (med_k, hack_k) not in role_by_med_hack or role == "Primary":
                    role_by_med_hack[(med_k, hack_k)] = role
            if hack_k not in role_by_hack or role == "Primary":
                role_by_hack[hack_k] = role
    except DatabaseError:
        pass

    try:
        active_preset_driver_ids = set(
            PosDriverPreset.objects.active_medallion_leases().values_list("driver_id", flat=True)
        )
        for drv_id, med_no, hack_lic, status_id, lt_txt in PosDriver.objects.values_list(
            "driver_id", "medallion_no", "hack_license", "status_id", "lease_type_txt"
        ):
            med_k = normalize_medallion_excel(med_no)
            hack_k = normalize_hack_license(hack_lic)
            norm_lt = normalize_lease_type(lt_txt)
            if med_k and norm_lt and med_k not in lease_type_by_med:
                lease_type_by_med[med_k] = norm_lt
            if not hack_k:
                continue
            if drv_id in active_preset_driver_ids or status_id == 0:
                role = "Primary"
            elif status_id == 1:
                role = "Secondary"
            else:
                role = ""
            if not role:
                continue
            if med_k and (med_k, hack_k) not in role_by_med_hack:
                role_by_med_hack[(med_k, hack_k)] = role
            if hack_k not in role_by_hack:
                role_by_hack[hack_k] = role
    except DatabaseError:
        pass

    created_count = 0
    updated_count = 0
    upgraded_count = 0
    unchanged_count = 0
    used_workbook_ids: set[int] = set()
    to_create: list[AccidentRecord] = []
    to_update: list[AccidentRecord] = []
    now_ts = timezone.now()

    def _pop_workbook_match(acc_date: date, med_k: str, hack_k: str) -> AccidentRecord | None:
        # 1. Exact (accident_date, medallion_no, driver_hack) match
        for cand in workbook_by_triple.get((acc_date, med_k, hack_k), ()):
            if cand.pk not in used_workbook_ids:
                used_workbook_ids.add(cand.pk)
                return cand
        # 2. Fallback when driver_hack is blank on either Bekman's or workbook row
        if med_k:
            for cand in workbook_by_med_date.get((acc_date, med_k), ()):
                if cand.pk in used_workbook_ids:
                    continue
                cand_hack = normalize_hack_license(cand.driver_hack)
                if not hack_k or not cand_hack:
                    used_workbook_ids.add(cand.pk)
                    return cand
        return None

    with transaction.atomic():
        for pa in pos_rows:
            bek_key = f"BEK-{pa.accident_id}"
            med = normalize_medallion_excel(pa.medallion_no)
            hack = normalize_hack_license(pa.driver_hack)
            dname = (pa.driver_name or "").strip()[:150]
            acc_dt = pa.accident_datetime
            acc_date = pa.accident_date or (
                acc_dt.astimezone(EASTERN_TZ).date() if acc_dt else eastern_today()
            )
            acc_status = (
                pa.accident_status
                if pa.accident_status in _VALID_ACCIDENT_STATUSES
                else AccidentRecord.AccidentStatus.NO_CLAIM
            )
            inc_type = (pa.incident_type or "").strip()[:120]
            sec_note = (pa.secondary_note or "").strip()[:255]
            loc = (pa.location or "").strip()[:200]
            narr = (pa.narrative or "").strip()
            police = bool(pa.police_report)
            injured = max(0, int(pa.injured_count or 0))
            inferred_lt = lease_type_by_med.get(med, "")
            inferred_role = role_by_med_hack.get((med, hack), "") or role_by_hack.get(hack, "")

            # Case 1: BEK-<id> already exists — skip unchanged in memory with zero DB writes
            existing = existing_by_key.get(bek_key)
            if existing is not None:
                dirty = False
                updates = {
                    "accident_datetime": acc_dt,
                    "accident_date": acc_date,
                    "medallion_no": med,
                    "driver_hack": hack,
                    "driver_name": dname,
                    "accident_status": acc_status,
                    "incident_type": inc_type or existing.incident_type,
                    "location": loc,
                    "narrative": narr,
                    "police_report": police,
                    "injured_count": injured,
                }
                if sec_note:
                    updates["secondary_note"] = sec_note
                effective_sec_note = sec_note if sec_note else existing.secondary_note
                updates["has_claim_note"] = note_indicates_claim(effective_sec_note)
                if not existing.lease_type and inferred_lt:
                    updates["lease_type"] = inferred_lt
                if not existing.driver_role and inferred_role:
                    updates["driver_role"] = inferred_role
                if existing.source != AccidentRecord.Source.BEKMANS:
                    updates["source"] = AccidentRecord.Source.BEKMANS

                for field_name, new_val in updates.items():
                    if getattr(existing, field_name) != new_val:
                        setattr(existing, field_name, new_val)
                        dirty = True

                if dirty:
                    existing.updated_at = now_ts
                    to_update.append(existing)
                    updated_count += 1
                else:
                    unchanged_count += 1
                continue

            # Case 2: Upgrade matching WORKBOOK row in-place (zero duplicates!)
            wb_match = _pop_workbook_match(acc_date, med, hack)
            if wb_match is not None:
                wb_match.external_key = bek_key
                wb_match.source = AccidentRecord.Source.BEKMANS
                wb_match.accident_datetime = acc_dt
                wb_match.accident_date = acc_date
                if med:
                    wb_match.medallion_no = med
                if hack and not wb_match.driver_hack:
                    wb_match.driver_hack = hack
                if dname:
                    wb_match.driver_name = dname
                wb_match.accident_status = acc_status
                if inc_type:
                    wb_match.incident_type = inc_type
                if sec_note:
                    wb_match.secondary_note = sec_note
                wb_match.has_claim_note = note_indicates_claim(wb_match.secondary_note)
                wb_match.location = loc
                wb_match.narrative = narr
                wb_match.police_report = police
                wb_match.injured_count = injured
                if not wb_match.lease_type and inferred_lt:
                    wb_match.lease_type = inferred_lt
                if not wb_match.driver_role and inferred_role:
                    wb_match.driver_role = inferred_role
                wb_match.updated_at = now_ts
                to_update.append(wb_match)
                existing_by_key[bek_key] = wb_match
                upgraded_count += 1
                continue

            # Case 3: Brand-new Bekman's accident
            to_create.append(
                AccidentRecord(
                    external_key=bek_key,
                    accident_datetime=acc_dt,
                    accident_date=acc_date,
                    medallion_no=med,
                    driver_hack=hack,
                    driver_name=dname,
                    accident_status=acc_status,
                    incident_type=inc_type,
                    secondary_note=sec_note,
                    has_claim_note=note_indicates_claim(sec_note),
                    lease_type=inferred_lt,
                    driver_role=inferred_role,
                    location=loc,
                    narrative=narr,
                    police_report=police,
                    injured_count=injured,
                    source=AccidentRecord.Source.BEKMANS,
                    created_by=actor,
                )
            )

        if to_update:
            AccidentRecord.objects.bulk_update(
                to_update,
                fields=[
                    "external_key",
                    "source",
                    "accident_datetime",
                    "accident_date",
                    "medallion_no",
                    "driver_hack",
                    "driver_name",
                    "accident_status",
                    "incident_type",
                    "secondary_note",
                    "has_claim_note",
                    "lease_type",
                    "driver_role",
                    "location",
                    "narrative",
                    "police_report",
                    "injured_count",
                    "updated_at",
                ],
                batch_size=500,
            )

        if to_create:
            AccidentRecord.objects.bulk_create(to_create, ignore_conflicts=True, batch_size=500)
            created_count = len(to_create)

        if write_audit or (actor is not None and (created_count + upgraded_count + updated_count) > 0):
            AuditLog.objects.create(
                actor=actor,
                module="insurance_ops",
                record_id="bekmans_accidents_sync",
                action="INSURANCE_ACCIDENTS_SYNCED_FROM_BEKMANS",
                diff_json={
                    "pos_total": len(pos_rows),
                    "created": created_count,
                    "upgraded": upgraded_count,
                    "updated": updated_count,
                    "unchanged": unchanged_count,
                },
            )

    if created_count + upgraded_count + updated_count > 0:
        invalidate_insurance_cache()

    return {
        "skipped": False,
        "pos_total": len(pos_rows),
        "created": created_count,
        "updated": updated_count,
        "upgraded": upgraded_count,
        "unchanged": unchanged_count,
    }


def get_insurance_ops_scorecard_summary() -> dict:
    """
    Lightweight Operations-safe summary for /ops/ scorecard (gated strictly behind `insurance_ops`).
    Read-only (no write-side sync on GET) and NEVER computes or returns Finance-only insurance figures.
    """
    try:
        blocked_hacks = {
            normalize_hack_license(h)
            for h in NotApprovedDriver.objects.exclude(
                disposition=NotApprovedDriver.Disposition.REINSTATED
            ).values_list("driver_hack", flat=True)
            if h
        }
        declined_active = 0
        if blocked_hacks:
            active_meds = {
                (m or "").strip().upper()
                for m in PosMedallion.objects.active().values_list("medallion_no", flat=True)
                if m
            }
            active_hacks: set[str] = set()
            try:
                for med_no, hk in PosDriverLeaseCard.objects.values_list("medallion_no", "hack_license"):
                    m_u = (med_no or "").strip().upper()
                    h_u = normalize_hack_license(hk)
                    if h_u and (not active_meds or m_u in active_meds):
                        active_hacks.add(h_u)
            except DatabaseError:
                pass
            if not active_hacks:
                for med_no, hk in PosDriver.objects.filter(status_id__in=(0, 1)).values_list(
                    "medallion_no", "hack_license"
                ):
                    m_u = (med_no or "").strip().upper()
                    h_u = normalize_hack_license(hk)
                    if h_u and m_u and (not active_meds or m_u in active_meds):
                        active_hacks.add(h_u)
            declined_active = len(blocked_hacks & active_hacks)

        open_ddc = DdcComplianceItem.objects.exclude(
            status__in=[
                DdcComplianceItem.Status.COMPLETED,
                DdcComplianceItem.Status.DOES_NOT_DRIVE,
            ]
        ).count()

        watch_rows = list(
            DriverWatchListEntry.objects.exclude(
                status__in=[
                    DriverWatchListEntry.Status.REMOVED,
                    DriverWatchListEntry.Status.CLEARED,
                ]
            ).values_list("driver_hack", "baseline_accidents")
        )
        watch_new = 0
        if watch_rows:
            watch_hacks = [normalize_hack_license(h) for h, _ in watch_rows if h]
            acc_counts = {
                normalize_hack_license(r["driver_hack"]): int(r["cnt"])
                for r in AccidentRecord.objects.filter(driver_hack__in=watch_hacks)
                .values("driver_hack")
                .annotate(cnt=Count("id"))
            }
            watch_new = sum(
                1
                for w_hack, w_base in watch_rows
                if acc_counts.get(normalize_hack_license(w_hack), 0) > int(w_base or 0)
            )
        return {
            "declined_still_active_count": declined_active,
            "open_ddc_count": open_ddc,
            "watch_list_new_accidents_count": watch_new,
        }
    except Exception:  # noqa: BLE001
        return {
            "declined_still_active_count": 0,
            "open_ddc_count": 0,
            "watch_list_new_accidents_count": 0,
        }


def get_insurance_purge_counts() -> dict[str, int]:
    """Return live row counts across all Insurance & Surcharges tables eligible for pre-transition purge."""
    return {
        "liability_policies": LiabilityPolicy.objects.count(),
        "wc_policies": WorkersCompPolicy.objects.count(),
        "wc_due_items": WorkersCompDueItem.objects.count(),
        "wc_batches": WcPaymentBatch.objects.count(),
        "medallion_links": MedallionInsuranceLink.objects.count(),
        "surcharges": MedallionSurcharge.objects.count(),
        "surcharge_reasons": SurchargeReason.objects.count(),
        "ddc_items": DdcComplianceItem.objects.count(),
        "not_approved_drivers": NotApprovedDriver.objects.count(),
        "accidents": AccidentRecord.objects.count(),
        "accidents_bekmans": AccidentRecord.objects.filter(
            source=AccidentRecord.Source.BEKMANS
        ).count(),
        "watch_list_entries": DriverWatchListEntry.objects.count(),
    }


def purge_insurance_data(
    *,
    preserve_exemptions: bool = False,
    preserve_bekmans_accidents: bool = False,
    actor=None,
) -> dict[str, int]:
    """
    Atomically purge Insurance & Surcharges operational/financial tables before fresh workbook preload,
    preserving InsuranceSettings (base rates, commission %, Bekman's keywords, reason options, WC batch settings).
    """
    with transaction.atomic():
        counts = get_insurance_purge_counts()
        deleted = {
            "liability_policies": counts["liability_policies"],
            "wc_policies": counts["wc_policies"],
            "wc_due_items": counts["wc_due_items"],
            "wc_batches": counts["wc_batches"],
            "medallion_links": 0,
            "surcharges": counts["surcharges"],
            "surcharge_reasons": counts["surcharge_reasons"],
            "ddc_items": counts["ddc_items"],
            "not_approved_drivers": counts["not_approved_drivers"],
            "accidents": 0,
            "watch_list_entries": counts["watch_list_entries"],
        }

        WorkersCompDueItem.objects.all().delete()
        WcPaymentBatch.objects.all().delete()
        LiabilityPolicy.objects.all().delete()
        WorkersCompPolicy.objects.all().delete()
        MedallionSurcharge.objects.all().delete()
        SurchargeReason.objects.all().delete()
        DdcComplianceItem.objects.all().delete()
        NotApprovedDriver.objects.all().delete()
        DriverWatchListEntry.objects.all().delete()

        if preserve_bekmans_accidents:
            acc_qs = AccidentRecord.objects.exclude(source=AccidentRecord.Source.BEKMANS)
            deleted["accidents"] = acc_qs.count()
            acc_qs.delete()
        else:
            deleted["accidents"] = counts["accidents"]
            AccidentRecord.objects.all().delete()

        if preserve_exemptions:
            keep_q = (
                Q(wc_exempt_approved=True)
                | Q(surcharge_exempt=True)
                | ~Q(staff_notes="")
            )
            drop_qs = MedallionInsuranceLink.objects.exclude(keep_q)
            deleted["medallion_links"] = drop_qs.count()
            drop_qs.delete()
            MedallionInsuranceLink.objects.filter(keep_q).update(
                liability_policy_no="",
                liability_effective_date=None,
                wc_policy_no="",
                bekmans_lease_note="",
                bekmans_primary_driver_name="",
                bekmans_primary_hack="",
            )
        else:
            deleted["medallion_links"] = counts["medallion_links"]
            MedallionInsuranceLink.objects.all().delete()

        cfg = InsuranceSettings.get_solo()
        cfg.last_liability_upload_at = None
        cfg.last_wc_upload_at = None
        cfg.last_wc_due_upload_at = None
        if actor is not None:
            cfg.updated_by = actor
        cfg.save(
            update_fields=[
                "last_liability_upload_at",
                "last_wc_upload_at",
                "last_wc_due_upload_at",
                "updated_by",
                "updated_at",
            ]
        )

        AuditLog.objects.create(
            actor=actor,
            module="insurance_finance",
            record_id="purge_all",
            action="INSURANCE_DATA_PURGED",
            diff_json={
                "deleted": deleted,
                "preserve_exemptions": preserve_exemptions,
                "preserve_bekmans_accidents": preserve_bekmans_accidents,
            },
        )
    invalidate_insurance_cache()
    return deleted
