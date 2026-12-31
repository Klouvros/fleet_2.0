"""
QML Driver Leasing Appointment Calendar Sync (.ics + future Google Calendar API)
and 1-segment GSM-7 Confirmation / 2-Hour Show-Rate Reminder SMS helpers.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from email import encoders
from email.mime.base import MIMEBase
from email.utils import formataddr
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone

from apps.core.time_utils import format_est_datetime, to_eastern
from apps.crm.models import (
    CrmAppointment,
    CrmLead,
    CrmLeadActivity,
    CrmLeadSuppression,
    CrmSettings,
    SalesRepCalendarProfile,
    format_lead_phone_display,
    normalize_lead_phone,
)
from apps.notifications.models import SmtpSettings
from apps.notifications.services import send_mime_message_via_gmail_api
from apps.sms.models import SmsBatchJob, SmsBatchRecipient
from apps.sms.services import (
    GSM7_BASIC_CHARS,
    GSM7_EXT_CHARS,
    clean_phone,
    compute_sms_body_hash,
    estimate_sms_segments,
    sanitize_sms_gsm7,
)

logger = logging.getLogger(__name__)

QML_SHORT_ADDRESS = "21-03 44th Ave LIC"


def _force_gsm7(text: str) -> str:
    """Strip any non-GSM-7 characters so SMS is guaranteed GSM-7 (160 septets/segment)."""
    sanitized = sanitize_sms_gsm7(text)
    out = [
        ch if (ch in GSM7_BASIC_CHARS or ch in GSM7_EXT_CHARS) else " "
        for ch in sanitized
    ]
    return re.sub(r"[ ]{2,}", " ", "".join(out)).strip()


def _truncate_gsm7_septets(text: str, max_septets: int = 160) -> str:
    cleaned = _force_gsm7(text)
    if estimate_sms_segments(cleaned)["septets"] <= max_septets:
        return cleaned
    budget = max(0, max_septets - 3)
    kept: list[str] = []
    used = 0
    for ch in cleaned:
        cost = 2 if ch in GSM7_EXT_CHARS else 1
        if used + cost > budget:
            break
        kept.append(ch)
        used += cost
    return "".join(kept).rstrip(" ,;:-.") + "..."


def _format_est_compact_slot(dt: datetime) -> str:
    ny = to_eastern(dt)
    if ny is None:
        return ""
    hr = ny.hour % 12 or 12
    ampm = "AM" if ny.hour < 12 else "PM"
    day_abbr = ny.strftime("%a")
    return f"{day_abbr} {ny.month}/{ny.day} {hr}:{ny.strftime('%M')}{ampm} ET"


def _format_est_time_only(dt: datetime) -> str:
    ny = to_eastern(dt)
    if ny is None:
        return ""
    hr = ny.hour % 12 or 12
    ampm = "AM" if ny.hour < 12 else "PM"
    return f"{hr}:{ny.strftime('%M')}{ampm} ET"


def build_appointment_confirmation_sms(
    appt: CrmAppointment,
    *,
    callback_phone: str | None = None,
) -> str:
    """Build a strictly <= 160 septet (1-segment) GSM-7 confirmation SMS for the lead."""
    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    short_name = _force_gsm7(tenant_vals["short_name"]) or "QML"
    short_addr = _force_gsm7(tenant_vals["office_address_short"]) or QML_SHORT_ADDRESS
    cb = callback_phone
    if cb is None:
        cb = CrmSettings.get_solo().effective_leasing_callback_phone
    cb_clean = _force_gsm7(cb or "")
    slot = _format_est_compact_slot(appt.scheduled_at)
    base = (
        f"{short_name} Leasing: Appt confirmed {slot} at {short_addr}. "
        "Bring TLC Hack & NYS Driver License."
    )
    if cb_clean:
        candidate = f"{base} Qs: {cb_clean}"
        if estimate_sms_segments(_force_gsm7(candidate))["septets"] <= 160:
            return _force_gsm7(candidate)
    return _truncate_gsm7_septets(base, 160)


def build_appointment_reminder_2h_sms(
    appt: CrmAppointment,
    *,
    callback_phone: str | None = None,
) -> str:
    """Build a strictly <= 160 septet (1-segment) GSM-7 2-hour show-rate reminder SMS."""
    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    short_name = _force_gsm7(tenant_vals["short_name"]) or "QML"
    short_addr = _force_gsm7(tenant_vals["office_address_short"]) or QML_SHORT_ADDRESS
    cb = callback_phone
    if cb is None:
        cb = CrmSettings.get_solo().effective_leasing_callback_phone
    cb_clean = _force_gsm7(cb or "")
    time_lbl = _format_est_time_only(appt.scheduled_at)
    base = (
        f"{short_name} Leasing Reminder: Appt today at {time_lbl}, {short_addr}. "
        "Bring TLC Hack & NYS Driver License."
    )
    if cb_clean:
        candidate = f"{base} Qs: {cb_clean}"
        if estimate_sms_segments(_force_gsm7(candidate))["septets"] <= 160:
            return _force_gsm7(candidate)
    return _truncate_gsm7_septets(base, 160)


def enqueue_appointment_sms(
    appt: CrmAppointment,
    *,
    label: str,
    body: str,
    dedup_key: str,
    actor=None,
) -> bool:
    """
    Enqueue a 1-segment GSM-7 appointment SMS into apps/sms/ so fleet2-sms-worker
    dispatches it with full T-03 guardrails (locks, GSM-7, caps, dedup).
    Refuses to enqueue if lead phone is in CrmLeadSuppression (DNC).
    """
    lead = appt.lead
    phone = clean_phone(lead.phone)
    if not phone:
        return False

    if CrmLeadSuppression.objects.filter(phone=phone).exists():
        logger.info("Skipping appointment SMS for suppressed DNC phone %s (appt=%s)", phone, appt.pk)
        return False

    clean_body = _truncate_gsm7_septets(body, 160)
    if not clean_body:
        return False

    seg_info = estimate_sms_segments(clean_body, has_mms=False)
    segs = seg_info["segments"] or 1
    body_hash = compute_sms_body_hash(clean_body)

    job = SmsBatchJob.objects.create(
        label=label[:150],
        source=SmsBatchJob.Source.AUTO,
        message_template=clean_body,
        dedupe_by_phone=False,
        status=SmsBatchJob.Status.QUEUED,
        total_count=1,
        estimated_segments=segs,
        created_by=actor,
    )
    SmsBatchRecipient.objects.create(
        job=job,
        hack_license=(lead.hack_license or "")[:40],
        driver_name=(lead.full_name or "")[:150],
        phone=phone,
        rendered_body=clean_body,
        dedup_key=dedup_key[:160],
        body_hash=body_hash,
        segment_count=segs,
    )
    return True


def _ics_escape(value: str) -> str:
    text = str(value or "").replace("\\", "\\\\")
    text = text.replace(";", "\\;").replace(",", "\\,")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    return text


def _ics_utc(dt: datetime) -> str:
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_google_calendar_url(appt: CrmAppointment) -> str:
    """Build a 1-click 'Add to Google Calendar' URL for any CrmAppointment."""
    lead = appt.lead
    start_dt = appt.scheduled_at
    end_dt = start_dt + timedelta(minutes=int(appt.duration_minutes or 30))
    lead_name = lead.full_name or lead.phone_display
    lease_lbl = lead.get_preferred_lease_type_display()
    tlc_exp = lead.tlc_expiration_date.isoformat() if lead.tlc_expiration_date else "Not verified"

    details_lines = [
        f"Driver: {lead_name}",
        f"Phone: {lead.phone_display}",
        f"TLC Hack #: {lead.hack_license or '-'}",
        f"TLC Expiration: {tlc_exp}",
        f"Lease Type: {lease_lbl}",
    ]
    if lead.notes:
        details_lines.append(f"Lead Notes: {lead.notes[:400]}")
    if appt.sales_outcome_notes:
        details_lines.append(f"Booking Notes: {appt.sales_outcome_notes[:400]}")

    params = {
        "action": "TEMPLATE",
        "text": f"QML Leasing Appt - {lead_name} ({lease_lbl})",
        "dates": f"{_ics_utc(start_dt)}/{_ics_utc(end_dt)}",
        "location": appt.location,
        "details": "\n".join(details_lines),
    }
    return f"https://calendar.google.com/calendar/render?{urlencode(params)}"


def build_appointment_ics(
    appt: CrmAppointment,
    *,
    organizer_email: str = "kosta@qmltaxi.com",
) -> str:
    """Generate a valid RFC 5545 VCALENDAR (METHOD:REQUEST) payload with CRLF line endings."""
    lead = appt.lead
    rep = appt.sales_rep
    start_dt = appt.scheduled_at
    end_dt = start_dt + timedelta(minutes=int(appt.duration_minutes or 30))
    now_dt = timezone.now()

    lead_name = lead.full_name or lead.phone_display
    lease_lbl = lead.get_preferred_lease_type_display()
    tlc_exp = lead.tlc_expiration_date.isoformat() if lead.tlc_expiration_date else "Not verified"
    rep_name = (rep.get_full_name() or rep.username).strip()
    rep_email = (rep.email or "").strip()

    desc_lines = [
        f"QML Driver Leasing Appointment",
        f"Driver: {lead_name}",
        f"Phone: {lead.phone_display}",
        f"TLC Hack #: {lead.hack_license or '-'}",
        f"TLC Verified: {'Yes' if lead.tlc_status_verified else 'No'} (Exp: {tlc_exp})",
        f"Preferred Lease: {lease_lbl}",
    ]
    if lead.notes:
        desc_lines.append(f"Notes: {lead.notes[:500]}")
    if appt.sales_outcome_notes:
        desc_lines.append(f"Booking Notes: {appt.sales_outcome_notes[:500]}")

    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//QML Fleet 2.0//Leasing Appointments//EN",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:qml-appt-{appt.pk}@qmltaxi.com",
        f"DTSTAMP:{_ics_utc(now_dt)}",
        f"DTSTART:{_ics_utc(start_dt)}",
        f"DTEND:{_ics_utc(end_dt)}",
        f"SUMMARY:{_ics_escape(f'QML Leasing Appt - {lead_name} ({lease_lbl})')}",
        f"LOCATION:{_ics_escape(appt.location)}",
        f"DESCRIPTION:{_ics_escape(chr(10).join(desc_lines))}",
        f"ORGANIZER;CN=QML Leasing:mailto:{organizer_email}",
        "STATUS:CONFIRMED",
    ]
    if rep_email:
        lines.append(f"ATTENDEE;CN={_ics_escape(rep_name)};RSVP=TRUE:mailto:{rep_email}")
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])
    return "\r\n".join(lines)


def send_appointment_rep_email(
    appt: CrmAppointment,
    *,
    include_ics: bool = True,
    smtp_config: SmtpSettings | None = None,
    timeout: int = 12,
) -> bool:
    """
    Send appointment booking notification to the assigned Sales Rep via Gmail REST API
    (HTTPS 443, SmtpSettings / kosta@qmltaxi.com), optionally attaching an RFC 5545 .ics invite.
    """
    rep = appt.sales_rep
    rep_email = (rep.email or "").strip()
    if not rep_email:
        raise ValueError(f"Sales rep '{rep.username}' has no email address configured.")

    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    cfg = smtp_config or SmtpSettings.get_solo()
    sender_email = (cfg.from_email or "").strip() or tenant_vals["default_system_email"]
    info = cfg.get_service_account_info()
    if not info or not isinstance(info, dict):
        raise ValueError("Google Service Account JSON is not configured in Email Settings.")

    lead = appt.lead
    lead_name = lead.full_name or lead.phone_display
    lease_lbl = lead.get_preferred_lease_type_display()
    sched_est = format_est_datetime(appt.scheduled_at) or str(appt.scheduled_at)
    tlc_exp = lead.tlc_expiration_date.isoformat() if lead.tlc_expiration_date else "Not verified"
    gcal_url = build_google_calendar_url(appt)
    base_url = tenant_vals["public_base_url"]
    board_url = f"{base_url}/ops/crm/appointments/"

    subject = f"[QML Leasing Appt] {lead_name} ({lease_lbl}) — {sched_est}"
    text_lines = [
        "New QML Driver Leasing Appointment Booked",
        f"When (ET):       {sched_est} ({appt.duration_minutes} min)",
        f"Location:        {appt.location}",
        f"Driver Name:     {lead_name}",
        f"Phone:           {lead.phone_display}",
        f"Email:           {lead.email or '-'}",
        f"TLC Hack #:      {lead.hack_license or '-'}",
        f"TLC Verified:    {'Yes' if lead.tlc_status_verified else 'No'} (Exp: {tlc_exp})",
        f"Preferred Lease: {lease_lbl}",
        f"Source:          {lead.get_source_display()}",
        f"Booked By:       {appt.booked_by.username if appt.booked_by else '-'}",
        "",
        f"Lead Notes:      {lead.notes or '-'}",
        f"Booking Notes:   {appt.sales_outcome_notes or '-'}",
        "",
        f"Add to Google Calendar: {gcal_url}",
        f"Appointments Board:     {board_url}",
    ]
    text_body = "\n".join(text_lines)

    rows = [
        ("When (ET)", f"{sched_est} ({appt.duration_minutes} min)"),
        ("Location", appt.location),
        ("Driver Name", lead_name),
        ("Phone", lead.phone_display),
        ("Email", lead.email or "-"),
        ("TLC Hack #", lead.hack_license or "-"),
        ("TLC Status", f"{'Verified Active' if lead.tlc_status_verified else 'Unverified'} (Exp: {tlc_exp})"),
        ("Preferred Lease", lease_lbl),
        ("Lead Source", lead.get_source_display()),
        ("Booked By", appt.booked_by.username if appt.booked_by else "-"),
    ]
    rows_html = "".join(
        "<tr>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;color:#475569;width:160px;'>{html.escape(k)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;'>{html.escape(v)}</td>"
        "</tr>"
        for k, v in rows
    )
    notes_html = ""
    if lead.notes or appt.sales_outcome_notes:
        combined_notes = "\n".join(p for p in (lead.notes, appt.sales_outcome_notes) if p)
        notes_html = (
            "<div style='margin-top:12px;padding:10px 12px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;font-size:13px;'>"
            "<strong>Setter / Lead Notes:</strong><br>"
            f"{html.escape(combined_notes).replace(chr(10), '<br>')}"
            "</div>"
        )

    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;max-width:640px;margin:0 auto;padding:16px;'>"
        "<div style='background:#0f172a;color:#ffffff;padding:12px 16px;border-radius:8px 8px 0 0;'>"
        "<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;opacity:0.85;'>QML DRIVER LEASING</div>"
        f"<div style='font-size:16px;font-weight:700;margin-top:2px;'>Appointment Booked: {html.escape(lead_name)}</div>"
        "</div>"
        "<div style='border:1px solid #e2e8f0;border-top:none;border-radius:0 0 8px 8px;padding:16px;'>"
        f"<table style='width:100%;border-collapse:collapse;font-size:13px;'><tbody>{rows_html}</tbody></table>"
        f"{notes_html}"
        "<div style='margin-top:16px;display:flex;gap:10px;'>"
        f"<a href='{html.escape(gcal_url)}' style='display:inline-block;padding:8px 14px;background:#059669;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;font-weight:600;margin-right:8px;'>Add to Google Calendar</a>"
        f"<a href='{html.escape(board_url)}' style='display:inline-block;padding:8px 14px;background:#0f172a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;font-weight:600;'>Open Appointments Board</a>"
        "</div>"
        "</div></body></html>"
    )

    from_name = (cfg.from_name or "QML Leasing").strip()
    formatted_from = formataddr((from_name, sender_email)) if from_name else sender_email

    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=formatted_from,
        to=[rep_email],
    )
    msg.attach_alternative(html_body, "text/html")

    if include_ics:
        ics_payload = build_appointment_ics(appt, organizer_email=sender_email)
        ics_part = MIMEBase("text", "calendar", method="REQUEST", name="invite.ics")
        ics_part.set_payload(ics_payload.encode("utf-8"))
        encoders.encode_base64(ics_part)
        ics_part.add_header("Content-Disposition", 'attachment; filename="invite.ics"')
        ics_part.add_header("Content-Class", "urn:content-classes:calendarmessage")
        msg.attach(ics_part)

    send_mime_message_via_gmail_api(
        msg,
        service_account_info=info,
        delegated_user=sender_email,
        timeout=timeout,
        max_retries=1,
    )
    return True


class CalendarSyncService:
    """
    Strategy dispatcher for syncing booked CrmAppointments to a Sales Rep's calendar.
    Supports NONE, ICS_EMAIL_INVITE (default), and opt-in GOOGLE_CALENDAR_API adapter
    without requiring future schema migrations.
    """

    @classmethod
    def sync_appointment(cls, appt: CrmAppointment) -> dict:
        profile = SalesRepCalendarProfile.objects.filter(user_id=appt.sales_rep_id).first()
        mode = (
            profile.calendar_sync_mode
            if profile is not None
            else SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE
        )
        now = timezone.now()

        if mode == SalesRepCalendarProfile.CalendarSyncMode.GOOGLE_CALENDAR_API:
            return cls._sync_google_calendar_api(appt, profile, now=now)

        include_ics = mode == SalesRepCalendarProfile.CalendarSyncMode.ICS_EMAIL_INVITE
        try:
            send_appointment_rep_email(appt, include_ics=include_ics)
            CrmAppointment.objects.filter(pk=appt.pk).update(
                external_calendar_provider=CrmAppointment.ExternalCalendarProvider.NONE,
                external_calendar_synced_at=now if include_ics else appt.external_calendar_synced_at,
                external_calendar_sync_error="",
            )
            return {"ok": True, "mode": mode, "email_sent": True, "ics_attached": include_ics}
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:255]
            logger.exception("Failed sending appointment email for appt=%s", appt.pk)
            CrmAppointment.objects.filter(pk=appt.pk).update(
                external_calendar_sync_error=err,
            )
            return {"ok": False, "mode": mode, "email_sent": False, "error": err}

    @classmethod
    def _sync_google_calendar_api(
        cls,
        appt: CrmAppointment,
        profile: SalesRepCalendarProfile | None,
        *,
        now: datetime,
    ) -> dict:
        """
        Future-proof Google Calendar API hook. When OAuth refresh token / Calendar API
        credentials are not yet connected, records a clear status message and falls back
        to sending the .ics email invite so the sales rep never misses a booking.
        """
        has_token = bool(profile and profile.google_sync_enabled and profile.has_google_refresh_token)
        if not has_token:
            fallback_note = "Google Calendar API not connected; fell back to ICS email invite."
            email_ok = False
            try:
                send_appointment_rep_email(appt, include_ics=True)
                email_ok = True
            except Exception as exc:  # noqa: BLE001
                fallback_note = f"Google Calendar API not connected; ICS email failed: {exc}"[:255]
                logger.exception("Fallback ICS email failed for appt=%s", appt.pk)

            CrmAppointment.objects.filter(pk=appt.pk).update(
                external_calendar_provider=CrmAppointment.ExternalCalendarProvider.NONE,
                external_calendar_synced_at=now if email_ok else None,
                external_calendar_sync_error=fallback_note[:255],
            )
            return {
                "ok": email_ok,
                "mode": SalesRepCalendarProfile.CalendarSyncMode.GOOGLE_CALENDAR_API,
                "email_sent": email_ok,
                "ics_attached": email_ok,
                "note": fallback_note,
            }

        # Adapter extension point: plug Google Calendar REST insert using profile.get_google_refresh_token()
        # and profile.google_calendar_id when Google OAuth app credentials are enabled.
        note = "Google Calendar API sync queued (adapter stub); sent ICS email backup."
        email_ok = False
        try:
            send_appointment_rep_email(appt, include_ics=True)
            email_ok = True
        except Exception as exc:  # noqa: BLE001
            note = f"ICS backup email failed: {exc}"[:255]
        CrmAppointment.objects.filter(pk=appt.pk).update(
            external_calendar_provider=CrmAppointment.ExternalCalendarProvider.GOOGLE,
            external_calendar_synced_at=now if email_ok else None,
            external_calendar_sync_error=note[:255],
        )
        return {
            "ok": email_ok,
            "mode": SalesRepCalendarProfile.CalendarSyncMode.GOOGLE_CALENDAR_API,
            "email_sent": email_ok,
            "ics_attached": email_ok,
            "note": note,
        }


def dispatch_booking_notifications(appt: CrmAppointment, *, actor=None) -> dict:
    """
    Post-commit dispatcher invoked right after CrmAppointment creation:
    1) Sends Sales Rep calendar invite / email via CalendarSyncService (Gmail REST API).
    2) Atomically claims & enqueues 1-segment GSM-7 confirmation SMS to the lead via apps/sms/.
    """
    cal_result = CalendarSyncService.sync_appointment(appt)
    sms_queued = False
    now = timezone.now()

    with transaction.atomic():
        locked = (
            CrmAppointment.objects.select_for_update()
            .select_related("lead")
            .get(pk=appt.pk)
        )
        if locked.confirmation_sms_sent_at is None:
            sms_body = build_appointment_confirmation_sms(locked)
            enqueued = enqueue_appointment_sms(
                locked,
                label=f"CRM Appt Confirm #{locked.pk}",
                body=sms_body,
                dedup_key=f"crm_appt_confirm:{locked.pk}",
                actor=actor,
            )
            if enqueued:
                locked.confirmation_sms_sent_at = now
                locked.save(update_fields=["confirmation_sms_sent_at", "updated_at"])
                CrmLeadActivity.objects.create(
                    lead=locked.lead,
                    actor=actor,
                    activity_type=CrmLeadActivity.ActivityType.SMS,
                    notes=f"Queued confirmation SMS for appointment #{locked.pk}.",
                )
                sms_queued = True

    return {
        "calendar": cal_result,
        "confirmation_sms_queued": sms_queued,
    }


def send_due_appointment_reminders(
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict:
    """
    Scan BOOKED/CONFIRMED appointments 1.5h–2.5h ahead with reminder_2h_sms_sent_at IS NULL,
    atomically claim rows, and enqueue 1-segment GSM-7 reminder SMS via apps/sms/.
    """
    ref_now = now or timezone.now()
    window_start = ref_now + timedelta(minutes=90)
    window_end = ref_now + timedelta(minutes=150)

    base_qs = CrmAppointment.objects.select_related("lead").filter(
        status__in=[CrmAppointment.Status.BOOKED, CrmAppointment.Status.CONFIRMED],
        reminder_2h_sms_sent_at__isnull=True,
        scheduled_at__gte=window_start,
        scheduled_at__lte=window_end,
    )

    if dry_run:
        candidates = list(base_qs)
        suppressed = set(
            CrmLeadSuppression.objects.filter(
                phone__in=[normalize_lead_phone(a.lead.phone) for a in candidates if a.lead.phone]
            ).values_list("phone", flat=True)
        )
        eligible = [
            a for a in candidates
            if normalize_lead_phone(a.lead.phone)
            and normalize_lead_phone(a.lead.phone) not in suppressed
        ]
        return {
            "dry_run": True,
            "candidates": len(candidates),
            "queued": len(eligible),
            "skipped_suppressed": len(candidates) - len(eligible),
        }

    queued = 0
    skipped_suppressed = 0
    skipped_invalid = 0
    callback_phone = CrmSettings.get_solo().effective_leasing_callback_phone

    candidate_ids = list(base_qs.values_list("pk", flat=True))
    for appt_id in candidate_ids:
        with transaction.atomic():
            appt = (
                CrmAppointment.objects.select_for_update(skip_locked=True)
                .select_related("lead")
                .filter(
                    pk=appt_id,
                    status__in=[CrmAppointment.Status.BOOKED, CrmAppointment.Status.CONFIRMED],
                    reminder_2h_sms_sent_at__isnull=True,
                )
                .first()
            )
            if appt is None:
                continue

            norm_phone = normalize_lead_phone(appt.lead.phone)
            if not norm_phone:
                skipped_invalid += 1
                continue

            if CrmLeadSuppression.objects.filter(phone=norm_phone).exists():
                skipped_suppressed += 1
                continue

            body = build_appointment_reminder_2h_sms(appt, callback_phone=callback_phone)
            enqueued = enqueue_appointment_sms(
                appt,
                label=f"CRM Appt 2h Reminder #{appt.pk}",
                body=body,
                dedup_key=f"crm_appt_rem2h:{appt.pk}",
            )
            if enqueued:
                appt.reminder_2h_sms_sent_at = ref_now
                appt.save(update_fields=["reminder_2h_sms_sent_at", "updated_at"])
                CrmLeadActivity.objects.create(
                    lead=appt.lead,
                    actor=None,
                    activity_type=CrmLeadActivity.ActivityType.SMS,
                    notes=f"Queued 2-hour reminder SMS for appointment #{appt.pk}.",
                )
                queued += 1

    return {
        "dry_run": False,
        "candidates": len(candidate_ids),
        "queued": queued,
        "skipped_suppressed": skipped_suppressed,
        "skipped_invalid": skipped_invalid,
    }
