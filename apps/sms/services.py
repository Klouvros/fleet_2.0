"""JustCall SMS v2.1 API client, audience resolver, batch worker, and daily automations."""

import hashlib
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlparse

import requests
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DatabaseError, connection, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.balances.services import normalize_lease_type
from apps.core.cache_utils import invalidate_ops_dashboard_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.inspections.services import _safe_valid_date
from apps.pos_mirror.models import PosDriver, PosDriverLeaseCard, PosMedallion
from apps.sms.models import (
    ALLOWED_MMS_CONTENT_TYPES,
    MAX_SMS_LENGTH,
    MMS_SEGMENT_EQUIVALENT,
    JustCallSettings,
    SmsAutomationRule,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMediaAsset,
    SmsMessageLog,
    SmsUnsubscribedPhone,
)

JUSTCALL_SEND_URL = "https://api.justcall.io/v2.1/texts/new"
JUSTCALL_BLACKLIST_URL = "https://api.justcall.io/v2.1/contacts/blacklist"
JUSTCALL_CONTACT_STATUS_URL = "https://api.justcall.io/v2.1/contacts/status"
_JUSTCALL_UNSUBSCRIBED_MARKERS = (
    "unsubscrib",
    "opt-out",
    "opted out",
    "opt out",
    "do not message",
    "dnm",
    "blacklist",
    "blocklist",
    "replied stop",
)
ALLOWED_MMS_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif"})
MAX_MMS_FILES = 10
MAX_MMS_TOTAL_BYTES = 5 * 1024 * 1024
MERGE_TAG_PATTERN = re.compile(
    r"\{(NAME|DRIVER_NAME|FULL_NAME|MEDALLION|HACK|LEASE_TYPE|INSPECTION|MILERUN|STATE_INSPECTION)\}",
    re.IGNORECASE,
)

DUE_FILTER_CHOICES = (
    ("", "Any Due Date"),
    ("OVERDUE", "Any Overdue Inspection"),
    ("ANY_7D", "Any Inspection (Next 7d)"),
    ("ANY_14D", "Any Inspection (Next 14d)"),
    ("ANY_30D", "Any Inspection (Next 30d)"),
    ("TLC_OVERDUE", "TLC Inspection (Overdue)"),
    ("TLC_7D", "TLC Inspection (Next 7d)"),
    ("TLC_14D", "TLC Inspection (Next 14d)"),
    ("TLC_30D", "TLC Inspection (Next 30d)"),
    ("MILE_OVERDUE", "Mile Run (Overdue)"),
    ("MILE_7D", "Mile Run (Next 7d)"),
    ("MILE_14D", "Mile Run (Next 14d)"),
    ("MILE_30D", "Mile Run (Next 30d)"),
    ("STATE_OVERDUE", "State Inspection (Overdue)"),
    ("STATE_7D", "State Inspection (Next 7d)"),
    ("STATE_14D", "State Inspection (Next 14d)"),
    ("STATE_30D", "State Inspection (Next 30d)"),
)
DUE_FILTER_LABELS = dict(DUE_FILTER_CHOICES)

_DUE_DATE_FIELDS_BY_PREFIX = {
    "TLC": ("tlc_inspection_date",),
    "MILE": ("mile_run_date",),
    "STATE": ("state_inspection_date",),
    "ANY": ("tlc_inspection_date", "mile_run_date", "state_inspection_date"),
}

# 3GPP TS 23.038 GSM-7 character sets
GSM7_BASIC_CHARS = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ "
    "!\"#¤%&'()*+,-./0123456789:;<=>?¡"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿"
    "abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM7_EXT_CHARS = frozenset("^{}\\[~]|€")
GSM7_REPLACEMENTS: dict[str, str] = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "`": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    "\u2014": "-",
    "\u2013": "-",
    "\u2212": "-",
    "\u2012": "-",
    "\u2015": "-",
    "\u2026": "...",
    "\u00a0": " ",
    "\u202f": " ",
    "\u2000": " ",
    "\u2001": " ",
    "\u2002": " ",
    "\u2003": " ",
    "\u2004": " ",
    "\u2005": " ",
    "\u2006": " ",
    "\u2007": " ",
    "\u2008": " ",
    "\u2009": " ",
    "\u200a": " ",
    "\u3000": " ",
    "\t": " ",
    "\u200b": "",
    "\u200c": "",
    "\u200d": "",
    "\ufeff": "",
    "\u2022": "-",
    "\u00b7": "-",
}
_GSM7_TRANS = str.maketrans(GSM7_REPLACEMENTS)


def sanitize_sms_gsm7(text: str | None) -> str:
    """
    Normalize common copy-pasted non-GSM-7 punctuation (smart quotes, em/en-dashes,
    tabs, backticks, NBSP, zero-width chars, bullets) to plain GSM-7 ASCII.
    """
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.translate(_GSM7_TRANS)


def estimate_sms_segments(text: str | None, *, has_mms: bool = False) -> dict:
    """
    Compute GSM-7 vs UCS-2 encoding and exact SMS segment count after GSM-7 sanitization.
    MMS messages count as a flat MMS_SEGMENT_EQUIVALENT (3) segment-equivalents.
    """
    sanitized = sanitize_sms_gsm7(text).strip()
    septets = 0
    non_gsm_chars: list[str] = []
    seen_non_gsm: set[str] = set()
    for ch in sanitized:
        if ch in GSM7_BASIC_CHARS:
            septets += 1
        elif ch in GSM7_EXT_CHARS:
            septets += 2
        else:
            if ch not in seen_non_gsm:
                seen_non_gsm.add(ch)
                non_gsm_chars.append(ch)

    is_unicode = bool(non_gsm_chars)
    chars = len(sanitized)
    if chars == 0:
        text_segments = 0
    elif is_unicode:
        text_segments = 1 if chars <= 70 else math.ceil(chars / 67)
    else:
        text_segments = 1 if septets <= 160 else math.ceil(septets / 153)

    segments = MMS_SEGMENT_EQUIVALENT if has_mms else text_segments
    return {
        "sanitized": sanitized,
        "chars": chars,
        "septets": septets,
        "encoding": "UCS-2" if is_unicode else "GSM-7",
        "text_segments": text_segments,
        "segments": segments,
        "has_mms": bool(has_mms),
        "non_gsm_chars": non_gsm_chars,
    }


def compute_sms_body_hash(body: str | None) -> str:
    """Return SHA-256 hex digest of GSM-7-sanitized, trimmed SMS body."""
    normalized = sanitize_sms_gsm7(body).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def has_recent_duplicate_sms(phone: str, body: str, *, hours: int = 24) -> bool:
    """
    Return True if an identical (phone, body) SMS was already SENT within `hours`.
    """
    cleaned_phone = clean_phone(phone)
    sanitized_body = sanitize_sms_gsm7(body).strip()
    if not cleaned_phone or not sanitized_body:
        return False
    bhash = compute_sms_body_hash(sanitized_body)
    cutoff = timezone.now() - timedelta(hours=hours)
    return (
        SmsMessageLog.objects.filter(
            phone=cleaned_phone,
            status=SmsMessageLog.Status.SENT,
            created_at__gte=cutoff,
        )
        .filter(Q(body_hash=bhash) | Q(body_hash="", message_body=sanitized_body))
        .exists()
    )


def get_sms_segments_sent_today(today: date | None = None) -> int:
    """Return total SMS segment-equivalents marked SENT today (America/New_York)."""
    try:
        today_ny = today or eastern_today()
        start_of_today = datetime(
            today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ
        )
        end_of_today = start_of_today + timedelta(days=1)
        total = (
            SmsMessageLog.objects.filter(
                status=SmsMessageLog.Status.SENT,
                created_at__gte=start_of_today,
                created_at__lt=end_of_today,
            ).aggregate(total=Sum("segment_count"))["total"]
            or 0
        )
        return int(total)
    except DatabaseError:
        return 0


def detect_image_content_type(header_bytes: bytes) -> str:
    """Strictly detect JPEG, PNG, or GIF from magic bytes (rejects SVG, HTML, text, executables)."""
    if not header_bytes:
        return ""
    if header_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return ""


def parse_and_validate_media_urls(raw: str) -> list[str]:
    """Parse optional comma/newline-separated public HTTPS image URLs."""
    tokens = [tok.strip() for tok in re.split(r"[\r\n,]+", raw or "") if tok.strip()]
    urls: list[str] = []
    seen: set[str] = set()
    for url in tokens:
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise ValueError(
                f"Invalid media URL '{url[:80]}'. Only public https:// image URLs are allowed."
            )
        if url not in seen:
            seen.add(url)
            urls.append(url)
    if len(urls) > MAX_MMS_FILES:
        raise ValueError(f"At most {MAX_MMS_FILES} MMS images can be attached per message.")
    return urls


def save_uploaded_mms_files(
    uploaded_files,
    *,
    uploaded_by=None,
    existing_media_urls: str = "",
    base_url: str | None = None,
) -> str:
    """
    Validate uploaded MMS images (JPG/PNG/GIF magic bytes + extension, max 10 total, <= 5 MB total),
    persist SmsMediaAsset rows, and return combined comma-separated public HTTPS URLs.
    """
    urls = parse_and_validate_media_urls(existing_media_urls)
    files = [f for f in (uploaded_files or []) if f]
    if not files:
        return ",".join(urls)

    if len(urls) + len(files) > MAX_MMS_FILES:
        raise ValueError(f"At most {MAX_MMS_FILES} MMS images can be attached per message.")

    validated: list[tuple[object, str, str, int]] = []
    cumulative_bytes = 0
    for f in files:
        orig_name = os.path.basename(getattr(f, "name", "") or "image")[:200]
        ext = os.path.splitext(orig_name)[1].lower()
        if ext not in ALLOWED_MMS_EXTENSIONS:
            raise ValueError(
                f"Unsupported file '{orig_name}'. Only JPG, PNG, and GIF images are allowed for MMS."
            )

        size = int(getattr(f, "size", 0) or 0)
        if size <= 0:
            raise ValueError(f"Uploaded file '{orig_name}' is empty.")
        cumulative_bytes += size
        if cumulative_bytes > MAX_MMS_TOTAL_BYTES:
            raise ValueError("Total MMS attachment size cannot exceed 5 MB.")

        pos = f.tell() if hasattr(f, "tell") else 0
        header = f.read(16)
        if hasattr(f, "seek"):
            f.seek(pos)

        detected_ct = detect_image_content_type(header)
        if detected_ct not in ALLOWED_MMS_CONTENT_TYPES:
            raise ValueError(
                f"File '{orig_name}' is not a valid JPG, PNG, or GIF image."
            )

        validated.append((f, orig_name, detected_ct, size))

    for f, orig_name, detected_ct, size in validated:
        asset = SmsMediaAsset(
            original_filename=orig_name,
            content_type=detected_ct,
            size_bytes=size,
            uploaded_by=uploaded_by,
        )
        asset.file.save(orig_name, f, save=False)
        asset.save()
        pub_url = asset.get_public_url(base_url=base_url)
        if pub_url not in urls:
            urls.append(pub_url)

    return ",".join(urls)


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection on CSV exports."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def clean_email(raw: str | None) -> str:
    """Return a normalized valid email address or empty string."""
    text = (raw or "").strip()
    if not text:
        return ""
    for candidate in re.split(r"[,\s;]+", text):
        cleaned = candidate.strip().lower()
        if not cleaned or "@" not in cleaned:
            continue
        try:
            validate_email(cleaned)
            return cleaned
        except ValidationError:
            continue
    return ""


def parse_eastern_schedule_datetime(raw: str | None) -> datetime | None:
    """
    Parse a datetime string (typically YYYY-MM-DDTHH:MM from datetime-local input)
    in America/New_York Eastern Time and return an aware UTC datetime, or None if blank.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    normalized = cleaned.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("Enter a valid scheduled date and time (Eastern Time).") from exc
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=EASTERN_TZ)
    return parsed.astimezone(dt_timezone.utc)


def clean_phone(raw) -> str:
    """
    Normalize US phone numbers to E.164 (+1XXXXXXXXXX).
    - 10 digits -> "+1" + digits
    - 11 digits starting with "1" -> "+" + digits
    - Otherwise -> ""
    """
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return ""


def format_inspection_display(dt: datetime | date | None) -> str:
    """
    Format TLC inspection appointment datetime in America/New_York as:
    "MM/DD/YYYY at h:mm AM/PM" (e.g., "12/18/2026 at 9:30 AM").
    Returns "" if dt is None.
    """
    if dt is None:
        return ""
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return dt.strftime("%m/%d/%Y")
    eastern_dt = to_eastern(dt)
    if eastern_dt is None:
        return ""
    hour_12 = eastern_dt.hour % 12 or 12
    return f"{eastern_dt.strftime('%m/%d/%Y')} at {hour_12}:{eastern_dt.strftime('%M %p')}"


def format_date_mmddyyyy(val: date | datetime | None) -> str:
    """Format a Mile Run or State Inspection date as MM/DD/YYYY."""
    if val is None:
        return ""
    if isinstance(val, datetime):
        converted = to_eastern(val)
        return converted.strftime("%m/%d/%Y") if converted else ""
    return val.strftime("%m/%d/%Y")


def render_comms_template(template: str, driver: dict) -> str:
    """
    Case-insensitive merge tag replacement across SMS and Driver Email:
    {NAME}, {driver_name}, {FULL_NAME}, {MEDALLION}, {hack}, {lease_type},
    {INSPECTION}, {MILERUN}, {STATE_INSPECTION}.
    Missing names fall back to "Driver"; missing dates fall back to "[No Date]".
    """
    first = (driver.get("name") or driver.get("first_name") or "").strip()
    full_name = (
        driver.get("full_name")
        or driver.get("driver_name")
        or first
        or ""
    ).strip() or "Driver"
    short_name = first or full_name or "Driver"
    medallion = (driver.get("medallion") or driver.get("medallion_no") or "").strip()
    hack = (driver.get("hack_license") or driver.get("hack") or "").strip()
    lease_type = (driver.get("lease_type") or driver.get("lease_type_txt") or "").strip()
    inspection = (driver.get("inspection") or "").strip() or "[No Date]"
    milerun = (driver.get("milerun") or "").strip() or "[No Date]"
    state_insp = (driver.get("state_inspection") or "").strip() or "[No Date]"

    mapping = {
        "NAME": short_name,
        "DRIVER_NAME": full_name,
        "FULL_NAME": full_name,
        "MEDALLION": medallion,
        "HACK": hack,
        "LEASE_TYPE": lease_type,
        "INSPECTION": inspection,
        "MILERUN": milerun,
        "STATE_INSPECTION": state_insp,
    }

    def _replace(match: re.Match) -> str:
        return mapping[match.group(1).upper()]

    return MERGE_TAG_PATTERN.sub(_replace, template or "")


def resolve_sms_template(template: str, driver: dict) -> str:
    """Backward-compatible wrapper for SMS merge tag replacement."""
    return render_comms_template(template, driver)


def _parse_429_wait_seconds(headers, retry_count: int) -> int:
    """Header-aware 429 backoff: checks X-Rate-Limit-Burst-Reset then Retry-After."""
    lower_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    for header_name in ("x-rate-limit-burst-reset", "retry-after"):
        raw = lower_headers.get(header_name)
        if not raw:
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        return max(5, min(65, math.ceil(val) + 1))
    return 15 if retry_count == 0 else 45


def is_justcall_unsubscribed_error(error_text: str | None) -> bool:
    """Return True when a JustCall error message indicates an unsubscribed / DNM / blacklisted recipient."""
    low = (error_text or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in _JUSTCALL_UNSUBSCRIBED_MARKERS)


def record_unsubscribed_phone(
    phone: str,
    error_text: str = "",
    *,
    restriction_type: str = "dnm",
) -> SmsUnsubscribedPhone | None:
    """Idempotently record or re-flag an unsubscribed/restricted phone number."""
    cleaned = clean_phone(phone)
    if not cleaned:
        return None
    try:
        obj, created = SmsUnsubscribedPhone.objects.get_or_create(
            phone=cleaned,
            defaults={
                "restriction_type": (restriction_type or "dnm")[:40],
                "last_error": (error_text or "")[:350],
                "is_resolved": False,
            },
        )
        if not created:
            obj.restriction_type = (restriction_type or obj.restriction_type or "dnm")[:40]
            if error_text:
                obj.last_error = error_text[:350]
            obj.is_resolved = False
            obj.resolved_at = None
            obj.resolved_by = None
            obj.save(
                update_fields=[
                    "restriction_type",
                    "last_error",
                    "is_resolved",
                    "resolved_at",
                    "resolved_by",
                    "last_detected_at",
                ]
            )
        invalidate_ops_dashboard_cache()
        return obj
    except DatabaseError:
        return None


def mark_phone_subscribed(
    phone: str,
    *,
    resolved_by=None,
    note: str = "",
) -> bool:
    """Auto-clear any unresolved SmsUnsubscribedPhone entry once a number is unblocked or accepts SMS."""
    cleaned = clean_phone(phone)
    if not cleaned:
        return False
    try:
        updated = SmsUnsubscribedPhone.objects.filter(
            phone=cleaned, is_resolved=False
        ).update(
            is_resolved=True,
            resolved_at=timezone.now(),
            resolved_by=resolved_by,
            last_unblock_result=(note or "Resolved")[:350],
        )
        if updated:
            invalidate_ops_dashboard_cache()
        return bool(updated)
    except DatabaseError:
        return False


def _extract_justcall_error(response) -> str:
    err_detail = f"JustCall API HTTP {response.status_code}"
    try:
        parsed_err = response.json()
        if isinstance(parsed_err, dict):
            msg = parsed_err.get("message") or parsed_err.get("error") or ""
            if msg:
                err_detail = f"{err_detail}: {str(msg).strip()}"
    except ValueError:
        snippet = (response.text or "").strip()[:150]
        if snippet:
            err_detail = f"{err_detail}: {snippet}"
    return err_detail[:350]


def unblock_justcall_contact(
    phone: str,
    settings_obj: JustCallSettings | None = None,
) -> dict:
    """
    Attempt to remove a phone number from JustCall's DNM / Blacklist suppression lists via
    JustCall v2.1 API (`PUT /v2.1/contacts/status`).
    Note: Removes JustCall-level DNM/Blacklist restrictions; carrier-level STOP blocks still
    require the driver to text START to QML's JustCall number.
    """
    config = settings_obj if settings_obj is not None else JustCallSettings.get_solo()
    if not config.is_configured:
        return {
            "success": False,
            "status_code": 0,
            "message": "",
            "error": "JustCall API credentials are not configured.",
        }

    cleaned_phone = clean_phone(phone)
    if not cleaned_phone:
        return {
            "success": False,
            "status_code": 0,
            "message": "",
            "error": "Invalid phone number.",
        }

    try:
        api_key = config.get_api_key()
        api_secret = config.get_api_secret()
    except ValueError:
        return {
            "success": False,
            "status_code": 0,
            "message": "",
            "error": "Unable to decrypt stored JustCall API credentials.",
        }

    headers = {
        "Authorization": f"{api_key}:{api_secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    now = timezone.now()
    # Primary v2.1 payload removing both dnm and blacklist restrictions
    primary_payload = {
        "contact_number": cleaned_phone,
        "remove_from": ["dnm", "blacklist"],
    }
    try:
        resp = requests.put(
            JUSTCALL_CONTACT_STATUS_URL,
            json=primary_payload,
            headers=headers,
            timeout=15,
        )
    except requests.Timeout:
        res = {
            "success": False,
            "status_code": 0,
            "message": "",
            "error": "JustCall unblock request timed out (15s).",
        }
        _save_unblock_attempt(cleaned_phone, now, res["error"])
        return res
    except requests.RequestException as exc:
        res = {
            "success": False,
            "status_code": 0,
            "message": "",
            "error": f"JustCall unblock network error: {exc.__class__.__name__}",
        }
        _save_unblock_attempt(cleaned_phone, now, res["error"])
        return res

    if resp.status_code in (200, 201, 204):
        msg = "Removed from JustCall DNM/Blacklist."
        _save_unblock_attempt(cleaned_phone, now, msg)
        return {"success": True, "status_code": resp.status_code, "message": msg, "error": ""}

    # Schema fallback for accounts expecting single-status PUT payloads
    if resp.status_code in (400, 422):
        any_ok = False
        last_err = _extract_justcall_error(resp)
        for st in ("dnm", "blacklist"):
            try:
                fb_resp = requests.put(
                    JUSTCALL_CONTACT_STATUS_URL,
                    json={
                        "contact_number": cleaned_phone,
                        "status": st,
                        "remove_from": True,
                    },
                    headers=headers,
                    timeout=15,
                )
            except requests.RequestException as exc:
                last_err = f"JustCall unblock network error: {exc.__class__.__name__}"
                continue
            if fb_resp.status_code in (200, 201, 204):
                any_ok = True
            else:
                last_err = _extract_justcall_error(fb_resp)
        if any_ok:
            msg = "Removed from JustCall DNM/Blacklist."
            _save_unblock_attempt(cleaned_phone, now, msg)
            return {"success": True, "status_code": 200, "message": msg, "error": ""}
        _save_unblock_attempt(cleaned_phone, now, last_err)
        return {"success": False, "status_code": resp.status_code, "message": "", "error": last_err}

    err = _extract_justcall_error(resp)
    _save_unblock_attempt(cleaned_phone, now, err)
    return {"success": False, "status_code": resp.status_code, "message": "", "error": err}


def _save_unblock_attempt(phone: str, attempt_at: datetime, result_text: str) -> None:
    try:
        SmsUnsubscribedPhone.objects.filter(phone=phone).update(
            last_unblock_attempt_at=attempt_at,
            last_unblock_result=(result_text or "")[:350],
        )
    except DatabaseError:
        pass


def sync_justcall_restricted_contacts(
    settings_obj: JustCallSettings | None = None,
    *,
    auto_unblock_active: bool = False,
    actor=None,
) -> dict:
    """
    Fetch JustCall's DNM / Blacklist restricted contacts (`GET /v2.1/contacts/blacklist`),
    cross-reference against live active Bekman's drivers, record any active drivers found,
    and optionally attempt JustCall API unblock on every restricted active driver.
    """
    config = settings_obj if settings_obj is not None else JustCallSettings.get_solo()
    if not config.is_configured:
        return {
            "success": False,
            "error": "JustCall API credentials are not configured.",
            "fetched_total": 0,
            "active_restricted_found": 0,
            "unblocked_count": 0,
            "unblock_failed_count": 0,
        }

    try:
        api_key = config.get_api_key()
        api_secret = config.get_api_secret()
    except ValueError:
        return {
            "success": False,
            "error": "Unable to decrypt stored JustCall API credentials.",
            "fetched_total": 0,
            "active_restricted_found": 0,
            "unblocked_count": 0,
            "unblock_failed_count": 0,
        }

    headers = {
        "Authorization": f"{api_key}:{api_secret}",
        "Accept": "application/json",
    }

    restricted_by_phone: dict[str, str] = {}
    fetched_total = 0
    for page in range(10):
        params = [
            ("across_team", "true"),
            ("per_page", "500"),
            ("page", str(page)),
            ("status[]", "dnm"),
            ("status[]", "blacklist"),
        ]
        try:
            resp = requests.get(
                JUSTCALL_BLACKLIST_URL,
                params=params,
                headers=headers,
                timeout=15,
            )
        except requests.Timeout:
            return {
                "success": False,
                "error": "JustCall blacklist fetch timed out (15s).",
                "fetched_total": fetched_total,
                "active_restricted_found": 0,
                "unblocked_count": 0,
                "unblock_failed_count": 0,
            }
        except requests.RequestException as exc:
            return {
                "success": False,
                "error": f"JustCall blacklist network error: {exc.__class__.__name__}",
                "fetched_total": fetched_total,
                "active_restricted_found": 0,
                "unblocked_count": 0,
                "unblock_failed_count": 0,
            }

        if resp.status_code not in (200, 201):
            return {
                "success": False,
                "error": _extract_justcall_error(resp),
                "fetched_total": fetched_total,
                "active_restricted_found": 0,
                "unblocked_count": 0,
                "unblock_failed_count": 0,
            }

        try:
            payload = resp.json()
        except ValueError:
            break

        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list) or not items:
            break

        fetched_total += len(items)
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_num = (
                item.get("contact_number")
                or item.get("phone_number")
                or item.get("phone")
                or ""
            )
            cleaned = clean_phone(raw_num)
            if not cleaned:
                continue
            raw_status = item.get("status") or item.get("restriction_type") or "dnm"
            if isinstance(raw_status, list):
                st_str = ",".join(str(x).strip().lower() for x in raw_status if x) or "dnm"
            else:
                st_str = str(raw_status).strip().lower() or "dnm"
            restricted_by_phone[cleaned] = st_str[:40]

        if len(items) < 500:
            break

    active_rows = _load_active_medallion_and_driver_rows()
    active_phones = {r["phone"] for r in active_rows if r.get("phone")}

    matched_active = {
        phone: st for phone, st in restricted_by_phone.items() if phone in active_phones
    }
    unblocked_count = 0
    unblock_failed_count = 0

    for phone, st in matched_active.items():
        record_unsubscribed_phone(
            phone,
            f"Listed in JustCall restricted contacts ({st.upper()})",
            restriction_type=st,
        )
        if auto_unblock_active:
            ub = unblock_justcall_contact(phone, settings_obj=config)
            if ub["success"]:
                mark_phone_subscribed(
                    phone,
                    resolved_by=actor,
                    note="Unblocked via JustCall API sync",
                )
                unblocked_count += 1
            else:
                unblock_failed_count += 1

    return {
        "success": True,
        "error": "",
        "fetched_total": fetched_total,
        "active_restricted_found": len(matched_active),
        "unblocked_count": unblocked_count,
        "unblock_failed_count": unblock_failed_count,
    }


def get_active_unsubscribed_drivers() -> list[dict]:
    """
    Return currently active Bekman's drivers whose cell phone is flagged unresolved in
    SmsUnsubscribedPhone. Former / inactive drivers are automatically omitted.
    """
    try:
        flagged = {
            obj.phone: obj
            for obj in SmsUnsubscribedPhone.objects.filter(is_resolved=False).order_by(
                "-last_detected_at"
            )
        }
    except DatabaseError:
        return []
    if not flagged:
        return []

    active_rows = _load_active_medallion_and_driver_rows()
    by_phone: dict[str, dict] = {}
    for r in active_rows:
        phone = r.get("phone") or ""
        if not phone or phone not in flagged:
            continue
        existing = by_phone.get(phone)
        if existing is None:
            obj = flagged[phone]
            by_phone[phone] = {
                "id": obj.pk,
                "phone": phone,
                "medallions": [r["medallion"]] if r.get("medallion") else [],
                "driver_name": r.get("full_name") or r.get("name") or "Driver",
                "hack_license": r.get("hack_license") or "",
                "email": r.get("email") or "",
                "restriction_type": obj.restriction_type or "dnm",
                "last_error": obj.last_error or "",
                "last_detected_at": obj.last_detected_at,
                "last_unblock_attempt_at": obj.last_unblock_attempt_at,
                "last_unblock_result": obj.last_unblock_result or "",
            }
        else:
            med = r.get("medallion")
            if med and med not in existing["medallions"]:
                existing["medallions"].append(med)
            if not existing["email"] and r.get("email"):
                existing["email"] = r["email"]

    rows = list(by_phone.values())
    rows.sort(
        key=lambda x: (
            x["last_detected_at"] or timezone.now(),
            x["phone"],
        ),
        reverse=True,
    )
    return rows


def get_active_unsubscribed_count() -> int:
    return len(get_active_unsubscribed_drivers())


def call_justcall_api(
    to_phone: str,
    message: str,
    settings_obj: JustCallSettings | None = None,
    retry_count: int = 0,
    sleep_fn=time.sleep,
    media_urls: str = "",
    auto_unblock_on_dnm: bool = True,
    _unblock_attempted: bool = False,
) -> dict:
    """
    Send an SMS via JustCall v2.1 API with header-aware 429 backoff (up to 2 retries).
    Never logs or returns API keys or secrets.
    Returns {"success": bool, "id": str, "error": str}.
    """
    config = settings_obj if settings_obj is not None else JustCallSettings.get_solo()
    if not config.is_enabled:
        return {
            "success": False,
            "id": "",
            "error": "JustCall SMS dispatch is disabled in Admin Settings.",
        }
    if not config.is_configured:
        return {
            "success": False,
            "id": "",
            "error": "JustCall API credentials or From Number are not configured.",
        }

    cleaned_to = clean_phone(to_phone)
    if not cleaned_to:
        return {"success": False, "id": "", "error": "Invalid recipient phone number."}

    cleaned_from = clean_phone(config.from_number)
    if not cleaned_from:
        return {"success": False, "id": "", "error": "Invalid configured JustCall From Number."}

    body = sanitize_sms_gsm7(message).strip()
    if not body:
        return {"success": False, "id": "", "error": "SMS message body cannot be empty."}
    if len(body) > MAX_SMS_LENGTH:
        return {
            "success": False,
            "id": "",
            "error": f"SMS message exceeds {MAX_SMS_LENGTH} character limit.",
        }

    try:
        api_key = config.get_api_key()
        api_secret = config.get_api_secret()
    except ValueError:
        return {
            "success": False,
            "id": "",
            "error": "Unable to decrypt stored JustCall API credentials.",
        }

    cleaned_media_urls = ",".join(
        u.strip() for u in (media_urls or "").split(",") if u.strip()
    )

    headers = {
        "Authorization": f"{api_key}:{api_secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "justcall_number": cleaned_from,
        "contact_number": cleaned_to,
        "body": body,
    }
    if cleaned_media_urls:
        payload["media_url"] = cleaned_media_urls

    try:
        response = requests.post(
            JUSTCALL_SEND_URL,
            json=payload,
            headers=headers,
            timeout=15,
        )
    except requests.Timeout:
        return {"success": False, "id": "", "error": "JustCall API request timed out (15s)."}
    except requests.RequestException as exc:
        return {
            "success": False,
            "id": "",
            "error": f"JustCall API network error: {exc.__class__.__name__}",
        }

    if response.status_code == 429:
        if retry_count < 2:
            wait_sec = _parse_429_wait_seconds(response.headers, retry_count)
            sleep_fn(wait_sec)
            return call_justcall_api(
                cleaned_to,
                body,
                settings_obj=config,
                retry_count=retry_count + 1,
                sleep_fn=sleep_fn,
                media_urls=cleaned_media_urls,
                auto_unblock_on_dnm=auto_unblock_on_dnm,
                _unblock_attempted=_unblock_attempted,
            )
        return {
            "success": False,
            "id": "",
            "error": "JustCall rate limit exceeded (HTTP 429 after 2 retries).",
        }

    if response.status_code in (200, 201):
        msg_id = ""
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                data_obj = parsed.get("data")
                if isinstance(data_obj, dict) and data_obj.get("id") is not None:
                    msg_id = str(data_obj.get("id"))
                elif parsed.get("id") is not None:
                    msg_id = str(parsed.get("id"))
        except ValueError:
            pass
        mark_phone_subscribed(cleaned_to, note="SMS delivered via JustCall")
        return {"success": True, "id": msg_id[:80], "error": ""}

    err_detail = _extract_justcall_error(response)
    if is_justcall_unsubscribed_error(err_detail):
        if auto_unblock_on_dnm and not _unblock_attempted:
            ub = unblock_justcall_contact(cleaned_to, settings_obj=config)
            if ub["success"]:
                retry_res = call_justcall_api(
                    cleaned_to,
                    body,
                    settings_obj=config,
                    retry_count=retry_count,
                    sleep_fn=sleep_fn,
                    media_urls=cleaned_media_urls,
                    auto_unblock_on_dnm=False,
                    _unblock_attempted=True,
                )
                if retry_res["success"]:
                    return retry_res
                err_detail = (
                    f"{retry_res['error']} (JustCall DNM unblock succeeded, but carrier STOP "
                    f"may still require driver to text START to {cleaned_from})"
                )[:350]
                record_unsubscribed_phone(cleaned_to, err_detail, restriction_type="carrier_stop")
                return {"success": False, "id": "", "error": err_detail}
        record_unsubscribed_phone(cleaned_to, err_detail, restriction_type="dnm")
    return {"success": False, "id": "", "error": err_detail[:350]}


def parse_pasted_tokens(raw: str) -> list[str]:
    """Split comma/newline/whitespace-separated medallion or hack tokens into unique uppercase list."""
    tokens = re.split(r"[\s,;]+", (raw or "").strip())
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        cleaned = tok.strip().upper()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _load_crm_email_map() -> dict[str, str]:
    """Safely return {normalized_hack: cleaned_email} from CrmContact as email fallback."""
    try:
        from apps.crm.models import CrmContact

        out: dict[str, str] = {}
        for hack, raw_email in CrmContact.objects.exclude(email="").values_list(
            "hack_license", "email"
        ):
            hack_norm = (hack or "").strip().upper()
            cleaned = clean_email(raw_email)
            if hack_norm and cleaned and hack_norm not in out:
                out[hack_norm] = cleaned
        return out
    except (DatabaseError, ImportError):
        return {}


def _is_medallion_wav(med: PosMedallion) -> bool:
    if getattr(med, "wav_accessible", False):
        return True
    try:
        from apps.tif.services import TifSettings, is_wav_model

        return bool(
            is_wav_model(f"{med.maker or ''} {med.model or ''}", TifSettings.get_solo())
        )
    except (DatabaseError, ImportError):
        model_text = f"{med.maker or ''} {med.model or ''}".lower()
        return any(k in model_text for k in ("sienna", "transit", "nv200"))


def _build_driver_row(
    *,
    med: PosMedallion,
    med_key: str,
    drv: PosDriver | None,
    hack_clean: str,
    driver_name: str,
    status_id: int | None,
    crm_email_map: dict[str, str],
) -> dict:
    first_name = (drv.first_name or "").strip() if drv else ""
    full_name = (
        ((drv.full_name or "").strip() or (drv.nickname or "").strip())
        if drv
        else ""
    ) or (driver_name or "").strip() or "Driver"
    if not first_name and full_name and full_name != "Driver":
        first_name = full_name.split()[0]
    name_for_merge = first_name or full_name.split()[0] or "Driver"
    raw_phone = (drv.cell_phone or "").strip() if drv else ""
    phone_clean = clean_phone(raw_phone)
    bekmans_email = clean_email(drv.email if drv else "")
    crm_email = crm_email_map.get(hack_clean, "") if hack_clean else ""
    email_clean = bekmans_email or crm_email
    email_source = "bekmans" if bekmans_email else ("crm" if crm_email else "")
    lease_txt = (drv.lease_type_txt or "").strip() if drv else ""
    tlc_insp_dt = med.tlc_inspection
    tlc_insp_date = med.tlc_inspection_date or _safe_valid_date(tlc_insp_dt)
    mile_run_date = med.mile_run_date or _safe_valid_date(med.mile_run)
    state_insp_date = med.state_inspection_date or _safe_valid_date(med.state_inspection)

    return {
        "medallion": med_key,
        "medallion_no": med_key,
        "hack": hack_clean,
        "hack_license": hack_clean,
        "name": name_for_merge,
        "first_name": first_name,
        "full_name": full_name,
        "phone": phone_clean,
        "raw_phone": raw_phone,
        "email": email_clean,
        "raw_email": ((drv.email or "").strip() if drv else "") or crm_email,
        "email_source": email_source,
        "status_id": status_id,
        "role_label": "Primary" if status_id == 0 else ("Secondary" if status_id == 1 else "Driver"),
        "lease_type": normalize_lease_type(lease_txt),
        "lease_type_txt": lease_txt,
        "is_wav": _is_medallion_wav(med),
        "tlc_inspection_dt": tlc_insp_dt,
        "tlc_inspection_date": tlc_insp_date,
        "mile_run_date": mile_run_date,
        "state_inspection_date": state_insp_date,
        "inspection": format_inspection_display(tlc_insp_dt or tlc_insp_date),
        "milerun": format_date_mmddyyyy(mile_run_date),
        "state_inspection": format_date_mmddyyyy(state_insp_date),
    }


def _load_active_medallion_and_driver_rows() -> list[dict]:
    """
    Join active PosMedallion (status='ACTIVE' / status_id=0) with active PosDriver (status_id IN (0, 1))
    and supplement with active PosDriverLeaseCard rows (enriching phone/email from PosDriver + CrmContact).
    Never exposes raw driver_id or owner_id.
    """
    active_meds: dict[str, PosMedallion] = {}
    for med in PosMedallion.objects.active().order_by("medallion_no", "-taxi_id"):
        med_key = (med.medallion_no or "").strip().upper()
        if med_key and med_key not in active_meds:
            active_meds[med_key] = med

    if not active_meds:
        return []

    crm_email_map = _load_crm_email_map()
    rows: list[dict] = []
    seen_med_hack: set[tuple[str, str]] = set()
    driver_by_hack: dict[str, PosDriver] = {}

    drivers = (
        PosDriver.objects.filter(status_id__in=[0, 1])
        .order_by("medallion_no", "status_id", "last_name", "first_name")
    )
    for drv in drivers:
        hack_clean = (drv.hack_license or "").strip().upper()
        if hack_clean and hack_clean not in driver_by_hack:
            driver_by_hack[hack_clean] = drv

        med_key = (drv.medallion_no or "").strip().upper()
        med = active_meds.get(med_key)
        if med is None:
            continue

        row = _build_driver_row(
            med=med,
            med_key=med_key,
            drv=drv,
            hack_clean=hack_clean,
            driver_name=drv.full_name,
            status_id=drv.status_id,
            crm_email_map=crm_email_map,
        )
        rows.append(row)
        if hack_clean:
            seen_med_hack.add((med_key, hack_clean))

    # Supplement with active lease cards when a driver drives a medallion on lease card
    # whose PosDriver.medallion_no did not already match that medallion.
    lease_cards = list(
        PosDriverLeaseCard.objects.filter(
            status_id__in=[0, 1],
            medallion_no__in=list(active_meds.keys()),
        ).order_by("medallion_no", "status_id", "driver_name")
    )
    missing_hacks = {
        (lc.hack_license or "").strip().upper()
        for lc in lease_cards
        if (lc.hack_license or "").strip()
        and (lc.hack_license or "").strip().upper() not in driver_by_hack
    }
    if missing_hacks:
        for drv in PosDriver.objects.filter(hack_license__in=list(missing_hacks)).order_by(
            "status_id", "-driver_id"
        ):
            hk = (drv.hack_license or "").strip().upper()
            if hk and hk not in driver_by_hack:
                driver_by_hack[hk] = drv

    for lc in lease_cards:
        med_key = (lc.medallion_no or "").strip().upper()
        hack_clean = (lc.hack_license or "").strip().upper()
        med = active_meds.get(med_key)
        if med is None or not hack_clean or (med_key, hack_clean) in seen_med_hack:
            continue
        drv = driver_by_hack.get(hack_clean)
        rows.append(
            _build_driver_row(
                med=med,
                med_key=med_key,
                drv=drv,
                hack_clean=hack_clean,
                driver_name=lc.driver_name or "",
                status_id=lc.status_id,
                crm_email_map=crm_email_map,
            )
        )
        seen_med_hack.add((med_key, hack_clean))

    return rows


def _row_matches_due_filter(row: dict, due_norm: str, today_ny: date) -> bool:
    """Return True if a driver row satisfies the structured inspection due_filter code."""
    if not due_norm:
        return True
    if due_norm == "OVERDUE":
        return any(
            row[f] is not None and row[f] < today_ny
            for f in _DUE_DATE_FIELDS_BY_PREFIX["ANY"]
        )
    if "_" not in due_norm:
        return True
    prefix, suffix = due_norm.split("_", 1)
    fields = _DUE_DATE_FIELDS_BY_PREFIX.get(prefix)
    if not fields:
        return True
    if suffix == "OVERDUE":
        return any(row[f] is not None and row[f] < today_ny for f in fields)
    if suffix in ("7D", "14D", "30D"):
        max_days = int(suffix[:-1])
        return any(
            row[f] is not None and 0 <= (row[f] - today_ny).days <= max_days
            for f in fields
        )
    return True


def _parse_spec_token_list(val) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        return parse_pasted_tokens(val)
    seen: set[str] = set()
    out: list[str] = []
    for item in val:
        cleaned = str(item or "").strip().upper()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def resolve_audience_recipients(
    audience_spec: dict | None,
    *,
    channel: str = "sms",
    today: date | None = None,
    dedupe_by_phone: bool | None = None,
) -> dict:
    """
    Unified live audience resolver querying active Bekman's pos_mirror + CrmContact fallback.
    Supports SMS ("sms") and Email ("email") channels cleanly.

    Supported audience_spec fields:
      - mode: "entire_fleet" | "lease_type" | "wav_only" | "medallions" | "drivers" | "inspection_filter" | "lookup"
      - lease_types: list[str] (or lease_type: str)
      - medallions: list[str]
      - driver_hacks: list[str]
      - tokens: list[str] (mixed medallion/hack lookup)
      - role: "ALL" | "PRIMARY" | "SECONDARY"
      - due_filter: "" | "TLC_7D" | "MILE_14D" | "STATE_30D" | "OVERDUE"
      - unpaid_only: bool
      - wav_only: bool
    """
    spec = audience_spec if isinstance(audience_spec, dict) else {}
    channel_norm = (channel or "sms").strip().lower()
    mode = (spec.get("mode") or "entire_fleet").strip().lower()
    if mode in ("all_fleet", "fleet"):
        mode = "entire_fleet"

    today_ny = today or eastern_today()
    all_rows = _load_active_medallion_and_driver_rows()

    role_norm = (spec.get("role") or "ALL").strip().upper()
    due_norm = (spec.get("due_filter") or "").strip().upper()
    unpaid_only = bool(spec.get("unpaid_only"))
    wav_only = bool(spec.get("wav_only")) or mode == "wav_only"

    lease_types_raw = spec.get("lease_types") or []
    if isinstance(lease_types_raw, str):
        lease_types_list = _parse_spec_token_list(lease_types_raw)
    else:
        lease_types_list = [str(x or "").strip().upper() for x in lease_types_raw if str(x or "").strip()]
    single_lease = (spec.get("lease_type") or "").strip().upper()
    if single_lease and single_lease not in lease_types_list:
        lease_types_list.append(single_lease)
    lease_set = {normalize_lease_type(lt) for lt in lease_types_list if lt}

    med_list = _parse_spec_token_list(spec.get("medallions"))
    hack_list = _parse_spec_token_list(spec.get("driver_hacks") or spec.get("hacks"))
    token_list = _parse_spec_token_list(spec.get("tokens"))

    if mode == "medallions" and not med_list and token_list:
        med_list = token_list
        token_list = []
    if mode == "drivers" and not hack_list and token_list:
        hack_list = token_list
        token_list = []
    if mode == "entire_fleet":
        med_list = []
        hack_list = []
        token_list = []
        lease_set = set()
        role_norm = "ALL"
        due_norm = ""
        unpaid_only = False
        wav_only = False

    med_filter = set(med_list)
    hack_filter = set(hack_list)
    combined_tokens = token_list
    unpaid_hacks = _get_latest_unpaid_hacks() if unpaid_only else set()

    filtered: list[dict] = []
    matched_meds: set[str] = set()
    matched_hacks: set[str] = set()
    matched_tokens: set[str] = set()

    for row in all_rows:
        if med_filter and row["medallion"] not in med_filter:
            continue
        if hack_filter and row["hack_license"] not in hack_filter:
            continue
        if combined_tokens:
            if row["medallion"] in combined_tokens:
                matched_tokens.add(row["medallion"])
            elif row["hack_license"] and row["hack_license"] in combined_tokens:
                matched_tokens.add(row["hack_license"])
            else:
                continue

        if med_filter:
            matched_meds.add(row["medallion"])
        if hack_filter and row["hack_license"]:
            matched_hacks.add(row["hack_license"])

        if role_norm == "PRIMARY" and row["status_id"] != 0:
            continue
        if role_norm == "SECONDARY" and row["status_id"] != 1:
            continue
        if lease_set and normalize_lease_type(row["lease_type"]) not in lease_set:
            continue
        if wav_only and not row.get("is_wav"):
            continue
        if unpaid_only and row["hack_license"] not in unpaid_hacks:
            continue
        if not _row_matches_due_filter(row, due_norm, today_ny):
            continue

        filtered.append(row)

    unmatched: list[str] = []
    if med_filter:
        unmatched.extend([m for m in med_list if m not in matched_meds])
    if hack_filter:
        unmatched.extend([h for h in hack_list if h not in matched_hacks])
    if combined_tokens:
        unmatched.extend([t for t in combined_tokens if t not in matched_tokens])
    unmatched = list(dict.fromkeys(unmatched))

    recipients: list[dict] = []
    missing_contact: list[dict] = []
    seen_contact_keys: set = set()
    effective_dedupe_phone = (
        bool(spec.get("dedupe_by_phone", True))
        if dedupe_by_phone is None
        else bool(dedupe_by_phone)
    )
    collapsed_duplicate_phones = 0

    for row in filtered:
        if channel_norm == "email":
            addr = (row.get("email") or "").strip().lower()
            if not addr:
                missing_contact.append(row)
                continue
            if addr in seen_contact_keys:
                continue
            seen_contact_keys.add(addr)
            recipients.append(row)
        else:
            phone = (row.get("phone") or "").strip()
            if not phone:
                missing_contact.append(row)
                continue
            if effective_dedupe_phone:
                if phone in seen_contact_keys:
                    collapsed_duplicate_phones += 1
                    continue
                seen_contact_keys.add(phone)
            else:
                pair_key = (row["medallion"], phone)
                if pair_key in seen_contact_keys:
                    continue
                seen_contact_keys.add(pair_key)
            recipients.append(row)

    return {
        "recipients": recipients,
        "missing_contact": missing_contact,
        "unmatched": unmatched,
        "skipped_no_contact": len(missing_contact),
        "total_matched": len(recipients),
        "collapsed_duplicate_phones": collapsed_duplicate_phones,
    }


def _get_latest_unpaid_hacks() -> set[str]:
    """Return normalized hack_license set of unpaid drivers on the latest WeeklyBalanceSheet."""
    try:
        latest_sheet = WeeklyBalanceSheet.objects.order_by("-week_date").first()
        if latest_sheet is None:
            return set()
        return {
            (h or "").strip().upper()
            for h in WeeklyBalanceEntry.objects.filter(sheet=latest_sheet)
            .exclude(payment_status=WeeklyBalanceEntry.PaymentStatus.PAID_FULL)
            .values_list("hack_license", flat=True)
            if (h or "").strip()
        }
    except DatabaseError:
        return set()


def get_active_fleet_sms_drivers(
    *,
    medallions: list[str] | set[str] | None = None,
    hacks: list[str] | set[str] | None = None,
    tokens: list[str] | None = None,
    role: str = "ALL",
    lease_type: str = "",
    due_filter: str = "",
    unpaid_only: bool = False,
    today: date | None = None,
) -> dict:
    """
    Resolve active fleet SMS recipients from pos_mirror.
    Splits results cleanly into matched, unmatched, and missing_phone.
    """
    all_rows = _load_active_medallion_and_driver_rows()
    today_ny = today or eastern_today()

    role_norm = (role or "ALL").strip().upper()
    lease_norm = (lease_type or "").strip().upper()
    due_norm = (due_filter or "").strip().upper()

    med_filter = {(m or "").strip().upper() for m in (medallions or []) if (m or "").strip()}
    hack_filter = {(h or "").strip().upper() for h in (hacks or []) if (h or "").strip()}
    combined_tokens = [(t or "").strip().upper() for t in (tokens or []) if (t or "").strip()]

    unpaid_hacks = _get_latest_unpaid_hacks() if unpaid_only else set()

    filtered: list[dict] = []
    matched_med_tokens: set[str] = set()
    matched_hack_tokens: set[str] = set()
    matched_combined_tokens: set[str] = set()

    for row in all_rows:
        if med_filter and row["medallion"] not in med_filter:
            continue
        if hack_filter and row["hack_license"] not in hack_filter:
            continue
        if combined_tokens:
            if row["medallion"] in combined_tokens:
                matched_combined_tokens.add(row["medallion"])
            elif row["hack_license"] and row["hack_license"] in combined_tokens:
                matched_combined_tokens.add(row["hack_license"])
            else:
                continue

        if med_filter:
            matched_med_tokens.add(row["medallion"])
        if hack_filter and row["hack_license"]:
            matched_hack_tokens.add(row["hack_license"])

        if role_norm == "PRIMARY" and row["status_id"] != 0:
            continue
        if role_norm == "SECONDARY" and row["status_id"] != 1:
            continue
        if lease_norm and row["lease_type"] != lease_norm:
            continue
        if unpaid_only and row["hack_license"] not in unpaid_hacks:
            continue
        if not _row_matches_due_filter(row, due_norm, today_ny):
            continue

        filtered.append(row)

    unmatched: list[str] = []
    if med_filter:
        unmatched.extend(sorted(med_filter - matched_med_tokens))
    if hack_filter:
        unmatched.extend(sorted(hack_filter - matched_hack_tokens))
    if combined_tokens:
        unmatched.extend([t for t in combined_tokens if t not in matched_combined_tokens])
    unmatched = list(dict.fromkeys(unmatched))

    matched: list[dict] = []
    missing_phone: list[dict] = []

    for row in filtered:
        if not row["phone"]:
            missing_phone.append(row)
        else:
            matched.append(row)

    return {
        "matched": matched,
        "unmatched": unmatched,
        "missing_phone": missing_phone,
    }


def get_upcoming_due_drivers(
    *,
    window_days: int = 14,
    due_type: str = "ALL",
    overdue_only: bool = False,
    today: date | None = None,
) -> list[dict]:
    """
    Build the Upcoming Inspection Radar list for active drivers on active medallions.
    """
    today_ny = today or eastern_today()
    all_rows = _load_active_medallion_and_driver_rows()
    due_type_norm = (due_type or "ALL").strip().upper()

    results: list[dict] = []
    checks = (
        ("TLC_INSPECTION", "TLC Inspection", "tlc_inspection_date", "inspection"),
        ("MILE_RUN", "Mile Run", "mile_run_date", "milerun"),
        ("STATE_INSPECTION", "State Inspection", "state_inspection_date", "state_inspection"),
    )

    for row in all_rows:
        for type_key, type_label, date_key, display_key in checks:
            if due_type_norm != "ALL" and due_type_norm != type_key:
                continue
            target_date = row[date_key]
            if target_date is None:
                continue
            days_until = (target_date - today_ny).days
            if overdue_only:
                if days_until >= 0:
                    continue
            else:
                if not (0 <= days_until <= window_days):
                    continue

            results.append(
                {
                    "medallion": row["medallion"],
                    "hack_license": row["hack_license"],
                    "full_name": row["full_name"],
                    "role_label": row["role_label"],
                    "phone": row["phone"],
                    "due_type": type_key,
                    "due_type_label": type_label,
                    "target_date": target_date,
                    "due_display": row[display_key],
                    "days_until": days_until,
                }
            )

    results.sort(key=lambda item: (item["days_until"], item["medallion"], item["full_name"]))
    return results


def promote_due_scheduled_sms_jobs(job_id: int | None = None) -> int:
    """
    Promote SCHEDULED SmsBatchJob rows whose scheduled_for <= now().
    When refresh_recipients_at_send=True and audience_spec is populated,
    rebuild PENDING recipients dynamically from live pos_mirror.
    Returns count of jobs promoted.
    """
    now = timezone.now()
    due_qs = SmsBatchJob.objects.filter(
        status=SmsBatchJob.Status.SCHEDULED,
        scheduled_for__lte=now,
    ).order_by("scheduled_for", "id")
    if job_id is not None:
        due_qs = due_qs.filter(pk=job_id)

    due_ids = list(due_qs.values_list("pk", flat=True))
    promoted = 0
    for jid in due_ids:
        with transaction.atomic():
            job = (
                SmsBatchJob.objects.select_for_update(skip_locked=True)
                .filter(pk=jid)
                .first()
            )
            if (
                job is None
                or job.status != SmsBatchJob.Status.SCHEDULED
                or not job.scheduled_for
                or job.scheduled_for > timezone.now()
            ):
                continue

            if job.refresh_recipients_at_send and job.audience_spec:
                res = resolve_audience_recipients(
                    job.audience_spec,
                    channel="sms",
                    dedupe_by_phone=job.dedupe_by_phone,
                )
                fresh_list = res["recipients"]
                has_mms = bool(job.media_urls)
                job.recipients.filter(status=SmsBatchRecipient.Status.PENDING).delete()
                new_objs: list[SmsBatchRecipient] = []
                est_total_segs = 0
                for item in fresh_list:
                    rendered = sanitize_sms_gsm7(
                        render_comms_template(job.message_template, item)
                    ).strip()[:MAX_SMS_LENGTH]
                    seg_info = estimate_sms_segments(rendered, has_mms=has_mms)
                    seg_cnt = seg_info["segments"] or 1
                    est_total_segs += seg_cnt
                    new_objs.append(
                        SmsBatchRecipient(
                            job=job,
                            medallion_no=item["medallion"],
                            hack_license=item["hack_license"],
                            driver_name=item["full_name"],
                            phone=item["phone"],
                            rendered_body=rendered,
                            body_hash=compute_sms_body_hash(rendered),
                            segment_count=seg_cnt,
                            media_urls=job.media_urls,
                        )
                    )
                if new_objs:
                    SmsBatchRecipient.objects.bulk_create(new_objs)
                job.recipients_refreshed_at = timezone.now()
                job.total_count = len(new_objs)
                job.estimated_segments = est_total_segs
                if not new_objs:
                    job.status = SmsBatchJob.Status.COMPLETED
                    job.finished_at = timezone.now()
                    job.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_count",
                            "estimated_segments",
                            "finished_at",
                        ]
                    )
                else:
                    job.status = SmsBatchJob.Status.QUEUED
                    job.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_count",
                            "estimated_segments",
                        ]
                    )
            else:
                job.status = SmsBatchJob.Status.QUEUED
                job.save(update_fields=["status"])
            promoted += 1
    return promoted


def process_sms_queue(job_id: int | None = None, sleep_fn=time.sleep) -> dict:
    """
    Promote due SCHEDULED jobs (with optional send-time audience refresh), enqueue due
    MonthlyOutreachRule SMS rules (when draining the global queue), then drain
    QUEUED or interrupted RUNNING SmsBatchJob rows oldest-first using atomic
    select_for_update(skip_locked=True) claiming (PENDING -> SENDING), 24h duplicate
    guard, GSM-7 sanitization, and hard per-job / daily segment caps.
    """
    promote_due_scheduled_sms_jobs(job_id=job_id)
    if job_id is None:
        from apps.sms.monthly_services import enqueue_due_monthly_sms_rules

        enqueue_due_monthly_sms_rules()

    config = JustCallSettings.get_solo()
    max_per_job = int(config.max_segments_per_job or 1200)
    daily_cap = int(config.daily_segment_cap or 1500)

    qs = SmsBatchJob.objects.filter(
        status__in=[SmsBatchJob.Status.QUEUED, SmsBatchJob.Status.RUNNING]
    ).order_by("created_at", "id")
    if job_id is not None:
        qs = qs.filter(pk=job_id)

    jobs = list(qs)
    jobs_processed = 0
    total_sent = 0
    total_failed = 0
    total_skipped = 0
    total_cancelled = 0

    pacing_seconds = max(0.0, float(config.pacing_ms or 1100) / 1000.0)

    for job in jobs:
        jobs_processed += 1
        now = timezone.now()
        if job.status == SmsBatchJob.Status.QUEUED:
            SmsBatchJob.objects.filter(
                pk=job.pk, status=SmsBatchJob.Status.QUEUED
            ).update(
                status=SmsBatchJob.Status.RUNNING,
                started_at=job.started_at or now,
            )

        log_source = (
            SmsMessageLog.Source.AUTO
            if job.source == SmsBatchJob.Source.AUTO
            else SmsMessageLog.Source.BATCH
        )

        halted_mid_job = False
        while True:
            # Re-check cancellation flag from DB before every atomic claim
            cancel_flag = (
                SmsBatchJob.objects.filter(pk=job.pk)
                .values_list("cancel_requested", flat=True)
                .first()
            )
            if cancel_flag:
                cancelled_now = SmsBatchRecipient.objects.filter(
                    job=job, status=SmsBatchRecipient.Status.PENDING
                ).update(
                    status=SmsBatchRecipient.Status.CANCELLED,
                    processed_at=timezone.now(),
                )
                total_cancelled += cancelled_now
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    status=SmsBatchJob.Status.CANCELLED,
                    finished_at=timezone.now(),
                )
                halted_mid_job = True
                break

            with transaction.atomic():
                rec = (
                    SmsBatchRecipient.objects.select_for_update(skip_locked=True)
                    .filter(job=job, status=SmsBatchRecipient.Status.PENDING)
                    .order_by("id")
                    .first()
                )
                if rec is None:
                    break
                rec.status = SmsBatchRecipient.Status.SENDING
                rec.claimed_at = timezone.now()
                rec.save(update_fields=["status", "claimed_at"])

            step_now = timezone.now()
            clean_body = sanitize_sms_gsm7(rec.rendered_body).strip()[:MAX_SMS_LENGTH]
            bhash = rec.body_hash or compute_sms_body_hash(clean_body)
            seg_info = estimate_sms_segments(clean_body, has_mms=bool(rec.media_urls))
            rec_segs = seg_info["segments"] or 1

            # 1. Re-check AUTO dedup key so retries never double-text
            if rec.dedup_key and SmsMessageLog.objects.filter(
                dedup_key=rec.dedup_key,
                status=SmsMessageLog.Status.SENT,
            ).exists():
                rec.status = SmsBatchRecipient.Status.SKIPPED
                rec.error_message = "Already sent (duplicate dedup key)."
                rec.processed_at = step_now
                rec.save(update_fields=["status", "error_message", "processed_at"])

                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.SKIPPED_DUPLICATE,
                    error_details="Duplicate dedup key already SENT",
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=0,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    skipped_count=F("skipped_count") + 1
                )
                total_skipped += 1
                continue

            # 2. 24-hour (phone, sha256(body)) duplicate guard
            if has_recent_duplicate_sms(rec.phone, clean_body):
                rec.status = SmsBatchRecipient.Status.SKIPPED
                rec.error_message = "Skipped: identical message sent to this phone within 24h."
                rec.processed_at = step_now
                rec.save(update_fields=["status", "error_message", "processed_at"])

                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.SKIPPED_DUPLICATE,
                    error_details="Duplicate (phone, body) within 24h",
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=0,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    skipped_count=F("skipped_count") + 1
                )
                total_skipped += 1
                continue

            # 3. Check master JustCall toggle
            if not config.is_enabled:
                rec.status = SmsBatchRecipient.Status.SKIPPED
                rec.error_message = "JustCall SMS dispatch is disabled in Settings."
                rec.processed_at = step_now
                rec.save(update_fields=["status", "error_message", "processed_at"])

                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.SKIPPED_DISABLED,
                    error_details="SMS dispatch disabled in Admin Settings",
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=0,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    skipped_count=F("skipped_count") + 1
                )
                total_skipped += 1
                continue

            # 4. Hard segment caps (per-job + daily Eastern calendar cap)
            current_job_segs = (
                SmsBatchJob.objects.filter(pk=job.pk)
                .values_list("sent_segments", flat=True)
                .first()
                or 0
            )
            used_today = get_sms_segments_sent_today()
            cap_reason = ""
            if current_job_segs + rec_segs > max_per_job:
                cap_reason = (
                    f"Halted: job segment limit reached ({current_job_segs}/{max_per_job})."
                )
            elif used_today + rec_segs > daily_cap:
                cap_reason = (
                    f"Halted: daily SMS segment cap reached ({used_today}/{daily_cap})."
                )

            if cap_reason:
                rec.status = SmsBatchRecipient.Status.SKIPPED
                rec.error_message = cap_reason[:350]
                rec.processed_at = step_now
                rec.save(update_fields=["status", "error_message", "processed_at"])

                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.SKIPPED_CAP,
                    error_details=cap_reason[:350],
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=0,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                cancelled_now = SmsBatchRecipient.objects.filter(
                    job=job, status=SmsBatchRecipient.Status.PENDING
                ).update(
                    status=SmsBatchRecipient.Status.CANCELLED,
                    processed_at=timezone.now(),
                )
                total_skipped += 1
                total_cancelled += cancelled_now
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    skipped_count=F("skipped_count") + 1,
                    status=SmsBatchJob.Status.CANCELLED,
                    finished_at=timezone.now(),
                )
                AuditLog.objects.create(
                    actor=job.created_by,
                    module="sms",
                    record_id=str(job.pk),
                    action="SMS_BATCH_HALTED_CAP",
                    diff_json={
                        "reason": cap_reason,
                        "sent_segments": current_job_segs,
                        "used_today": used_today,
                        "cancelled_remaining": cancelled_now,
                    },
                )
                halted_mid_job = True
                break

            # 5. Call JustCall v2.1 API
            api_res = call_justcall_api(
                rec.phone,
                clean_body,
                settings_obj=config,
                sleep_fn=sleep_fn,
                media_urls=rec.media_urls,
            )
            if api_res["success"]:
                rec.status = SmsBatchRecipient.Status.SENT
                rec.rendered_body = clean_body
                rec.body_hash = bhash
                rec.segment_count = rec_segs
                rec.provider_message_id = api_res["id"]
                rec.error_message = ""
                rec.processed_at = timezone.now()
                rec.save(
                    update_fields=[
                        "status",
                        "rendered_body",
                        "body_hash",
                        "segment_count",
                        "provider_message_id",
                        "error_message",
                        "processed_at",
                    ]
                )
                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.SENT,
                    provider_message_id=api_res["id"],
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=rec_segs,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    sent_count=F("sent_count") + 1,
                    sent_segments=F("sent_segments") + rec_segs,
                )
                total_sent += 1
            else:
                rec.status = SmsBatchRecipient.Status.FAILED
                rec.rendered_body = clean_body
                rec.body_hash = bhash
                rec.segment_count = rec_segs
                rec.error_message = (api_res["error"] or "Delivery failed")[:350]
                rec.processed_at = timezone.now()
                rec.save(
                    update_fields=[
                        "status",
                        "rendered_body",
                        "body_hash",
                        "segment_count",
                        "error_message",
                        "processed_at",
                    ]
                )

                SmsMessageLog.objects.create(
                    source=log_source,
                    label=job.label,
                    batch_job=job,
                    medallion_no=rec.medallion_no,
                    hack_license=rec.hack_license,
                    driver_name=rec.driver_name,
                    phone=rec.phone,
                    status=SmsMessageLog.Status.FAILED,
                    error_details=rec.error_message,
                    dedup_key=rec.dedup_key,
                    body_hash=bhash,
                    segment_count=0,
                    message_body=clean_body,
                    media_urls=rec.media_urls,
                    sent_by=job.created_by,
                )
                SmsBatchJob.objects.filter(pk=job.pk).update(
                    failed_count=F("failed_count") + 1
                )
                total_failed += 1

            # Pace between sends when more PENDING recipients remain
            if (
                pacing_seconds > 0
                and SmsBatchRecipient.objects.filter(
                    job=job, status=SmsBatchRecipient.Status.PENDING
                ).exists()
            ):
                sleep_fn(pacing_seconds)

        if not halted_mid_job:
            with transaction.atomic():
                SmsBatchJob.objects.select_for_update().filter(pk=job.pk).first()
                still_active = SmsBatchRecipient.objects.filter(
                    job=job,
                    status__in=[
                        SmsBatchRecipient.Status.PENDING,
                        SmsBatchRecipient.Status.SENDING,
                    ],
                ).exists()
                if not still_active:
                    SmsBatchJob.objects.filter(
                        pk=job.pk, status=SmsBatchJob.Status.RUNNING
                    ).update(
                        status=SmsBatchJob.Status.COMPLETED,
                        finished_at=timezone.now(),
                    )

    return {
        "jobs_processed": jobs_processed,
        "sent": total_sent,
        "failed": total_failed,
        "skipped": total_skipped,
        "cancelled": total_cancelled,
    }


def preview_daily_automations(today: date | None = None) -> list[dict]:
    """
    Evaluate all active SmsAutomationRules against active Bekman's drivers
    using America/New_York calendar date math without sending anything.
    """
    today_ny = today or eastern_today()
    today_key = today_ny.isoformat()

    rules = list(SmsAutomationRule.objects.filter(is_active=True))
    if not rules:
        return []

    all_rows = _load_active_medallion_and_driver_rows()
    sent_dedup_keys = set(
        SmsMessageLog.objects.filter(
            dedup_key__startswith=f"{today_key}|",
            status=SmsMessageLog.Status.SENT,
        ).values_list("dedup_key", flat=True)
    )

    matches: list[dict] = []
    for rule in rules:
        for row in all_rows:
            if rule.rule_type == SmsAutomationRule.RuleType.TLC_INSPECTION:
                target_date = row["tlc_inspection_date"]
            elif rule.rule_type == SmsAutomationRule.RuleType.MILE_RUN:
                target_date = row["mile_run_date"]
            else:
                target_date = row["state_inspection_date"]

            if target_date is None:
                continue
            if (target_date - today_ny).days != rule.days_before:
                continue

            phone = row["phone"]
            dedup_key = f"{today_key}|{row['medallion']}|{phone or 'NO_PHONE'}|{rule.id}"
            rendered_body = sanitize_sms_gsm7(resolve_sms_template(rule.template_body, row)).strip()
            matches.append(
                {
                    "rule_id": rule.id,
                    "rule_title": rule.title,
                    "rule_type": rule.rule_type,
                    "days_before": rule.days_before,
                    "medallion": row["medallion"],
                    "hack_license": row["hack_license"],
                    "driver_name": row["full_name"],
                    "role_label": row["role_label"],
                    "phone": phone,
                    "missing_phone": not bool(phone),
                    "already_sent": dedup_key in sent_dedup_keys,
                    "dedup_key": dedup_key,
                    "rendered_body": rendered_body,
                    "media_urls": (rule.media_urls or "").strip(),
                    "target_date": target_date,
                }
            )
    return matches


def run_daily_automations(
    *,
    actor=None,
    force: bool = False,
    today: date | None = None,
    sleep_fn=time.sleep,
) -> dict:
    """
    Execute daily automated SMS reminders cleanly with full idempotency via dedup keys.
    Without force=True, enforces daily_automation_enabled and current NY hour == daily_trigger_hour.
    """
    config = JustCallSettings.get_solo()
    now_ny = to_eastern(timezone.now())
    today_ny = today or now_ny.date()

    if not config.is_enabled:
        return {
            "skipped": True,
            "reason": "JustCall SMS dispatch is disabled in Settings.",
            "matched": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
        }
    if not config.is_configured:
        return {
            "skipped": True,
            "reason": "JustCall API credentials are not configured.",
            "matched": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
        }
    if not force:
        if not config.daily_automation_enabled:
            return {
                "skipped": True,
                "reason": "Daily SMS automations are disabled in Admin Settings.",
                "matched": 0,
                "sent": 0,
                "failed": 0,
                "skipped_count": 0,
            }
        if now_ny.hour != config.daily_trigger_hour:
            return {
                "skipped": True,
                "reason": (
                    f"Current Eastern hour ({now_ny.hour}:00) does not match "
                    f"configured trigger hour ({config.trigger_hour_display})."
                ),
                "matched": 0,
                "sent": 0,
                "failed": 0,
                "skipped_count": 0,
            }

    matches = preview_daily_automations(today=today_ny)
    today_key = today_ny.isoformat()
    existing_log_keys = set(
        SmsMessageLog.objects.filter(
            dedup_key__startswith=f"{today_key}|"
        ).values_list("dedup_key", flat=True)
    )

    sendable: list[dict] = []
    skipped_count = 0
    failed_missing_phone = 0

    for m in matches:
        if m["already_sent"]:
            skipped_count += 1
            continue
        if m["missing_phone"]:
            failed_missing_phone += 1
            if m["dedup_key"] not in existing_log_keys:
                SmsMessageLog.objects.create(
                    source=SmsMessageLog.Source.AUTO,
                    label=m["rule_title"],
                    medallion_no=m["medallion"],
                    hack_license=m["hack_license"],
                    driver_name=m["driver_name"],
                    phone="",
                    status=SmsMessageLog.Status.FAILED,
                    error_details="Missing or invalid cell phone number in Bekman's",
                    dedup_key=m["dedup_key"],
                    message_body=m["rendered_body"],
                    media_urls=m.get("media_urls", ""),
                    sent_by=actor,
                )
                existing_log_keys.add(m["dedup_key"])
            continue
        sendable.append(m)

    sent_count = 0
    failed_count = failed_missing_phone

    if sendable:
        # Group into 1 AUTO SmsBatchJob per rule so log labels match each rule cleanly
        by_rule: dict[str, list[dict]] = {}
        for item in sendable:
            by_rule.setdefault(item["rule_title"], []).append(item)

        for rule_title, rule_items in by_rule.items():
            rule_media_urls = rule_items[0].get("media_urls", "")
            has_mms = bool(rule_media_urls)
            est_segs = sum(
                (estimate_sms_segments(item["rendered_body"], has_mms=has_mms)["segments"] or 1)
                for item in rule_items
            )
            job = SmsBatchJob.objects.create(
                label=rule_title,
                source=SmsBatchJob.Source.AUTO,
                message_template=rule_items[0]["rendered_body"],
                media_urls=rule_media_urls,
                dedupe_by_phone=False,
                status=SmsBatchJob.Status.QUEUED,
                total_count=len(rule_items),
                estimated_segments=est_segs,
                created_by=actor,
            )
            SmsBatchRecipient.objects.bulk_create(
                [
                    SmsBatchRecipient(
                        job=job,
                        medallion_no=item["medallion"],
                        hack_license=item["hack_license"],
                        driver_name=item["driver_name"],
                        phone=item["phone"],
                        rendered_body=item["rendered_body"],
                        body_hash=compute_sms_body_hash(item["rendered_body"]),
                        segment_count=(
                            estimate_sms_segments(
                                item["rendered_body"],
                                has_mms=bool(item.get("media_urls", "")),
                            )["segments"]
                            or 1
                        ),
                        media_urls=item.get("media_urls", ""),
                        dedup_key=item["dedup_key"],
                    )
                    for item in rule_items
                ]
            )
            res = process_sms_queue(job_id=job.pk, sleep_fn=sleep_fn)
            sent_count += res["sent"]
            failed_count += res["failed"]
            skipped_count += res["skipped"]

    config.last_auto_run_at = timezone.now()
    config.last_auto_run_date = today_ny
    config.save(update_fields=["last_auto_run_at", "last_auto_run_date", "updated_at"])

    return {
        "skipped": False,
        "reason": "",
        "matched": len(matches),
        "sent": sent_count,
        "failed": failed_count,
        "skipped_count": skipped_count,
    }


def get_sms_ops_scorecard_counts() -> dict:
    """
    Fetch today's failed SMS count and active unsubscribed count for /ops/ in 1 SQL round-trip
    when no unresolved unsubscribed phones exist (keeping /ops/ cold queries well under ceiling).
    """
    try:
        today_ny = eastern_today()
        start_of_today = datetime(
            today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ
        )
        end_of_today = start_of_today + timedelta(days=1)
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM sms_smsmessagelog
                     WHERE status = %s AND created_at >= %s AND created_at < %s),
                    (SELECT COUNT(*) FROM sms_smsbatchjob
                     WHERE status = %s AND created_at >= %s AND created_at < %s),
                    (SELECT COUNT(*) FROM sms_smsunsubscribedphone
                     WHERE is_resolved = FALSE)
                """,
                [
                    SmsMessageLog.Status.FAILED,
                    start_of_today,
                    end_of_today,
                    SmsBatchJob.Status.FAILED,
                    start_of_today,
                    end_of_today,
                ],
            )
            row = cur.fetchone() or (0, 0, 0)
        failed_logs = int(row[0] or 0)
        failed_jobs = int(row[1] or 0)
        unresolved_unsub_total = int(row[2] or 0)
        failed_today = failed_logs if failed_logs > 0 else failed_jobs
        active_unsub = get_active_unsubscribed_count() if unresolved_unsub_total > 0 else 0
        return {
            "failed_today_count": failed_today,
            "active_unsubscribed_count": active_unsub,
        }
    except DatabaseError:
        return {"failed_today_count": 0, "active_unsubscribed_count": 0}


def get_sms_failed_today_count() -> int:
    """
    Defensively count today's (Eastern date) FAILED SmsMessageLog entries (and FAILED batch jobs)
    for the /ops/ Operations Scorecard.
    """
    try:
        today_ny = eastern_today()
        start_of_today = datetime(
            today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ
        )
        end_of_today = start_of_today + timedelta(days=1)
        failed_logs = SmsMessageLog.objects.filter(
            status=SmsMessageLog.Status.FAILED,
            created_at__gte=start_of_today,
            created_at__lt=end_of_today,
        ).count()
        if failed_logs > 0:
            return failed_logs
        return SmsBatchJob.objects.filter(
            status=SmsBatchJob.Status.FAILED,
            created_at__gte=start_of_today,
            created_at__lt=end_of_today,
        ).count()
    except DatabaseError:
        return 0


from apps.sms.email_services import (  # noqa: E402, F401
    build_email_message_parts,
    clone_inline_image_file,
    load_inline_image_payload,
    process_email_queue,
    process_inline_email_image,
    send_single_driver_email,
)
