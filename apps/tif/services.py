"""Business logic for TIF Payments: WAV detection, Hack-Up integration, Curb trip sync, ACH posting, and Forecast."""

import csv
import html
import io
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today, format_est_datetime
from apps.driver_requests.models import CurbApiSettings
from apps.notifications.services import send_configured_email
from apps.pos_mirror.models import PosMedallion
from apps.tif.curb_trips import fetch_cab_trips_range
from apps.tif.models import (
    TifDailyTripCount,
    TifEnrollment,
    TifPayment,
    TifQuarterRecord,
    TifSettings,
)

logger = logging.getLogger(__name__)

TWO_PLACES = Decimal("0.01")
HACK_UP_PAYMENT_THRESHOLD = Decimal("10000.00")


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection on CSV exports."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


# ============================================================================
# Calendar Quarter Helpers
# ============================================================================

def date_to_quarter(d: date) -> tuple[int, int]:
    return d.year, ((d.month - 1) // 3) + 1


def quarter_date_bounds(year: int, quarter: int) -> tuple[date, date]:
    """Return inclusive (start_date, end_date) for a calendar quarter (1..4)."""
    if quarter == 1:
        return date(year, 1, 1), date(year, 3, 31)
    if quarter == 2:
        return date(year, 4, 1), date(year, 6, 30)
    if quarter == 3:
        return date(year, 7, 1), date(year, 9, 30)
    if quarter == 4:
        return date(year, 10, 1), date(year, 12, 31)
    raise ValueError(f"Invalid quarter: {quarter}")


def add_quarters(year: int, quarter: int, offset: int) -> tuple[int, int]:
    total = (year * 4 + (quarter - 1)) + offset
    return total // 4, (total % 4) + 1


def parse_quarter_code(code: str) -> tuple[int, int]:
    """Parse '2026Q4' or 'Q4 2026' into (year, quarter)."""
    cleaned = (code or "").strip().upper()
    m1 = re.match(r"^(\d{4})[- ]?Q([1-4])$", cleaned)
    if m1:
        return int(m1.group(1)), int(m1.group(2))
    m2 = re.match(r"^Q([1-4])[- ]?(\d{4})$", cleaned)
    if m2:
        return int(m2.group(2)), int(m2.group(1))
    raise ValueError(f"Invalid quarter code '{code}'. Expected format like 2026Q4.")


# ============================================================================
# WAV Detection, Enrollment Quarter Generation & Hack-Up Auto-Integration
# ============================================================================

def is_wav_model(model_text: str, settings_obj: TifSettings | None = None) -> bool:
    """Case-insensitive substring check against TifSettings.get_wav_keywords()."""
    text = (model_text or "").strip().lower()
    if not text:
        return False
    cfg = settings_obj if settings_obj is not None else TifSettings.get_solo()
    return any(kw.lower() in text for kw in cfg.get_wav_keywords())


def generate_enrollment_quarters(enrollment: TifEnrollment) -> list[TifQuarterRecord]:
    """Idempotently generate up to max_quarters (16) quarterly slots starting at initial_hack_up_date."""
    start_date = enrollment.initial_hack_up_date or eastern_today()
    start_year, start_qtr = date_to_quarter(start_date)
    total_slots = max(1, int(enrollment.max_quarters or 16))

    existing_keys = set(
        enrollment.quarters.values_list("year", "quarter")
    )
    to_create: list[TifQuarterRecord] = []
    default_status = (
        TifQuarterRecord.Status.NOT_EXPECTED
        if enrollment.status in (TifEnrollment.Status.OWNER_DIRECT, TifEnrollment.Status.REMOVED)
        else TifQuarterRecord.Status.UPCOMING
    )
    for idx in range(total_slots):
        yr, q = add_quarters(start_year, start_qtr, idx)
        if (yr, q) in existing_keys:
            continue
        to_create.append(
            TifQuarterRecord(
                enrollment=enrollment,
                quarter_number=idx + 1,
                year=yr,
                quarter=q,
                status=default_status,
            )
        )
    if to_create:
        TifQuarterRecord.objects.bulk_create(to_create)
    return list(enrollment.quarters.order_by("year", "quarter"))


def send_tif_application_email(
    enrollment: TifEnrollment,
    *,
    settings_obj: TifSettings | None = None,
    actor=None,
    force: bool = False,
) -> dict:
    """
    Send automated TLC TIF application alert email via Fleet 2.0's configured email service.
    Safely catches SMTP/API errors so an email outage NEVER fails saving a Hack-Up.
    """
    cfg = settings_obj if settings_obj is not None else TifSettings.get_solo()
    if not force and not cfg.app_email_enabled:
        return {"sent": False, "error": "TIF application emails are disabled in TIF Settings."}

    recipients = cfg.get_recipient_list()
    if not recipients:
        return {"sent": False, "error": "No TIF application notification recipients configured."}

    base_url = getattr(settings, "PUBLIC_BASE_URL", "https://ops.qmlfleet2.com").rstrip("/")
    tif_url = f"{base_url}/ops/tif/"
    now = timezone.now()
    now_est = format_est_datetime(now)
    hack_date_str = (
        enrollment.initial_hack_up_date.strftime("%m/%d/%Y")
        if enrollment.initial_hack_up_date
        else "TBD"
    )
    expected_grant = f"${enrollment.expected_hack_up_amount:,.2f}"

    subject = f"[Fleet 2.0] Action Needed: Send TLC TIF Application for Medallion {enrollment.medallion_no}"
    text_body = "\n".join(
        [
            f"A Wheelchair Accessible Vehicle (WAV) completed Hack-Up and needs a TLC TIF application filed ({now_est}):",
            "",
            f"  Medallion:           {enrollment.medallion_no}",
            f"  Vehicle Model:       {enrollment.vehicle_model or 'WAV'}",
            f"  VIN:                 {enrollment.vin or 'Not recorded'}",
            f"  Hack-Up Completed:   {hack_date_str}",
            f"  Expected TIF Grant:  {expected_grant}",
            "",
            f"Open TIF Payments Tracker: {tif_url}",
        ]
    )
    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;max-width:640px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 8px;font-size:18px;color:#0f172a;'>Fleet 2.0 &middot; TLC TIF Application Needed</h2>"
        f"<p style='margin:0 0 14px;font-size:13px;color:#475569;'>A WAV completed Hack-Up and is ready for TLC TIF enrollment ({html.escape(now_est)}).</p>"
        "<table style='width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e2e8f0;'>"
        f"<tr><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;background:#f8fafc;'>Medallion</td><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-family:monospace;font-weight:700;'>{html.escape(enrollment.medallion_no)}</td></tr>"
        f"<tr><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;background:#f8fafc;'>Vehicle Model</td><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>{html.escape(enrollment.vehicle_model or 'WAV')}</td></tr>"
        f"<tr><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;background:#f8fafc;'>VIN</td><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-family:monospace;'>{html.escape(enrollment.vin or 'Not recorded')}</td></tr>"
        f"<tr><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;background:#f8fafc;'>Hack-Up Completed</td><td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>{html.escape(hack_date_str)}</td></tr>"
        f"<tr><td style='padding:8px 10px;font-weight:600;background:#f8fafc;'>Expected Grant</td><td style='padding:8px 10px;font-weight:700;color:#065f46;'>{html.escape(expected_grant)}</td></tr>"
        "</table>"
        f"<p style='margin:18px 0 0;font-size:13px;'><a href='{html.escape(tif_url)}' style='display:inline-block;padding:8px 14px;background:#0f172a;color:#ffffff;text-decoration:none;border-radius:6px;font-weight:600;'>Open TIF Payments &rarr;</a></p>"
        "</body></html>"
    )

    try:
        send_configured_email(
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            recipients=recipients,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed sending TIF application email for medallion %s: %s",
            enrollment.medallion_no,
            exc,
        )
        return {"sent": False, "error": str(exc)[:300]}

    enrollment.application_email_sent_at = now
    enrollment.save(update_fields=["application_email_sent_at", "updated_at"])
    AuditLog.objects.create(
        actor=actor,
        module="tif",
        record_id=str(enrollment.pk),
        action="TIF_APPLICATION_EMAIL_SENT",
        diff_json={
            "medallion_no": enrollment.medallion_no,
            "recipients": recipients,
        },
    )
    return {"sent": True, "error": ""}


def close_prior_enrollments_for_rehack(
    medallion_no: str,
    removed_date: date,
    *,
    exclude_pk: int | None = None,
    actor=None,
) -> int:
    """
    Close any prior active/eligible TifEnrollment for `medallion_no` when a new WAV re-hack starts,
    setting status=REMOVED, removed_date, and marking future unpaid quarters NOT_EXPECTED.
    """
    med_clean = (medallion_no or "").strip().upper()
    if not med_clean:
        return 0

    qs = TifEnrollment.objects.filter(
        medallion_no=med_clean,
        status__in=[
            TifEnrollment.Status.PENDING_APP,
            TifEnrollment.Status.APP_SENT,
            TifEnrollment.Status.ACTIVE,
        ],
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)

    closed_count = 0
    for prior in qs:
        prior.status = TifEnrollment.Status.REMOVED
        prior.removed_date = removed_date
        if actor is not None:
            prior.updated_by = actor
        prior.save(update_fields=["status", "removed_date", "updated_by", "updated_at"])

        # Mark unpaid future / upcoming quarters NOT_EXPECTED
        rem_year, rem_q = date_to_quarter(removed_date)
        for qrec in prior.quarters.exclude(status=TifQuarterRecord.Status.PAID):
            if (qrec.year, qrec.quarter) > (rem_year, rem_q) or qrec.status == TifQuarterRecord.Status.UPCOMING:
                qrec.status = TifQuarterRecord.Status.NOT_EXPECTED
                qrec.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=actor,
            module="tif",
            record_id=str(prior.pk),
            action="TIF_ENROLLMENT_CLOSED_REHACK",
            diff_json={
                "medallion_no": prior.medallion_no,
                "removed_date": removed_date.isoformat(),
            },
        )
        closed_count += 1
    return closed_count


def handle_hack_up_completed(hack_up, actor=None) -> TifEnrollment | None:
    """
    Auto-create a TifEnrollment (+ 16 quarterly slots) and send the automated TLC TIF application
    email when a WAV HackUpVehicle completes Hack-Up. Fully idempotent per HackUpVehicle.
    """
    if hack_up is None or not getattr(hack_up, "pk", None):
        return None
    if not getattr(hack_up, "hack_up", False):
        return None

    medallion_no = (getattr(hack_up, "medallion_no", "") or "").strip().upper()
    if not medallion_no:
        return None

    cfg = TifSettings.get_solo()
    if not cfg.auto_create_on_hack_up:
        return None

    model_str = (getattr(hack_up, "vehicle_model", "") or "").strip()
    if not is_wav_model(model_str, settings_obj=cfg):
        return None

    # Idempotency guard: never duplicate or re-email for the same HackUpVehicle
    existing = TifEnrollment.objects.filter(hack_up=hack_up).first()
    if existing is not None:
        return existing

    hack_up_date = getattr(hack_up, "hack_up_date", None) or eastern_today()
    vehicle_summary = (
        f"{hack_up.vehicle_year} {model_str}".strip()
        if getattr(hack_up, "vehicle_year", None)
        else model_str
    )

    with transaction.atomic():
        close_prior_enrollments_for_rehack(
            medallion_no,
            hack_up_date,
            actor=actor,
        )
        enrollment = TifEnrollment.objects.create(
            medallion_no=medallion_no,
            vin=(getattr(hack_up, "vin", "") or "").strip().upper(),
            vehicle_model=vehicle_summary[:100],
            hack_up=hack_up,
            status=TifEnrollment.Status.PENDING_APP,
            initial_hack_up_date=hack_up_date,
            expected_hack_up_amount=cfg.default_hack_up_amount,
            expected_quarterly_rate=cfg.default_quarterly_rate,
            max_quarters=16,
            former_medallion=(getattr(hack_up, "old_med", "") or "").strip().upper()[:20],
            created_by=actor,
            updated_by=actor,
        )
        generate_enrollment_quarters(enrollment)
        AuditLog.objects.create(
            actor=actor,
            module="tif",
            record_id=str(enrollment.pk),
            action="TIF_ENROLLMENT_AUTO_CREATED",
            diff_json={
                "medallion_no": enrollment.medallion_no,
                "hack_up_id": hack_up.pk,
                "vehicle_model": enrollment.vehicle_model,
                "initial_hack_up_date": hack_up_date.isoformat(),
            },
        )

    # Send application alert email outside atomic block; never fails Hack-Up save
    if cfg.app_email_enabled and cfg.get_recipient_list():
        send_tif_application_email(enrollment, settings_obj=cfg, actor=actor)

    return enrollment


# ============================================================================
# Curb Trip Sync & Quarter Status Rollup
# ============================================================================

def _chunk_date_range(date_from: date, date_to_inclusive: date, max_days: int = 31) -> list[tuple[date, date]]:
    """Split an inclusive [date_from, date_to_inclusive] range into half-open [start, end_excl) windows <= max_days."""
    chunks: list[tuple[date, date]] = []
    cursor = date_from
    end_excl_total = date_to_inclusive + timedelta(days=1)
    while cursor < end_excl_total:
        win_end = min(cursor + timedelta(days=max_days), end_excl_total)
        chunks.append((cursor, win_end))
        cursor = win_end
    return chunks


def sync_tif_trips(
    date_from: date,
    date_to: date,
    *,
    medallions: list[str] | None = None,
    max_workers: int = 4,
) -> dict:
    """
    Sync daily Curb trip counts (GET_TRIPS_LOG11) across inclusive [date_from, date_to]
    for eligible TIF medallions (or specified medallions) and roll up quarterly totals.
    """
    curb_cfg = CurbApiSettings.get_solo()
    if not curb_cfg.is_configured:
        return {
            "skipped": True,
            "reason": "Curb API credentials are not configured.",
            "medallions_checked": 0,
            "days_upserted": 0,
            "errors": [],
        }

    if medallions is not None:
        targets = sorted({(m or "").strip().upper() for m in medallions if (m or "").strip()})
    else:
        targets = sorted(
            set(
                TifEnrollment.objects.filter(
                    status__in=[
                        TifEnrollment.Status.PENDING_APP,
                        TifEnrollment.Status.APP_SENT,
                        TifEnrollment.Status.ACTIVE,
                    ]
                ).values_list("medallion_no", flat=True)
            )
        )

    if not targets:
        return {
            "skipped": False,
            "reason": "",
            "medallions_checked": 0,
            "days_upserted": 0,
            "errors": [],
        }

    chunks = _chunk_date_range(date_from, date_to, max_days=31)

    def _fetch_one_medallion(med: str, *, in_worker_thread: bool = False) -> tuple[str, bool, dict[date, int], str]:
        if in_worker_thread:
            close_old_connections()
        combined: dict[date, int] = {}
        for win_start, win_end_excl in chunks:
            res = fetch_cab_trips_range(
                med,
                win_start,
                win_end_excl,
                settings_obj=curb_cfg,
            )
            if not res["ok"]:
                return med, False, {}, res["error"]
            for day, cnt in res["daily_counts"].items():
                combined[day] = combined.get(day, 0) + cnt
        return med, True, combined, ""

    results: list[tuple[str, bool, dict[date, int], str]] = []
    worker_count = 1 if len(targets) <= 1 else max(1, int(max_workers or 1))
    if worker_count == 1:
        for med in targets:
            results.append(_fetch_one_medallion(med, in_worker_thread=False))
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(_fetch_one_medallion, med, in_worker_thread=True) for med in targets]
            for fut in as_completed(futures):
                results.append(fut.result())

    days_upserted = 0
    errors: list[str] = []
    all_days_in_range: list[date] = []
    cur_d = date_from
    while cur_d <= date_to:
        all_days_in_range.append(cur_d)
        cur_d += timedelta(days=1)

    for med, ok, daily_map, err in results:
        if not ok:
            errors.append(f"{med}: {err}")
            continue
        with transaction.atomic():
            for day in all_days_in_range:
                TifDailyTripCount.objects.update_or_create(
                    medallion_no=med,
                    trip_date=day,
                    defaults={"trip_count": int(daily_map.get(day, 0))},
                )
                days_upserted += 1

    rollup = rollup_quarter_trips_and_statuses()
    return {
        "skipped": False,
        "reason": "",
        "medallions_checked": len(targets),
        "days_upserted": days_upserted,
        "errors": errors,
        "rollup": rollup,
    }


def rollup_quarter_trips_and_statuses(today: date | None = None) -> dict:
    """
    Aggregate TifDailyTripCount into TifQuarterRecord.curb_trip_count, evaluate closed
    unpaid quarters against trip_threshold & missing_payment_grace_days, and mark completed
    16-quarter enrollments as EXPIRED.
    """
    today_ny = today or eastern_today()
    cfg = TifSettings.get_solo()
    threshold = int(cfg.trip_threshold or 750)
    grace_days = int(cfg.missing_payment_grace_days or 75)

    # Pre-aggregate TifDailyTripCount by (medallion_no, year, quarter)
    daily_totals: dict[tuple[str, int, int], int] = {}
    for med, t_date, cnt in TifDailyTripCount.objects.values_list("medallion_no", "trip_date", "trip_count"):
        yr, q = date_to_quarter(t_date)
        key = (med.upper(), yr, q)
        daily_totals[key] = daily_totals.get(key, 0) + int(cnt or 0)

    quarters_updated = 0
    marked_short = 0
    marked_missing = 0
    marked_pending = 0
    expired_enrollments = 0

    quarters = list(
        TifQuarterRecord.objects.select_related("enrollment").all()
    )
    for qrec in quarters:
        enr = qrec.enrollment
        key = (enr.medallion_no.upper(), qrec.year, qrec.quarter)
        changed_fields: list[str] = []

        if key in daily_totals:
            new_count = daily_totals[key]
            if qrec.curb_trip_count != new_count:
                qrec.curb_trip_count = new_count
                changed_fields.append("curb_trip_count")

        # Only auto-transition statuses for eligible enrollments on closed quarters
        _, q_end = quarter_date_bounds(qrec.year, qrec.quarter)
        if (
            enr.is_eligible_for_ops
            and q_end < today_ny
            and qrec.status
            in (
                TifQuarterRecord.Status.UPCOMING,
                TifQuarterRecord.Status.PENDING_PAYOUT,
            )
        ):
            trips = qrec.effective_trips
            if trips < threshold:
                if qrec.status != TifQuarterRecord.Status.SHORT_TRIPS:
                    qrec.status = TifQuarterRecord.Status.SHORT_TRIPS
                    changed_fields.append("status")
                    marked_short += 1
            else:
                days_since_close = (today_ny - q_end).days
                target_status = (
                    TifQuarterRecord.Status.MISSING_PAYMENT
                    if days_since_close >= grace_days
                    else TifQuarterRecord.Status.PENDING_PAYOUT
                )
                if qrec.status != target_status:
                    qrec.status = target_status
                    changed_fields.append("status")
                    if target_status == TifQuarterRecord.Status.MISSING_PAYMENT:
                        marked_missing += 1
                    else:
                        marked_pending += 1

        if changed_fields:
            changed_fields.append("updated_at")
            qrec.save(update_fields=changed_fields)
            quarters_updated += 1

    # Check if eligible enrollments have completed all 16 quarters & passed expiration_date
    resolved_statuses = {
        TifQuarterRecord.Status.PAID,
        TifQuarterRecord.Status.SHORT_TRIPS,
        TifQuarterRecord.Status.NOT_EXPECTED,
    }
    for enr in TifEnrollment.objects.filter(
        status__in=[
            TifEnrollment.Status.PENDING_APP,
            TifEnrollment.Status.APP_SENT,
            TifEnrollment.Status.ACTIVE,
        ],
        expiration_date__isnull=False,
        expiration_date__lt=today_ny,
    ).prefetch_related("quarters"):
        q_list = list(enr.quarters.all())
        if len(q_list) < enr.max_quarters:
            continue
        last_q = max(q_list, key=lambda q: (q.year, q.quarter))
        _, last_q_end = quarter_date_bounds(last_q.year, last_q.quarter)
        if last_q_end < today_ny and all(q.status in resolved_statuses for q in q_list):
            enr.status = TifEnrollment.Status.EXPIRED
            enr.save(update_fields=["status", "updated_at"])
            expired_enrollments += 1

    return {
        "quarters_updated": quarters_updated,
        "marked_short": marked_short,
        "marked_missing": marked_missing,
        "marked_pending": marked_pending,
        "expired_enrollments": expired_enrollments,
    }


# ============================================================================
# Bank ACH Batch Payment Parsing & Reconciliation
# ============================================================================

def _parse_payment_date(raw: str) -> date | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _parse_currency(raw: str) -> Decimal | None:
    cleaned = (raw or "").strip().replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None
    return val if val > Decimal("0.00") else None


def _find_best_enrollment(medallion_no: str) -> TifEnrollment | None:
    med = (medallion_no or "").strip().upper()
    if not med:
        return None
    candidates = list(TifEnrollment.objects.filter(medallion_no=med).order_by("-initial_hack_up_date", "-id"))
    if not candidates:
        return None
    priority = {
        TifEnrollment.Status.ACTIVE: 0,
        TifEnrollment.Status.APP_SENT: 1,
        TifEnrollment.Status.PENDING_APP: 2,
        TifEnrollment.Status.EXPIRED: 3,
        TifEnrollment.Status.OWNER_DIRECT: 4,
        TifEnrollment.Status.REMOVED: 5,
    }
    candidates.sort(key=lambda e: (priority.get(e.status, 9), -(e.pk or 0)))
    return candidates[0]


def parse_ach_payment_rows(raw_text: str) -> list[dict]:
    """
    Parse CSV or tab-separated Bank ACH rows (`Date, Medallion, Amount`).
    Auto-detects HACK_UP (>= $10,000) vs OPERATIONAL, matches enrollments, and flags duplicates.
    """
    text = (raw_text or "").strip()
    if not text:
        return []

    lines = [ln for ln in text.splitlines() if ln.strip()]
    parsed_rows: list[dict] = []

    for idx, line in enumerate(lines, start=1):
        delimiter = "\t" if "\t" in line else ","
        parts = next(csv.reader([line], delimiter=delimiter))
        parts = [p.strip() for p in parts]
        # Re-join unquoted thousands-comma currency parts (e.g. "$1,000.00" -> ["$1", "000.00"])
        if delimiter == "," and len(parts) >= 4:
            while (
                len(parts) >= 4
                and re.match(r"^\$?\d+$", parts[2])
                and re.match(r"^\d{3}(\.\d{1,2})?$", parts[3])
            ):
                parts[2] = f"{parts[2]},{parts[3]}"
                del parts[3]
        if len(parts) < 3:
            # Skip obvious header or malformed short line
            if idx == 1 and any(k in line.lower() for k in ("date", "medallion", "amount")):
                continue
            parsed_rows.append(
                {
                    "line_no": idx,
                    "raw": line,
                    "payment_date": None,
                    "payment_date_str": "",
                    "medallion_no": "",
                    "amount": None,
                    "amount_str": "",
                    "payment_type": "",
                    "enrollment_id": None,
                    "enrollment_status": "",
                    "is_matched": False,
                    "is_duplicate": False,
                    "error": "Expected 3 columns: Date, Medallion, Amount",
                }
            )
            continue

        # Header detection on row 1
        if idx == 1 and (
            "date" in parts[0].lower()
            or "medallion" in parts[1].lower()
            or "amount" in parts[2].lower()
        ):
            continue

        pay_date = _parse_payment_date(parts[0])
        med = parts[1].strip().upper()
        amount = _parse_currency(parts[2])
        bank_ref = parts[3].strip()[:120] if len(parts) > 3 else ""

        errors: list[str] = []
        if pay_date is None:
            errors.append(f"Invalid date '{parts[0]}'")
        if not med:
            errors.append("Missing medallion")
        if amount is None:
            errors.append(f"Invalid amount '{parts[2]}'")

        if errors:
            parsed_rows.append(
                {
                    "line_no": idx,
                    "raw": line,
                    "payment_date": None,
                    "payment_date_str": parts[0],
                    "medallion_no": med,
                    "amount": None,
                    "amount_str": parts[2],
                    "payment_type": "",
                    "bank_reference": bank_ref,
                    "enrollment_id": None,
                    "enrollment_status": "",
                    "is_matched": False,
                    "is_duplicate": False,
                    "error": "; ".join(errors),
                }
            )
            continue

        payment_type = (
            TifPayment.PaymentType.HACK_UP
            if amount >= HACK_UP_PAYMENT_THRESHOLD
            else TifPayment.PaymentType.OPERATIONAL
        )
        enr = _find_best_enrollment(med)
        is_dup = TifPayment.objects.filter(
            payment_date=pay_date,
            medallion_no=med,
            amount=amount,
        ).exists()

        parsed_rows.append(
            {
                "line_no": idx,
                "raw": line,
                "payment_date": pay_date,
                "payment_date_str": pay_date.isoformat(),
                "medallion_no": med,
                "amount": amount,
                "amount_str": f"{amount:.2f}",
                "payment_type": payment_type,
                "bank_reference": bank_ref,
                "enrollment_id": enr.pk if enr else None,
                "enrollment_status": enr.get_status_display() if enr else "Unmatched",
                "is_matched": enr is not None,
                "is_duplicate": is_dup,
                "error": "",
            }
        )

    return parsed_rows


def commit_ach_payments(
    rows: list[dict],
    *,
    default_year: int | None = None,
    default_quarter: int | None = None,
    reconcile_quarter: bool = False,
    bank_reference: str = "",
    actor=None,
) -> dict:
    """
    Atomically post Bank ACH TIF payments, update Hack-Up grants and Quarterly records,
    and optionally reconcile all remaining unpaid eligible medallions for (default_year, default_quarter).
    """
    cfg = TifSettings.get_solo()
    threshold = int(cfg.trip_threshold or 750)
    posted_count = 0
    hack_up_count = 0
    operational_count = 0
    total_posted_amount = Decimal("0.00")
    reconciled_short = 0
    reconciled_missing = 0

    with transaction.atomic():
        for row in rows:
            if row.get("error"):
                continue
            pay_date = row.get("payment_date")
            if isinstance(pay_date, str):
                pay_date = _parse_payment_date(pay_date)
            med = (row.get("medallion_no") or "").strip().upper()
            amt = row.get("amount")
            if not isinstance(amt, Decimal):
                amt = _parse_currency(str(amt or ""))
            if not pay_date or not med or amt is None:
                continue

            pay_type = row.get("payment_type") or (
                TifPayment.PaymentType.HACK_UP
                if amt >= HACK_UP_PAYMENT_THRESHOLD
                else TifPayment.PaymentType.OPERATIONAL
            )
            enr = None
            if row.get("enrollment_id"):
                enr = TifEnrollment.objects.filter(pk=row["enrollment_id"]).first()
            if enr is None:
                enr = _find_best_enrollment(med)

            q_year = row.get("quarter_year")
            q_num = row.get("quarter_num")
            qrec = None

            if pay_type == TifPayment.PaymentType.HACK_UP:
                q_year = None
                q_num = None
                if enr is not None:
                    enr.hack_up_paid_amount = (enr.hack_up_paid_amount or Decimal("0.00")) + amt
                    enr.hack_up_paid_date = pay_date
                    if enr.status in (
                        TifEnrollment.Status.PENDING_APP,
                        TifEnrollment.Status.APP_SENT,
                    ):
                        enr.status = TifEnrollment.Status.ACTIVE
                    if actor is not None:
                        enr.updated_by = actor
                    enr.save(
                        update_fields=[
                            "hack_up_paid_amount",
                            "hack_up_paid_date",
                            "status",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                hack_up_count += 1
            else:
                q_year = int(q_year) if q_year else (int(default_year) if default_year else pay_date.year)
                q_num = int(q_num) if q_num else (int(default_quarter) if default_quarter else date_to_quarter(pay_date)[1])
                if enr is not None:
                    qrec = TifQuarterRecord.objects.filter(
                        enrollment=enr,
                        year=q_year,
                        quarter=q_num,
                    ).first()
                    if qrec is None:
                        next_num = (
                            enr.quarters.count() + 1
                        )
                        qrec = TifQuarterRecord.objects.create(
                            enrollment=enr,
                            quarter_number=next_num,
                            year=q_year,
                            quarter=q_num,
                            status=TifQuarterRecord.Status.PAID,
                            paid_amount=amt,
                            paid_date=pay_date,
                        )
                    else:
                        qrec.paid_amount = (qrec.paid_amount or Decimal("0.00")) + amt
                        qrec.paid_date = pay_date
                        qrec.status = TifQuarterRecord.Status.PAID
                        qrec.save(update_fields=["paid_amount", "paid_date", "status", "updated_at"])
                operational_count += 1

            row_ref = (row.get("bank_reference") or bank_reference or "").strip()[:120]
            TifPayment.objects.create(
                payment_date=pay_date,
                medallion_no=med,
                amount=amt,
                payment_type=pay_type,
                quarter_year=q_year,
                quarter_num=q_num,
                enrollment=enr,
                quarter_record=qrec,
                bank_reference=row_ref,
                notes=(row.get("notes") or "")[:255],
                recorded_by=actor,
            )
            posted_count += 1
            total_posted_amount += amt

        if reconcile_quarter and default_year and default_quarter:
            unpaid_qrecs = TifQuarterRecord.objects.select_related("enrollment").filter(
                year=int(default_year),
                quarter=int(default_quarter),
                enrollment__status__in=[
                    TifEnrollment.Status.PENDING_APP,
                    TifEnrollment.Status.APP_SENT,
                    TifEnrollment.Status.ACTIVE,
                ],
                status__in=[
                    TifQuarterRecord.Status.UPCOMING,
                    TifQuarterRecord.Status.PENDING_PAYOUT,
                ],
            )
            for qrec in unpaid_qrecs:
                if qrec.effective_trips < threshold:
                    qrec.status = TifQuarterRecord.Status.SHORT_TRIPS
                    reconciled_short += 1
                else:
                    qrec.status = TifQuarterRecord.Status.MISSING_PAYMENT
                    reconciled_missing += 1
                qrec.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=actor,
            module="tif",
            record_id=f"ach_batch_{default_year or 'na'}_q{default_quarter or 'na'}",
            action="TIF_ACH_PAYMENTS_POSTED",
            diff_json={
                "posted_count": posted_count,
                "hack_up_count": hack_up_count,
                "operational_count": operational_count,
                "total_amount": f"{total_posted_amount:.2f}",
                "reconcile_quarter": bool(reconcile_quarter),
                "reconciled_short": reconciled_short,
                "reconciled_missing": reconciled_missing,
            },
        )

    return {
        "posted_count": posted_count,
        "hack_up_count": hack_up_count,
        "operational_count": operational_count,
        "total_amount": total_posted_amount,
        "reconciled_short": reconciled_short,
        "reconciled_missing": reconciled_missing,
    }


# ============================================================================
# Yearly TIF Income Forecast Engine
# ============================================================================

def compute_tif_forecast(
    *,
    year: int | None = None,
    miss_rate_pct: Decimal | None = None,
    growth_rate_pct: Decimal | None = None,
    retirement_years: Decimal | None = None,
    fleet_scope: str | None = None,
) -> dict:
    """
    Compute annual TIF income forecast (Hack-Up Grants + Quarterly Operational) with
    optional non-destructive what-if parameter overrides.
    """
    cfg = TifSettings.get_solo()
    target_year = int(year or eastern_today().year)

    miss_pct = (
        Decimal(str(miss_rate_pct))
        if miss_rate_pct is not None
        else Decimal(cfg.operational_miss_rate_pct)
    )
    growth_pct = (
        Decimal(str(growth_rate_pct))
        if growth_rate_pct is not None
        else Decimal(cfg.estimated_growth_rate_pct)
    )
    ret_years = (
        Decimal(str(retirement_years))
        if retirement_years is not None
        else Decimal(cfg.retirement_years)
    )
    if ret_years <= Decimal("0"):
        ret_years = Decimal("7.00")

    scope = (fleet_scope or cfg.forecast_fleet_scope or TifSettings.ForecastScope.ALL_ACTIVE).strip().upper()
    if scope not in (TifSettings.ForecastScope.ALL_ACTIVE, TifSettings.ForecastScope.WAV_ONLY):
        scope = TifSettings.ForecastScope.ALL_ACTIVE

    if scope == TifSettings.ForecastScope.ALL_ACTIVE:
        try:
            current_cars = PosMedallion.objects.active().values("medallion_no").distinct().count()
        except DatabaseError:
            current_cars = 0
    else:
        current_cars = TifEnrollment.objects.filter(
            status__in=[
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            ]
        ).count()

    current_cars_dec = Decimal(current_cars)
    growth_cars = (current_cars_dec * (growth_pct / Decimal("100"))).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    retiring_cars = (current_cars_dec / ret_years).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    forecast_hack_up_cars = (growth_cars + retiring_cars).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    default_hack_up_amt = Decimal(cfg.default_hack_up_amount)
    forecast_hack_up_income = (forecast_hack_up_cars * default_hack_up_amt).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )

    ytd_hack_up_paid = (
        TifPayment.objects.filter(
            payment_type=TifPayment.PaymentType.HACK_UP,
            payment_date__year=target_year,
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )

    pending_hack_ups = [
        e
        for e in TifEnrollment.objects.filter(
            status__in=[
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            ]
        )
        if e.hack_up_balance_due > Decimal("0.00")
    ]
    pending_hack_ups_due_count = len(pending_hack_ups)
    pending_hack_ups_due_amount = sum(
        (e.hack_up_balance_due for e in pending_hack_ups),
        Decimal("0.00"),
    )

    realization_factor = max(Decimal("0.00"), Decimal("1.00") - (miss_pct / Decimal("100")))
    eligible_statuses = {
        TifEnrollment.Status.PENDING_APP,
        TifEnrollment.Status.APP_SENT,
        TifEnrollment.Status.ACTIVE,
    }
    remaining_q_statuses = {
        TifQuarterRecord.Status.UPCOMING,
        TifQuarterRecord.Status.PENDING_PAYOUT,
        TifQuarterRecord.Status.MISSING_PAYMENT,
    }

    year_quarters = list(
        TifQuarterRecord.objects.select_related("enrollment").filter(year=target_year)
    )
    ytd_operational_paid = Decimal("0.00")
    remaining_expected_gross = Decimal("0.00")

    quarterly_breakdown: list[dict] = []
    for q_num in (1, 2, 3, 4):
        q_paid = Decimal("0.00")
        q_gross = Decimal("0.00")
        q_short_count = 0
        q_missing_count = 0
        q_paid_count = 0

        for qrec in year_quarters:
            if qrec.quarter != q_num:
                continue
            enr = qrec.enrollment
            if qrec.status == TifQuarterRecord.Status.PAID:
                amt = Decimal(qrec.paid_amount or Decimal("0.00"))
                q_paid += amt
                ytd_operational_paid += amt
                q_paid_count += 1
            elif enr.status in eligible_statuses and qrec.status in remaining_q_statuses:
                rate = Decimal(enr.expected_quarterly_rate or Decimal("0.00"))
                q_gross += rate
                remaining_expected_gross += rate
                if qrec.status == TifQuarterRecord.Status.MISSING_PAYMENT:
                    q_missing_count += 1
            elif qrec.status == TifQuarterRecord.Status.SHORT_TRIPS:
                q_short_count += 1

        q_net_remaining = (q_gross * realization_factor).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        quarterly_breakdown.append(
            {
                "quarter": q_num,
                "label": f"Q{q_num} {target_year}",
                "paid": q_paid.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
                "paid_count": q_paid_count,
                "remaining_gross": q_gross.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
                "remaining_net": q_net_remaining,
                "total_forecast": (q_paid + q_net_remaining).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
                "short_trips_count": q_short_count,
                "missing_payment_count": q_missing_count,
            }
        )

    remaining_expected_net = (remaining_expected_gross * realization_factor).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )
    forecast_operational_income = (ytd_operational_paid + remaining_expected_net).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )
    total_tif_income_estimate = (forecast_hack_up_income + forecast_operational_income).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )
    ytd_collected_total = (ytd_hack_up_paid + ytd_operational_paid).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )

    return {
        "year": target_year,
        "fleet_scope": scope,
        "miss_rate_pct": miss_pct,
        "realization_pct": (Decimal("100.00") - miss_pct).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        "growth_rate_pct": growth_pct,
        "retirement_years": ret_years,
        "default_hack_up_amount": default_hack_up_amt,
        "current_cars": current_cars,
        "growth_cars": growth_cars,
        "retiring_cars": retiring_cars,
        "forecast_hack_up_cars": forecast_hack_up_cars,
        "forecast_hack_up_income": forecast_hack_up_income,
        "ytd_hack_up_paid": ytd_hack_up_paid.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        "pending_hack_ups_due_count": pending_hack_ups_due_count,
        "pending_hack_ups_due_amount": pending_hack_ups_due_amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        "ytd_operational_paid": ytd_operational_paid.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        "remaining_expected_gross": remaining_expected_gross.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        "remaining_expected_net": remaining_expected_net,
        "forecast_operational_income": forecast_operational_income,
        "total_tif_income_estimate": total_tif_income_estimate,
        "ytd_collected_total": ytd_collected_total,
        "quarterly_breakdown": quarterly_breakdown,
    }


# ============================================================================
# Operations Scorecard (/ops/) Summary Helper
# ============================================================================

def get_tif_ops_scorecard_summary(today: date | None = None) -> dict:
    """
    Defensively compute /ops/ Operations Scorecard exception counts for TIF Payments:
    - pending_app_count: TifEnrollment with status=PENDING_APP
    - missing_payment_count: TifQuarterRecord with status=MISSING_PAYMENT on eligible enrollments
    - overdue_hack_up_count: TifEnrollment with status=APP_SENT, hack_up_paid_amount == 0,
      and application_sent_date <= today - 45 days
    """
    try:
        today_ny = today or eastern_today()
        cutoff_45 = today_ny - timedelta(days=45)
        pending_app_count = TifEnrollment.objects.filter(
            status=TifEnrollment.Status.PENDING_APP
        ).count()
        missing_payment_count = TifQuarterRecord.objects.filter(
            status=TifQuarterRecord.Status.MISSING_PAYMENT,
            enrollment__status__in=[
                TifEnrollment.Status.PENDING_APP,
                TifEnrollment.Status.APP_SENT,
                TifEnrollment.Status.ACTIVE,
            ],
        ).count()
        overdue_hack_up_count = TifEnrollment.objects.filter(
            status=TifEnrollment.Status.APP_SENT,
            hack_up_paid_amount=Decimal("0.00"),
            application_sent_date__isnull=False,
            application_sent_date__lte=cutoff_45,
        ).count()
        return {
            "pending_app_count": pending_app_count,
            "missing_payment_count": missing_payment_count,
            "overdue_hack_up_count": overdue_hack_up_count,
            "total_count": pending_app_count + missing_payment_count + overdue_hack_up_count,
        }
    except DatabaseError:
        return {
            "pending_app_count": 0,
            "missing_payment_count": 0,
            "overdue_hack_up_count": 0,
            "total_count": 0,
        }
