"""Automated & on-demand executive email delivery for C-Suite Weekly Report & Driver Health."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time as dt_time, timedelta
from email.utils import formataddr

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today, format_est_datetime, to_eastern
from apps.csuite.models import CsuiteReportEmailConfig, CsuiteReportEmailLog
from apps.csuite.services import compute_csuite_snapshot
from apps.csuite.weekly_services import (
    build_driver_health_context,
    build_weekly_report_context,
    build_weekly_series,
)
from apps.notifications.models import SmtpSettings
from apps.notifications.services import send_mime_message_via_gmail_api

logger = logging.getLogger(__name__)

CSUITE_DASHBOARD_BASE_URL = "https://ops.qmlfleet2.com/ops/finance/csuite/"
DEFAULT_SUBJECT_TEMPLATE = (
    "QML Weekly Executive & Driver Health Report — Week {week_number} ({week_range})"
)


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


def _build_plain_text_body(
    *,
    week: dict,
    weekly_report: dict,
    driver_health: dict,
    include_weekly_report: bool,
    include_driver_health: bool,
    custom_intro: str,
    dashboard_url: str,
    sender_email: str,
) -> str:
    lines: list[str] = [
        f"Queens Medallion Leasing — Week {week['week_number']} "
        f"({week['week_start'].isoformat()} to {week['week_end'].isoformat()})",
        "",
    ]
    if custom_intro.strip():
        lines.extend([custom_intro.strip(), ""])

    if include_weekly_report and weekly_report.get("has_data"):
        w = weekly_report["week"]
        lines.extend(
            [
                "=== EXECUTIVE WEEKLY FINANCIAL BRIEF ===",
                f"Medallions Paid Out: {w['meds_paid_out']} / {w['current_medallions']}",
                f"Avg Lease Charged:   ${w['actual_lease_charged']:,.2f}",
                f"CC / Medallion:      ${w['cc_per_med']:,.2f}",
                f"Gross Income:        ${w['gross_income']:,.2f}",
                f"Total Loans:         ${w['loans']:,.2f}",
                f"Weekly Free Cash Flow: ${w['cash_flow']:,.2f}",
                f"Weekly Net Profit:     ${w['net_profit']:,.2f}",
                "",
            ]
        )

    if include_driver_health and driver_health.get("has_data"):
        m = driver_health["metrics"]
        lines.extend(
            [
                "=== DRIVER FINANCIAL HEALTH ===",
                f"Avg Total Fares / Wk:  ${m['total_fares']:,.2f}",
                f"Avg Lease Cost:        ${m['lease_cost']:,.2f}",
                f"Govt Fees+Tolls+Tix:   ${m['govt_fees_tolls_tickets']:,.2f}",
                f"Avg Driver Take-Home:  ${m['driver_net']:,.2f} ({m['driver_net_pct']:.2f}%)",
                "",
            ]
        )

    lines.extend(
        [
            f"View in Fleet 2.0: {dashboard_url}",
            f"Sent from: {sender_email}",
        ]
    )
    return "\n".join(lines)


def render_csuite_weekly_email(
    *,
    week_end: date | None = None,
    include_weekly_report: bool = True,
    include_driver_health: bool = True,
    custom_intro: str = "",
    subject_template: str = "",
    sender_email: str = "kosta@qmltaxi.com",
    as_of: date | None = None,
) -> dict:
    """Render combined (or single-section) HTML + plain-text executive weekly report email."""
    if not include_weekly_report and not include_driver_health:
        raise ValueError("Select at least one report to render.")

    today = as_of or eastern_today()
    snap = compute_csuite_snapshot(as_of=today)
    wr = (
        build_weekly_report_context(week_end=week_end, as_of=today, snapshot=snap)
        if include_weekly_report
        else {"has_data": False, "week": None}
    )
    dh = (
        build_driver_health_context(week_end=week_end, as_of=today, snapshot=snap)
        if include_driver_health
        else {"has_data": False, "week": None}
    )

    week = wr.get("week") or dh.get("week")
    if week is None:
        raise ValueError("No weekly C-Suite report data is available.")

    week_range = (
        f"{week['week_start'].strftime('%b %d')}–{week['week_end'].strftime('%b %d, %Y')}"
    )
    tpl = (subject_template or DEFAULT_SUBJECT_TEMPLATE).strip() or DEFAULT_SUBJECT_TEMPLATE
    fmt_vars = {
        "week_number": week["week_number"],
        "week_start": week["week_start"].isoformat(),
        "week_end": week["week_end"].isoformat(),
        "week_range": week_range,
    }
    try:
        subject = tpl.format(**fmt_vars)
    except (KeyError, ValueError, IndexError):
        subject = DEFAULT_SUBJECT_TEMPLATE.format(**fmt_vars)

    dashboard_url = (
        f"{CSUITE_DASHBOARD_BASE_URL}?tab=weekly_report&week_end={week['week_end'].isoformat()}"
    )
    included_labels: list[str] = []
    if include_weekly_report and wr.get("has_data"):
        included_labels.append("Executive Brief")
    if include_driver_health and dh.get("has_data"):
        included_labels.append("Driver Health")

    generated_at = format_est_datetime(timezone.now())
    html_body = render_to_string(
        "csuite/emails/weekly_executive_email.html",
        {
            "subject": subject,
            "week": week,
            "weekly_report": wr,
            "driver_health": dh,
            "include_weekly_report": bool(include_weekly_report and wr.get("has_data")),
            "include_driver_health": bool(include_driver_health and dh.get("has_data")),
            "custom_intro": (custom_intro or "").strip(),
            "dashboard_url": dashboard_url,
            "sender_email": sender_email,
            "generated_at": generated_at,
        },
    )
    text_body = _build_plain_text_body(
        week=week,
        weekly_report=wr,
        driver_health=dh,
        include_weekly_report=include_weekly_report,
        include_driver_health=include_driver_health,
        custom_intro=custom_intro or "",
        dashboard_url=dashboard_url,
        sender_email=sender_email,
    )

    return {
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "week": week,
        "included_reports": " + ".join(included_labels) or "Weekly Report",
    }


def send_csuite_weekly_report_email(
    *,
    week_end: date | None = None,
    recipients: str | list[str] | None = None,
    sender_email: str | None = None,
    sender_name: str | None = None,
    include_weekly_report: bool | None = None,
    include_driver_health: bool | None = None,
    custom_intro: str | None = None,
    subject_template: str | None = None,
    trigger_type: str = CsuiteReportEmailLog.TriggerType.MANUAL,
    actor=None,
    as_of: date | None = None,
) -> dict:
    """Render and send the C-Suite weekly executive / driver health email via Gmail REST API."""
    email_cfg = CsuiteReportEmailConfig.get_solo()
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
    inc_wr = (
        email_cfg.include_weekly_report
        if include_weekly_report is None
        else bool(include_weekly_report)
    )
    inc_dh = (
        email_cfg.include_driver_health
        if include_driver_health is None
        else bool(include_driver_health)
    )
    eff_intro = email_cfg.custom_intro if custom_intro is None else custom_intro
    eff_subj_tpl = (
        email_cfg.subject_template if subject_template is None else subject_template
    )

    try:
        rendered = render_csuite_weekly_email(
            week_end=week_end,
            include_weekly_report=inc_wr,
            include_driver_health=inc_dh,
            custom_intro=eff_intro,
            subject_template=eff_subj_tpl,
            sender_email=effective_sender,
            as_of=as_of,
        )
    except ValueError as exc:
        err_msg = str(exc)
        CsuiteReportEmailLog.objects.create(
            week_end=week_end,
            week_number=0,
            trigger_type=trigger_type,
            status=CsuiteReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients=", ".join(effective_recipients),
            subject="",
            included_reports="",
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg}

    week = rendered["week"]
    recipients_csv = ", ".join(effective_recipients)

    if not effective_recipients:
        err_msg = "No valid executive recipient email addresses configured."
        CsuiteReportEmailLog.objects.create(
            week_end=week["week_end"],
            week_number=week["week_number"],
            trigger_type=trigger_type,
            status=CsuiteReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients="",
            subject=rendered["subject"][:255],
            included_reports=rendered["included_reports"],
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg, "week": week}

    try:
        validate_email(effective_sender)
    except ValidationError:
        err_msg = f"Invalid sender email address: {effective_sender}"
        CsuiteReportEmailLog.objects.create(
            week_end=week["week_end"],
            week_number=week["week_number"],
            trigger_type=trigger_type,
            status=CsuiteReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients=recipients_csv,
            subject=rendered["subject"][:255],
            included_reports=rendered["included_reports"],
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg, "week": week}

    sa_info = smtp.get_service_account_info()
    if not sa_info or not isinstance(sa_info, dict):
        err_msg = (
            "Google Service Account JSON is not configured in Settings -> Email Settings."
        )
        CsuiteReportEmailLog.objects.create(
            week_end=week["week_end"],
            week_number=week["week_number"],
            trigger_type=trigger_type,
            status=CsuiteReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients=recipients_csv,
            subject=rendered["subject"][:255],
            included_reports=rendered["included_reports"],
            error_message=err_msg,
            triggered_by=actor,
        )
        return {"sent": False, "error": err_msg, "week": week}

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
        logger.exception("Failed sending C-Suite weekly executive email")
        CsuiteReportEmailLog.objects.create(
            week_end=week["week_end"],
            week_number=week["week_number"],
            trigger_type=trigger_type,
            status=CsuiteReportEmailLog.Status.FAILED,
            sender_email=effective_sender,
            recipients=recipients_csv,
            subject=rendered["subject"][:255],
            included_reports=rendered["included_reports"],
            error_message=err_text,
            triggered_by=actor,
        )
        AuditLog.objects.create(
            actor=actor,
            module="csuite",
            record_id=f"week_{week['week_end'].isoformat()}",
            action="CSUITE_WEEKLY_EMAIL_FAILED",
            diff_json={
                "trigger_type": trigger_type,
                "sender_email": effective_sender,
                "recipients": effective_recipients,
                "error": err_text[:400],
            },
        )
        return {"sent": False, "error": err_text, "week": week}

    CsuiteReportEmailLog.objects.create(
        week_end=week["week_end"],
        week_number=week["week_number"],
        trigger_type=trigger_type,
        status=CsuiteReportEmailLog.Status.SENT,
        sender_email=effective_sender,
        recipients=recipients_csv,
        subject=rendered["subject"][:255],
        included_reports=rendered["included_reports"],
        triggered_by=actor,
    )
    AuditLog.objects.create(
        actor=actor,
        module="csuite",
        record_id=f"week_{week['week_end'].isoformat()}",
        action="CSUITE_WEEKLY_EMAIL_SENT",
        diff_json={
            "week_end": week["week_end"].isoformat(),
            "week_number": int(week["week_number"]),
            "trigger_type": trigger_type,
            "sender_email": effective_sender,
            "recipients": effective_recipients,
            "included_reports": rendered["included_reports"],
        },
    )
    return {
        "sent": True,
        "week": week,
        "subject": rendered["subject"],
        "sender_email": effective_sender,
        "recipients": effective_recipients,
        "included_reports": rendered["included_reports"],
    }


def run_scheduled_csuite_weekly_email(
    *,
    dry_run: bool = False,
    force: bool = False,
    week_end: date | None = None,
    now: datetime | None = None,
) -> dict:
    """
    Evaluate CsuiteReportEmailConfig schedule (in America/New_York) and send the latest
    completed weekly report packet at most once per `week_end`.
    """
    now_utc = now or timezone.now()
    now_est = to_eastern(now_utc)
    today_est = now_est.date()

    smtp = SmtpSettings.get_solo()
    email_cfg = CsuiteReportEmailConfig.get_solo()

    if not force:
        if not smtp.master_enabled:
            return {"status": "SKIPPED", "reason": "Master email switch is OFF."}
        if not email_cfg.is_enabled:
            return {"status": "SKIPPED", "reason": "Automated C-Suite report emails are disabled."}

        monday_this_week = today_est - timedelta(days=today_est.weekday())
        sched_date = monday_this_week + timedelta(days=int(email_cfg.send_day_of_week))
        sched_dt = datetime.combine(
            sched_date,
            dt_time(hour=int(email_cfg.send_hour_est), minute=0),
            tzinfo=now_est.tzinfo,
        )
        if now_est < sched_dt:
            return {
                "status": "SKIPPED",
                "reason": (
                    f"Before scheduled window ({email_cfg.get_send_day_of_week_display()} "
                    f"{email_cfg.send_hour_est:02d}:00 EST)."
                ),
            }

    series = build_weekly_series(as_of=today_est)
    all_rows = series["all_rows"]
    if week_end is not None:
        target_week = next((r for r in all_rows if r["week_end"] == week_end), None)
    else:
        completed = [
            r for r in all_rows if (not r["is_in_progress"]) and r["meds_paid_out"] > 0
        ]
        target_week = completed[-1] if completed else None

    if target_week is None:
        return {"status": "SKIPPED", "reason": "No completed C-Suite week available."}

    if email_cfg.require_locked_week and not force and not target_week["is_locked"]:
        return {
            "status": "SKIPPED",
            "reason": f"Waiting for Week {target_week['week_number']} ({target_week['week_end']}) to lock.",
        }

    if dry_run:
        if (
            not force
            and email_cfg.last_sent_week_end is not None
            and email_cfg.last_sent_week_end >= target_week["week_end"]
        ):
            return {
                "status": "SKIPPED",
                "reason": f"Week {target_week['week_end']} already sent.",
            }
        return {
            "status": "DRY_RUN",
            "week_end": target_week["week_end"],
            "week_number": target_week["week_number"],
            "sender_email": email_cfg.sender_email,
            "recipients": email_cfg.get_recipient_list(),
            "reason": (
                f"Would send Week {target_week['week_number']} ({target_week['week_end']}) "
                f"from {email_cfg.sender_email} to {len(email_cfg.get_recipient_list())} recipient(s)."
            ),
        }

    with transaction.atomic():
        locked_cfg = CsuiteReportEmailConfig.objects.select_for_update(
            skip_locked=True
        ).filter(pk=email_cfg.pk).first()
        if locked_cfg is None:
            return {"status": "SKIPPED", "reason": "Email config row locked by another worker."}

        if (
            not force
            and locked_cfg.last_sent_week_end is not None
            and locked_cfg.last_sent_week_end >= target_week["week_end"]
        ):
            return {
                "status": "SKIPPED",
                "reason": f"Week {target_week['week_end']} already sent.",
            }

        res = send_csuite_weekly_report_email(
            week_end=target_week["week_end"],
            trigger_type=CsuiteReportEmailLog.TriggerType.AUTO,
            actor=None,
            as_of=today_est,
        )
        if not res.get("sent"):
            return {
                "status": "FAILED",
                "week_end": target_week["week_end"],
                "week_number": target_week["week_number"],
                "reason": res.get("error", "Send failed."),
            }

        locked_cfg.last_sent_week_end = target_week["week_end"]
        locked_cfg.last_sent_at = now_utc
        locked_cfg.save(update_fields=["last_sent_week_end", "last_sent_at", "updated_at"])

    return {
        "status": "SENT",
        "week_end": target_week["week_end"],
        "week_number": target_week["week_number"],
        "sender_email": res["sender_email"],
        "recipients": res["recipients"],
        "included_reports": res["included_reports"],
    }
