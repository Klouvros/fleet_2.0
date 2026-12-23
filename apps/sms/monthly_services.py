"""Monthly day(s)-of-month + Eastern Time outreach automations (SMS/MMS & Driver Email) with reusable extra contacts."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, time as dt_time

from django.db import transaction
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.sms.email_services import (
    clone_inline_image_file,
    create_email_campaign,
    get_emails_sent_last_24h,
)
from apps.sms.models import (
    MAX_SMS_LENGTH,
    DriverEmailSettings,
    EmailCampaign,
    JustCallSettings,
    MonthlyOutreachRule,
    OutreachContact,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMessageLog,
    normalize_days_of_month,
)
from apps.sms.services import (
    clean_email,
    clean_phone,
    compute_sms_body_hash,
    estimate_sms_segments,
    get_sms_segments_sent_today,
    render_comms_template,
    resolve_audience_recipients,
    sanitize_sms_gsm7,
)

DRIVER_ONLY_MERGE_TAG_PATTERN = re.compile(
    r"\{(MEDALLION|HACK|LEASE_TYPE|INSPECTION|MILERUN|STATE_INSPECTION)\}",
    re.IGNORECASE,
)


def effective_days_for_month(year: int, month: int, days_of_month: list[int]) -> set[int]:
    """
    Clamp each configured day (1..31) to the last calendar day of (year, month).
    For example, [1, 15, 31] in February 2027 (28 days) yields {1, 15, 28}.
    """
    last_day = calendar.monthrange(year, month)[1]
    return {min(d, last_day) for d in normalize_days_of_month(days_of_month)}


def is_rule_matching_date(rule: MonthlyOutreachRule, target_date: date) -> bool:
    """Return True if target_date matches one of the rule's effective days of the month."""
    return target_date.day in effective_days_for_month(
        target_date.year,
        target_date.month,
        rule.normalized_days,
    )


def apply_past_time_save_guard(
    rule: MonthlyOutreachRule,
    *,
    now: datetime | None = None,
) -> bool:
    """
    Guard against accidental immediate firing when creating, editing, or re-activating
    a rule whose scheduled time for today has already passed in America/New_York.

    - If today is an effective day AND now_ny.time() >= rule.trigger_time:
      stamp last_*_triggered_date = today_ny so the worker waits until the next scheduled date.
      Returns True when today's window was already past and stamped.
    - If today is an effective day AND now_ny.time() < rule.trigger_time:
      clear any prior guard stamp for today if the rule has not actually sent today.
      Returns False.
    """
    if not rule.is_active or not rule.normalized_days or not rule.trigger_time:
        return False

    now_ny = to_eastern(now if now is not None else timezone.now())
    today_ny = now_ny.date()
    if not is_rule_matching_date(rule, today_ny):
        return False

    update_fields: list[str] = []
    if now_ny.time() >= rule.trigger_time:
        if rule.uses_sms and rule.last_sms_triggered_date != today_ny:
            rule.last_sms_triggered_date = today_ny
            update_fields.append("last_sms_triggered_date")
        if rule.uses_email and rule.last_email_triggered_date != today_ny:
            rule.last_email_triggered_date = today_ny
            update_fields.append("last_email_triggered_date")
        if update_fields:
            rule.save(update_fields=update_fields)
        return True

    # Scheduled time is still in the future today: clear any non-run guard stamp
    if rule.uses_sms and rule.last_sms_triggered_date == today_ny:
        ran_today = bool(
            rule.last_sms_run_at and to_eastern(rule.last_sms_run_at).date() == today_ny
        )
        if not ran_today:
            rule.last_sms_triggered_date = None
            update_fields.append("last_sms_triggered_date")
    if rule.uses_email and rule.last_email_triggered_date == today_ny:
        ran_today = bool(
            rule.last_email_run_at and to_eastern(rule.last_email_run_at).date() == today_ny
        )
        if not ran_today:
            rule.last_email_triggered_date = None
            update_fields.append("last_email_triggered_date")
    if update_fields:
        rule.save(update_fields=update_fields)
    return False


def compute_next_monthly_run_et(
    rule: MonthlyOutreachRule,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """Compute the next scheduled Eastern Time datetime for an active/configured monthly rule."""
    days = rule.normalized_days
    if not days or not rule.trigger_time:
        return None

    now_ny = to_eastern(now if now is not None else timezone.now())
    today_ny = now_ny.date()

    sms_done_today = (not rule.uses_sms) or (rule.last_sms_triggered_date == today_ny)
    email_done_today = (not rule.uses_email) or (rule.last_email_triggered_date == today_ny)
    all_done_today = sms_done_today and email_done_today

    year = today_ny.year
    month = today_ny.month
    for offset in range(14):
        m_total = (year * 12 + (month - 1)) + offset
        cand_year = m_total // 12
        cand_month = (m_total % 12) + 1
        eff_days = sorted(effective_days_for_month(cand_year, cand_month, days))
        for d in eff_days:
            cand_date = date(cand_year, cand_month, d)
            if cand_date < today_ny:
                continue
            if cand_date == today_ny and all_done_today:
                continue
            return datetime(
                cand_date.year,
                cand_date.month,
                cand_date.day,
                rule.trigger_time.hour,
                rule.trigger_time.minute,
                rule.trigger_time.second,
                tzinfo=EASTERN_TZ,
            )
    return None


def _contact_to_recipient_row(contact: OutreachContact) -> dict:
    full_name = (contact.name or "").strip() or "Contact"
    first_name = full_name.split()[0] if full_name else "Contact"
    phone_clean = clean_phone(contact.phone)
    email_clean = clean_email(contact.email)
    return {
        "medallion": "",
        "medallion_no": "",
        "hack": "",
        "hack_license": "",
        "name": first_name,
        "first_name": first_name,
        "full_name": full_name,
        "phone": phone_clean,
        "raw_phone": (contact.phone or "").strip(),
        "email": email_clean,
        "raw_email": (contact.email or "").strip(),
        "email_source": "extra_contact" if email_clean else "",
        "status_id": None,
        "role_label": (contact.role_label or "").strip() or "Management",
        "lease_type": "",
        "lease_type_txt": "",
        "is_wav": False,
        "inspection": "",
        "milerun": "",
        "state_inspection": "",
        "is_extra_contact": True,
        "extra_contact_id": contact.pk,
    }


def resolve_monthly_rule_recipients(
    rule: MonthlyOutreachRule,
    *,
    channel: str = "sms",
    today: date | None = None,
) -> dict:
    """
    Resolve combined live fleet segment + active reusable OutreachContact extras
    for a MonthlyOutreachRule on a given channel ("sms" or "email").
    Extra/boss contacts are placed first so Dry-Run Preview highlights them clearly,
    and deduplicated against fleet phone/email addresses.
    """
    channel_norm = (channel or "sms").strip().lower()
    spec = rule.audience_spec if isinstance(rule.audience_spec, dict) else {}
    mode = (spec.get("mode") or "none").strip().lower()

    fleet_recipients: list[dict] = []
    fleet_missing: list[dict] = []
    collapsed_dups = 0
    if mode != "none":
        res = resolve_audience_recipients(
            spec,
            channel=channel_norm,
            today=today,
            dedupe_by_phone=rule.dedupe_by_phone,
        )
        for row in res["recipients"]:
            copied = dict(row)
            copied["is_extra_contact"] = False
            fleet_recipients.append(copied)
        for row in res["missing_contact"]:
            copied = dict(row)
            copied["is_extra_contact"] = False
            fleet_missing.append(copied)
        collapsed_dups = int(res.get("collapsed_duplicate_phones", 0))

    active_extras = list(rule.extra_contacts.filter(is_active=True).order_by("name", "id"))
    extra_recipients: list[dict] = []
    extra_missing: list[dict] = []
    seen_contacts: set = set()

    for contact in active_extras:
        row = _contact_to_recipient_row(contact)
        if channel_norm == "email":
            addr = row["email"]
            if not addr:
                extra_missing.append(row)
                continue
            if addr in seen_contacts:
                continue
            seen_contacts.add(addr)
            extra_recipients.append(row)
        else:
            phone = row["phone"]
            if not phone:
                extra_missing.append(row)
                continue
            if phone in seen_contacts:
                collapsed_dups += 1
                continue
            seen_contacts.add(phone)
            extra_recipients.append(row)

    # Append fleet recipients while deduplicating against already-included extra contacts
    deduped_fleet: list[dict] = []
    for row in fleet_recipients:
        if channel_norm == "email":
            addr = (row.get("email") or "").strip().lower()
            if addr in seen_contacts:
                continue
            seen_contacts.add(addr)
            deduped_fleet.append(row)
        else:
            phone = (row.get("phone") or "").strip()
            if rule.dedupe_by_phone and phone in seen_contacts:
                collapsed_dups += 1
                continue
            seen_contacts.add(phone)
            deduped_fleet.append(row)

    combined = extra_recipients + deduped_fleet
    missing = extra_missing + fleet_missing
    return {
        "recipients": combined,
        "missing_contact": missing,
        "extra_count": len(extra_recipients),
        "fleet_count": len(deduped_fleet),
        "total_matched": len(combined),
        "collapsed_duplicate_phones": collapsed_dups,
    }


def _monthly_sms_dedup_key(today_ny: date, rule_id: int, phone: str) -> str:
    return f"MONTHLY|{today_ny.isoformat()}|rule:{rule_id}|{phone or 'NO_PHONE'}"


def preview_monthly_outreach_rule(
    rule: MonthlyOutreachRule,
    *,
    today: date | None = None,
) -> dict:
    """Dry-run evaluation of a MonthlyOutreachRule across its configured channel(s)."""
    today_ny = today or eastern_today()
    today_prefix = f"MONTHLY|{today_ny.isoformat()}|rule:{rule.pk}|"
    jc_cfg = JustCallSettings.get_solo()
    email_cfg = DriverEmailSettings.get_solo()

    sms_preview = None
    if rule.uses_sms:
        res = resolve_monthly_rule_recipients(rule, channel="sms", today=today_ny)
        sent_keys = set(
            SmsMessageLog.objects.filter(
                dedup_key__startswith=today_prefix,
                status=SmsMessageLog.Status.SENT,
            ).values_list("dedup_key", flat=True)
        )
        has_mms = bool(rule.media_urls)
        rows: list[dict] = []
        est_segments = 0
        sendable_count = 0
        for item in res["recipients"]:
            rendered = sanitize_sms_gsm7(
                render_comms_template(rule.sms_body, item)
            ).strip()[:MAX_SMS_LENGTH]
            dkey = _monthly_sms_dedup_key(today_ny, rule.pk, item["phone"])
            already_sent = dkey in sent_keys
            segs = estimate_sms_segments(rendered, has_mms=has_mms)["segments"] or 1
            if not already_sent:
                est_segments += segs
                sendable_count += 1
            rows.append(
                {
                    "is_extra_contact": bool(item.get("is_extra_contact")),
                    "medallion": item.get("medallion", ""),
                    "driver_name": item.get("full_name", ""),
                    "role_label": item.get("role_label", ""),
                    "phone": item.get("phone", ""),
                    "already_sent": already_sent,
                    "missing_contact": False,
                    "rendered_body": rendered,
                    "segments": segs,
                }
            )
        for item in res["missing_contact"]:
            rows.append(
                {
                    "is_extra_contact": bool(item.get("is_extra_contact")),
                    "medallion": item.get("medallion", ""),
                    "driver_name": item.get("full_name", ""),
                    "role_label": item.get("role_label", ""),
                    "phone": "",
                    "already_sent": False,
                    "missing_contact": True,
                    "rendered_body": "",
                    "segments": 0,
                }
            )
        used_today = get_sms_segments_sent_today(today=today_ny)
        max_per_job = int(jc_cfg.max_segments_per_job or 1200)
        daily_cap = int(jc_cfg.daily_segment_cap or 1500)
        sms_preview = {
            "rows": rows,
            "total_matched": res["total_matched"],
            "extra_count": res["extra_count"],
            "fleet_count": res["fleet_count"],
            "missing_count": len(res["missing_contact"]),
            "sendable_count": sendable_count,
            "estimated_segments": est_segments,
            "max_segments_per_job": max_per_job,
            "daily_segment_cap": daily_cap,
            "used_today": used_today,
            "exceeds_job_cap": est_segments > max_per_job,
            "exceeds_daily_cap": (used_today + est_segments) > daily_cap,
            "has_driver_only_tags_for_extras": bool(
                res["extra_count"] > 0
                and DRIVER_ONLY_MERGE_TAG_PATTERN.search(rule.sms_body or "")
            ),
        }

    email_preview = None
    if rule.uses_email:
        res = resolve_monthly_rule_recipients(rule, channel="email", today=today_ny)
        rows = []
        for item in res["recipients"]:
            rendered_subj = render_comms_template(rule.email_subject, item)[:255]
            rendered_body = render_comms_template(rule.email_body, item)
            rows.append(
                {
                    "is_extra_contact": bool(item.get("is_extra_contact")),
                    "medallion": item.get("medallion", ""),
                    "driver_name": item.get("full_name", ""),
                    "role_label": item.get("role_label", ""),
                    "email": item.get("email", ""),
                    "missing_contact": False,
                    "rendered_subject": rendered_subj,
                    "rendered_body": rendered_body,
                }
            )
        for item in res["missing_contact"]:
            rows.append(
                {
                    "is_extra_contact": bool(item.get("is_extra_contact")),
                    "medallion": item.get("medallion", ""),
                    "driver_name": item.get("full_name", ""),
                    "role_label": item.get("role_label", ""),
                    "email": "",
                    "missing_contact": True,
                    "rendered_subject": "",
                    "rendered_body": "",
                }
            )
        sent_24h = get_emails_sent_last_24h()
        daily_email_cap = int(email_cfg.daily_send_cap or 1500)
        email_preview = {
            "rows": rows,
            "total_matched": res["total_matched"],
            "extra_count": res["extra_count"],
            "fleet_count": res["fleet_count"],
            "missing_count": len(res["missing_contact"]),
            "sendable_count": res["total_matched"],
            "sent_last_24h": sent_24h,
            "daily_send_cap": daily_email_cap,
            "exceeds_email_cap": (sent_24h + res["total_matched"]) > daily_email_cap,
            "has_driver_only_tags_for_extras": bool(
                res["extra_count"] > 0
                and DRIVER_ONLY_MERGE_TAG_PATTERN.search(
                    f"{rule.email_subject or ''} {rule.email_body or ''}"
                )
            ),
        }

    return {
        "rule": rule,
        "today_ny": today_ny,
        "next_run_et": compute_next_monthly_run_et(rule),
        "sms": sms_preview,
        "email": email_preview,
    }


def enqueue_due_monthly_sms_rules(
    *,
    now: datetime | None = None,
    rule_id: int | None = None,
    force: bool = False,
    actor=None,
) -> dict:
    """
    Evaluate active MonthlyOutreachRule rows targeting SMS (SMS or BOTH) and enqueue
    a standard SmsBatchJob (source=AUTO, status=QUEUED) for each due rule.
    Called automatically by process_sms_queue() every 30s with minimal idle overhead.
    """
    config = JustCallSettings.get_solo()
    if not config.is_enabled:
        return {
            "skipped": True,
            "reason": "JustCall SMS dispatch is disabled in Admin Settings.",
            "enqueued_rules": 0,
            "jobs": [],
        }
    if not config.is_configured:
        return {
            "skipped": True,
            "reason": "JustCall API credentials are not configured.",
            "enqueued_rules": 0,
            "jobs": [],
        }

    now_utc = now if now is not None else timezone.now()
    now_ny = to_eastern(now_utc)
    today_ny = now_ny.date()

    qs = MonthlyOutreachRule.objects.filter(
        channel__in=[
            MonthlyOutreachRule.Channel.SMS,
            MonthlyOutreachRule.Channel.BOTH,
        ]
    )
    if not force:
        qs = qs.filter(is_active=True)
    if rule_id is not None:
        qs = qs.filter(pk=rule_id)

    candidates = list(qs.order_by("id"))
    due_ids: list[int] = []
    for r in candidates:
        if not (r.sms_body or "").strip():
            continue
        if force:
            due_ids.append(r.pk)
            continue
        if r.last_sms_triggered_date == today_ny:
            continue
        if is_rule_matching_date(r, today_ny) and now_ny.time() >= r.trigger_time:
            due_ids.append(r.pk)

    if not due_ids:
        return {
            "skipped": False,
            "reason": "",
            "enqueued_rules": 0,
            "jobs": [],
        }

    created_jobs: list[SmsBatchJob] = []
    for rid in due_ids:
        with transaction.atomic():
            rule = (
                MonthlyOutreachRule.objects.select_for_update(skip_locked=True)
                .filter(pk=rid)
                .first()
            )
            if rule is None:
                continue
            if not force:
                if not rule.is_active or rule.last_sms_triggered_date == today_ny:
                    continue
                if not (is_rule_matching_date(rule, today_ny) and now_ny.time() >= rule.trigger_time):
                    continue

            res = resolve_monthly_rule_recipients(rule, channel="sms", today=today_ny)
            has_mms = bool(rule.media_urls)
            rec_objs: list[SmsBatchRecipient] = []
            est_segs = 0
            for item in res["recipients"]:
                rendered = sanitize_sms_gsm7(
                    render_comms_template(rule.sms_body, item)
                ).strip()[:MAX_SMS_LENGTH]
                segs = estimate_sms_segments(rendered, has_mms=has_mms)["segments"] or 1
                est_segs += segs
                rec_objs.append(
                    SmsBatchRecipient(
                        medallion_no=item.get("medallion", "")[:20],
                        hack_license=item.get("hack_license", "")[:40],
                        driver_name=item.get("full_name", "")[:150],
                        phone=item["phone"],
                        rendered_body=rendered,
                        body_hash=compute_sms_body_hash(rendered),
                        segment_count=segs,
                        media_urls=rule.media_urls,
                        dedup_key=_monthly_sms_dedup_key(today_ny, rule.pk, item["phone"]),
                    )
                )

            job_label = f"Monthly: {rule.title}"[:150]
            job = SmsBatchJob.objects.create(
                label=job_label,
                source=SmsBatchJob.Source.AUTO,
                message_template=rule.sms_body,
                media_urls=rule.media_urls,
                dedupe_by_phone=rule.dedupe_by_phone,
                audience_spec=rule.audience_spec,
                status=(
                    SmsBatchJob.Status.QUEUED
                    if rec_objs
                    else SmsBatchJob.Status.COMPLETED
                ),
                finished_at=now_utc if not rec_objs else None,
                total_count=len(rec_objs),
                estimated_segments=est_segs,
                created_by=actor,
            )
            if rec_objs:
                for rec in rec_objs:
                    rec.job = job
                SmsBatchRecipient.objects.bulk_create(rec_objs)

            rule.last_sms_triggered_date = today_ny
            rule.last_sms_run_at = now_utc
            rule.last_sms_job = job
            rule.save(
                update_fields=[
                    "last_sms_triggered_date",
                    "last_sms_run_at",
                    "last_sms_job",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=actor,
                module="sms",
                record_id=str(rule.pk),
                action="SMS_MONTHLY_RULE_ENQUEUED",
                diff_json={
                    "title": rule.title,
                    "batch_job_id": job.pk,
                    "trigger_date": today_ny.isoformat(),
                    "forced": bool(force),
                    "total_count": job.total_count,
                    "extra_count": res["extra_count"],
                    "fleet_count": res["fleet_count"],
                    "estimated_segments": est_segs,
                },
            )
            created_jobs.append(job)

    return {
        "skipped": False,
        "reason": "",
        "enqueued_rules": len(created_jobs),
        "jobs": created_jobs,
    }


def enqueue_due_monthly_email_rules(
    *,
    now: datetime | None = None,
    rule_id: int | None = None,
    force: bool = False,
    actor=None,
) -> dict:
    """
    Evaluate active MonthlyOutreachRule rows targeting Email (EMAIL or BOTH) and enqueue
    a standard EmailCampaign (status=QUEUED) for each due rule.
    Called automatically by process_email_queue() every 30s with minimal idle overhead.
    """
    cfg = DriverEmailSettings.get_solo()
    if not cfg.is_enabled:
        return {
            "skipped": True,
            "reason": "Driver Email dispatch is disabled in Admin Settings.",
            "enqueued_rules": 0,
            "campaigns": [],
        }
    if not cfg.is_delivery_ready:
        return {
            "skipped": True,
            "reason": "Google Service Account credentials for Driver Email are not configured.",
            "enqueued_rules": 0,
            "campaigns": [],
        }

    now_utc = now if now is not None else timezone.now()
    now_ny = to_eastern(now_utc)
    today_ny = now_ny.date()

    qs = MonthlyOutreachRule.objects.filter(
        channel__in=[
            MonthlyOutreachRule.Channel.EMAIL,
            MonthlyOutreachRule.Channel.BOTH,
        ]
    )
    if not force:
        qs = qs.filter(is_active=True)
    if rule_id is not None:
        qs = qs.filter(pk=rule_id)

    candidates = list(qs.order_by("id"))
    due_ids: list[int] = []
    for r in candidates:
        if not (r.email_subject or "").strip() or not (r.email_body or "").strip():
            continue
        if force:
            due_ids.append(r.pk)
            continue
        if r.last_email_triggered_date == today_ny:
            continue
        if is_rule_matching_date(r, today_ny) and now_ny.time() >= r.trigger_time:
            due_ids.append(r.pk)

    if not due_ids:
        return {
            "skipped": False,
            "reason": "",
            "enqueued_rules": 0,
            "campaigns": [],
        }

    created_campaigns: list[EmailCampaign] = []
    for rid in due_ids:
        with transaction.atomic():
            rule = (
                MonthlyOutreachRule.objects.select_for_update(skip_locked=True)
                .filter(pk=rid)
                .first()
            )
            if rule is None:
                continue
            if not force:
                if not rule.is_active or rule.last_email_triggered_date == today_ny:
                    continue
                if not (is_rule_matching_date(rule, today_ny) and now_ny.time() >= rule.trigger_time):
                    continue

            res = resolve_monthly_rule_recipients(rule, channel="email", today=today_ny)
            cloned_img = (
                clone_inline_image_file(rule.inline_image) if rule.has_inline_image else None
            )
            campaign = create_email_campaign(
                subject=rule.email_subject,
                body=rule.email_body,
                label=f"Monthly: {rule.title}"[:150],
                recipients=res["recipients"],
                missing_contact=res["missing_contact"],
                audience_spec=rule.audience_spec,
                refresh_recipients_at_send=False,
                inline_image_file=cloned_img,
                inline_image_position=rule.inline_image_position,
                inline_image_alt=rule.inline_image_alt,
                created_by=actor,
            )
            if not res["recipients"]:
                campaign.status = EmailCampaign.Status.COMPLETED
                campaign.completed_at = now_utc
                campaign.save(update_fields=["status", "completed_at"])

            rule.last_email_triggered_date = today_ny
            rule.last_email_run_at = now_utc
            rule.last_email_campaign = campaign
            rule.save(
                update_fields=[
                    "last_email_triggered_date",
                    "last_email_run_at",
                    "last_email_campaign",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=actor,
                module="sms",
                record_id=str(rule.pk),
                action="EMAIL_MONTHLY_RULE_ENQUEUED",
                diff_json={
                    "title": rule.title,
                    "email_campaign_id": campaign.pk,
                    "trigger_date": today_ny.isoformat(),
                    "forced": bool(force),
                    "total_recipients": campaign.total_recipients,
                    "extra_count": res["extra_count"],
                    "fleet_count": res["fleet_count"],
                },
            )
            created_campaigns.append(campaign)

    return {
        "skipped": False,
        "reason": "",
        "enqueued_rules": len(created_campaigns),
        "campaigns": created_campaigns,
    }
