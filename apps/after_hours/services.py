"""Retell AI After-Hours Receptionist verification, inbound lookup, and post-call routing."""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import re
import time as time_mod
from datetime import datetime, time, timezone as dt_timezone

from django.conf import settings
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from apps.after_hours.models import (
    ALL_ELSE_LAW_ENFORCEMENT_KEY,
    CATEGORY_ALIASES,
    CATEGORY_LABELS,
    AfterHoursCallLog,
    AfterHoursSettings,
    AlertTier,
    CallCategory,
)
from apps.core.cache_utils import (
    CACHE_NS_AFTER_HOURS,
    cached_call,
    invalidate_after_hours_cache,
)
from apps.core.time_utils import format_est_datetime, to_eastern
from apps.crm.models import CrmContact
from apps.notifications.services import send_configured_email
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion
from apps.sms.models import MAX_SMS_LENGTH, SmsBatchJob, SmsBatchRecipient
from apps.sms.services import (
    GSM7_BASIC_CHARS,
    GSM7_EXT_CHARS,
    clean_phone,
    compute_sms_body_hash,
    estimate_sms_segments,
    sanitize_sms_gsm7,
)

logger = logging.getLogger(__name__)

RETELL_SIGNATURE_TOLERANCE_MS = 300_000  # 5 minutes
RETELL_SIGNATURE_FUTURE_SKEW_MS = 60_000  # 1 minute clock skew allowance
WEBHOOK_EMAIL_TIMEOUT_SECONDS = 6

_SHORT_CATEGORY_SMS_LABELS: dict[str, str] = {
    CallCategory.VEHICLE_WILL_NOT_RUN_TOW: "Tow Needed",
    CallCategory.METER_OTHER_SHOP_CLOSED: "Meter Closed",
    CallCategory.ACCIDENT_REPAIR: "Accident/Repair",
    CallCategory.ALL_ELSE: "Emergency",
    ALL_ELSE_LAW_ENFORCEMENT_KEY: "Law Enforcement",
}


def get_cached_after_hours_settings() -> AfterHoursSettings:
    """Load singleton AfterHoursSettings via versioned cache (0 DB queries when warm)."""
    return cached_call(
        CACHE_NS_AFTER_HOURS,
        "solo_settings",
        AfterHoursSettings.get_solo,
        timeout=300,
    )


def normalize_phone_last10(raw: str | None) -> str:
    """Return the last 10 numeric digits of a phone number, or '' if fewer than 10 digits."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) < 10:
        return ""
    return digits[-10:]


def format_us_phone_display(raw: str | None) -> str:
    """Format a 10-digit US phone as XXX-XXX-XXXX for compact readability."""
    last10 = normalize_phone_last10(raw)
    if not last10:
        return (str(raw or "")).strip()
    return f"{last10[:3]}-{last10[3:6]}-{last10[6:]}"


def sign_retell_payload(raw_body: str | bytes, api_key: str, timestamp_ms: int | None = None) -> str:
    """Build a valid X-Retell-Signature header value (v=<ms>,d=<hmac_sha256_hex>)."""
    body_str = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else str(raw_body)
    ts = str(int(timestamp_ms if timestamp_ms is not None else time_mod.time() * 1000))
    digest = hmac.new(
        api_key.encode("utf-8"),
        (body_str + ts).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"v={ts},d={digest}"


def verify_retell_signature(
    raw_body: bytes | str,
    signature_header: str | None,
    api_key: str | None,
    *,
    now_ms: int | None = None,
    tolerance_ms: int = RETELL_SIGNATURE_TOLERANCE_MS,
) -> bool:
    """
    Verify Retell AI X-Retell-Signature header (v=<unix_ms>,d=<hmac_sha256_hex>)
    over the exact raw request body + timestamp string using constant-time comparison.
    """
    secret = (api_key or "").strip()
    header = (signature_header or "").strip()
    if not secret or not header:
        return False

    parts: dict[str, str] = {}
    for token in header.split(","):
        if "=" not in token:
            return False
        k, v = token.split("=", 1)
        parts[k.strip()] = v.strip()

    ts_str = parts.get("v", "")
    provided_digest = parts.get("d", "")
    if not ts_str or not provided_digest:
        return False

    try:
        ts_ms = int(ts_str)
    except ValueError:
        return False

    current_ms = int(now_ms if now_ms is not None else time_mod.time() * 1000)
    if current_ms - ts_ms > tolerance_ms:
        return False
    if ts_ms - current_ms > RETELL_SIGNATURE_FUTURE_SKEW_MS:
        return False

    try:
        body_str = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else str(raw_body)
    except UnicodeDecodeError:
        return False

    computed_digest = hmac.new(
        secret.encode("utf-8"),
        (body_str + ts_str).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(computed_digest, provided_digest)


def is_time_within_schedule(
    now_dt: datetime | None,
    *,
    weekday_open: time | None,
    weekday_close: time | None,
    weekend_open: time | None,
    weekend_close: time | None,
) -> bool:
    """Evaluate whether `now_dt` falls inside weekday/weekend hours in America/New_York."""
    ny_dt = to_eastern(now_dt or timezone.now())
    if ny_dt is None:
        return False
    is_weekend = ny_dt.weekday() >= 5
    open_t = weekend_open if is_weekend else weekday_open
    close_t = weekend_close if is_weekend else weekday_close
    if open_t is None or close_t is None or open_t == close_t:
        return False
    cur_t = ny_dt.time()
    if open_t < close_t:
        return open_t <= cur_t < close_t
    return cur_t >= open_t or cur_t < close_t


def is_curb_meter_shop_open(cfg: AfterHoursSettings, now_dt: datetime | None = None) -> bool:
    return is_time_within_schedule(
        now_dt,
        weekday_open=cfg.curb_meter_shop_weekday_open,
        weekday_close=cfg.curb_meter_shop_weekday_close,
        weekend_open=cfg.curb_meter_shop_weekend_open,
        weekend_close=cfg.curb_meter_shop_weekend_close,
    )


def is_curb_support_business_hours(cfg: AfterHoursSettings, now_dt: datetime | None = None) -> bool:
    return is_time_within_schedule(
        now_dt,
        weekday_open=cfg.curb_support_weekday_open,
        weekday_close=cfg.curb_support_weekday_close,
        weekend_open=cfg.curb_support_weekend_open,
        weekend_close=cfg.curb_support_weekend_close,
    )


def format_phone_spoken(raw_phone: str | None) -> str:
    """Format a phone number with slow spoken digit grouping/pauses (e.g. '7 1 8, 3 6 1, 5 8 3 1')."""
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if len(digits) == 10:
        return f"{' '.join(digits[0:3])}, {' '.join(digits[3:6])}, {' '.join(digits[6:10])}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"1, {' '.join(digits[1:4])}, {' '.join(digits[4:7])}, {' '.join(digits[7:11])}"
    if digits:
        return " ".join(digits)
    return str(raw_phone or "").strip()


def format_towing_partners_spoken(cfg: AfterHoursSettings) -> str:
    """Format only the first active towing partner's primary phone slowly for Retell voice TTS."""
    partners = cfg.get_active_towing_partners()
    if not partners:
        return ""
    primary = partners[0]
    primary_phone = primary["phones"][0]
    return f"{primary['name']} at {format_phone_spoken(primary_phone)}"


def format_towing_partners_sms(cfg: AfterHoursSettings) -> str:
    """Format active towing partners into compact clickable GSM-7 text for driver SMS."""
    partners = cfg.get_active_towing_partners()
    if not partners:
        return ""
    lines = [f"{p['name']}: {' / '.join(p['phones'])}" for p in partners]
    return "\n".join(lines)


def _format_pos_driver_name(first_name, middle_initial, last_name, nickname) -> str:
    parts = [
        str(p).strip()
        for p in (first_name, middle_initial, last_name)
        if p and str(p).strip()
    ]
    return " ".join(parts) or str(nickname or "").strip()


def lookup_caller_by_phone(raw_phone: str | None) -> dict:
    """
    Fast caller lookup against pos_mirror (ALL matching PosDriver rows + bulk active
    PosDriverLeaseCard & active PosMedallion check) with fallback to CrmContact.
    Strictly <= 2 DB queries and zero medallion guessing for multi-medallion / shared phones.
    """
    empty_result = {
        "driver_found": False,
        "driver_id": "",
        "driver_name": "",
        "driver_hack_license": "",
        "driver_medallion": "",
        "medallion_count": 0,
        "active_medallions": [],
        "source": "none",
    }
    last10 = normalize_phone_last10(raw_phone)
    if not last10:
        return empty_result

    # 1) Fetch ALL matching pos_drivers rows for this 10-digit phone (1 query)
    pos_drivers_sql = """
        SELECT
            driver_id,
            first_name,
            middle_initial,
            last_name,
            nickname,
            hack_license,
            medallion_no,
            status_id
        FROM pos_mirror.pos_drivers
        WHERE RIGHT(REGEXP_REPLACE(COALESCE(cell_phone, ''), '\\D', '', 'g'), 10) = %s
           OR RIGHT(REGEXP_REPLACE(COALESCE(home_phone, ''), '\\D', '', 'g'), 10) = %s
        ORDER BY
            CASE WHEN status_id = 0 THEN 0 WHEN status_id = 1 THEN 1 ELSE 2 END,
            driver_id DESC
    """
    try:
        with connection.cursor() as cur:
            cur.execute(pos_drivers_sql, [last10, last10])
            pos_rows = cur.fetchall()
    except DatabaseError:
        logger.exception("pos_mirror inbound driver lookup failed")
        pos_rows = []

    if pos_rows:
        # Prioritize active drivers (status_id IN (0, 1)); fall back to inactive only if zero active exist
        active_rows = [row for row in pos_rows if row[7] in (0, 1)]
        selected_rows = active_rows if active_rows else pos_rows

        names_by_lower: dict[str, str] = {}
        hacks_seen: list[str] = []
        driver_meds_seen: list[str] = []
        for row in selected_rows:
            full_name = _format_pos_driver_name(row[1], row[2], row[3], row[4])
            if full_name:
                low_key = " ".join(full_name.lower().split())
                names_by_lower.setdefault(low_key, full_name)
            hk = str(row[5] or "").strip().upper()
            if hk and hk not in hacks_seen:
                hacks_seen.append(hk)
            med_no = re.sub(r"\s+", "", str(row[6] or "")).upper()
            if med_no and med_no not in driver_meds_seen:
                driver_meds_seen.append(med_no)

        distinct_names = list(names_by_lower.values())
        distinct_hacks = hacks_seen

        # 2) Single bulk query resolving all distinct ACTIVE medallions via PosDriver.medallion_no
        #    and active PosDriverLeaseCard (status_id IN (0, 1)) joined to active PosMedallion
        active_medallions: list[str] = []
        if driver_meds_seen or distinct_hacks:
            active_meds_sql = """
                SELECT DISTINCT UPPER(REPLACE(TRIM(m.medallion_no), ' ', '')) AS med_no
                FROM pos_mirror.pos_medallions m
                WHERE (m.status_id = 0 OR UPPER(TRIM(m.status)) = 'ACTIVE')
                  AND (
                      UPPER(REPLACE(TRIM(m.medallion_no), ' ', '')) = ANY(%s)
                      OR UPPER(REPLACE(TRIM(m.medallion_no), ' ', '')) IN (
                          SELECT UPPER(REPLACE(TRIM(lc.medallion_no), ' ', ''))
                          FROM pos_mirror.pos_driver_lease_cards lc
                          WHERE lc.status_id IN (0, 1)
                            AND UPPER(TRIM(lc.hack_license)) = ANY(%s)
                            AND COALESCE(lc.medallion_no, '') <> ''
                      )
                  )
                ORDER BY 1 ASC
            """
            try:
                with connection.cursor() as cur:
                    cur.execute(active_meds_sql, [driver_meds_seen, distinct_hacks])
                    active_medallions = [str(r[0]).strip().upper() for r in cur.fetchall() if r[0]]
            except DatabaseError:
                logger.exception("pos_mirror bulk active medallion lookup failed")
                active_medallions = []

        is_ambiguous = len(active_medallions) > 1 or len(distinct_names) > 1
        if len(active_medallions) == 1 and len(distinct_names) == 1:
            return {
                "driver_found": True,
                "driver_id": str(selected_rows[0][0]),
                "driver_name": distinct_names[0],
                "driver_hack_license": distinct_hacks[0] if len(distinct_hacks) == 1 else "",
                "driver_medallion": active_medallions[0],
                "medallion_count": 1,
                "active_medallions": active_medallions,
                "source": "pos_driver",
            }
        if is_ambiguous:
            return {
                "driver_found": True,
                "driver_id": "",
                "driver_name": distinct_names[0] if len(distinct_names) == 1 else "",
                "driver_hack_license": distinct_hacks[0] if len(distinct_hacks) == 1 else "",
                "driver_medallion": "",
                "medallion_count": len(active_medallions),
                "active_medallions": active_medallions,
                "source": "pos_driver",
            }
        # Single person (or unnamed) with 0 active medallions
        return {
            "driver_found": True,
            "driver_id": str(selected_rows[0][0]) if len(distinct_names) <= 1 else "",
            "driver_name": distinct_names[0] if len(distinct_names) == 1 else "",
            "driver_hack_license": distinct_hacks[0] if len(distinct_hacks) == 1 else "",
            "driver_medallion": "",
            "medallion_count": 0,
            "active_medallions": [],
            "source": "pos_driver",
        }

    # 3) Fallback: CrmContact phone lookup (1 query, only when pos_drivers missed)
    crm_table = connection.ops.quote_name(CrmContact._meta.db_table)
    crm_sql = f"""
        SELECT id, first_name, last_name, hack_license
        FROM {crm_table}
        WHERE RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
        ORDER BY updated_at DESC, id DESC
        LIMIT 10
    """
    try:
        with connection.cursor() as cur:
            cur.execute(crm_sql, [last10])
            crm_rows = cur.fetchall()
    except DatabaseError:
        logger.exception("CrmContact inbound lookup failed")
        crm_rows = []

    if crm_rows:
        crm_names_by_lower: dict[str, str] = {}
        crm_hacks: list[str] = []
        for crm_id, c_first, c_last, c_hack in crm_rows:
            fn = " ".join(p.strip() for p in (c_first, c_last) if p and str(p).strip())
            if fn:
                crm_names_by_lower.setdefault(" ".join(fn.lower().split()), fn)
            hk = str(c_hack or "").strip().upper()
            if hk and hk not in crm_hacks:
                crm_hacks.append(hk)
        distinct_crm_names = list(crm_names_by_lower.values())
        return {
            "driver_found": True,
            "driver_id": f"crm:{crm_rows[0][0]}" if len(distinct_crm_names) <= 1 else "",
            "driver_name": distinct_crm_names[0] if len(distinct_crm_names) == 1 else "",
            "driver_hack_license": crm_hacks[0] if len(crm_hacks) == 1 else "",
            "driver_medallion": "",
            "medallion_count": 0,
            "active_medallions": [],
            "source": "crm_contact",
        }

    return empty_result


def resolve_medallion_from_pos_mirror(
    raw_medallion: str | None,
    *,
    from_number: str | None = None,
) -> dict | None:
    """
    Single lightweight query resolving a reported medallion number against pos_mirror
    (PosMedallion + active PosDriverLeaseCard / PosDriver), preferring a driver whose
    phone matches `from_number` when multiple drivers share the medallion.
    """
    norm_med = re.sub(r"\s+", "", str(raw_medallion or "")).upper()[:30]
    if not norm_med:
        return None
    last10 = normalize_phone_last10(from_number)

    sql = """
        SELECT
            UPPER(REPLACE(TRIM(m.medallion_no), ' ', '')) AS medallion_no,
            d_pick.driver_id,
            d_pick.hack_license,
            d_pick.full_name
        FROM pos_mirror.pos_medallions m
        LEFT JOIN LATERAL (
            SELECT
                d.driver_id,
                UPPER(TRIM(COALESCE(d.hack_license, ''))) AS hack_license,
                LTRIM(RTRIM(CONCAT(
                    COALESCE(d.first_name, ''),
                    CASE WHEN COALESCE(d.middle_initial, '') <> '' THEN CONCAT(' ', d.middle_initial) ELSE '' END,
                    CASE WHEN COALESCE(d.last_name, '') <> '' THEN CONCAT(' ', d.last_name) ELSE '' END
                ))) AS full_name
            FROM pos_mirror.pos_drivers d
            LEFT JOIN pos_mirror.pos_driver_lease_cards lc
              ON COALESCE(d.hack_license, '') <> ''
             AND UPPER(TRIM(lc.hack_license)) = UPPER(TRIM(d.hack_license))
             AND UPPER(REPLACE(TRIM(lc.medallion_no), ' ', '')) = UPPER(REPLACE(TRIM(m.medallion_no), ' ', ''))
             AND lc.status_id IN (0, 1)
            WHERE UPPER(REPLACE(TRIM(COALESCE(d.medallion_no, '')), ' ', '')) = UPPER(REPLACE(TRIM(m.medallion_no), ' ', ''))
               OR lc.id IS NOT NULL
            ORDER BY
                CASE
                    WHEN %s <> '' AND (
                        RIGHT(REGEXP_REPLACE(COALESCE(d.cell_phone, ''), '\\D', '', 'g'), 10) = %s
                        OR RIGHT(REGEXP_REPLACE(COALESCE(d.home_phone, ''), '\\D', '', 'g'), 10) = %s
                    ) THEN 0
                    ELSE 1
                END,
                CASE
                    WHEN d.status_id = 0 THEN 0
                    WHEN lc.status_id = 0 THEN 1
                    WHEN d.status_id = 1 THEN 2
                    WHEN lc.status_id = 1 THEN 3
                    ELSE 4
                END,
                d.driver_id DESC
            LIMIT 1
        ) d_pick ON TRUE
        WHERE UPPER(REPLACE(TRIM(m.medallion_no), ' ', '')) = %s
        ORDER BY
            CASE WHEN m.status_id = 0 OR UPPER(TRIM(m.status)) = 'ACTIVE' THEN 0 ELSE 1 END,
            m.taxi_id DESC
        LIMIT 1
    """
    try:
        with connection.cursor() as cur:
            cur.execute(sql, [last10, last10, last10, norm_med])
            row = cur.fetchone()
    except DatabaseError:
        logger.exception("pos_mirror medallion resolution failed for %s", norm_med)
        return None

    if row is None:
        return None
    med_no, drv_id, hack_lic, full_name = row
    return {
        "medallion_no": str(med_no or "").strip().upper(),
        "driver_id": str(drv_id) if drv_id is not None else "",
        "hack_license": str(hack_lic or "").strip().upper(),
        "driver_name": " ".join(str(full_name or "").split()),
    }


def build_inbound_webhook_response(
    from_number: str | None,
    *,
    cfg: AfterHoursSettings | None = None,
    now_dt: datetime | None = None,
) -> dict:
    """
    Build the exact Retell inbound call webhook JSON response:
    {"call_inbound": {"dynamic_variables": {...}, "metadata": {...}}}
    Every value in `dynamic_variables` is guaranteed to be a non-null string.
    """
    settings_obj = cfg if cfg is not None else get_cached_after_hours_settings()
    match = lookup_caller_by_phone(from_number)

    meter_open = is_curb_meter_shop_open(settings_obj, now_dt=now_dt)
    support_biz = is_curb_support_business_hours(settings_obj, now_dt=now_dt)
    support_dtmf = (
        settings_obj.curb_support_dtmf_business
        if support_biz
        else settings_obj.curb_support_dtmf_after_hours
    )

    active_medallions = match.get("active_medallions") or []
    medallion_count_str = str(int(match.get("medallion_count") or 0))
    driver_medallions_list_str = ", ".join(active_medallions[:20])

    dynamic_variables = {
        "driver_found": "true" if match["driver_found"] else "false",
        "driver_name": str(match["driver_name"] or ""),
        "driver_hack_license": str(match["driver_hack_license"] or ""),
        "driver_medallion": str(match["driver_medallion"] or ""),
        "medallion_count": medallion_count_str,
        "driver_medallions_list": driver_medallions_list_str,
        "towing_partners_spoken": str(format_towing_partners_spoken(settings_obj) or ""),
        "curb_support_number": str(settings_obj.curb_support_number or ""),
        "curb_support_dtmf": str(support_dtmf or ""),
        "curb_meter_shop_number": str(settings_obj.curb_meter_shop_number or ""),
        "curb_meter_shop_ext": str(settings_obj.curb_meter_shop_ext or ""),
        "curb_meter_shop_open": "true" if meter_open else "false",
        "tlc_phone": str(settings_obj.tlc_phone or ""),
        "dmv_phone": str(settings_obj.dmv_phone or ""),
        "office_hours_text": str(settings_obj.office_hours_text or ""),
    }

    metadata = {
        "matched_driver_id": str(match["driver_id"] or ""),
        "matched_medallion": str(match["driver_medallion"] or ""),
        "matched_source": str(match["source"] or "none"),
        "medallion_count": medallion_count_str,
        "curb_meter_shop_open": "true" if meter_open else "false",
        "curb_support_business_hours": "true" if support_biz else "false",
    }

    return {
        "call_inbound": {
            "dynamic_variables": dynamic_variables,
            "metadata": metadata,
        }
    }


def _parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    return text in ("true", "1", "yes", "y", "t")


def _parse_epoch_ms(value) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    # Retell timestamps are in milliseconds (> 1e11); handle seconds gracefully too
    if num > 1e11:
        num = num / 1000.0
    try:
        return datetime.fromtimestamp(num, tz=dt_timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _force_gsm7_text(text: str) -> str:
    """Sanitize to strict GSM-7 characters (stripping any non-GSM-7 Unicode/emoji)."""
    sanitized = sanitize_sms_gsm7(text)
    out_chars: list[str] = []
    for ch in sanitized:
        if ch in GSM7_BASIC_CHARS or ch in GSM7_EXT_CHARS:
            out_chars.append(ch)
        else:
            out_chars.append(" ")
    return re.sub(r"[ ]{2,}", " ", "".join(out_chars)).strip()


def _truncate_gsm7_septets(text: str, max_septets: int) -> str:
    """Truncate GSM-7 text so its exact septet length never exceeds `max_septets`."""
    cleaned = _force_gsm7_text(text)
    if estimate_sms_segments(cleaned)["septets"] <= max_septets:
        return cleaned
    ellipsis = "..."
    budget = max(0, max_septets - len(ellipsis))
    kept: list[str] = []
    used = 0
    for ch in cleaned:
        cost = 2 if ch in GSM7_EXT_CHARS else 1
        if used + cost > budget:
            break
        kept.append(ch)
        used += cost
    return "".join(kept).rstrip(" ,;:-") + ellipsis


def build_emergency_alert_sms(log: AfterHoursCallLog) -> str:
    """Build a guaranteed 1-segment (<=160 septets) GSM-7 alert SMS for emergency escalations."""
    from apps.core.models import TenantConfig

    sms_tag = TenantConfig.get_cached_values()["emergency_sms_prefix"]
    prefix = f"[{sms_tag} LE EMERGENCY]" if log.is_law_enforcement else f"[{sms_tag} EMERGENCY]"
    cat_key = (
        ALL_ELSE_LAW_ENFORCEMENT_KEY
        if log.is_law_enforcement and log.category == CallCategory.ALL_ELSE
        else log.category
    )
    cat_short = _SHORT_CATEGORY_SMS_LABELS.get(
        cat_key,
        CATEGORY_LABELS.get(cat_key, cat_key or "Urgent"),
    )

    who_parts: list[str] = []
    med = log.effective_medallion
    if med:
        who_parts.append(f"Med {med}")
    if log.caller_name:
        who_parts.append(log.caller_name[:22])
    phone_str = format_us_phone_display(log.callback_phone or log.from_number)
    if phone_str:
        who_parts.append(phone_str)

    ny_dt = to_eastern(log.started_at or timezone.now())
    time_str = ""
    if ny_dt is not None:
        h12 = ny_dt.hour % 12 or 12
        time_str = f"{h12}:{ny_dt.strftime('%M%p')}"

    header = f"{prefix} {cat_short}"
    if who_parts:
        header += f" | {' / '.join(who_parts)}"
    if time_str:
        header += f" ({time_str})"

    summary_clean = _force_gsm7_text((log.summary or "").replace("\n", " "))
    full_msg = f"{header}: {summary_clean}" if summary_clean else header
    return _truncate_gsm7_septets(full_msg, 160)


def render_driver_auto_sms(
    log: AfterHoursCallLog,
    cfg: AfterHoursSettings,
) -> tuple[str, str]:
    """
    Determine if `log.category` triggers a Driver Auto-SMS.
    Returns `(template_key, sanitized_body)` or `("", "")` if none applies or disabled.
    """
    category = (log.category or "").strip().upper()
    if category == CallCategory.VEHICLE_WILL_NOT_RUN_TOW:
        if not cfg.driver_sms_tow_enabled:
            return "", ""
        template_key = "tow"
        raw_tpl = cfg.driver_sms_tow_template or ""
    elif category == CallCategory.METER_DRIVER_NOT_AUTH:
        if not cfg.driver_sms_license_suspended_enabled:
            return "", ""
        template_key = "license_suspended"
        raw_tpl = cfg.driver_sms_license_suspended_template or ""
    elif category == CallCategory.ACCIDENT_REPAIR:
        if not cfg.driver_sms_accident_checklist_enabled:
            return "", ""
        template_key = "accident_checklist"
        raw_tpl = cfg.driver_sms_accident_checklist_template or ""
    else:
        return "", ""

    if not raw_tpl.strip():
        return "", ""

    replacements = {
        "{towing_partners}": format_towing_partners_sms(cfg),
        "{driver_name}": (log.caller_name or "Driver").strip(),
        "{medallion}": log.effective_medallion,
        "{tlc_phone}": (cfg.tlc_phone or "").strip(),
        "{dmv_phone}": (cfg.dmv_phone or "").strip(),
        "{office_hours_text}": (cfg.office_hours_text or "").strip(),
    }
    rendered = raw_tpl
    for token, val in replacements.items():
        rendered = rendered.replace(token, val)

    sanitized = _force_gsm7_text(rendered)[:MAX_SMS_LENGTH]
    return template_key, sanitized


def _queue_sms_messages(
    *,
    label: str,
    recipients: list[dict],
) -> bool:
    """
    Enqueue SMS recipients into apps/sms/ SmsBatchJob + SmsBatchRecipient so
    fleet2-sms-worker drains them with full T-03 guardrails (locks, GSM-7, caps, dedup).
    """
    valid_items: list[dict] = []
    est_segments = 0
    for item in recipients:
        phone = clean_phone(item.get("phone"))
        body = sanitize_sms_gsm7(item.get("body")).strip()[:MAX_SMS_LENGTH]
        if not phone or not body:
            continue
        seg_info = estimate_sms_segments(body, has_mms=False)
        segs = seg_info["segments"] or 1
        est_segments += segs
        valid_items.append(
            {
                "phone": phone,
                "body": body,
                "body_hash": compute_sms_body_hash(body),
                "segments": segs,
                "dedup_key": str(item.get("dedup_key") or "")[:160],
                "medallion_no": str(item.get("medallion_no") or "")[:20],
                "hack_license": str(item.get("hack_license") or "")[:40],
                "driver_name": str(item.get("driver_name") or "")[:150],
            }
        )

    if not valid_items:
        return False

    job = SmsBatchJob.objects.create(
        label=label[:150],
        source=SmsBatchJob.Source.AUTO,
        message_template=valid_items[0]["body"],
        dedupe_by_phone=False,
        status=SmsBatchJob.Status.QUEUED,
        total_count=len(valid_items),
        estimated_segments=est_segments,
    )
    SmsBatchRecipient.objects.bulk_create(
        [
            SmsBatchRecipient(
                job=job,
                medallion_no=item["medallion_no"],
                hack_license=item["hack_license"],
                driver_name=item["driver_name"],
                phone=item["phone"],
                rendered_body=item["body"],
                dedup_key=item["dedup_key"],
                body_hash=item["body_hash"],
                segment_count=item["segments"],
            )
            for item in valid_items
        ]
    )
    return True


def build_alert_email_payload(log: AfterHoursCallLog) -> tuple[str, str, str]:
    """Build subject, plain-text, and HTML email payload for Routine or Emergency alerts."""
    is_emergency = log.alert_tier == AlertTier.EMERGENCY
    tier_tag = (
        "LAW ENFORCEMENT EMERGENCY"
        if (is_emergency and log.is_law_enforcement)
        else ("EMERGENCY" if is_emergency else "ROUTINE")
    )
    med = log.effective_medallion or "Unknown Medallion"
    subject = f"[After-Hours {tier_tag}] {log.category_display} — {med}"

    from apps.core.models import TenantConfig

    started_est = format_est_datetime(log.started_at or log.created_at) or "N/A"
    base_url = TenantConfig.get_cached_values()["public_base_url"]
    review_url = f"{base_url}/ops/after-hours/"

    text_lines = [
        f"Fleet 2.0 After-Hours AI Receptionist — {tier_tag} ALERT",
        f"Time (ET):        {started_est}",
        f"Category:         {log.category_display} ({log.category})",
        f"Law Enforcement:  {'YES' if log.is_law_enforcement else 'No'}",
        f"Caller Name:      {log.caller_name or '-'}",
        f"From Number:      {log.from_number or '-'}",
        f"Callback Phone:   {log.callback_phone or '-'}",
        f"Matched Med:      {log.matched_medallion or '-'}",
        f"Reported Med:     {log.medallion_reported or '-'}",
        f"Hack License:     {log.hack_license or '-'}",
        f"Transferred To:   {log.transferred_to or 'NONE'}",
        f"Duration:         {log.duration_display}",
        "",
        "SUMMARY:",
        log.summary or "(No summary provided)",
        "",
    ]
    if log.recording_url:
        text_lines.append(f"Recording: {log.recording_url}")
    text_lines.append(f"Review in Fleet 2.0: {review_url}")
    if log.transcript:
        text_lines.extend(["", "TRANSCRIPT:", log.transcript[:4000]])
    text_body = "\n".join(text_lines)

    banner_bg = "#991b1b" if is_emergency else "#0f172a"
    rows = [
        ("Time (ET)", started_est),
        ("Category", f"{log.category_display} ({log.category})"),
        ("Law Enforcement", "YES" if log.is_law_enforcement else "No"),
        ("Caller Name", log.caller_name or "-"),
        ("From Number", log.from_number or "-"),
        ("Callback Phone", log.callback_phone or "-"),
        ("Matched Medallion", log.matched_medallion or "-"),
        ("Reported Medallion", log.medallion_reported or "-"),
        ("Hack License", log.hack_license or "-"),
        ("Transferred To", log.transferred_to or "NONE"),
        ("Duration", log.duration_display),
    ]
    rows_html = "".join(
        "<tr>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;color:#475569;width:180px;'>{html.escape(k)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;'>{html.escape(v)}</td>"
        "</tr>"
        for k, v in rows
    )
    recording_html = (
        f"<p style='margin:14px 0 0;font-size:13px;'><a href='{html.escape(log.recording_url)}' "
        "style='color:#1d4ed8;font-weight:600;'>Listen to Call Recording &rarr;</a></p>"
        if log.recording_url
        else ""
    )
    transcript_html = (
        "<div style='margin-top:16px;padding:12px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;'>"
        "<div style='font-size:12px;font-weight:700;color:#475569;margin-bottom:6px;'>TRANSCRIPT</div>"
        f"<pre style='margin:0;white-space:pre-wrap;font-family:Segoe UI,Arial,sans-serif;font-size:12px;color:#334155;'>{html.escape(log.transcript[:4000])}</pre>"
        "</div>"
        if log.transcript
        else ""
    )

    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;max-width:680px;margin:0 auto;padding:16px;'>"
        f"<div style='background:{banner_bg};color:#ffffff;padding:12px 16px;border-radius:8px 8px 0 0;'>"
        f"<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;opacity:0.9;'>FLEET 2.0 AFTER-HOURS AI RECEPTIONIST</div>"
        f"<div style='font-size:17px;font-weight:700;margin-top:2px;'>{html.escape(tier_tag)} ALERT: {html.escape(log.category_display)}</div>"
        "</div>"
        "<div style='border:1px solid #e2e8f0;border-top:none;border-radius:0 0 8px 8px;padding:16px;'>"
        f"<p style='margin:0 0 14px;font-size:14px;line-height:1.5;background:#f8fafc;padding:10px 12px;border-left:4px solid {banner_bg};'>"
        f"<strong>Summary:</strong> {html.escape(log.summary or 'No summary provided.')}</p>"
        f"<table style='width:100%;border-collapse:collapse;font-size:13px;'><tbody>{rows_html}</tbody></table>"
        f"{recording_html}"
        f"{transcript_html}"
        f"<p style='margin:18px 0 0;'><a href='{html.escape(review_url)}' "
        "style='display:inline-block;padding:8px 14px;background:#0f172a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;font-weight:600;'>"
        "Open After-Hours Review Queue &rarr;</a></p>"
        "</div></body></html>"
    )
    return subject, text_body, html_body


def _lock_or_create_call_log(retell_call_id: str) -> tuple[AfterHoursCallLog, bool]:
    """
    Acquire a row-level lock (select_for_update) on AfterHoursCallLog by retell_call_id,
    safely handling concurrent first-insert races via savepoint + IntegrityError retry.
    """
    existing = (
        AfterHoursCallLog.objects.select_for_update()
        .filter(retell_call_id=retell_call_id)
        .first()
    )
    if existing is not None:
        return existing, False
    try:
        with transaction.atomic():
            created = AfterHoursCallLog.objects.create(retell_call_id=retell_call_id)
        locked = AfterHoursCallLog.objects.select_for_update().get(pk=created.pk)
        return locked, True
    except IntegrityError:
        locked = AfterHoursCallLog.objects.select_for_update().get(retell_call_id=retell_call_id)
        return locked, False


def process_retell_webhook_event(
    payload: dict,
    *,
    cfg: AfterHoursSettings | None = None,
) -> dict:
    """
    Idempotently handle Retell post-call webhook events (`call_started`, `call_ended`, `call_analyzed`).
    Uses two-phase atomic locking so duplicate Retell retries NEVER double-send emails or SMS
    and external Gmail API calls never hold a DB row lock.
    """
    settings_obj = cfg if cfg is not None else AfterHoursSettings.get_solo()
    event = str(payload.get("event") or "").strip().lower()
    call = payload.get("call") if isinstance(payload.get("call"), dict) else {}
    retell_call_id = str(call.get("call_id") or payload.get("call_id") or "").strip()[:120]
    if not retell_call_id:
        return {"ok": False, "reason": "missing_call_id", "event": event}

    from_number = str(call.get("from_number") or "").strip()[:32]
    to_number = str(call.get("to_number") or "").strip()[:32]
    started_at = _parse_epoch_ms(call.get("start_timestamp"))
    ended_at = _parse_epoch_ms(call.get("end_timestamp"))

    duration_seconds: int | None = None
    if call.get("duration_ms") is not None:
        try:
            duration_seconds = max(0, int(round(float(call["duration_ms"]) / 1000.0)))
        except (TypeError, ValueError):
            duration_seconds = None
    elif started_at and ended_at:
        duration_seconds = max(0, int(round((ended_at - started_at).total_seconds())))

    metadata = call.get("metadata") if isinstance(call.get("metadata"), dict) else {}
    dyn_vars = (
        call.get("retell_llm_dynamic_variables")
        if isinstance(call.get("retell_llm_dynamic_variables"), dict)
        else {}
    )
    meta_driver_id = str(metadata.get("matched_driver_id") or "").strip()[:40]
    meta_medallion = str(
        metadata.get("matched_medallion") or dyn_vars.get("driver_medallion") or ""
    ).strip().upper()[:30]

    # Fallback lookup before entering lock if metadata was not passed back by Retell
    fallback_match = None
    if not meta_driver_id and not meta_medallion and from_number:
        fallback_match = lookup_caller_by_phone(from_number)

    call_analysis = call.get("call_analysis") if isinstance(call.get("call_analysis"), dict) else {}
    custom = (
        call_analysis.get("custom_analysis_data")
        if isinstance(call_analysis.get("custom_analysis_data"), dict)
        else {}
    )
    has_embedded_analysis = bool(custom or (call_analysis.get("call_summary") or "").strip())

    # On call_started, optionally record minimal stub without sending alerts
    if event == "call_started":
        with transaction.atomic():
            log, _created = _lock_or_create_call_log(retell_call_id)
            if from_number and not log.from_number:
                log.from_number = from_number
            if to_number and not log.to_number:
                log.to_number = to_number
            if started_at and not log.started_at:
                log.started_at = started_at
            if meta_driver_id and not log.matched_driver_id:
                log.matched_driver_id = meta_driver_id
            elif fallback_match and fallback_match["driver_found"] and not log.matched_driver_id:
                log.matched_driver_id = fallback_match["driver_id"][:40]
            if meta_medallion and not log.matched_medallion:
                log.matched_medallion = meta_medallion
            elif fallback_match and fallback_match["driver_medallion"] and not log.matched_medallion:
                log.matched_medallion = fallback_match["driver_medallion"][:30]
            log.save()
        return {"ok": True, "event": event, "call_id": retell_call_id, "dispatched": False}

    should_analyze = event == "call_analyzed" or (event == "call_ended" and has_embedded_analysis)

    raw_category = str(custom.get("category") or "").strip().upper()
    norm_category = CATEGORY_ALIASES.get(raw_category, raw_category)
    is_law_enforcement = _parse_bool(
        custom.get("is_law_enforcement")
        if "is_law_enforcement" in custom
        else custom.get("law_enforcement")
    )
    if norm_category == ALL_ELSE_LAW_ENFORCEMENT_KEY:
        norm_category = CallCategory.ALL_ELSE
        is_law_enforcement = True

    sub_category = str(custom.get("sub_category") or "").strip()[:120]
    caller_name = str(
        custom.get("caller_name") or dyn_vars.get("driver_name") or ""
    ).strip()[:150]
    callback_phone = str(custom.get("callback_phone") or "").strip()[:40]
    hack_license = str(
        custom.get("hack_license")
        or custom.get("hack")
        or dyn_vars.get("driver_hack_license")
        or ""
    ).strip().upper()[:40]
    medallion_reported = re.sub(
        r"\s+",
        "",
        str(
            custom.get("medallion_number")
            or custom.get("medallion_reported")
            or custom.get("medallion")
            or ""
        ),
    ).upper()[:30]
    summary = str(
        custom.get("issue_summary")
        or call_analysis.get("call_summary")
        or custom.get("summary")
        or ""
    ).strip()
    transcript = str(call.get("transcript") or "").strip()
    recording_url = str(call.get("recording_url") or "").strip()[:500]
    transferred_to = str(
        custom.get("transferred_to")
        or call.get("transfer_destination")
        or ""
    ).strip()[:64]

    # When medallion_reported is present and differs from (or fills) matched_medallion,
    # resolve the true medallion & driver from pos_mirror before taking the row lock.
    med_resolution = None
    if should_analyze and medallion_reported and (not meta_medallion or meta_medallion != medallion_reported):
        med_resolution = resolve_medallion_from_pos_mirror(
            medallion_reported,
            from_number=from_number,
        )

    now = timezone.now()
    email_plan: tuple[int, list[str], tuple[str, str, str]] | None = None
    queued_alert_sms = False
    queued_driver_sms = False

    with transaction.atomic():
        log, _created = _lock_or_create_call_log(retell_call_id)

        if from_number:
            log.from_number = from_number
        if to_number:
            log.to_number = to_number
        if started_at:
            log.started_at = started_at
        elif not log.started_at:
            log.started_at = now
        if ended_at:
            log.ended_at = ended_at
        if duration_seconds is not None:
            log.duration_seconds = duration_seconds
        if transcript:
            log.transcript = transcript
        if recording_url:
            log.recording_url = recording_url

        if meta_driver_id:
            log.matched_driver_id = meta_driver_id
        elif fallback_match and fallback_match["driver_id"] and not log.matched_driver_id:
            log.matched_driver_id = fallback_match["driver_id"][:40]

        if meta_medallion:
            log.matched_medallion = meta_medallion
        elif fallback_match and fallback_match["driver_medallion"] and not log.matched_medallion:
            log.matched_medallion = fallback_match["driver_medallion"][:30]

        if not caller_name and fallback_match and fallback_match["driver_name"]:
            caller_name = fallback_match["driver_name"][:150]
        if not hack_license and fallback_match and fallback_match["driver_hack_license"]:
            hack_license = fallback_match["driver_hack_license"][:40]

        if should_analyze and medallion_reported and (
            not log.matched_medallion
            or re.sub(r"\s+", "", log.matched_medallion).upper() != medallion_reported
        ):
            if med_resolution is not None:
                log.matched_medallion = med_resolution["medallion_no"][:30]
                if med_resolution["driver_id"]:
                    log.matched_driver_id = med_resolution["driver_id"][:40]
                if not hack_license and med_resolution["hack_license"]:
                    hack_license = med_resolution["hack_license"][:40]
                if not caller_name and med_resolution["driver_name"]:
                    caller_name = med_resolution["driver_name"][:150]

        if event == "call_ended":
            log.ended_event_received_at = log.ended_event_received_at or now

        if should_analyze:
            log.analyzed_event_received_at = log.analyzed_event_received_at or now
            if norm_category:
                log.category = norm_category[:64]
            if sub_category:
                log.sub_category = sub_category
            log.is_law_enforcement = is_law_enforcement
            if caller_name:
                log.caller_name = caller_name
            if callback_phone:
                log.callback_phone = callback_phone
            if hack_license:
                log.hack_license = hack_license
            if medallion_reported:
                log.medallion_reported = medallion_reported
            if summary:
                log.summary = summary
            if transferred_to:
                log.transferred_to = transferred_to

            tier = settings_obj.resolve_alert_tier(
                log.category,
                is_law_enforcement=log.is_law_enforcement,
            )
            log.alert_tier = tier

            # Dispatch only when AfterHoursSettings.is_enabled is True
            if settings_obj.is_enabled:
                # 1. Emergency Alert SMS via apps/sms/ queue
                if tier == AlertTier.EMERGENCY and not log.alert_sms_sent:
                    sms_recipients = settings_obj.get_emergency_sms_list()
                    if sms_recipients:
                        sms_body = build_emergency_alert_sms(log)
                        enqueued = _queue_sms_messages(
                            label=f"After-Hours Emergency ({log.retell_call_id[:24]})",
                            recipients=[
                                {
                                    "phone": phone,
                                    "body": sms_body,
                                    "dedup_key": f"after_hours:emergency:{log.retell_call_id}:{phone}",
                                    "medallion_no": log.effective_medallion,
                                    "hack_license": log.hack_license,
                                    "driver_name": log.caller_name,
                                }
                                for phone in sms_recipients
                            ],
                        )
                        if enqueued:
                            log.alert_sms_sent = True
                            queued_alert_sms = True

                # 2. Driver Auto-SMS (Tow / Driver Not Auth / Accident) via apps/sms/ queue
                if not log.driver_sms_sent:
                    driver_phone = clean_phone(log.from_number)
                    tpl_key, driver_body = render_driver_auto_sms(log, settings_obj)
                    if driver_phone and tpl_key and driver_body:
                        enqueued = _queue_sms_messages(
                            label=f"After-Hours Driver SMS ({tpl_key})",
                            recipients=[
                                {
                                    "phone": driver_phone,
                                    "body": driver_body,
                                    "dedup_key": f"after_hours:driver:{log.retell_call_id}:{tpl_key}",
                                    "medallion_no": log.effective_medallion,
                                    "hack_license": log.hack_license,
                                    "driver_name": log.caller_name,
                                }
                            ],
                        )
                        if enqueued:
                            log.driver_sms_sent = True
                            queued_driver_sms = True

                # 3. Atomically claim Alert Email dispatch (sent outside DB lock below)
                if not log.alert_email_sent and log.alert_email_claimed_at is None:
                    email_recipients: list[str] = []
                    if tier == AlertTier.EMERGENCY:
                        email_recipients = settings_obj.get_emergency_email_list()
                    elif tier == AlertTier.ROUTINE:
                        email_recipients = settings_obj.get_routine_email_list()
                    if email_recipients:
                        log.alert_email_claimed_at = now
                        email_plan = (
                            log.pk,
                            email_recipients,
                            build_alert_email_payload(log),
                        )

        log.save()

    email_sent = False
    if email_plan is not None:
        log_pk, recipients, (subject, text_body, html_body) = email_plan
        try:
            send_configured_email(
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                recipients=recipients,
                timeout=WEBHOOK_EMAIL_TIMEOUT_SECONDS,
            )
            AfterHoursCallLog.objects.filter(pk=log_pk).update(
                alert_email_sent=True,
                alert_email_error="",
            )
            email_sent = True
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)[:350]
            logger.exception("Failed sending After-Hours alert email for %s", retell_call_id)
            AfterHoursCallLog.objects.filter(pk=log_pk).update(
                alert_email_claimed_at=None,
                alert_email_error=err_msg,
            )

    invalidate_after_hours_cache()

    # Automatic QML Driver Leasing Lead Handoff (Source 2 — idempotent per retell_call_id)
    lead_handoff_outcome = None
    if should_analyze and log.category == CallCategory.LEASING_TAXIS:
        try:
            from apps.crm.lead_services import ingest_lead
            from apps.crm.models import CrmLead, normalize_lead_phone

            handoff_phone = (
                normalize_lead_phone(log.callback_phone)
                or normalize_lead_phone(log.from_number)
            )
            if handoff_phone:
                handoff_res = ingest_lead(
                    phone=handoff_phone,
                    full_name=log.caller_name,
                    hack_license=log.hack_license,
                    source=CrmLead.Source.AFTER_HOURS_AI,
                    priority=CrmLead.Priority.HOT,
                    notes=log.summary,
                    source_after_hours_call=log,
                    skip_active_drivers=False,
                    idempotency_key=f"retell:{log.retell_call_id}",
                )
                lead_handoff_outcome = handoff_res.get("outcome")
        except Exception:  # noqa: BLE001
            logger.exception("CRM leasing lead handoff failed for %s", retell_call_id)

    return {
        "ok": True,
        "event": event,
        "call_id": retell_call_id,
        "analyzed": should_analyze,
        "alert_tier": log.alert_tier,
        "email_sent": email_sent,
        "alert_sms_queued": queued_alert_sms,
        "driver_sms_queued": queued_driver_sms,
        "crm_lead_handoff": lead_handoff_outcome,
    }


def load_driver_card_for_call(call_log: AfterHoursCallLog) -> dict | None:
    """
    Load live pos_mirror driver & medallion details for the expandable drawer in /ops/after-hours/.
    Strictly 1-3 lightweight queries on demand (never run for all rows on list render).
    """
    drv: PosDriver | None = None
    raw_id = (call_log.matched_driver_id or "").strip()
    if raw_id and raw_id.isdigit():
        drv = PosDriver.objects.filter(driver_id=int(raw_id)).first()

    if drv is None and (call_log.hack_license or "").strip():
        drv = (
            PosDriver.objects.filter(hack_license__iexact=call_log.hack_license.strip())
            .order_by("status_id", "-driver_id")
            .first()
        )

    med_no = (call_log.matched_medallion or call_log.medallion_reported or "").strip().upper()
    if not med_no and drv and drv.medallion_no:
        med_no = drv.medallion_no.strip().upper()

    lease_card: PosDriverLeaseCard | None = None
    hack_for_lc = (drv.hack_license if drv else call_log.hack_license) or ""
    if hack_for_lc.strip():
        lease_card = (
            PosDriverLeaseCard.objects.filter(
                hack_license__iexact=hack_for_lc.strip(),
                status_id__in=[0, 1],
            )
            .order_by("status_id", "-card_dated")
            .first()
        )
        if not med_no and lease_card:
            med_no = (lease_card.medallion_no or "").strip().upper()

    med: PosMedallion | None = None
    if med_no:
        med = (
            PosMedallion.objects.filter(medallion_no__iexact=med_no)
            .order_by("status_id", "-taxi_id")
            .first()
        )

    if drv is None and med is None and lease_card is None:
        return None

    vehicle_parts = [
        p.strip()
        for p in (
            med.make_year if med else "",
            med.maker if med else "",
            med.model if med else "",
        )
        if p and p.strip()
    ]
    return {
        "driver_id": drv.driver_id if drv else None,
        "full_name": (drv.full_name if drv else (lease_card.driver_name if lease_card else "")) or "-",
        "hack_license": (drv.hack_license if drv else (lease_card.hack_license if lease_card else "")) or "-",
        "cell_phone": (drv.cell_phone if drv else "") or "-",
        "email": (drv.email if drv else "") or "-",
        "status_label": (
            "Primary Active"
            if (drv and drv.status_id == 0)
            else ("Secondary Active" if (drv and drv.status_id == 1) else (lease_card.role_label if lease_card else "Inactive"))
        ),
        "lease_type": (drv.lease_type_txt if drv else "") or "-",
        "balance": drv.balance if drv else None,
        "medallion_no": (med.medallion_no if med else med_no) or "-",
        "plate": (med.plate if med else (drv.plate if drv else "")) or "-",
        "vehicle_summary": " ".join(vehicle_parts) or "-",
        "wav_accessible": bool(med.wav_accessible) if med else False,
        "owner_name": (med.owner_name if med else "") or "-",
    }


def get_after_hours_ops_scorecard_summary() -> dict:
    """Lightweight cached count of unreviewed After-Hours calls for /ops/ Operations Scorecard."""
    def _build() -> dict:
        try:
            from django.db.models import Count, Q

            agg = AfterHoursCallLog.objects.filter(
                status=AfterHoursCallLog.Status.NEW
            ).aggregate(
                new_total=Count("id"),
                new_emergency=Count("id", filter=Q(alert_tier=AlertTier.EMERGENCY)),
                new_law_enforcement=Count("id", filter=Q(is_law_enforcement=True)),
            )
            return {
                "new_total": int(agg["new_total"] or 0),
                "new_emergency": int(agg["new_emergency"] or 0),
                "new_law_enforcement": int(agg["new_law_enforcement"] or 0),
            }
        except DatabaseError:
            return {"new_total": 0, "new_emergency": 0, "new_law_enforcement": 0}

    return cached_call(CACHE_NS_AFTER_HOURS, "ops_scorecard", _build, timeout=120)
