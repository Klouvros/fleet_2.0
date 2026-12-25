"""Automated & on-demand executive/manager email summary for CRM Inventory & Upcoming Returns."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from email.utils import formataddr

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.core.models import AuditLog, User as CoreUser
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime, to_eastern
from apps.crm.models import (
    CrmAppointment,
    CrmDigestEmailLog,
    CrmInventoryReportEmailConfig,
    CrmInventoryReportEmailLog,
    CrmSettings,
)
from apps.crm.services import _crm_return_group_info, build_cases_board
from apps.notifications.models import SmtpSettings
from apps.notifications.services import send_mime_message_via_gmail_api

logger = logging.getLogger(__name__)
User = get_user_model()

CRM_INVENTORY_DASHBOARD_URL = "https://ops.qmlfleet2.com/ops/crm/?tab=cases&filter=inventory"
DEFAULT_SUBJECT_TEMPLATE = "QML Inventory & Upcoming Returns — {date_label}"


def parse_email_recipients(raw_or_list: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse, validate, and case-insensitively deduplicate email addresses."""
    if not raw_or_list:
        return []
    if isinstance(raw_or_list, (list, tuple)):
        tokens = [str(item or "").strip() for item in raw_or_list]
    else:
        tokens = [t.strip() for t in re.split(r"[,;\r\n]+", str(raw_or_list)) if t.strip()]

    seen: set[str] = set()
    valid: list[str] = []
    for addr in tokens:
        if not addr:
            continue
        try:
            validate_email(addr)
        except ValidationError:
            continue
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            valid.append(addr)
    return valid


def _vehicle_label(row: dict) -> str:
    yr = str(row.get("vehicle_year") or "").strip()
    mod = (row.get("vehicle_model") or "").strip()
    return " ".join(p for p in (yr, mod) if p).strip() or "-"


def build_inventory_report_context(as_of: date | None = None) -> dict:
    """
    Build concise executive/manager summary of current CRM inventory,
    upcoming scheduled returns, and Available vs. Reserved counts.
    """
    today = as_of or eastern_today()
    inv_board = build_cases_board(filter_mode="inventory", as_of=today)
    sched_board = build_cases_board(filter_mode="scheduled", as_of=today)

    kpis = inv_board["kpis"]
    alert_days = int(kpis.get("inventory_alert_days") or 14)
    inv_rows_raw = inv_board["rows"]
    sched_rows_raw = sched_board["rows"]

    inv_available_count = sum(
        1 for r in inv_rows_raw if (r.get("upcoming_status") or "").strip().lower() == "available"
    )
    inv_reserved_count = sum(
        1 for r in inv_rows_raw if (r.get("upcoming_status") or "").strip().lower() == "reserved"
    )
    inv_unavailable_count = sum(
        1 for r in inv_rows_raw if (r.get("marked") or "").strip().lower() == "unavailable"
    )

    due_7d_cutoff = today + timedelta(days=7)
    sched_due_7d_count = sum(
        1
        for r in sched_rows_raw
        if r.get("scheduled_return_date") is not None and r["scheduled_return_date"] <= due_7d_cutoff
    )
    sched_available_count = sum(
        1 for r in sched_rows_raw if (r.get("upcoming_status") or "").strip().lower() == "available"
    )
    sched_reserved_count = sum(
        1 for r in sched_rows_raw if (r.get("upcoming_status") or "").strip().lower() == "reserved"
    )

    # Compact status-group breakdown
    status_buckets: dict[tuple[int, str], dict] = {}
    model_buckets: dict[str, dict] = {}
    inventory_rows: list[dict] = []

    for r in inv_rows_raw:
        grp_rank, grp_label = _crm_return_group_info(r.get("marked"))
        up_low = (r.get("upcoming_status") or "").strip().lower()
        is_avail = up_low == "available"
        is_res = up_low == "reserved"
        is_stale = bool(r.get("is_stale_inventory"))

        sb = status_buckets.setdefault(
            (grp_rank, grp_label),
            {"label": grp_label, "total": 0, "available": 0, "reserved": 0, "stale": 0},
        )
        sb["total"] += 1
        if is_avail:
            sb["available"] += 1
        if is_res:
            sb["reserved"] += 1
        if is_stale:
            sb["stale"] += 1

        model_key = (r.get("vehicle_model") or "").strip() or "Unspecified"
        mb = model_buckets.setdefault(
            model_key,
            {"model": model_key, "total": 0, "available": 0, "reserved": 0},
        )
        mb["total"] += 1
        if is_avail:
            mb["available"] += 1
        if is_res:
            mb["reserved"] += 1

        note_parts = []
        if r.get("upcoming_hack"):
            note_parts.append(f"Next: {r['upcoming_hack']}")
        if r.get("note"):
            note_parts.append(r["note"].strip())
        note_preview = " · ".join(note_parts)
        if len(note_preview) > 70:
            note_preview = note_preview[:67] + "..."

        inventory_rows.append(
            {
                **r,
                "vehicle_label": _vehicle_label(r),
                "note_preview": note_preview,
            }
        )

    # Sort inventory rows: group rank, then oldest days in inventory first for exec visibility
    inventory_rows.sort(
        key=lambda r: (
            r["return_group_rank"],
            r["days_in_inventory"] is None,
            -(r["days_in_inventory"] or 0),
            r["medallion_no"],
        )
    )

    status_summary = [status_buckets[k] for k in sorted(status_buckets.keys(), key=lambda item: item[0])]
    model_summary = sorted(
        model_buckets.values(), key=lambda item: (-item["total"], item["model"].lower())
    )

    upcoming_rows: list[dict] = []
    for r in sched_rows_raw:
        sched_dt = r.get("scheduled_return_date")
        is_overdue = bool(sched_dt is not None and sched_dt < today)
        upcoming_rows.append(
            {
                **r,
                "vehicle_label": _vehicle_label(r),
                "is_overdue_sched": is_overdue,
            }
        )
    upcoming_rows.sort(
        key=lambda r: (
            r["scheduled_return_date"] is None,
            r["scheduled_return_date"] or date(2099, 12, 31),
            r["medallion_no"],
        )
    )

    summary_kpis = {
        "in_inventory_count": int(kpis.get("in_inventory_count") or 0),
        "stale_inventory_count": int(kpis.get("stale_inventory_count") or 0),
        "inventory_alert_days": alert_days,
        "avg_days_in_inventory": int(kpis.get("avg_days_in_inventory") or 0),
        "unvalidated_count": int(kpis.get("unvalidated_count") or 0),
        "inv_available_count": inv_available_count,
        "inv_reserved_count": inv_reserved_count,
        "inv_unavailable_count": inv_unavailable_count,
        "scheduled_returns_count": int(kpis.get("scheduled_returns_count") or 0),
        "sched_due_7d_count": sched_due_7d_count,
        "sched_available_count": sched_available_count,
        "sched_reserved_count": sched_reserved_count,
        "total_available_count": int(kpis.get("available_count") or 0),
        "total_reserved_count": int(kpis.get("reserved_count") or 0),
    }
    summary_line = (
        f"Inv: {summary_kpis['in_inventory_count']} "
        f"({inv_available_count} Avail / {inv_reserved_count} Res) | "
        f"Sched: {summary_kpis['scheduled_returns_count']} | "
        f"Aged >= {alert_days}d: {summary_kpis['stale_inventory_count']}"
    )

    return {
        "report_date": today,
        "kpis": summary_kpis,
        "status_summary": status_summary,
        "model_summary": model_summary,
        "inventory_rows": inventory_rows,
        "upcoming_rows": upcoming_rows,
        "summary_line": summary_line,
    }


def _build_plain_text_inventory_body(
    *,
    report: dict,
    custom_intro: str,
    dashboard_url: str,
    sender_email: str,
) -> str:
    k = report["kpis"]
    lines: list[str] = [
        f"Queens Medallion Leasing — CRM Inventory Summary ({report['report_date'].strftime('%b %d, %Y')})",
        "",
    ]
    if custom_intro.strip():
        lines.extend([custom_intro.strip(), ""])

    lines.extend(
        [
            "=== SUMMARY ===",
            f"In Inventory:     {k['in_inventory_count']} ({k['stale_inventory_count']} aged >= {k['inventory_alert_days']}d)",
            f"Available:        {k['total_available_count']} ({k['inv_available_count']} in lot / {k['sched_available_count']} scheduled)",
            f"Reserved:         {k['total_reserved_count']} ({k['inv_reserved_count']} in lot / {k['sched_reserved_count']} scheduled)",
            f"Upcoming Returns: {k['scheduled_returns_count']} ({k['sched_due_7d_count']} due <= 7d)",
            f"Avg Days in Lot:  {k['avg_days_in_inventory']}d",
            "",
        ]
    )

    if report["model_summary"]:
        lines.append("=== BY VEHICLE MODEL (CURRENT INVENTORY) ===")
        for m in report["model_summary"]:
            lines.append(
                f"  - {m['model']}: {m['total']} ({m['available']} Avail / {m['reserved']} Res)"
            )
        lines.append("")

    lines.append(f"=== CURRENT INVENTORY ({len(report['inventory_rows'])}) ===")
    if report["inventory_rows"]:
        for r in report["inventory_rows"]:
            days_txt = f"{r['days_in_inventory']}d" if r["days_in_inventory"] is not None else "-"
            ret_txt = r["return_date"].strftime("%m/%d") if r.get("return_date") else "-"
            lines.append(
                f"  - {r['medallion_no']} | {r['vehicle_label']} | {r['marked']} / {r['upcoming_status']} | Ret {ret_txt} ({days_txt})"
            )
    else:
        lines.append("  No vehicles currently in inventory.")
    lines.append("")

    lines.append(f"=== UPCOMING SCHEDULED RETURNS ({len(report['upcoming_rows'])}) ===")
    if report["upcoming_rows"]:
        for r in report["upcoming_rows"]:
            sched_txt = (
                r["scheduled_return_date"].strftime("%m/%d/%Y")
                if r.get("scheduled_return_date")
                else "TBD"
            )
            lines.append(
                f"  - {sched_txt} | {r['medallion_no']} | {r['vehicle_label']} | {r.get('contact_name') or '-'} | {r['upcoming_status']}"
            )
    else:
        lines.append("  No upcoming scheduled returns.")

    lines.extend(
        [
            "",
            f"View in Fleet 2.0: {dashboard_url}",
            f"Sent from: {sender_email}",
        ]
    )
    return "\n".join(lines)


def render_crm_inventory_email(
    *,
    custom_intro: str = "",
    subject_template: str = "",
    sender_email: str = "kosta@qmltaxi.com",
    as_of: date | None = None,
) -> dict:
    """Render concise HTML + plain-text executive CRM inventory summary email."""
    today = as_of or eastern_today()
    report = build_inventory_report_context(as_of=today)
    k = report["kpis"]

    date_label = today.strftime("%b %d, %Y")
    tpl = (subject_template or DEFAULT_SUBJECT_TEMPLATE).strip() or DEFAULT_SUBJECT_TEMPLATE
    fmt_vars = {
        "date_label": date_label,
        "date_iso": today.isoformat(),
        "in_inventory": k["in_inventory_count"],
        "available": k["total_available_count"],
        "reserved": k["total_reserved_count"],
        "scheduled": k["scheduled_returns_count"],
    }
    try:
        subject = tpl.format(**fmt_vars)
    except (KeyError, ValueError, IndexError):
        subject = DEFAULT_SUBJECT_TEMPLATE.format(**fmt_vars)

    generated_at = format_est_datetime(timezone.now())
    html_body = render_to_string(
        "crm/emails/inventory_summary_email.html",
        {
            "subject": subject,
            "report": report,
            "k": k,
            "custom_intro": (custom_intro or "").strip(),
            "dashboard_url": CRM_INVENTORY_DASHBOARD_URL,
            "sender_email": sender_email,
            "generated_at": generated_at,
        },
    )
    text_body = _build_plain_text_inventory_body(
        report=report,
        custom_intro=custom_intro or "",
        dashboard_url=CRM_INVENTORY_DASHBOARD_URL,
        sender_email=sender_email,
    )

    return {
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "report": report,
        "report_date": today,
        "summary_snapshot": report["summary_line"][:200],
    }


def send_crm_inventory_report_email(
    *,
    recipients: str | list[str] | None = None,
    sender_email: str | None = None,
    sender_name: str | None = None,
    custom_intro: str | None = None,
    subject_template: str | None = None,
    trigger_type: str = CrmInventoryReportEmailLog.TriggerType.MANUAL,
    actor=None,
    as_of: date | None = None,
) -> dict:
    """Render and send the concise CRM inventory summary email via Gmail REST API."""
    email_cfg = CrmInventoryReportEmailConfig.get_solo()
    smtp = SmtpSettings.get_solo()

    effective_sender = (
        (sender_email if sender_email is not None else email_cfg.sender_email)
        or smtp.from_email
        or "kosta@qmltaxi.com"
    ).strip()
    effective_name = (
        sender_name if sender_name is not None else email_cfg.sender_name
    ).strip()
    effective_recipients = (
        parse_email_recipients(recipients)
        if recipients is not None and str(recipients).strip() != ""
        else email_cfg.get_recipient_list()
    )
    eff_intro = email_cfg.custom_intro if custom_intro is None else custom_intro
    eff_subj_tpl = (
        email_cfg.subject_template if subject_template is None else subject_template
    )

    rendered = render_crm_inventory_email(
        custom_intro=eff_intro,
        subject_template=eff_subj_tpl,
        sender_email=effective_sender,
        as_of=as_of,
    )
    report_date = rendered["report_date"]
    recipients_csv = ", ".join(effective_recipients)

    def _log_failure(err_msg: str) -> dict:
        CrmInventoryReportEmailLog.objects.create(
            report_date=report_date,
            trigger_type=trigger_type,
            status=CrmInventoryReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients=recipients_csv,
            subject=rendered["subject"][:255],
            summary_snapshot=rendered["summary_snapshot"],
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg, "report_date": report_date}

    if not effective_recipients:
        return _log_failure("No valid executive or manager recipient email addresses configured.")

    try:
        validate_email(effective_sender)
    except ValidationError:
        return _log_failure(f"Invalid sender email address: {effective_sender}")

    sa_info = smtp.get_service_account_info()
    if not sa_info or not isinstance(sa_info, dict):
        return _log_failure(
            "Google Service Account JSON is not configured in Settings -> Email Settings."
        )

    formatted_from = (
        formataddr((effective_name, effective_sender))
        if effective_name
        else effective_sender
    )
    message = EmailMultiAlternatives(
        subject=rendered["subject"],
        body=rendered["text_body"],
        from_email=formatted_from,
        to=effective_recipients,
    )
    message.attach_alternative(rendered["html_body"], "text/html")

    try:
        send_mime_message_via_gmail_api(
            message,
            service_account_info=sa_info,
            delegated_user=effective_sender,
            timeout=20,
            max_retries=2,
        )
    except Exception as exc:  # noqa: BLE001
        err_text = str(exc)[:1000]
        if "BEGIN PRIVATE KEY" in err_text:
            err_text = "Invalid Service Account private key."
        logger.exception("Failed sending CRM inventory summary email")
        _log_failure(err_text)
        AuditLog.objects.create(
            actor=actor,
            module="crm",
            record_id=f"inv_report_{report_date.isoformat()}",
            action="CRM_INVENTORY_EMAIL_FAILED",
            diff_json={
                "trigger_type": trigger_type,
                "sender_email": effective_sender,
                "recipients": effective_recipients,
                "error": err_text[:400],
            },
        )
        return {"sent": False, "error": err_text, "report_date": report_date}

    CrmInventoryReportEmailLog.objects.create(
        report_date=report_date,
        trigger_type=trigger_type,
        status=CrmInventoryReportEmailLog.Status.SENT,
        sender_email=effective_sender,
        recipients=recipients_csv,
        subject=rendered["subject"][:255],
        summary_snapshot=rendered["summary_snapshot"],
        triggered_by=actor,
    )
    AuditLog.objects.create(
        actor=actor,
        module="crm",
        record_id=f"inv_report_{report_date.isoformat()}",
        action="CRM_INVENTORY_EMAIL_SENT",
        diff_json={
            "report_date": report_date.isoformat(),
            "trigger_type": trigger_type,
            "sender_email": effective_sender,
            "recipients": effective_recipients,
            "summary": rendered["summary_snapshot"],
        },
    )
    return {
        "sent": True,
        "report_date": report_date,
        "subject": rendered["subject"],
        "sender_email": effective_sender,
        "recipients": effective_recipients,
        "summary_snapshot": rendered["summary_snapshot"],
    }


def _schedule_matches_today(cfg: CrmInventoryReportEmailConfig, today_est: date) -> tuple[bool, str]:
    weekday = today_est.weekday()
    if cfg.frequency == CrmInventoryReportEmailConfig.Frequency.DAILY:
        return True, ""
    if cfg.frequency == CrmInventoryReportEmailConfig.Frequency.WEEKLY:
        if weekday != int(cfg.send_day_of_week):
            return False, f"Scheduled weekly on {cfg.get_send_day_of_week_display()}."
        return True, ""
    # Default: WEEKDAYS (Mon-Fri)
    if weekday >= 5:
        return False, "Scheduled for weekdays (Mon–Fri) only."
    return True, ""


def run_scheduled_crm_inventory_email(
    *,
    dry_run: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> dict:
    """
    Evaluate CrmInventoryReportEmailConfig schedule (in America/New_York) and send the
    concise CRM inventory summary at most once per Eastern calendar date.
    """
    now_utc = now or timezone.now()
    now_est = to_eastern(now_utc)
    today_est = now_est.date()

    smtp = SmtpSettings.get_solo()
    email_cfg = CrmInventoryReportEmailConfig.get_solo()

    if not force:
        if not smtp.master_enabled:
            return {"status": "SKIPPED", "reason": "Master email switch is OFF."}
        if not email_cfg.is_enabled:
            return {"status": "SKIPPED", "reason": "Automated CRM Inventory Report emails are disabled."}

        day_ok, day_reason = _schedule_matches_today(email_cfg, today_est)
        if not day_ok:
            return {"status": "SKIPPED", "reason": day_reason}

        if now_est.hour < int(email_cfg.send_hour_est):
            return {
                "status": "SKIPPED",
                "reason": f"Before scheduled hour ({email_cfg.schedule_summary()}).",
            }

        if email_cfg.last_sent_date is not None and email_cfg.last_sent_date >= today_est:
            return {
                "status": "SKIPPED",
                "reason": f"Inventory report for {today_est.isoformat()} already sent.",
            }

    if dry_run:
        rendered = render_crm_inventory_email(
            custom_intro=email_cfg.custom_intro,
            subject_template=email_cfg.subject_template,
            sender_email=email_cfg.sender_email,
            as_of=today_est,
        )
        recips = email_cfg.get_recipient_list()
        return {
            "status": "DRY_RUN",
            "report_date": today_est,
            "sender_email": email_cfg.sender_email,
            "recipients": recips,
            "summary_snapshot": rendered["summary_snapshot"],
            "reason": (
                f"Would send {today_est.isoformat()} inventory summary ({rendered['summary_snapshot']}) "
                f"from {email_cfg.sender_email} to {len(recips)} recipient(s)."
            ),
        }

    with transaction.atomic():
        locked_cfg = (
            CrmInventoryReportEmailConfig.objects.select_for_update(skip_locked=True)
            .filter(pk=email_cfg.pk)
            .first()
        )
        if locked_cfg is None:
            return {"status": "SKIPPED", "reason": "Inventory email config row locked by another worker."}

        if (
            not force
            and locked_cfg.last_sent_date is not None
            and locked_cfg.last_sent_date >= today_est
        ):
            return {
                "status": "SKIPPED",
                "reason": f"Inventory report for {today_est.isoformat()} already sent.",
            }

        res = send_crm_inventory_report_email(
            trigger_type=CrmInventoryReportEmailLog.TriggerType.AUTO,
            actor=None,
            as_of=today_est,
        )
        if not res.get("sent"):
            return {
                "status": "FAILED",
                "report_date": today_est,
                "reason": res.get("error", "Send failed."),
            }

        locked_cfg.last_sent_date = today_est
        locked_cfg.last_sent_at = now_utc
        locked_cfg.save(update_fields=["last_sent_date", "last_sent_at", "updated_at"])

    return {
        "status": "SENT",
        "report_date": today_est,
        "sender_email": res["sender_email"],
        "recipients": res["recipients"],
        "summary_snapshot": res["summary_snapshot"],
    }


# ============================================================================
# CRM Phase 2: 8:30 AM Daily Walk-In Email (Sales Floor)
# ============================================================================


def _public_base_url() -> str:
    return (getattr(settings, "PUBLIC_BASE_URL", "https://ops.qmlfleet2.com") or "https://ops.qmlfleet2.com").rstrip("/")


def _format_et_time_12h(dt: datetime) -> str:
    ny = to_eastern(dt)
    if ny is None:
        return "-"
    hr = ny.hour % 12 or 12
    ampm = "AM" if ny.hour < 12 else "PM"
    return f"{hr}:{ny.strftime('%M')} {ampm} ET"


def render_daily_walkin_email(
    *,
    appointments: list[CrmAppointment],
    report_date: date,
    sender_email: str = "kosta@qmltaxi.com",
) -> dict:
    """Render concise HTML + plain-text Daily Walk-In Appointment Sheet for Sales Floor."""
    board_url = f"{_public_base_url()}/ops/crm/appointments/?tab=today"
    date_label = report_date.strftime("%a, %b %d, %Y")
    subject = f"QML Today's Leasing Walk-Ins ({len(appointments)}) — {date_label}"

    rows: list[dict] = []
    for appt in appointments:
        lead = appt.lead
        rep = appt.sales_rep
        rep_name = (rep.get_full_name() or rep.username).strip()
        tlc_exp = lead.tlc_expiration_date.strftime("%m/%d/%Y") if lead.tlc_expiration_date else "Unverified"
        tlc_label = f"{lead.hack_license or '-'} (Exp: {tlc_exp})" if lead.hack_license else "No Hack #"
        rows.append(
            {
                "time_et": _format_et_time_12h(appt.scheduled_at),
                "driver_name": lead.full_name or lead.phone_display,
                "phone": lead.phone_display,
                "hack_tlc": tlc_label,
                "tlc_verified": bool(lead.tlc_status_verified),
                "lease_type": lead.get_preferred_lease_type_display(),
                "source": lead.get_source_display(),
                "campaign_tag": lead.campaign_tag,
                "assigned_rep": rep_name,
                "status": appt.get_status_display(),
                "board_url": board_url,
            }
        )

    generated_at = format_est_datetime(timezone.now())
    html_body = render_to_string(
        "crm/emails/daily_walkin_email.html",
        {
            "subject": subject,
            "date_label": date_label,
            "rows": rows,
            "board_url": board_url,
            "sender_email": sender_email,
            "generated_at": generated_at,
        },
    )

    text_lines = [
        f"Queens Medallion Leasing — Today's Walk-In Appointments ({date_label})",
        f"Total Scheduled Today: {len(rows)}",
        "",
    ]
    for r in rows:
        text_lines.append(
            f"  - {r['time_et']} | {r['driver_name']} ({r['phone']}) | {r['hack_tlc']} | "
            f"{r['lease_type']} | {r['source']} | Rep: {r['assigned_rep']}"
        )
    text_lines.extend(
        [
            "",
            f"Open Appointments Board: {board_url}",
            f"Sent from: {sender_email}",
        ]
    )
    return {
        "subject": subject,
        "text_body": "\n".join(text_lines),
        "html_body": html_body,
        "summary_snapshot": f"{len(rows)} appointment(s) scheduled for {report_date.isoformat()}",
    }


def run_scheduled_daily_walkin_email(
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """
    Idempotent 8:30 AM ET (configurable hour:30) Daily Walk-In email for active Sales Reps.
    Sends NO email when today has 0 BOOKED/CONFIRMED appointments (records date to stay silent).
    """
    ref_now = now or timezone.now()
    now_et = to_eastern(ref_now)
    today_et = now_et.date()

    smtp = SmtpSettings.get_solo()
    cfg = CrmSettings.get_solo()

    if not force:
        if not smtp.master_enabled:
            return {"status": "SKIPPED", "reason": "Master email switch is OFF."}
        if not cfg.daily_walkin_email_enabled:
            return {"status": "SKIPPED", "reason": "Daily Walk-In email is disabled."}
        send_hour = int(cfg.daily_walkin_send_hour_et or 8)
        if (now_et.hour, now_et.minute) < (send_hour, 30):
            return {
                "status": "SKIPPED",
                "reason": f"Before scheduled window ({send_hour:02d}:30 ET).",
            }
        if cfg.last_daily_walkin_sent_date is not None and cfg.last_daily_walkin_sent_date >= today_et:
            return {
                "status": "SKIPPED",
                "reason": f"Daily Walk-In already processed for {today_et.isoformat()}.",
            }

    today_start = datetime(today_et.year, today_et.month, today_et.day, tzinfo=EASTERN_TZ)
    tomorrow_start = today_start + timedelta(days=1)

    appts = list(
        CrmAppointment.objects.select_related("lead", "sales_rep")
        .filter(
            status__in=[CrmAppointment.Status.BOOKED, CrmAppointment.Status.CONFIRMED],
            scheduled_at__gte=today_start,
            scheduled_at__lt=tomorrow_start,
        )
        .order_by("scheduled_at", "id")
    )

    rep_emails = parse_email_recipients(
        list(
            User.objects.filter(
                is_active=True,
                user_type=CoreUser.UserType.STAFF,
                sales_rep_calendar_profile__is_leasing_sales_rep=True,
            )
            .exclude(email="")
            .values_list("email", flat=True)
        )
    )

    if dry_run:
        if not appts:
            return {
                "status": "DRY_RUN",
                "report_date": today_et,
                "appointments_count": 0,
                "recipients": rep_emails,
                "reason": "0 appointments today — would record date and send NO email.",
            }
        return {
            "status": "DRY_RUN",
            "report_date": today_et,
            "appointments_count": len(appts),
            "recipients": rep_emails,
            "reason": f"Would send {len(appts)} walk-in appointment(s) to {len(rep_emails)} sales rep(s).",
        }

    with transaction.atomic():
        locked_cfg = (
            CrmSettings.objects.select_for_update(skip_locked=True)
            .filter(pk=cfg.pk)
            .first()
        )
        if locked_cfg is None:
            return {"status": "SKIPPED", "reason": "CRM settings row locked by another worker."}
        if (
            not force
            and locked_cfg.last_daily_walkin_sent_date is not None
            and locked_cfg.last_daily_walkin_sent_date >= today_et
        ):
            return {
                "status": "SKIPPED",
                "reason": f"Daily Walk-In already processed for {today_et.isoformat()}.",
            }

        sender_email = (smtp.from_email or "").strip() or "kosta@qmltaxi.com"
        sender_name = (smtp.from_name or "QML Leasing").strip()

        # Zero-noise rule: 0 appointments -> record date, log SKIPPED, send NO email
        if not appts:
            locked_cfg.last_daily_walkin_sent_date = today_et
            locked_cfg.save(update_fields=["last_daily_walkin_sent_date", "updated_at"])
            CrmDigestEmailLog.objects.create(
                digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
                report_date=today_et,
                trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
                status=CrmDigestEmailLog.Status.SKIPPED,
                sender_email=sender_email,
                recipients=", ".join(rep_emails),
                summary_snapshot="0 appointments scheduled today (no email sent)",
            )
            return {
                "status": "SKIPPED",
                "report_date": today_et,
                "appointments_count": 0,
                "reason": "0 appointments today — recorded date and suppressed empty email.",
            }

        if not rep_emails:
            err = "No active Leasing Sales Reps have valid email addresses configured."
            CrmDigestEmailLog.objects.create(
                digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
                report_date=today_et,
                trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
                status=CrmDigestEmailLog.Status.FAILED,
                sender_email=sender_email,
                summary_snapshot=f"{len(appts)} appointment(s) today",
                error_message=err,
            )
            return {"status": "FAILED", "report_date": today_et, "reason": err}

        sa_info = smtp.get_service_account_info()
        if not sa_info or not isinstance(sa_info, dict):
            err = "Google Service Account JSON is not configured in Settings -> Email Settings."
            CrmDigestEmailLog.objects.create(
                digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
                report_date=today_et,
                trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
                status=CrmDigestEmailLog.Status.FAILED,
                sender_email=sender_email,
                recipients=", ".join(rep_emails),
                summary_snapshot=f"{len(appts)} appointment(s) today",
                error_message=err,
            )
            return {"status": "FAILED", "report_date": today_et, "reason": err}

        rendered = render_daily_walkin_email(
            appointments=appts,
            report_date=today_et,
            sender_email=sender_email,
        )
        formatted_from = formataddr((sender_name, sender_email)) if sender_name else sender_email
        msg = EmailMultiAlternatives(
            subject=rendered["subject"],
            body=rendered["text_body"],
            from_email=formatted_from,
            to=rep_emails,
        )
        msg.attach_alternative(rendered["html_body"], "text/html")

        try:
            send_mime_message_via_gmail_api(
                msg,
                service_account_info=sa_info,
                delegated_user=sender_email,
                timeout=20,
                max_retries=2,
            )
        except Exception as exc:  # noqa: BLE001
            err_text = str(exc)[:1000]
            if "BEGIN PRIVATE KEY" in err_text:
                err_text = "Invalid Service Account private key."
            logger.exception("Failed sending Daily Walk-In email")
            CrmDigestEmailLog.objects.create(
                digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
                report_date=today_et,
                trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
                status=CrmDigestEmailLog.Status.FAILED,
                sender_email=sender_email,
                recipients=", ".join(rep_emails),
                subject=rendered["subject"][:255],
                summary_snapshot=rendered["summary_snapshot"][:255],
                error_message=err_text,
            )
            return {"status": "FAILED", "report_date": today_et, "reason": err_text}

        locked_cfg.last_daily_walkin_sent_date = today_et
        locked_cfg.save(update_fields=["last_daily_walkin_sent_date", "updated_at"])
        CrmDigestEmailLog.objects.create(
            digest_type=CrmDigestEmailLog.DigestType.DAILY_WALKIN,
            report_date=today_et,
            trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
            status=CrmDigestEmailLog.Status.SENT,
            sender_email=sender_email,
            recipients=", ".join(rep_emails),
            subject=rendered["subject"][:255],
            summary_snapshot=rendered["summary_snapshot"][:255],
        )
        AuditLog.objects.create(
            actor=None,
            module="crm",
            record_id=f"daily_walkin:{today_et.isoformat()}",
            action="CRM_DAILY_WALKIN_EMAIL_SENT",
            diff_json={
                "report_date": today_et.isoformat(),
                "appointments_count": len(appts),
                "recipients": rep_emails,
            },
        )

    return {
        "status": "SENT",
        "report_date": today_et,
        "appointments_count": len(appts),
        "recipients": rep_emails,
        "subject": rendered["subject"],
    }


# ============================================================================
# CRM Phase 2: Executive Scoreboard, Bonus Payouts & Anti-Gaming Digest Email
# ============================================================================


def render_crm_scoreboard_email(
    *,
    period: str = "7d",
    as_of: date | None = None,
    sender_email: str = "kosta@qmltaxi.com",
) -> dict:
    """Render HTML + plain-text Executive Scoreboard, Setter Bonus & Anti-Gaming digest."""
    from apps.crm.lead_services import compute_crm_scoreboard_data

    data = compute_crm_scoreboard_data(period=period, as_of=as_of)
    t = data["totals"]
    scoreboard_url = f"{_public_base_url()}/ops/crm/leads/scoreboard/?period={data['period']}"
    subject = (
        f"QML Leasing Scoreboard ({data['period_label']}) — "
        f"{t['won_total']} Won ({t['won_pos_verified']} POS) · ${t['estimated_bonus_usd']:,.2f} Bonus"
    )
    generated_at = format_est_datetime(timezone.now())

    html_body = render_to_string(
        "crm/emails/scoreboard_email.html",
        {
            "subject": subject,
            "data": data,
            "t": t,
            "scoreboard_url": scoreboard_url,
            "sender_email": sender_email,
            "generated_at": generated_at,
        },
    )

    lines = [
        f"Queens Medallion Leasing — Executive Scoreboard ({data['period_label']})",
        f"Dials: {t['dials']} | Booked: {t['booked']} | Showed: {t['showed']} | "
        f"Won: {t['won_total']} ({t['won_pos_verified']} POS Verified / {t['won_manual']} Manual) | "
        f"Est. Bonus Owed: ${t['estimated_bonus_usd']:,.2f}",
        "",
        "=== SETTER PERFORMANCE & PAYOUTS ===",
    ]
    if data["setters"]:
        for s in data["setters"]:
            med_txt = f"{s['median_inter_dial_sec']:.1f}s" if s["median_inter_dial_sec"] is not None else "-"
            flag_txt = " [SPEED-CLICK FLAG]" if s["speed_click_flag"] else ""
            lines.append(
                f"  - {s['setter_label']}: Dials {s['dials']} (Conn {s['connect_rate_pct']:.1f}%) | "
                f"Booked {s['booked']} | Showed {s['showed']} ({s['show_rate_pct']:.1f}%) | "
                f"Won {s['won_total']} (POS {s['won_pos_verified']} / Man {s['won_manual']}) | "
                f"Med Gap {med_txt}{flag_txt} | Bonus ${s['estimated_bonus_usd']:,.2f}"
            )
    else:
        lines.append("  No setter activity recorded in this period.")

    lines.extend(["", "=== CHANNEL & CAMPAIGN ROI ==="])
    if data["channels"]:
        for ch in data["channels"]:
            camp = f" [{ch['campaign_tag']}]" if ch["campaign_tag"] else ""
            lines.append(
                f"  - {ch['source_label']}{camp}: {ch['leads']} Leads -> {ch['booked']} Booked -> "
                f"{ch['showed']} Showed -> {ch['won']} Signed ({ch['won_pos_verified']} POS Verified)"
            )
    else:
        lines.append("  No lead channel activity in this period.")

    lines.extend(["", "=== VERIFIED DRIVER REFERRAL LEDGER ==="])
    if data["referrals"]:
        for ref in data["referrals"]:
            pos_txt = "POS Verified" if ref["won_verified_by_pos"] else "Manual"
            lines.append(
                f"  - {ref['driver_name']} (Hack {ref['hack_license']}) | Referred By: {ref['referred_by_driver_id']} | "
                f"Medallion: {ref['medallion_no']} ({pos_txt}) | Bonus: ${ref['referral_bonus_usd']:,.2f}"
            )
    else:
        lines.append("  No driver-referred WON leases in this period.")

    lines.extend(
        [
            "",
            f"Open Live Scoreboard: {scoreboard_url}",
            f"Sent from: {sender_email}",
        ]
    )

    summary_snapshot = (
        f"{data['period'].upper()}: {t['dials']} dials, {t['showed']} showed, "
        f"{t['won_total']} won ({t['won_pos_verified']} POS), ${t['estimated_bonus_usd']:,.2f} bonus"
    )
    return {
        "subject": subject,
        "text_body": "\n".join(lines),
        "html_body": html_body,
        "data": data,
        "report_date": data["end_date"],
        "summary_snapshot": summary_snapshot[:255],
    }


def send_crm_scoreboard_email(
    *,
    recipients: str | list[str] | None = None,
    period: str = "7d",
    trigger_type: str = CrmDigestEmailLog.TriggerType.MANUAL,
    actor=None,
    as_of: date | None = None,
) -> dict:
    """Render and send the Executive Scoreboard & Anti-Gaming email via Gmail REST API."""
    cfg = CrmSettings.get_solo()
    smtp = SmtpSettings.get_solo()

    sender_email = (smtp.from_email or "").strip() or "kosta@qmltaxi.com"
    sender_name = (smtp.from_name or "QML Leasing Scoreboard").strip()
    effective_recipients = (
        parse_email_recipients(recipients)
        if recipients is not None and str(recipients).strip() != ""
        else cfg.get_scoreboard_recipient_list()
    )

    rendered = render_crm_scoreboard_email(
        period=period,
        as_of=as_of,
        sender_email=sender_email,
    )
    report_date = rendered["report_date"]
    recipients_csv = ", ".join(effective_recipients)

    def _log_fail(err_msg: str) -> dict:
        CrmDigestEmailLog.objects.create(
            digest_type=CrmDigestEmailLog.DigestType.SCOREBOARD,
            report_date=report_date,
            trigger_type=trigger_type,
            status=CrmDigestEmailLog.Status.FAILED,
            sender_email=sender_email,
            recipients=recipients_csv,
            subject=rendered["subject"][:255],
            summary_snapshot=rendered["summary_snapshot"],
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg, "report_date": report_date}

    if not effective_recipients:
        return _log_fail("No valid scoreboard recipient email addresses configured.")

    sa_info = smtp.get_service_account_info()
    if not sa_info or not isinstance(sa_info, dict):
        return _log_fail(
            "Google Service Account JSON is not configured in Settings -> Email Settings."
        )

    formatted_from = formataddr((sender_name, sender_email)) if sender_name else sender_email
    msg = EmailMultiAlternatives(
        subject=rendered["subject"],
        body=rendered["text_body"],
        from_email=formatted_from,
        to=effective_recipients,
    )
    msg.attach_alternative(rendered["html_body"], "text/html")

    try:
        send_mime_message_via_gmail_api(
            msg,
            service_account_info=sa_info,
            delegated_user=sender_email,
            timeout=20,
            max_retries=2,
        )
    except Exception as exc:  # noqa: BLE001
        err_text = str(exc)[:1000]
        if "BEGIN PRIVATE KEY" in err_text:
            err_text = "Invalid Service Account private key."
        logger.exception("Failed sending CRM Scoreboard email")
        _log_fail(err_text)
        return {"sent": False, "error": err_text, "report_date": report_date}

    CrmDigestEmailLog.objects.create(
        digest_type=CrmDigestEmailLog.DigestType.SCOREBOARD,
        report_date=report_date,
        trigger_type=trigger_type,
        status=CrmDigestEmailLog.Status.SENT,
        sender_email=sender_email,
        recipients=recipients_csv,
        subject=rendered["subject"][:255],
        summary_snapshot=rendered["summary_snapshot"],
        triggered_by=actor,
    )
    AuditLog.objects.create(
        actor=actor,
        module="crm",
        record_id=f"scoreboard:{report_date.isoformat()}",
        action="CRM_SCOREBOARD_EMAIL_SENT",
        diff_json={
            "report_date": report_date.isoformat(),
            "period": period,
            "trigger_type": trigger_type,
            "recipients": effective_recipients,
            "summary": rendered["summary_snapshot"],
        },
    )
    return {
        "sent": True,
        "report_date": report_date,
        "subject": rendered["subject"],
        "sender_email": sender_email,
        "recipients": effective_recipients,
        "summary_snapshot": rendered["summary_snapshot"],
    }


def run_scheduled_crm_scoreboard_email(
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """
    Evaluate CrmSettings scoreboard schedule (America/New_York) and send at most once
    per Eastern day at/after (scoreboard_send_hour_et, 30) ET on matching cadence day.
    """
    ref_now = now or timezone.now()
    now_et = to_eastern(ref_now)
    today_et = now_et.date()

    smtp = SmtpSettings.get_solo()
    cfg = CrmSettings.get_solo()

    is_daily = cfg.scoreboard_cadence == CrmSettings.ScoreboardCadence.DAILY_WEEKDAYS
    period = "1d" if is_daily else "7d"

    if not force:
        if not smtp.master_enabled:
            return {"status": "SKIPPED", "reason": "Master email switch is OFF."}
        if not cfg.scoreboard_email_enabled:
            return {"status": "SKIPPED", "reason": "Automated Scoreboard email is disabled."}
        weekday = today_et.weekday()
        if is_daily:
            if weekday >= 5:
                return {"status": "SKIPPED", "reason": "Scoreboard cadence is Mon–Fri."}
        else:
            if weekday != 4:
                return {"status": "SKIPPED", "reason": "Scoreboard cadence is Weekly (Fridays)."}
        send_hour = int(cfg.scoreboard_send_hour_et or 17)
        if (now_et.hour, now_et.minute) < (send_hour, 30):
            return {
                "status": "SKIPPED",
                "reason": f"Before scheduled window ({send_hour:02d}:30 ET).",
            }
        if cfg.last_scoreboard_sent_date is not None and cfg.last_scoreboard_sent_date >= today_et:
            return {
                "status": "SKIPPED",
                "reason": f"Scoreboard email already sent for {today_et.isoformat()}.",
            }

    if dry_run:
        recips = cfg.get_scoreboard_recipient_list()
        rendered = render_crm_scoreboard_email(period=period, as_of=today_et)
        return {
            "status": "DRY_RUN",
            "report_date": today_et,
            "period": period,
            "recipients": recips,
            "summary_snapshot": rendered["summary_snapshot"],
            "reason": f"Would send {period} scoreboard ({rendered['summary_snapshot']}) to {len(recips)} recipient(s).",
        }

    with transaction.atomic():
        locked_cfg = (
            CrmSettings.objects.select_for_update(skip_locked=True)
            .filter(pk=cfg.pk)
            .first()
        )
        if locked_cfg is None:
            return {"status": "SKIPPED", "reason": "CRM settings row locked by another worker."}
        if (
            not force
            and locked_cfg.last_scoreboard_sent_date is not None
            and locked_cfg.last_scoreboard_sent_date >= today_et
        ):
            return {
                "status": "SKIPPED",
                "reason": f"Scoreboard email already sent for {today_et.isoformat()}.",
            }

        res = send_crm_scoreboard_email(
            period=period,
            trigger_type=CrmDigestEmailLog.TriggerType.AUTO,
            actor=None,
            as_of=today_et,
        )
        if not res.get("sent"):
            return {
                "status": "FAILED",
                "report_date": today_et,
                "reason": res.get("error", "Send failed."),
            }

        locked_cfg.last_scoreboard_sent_date = today_et
        locked_cfg.save(update_fields=["last_scoreboard_sent_date", "updated_at"])

    return {
        "status": "SENT",
        "report_date": today_et,
        "period": period,
        "recipients": res["recipients"],
        "summary_snapshot": res["summary_snapshot"],
    }
