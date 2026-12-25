"""
QML Driver Leasing Leads & Appointments domain services:
  1. Shared ingest_lead(...) with phone normalization, DNC suppression, active pos_mirror check,
     and idempotent phone deduplication / priority bumping.
  2. Single-lead live NYC Open Data TLC verification (jb3k-j3gp, 5s timeout, POST-only).
  3. Batched Socrata jb3k-j3gp check for dormant win-back seeder (zero full-file RAM load).
  4. Setter dispositions, gated appointment booking, appointment status updates & CrmContact promotion.
  5. Lightweight conversion funnel KPIs (<= 2 aggregate SQL queries).
"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

import requests
import segno
from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone

from apps.core.cache_utils import CACHE_NS_CRM, cached_call, invalidate_crm_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime
from apps.crm.calendar_services import dispatch_booking_notifications
from apps.crm.models import (
    DEFAULT_QML_OFFICE_LOCATION,
    SEED_DROPDOWN_OPTIONS,
    CrmAppointment,
    CrmContact,
    CrmDropdownOption,
    CrmLead,
    CrmLeadActivity,
    CrmLeadSuppression,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
    SalesRepCalendarProfile,
    normalize_crm_hack,
    normalize_lead_phone,
)
from apps.crm.services import NYC_TLC_API_URL, _parse_iso_date_prefix, _persist_tlc_result, _safe_mirror_fetch
from apps.insurance.models import NotApprovedDriver
from apps.insurance.services import get_not_approved_driver_alert
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverLeaseCard,
    PosDriverPreset,
    PosMedallion,
    PosReceiptSummary,
)

logger = logging.getLogger(__name__)
User = get_user_model()

SOCRATA_DEFAULT_BATCH_SIZE = 60
SOCRATA_MAX_BATCH_SIZE = 75
SOCRATA_DEFAULT_LIMIT = 500


def sanitize_tlc_hack_digits(raw: str | None) -> str:
    """
    Strictly sanitize a TLC hack license to digits-only for NYC Open Data Socrata queries.
    Returns '' for empty, all-zero (e.g. '0000000'), or non-TLC lengths (< 6 or > 7 digits)
    so dirty Bekman's strings (apostrophes, 'N/A', garbage) can never break SoQL syntax.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    digits = re.sub(r"\D", "", text)
    if len(digits) < 6 or len(digits) > 7:
        return ""
    if not digits.lstrip("0"):
        return ""
    return digits


def _hack_match_keys(raw: str | None) -> set[str]:
    """
    Build whitespace/leading-zero-tolerant comparison keys for cross-referencing hack licenses
    across pos_drivers, pos_driver_lease_cards, pos_receipt_summaries, and NotApprovedDriver.
    """
    keys: set[str] = set()
    norm = normalize_crm_hack(raw)
    if norm:
        keys.add(norm)
    digits = sanitize_tlc_hack_digits(raw)
    if digits:
        keys.add(digits)
        stripped = digits.lstrip("0")
        if stripped:
            keys.add(stripped)
            if len(stripped) <= 6:
                keys.add(stripped.zfill(6))
            if len(stripped) <= 7:
                keys.add(stripped.zfill(7))
    return keys

PRIORITY_RANK: dict[str, int] = {
    CrmLead.Priority.HOT: 3,
    CrmLead.Priority.WARM: 2,
    CrmLead.Priority.STANDARD: 1,
}

COLD_SOURCES = frozenset(
    {
        CrmLead.Source.WINBACK_POS,
        CrmLead.Source.CSV_IMPORT,
    }
)

LEGACY_SOURCE_CODES = frozenset(c[0] for c in CrmLead.Source.choices)


def normalize_lead_source(raw: str | None, *, default: str = CrmLead.Source.WEB_FORM) -> str:
    """
    Preserve canonical legacy CrmLead.Source codes (e.g. WINBACK_POS, WEB_FORM, FLYER_QR)
    while allowing any Admin-configured LEAD_SOURCE label (up to 80 chars) verbatim.
    """
    text = str(raw or "").strip()
    if not text:
        return default
    upper = text.upper()
    if upper in LEGACY_SOURCE_CODES:
        return upper
    return text[:80]


def get_active_lead_source_options() -> list[str]:
    """Return active Admin-managed LEAD_SOURCE dropdown options (cached under CACHE_NS_CRM)."""
    return cached_call(
        CACHE_NS_CRM,
        "active_lead_source_options",
        lambda: CrmDropdownOption.get_active_labels(CrmDropdownOption.Category.LEAD_SOURCE),
        timeout=120,
    )


def _rep_display_name(user) -> str:
    full = (user.get_full_name() or "").strip()
    return full or user.username


def _format_et_time_12h(dt: datetime) -> str:
    et = dt.astimezone(EASTERN_TZ)
    return et.strftime("%I:%M %p").lstrip("0")


def get_sales_rep_day_availability(target_date: date) -> list[dict]:
    """
    Return PII-free busy time slots for each active leasing sales rep on target_date (ET).
    Strictly <= 2 SQL queries, zero driver names/phones/hacks/notes.
    """
    from apps.core.models import User as CoreUser

    day_start = datetime(target_date.year, target_date.month, target_date.day, tzinfo=EASTERN_TZ)
    day_end = day_start + timedelta(days=1)

    reps = list(
        User.objects.filter(
            is_active=True,
            user_type=CoreUser.UserType.STAFF,
            sales_rep_calendar_profile__is_leasing_sales_rep=True,
        )
        .only("id", "username", "first_name", "last_name")
        .order_by("first_name", "username", "id")
    )
    if not reps:
        return []

    rep_ids = [r.pk for r in reps]
    appts = list(
        CrmAppointment.objects.filter(
            sales_rep_id__in=rep_ids,
            status__in=[CrmAppointment.Status.BOOKED, CrmAppointment.Status.CONFIRMED],
            scheduled_at__gte=day_start,
            scheduled_at__lt=day_end,
        )
        .order_by("scheduled_at", "id")
        .values_list("sales_rep_id", "scheduled_at", "duration_minutes")
    )

    slots_by_rep: dict[int, list[dict]] = {rid: [] for rid in rep_ids}
    for rep_id, sched_at, dur_mins in appts:
        dur = max(15, int(dur_mins or 30))
        start_et_dt = sched_at.astimezone(EASTERN_TZ)
        end_et_dt = (sched_at + timedelta(minutes=dur)).astimezone(EASTERN_TZ)
        slots_by_rep[rep_id].append(
            {
                "start_et": _format_et_time_12h(start_et_dt),
                "end_et": _format_et_time_12h(end_et_dt),
                "start_hhmm": start_et_dt.strftime("%H:%M"),
                "end_hhmm": end_et_dt.strftime("%H:%M"),
            }
        )

    return [
        {
            "id": rep.pk,
            "name": _rep_display_name(rep),
            "booked_count": len(slots_by_rep[rep.pk]),
            "busy_slots": slots_by_rep[rep.pk],
        }
        for rep in reps
    ]


INBOUND_SOURCES = frozenset(
    {
        CrmLead.Source.AFTER_HOURS_AI,
        CrmLead.Source.WEB_FORM,
        CrmLead.Source.WALK_IN,
        CrmLead.Source.PAID_ADS,
        CrmLead.Source.REFERRAL,
        CrmLead.Source.FB_GROUP,
        CrmLead.Source.WHATSAPP,
        CrmLead.Source.FLYER_QR,
        CrmLead.Source.TAXI_SCHOOL,
        CrmLead.Source.LISTING_SITE,
        CrmLead.Source.SOCIAL_VIDEO,
    }
)

CSV_MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MB
CSV_MAX_ROWS = 5000

PUBLIC_SOURCE_ALIAS_MAP: dict[str, str] = {
    "flyer_qr": CrmLead.Source.FLYER_QR,
    "flyer": CrmLead.Source.FLYER_QR,
    "qr": CrmLead.Source.FLYER_QR,
    "fb_group": CrmLead.Source.FB_GROUP,
    "fb": CrmLead.Source.FB_GROUP,
    "facebook": CrmLead.Source.FB_GROUP,
    "whatsapp": CrmLead.Source.WHATSAPP,
    "wa": CrmLead.Source.WHATSAPP,
    "taxi_school": CrmLead.Source.TAXI_SCHOOL,
    "school": CrmLead.Source.TAXI_SCHOOL,
    "listing_site": CrmLead.Source.LISTING_SITE,
    "listing": CrmLead.Source.LISTING_SITE,
    "taxify": CrmLead.Source.LISTING_SITE,
    "nyctaxicab": CrmLead.Source.LISTING_SITE,
    "social_video": CrmLead.Source.SOCIAL_VIDEO,
    "video": CrmLead.Source.SOCIAL_VIDEO,
    "tiktok": CrmLead.Source.SOCIAL_VIDEO,
    "reels": CrmLead.Source.SOCIAL_VIDEO,
    "youtube": CrmLead.Source.SOCIAL_VIDEO,
    "referral": CrmLead.Source.REFERRAL,
    "ref": CrmLead.Source.REFERRAL,
    "paid_ads": CrmLead.Source.PAID_ADS,
    "ads": CrmLead.Source.PAID_ADS,
    "web_form": CrmLead.Source.WEB_FORM,
    "web": CrmLead.Source.WEB_FORM,
}

CHANNEL_LINK_DEFINITIONS: tuple[dict[str, str], ...] = (
    {"label": "Flyers / QR Codes (Astoria, LIC, Airports)", "src": "flyer_qr", "sample_campaign": "astoria"},
    {"label": "Facebook Groups", "src": "fb_group", "sample_campaign": "nyc_tlc_drivers"},
    {"label": "WhatsApp Groups & Broadcasts", "src": "whatsapp", "sample_campaign": "driver_group"},
    {"label": "Taxi Schools", "src": "taxi_school", "sample_campaign": "master_cabbie"},
    {"label": "Listing Sites (Taxify / NYC Taxi Cab)", "src": "listing_site", "sample_campaign": "taxify"},
    {"label": "Social Video (TikTok / IG Reels / YouTube)", "src": "social_video", "sample_campaign": "wav_sienna"},
    {"label": "Driver Referrals", "src": "referral", "sample_campaign": "fleet_bonus"},
    {"label": "Paid Ads", "src": "paid_ads", "sample_campaign": "google_search"},
    {"label": "Direct Website / General", "src": "web_form", "sample_campaign": "qml_site"},
)

_CHANNEL_SAMPLE_CAMPAIGNS: dict[str, str] = {
    "bumper_sticker_ad": "queens_fleet",
    "referral": "fleet_bonus",
    "facebook": "nyc_tlc_drivers",
    "whatsapp": "driver_group",
    "flyer_run": "astoria",
    "taxi_school": "master_cabbie",
    "airport": "jfk_lot",
    "taxify_com": "taxify",
    "nyc_taxi_cab": "nyctaxicab",
    "social_video": "wav_sienna",
    "website_form": "qml_site",
    "walk_in": "lic_office",
}

_INTERNAL_ONLY_LEAD_SOURCES = frozenset(
    {
        "worked at qml (win-back)",
        "after-hours ai",
        "csv import",
        "other",
    }
)


def slugify_lead_source(label: str | None) -> str:
    """Turn a LEAD_SOURCE label into a clean URL-safe slug for /apply/?src=..."""
    return re.sub(r"[^a-z0-9]+", "_", str(label or "").strip().lower()).strip("_")[:60]


def build_public_apply_url(apply_base_url: str, *, src: str = "", campaign: str = "") -> str:
    """Strictly construct a trackable /apply/ URL from sanitized src and campaign parameters."""
    base = (apply_base_url or "").split("?", 1)[0].strip()
    if not base.endswith("/"):
        base = f"{base}/"
    params: dict[str, str] = {}
    clean_src = str(src or "").strip()[:80]
    clean_campaign = str(campaign or "").strip()[:80]
    if clean_src:
        params["src"] = clean_src
    if clean_campaign:
        params["campaign"] = clean_campaign
    return f"{base}?{urlencode(params)}" if params else base


def build_channel_links_for_active_sources(
    apply_base_url: str, active_labels: list[str] | None = None
) -> list[dict[str, str]]:
    """Build trackable /apply/ link rows dynamically from all active LEAD_SOURCE options."""
    labels = active_labels if active_labels is not None else get_active_lead_source_options()
    rows: list[dict[str, str]] = []
    seen_slugs: set[str] = set()
    for lbl in labels:
        clean_lbl = (lbl or "").strip()
        if not clean_lbl or clean_lbl.lower() in _INTERNAL_ONLY_LEAD_SOURCES:
            continue
        slug = slugify_lead_source(clean_lbl)
        if not slug or slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        sample_campaign = _CHANNEL_SAMPLE_CAMPAIGNS.get(slug, "")
        rows.append(
            {
                "label": clean_lbl,
                "src": slug,
                "sample_campaign": sample_campaign,
                "url": build_public_apply_url(apply_base_url, src=slug, campaign=sample_campaign),
                "base_src_url": build_public_apply_url(apply_base_url, src=slug),
            }
        )
    return rows


def build_channel_qr_svg(target_url: str, *, scale: int = 6, border: int = 2) -> str:
    """Generate a crisp pure-Python SVG QR code for a QML /apply/ tracking URL."""
    qr = segno.make(target_url, error="m")
    buf = io.BytesIO()
    qr.save(
        buf,
        kind="svg",
        scale=max(2, min(int(scale or 6), 12)),
        border=max(1, min(int(border or 2), 6)),
        xmldecl=False,
        dark="#0f172a",
        light="#ffffff",
    )
    return buf.getvalue().decode("utf-8")


def resolve_public_source(raw_src: str | None) -> str:
    """
    Map URL `?src=` parameter cleanly onto a CrmLead.Source legacy code OR an active
    Admin-configured LEAD_SOURCE label (default WEB_FORM).
    """
    raw_clean = str(raw_src or "").strip()
    if not raw_clean:
        return CrmLead.Source.WEB_FORM

    key = slugify_lead_source(raw_clean)
    # 1. Exact legacy code match (e.g. FLYER_QR, FB_GROUP, TAXI_SCHOOL)
    upper = key.upper()
    if upper in LEGACY_SOURCE_CODES:
        return upper

    # 2. Match active Admin-configured LEAD_SOURCE labels (verbatim or slugified)
    #    before falling back to legacy alias map so new/specific channels like
    #    Bumper Sticker Ad, Airport, Taxify.com, NYC Taxi Cab, or custom Admin sources
    #    retain their exact channel attribution.
    active_options = get_active_lead_source_options()
    for opt in active_options:
        if opt.lower() == raw_clean.lower() or slugify_lead_source(opt) == key:
            return opt[:80]

    # 3. Backwards-compatible short aliases (e.g. flyer_qr, fb, wa, taxify, nyctaxicab)
    if key in PUBLIC_SOURCE_ALIAS_MAP:
        return PUBLIC_SOURCE_ALIAS_MAP[key]

    return CrmLead.Source.WEB_FORM


def _load_not_approved_hack_keys() -> set[str]:
    """Return normalized hack match keys for all non-REINSTATED NotApprovedDriver entries."""
    blocked: set[str] = set()
    for raw_h in (
        NotApprovedDriver.objects.exclude(
            disposition=NotApprovedDriver.Disposition.REINSTATED
        ).values_list("driver_hack", flat=True)
    ):
        blocked.update(_hack_match_keys(raw_h))
    return blocked


def _load_active_qml_driver_sets() -> tuple[set[str], set[str], set[int]]:
    """
    Load active QML driver hack match keys, normalized phones, and driver IDs in 4 lightweight
    pos_mirror queries (shared by CSV import and win-back seeder).
    """
    def _fetch():
        active_hack_keys: set[str] = set()
        for raw_h in (
            PosDriverLeaseCard.objects.filter(Q(status_id__in=[0, 1]) | Q(status_id__isnull=True))
            .exclude(hack_license__isnull=True)
            .exclude(hack_license="")
            .values_list("hack_license", flat=True)
        ):
            active_hack_keys.update(_hack_match_keys(raw_h))

        active_driver_ids: set[int] = {
            int(did)
            for did in PosMedallion.objects.active()
            .exclude(current_driver_id__isnull=True)
            .exclude(current_driver_id=0)
            .values_list("current_driver_id", flat=True)
        }
        active_driver_ids.update(
            int(did)
            for did in PosDriverPreset.objects.active_medallion_leases(as_of=eastern_today())
            .values_list("driver_id", flat=True)
            .distinct()
        )

        active_phones: set[str] = set()
        for drv_id, raw_hk, cell, home, status_id in PosDriver.objects.filter(
            Q(status_id__in=[0, 1]) | Q(driver_id__in=active_driver_ids)
        ).values_list("driver_id", "hack_license", "cell_phone", "home_phone", "status_id"):
            active_driver_ids.add(drv_id)
            active_hack_keys.update(_hack_match_keys(raw_hk))
            for p_raw in (cell, home):
                p_norm = normalize_lead_phone(p_raw)
                if p_norm:
                    active_phones.add(p_norm)

        return active_hack_keys, active_phones, active_driver_ids

    return _safe_mirror_fetch(_fetch, (set(), set(), set()))


def _is_active_qml_driver(*, phone: str = "", hack_license: str = "") -> bool:
    """
    Targeted SQL `.exists()` check against read-only pos_mirror tables to see if this
    hack_license or phone belongs to a currently active QML driver (status_id IN (0, 1),
    active PosDriverLeaseCard, active PosMedallion.current_driver_id, or active phone).
    Never performs a full-table fetch into Python memory.
    """
    hk_keys = list(_hack_match_keys(hack_license))
    norm_phone = normalize_lead_phone(phone)
    last10 = norm_phone[-10:] if len(norm_phone) >= 10 else ""

    def _check() -> bool:
        if hk_keys:
            if PosDriverLeaseCard.objects.filter(
                Q(status_id__in=[0, 1]) | Q(status_id__isnull=True),
                hack_license__in=hk_keys,
            ).exists():
                return True
            if PosDriver.objects.filter(
                status_id__in=[0, 1],
                hack_license__in=hk_keys,
            ).exists():
                return True
            if PosMedallion.objects.active().filter(
                current_driver_id__in=PosDriver.objects.filter(
                    hack_license__in=hk_keys
                ).values("driver_id")
            ).exists():
                return True
        if last10:
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM pos_mirror.pos_drivers d
                    WHERE d.status_id IN (0, 1)
                      AND (
                          RIGHT(REGEXP_REPLACE(COALESCE(d.cell_phone, ''), '\\D', '', 'g'), 10) = %s
                          OR RIGHT(REGEXP_REPLACE(COALESCE(d.home_phone, ''), '\\D', '', 'g'), 10) = %s
                      )
                    LIMIT 1
                    """,
                    [last10, last10],
                )
                if cur.fetchone() is not None:
                    return True
        return False

    return bool(_safe_mirror_fetch(_check, False))


def ingest_lead(
    *,
    phone: str | None,
    full_name: str = "",
    email: str = "",
    hack_license: str = "",
    source: str = CrmLead.Source.WEB_FORM,
    campaign_tag: str = "",
    priority: str | None = None,
    preferred_lease_type: str = CrmLead.PreferredLeaseType.UNDECIDED,
    notes: str = "",
    assigned_to=None,
    source_after_hours_call=None,
    referred_by_driver_id: str = "",
    tlc_status_verified: bool = False,
    tlc_expiration_date: date | None = None,
    tlc_verified_at: datetime | None = None,
    tlc_license_type: str = "",
    skip_active_drivers: bool | None = None,
    skip_not_approved: bool = True,
    idempotency_key: str = "",
    actor=None,
) -> dict:
    """
    Canonical intake pipeline for all lead sources (Win-Back, Retell AI, Website Webhook,
    Public /apply/, Quick Add, CSV Import).
    Enforces:
      1) Canonical phone normalization (+1XXXXXXXXXX).
      2) Global CrmLeadSuppression (DNC) check.
      3) Insurance NotApprovedDriver (non-REINSTATED) check when skip_not_approved=True.
      4) Active pos_mirror driver suppression (for non-inbound/cold sources unless overridden).
      5) Idempotency by source_event_key and deduplication by phone (bumping priority to HOT on repeat).
    """
    norm_phone = normalize_lead_phone(phone)
    if not norm_phone:
        return {"ok": False, "outcome": "invalid_phone", "lead": None, "reason": "Valid 10-digit US phone required."}

    clean_source = normalize_lead_source(source, default=CrmLead.Source.WEB_FORM)

    valid_lease_types = {c[0] for c in CrmLead.PreferredLeaseType.choices}
    clean_lease_type = (preferred_lease_type or CrmLead.PreferredLeaseType.UNDECIDED).strip().upper()
    if clean_lease_type not in valid_lease_types:
        clean_lease_type = CrmLead.PreferredLeaseType.UNDECIDED

    if priority is None:
        if clean_source in COLD_SOURCES:
            clean_priority = CrmLead.Priority.STANDARD
        elif clean_source == CrmLead.Source.REFERRAL or clean_source.lower() == "referral":
            clean_priority = CrmLead.Priority.WARM
        else:
            clean_priority = CrmLead.Priority.HOT
    else:
        valid_priorities = {c[0] for c in CrmLead.Priority.choices}
        clean_priority = priority.strip().upper()
        if clean_priority not in valid_priorities:
            clean_priority = CrmLead.Priority.STANDARD

    clean_hack = normalize_crm_hack(hack_license)
    clean_campaign = (campaign_tag or "").strip()[:80]
    clean_name = (full_name or "").strip()[:150]
    clean_email = (email or "").strip()[:150]
    clean_notes = (notes or "").strip()
    clean_event_key = (idempotency_key or "").strip()[:140]

    # 1. Event-level idempotency check (e.g. duplicate Retell call_analyzed retry)
    if clean_event_key:
        existing_act = (
            CrmLeadActivity.objects.select_related("lead")
            .filter(source_event_key=clean_event_key)
            .first()
        )
        if existing_act is not None:
            return {
                "ok": True,
                "outcome": "duplicate_event",
                "created": False,
                "lead": existing_act.lead,
            }

    # 2. Global Do-Not-Call suppression check
    if CrmLeadSuppression.objects.filter(phone=norm_phone).exists():
        return {
            "ok": False,
            "outcome": "suppressed_dnc",
            "created": False,
            "lead": None,
            "reason": "Phone number is on the Do-Not-Call suppression list.",
        }

    # 2b. Insurance Not Approved check (blocks ACTIVE_BLOCK + REMOVED drivers)
    if skip_not_approved and clean_hack:
        alert = get_not_approved_driver_alert(clean_hack)
        if alert:
            return {
                "ok": False,
                "outcome": "skipped_not_approved",
                "created": False,
                "lead": None,
                "reason": f"Driver hack {clean_hack} is on Insurance Not Approved ({alert.get('reason') or 'Declined'}).",
            }

    # 3. Active QML driver check (cold/win-back sources never cold-call active QML drivers)
    enforce_active_skip = (
        (clean_source in COLD_SOURCES)
        if skip_active_drivers is None
        else bool(skip_active_drivers)
    )
    if enforce_active_skip and _is_active_qml_driver(phone=norm_phone, hack_license=clean_hack):
        return {
            "ok": False,
            "outcome": "skipped_active_driver",
            "created": False,
            "lead": None,
            "reason": "Driver is currently active in Bekman's pos_mirror.",
        }

    # 4. Atomic dedup / upsert by phone
    with transaction.atomic():
        if clean_event_key:
            existing_act = (
                CrmLeadActivity.objects.select_related("lead")
                .filter(source_event_key=clean_event_key)
                .first()
            )
            if existing_act is not None:
                return {
                    "ok": True,
                    "outcome": "duplicate_event",
                    "created": False,
                    "lead": existing_act.lead,
                }

        existing = CrmLead.objects.select_for_update().filter(phone=norm_phone).first()
        if existing is not None:
            if existing.status == CrmLead.Status.DO_NOT_CALL:
                CrmLeadSuppression.objects.get_or_create(
                    phone=norm_phone,
                    defaults={"reason": "Lead already marked Do Not Call"},
                )
                return {
                    "ok": False,
                    "outcome": "suppressed_dnc",
                    "created": False,
                    "lead": existing,
                    "reason": "Existing lead is marked Do Not Call.",
                }

            update_fields: list[str] = ["updated_at"]
            # Bump priority to HOT on repeat contact/submission
            if existing.priority != CrmLead.Priority.HOT:
                existing.priority = CrmLead.Priority.HOT
                update_fields.append("priority")
            if clean_name and not existing.full_name:
                existing.full_name = clean_name
                update_fields.append("full_name")
            if clean_email and not existing.email:
                existing.email = clean_email
                update_fields.append("email")
            if clean_hack and not existing.hack_license:
                existing.hack_license = clean_hack
                update_fields.append("hack_license")
            if clean_campaign and not existing.campaign_tag:
                existing.campaign_tag = clean_campaign
                update_fields.append("campaign_tag")
            if (
                clean_lease_type != CrmLead.PreferredLeaseType.UNDECIDED
                and existing.preferred_lease_type == CrmLead.PreferredLeaseType.UNDECIDED
            ):
                existing.preferred_lease_type = clean_lease_type
                update_fields.append("preferred_lease_type")
            if source_after_hours_call is not None and existing.source_after_hours_call_id is None:
                existing.source_after_hours_call = source_after_hours_call
                update_fields.append("source_after_hours_call")
            if tlc_status_verified and not existing.tlc_status_verified:
                existing.tlc_status_verified = True
                existing.tlc_expiration_date = tlc_expiration_date
                existing.tlc_verified_at = tlc_verified_at or timezone.now()
                existing.tlc_license_type = (tlc_license_type or "")[:60]
                update_fields.extend(
                    ["tlc_status_verified", "tlc_expiration_date", "tlc_verified_at", "tlc_license_type"]
                )
            if existing.status in (CrmLead.Status.LOST, CrmLead.Status.ATTEMPTING):
                existing.status = CrmLead.Status.NEW
                update_fields.append("status")
            if clean_notes:
                sep = "\n---\n" if existing.notes else ""
                existing.notes = f"{existing.notes}{sep}[{clean_source}] {clean_notes}"
                update_fields.append("notes")

            existing.save(update_fields=list(dict.fromkeys(update_fields)))
            try:
                CrmLeadActivity.objects.create(
                    lead=existing,
                    actor=actor,
                    activity_type=CrmLeadActivity.ActivityType.NOTE,
                    notes=f"Repeat inquiry via {clean_source}; priority bumped to HOT. {clean_notes[:300]}".strip(),
                    source_event_key=clean_event_key,
                )
            except IntegrityError:
                return {
                    "ok": True,
                    "outcome": "duplicate_event",
                    "created": False,
                    "lead": existing,
                }
            lead = existing
            outcome = "updated_duplicate"
            created = False
        else:
            lead = CrmLead.objects.create(
                full_name=clean_name,
                phone=norm_phone,
                email=clean_email,
                hack_license=clean_hack,
                source=clean_source,
                campaign_tag=clean_campaign,
                status=CrmLead.Status.NEW,
                priority=clean_priority,
                preferred_lease_type=clean_lease_type,
                tlc_status_verified=bool(tlc_status_verified),
                tlc_expiration_date=tlc_expiration_date,
                tlc_verified_at=tlc_verified_at if tlc_status_verified else None,
                tlc_license_type=(tlc_license_type or "")[:60],
                assigned_to=assigned_to,
                source_after_hours_call=source_after_hours_call,
                referred_by_driver_id=(referred_by_driver_id or "")[:40],
                notes=clean_notes,
            )
            CrmLeadActivity.objects.create(
                lead=lead,
                actor=actor,
                activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
                notes=f"Lead ingested via {lead.get_source_display()} (priority {lead.priority}).",
                source_event_key=clean_event_key,
            )
            outcome = "created"
            created = True

    invalidate_crm_cache()
    return {"ok": True, "outcome": outcome, "created": created, "lead": lead}


# ============================================================================
# Live NYC Open Data TLC Verification (jb3k-j3gp)
# ============================================================================


def query_socrata_tlc_batch(
    hacks: list[str],
    *,
    timeout: int = 10,
    batch_size: int = SOCRATA_DEFAULT_BATCH_SIZE,
) -> tuple[dict[str, dict], str | None]:
    """
    Cross-match a list of hack numbers against NYC Open Data jb3k-j3gp using
    `$where=license_number in(...)` in small URL-safe chunks (<= 75 per GET request).
    Strictly sanitizes every hack to 6–7 digits, queries real jb3k-j3gp columns only,
    handles leading-zero / 6-vs-7-digit variants cleanly, and includes the response
    body snippet on any HTTP error. Never downloads full dataset into RAM.
    """
    sanitized_hacks = sorted({sanitize_tlc_hack_digits(h) for h in hacks if sanitize_tlc_hack_digits(h)})
    if not sanitized_hacks:
        return {}, None

    cfg = CrmSettings.get_solo()
    headers = {"Accept": "application/json"}
    if cfg.tlc_api_app_token:
        headers["X-App-Token"] = cfg.tlc_api_app_token.strip()

    eff_chunk = max(1, min(int(batch_size or SOCRATA_DEFAULT_BATCH_SIZE), SOCRATA_MAX_BATCH_SIZE))
    today = eastern_today()
    found_by_exact: dict[str, dict] = {}
    found_by_stripped: dict[str, dict] = {}

    for start in range(0, len(sanitized_hacks), eff_chunk):
        chunk = sanitized_hacks[start : start + eff_chunk]
        # Build safe digit-only query variants for 6-digit / leading-zero TLC numbers
        query_values: list[str] = []
        seen_vals: set[str] = set()
        for hk in chunk:
            candidates = [hk]
            if len(hk) == 6:
                candidates.append(hk.zfill(7))
            elif len(hk) == 7 and hk.startswith("0"):
                candidates.append(hk[1:])
            for val in candidates:
                if val not in seen_vals:
                    seen_vals.add(val)
                    query_values.append(val)

        in_clause = ",".join(f"'{val}'" for val in query_values)
        try:
            resp = requests.get(
                NYC_TLC_API_URL,
                params={
                    "$select": "license_number,name,type,expiration_date,last_updated_date",
                    "$where": f"license_number in ({in_clause})",
                    "$limit": SOCRATA_DEFAULT_LIMIT,
                },
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code != 200:
                snippet = (getattr(resp, "text", "") or "").strip()[:300]
                err_msg = (
                    f"NYC Open Data TLC API returned HTTP {resp.status_code}"
                    + (f": {snippet}" if snippet else "")
                )
                logger.warning(err_msg)
                return {}, err_msg
            payload = resp.json()
            if not isinstance(payload, list):
                return {}, "Unexpected JSON response from NYC Open Data TLC API"
        except Exception as exc:  # noqa: BLE001
            err_msg = f"TLC API request failed: {exc}"
            logger.warning(err_msg)
            return {}, err_msg

        for row in payload:
            if not isinstance(row, dict):
                continue
            row_digits = sanitize_tlc_hack_digits(row.get("license_number"))
            if not row_digits:
                continue
            raw_name = str(row.get("name") or "").strip()
            if "," in raw_name:
                parts = [p.strip() for p in raw_name.split(",") if p.strip()]
                tlc_name = f"{parts[1]} {parts[0]}".strip() if len(parts) >= 2 else raw_name
            else:
                tlc_name = raw_name
            exp_date = _parse_iso_date_prefix(row.get("expiration_date"))
            upd_date = _parse_iso_date_prefix(row.get("last_updated_date"))
            lic_type = str(row.get("type") or "").strip()[:60]
            is_active = bool(exp_date is None or exp_date >= today)
            parsed = {
                "found": True,
                "active": is_active,
                "license_number": row_digits,
                "tlc_name": tlc_name,
                "expiration_date": exp_date.isoformat() if exp_date else None,
                "expiration_date_obj": exp_date,
                "last_updated": upd_date.isoformat() if upd_date else None,
                "license_type": lic_type,
                "error": None,
            }
            prev = found_by_exact.get(row_digits)
            if prev is None or (parsed["active"] and not prev["active"]):
                found_by_exact[row_digits] = parsed
            stripped_key = row_digits.lstrip("0")
            prev_s = found_by_stripped.get(stripped_key)
            if prev_s is None or (parsed["active"] and not prev_s["active"]):
                found_by_stripped[stripped_key] = parsed

    # Map results cleanly back onto every requested sanitized hack (handling leading zeros)
    found_map: dict[str, dict] = {}
    for hk in sanitized_hacks:
        rec = found_by_exact.get(hk) or found_by_stripped.get(hk.lstrip("0"))
        if rec is not None:
            found_map[hk] = rec
    return found_map, None


def verify_lead_tlc_live(lead: CrmLead, *, actor=None, hack_override: str = "") -> dict:
    """
    1-click POST TLC verification for a single lead against Socrata jb3k-j3gp (5s timeout).
    Never called on GET. Persists CrmLead + CrmTlcStatus + CrmLeadActivity(TLC_CHECK).
    """
    hk = sanitize_tlc_hack_digits(hack_override or lead.hack_license)
    if not hk:
        return {"ok": False, "error": "Enter a valid 6- or 7-digit TLC Hack License number before verifying."}

    if hack_override and hk != lead.hack_license:
        lead.hack_license = hk
        lead.save(update_fields=["hack_license", "updated_at"])

    found_map, api_err = query_socrata_tlc_batch([hk], timeout=5)
    if api_err:
        return {"ok": False, "error": api_err}

    now = timezone.now()
    rec = found_map.get(hk)
    if rec and rec["active"]:
        lead.tlc_status_verified = True
        lead.tlc_expiration_date = rec["expiration_date_obj"]
        lead.tlc_verified_at = now
        lead.tlc_license_type = rec["license_type"] or "MEDALLION DRIVER"
        if not lead.full_name and rec["tlc_name"]:
            lead.full_name = rec["tlc_name"]
        lead.save(
            update_fields=[
                "full_name",
                "tlc_status_verified",
                "tlc_expiration_date",
                "tlc_verified_at",
                "tlc_license_type",
                "updated_at",
            ]
        )
        _persist_tlc_result(hk, rec, now=now)
        CrmLeadActivity.objects.create(
            lead=lead,
            actor=actor,
            activity_type=CrmLeadActivity.ActivityType.TLC_CHECK,
            notes=(
                f"TLC Verified ACTIVE for hack {hk} "
                f"(Exp: {rec['expiration_date'] or 'N/A'}, Type: {lead.tlc_license_type})."
            ),
        )
        invalidate_crm_cache()
        return {
            "ok": True,
            "active": True,
            "found": True,
            "expiration_date": rec["expiration_date"],
            "license_type": lead.tlc_license_type,
            "tlc_name": rec["tlc_name"],
        }

    # Expired or not found
    lead.tlc_status_verified = False
    lead.tlc_expiration_date = rec["expiration_date_obj"] if rec else None
    lead.tlc_verified_at = now
    lead.tlc_license_type = (rec["license_type"] if rec else "")
    lead.save(
        update_fields=[
            "tlc_status_verified",
            "tlc_expiration_date",
            "tlc_verified_at",
            "tlc_license_type",
            "updated_at",
        ]
    )
    persist_payload = rec or {
        "found": False,
        "active": False,
        "tlc_name": "",
        "expiration_date": None,
        "last_updated": None,
        "error": None,
    }
    _persist_tlc_result(hk, persist_payload, now=now)
    status_lbl = "EXPIRED" if rec else "NOT FOUND"
    CrmLeadActivity.objects.create(
        lead=lead,
        actor=actor,
        activity_type=CrmLeadActivity.ActivityType.TLC_CHECK,
        notes=f"TLC Check {status_lbl} for hack {hk}.",
    )
    invalidate_crm_cache()
    return {
        "ok": True,
        "active": False,
        "found": bool(rec),
        "expiration_date": rec["expiration_date"] if rec else None,
        "license_type": lead.tlc_license_type,
        "tlc_name": rec["tlc_name"] if rec else "",
    }


# ============================================================================
# Setter Dispositions, Booking & Appointment Outcomes
# ============================================================================


UNREACHABLE_CADENCE_HOURS: dict[int, int] = {
    1: 24,
    2: 48,
    3: 72,
}
UNREACHABLE_AUTO_RETIRE_ATTEMPT = 4


def get_lead_unreachable_streak(lead: CrmLead) -> int:
    """
    Count consecutive NO_ANSWER / VOICEMAIL attempts since the latest BOOKING,
    NO_SHOW bounce-back, CALLBACK_REQUESTED, or QUALIFIED milestone.
    Falls back to lead.attempt_count if no activity rows exist yet.
    """
    if int(lead.attempt_count or 0) <= 0:
        return 0
    rows = list(
        CrmLeadActivity.objects.filter(lead_id=lead.pk)
        .order_by("-created_at", "-id")
        .values_list("activity_type", "outcome", "notes")[:25]
    )
    if not rows:
        return int(lead.attempt_count or 0)

    streak = 0
    for act_type, outcome, act_notes in rows:
        if act_type == CrmLeadActivity.ActivityType.BOOKING:
            break
        if outcome in (
            CrmLeadActivity.Outcome.BOOKED,
            CrmLeadActivity.Outcome.CALLBACK_REQUESTED,
            CrmLeadActivity.Outcome.QUALIFIED,
        ):
            break
        if act_type == CrmLeadActivity.ActivityType.STATUS_CHANGE and "no-show" in (act_notes or "").lower():
            break
        if act_type == CrmLeadActivity.ActivityType.CALL and outcome in (
            CrmLeadActivity.Outcome.NO_ANSWER,
            CrmLeadActivity.Outcome.VOICEMAIL,
        ):
            streak += 1
    return streak


def record_lead_disposition(
    lead: CrmLead,
    *,
    actor,
    outcome: str,
    notes: str = "",
    callback_at: datetime | None = None,
    hack_license: str | None = None,
    preferred_lease_type: str | None = None,
    full_name: str | None = None,
) -> CrmLead:
    """
    Apply a setter call disposition, escalating unreachable cadence (24h -> 48h -> 72h -> LOST
    on 4th unreachable attempt since last booking/no-show), update suppression, and log activity.
    """
    clean_outcome = (outcome or "").strip().upper()
    valid_outcomes = {c[0] for c in CrmLeadActivity.Outcome.choices}
    if clean_outcome not in valid_outcomes:
        raise ValueError(f"Invalid disposition outcome: {outcome}")

    now = timezone.now()
    with transaction.atomic():
        locked = CrmLead.objects.select_for_update().get(pk=lead.pk)
        if full_name is not None and full_name.strip():
            locked.full_name = full_name.strip()[:150]
        if hack_license is not None and hack_license.strip():
            locked.hack_license = normalize_crm_hack(hack_license)
        if preferred_lease_type and preferred_lease_type in {
            c[0] for c in CrmLead.PreferredLeaseType.choices
        }:
            locked.preferred_lease_type = preferred_lease_type

        prev_unreachable_streak = (
            get_lead_unreachable_streak(locked)
            if clean_outcome
            in (CrmLeadActivity.Outcome.NO_ANSWER, CrmLeadActivity.Outcome.VOICEMAIL)
            else 0
        )
        locked.attempt_count = int(locked.attempt_count or 0) + 1
        locked.last_attempt_at = now
        auto_retired = False
        new_unreachable_streak = prev_unreachable_streak

        if clean_outcome in (
            CrmLeadActivity.Outcome.NO_ANSWER,
            CrmLeadActivity.Outcome.VOICEMAIL,
        ):
            new_unreachable_streak = prev_unreachable_streak + 1
            if new_unreachable_streak >= UNREACHABLE_AUTO_RETIRE_ATTEMPT:
                locked.status = CrmLead.Status.LOST
                locked.next_follow_up_at = None
                auto_retired = True
            else:
                hours = UNREACHABLE_CADENCE_HOURS.get(new_unreachable_streak, 72)
                locked.status = CrmLead.Status.ATTEMPTING
                locked.next_follow_up_at = now + timedelta(hours=hours)
        elif clean_outcome == CrmLeadActivity.Outcome.BUSY:
            locked.status = CrmLead.Status.ATTEMPTING
            locked.next_follow_up_at = callback_at or (now + timedelta(hours=24))
        elif clean_outcome == CrmLeadActivity.Outcome.CALLBACK_REQUESTED:
            locked.status = CrmLead.Status.CONTACTED
            locked.priority = (
                CrmLead.Priority.WARM
                if locked.priority == CrmLead.Priority.STANDARD
                else locked.priority
            )
            locked.next_follow_up_at = callback_at or (now + timedelta(hours=4))
        elif clean_outcome == CrmLeadActivity.Outcome.QUALIFIED:
            locked.status = CrmLead.Status.QUALIFIED
            locked.next_follow_up_at = callback_at
        elif clean_outcome in (
            CrmLeadActivity.Outcome.NOT_INTERESTED,
            CrmLeadActivity.Outcome.WRONG_NUMBER,
        ):
            locked.status = CrmLead.Status.LOST
            locked.next_follow_up_at = None
        elif clean_outcome == CrmLeadActivity.Outcome.DNC:
            locked.status = CrmLead.Status.DO_NOT_CALL
            locked.next_follow_up_at = None
            CrmLeadSuppression.objects.get_or_create(
                phone=locked.phone,
                defaults={
                    "reason": (notes or "Marked DNC by setter")[:255],
                    "added_by": actor,
                },
            )

        if notes:
            sep = "\n" if locked.notes else ""
            locked.notes = f"{locked.notes}{sep}{notes.strip()}"

        locked.save()
        CrmLeadActivity.objects.create(
            lead=locked,
            actor=actor,
            activity_type=CrmLeadActivity.ActivityType.CALL,
            outcome=clean_outcome,
            notes=(notes or "").strip(),
        )
        if auto_retired:
            CrmLeadActivity.objects.create(
                lead=locked,
                actor=actor,
                activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
                notes="Auto-retired after 4 unreachable attempts",
            )
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id=f"lead:{locked.pk}",
            action=f"LEAD_DISPOSITION_{clean_outcome}",
            diff_json={
                "status": locked.status,
                "attempt_count": locked.attempt_count,
                "unreachable_streak": new_unreachable_streak,
                "auto_retired": auto_retired,
                "next_follow_up_at": locked.next_follow_up_at.isoformat() if locked.next_follow_up_at else None,
            },
        )

    invalidate_crm_cache()
    return locked


def book_lead_appointment(
    lead: CrmLead,
    *,
    actor,
    sales_rep=None,
    scheduled_at: datetime,
    hack_license: str = "",
    preferred_lease_type: str = "",
    source: str = "",
    full_name: str = "",
    duration_minutes: int = 30,
    location: str = DEFAULT_QML_OFFICE_LOCATION,
    notes: str = "",
    auto_assign_first_available: bool = False,
) -> tuple[CrmAppointment, dict]:
    """
    Gate and book an in-office QML leasing appointment:
      - Requires non-empty source, valid hack_license, and preferred_lease_type != UNDECIDED.
      - Hard-blocks drivers on insurance.NotApprovedDriver (non-REINSTATED) or active pos_mirror fleet.
      - Hard-blocks unless lead.tlc_status_verified=True, hack matches verified TLC digits, and
        lead.tlc_expiration_date is present and not in the past.
      - Requires active sales_rep flagged as is_leasing_sales_rep=True (or auto_assign_first_available=True).
      - Enforces atomic server-side double-booking prevention for active BOOKED/CONFIRMED slots.
      - Commits appointment + lead status + BOOKING activity atomically, then triggers
        post-commit Gmail API .ics email + 1-segment GSM-7 confirmation SMS.
    """
    fresh_lead = CrmLead.objects.get(pk=lead.pk)

    eff_source = (source or fresh_lead.source or "").strip()
    if not eff_source:
        raise ValueError("A Lead Source is required before booking an appointment.")

    eff_hack = normalize_crm_hack(hack_license or fresh_lead.hack_license)
    if not eff_hack:
        raise ValueError("A valid TLC Hack License is required before booking an appointment.")

    eff_lease = (preferred_lease_type or fresh_lead.preferred_lease_type or "").strip().upper()
    valid_lease_types = {
        c[0] for c in CrmLead.PreferredLeaseType.choices
        if c[0] != CrmLead.PreferredLeaseType.UNDECIDED
    }
    if eff_lease not in valid_lease_types:
        raise ValueError("Select a Preferred Lease Type (Shift, Weekly, LTO, or WAV) before booking.")

    not_approved = get_not_approved_driver_alert(eff_hack)
    if not_approved:
        reason = not_approved.get("reason") or "Carrier Declined"
        raise ValueError(
            f"Insurance Declined ({reason}) — escalate to Sales Manager before booking."
        )

    if _is_active_qml_driver(phone=fresh_lead.phone, hack_license=eff_hack):
        raise ValueError(
            "Driver is already an active QML driver in Bekman's — cannot book as a new leasing lead."
        )

    submitted_digits = sanitize_tlc_hack_digits(eff_hack)
    verified_digits = sanitize_tlc_hack_digits(fresh_lead.hack_license)
    same_verified_hack = bool(
        submitted_digits
        and verified_digits
        and submitted_digits.lstrip("0") == verified_digits.lstrip("0")
    )
    if not fresh_lead.tlc_status_verified or not same_verified_hack:
        raise ValueError(
            "TLC license must be verified before booking — click 'Verify TLC' first."
        )
    if fresh_lead.tlc_expiration_date is None or fresh_lead.tlc_expiration_date < eastern_today():
        raise ValueError(
            "TLC license expiration date is missing or expired — click 'Verify TLC' to confirm an active license before booking."
        )

    if not auto_assign_first_available:
        if sales_rep is None or not sales_rep.is_active:
            raise ValueError("Select an active Leasing Sales Rep.")
        rep_profile = SalesRepCalendarProfile.objects.filter(
            user_id=sales_rep.pk,
            is_leasing_sales_rep=True,
        ).first()
        if rep_profile is None:
            raise ValueError("Selected user is not enabled as a Leasing Sales Rep.")

    if scheduled_at is None:
        raise ValueError("Appointment date and time (ET) are required.")
    if timezone.is_naive(scheduled_at):
        scheduled_at = timezone.make_aware(scheduled_at, EASTERN_TZ)

    eff_duration = max(15, min(int(duration_minutes or 30), 180))
    new_start = scheduled_at
    new_end = scheduled_at + timedelta(minutes=eff_duration)
    et_day = scheduled_at.astimezone(EASTERN_TZ).date()
    day_start = datetime(et_day.year, et_day.month, et_day.day, tzinfo=EASTERN_TZ)
    day_end = day_start + timedelta(days=1)

    with transaction.atomic():
        locked = CrmLead.objects.select_for_update().get(pk=lead.pk)
        if locked.status == CrmLead.Status.DO_NOT_CALL:
            raise ValueError("Cannot book an appointment for a Do-Not-Call lead.")
        if CrmLeadSuppression.objects.filter(phone=locked.phone).exists():
            raise ValueError("Cannot book an appointment for a suppressed DNC phone number.")

        # Lock active rep profiles to prevent concurrent double-booking race conditions
        active_rep_ids = list(
            SalesRepCalendarProfile.objects.select_for_update()
            .filter(is_leasing_sales_rep=True, user__is_active=True)
            .values_list("user_id", flat=True)
        )
        active_reps = list(
            User.objects.filter(pk__in=active_rep_ids)
            .only("id", "username", "first_name", "last_name", "email")
            .order_by("first_name", "username", "id")
        )
        if not active_reps:
            raise ValueError("No active Leasing Sales Reps are enabled in Calendar Settings.")

        existing_appts = list(
            CrmAppointment.objects.filter(
                sales_rep_id__in=active_rep_ids,
                status__in=[CrmAppointment.Status.BOOKED, CrmAppointment.Status.CONFIRMED],
                scheduled_at__gte=day_start - timedelta(hours=4),
                scheduled_at__lt=day_end + timedelta(hours=4),
            ).values_list("sales_rep_id", "scheduled_at", "duration_minutes")
        )

        day_counts: dict[int, int] = {r.pk: 0 for r in active_reps}
        conflicts_by_rep: dict[int, tuple[datetime, datetime]] = {}
        for rep_id, ex_start, ex_dur in existing_appts:
            ex_end = ex_start + timedelta(minutes=max(15, int(ex_dur or 30)))
            if day_start <= ex_start < day_end:
                day_counts[rep_id] = day_counts.get(rep_id, 0) + 1
            # Half-open interval overlap: adjacent slots (10:00-10:30 & 10:30-11:00) do NOT conflict
            if ex_start < new_end and ex_end > new_start and rep_id not in conflicts_by_rep:
                conflicts_by_rep[rep_id] = (ex_start, ex_end)

        free_reps = [r for r in active_reps if r.pk not in conflicts_by_rep]

        if auto_assign_first_available:
            if not free_reps:
                raise ValueError(
                    f"All leasing sales reps are already booked at {_format_et_time_12h(new_start)} ET. Please choose another time."
                )
            sales_rep = min(
                free_reps,
                key=lambda r: (day_counts.get(r.pk, 0), _rep_display_name(r).lower(), r.pk),
            )
        else:
            if sales_rep.pk in conflicts_by_rep:
                c_start, c_end = conflicts_by_rep[sales_rep.pk]
                free_names = ", ".join(_rep_display_name(r) for r in free_reps)
                suggestion = (
                    f"Free reps at this time: {free_names}."
                    if free_names
                    else "No other sales reps are free at this time — please choose another slot."
                )
                raise ValueError(
                    f"{_rep_display_name(sales_rep)} is already booked "
                    f"({_format_et_time_12h(c_start)}–{_format_et_time_12h(c_end)} ET). {suggestion}"
                )

        if full_name.strip():
            locked.full_name = full_name.strip()[:150]
        locked.hack_license = eff_hack
        locked.preferred_lease_type = eff_lease
        locked.status = CrmLead.Status.APPOINTMENT_BOOKED
        locked.next_follow_up_at = None
        locked.attempt_count = int(locked.attempt_count or 0) + 1
        locked.last_attempt_at = timezone.now()
        locked.save()

        appt = CrmAppointment.objects.create(
            lead=locked,
            sales_rep=sales_rep,
            booked_by=actor,
            scheduled_at=scheduled_at,
            duration_minutes=eff_duration,
            location=(location or DEFAULT_QML_OFFICE_LOCATION).strip()[:255],
            status=CrmAppointment.Status.BOOKED,
            sales_outcome_notes=(notes or "").strip(),
        )
        CrmLeadActivity.objects.create(
            lead=locked,
            actor=actor,
            activity_type=CrmLeadActivity.ActivityType.BOOKING,
            outcome=CrmLeadActivity.Outcome.BOOKED,
            notes=f"Booked appt #{appt.pk} with {sales_rep.username} for {scheduled_at.astimezone(EASTERN_TZ).strftime('%Y-%m-%d %I:%M %p ET')}. {(notes or '').strip()}".strip(),
        )
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id=f"appt:{appt.pk}",
            action="CRM_APPOINTMENT_BOOKED",
            diff_json={
                "lead_id": locked.pk,
                "sales_rep": sales_rep.username,
                "auto_assigned": bool(auto_assign_first_available),
                "scheduled_at": scheduled_at.isoformat(),
                "hack_license": eff_hack,
                "preferred_lease_type": eff_lease,
            },
        )

    invalidate_crm_cache()
    notif_result = dispatch_booking_notifications(appt, actor=actor)
    appt.refresh_from_db()
    return appt, notif_result


PENDING_HACK_PREFIX = "PENDING"

LEAD_SOURCE_TO_OPP_SOURCE: dict[str, str] = {
    CrmLead.Source.WINBACK_POS: "Worked at QML",
    CrmLead.Source.REFERRAL: "Referral",
    CrmLead.Source.FB_GROUP: "Facebook",
    CrmLead.Source.FLYER_QR: "Flyer",
}

LEAD_LEASE_TO_OPP_LEASE: dict[str, str] = {
    CrmLead.PreferredLeaseType.SHIFT: "DOV",
    CrmLead.PreferredLeaseType.WEEKLY: "Weekly",
    CrmLead.PreferredLeaseType.LTO: "LTO",
    CrmLead.PreferredLeaseType.WAV: "WAV",
    CrmLead.PreferredLeaseType.UNDECIDED: "",
}


def _owner_label_for_user(user) -> str:
    if user is None:
        return ""
    return ((getattr(user, "email", "") or "").strip() or getattr(user, "username", ""))[:120]


def _is_placeholder_hack(hack: str | None) -> bool:
    return (hack or "").strip().upper().startswith(PENDING_HACK_PREFIX)


def find_or_create_crm_contact_for_lead(lead: CrmLead, *, actor=None) -> CrmContact:
    """
    Find or create the matching CrmContact for a CrmLead, deduping cleanly by:
      1) Normalized real TLC hack license (never colliding on PENDING* placeholders)
      2) Already-linked lead.converted_contact
      3) Normalized 10-digit US phone number
    Safely upgrades a PENDING* placeholder contact to a real hack only when no other
    CrmContact already owns that real hack (reusing the existing real contact instead).
    """
    raw_hk = normalize_crm_hack(lead.hack_license)
    real_hk = "" if _is_placeholder_hack(raw_hk) else raw_hk
    norm_phone = normalize_lead_phone(lead.phone)
    last10 = norm_phone[-10:] if len(norm_phone) >= 10 else ""

    parts = (lead.full_name or "").strip().split(None, 1)
    first_name = parts[0][:80] if parts else ""
    last_name = parts[1][:80] if len(parts) > 1 else ""
    mapped_source = LEAD_SOURCE_TO_OPP_SOURCE.get(lead.source, lead.get_source_display())[:80]

    contact: CrmContact | None = None

    # 1. Exact match by real hack license always wins to prevent IntegrityError
    if real_hk:
        contact = CrmContact.objects.filter(hack_license=real_hk).first()

    # 2. Existing linked contact on the lead
    if contact is None and lead.converted_contact_id:
        linked = CrmContact.objects.filter(pk=lead.converted_contact_id).first()
        if linked is not None:
            if real_hk and _is_placeholder_hack(linked.hack_license):
                # Safe to upgrade because step 1 confirmed no contact holds real_hk
                linked.hack_license = real_hk
                linked.save(update_fields=["hack_license", "updated_at"])
            contact = linked

    # 3. Match by normalized 10-digit phone
    if contact is None and last10:
        last4 = last10[-4:]
        for cand in CrmContact.objects.filter(phone__icontains=last4).order_by("id"):
            if normalize_lead_phone(cand.phone) == norm_phone:
                if real_hk and _is_placeholder_hack(cand.hack_license):
                    cand.hack_license = real_hk
                    cand.save(update_fields=["hack_license", "updated_at"])
                contact = cand
                break

    # 4. Create new CrmContact if no existing match
    if contact is None:
        contact_hack = real_hk or (
            f"{PENDING_HACK_PREFIX}{last10}" if last10 else f"{PENDING_HACK_PREFIX}LEAD{lead.pk}"
        )
        contact, _ = CrmContact.objects.get_or_create(
            hack_license=contact_hack,
            defaults={
                "first_name": first_name,
                "last_name": last_name,
                "phone": lead.phone_display,
                "email": lead.email,
                "lead_source": mapped_source,
                "contact_owner": _owner_label_for_user(actor),
                "tlc_expiration_date": lead.tlc_expiration_date,
                "tlc_last_checked_at": lead.tlc_verified_at,
                "notes": lead.notes,
            },
        )
    else:
        changed = False
        if not contact.first_name and first_name:
            contact.first_name = first_name
            changed = True
        if not contact.last_name and last_name:
            contact.last_name = last_name
            changed = True
        if not contact.phone and lead.phone:
            contact.phone = lead.phone_display
            changed = True
        if not contact.email and lead.email:
            contact.email = lead.email
            changed = True
        if not contact.lead_source and mapped_source:
            contact.lead_source = mapped_source
            changed = True
        if not contact.tlc_expiration_date and lead.tlc_expiration_date:
            contact.tlc_expiration_date = lead.tlc_expiration_date
            changed = True
        if not contact.tlc_last_checked_at and lead.tlc_verified_at:
            contact.tlc_last_checked_at = lead.tlc_verified_at
            changed = True
        if changed:
            contact.save()

    if lead.converted_contact_id != contact.pk:
        lead.converted_contact = contact
        lead.save(update_fields=["converted_contact", "updated_at"])
    return contact


def promote_lead_to_crm_contact(lead: CrmLead, *, actor=None) -> CrmContact:
    """Promote a WON leasing lead into CrmContact (idempotent by normalized hack_license)."""
    hk = normalize_crm_hack(lead.hack_license)
    if not hk:
        raise ValueError("Lead must have a TLC Hack License to promote to CrmContact.")
    return find_or_create_crm_contact_for_lead(lead, actor=actor)


def convert_lead_to_opportunity(
    lead: CrmLead,
    actor,
    *,
    sales_rep=None,
    stage: str | None = None,
    notes: str = "",
) -> CrmOpportunity:
    """
    Idempotently convert a CrmLead into a CrmContact + CrmOpportunity:
      - Finds or creates the matching CrmContact (deduped by hack license or normalized phone).
      - If lead.converted_opportunity already exists, returns it without duplicating.
      - Otherwise creates a CrmOpportunity pre-filled with lead details and consolidated context,
        leaving CrmOpportunity.driver_hack blank ('') when the lead has no real TLC hack yet.
      - Updates lead status to QUALIFIED if still NEW / ATTEMPTING / CONTACTED.
      - Logs CrmLeadActivity + AuditLog and invalidates CACHE_NS_CRM.
    """
    with transaction.atomic():
        locked = CrmLead.objects.select_for_update().get(pk=lead.pk)
        contact = find_or_create_crm_contact_for_lead(locked, actor=actor)

        if locked.converted_opportunity_id is not None:
            return CrmOpportunity.objects.get(pk=locked.converted_opportunity_id)

        raw_hk = normalize_crm_hack(locked.hack_license)
        opp_hack = "" if _is_placeholder_hack(raw_hk) else raw_hk

        latest_appt = (
            CrmAppointment.objects.select_related("sales_rep")
            .filter(lead=locked)
            .order_by("-scheduled_at", "-id")
            .first()
        )
        owner_user = sales_rep or (latest_appt.sales_rep if latest_appt else None) or actor
        owner_str = _owner_label_for_user(owner_user)

        opp_source = LEAD_SOURCE_TO_OPP_SOURCE.get(
            locked.source, locked.get_source_display()
        )[:80]
        opp_lease = LEAD_LEASE_TO_OPP_LEASE.get(locked.preferred_lease_type, "")
        eff_stage = (stage or "Open / Quoted").strip()[:60] or "Open / Quoted"

        note_parts: list[str] = []
        if locked.campaign_tag:
            note_parts.append(f"Lead Campaign: {locked.campaign_tag}")
        if locked.notes.strip():
            note_parts.append(locked.notes.strip())
        if latest_appt is not None:
            appt_dt = format_est_datetime(latest_appt.scheduled_at)
            appt_line = f"Appointment ({latest_appt.get_status_display()}): {appt_dt} with {latest_appt.sales_rep.username}"
            if latest_appt.sales_outcome_notes.strip():
                appt_line = f"{appt_line} — {latest_appt.sales_outcome_notes.strip()}"
            note_parts.append(appt_line)

        recent_acts = list(
            CrmLeadActivity.objects.filter(lead=locked)
            .exclude(notes="")
            .order_by("-created_at", "-id")[:5]
        )
        if recent_acts:
            act_lines = []
            for act in reversed(recent_acts):
                lbl = act.get_outcome_display() if act.outcome else act.get_activity_type_display()
                snippet = act.notes.strip().replace("\n", " ")[:180]
                act_lines.append(f"- [{lbl}] {snippet}")
            note_parts.append("Recent Lead Activity:\n" + "\n".join(act_lines))

        if (notes or "").strip():
            note_parts.append(notes.strip())

        opp = CrmOpportunity.objects.create(
            driver_hack=opp_hack,
            driver_name=locked.full_name or contact.full_name,
            phone=locked.phone_display,
            email=locked.email or contact.email,
            source=opp_source,
            lease_looking_for=opp_lease,
            stage=eff_stage,
            owner=owner_str,
            note="\n\n".join(p for p in note_parts if p),
            created_by=actor,
            updated_by=actor,
        )

        update_fields = ["converted_opportunity", "converted_contact", "updated_at"]
        locked.converted_opportunity = opp
        locked.converted_contact = contact
        if locked.status in (
            CrmLead.Status.NEW,
            CrmLead.Status.ATTEMPTING,
            CrmLead.Status.CONTACTED,
        ):
            locked.status = CrmLead.Status.QUALIFIED
            update_fields.append("status")
        locked.save(update_fields=update_fields)

        CrmLeadActivity.objects.create(
            lead=locked,
            actor=actor,
            activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
            notes=f"Converted to CRM Opportunity #{opp.pk} ({opp.stage}).",
        )
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id=f"lead:{locked.pk}",
            action="CRM_LEAD_CONVERTED_TO_OPPORTUNITY",
            diff_json={
                "lead_id": locked.pk,
                "opportunity_id": opp.pk,
                "contact_id": contact.pk,
                "stage": opp.stage,
                "owner": opp.owner,
                "driver_hack": opp.driver_hack,
            },
        )

    invalidate_crm_cache()
    return opp


def clear_all_leads(*, clear_suppressions: bool = False, actor=None) -> dict[str, int]:
    """
    Admin-only testing wipe for Leads, Appointments, and Lead Activities.
    Preserves CrmContact, CrmOpportunity, CrmCase, CrmTlcStatus, Settings, and pos_mirror.
    Only deletes CrmLeadSuppression when clear_suppressions=True.
    """
    with transaction.atomic():
        deleted = {
            "appointments": CrmAppointment.objects.count(),
            "activities": CrmLeadActivity.objects.count(),
            "leads": CrmLead.objects.count(),
            "suppressions": CrmLeadSuppression.objects.count() if clear_suppressions else 0,
        }
        CrmAppointment.objects.all().delete()
        CrmLeadActivity.objects.all().delete()
        CrmLead.objects.all().delete()
        if clear_suppressions:
            CrmLeadSuppression.objects.all().delete()

        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id="clear_all_leads",
            action="CRM_LEADS_CLEARED_ALL",
            diff_json={
                "deleted": deleted,
                "clear_suppressions": bool(clear_suppressions),
            },
        )

    invalidate_crm_cache()
    return deleted


def _compute_crm_subnav_counts_uncached(today_start: datetime, tomorrow_start: datetime) -> dict:
    """Single-query scalar-subquery aggregation for CRM sub-navigation badges, wipe counts & active LEAD_SOURCE options."""
    opp_tbl = CrmOpportunity._meta.db_table
    lead_tbl = CrmLead._meta.db_table
    appt_tbl = CrmAppointment._meta.db_table
    act_tbl = CrmLeadActivity._meta.db_table
    supp_tbl = CrmLeadSuppression._meta.db_table
    contact_tbl = CrmContact._meta.db_table
    opt_tbl = CrmDropdownOption._meta.db_table

    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                (SELECT COUNT(*) FROM {opp_tbl} WHERE LOWER(stage) NOT IN ('closed won', 'closed lost')),
                (SELECT COUNT(*) FROM {lead_tbl} WHERE status NOT IN ('WON', 'LOST', 'DO_NOT_CALL')),
                (SELECT COUNT(*) FROM {lead_tbl} WHERE priority = 'HOT' AND status NOT IN ('WON', 'LOST', 'DO_NOT_CALL')),
                (SELECT COUNT(*) FROM {appt_tbl} WHERE scheduled_at >= %s AND scheduled_at < %s),
                (SELECT COUNT(*) FROM {contact_tbl}),
                (SELECT COUNT(*) FROM {lead_tbl}),
                (SELECT COUNT(*) FROM {appt_tbl}),
                (SELECT COUNT(*) FROM {act_tbl}),
                (SELECT COUNT(*) FROM {supp_tbl}),
                ARRAY(
                    SELECT label FROM {opt_tbl}
                    WHERE category = 'LEAD_SOURCE' AND is_active = TRUE
                    ORDER BY sort_order, label
                )
            """,
            [today_start, tomorrow_start],
        )
        row = cur.fetchone() or (0,) * 9 + ([],)

    lead_source_options = list(row[9] or []) or list(SEED_DROPDOWN_OPTIONS.get("LEAD_SOURCE", []))

    return {
        "open_opps": int(row[0] or 0),
        "open_leads": int(row[1] or 0),
        "hot_leads": int(row[2] or 0),
        "today_appts": int(row[3] or 0),
        "total_contacts": int(row[4] or 0),
        "wipe_leads": int(row[5] or 0),
        "wipe_appointments": int(row[6] or 0),
        "wipe_activities": int(row[7] or 0),
        "wipe_suppressions": int(row[8] or 0),
        "lead_source_options": lead_source_options,
    }


def get_crm_subnav_counts() -> dict[str, int]:
    """Return cached (CACHE_NS_CRM, 120s TTL) CRM sub-nav badge & admin wipe counts in <= 1 SQL query."""
    today_ny = eastern_today()
    today_start = datetime(today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ)
    tomorrow_start = today_start + timedelta(days=1)
    return cached_call(
        CACHE_NS_CRM,
        f"crm_subnav_counts:{today_ny.isoformat()}",
        lambda: _compute_crm_subnav_counts_uncached(today_start, tomorrow_start),
        timeout=120,
    )


def update_appointment_outcome(
    appt: CrmAppointment,
    *,
    actor,
    action: str,
    outcome_notes: str = "",
) -> CrmAppointment:
    """
    Update appointment lifecycle from Appointments Board:
    CONFIRM, SHOWED, NO_SHOW, WON (marks Showed + Lead WON + promotes to CrmContact), CANCELLED.
    """
    clean_action = (action or "").strip().upper()
    with transaction.atomic():
        locked_appt = (
            CrmAppointment.objects.select_for_update(of=("self", "lead"))
            .select_related("lead", "lead__assigned_to")
            .get(pk=appt.pk)
        )
        lead = locked_appt.lead
        bounced_no_show = False

        if outcome_notes.strip():
            sep = "\n" if locked_appt.sales_outcome_notes else ""
            locked_appt.sales_outcome_notes = f"{locked_appt.sales_outcome_notes}{sep}{outcome_notes.strip()}"

        if clean_action == "CONFIRMED":
            locked_appt.status = CrmAppointment.Status.CONFIRMED
        elif clean_action == "SHOWED":
            locked_appt.status = CrmAppointment.Status.SHOWED
            if lead.status != CrmLead.Status.WON:
                lead.status = CrmLead.Status.SHOWED
                lead.save(update_fields=["status", "updated_at"])
        elif clean_action == "NO_SHOW":
            locked_appt.status = CrmAppointment.Status.NO_SHOW
            if lead.status not in (CrmLead.Status.WON, CrmLead.Status.DO_NOT_CALL):
                lead.status = CrmLead.Status.ATTEMPTING
                lead.priority = CrmLead.Priority.HOT
                lead.next_follow_up_at = timezone.now() + timedelta(hours=2)
                lead_fields = ["status", "priority", "next_follow_up_at", "updated_at"]
                if lead.assigned_to_id and (not lead.assigned_to or not lead.assigned_to.is_active):
                    lead.assigned_to = None
                    lead_fields.append("assigned_to")
                lead.save(update_fields=lead_fields)
                bounced_no_show = True
        elif clean_action == "WON":
            locked_appt.status = CrmAppointment.Status.SHOWED
            lead.status = CrmLead.Status.WON
            lead.save(update_fields=["status", "updated_at"])
            promote_lead_to_crm_contact(lead, actor=actor)
        elif clean_action == "CANCELLED":
            locked_appt.status = CrmAppointment.Status.CANCELLED
        else:
            raise ValueError(f"Unsupported appointment action: {action}")

        locked_appt.save()
        if clean_action == "NO_SHOW" and bounced_no_show:
            act_note = (
                f"Appointment No-Show — bounced back to HOT queue for reschedule "
                f"(Appt #{locked_appt.pk}). {outcome_notes.strip()}"
            ).strip()
        else:
            act_note = f"Appointment #{locked_appt.pk} marked {clean_action}. {outcome_notes.strip()}".strip()
        CrmLeadActivity.objects.create(
            lead=lead,
            actor=actor,
            activity_type=CrmLeadActivity.ActivityType.STATUS_CHANGE,
            notes=act_note,
        )
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id=f"appt:{locked_appt.pk}",
            action=f"CRM_APPOINTMENT_{clean_action}",
            diff_json={
                "appointment_status": locked_appt.status,
                "lead_status": lead.status,
                "lead_priority": lead.priority,
                "lead_assigned_to_id": lead.assigned_to_id,
                "converted_contact_id": lead.converted_contact_id,
            },
        )

    invalidate_crm_cache()
    return locked_appt


# ============================================================================
# Dormant pos_mirror Win-Back Candidate Discovery
# ============================================================================


def seed_qml_winback_leads(
    *,
    days_inactive: int = 60,
    limit: int = 200,
    batch_size: int = SOCRATA_DEFAULT_BATCH_SIZE,
    assign_to=None,
    dry_run: bool = False,
    exclude_negative_balance: bool | None = None,
    max_debt_threshold: Decimal | None = None,
) -> dict:
    """
    Identify dormant former Bekman's drivers (no active status, no active lease card,
    no active medallion/preset assignment, inactive >= days_inactive, not DNC, not
    NotApprovedDriver [ACTIVE_BLOCK or REMOVED], not alert-flagged), verify active TLC
    license in small URL-safe batches (50–75) against NYC Open Data jb3k-j3gp, and seed CrmLead rows.
    """
    cfg = CrmSettings.get_solo()
    eff_exclude_debt = (
        cfg.winback_exclude_negative_balance
        if exclude_negative_balance is None
        else bool(exclude_negative_balance)
    )
    eff_max_debt = (
        Decimal(str(cfg.winback_max_debt_threshold or 0))
        if max_debt_threshold is None
        else Decimal(str(max_debt_threshold))
    )

    cutoff_date = eastern_today() - timedelta(days=max(1, int(days_inactive)))

    # 1. Gather authoritative active-driver sets & full pos_drivers roster from pos_mirror
    def _fetch_mirror_sets():
        active_lc_hack_keys: set[str] = set()
        for raw_h in (
            PosDriverLeaseCard.objects.filter(Q(status_id__in=[0, 1]) | Q(status_id__isnull=True))
            .exclude(hack_license__isnull=True)
            .exclude(hack_license="")
            .values_list("hack_license", flat=True)
        ):
            active_lc_hack_keys.update(_hack_match_keys(raw_h))

        active_med_driver_ids: set[int] = {
            int(did)
            for did in PosMedallion.objects.active()
            .exclude(current_driver_id__isnull=True)
            .exclude(current_driver_id=0)
            .values_list("current_driver_id", flat=True)
        }

        active_preset_driver_ids: set[int] = {
            int(did)
            for did in PosDriverPreset.objects.active_medallion_leases(as_of=eastern_today())
            .values_list("driver_id", flat=True)
            .distinct()
        }

        recent_receipt_hack_keys: set[str] = set()
        for raw_h in (
            PosReceiptSummary.objects.filter(receipt_date__gte=cutoff_date)
            .exclude(hack_license="")
            .values_list("hack_license", flat=True)
            .distinct()
        ):
            recent_receipt_hack_keys.update(_hack_match_keys(raw_h))

        all_driver_rows = list(
            PosDriver.objects.all()
            .order_by("-driver_id")
            .values_list(
                "driver_id",
                "first_name",
                "last_name",
                "nickname",
                "cell_phone",
                "home_phone",
                "email",
                "hack_license",
                "date_hire",
                "status_id",
                "balance",
                "alert",
                "pause",
            )
        )
        return (
            active_lc_hack_keys,
            active_med_driver_ids | active_preset_driver_ids,
            recent_receipt_hack_keys,
            all_driver_rows,
        )

    (
        active_hack_keys,
        active_driver_ids,
        recent_receipt_hack_keys,
        all_driver_rows,
    ) = _safe_mirror_fetch(_fetch_mirror_sets, (set(), set(), set(), []))

    # Expand active_hack_keys & active_phones from every active PosDriver row (status_id IN (0, 1)
    # or matched via active lease card / active medallion / active lease preset) BEFORE scanning
    active_phones: set[str] = set()
    for (
        drv_id,
        _fn,
        _ln,
        _nick,
        cell,
        home,
        _email,
        raw_hk,
        _date_hire,
        status_id,
        _balance,
        _alert,
        _pause,
    ) in all_driver_rows:
        row_hk_keys = _hack_match_keys(raw_hk)
        is_row_active = (
            status_id in (0, 1)
            or drv_id in active_driver_ids
            or bool(row_hk_keys & active_hack_keys)
        )
        if is_row_active:
            active_driver_ids.add(drv_id)
            active_hack_keys.update(row_hk_keys)
            for p_raw in (cell, home):
                p_norm = normalize_lead_phone(p_raw)
                if p_norm:
                    active_phones.add(p_norm)

    # Match apps/insurance/services.py::get_not_approved_driver_alert:
    # Exclude ALL NotApprovedDriver rows except REINSTATED (covers both ACTIVE_BLOCK and REMOVED).
    blocked_hack_keys: set[str] = set()
    for raw_h in (
        NotApprovedDriver.objects.exclude(
            disposition=NotApprovedDriver.Disposition.REINSTATED
        ).values_list("driver_hack", flat=True)
    ):
        blocked_hack_keys.update(_hack_match_keys(raw_h))

    suppressed_phones = set(CrmLeadSuppression.objects.values_list("phone", flat=True))
    existing_lead_phones = set(CrmLead.objects.values_list("phone", flat=True))

    candidates_by_hack: dict[str, dict] = {}
    seen_hack_canonical: set[str] = set()
    seen_phones: set[str] = set()
    skipped_counts = {
        "active_driver": 0,
        "invalid_hack": 0,
        "duplicate_hack": 0,
        "recent_activity": 0,
        "insurance_declined": 0,
        "alert_or_debt": 0,
        "invalid_phone": 0,
        "dnc_or_existing": 0,
        "duplicate_phone": 0,
    }

    for (
        drv_id,
        fn,
        ln,
        nick,
        cell,
        home,
        email,
        raw_hk,
        date_hire,
        status_id,
        balance,
        alert_flag,
        pause_flag,
    ) in all_driver_rows:
        row_hk_keys = _hack_match_keys(raw_hk)
        norm_phone = normalize_lead_phone(cell) or normalize_lead_phone(home)

        # 1. Active QML driver check ALWAYS runs first (status, lease card, medallion, preset, or shared phone)
        if (
            status_id in (0, 1)
            or drv_id in active_driver_ids
            or bool(row_hk_keys & active_hack_keys)
            or (norm_phone and norm_phone in active_phones)
        ):
            skipped_counts["active_driver"] += 1
            continue

        # 2. Strict 6-7 digit non-zero TLC hack check (blocks dirty Bekman's strings before Socrata)
        hk = sanitize_tlc_hack_digits(raw_hk)
        if not hk:
            skipped_counts["invalid_hack"] += 1
            continue

        canonical_hk = hk.lstrip("0")
        if canonical_hk in seen_hack_canonical:
            skipped_counts["duplicate_hack"] += 1
            continue

        # 3. Recent lease/receipt activity check
        if row_hk_keys & recent_receipt_hack_keys:
            skipped_counts["recent_activity"] += 1
            continue
        if date_hire is not None:
            hire_date = date_hire.date() if isinstance(date_hire, datetime) else date_hire
            if hire_date >= cutoff_date:
                skipped_counts["recent_activity"] += 1
                continue

        # 4. Insurance Not Approved check (ACTIVE_BLOCK + REMOVED)
        if row_hk_keys & blocked_hack_keys:
            skipped_counts["insurance_declined"] += 1
            continue

        # 5. Bekman's alert / negative balance policy
        if alert_flag:
            skipped_counts["alert_or_debt"] += 1
            continue
        if eff_exclude_debt and balance is not None and Decimal(str(balance)) < -abs(eff_max_debt):
            skipped_counts["alert_or_debt"] += 1
            continue

        # 6. Phone validation, DNC/existing lead suppression, and in-run duplicate phone split
        if not norm_phone:
            skipped_counts["invalid_phone"] += 1
            continue
        if norm_phone in suppressed_phones or norm_phone in existing_lead_phones:
            skipped_counts["dnc_or_existing"] += 1
            continue
        if norm_phone in seen_phones:
            skipped_counts["duplicate_phone"] += 1
            continue

        full_name = " ".join(p for p in ((fn or "").strip(), (ln or "").strip()) if p).strip() or (nick or "").strip()
        seen_hack_canonical.add(canonical_hk)
        seen_phones.add(norm_phone)
        candidates_by_hack[hk] = {
            "driver_id": drv_id,
            "full_name": full_name,
            "phone": norm_phone,
            "email": (email or "").strip()[:150],
            "hack_license": hk,
        }

    candidate_hacks = list(candidates_by_hack.keys())
    eff_batch_size = max(1, min(int(batch_size or SOCRATA_DEFAULT_BATCH_SIZE), SOCRATA_MAX_BATCH_SIZE))
    eff_limit = max(1, int(limit or 200))

    verified_candidates: list[tuple[dict, dict]] = []
    tlc_inactive_count = 0
    api_errors: list[str] = []
    now = timezone.now()

    for start in range(0, len(candidate_hacks), eff_batch_size):
        if len(verified_candidates) >= eff_limit:
            break
        chunk = candidate_hacks[start : start + eff_batch_size]
        found_map, api_err = query_socrata_tlc_batch(chunk, timeout=10, batch_size=eff_batch_size)
        if api_err:
            api_errors.append(api_err)
            break
        for hk in chunk:
            rec = found_map.get(hk)
            if rec and rec["active"]:
                verified_candidates.append((candidates_by_hack[hk], rec))
                if len(verified_candidates) >= eff_limit:
                    break
            else:
                tlc_inactive_count += 1

    created_count = 0
    if not dry_run:
        for cand, rec in verified_candidates:
            res = ingest_lead(
                phone=cand["phone"],
                full_name=cand["full_name"] or rec.get("tlc_name") or "",
                email=cand["email"],
                hack_license=cand["hack_license"],
                source=CrmLead.Source.WINBACK_POS,
                priority=CrmLead.Priority.STANDARD,
                assigned_to=assign_to,
                tlc_status_verified=True,
                tlc_expiration_date=rec["expiration_date_obj"],
                tlc_verified_at=now,
                tlc_license_type=rec.get("license_type") or "MEDALLION DRIVER",
                skip_active_drivers=True,
                notes=f"Seeded from Bekman's dormant driver #{cand['driver_id']}.",
            )
            if res.get("created"):
                created_count += 1
                _persist_tlc_result(cand["hack_license"], rec, now=now)

    return {
        "dry_run": dry_run,
        "dormant_scanned": len(all_driver_rows),
        "candidates_eligible_for_tlc": len(candidate_hacks),
        "candidates_checked_tlc": min(len(candidate_hacks), len(verified_candidates) + tlc_inactive_count),
        "tlc_verified_eligible": len(verified_candidates),
        "tlc_inactive_skipped": tlc_inactive_count,
        "created": created_count if not dry_run else 0,
        "would_create": len(verified_candidates) if dry_run else created_count,
        "skipped": skipped_counts,
        "errors": api_errors,
    }


# ============================================================================
# Conversion Funnel KPIs (2 Lightweight Aggregate SQL Queries)
# ============================================================================


def compute_lead_funnel_metrics() -> dict:
    """
    Compute Dials -> Contacts -> Booked -> Showed -> Won funnel overall,
    by Setter, and by Source in 1 single grouped SQL query.
    """
    contacted_statuses = [
        CrmLead.Status.CONTACTED,
        CrmLead.Status.QUALIFIED,
        CrmLead.Status.APPOINTMENT_BOOKED,
        CrmLead.Status.SHOWED,
        CrmLead.Status.WON,
    ]
    booked_statuses = [
        CrmLead.Status.APPOINTMENT_BOOKED,
        CrmLead.Status.SHOWED,
        CrmLead.Status.WON,
    ]
    showed_statuses = [
        CrmLead.Status.SHOWED,
        CrmLead.Status.WON,
    ]

    grouped = list(
        CrmLead.objects.values("assigned_to__username", "source", "campaign_tag").annotate(
            total=Count("id"),
            dialed=Count("id", filter=Q(attempt_count__gt=0)),
            contacted=Count("id", filter=Q(status__in=contacted_statuses)),
            booked=Count("id", filter=Q(status__in=booked_statuses)),
            showed=Count("id", filter=Q(status__in=showed_statuses)),
            won=Count("id", filter=Q(status=CrmLead.Status.WON)),
            dnc=Count("id", filter=Q(status=CrmLead.Status.DO_NOT_CALL)),
        )
    )

    metric_keys = ("total", "dialed", "contacted", "booked", "showed", "won", "dnc")
    overall = {k: 0 for k in metric_keys}
    setter_buckets: dict[str, dict] = {}
    source_buckets: dict[str, dict] = {}
    campaign_buckets: dict[str, dict] = {}
    source_labels = dict(CrmLead.Source.choices)

    for row in grouped:
        setter_lbl = row["assigned_to__username"] or "Unassigned"
        src_key = row["source"]
        camp_key = (row["campaign_tag"] or "").strip()
        sb = setter_buckets.setdefault(
            setter_lbl, {"setter_label": setter_lbl, **{k: 0 for k in metric_keys}}
        )
        src_b = source_buckets.setdefault(
            src_key,
            {
                "source": src_key,
                "source_label": source_labels.get(src_key, src_key),
                **{k: 0 for k in metric_keys},
            },
        )
        camp_b = None
        if camp_key:
            camp_b = campaign_buckets.setdefault(
                camp_key,
                {"campaign_tag": camp_key, **{k: 0 for k in metric_keys}},
            )
        for k in metric_keys:
            val = int(row[k] or 0)
            overall[k] += val
            sb[k] += val
            src_b[k] += val
            if camp_b is not None:
                camp_b[k] += val

    by_setter = sorted(
        setter_buckets.values(),
        key=lambda r: (-r["booked"], -r["dialed"], r["setter_label"]),
    )
    by_source = sorted(
        source_buckets.values(),
        key=lambda r: (-r["total"], r["source_label"]),
    )
    by_campaign = sorted(
        campaign_buckets.values(),
        key=lambda r: (-r["total"], r["campaign_tag"]),
    )[:12]

    return {
        "overall": overall,
        "by_setter": by_setter,
        "by_source": by_source,
        "by_campaign": by_campaign,
    }


# ============================================================================
# Streaming Admin CSV Import (max 5 MB / 5,000 rows)
# ============================================================================

_CSV_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "full_name": ("full_name", "name", "driver_name", "driver", "contact_name"),
    "first_name": ("first_name", "first", "fname"),
    "last_name": ("last_name", "last", "lname"),
    "phone": ("phone", "cell", "cell_phone", "mobile", "phone_number", "telephone", "tel"),
    "hack_license": ("hack", "hack_license", "tlc", "tlc_license", "tlc_number", "license_number", "prof_lic", "hack_no"),
    "email": ("email", "email_address", "driver_email"),
    "notes": ("notes", "note", "comments", "comment"),
    "referred_by_driver_id": ("referred_by", "referred_by_driver_id", "referrer"),
    "preferred_lease_type": ("preferred_lease_type", "lease_type", "lease"),
}


def _normalize_csv_header(raw: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_")


def _extract_csv_field(norm_row: dict[str, str], field: str) -> str:
    for alias in _CSV_HEADER_ALIASES.get(field, ()):
        val = norm_row.get(alias)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def import_leads_csv(
    uploaded_file,
    *,
    source: str = CrmLead.Source.CSV_IMPORT,
    campaign_tag: str = "",
    assign_to=None,
    actor=None,
) -> dict:
    """
    Streaming Admin CSV importer (max 5 MB, max 5,000 rows) for external lists
    (Mustafa's lists, taxi school sheets, partner rosters).
    Preloads active QML drivers, NotApprovedDriver, CrmLeadSuppression, and existing
    CrmLead phones once so even 5,000 rows run safely on a 2 GB Droplet.
    """
    file_size = getattr(uploaded_file, "size", None)
    if file_size is not None and file_size > CSV_MAX_FILE_BYTES:
        raise ValueError("CSV file exceeds the 5 MB upload limit.")

    clean_source = normalize_lead_source(source, default=CrmLead.Source.CSV_IMPORT)
    clean_campaign = (campaign_tag or "").strip()[:80]

    # Preload exclusion sets once (4 lightweight queries total)
    active_hack_keys, active_phones, _active_ids = _load_active_qml_driver_sets()
    blocked_hack_keys = _load_not_approved_hack_keys()
    suppressed_phones = set(CrmLeadSuppression.objects.values_list("phone", flat=True))
    existing_phones = set(CrmLead.objects.values_list("phone", flat=True))

    raw_stream = getattr(uploaded_file, "file", uploaded_file)
    if hasattr(raw_stream, "seek"):
        raw_stream.seek(0)

    if isinstance(raw_stream, io.StringIO):
        text_stream = raw_stream
        owns_wrapper = False
    else:
        text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8-sig", errors="replace", newline="")
        owns_wrapper = True

    summary = {
        "total_rows": 0,
        "created": 0,
        "skipped_active_driver": 0,
        "skipped_not_approved": 0,
        "skipped_dnc": 0,
        "skipped_duplicate_phone": 0,
        "skipped_invalid_phone": 0,
        "truncated_at_limit": False,
        "source": clean_source,
        "campaign_tag": clean_campaign,
    }

    seen_csv_phones: set[str] = set()
    try:
        reader = csv.DictReader(text_stream)
        if not reader.fieldnames:
            raise ValueError("CSV file has no header row.")

        for idx, raw_row in enumerate(reader):
            if idx >= CSV_MAX_ROWS:
                summary["truncated_at_limit"] = True
                break
            if not raw_row or not any(str(v or "").strip() for v in raw_row.values()):
                continue

            summary["total_rows"] += 1
            norm_row = {
                _normalize_csv_header(k): str(v or "").strip()
                for k, v in raw_row.items()
                if k is not None
            }

            raw_phone = _extract_csv_field(norm_row, "phone")
            norm_phone = normalize_lead_phone(raw_phone)
            if not norm_phone:
                summary["skipped_invalid_phone"] += 1
                continue

            raw_hack = _extract_csv_field(norm_row, "hack_license")
            row_hk_keys = _hack_match_keys(raw_hack)

            # 1. Global DNC check
            if norm_phone in suppressed_phones:
                summary["skipped_dnc"] += 1
                continue

            # 2. Active QML driver check (hack or phone)
            if (row_hk_keys & active_hack_keys) or (norm_phone in active_phones):
                summary["skipped_active_driver"] += 1
                continue

            # 3. Insurance Not Approved check (ACTIVE_BLOCK + REMOVED)
            if row_hk_keys & blocked_hack_keys:
                summary["skipped_not_approved"] += 1
                continue

            # 4. Existing DB lead or duplicate phone within CSV
            if norm_phone in existing_phones or norm_phone in seen_csv_phones:
                summary["skipped_duplicate_phone"] += 1
                continue

            full_name = _extract_csv_field(norm_row, "full_name")
            if not full_name:
                fn = _extract_csv_field(norm_row, "first_name")
                ln = _extract_csv_field(norm_row, "last_name")
                full_name = " ".join(p for p in (fn, ln) if p).strip()

            raw_lease = _extract_csv_field(norm_row, "preferred_lease_type").upper()
            lease_map = {
                "DOV": CrmLead.PreferredLeaseType.SHIFT,
                "SHIFT": CrmLead.PreferredLeaseType.SHIFT,
                "WEEKLY": CrmLead.PreferredLeaseType.WEEKLY,
                "LTO": CrmLead.PreferredLeaseType.LTO,
                "LEASE TO OWN": CrmLead.PreferredLeaseType.LTO,
                "LEASE-TO-OWN": CrmLead.PreferredLeaseType.LTO,
                "WAV": CrmLead.PreferredLeaseType.WAV,
            }
            lease_type = lease_map.get(raw_lease, CrmLead.PreferredLeaseType.UNDECIDED)

            res = ingest_lead(
                phone=norm_phone,
                full_name=full_name,
                email=_extract_csv_field(norm_row, "email"),
                hack_license=raw_hack,
                source=clean_source,
                campaign_tag=clean_campaign,
                priority=CrmLead.Priority.STANDARD,
                preferred_lease_type=lease_type,
                notes=_extract_csv_field(norm_row, "notes"),
                referred_by_driver_id=_extract_csv_field(norm_row, "referred_by_driver_id"),
                assigned_to=assign_to,
                skip_active_drivers=False,
                skip_not_approved=False,
                actor=actor,
            )
            if res.get("created"):
                summary["created"] += 1
                seen_csv_phones.add(norm_phone)
                existing_phones.add(norm_phone)
            elif res.get("outcome") == "suppressed_dnc":
                summary["skipped_dnc"] += 1
            else:
                summary["skipped_duplicate_phone"] += 1
    finally:
        if owns_wrapper:
            try:
                text_stream.detach()
            except Exception:  # noqa: BLE001
                pass

    return summary


def get_ordered_setter_queue_queryset(
    user,
    *,
    is_crm_manager: bool = False,
    setter_id: int | None = None,
    queue_filter: str = "due",
):
    """
    Return the prioritized Setter Power Queue queryset:
      1. HOT inbound first
      2. Due callbacks (next_follow_up_at <= now)
      3. NEW win-backs / standard leads
      4. Remaining open leads (excluding WON, LOST, DO_NOT_CALL, APPOINTMENT_BOOKED, SHOWED)
    Supports queue_filter in ('due', 'hot', 'callbacks', 'all').
    Strictly scoped to `assigned_to=user` for non-CRM-manager Setter accounts.
    """
    now = timezone.now()
    qs = CrmLead.objects.select_related("assigned_to", "source_after_hours_call").exclude(
        status__in=[
            CrmLead.Status.WON,
            CrmLead.Status.LOST,
            CrmLead.Status.DO_NOT_CALL,
            CrmLead.Status.APPOINTMENT_BOOKED,
            CrmLead.Status.SHOWED,
        ]
    )
    if not is_crm_manager:
        qs = qs.filter(assigned_to=user)
    elif setter_id:
        qs = qs.filter(assigned_to_id=setter_id)

    clean_filter = (queue_filter or "due").strip().lower()
    if clean_filter == "due":
        qs = qs.filter(
            Q(priority=CrmLead.Priority.HOT)
            | Q(status=CrmLead.Status.NEW)
            | Q(next_follow_up_at__isnull=True)
            | Q(next_follow_up_at__lte=now)
        )
    elif clean_filter == "hot":
        qs = qs.filter(priority=CrmLead.Priority.HOT)
    elif clean_filter == "callbacks":
        qs = qs.filter(
            Q(next_follow_up_at__isnull=False) | Q(status=CrmLead.Status.CONTACTED)
        )

    return qs.annotate(
        queue_rank=Case(
            When(priority=CrmLead.Priority.HOT, then=Value(1)),
            When(next_follow_up_at__isnull=False, next_follow_up_at__lte=now, then=Value(2)),
            When(status=CrmLead.Status.NEW, then=Value(3)),
            default=Value(4),
            output_field=IntegerField(),
        )
    ).order_by("queue_rank", "next_follow_up_at", "-created_at", "id")
