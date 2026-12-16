"""Driver Emailing service: audience resolution, SMTP batch delivery, daily cap, and scheduling."""

import html
import time
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import transaction
from django.utils import timezone

from apps.core.models import AuditLog
from apps.sms.models import (
    DriverEmailSettings,
    EmailCampaign,
    EmailRecipientLog,
)
from apps.sms.services import (
    clean_email,
    render_comms_template,
    resolve_audience_recipients,
)


def build_driver_email_html(
    plain_body: str,
    subject: str = "",
    from_display_name: str = "Queens Medallion Leasing",
) -> str:
    """Render an escaped, clean HTML alternative body matching the plain-text email."""
    paragraphs = []
    for block in (plain_body or "").replace("\r\n", "\n").split("\n\n"):
        escaped_lines = "<br>".join(html.escape(line) for line in block.split("\n"))
        if escaped_lines.strip():
            paragraphs.append(
                f'<p style="margin:0 0 14px 0;font-size:14px;line-height:1.55;color:#1e293b;">{escaped_lines}</p>'
            )
    body_html = "".join(paragraphs) or "<p></p>"
    footer = html.escape(from_display_name or "Queens Medallion Leasing")
    title = html.escape(subject or "Fleet Notice")
    return (
        "<!DOCTYPE html><html><body style=\"margin:0;padding:20px;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;\">"
        "<div style=\"max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;\">"
        f"<div style=\"background:#0f172a;color:#ffffff;padding:16px 22px;font-size:15px;font-weight:600;\">{title}</div>"
        f"<div style=\"padding:22px;\">{body_html}"
        f"<hr style=\"border:none;border-top:1px solid #e2e8f0;margin:20px 0 12px 0;\">"
        f"<p style=\"margin:0;font-size:12px;color:#64748b;\">{footer}</p>"
        "</div></div></body></html>"
    )


def get_emails_sent_last_24h() -> int:
    """Count driver emails successfully sent in the rolling 24-hour window."""
    cutoff = timezone.now() - timedelta(hours=24)
    return EmailRecipientLog.objects.filter(
        status=EmailRecipientLog.Status.SENT,
        sent_at__gte=cutoff,
    ).count()


def send_test_driver_email(to_email: str, *, actor=None) -> dict:
    """Send a single verification email using current DriverEmailSettings."""
    cleaned = clean_email(to_email)
    if not cleaned:
        return {"success": False, "error": "Enter a valid destination email address."}

    cfg = DriverEmailSettings.get_solo()
    subject = "Fleet 2.0 Driver Email Verification Test"
    plain_body = (
        "Hello,\n\n"
        "This is a test email from Fleet 2.0 Driver Communications confirming your "
        f"Google Workspace SMTP configuration ({cfg.from_header}).\n\n"
        f"Configured Daily Send Cap: {cfg.daily_send_cap}/24h · Batch Size: {cfg.batch_size}\n"
    )
    html_body = build_driver_email_html(
        plain_body,
        subject=subject,
        from_display_name=cfg.from_display_name,
    )

    try:
        connection = get_connection(fail_silently=False)
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_body,
            from_email=cfg.from_header,
            to=[cleaned],
            reply_to=[cfg.reply_to] if cfg.reply_to else None,
            connection=connection,
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
    except Exception as exc:
        return {"success": False, "error": f"{exc.__class__.__name__}: {str(exc)[:250]}"}

    if actor is not None:
        AuditLog.objects.create(
            actor=actor,
            module="sms",
            record_id="driver_email_settings",
            action="DRIVER_EMAIL_TEST_SENT",
            diff_json={"to_email": cleaned, "from_header": cfg.from_header},
        )
    return {"success": True, "error": ""}


def _build_email_recipient_logs(
    campaign: EmailCampaign,
    recipients: list[dict],
    missing_contact: list[dict] | None = None,
) -> tuple[list[EmailRecipientLog], int]:
    """Create unsaved EmailRecipientLog instances for sendable + skipped missing-email drivers."""
    logs: list[EmailRecipientLog] = []
    seen_emails: set[str] = set()
    skipped_count = 0

    for item in recipients or []:
        if not isinstance(item, dict):
            continue
        addr = clean_email(item.get("email"))
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        hack = (item.get("hack_license") or item.get("hack") or "").strip().upper()[:40]
        name = (item.get("full_name") or item.get("driver_name") or item.get("name") or "").strip()[:150]
        if not addr:
            logs.append(
                EmailRecipientLog(
                    campaign=campaign,
                    driver_hack=hack,
                    driver_name=name,
                    medallion_no=med,
                    email_address="",
                    status=EmailRecipientLog.Status.SKIPPED,
                    error_message="Missing or invalid email address",
                )
            )
            skipped_count += 1
            continue
        if addr in seen_emails:
            continue
        seen_emails.add(addr)
        logs.append(
            EmailRecipientLog(
                campaign=campaign,
                driver_hack=hack,
                driver_name=name,
                medallion_no=med,
                email_address=addr,
                rendered_subject=render_comms_template(campaign.subject, item)[:255],
                rendered_body=render_comms_template(campaign.body, item),
                status=EmailRecipientLog.Status.PENDING,
            )
        )

    for item in missing_contact or []:
        if not isinstance(item, dict):
            continue
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        hack = (item.get("hack_license") or item.get("hack") or "").strip().upper()[:40]
        name = (item.get("full_name") or item.get("driver_name") or item.get("name") or "").strip()[:150]
        logs.append(
            EmailRecipientLog(
                campaign=campaign,
                driver_hack=hack,
                driver_name=name,
                medallion_no=med,
                email_address="",
                status=EmailRecipientLog.Status.SKIPPED,
                error_message="Missing or invalid email address",
            )
        )
        skipped_count += 1

    return logs, skipped_count


def create_email_campaign(
    *,
    subject: str,
    body: str,
    label: str = "Driver Email Campaign",
    recipients: list[dict] | None = None,
    missing_contact: list[dict] | None = None,
    audience_spec: dict | None = None,
    scheduled_for=None,
    refresh_recipients_at_send: bool = True,
    created_by=None,
) -> EmailCampaign:
    """Persist a new queued or scheduled EmailCampaign + EmailRecipientLog rows."""
    now = timezone.now()
    is_scheduled = bool(scheduled_for and scheduled_for > now)
    spec = audience_spec if isinstance(audience_spec, dict) else {}

    initial_recipients = list(recipients or [])
    initial_missing = list(missing_contact or [])
    if is_scheduled and refresh_recipients_at_send and spec and not initial_recipients:
        resolved = resolve_audience_recipients(spec, channel="email")
        initial_recipients = resolved["recipients"]
        initial_missing = resolved["missing_contact"]

    with transaction.atomic():
        campaign = EmailCampaign.objects.create(
            label=(label or "").strip()[:150] or "Driver Email Campaign",
            subject=(subject or "").strip()[:255],
            body=(body or "").strip(),
            status=EmailCampaign.Status.SCHEDULED if is_scheduled else EmailCampaign.Status.QUEUED,
            scheduled_for=scheduled_for if is_scheduled else None,
            refresh_recipients_at_send=bool(refresh_recipients_at_send),
            audience_spec=spec,
            created_by=created_by,
        )
        log_objs, skipped_count = _build_email_recipient_logs(
            campaign,
            initial_recipients,
            missing_contact=initial_missing,
        )
        if log_objs:
            EmailRecipientLog.objects.bulk_create(log_objs)
        campaign.total_recipients = len(log_objs)
        campaign.skipped_count = skipped_count
        campaign.save(update_fields=["total_recipients", "skipped_count"])

        if created_by is not None:
            AuditLog.objects.create(
                actor=created_by,
                module="sms",
                record_id=str(campaign.pk),
                action=(
                    "EMAIL_CAMPAIGN_SCHEDULED"
                    if is_scheduled
                    else "EMAIL_CAMPAIGN_QUEUED"
                ),
                diff_json={
                    "label": campaign.label,
                    "subject": campaign.subject,
                    "total_recipients": campaign.total_recipients,
                    "skipped_count": campaign.skipped_count,
                    "scheduled_for": campaign.scheduled_for.isoformat()
                    if campaign.scheduled_for
                    else None,
                    "refresh_recipients_at_send": campaign.refresh_recipients_at_send,
                },
            )
    return campaign


def promote_due_scheduled_email_campaigns(campaign_id: int | None = None) -> int:
    """
    Promote SCHEDULED EmailCampaign rows whose scheduled_for <= now().
    When refresh_recipients_at_send=True and audience_spec is populated,
    rebuild PENDING/SKIPPED recipients dynamically from live pos_mirror + CrmContact.
    """
    now = timezone.now()
    due_qs = EmailCampaign.objects.filter(
        status=EmailCampaign.Status.SCHEDULED,
        scheduled_for__lte=now,
    ).order_by("scheduled_for", "id")
    if campaign_id is not None:
        due_qs = due_qs.filter(pk=campaign_id)

    due_ids = list(due_qs.values_list("pk", flat=True))
    promoted = 0
    for cid in due_ids:
        with transaction.atomic():
            campaign = EmailCampaign.objects.filter(pk=cid).first()
            if (
                campaign is None
                or campaign.status != EmailCampaign.Status.SCHEDULED
                or not campaign.scheduled_for
                or campaign.scheduled_for > timezone.now()
            ):
                continue

            if campaign.refresh_recipients_at_send and campaign.audience_spec:
                res = resolve_audience_recipients(campaign.audience_spec, channel="email")
                campaign.recipients.filter(
                    status__in=[
                        EmailRecipientLog.Status.PENDING,
                        EmailRecipientLog.Status.SKIPPED,
                    ]
                ).delete()
                log_objs, skipped_count = _build_email_recipient_logs(
                    campaign,
                    res["recipients"],
                    missing_contact=res["missing_contact"],
                )
                if log_objs:
                    EmailRecipientLog.objects.bulk_create(log_objs)
                campaign.recipients_refreshed_at = timezone.now()
                campaign.total_recipients = len(log_objs)
                campaign.skipped_count = skipped_count
                has_pending = any(
                    log.status == EmailRecipientLog.Status.PENDING for log in log_objs
                )
                if not has_pending:
                    campaign.status = EmailCampaign.Status.COMPLETED
                    campaign.completed_at = timezone.now()
                    campaign.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_recipients",
                            "skipped_count",
                            "completed_at",
                        ]
                    )
                else:
                    campaign.status = EmailCampaign.Status.QUEUED
                    campaign.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_recipients",
                            "skipped_count",
                        ]
                    )
            else:
                has_pending = campaign.recipients.filter(
                    status=EmailRecipientLog.Status.PENDING
                ).exists()
                if not has_pending:
                    campaign.status = EmailCampaign.Status.COMPLETED
                    campaign.completed_at = timezone.now()
                    campaign.save(update_fields=["status", "completed_at"])
                else:
                    campaign.status = EmailCampaign.Status.QUEUED
                    campaign.save(update_fields=["status"])
            promoted += 1
    return promoted


def process_email_queue(campaign_id: int | None = None, sleep_fn=time.sleep) -> dict:
    """
    Promote due scheduled EmailCampaign rows and dispatch pending recipients in batches
    over a reused SMTP connection while respecting Daily Send Cap and cancel requests.
    """
    promoted = promote_due_scheduled_email_campaigns(campaign_id=campaign_id)
    cfg = DriverEmailSettings.get_solo()

    if not cfg.is_enabled:
        return {
            "skipped": True,
            "reason": "Driver Email dispatch is disabled in Admin Settings.",
            "promoted": promoted,
            "campaigns_processed": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
            "cancelled": 0,
            "cap_reached": False,
        }

    remaining_cap = max(0, int(cfg.daily_send_cap) - get_emails_sent_last_24h())
    if remaining_cap <= 0:
        return {
            "skipped": False,
            "reason": f"Daily send cap ({cfg.daily_send_cap}) reached for rolling 24h window.",
            "promoted": promoted,
            "campaigns_processed": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
            "cancelled": 0,
            "cap_reached": True,
        }

    qs = EmailCampaign.objects.filter(
        status__in=[EmailCampaign.Status.QUEUED, EmailCampaign.Status.SENDING]
    ).order_by("created_at", "id")
    if campaign_id is not None:
        qs = qs.filter(pk=campaign_id)

    campaigns = list(qs)
    campaigns_processed = 0
    total_sent = 0
    total_failed = 0
    total_skipped = 0
    total_cancelled = 0
    cap_reached = False
    batch_size = max(1, int(cfg.batch_size or 25))
    pacing_seconds = cfg.pacing_seconds

    for campaign in campaigns:
        if remaining_cap <= 0:
            cap_reached = True
            break

        campaigns_processed += 1
        now = timezone.now()
        if campaign.status == EmailCampaign.Status.QUEUED:
            campaign.status = EmailCampaign.Status.SENDING
            campaign.started_at = campaign.started_at or now
            campaign.save(update_fields=["status", "started_at"])

        pending = list(
            campaign.recipients.filter(status=EmailRecipientLog.Status.PENDING).order_by("id")
        )
        cancelled_mid = False

        # Process up to remaining_cap in batches of batch_size with a reused connection per batch
        to_process = pending[:remaining_cap]
        if len(pending) > remaining_cap:
            cap_reached = True

        for chunk_start in range(0, len(to_process), batch_size):
            chunk = to_process[chunk_start : chunk_start + batch_size]
            connection = get_connection(fail_silently=False)
            opened = False
            try:
                connection.open()
                opened = True
            except Exception:
                # Let send() report exact SMTP connection failure cleanly per recipient or fall back
                opened = False

            try:
                for idx, rec in enumerate(chunk):
                    cancel_flag = (
                        EmailCampaign.objects.filter(pk=campaign.pk)
                        .values_list("cancel_requested", flat=True)
                        .first()
                    )
                    if cancel_flag:
                        rem_ids = [
                            r.pk
                            for r in campaign.recipients.filter(
                                status=EmailRecipientLog.Status.PENDING
                            )
                        ]
                        if rem_ids:
                            EmailRecipientLog.objects.filter(pk__in=rem_ids).update(
                                status=EmailRecipientLog.Status.CANCELLED
                            )
                            total_cancelled += len(rem_ids)
                        campaign.status = EmailCampaign.Status.CANCELLED
                        campaign.completed_at = timezone.now()
                        campaign.save(update_fields=["status", "completed_at"])
                        cancelled_mid = True
                        break

                    if not rec.email_address:
                        rec.status = EmailRecipientLog.Status.SKIPPED
                        rec.error_message = "Missing or invalid email address"
                        rec.save(update_fields=["status", "error_message"])
                        campaign.skipped_count += 1
                        total_skipped += 1
                        campaign.save(update_fields=["skipped_count"])
                        continue

                    try:
                        msg = EmailMultiAlternatives(
                            subject=rec.rendered_subject or campaign.subject,
                            body=rec.rendered_body or campaign.body,
                            from_email=cfg.from_header,
                            to=[rec.email_address],
                            reply_to=[cfg.reply_to] if cfg.reply_to else None,
                            connection=connection,
                        )
                        msg.attach_alternative(
                            build_driver_email_html(
                                rec.rendered_body or campaign.body,
                                subject=rec.rendered_subject or campaign.subject,
                                from_display_name=cfg.from_display_name,
                            ),
                            "text/html",
                        )
                        msg.send(fail_silently=False)

                        rec.status = EmailRecipientLog.Status.SENT
                        rec.sent_at = timezone.now()
                        rec.error_message = ""
                        rec.save(update_fields=["status", "sent_at", "error_message"])
                        campaign.sent_count += 1
                        total_sent += 1
                        remaining_cap -= 1
                        campaign.save(update_fields=["sent_count"])
                    except Exception as exc:
                        rec.status = EmailRecipientLog.Status.FAILED
                        rec.error_message = f"{exc.__class__.__name__}: {str(exc)}"[:350]
                        rec.save(update_fields=["status", "error_message"])
                        campaign.failed_count += 1
                        total_failed += 1
                        campaign.save(update_fields=["failed_count"])

                    if idx < len(chunk) - 1 and pacing_seconds > 0:
                        sleep_fn(pacing_seconds)
            finally:
                if opened:
                    try:
                        connection.close()
                    except Exception:
                        pass

            if cancelled_mid:
                break

        if not cancelled_mid:
            still_pending = campaign.recipients.filter(
                status=EmailRecipientLog.Status.PENDING
            ).exists()
            if not still_pending:
                campaign.status = EmailCampaign.Status.COMPLETED
                campaign.completed_at = timezone.now()
                campaign.save(update_fields=["status", "completed_at"])

    return {
        "skipped": False,
        "reason": (
            f"Daily send cap ({cfg.daily_send_cap}) reached; remaining emails paused cleanly."
            if cap_reached
            else ""
        ),
        "promoted": promoted,
        "campaigns_processed": campaigns_processed,
        "sent": total_sent,
        "failed": total_failed,
        "skipped_count": total_skipped,
        "cancelled": total_cancelled,
        "cap_reached": cap_reached,
    }
