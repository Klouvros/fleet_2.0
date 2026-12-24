import csv
import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.modules import has_module_access
from apps.core.permissions import admin_required, require_module_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_csv_datetime, to_eastern
from apps.notifications.models import SmtpSettings
from apps.sms.email_services import (
    _detect_image_subtype,
    create_email_campaign,
    get_emails_sent_last_24h,
    load_inline_image_payload,
    process_inline_email_image,
    send_test_driver_email,
)
from apps.sms.forms import (
    DirectSmsForm,
    DriverEmailSettingsForm,
    DriverTestEmailForm,
    EmailTemplateForm,
    JustCallSettingsForm,
    MonthlyOutreachRuleForm,
    OutreachContactForm,
    SmsAutomationRuleForm,
    SmsTemplateForm,
)
from apps.sms.models import (
    MAX_SMS_LENGTH,
    STUCK_SENDING_MINUTES,
    DriverEmailSettings,
    EmailCampaign,
    EmailRecipientLog,
    EmailTemplate,
    InlineImagePosition,
    JustCallSettings,
    MonthlyOutreachRule,
    OutreachContact,
    SmsAutomationRule,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMediaAsset,
    SmsMessageLog,
    SmsTemplate,
    SmsUnsubscribedPhone,
)
from apps.sms.monthly_services import (
    apply_past_time_save_guard,
    compute_next_monthly_run_et,
    enqueue_due_monthly_email_rules,
    enqueue_due_monthly_sms_rules,
    preview_monthly_outreach_rule,
)
from apps.sms.permissions import (
    sms_admin_required,
    sms_write_required,
    user_can_write_sms,
    user_is_sms_admin,
)
from apps.sms.services import (
    DUE_FILTER_CHOICES,
    DUE_FILTER_LABELS,
    call_justcall_api,
    clean_email,
    clean_phone,
    compute_sms_body_hash,
    estimate_sms_segments,
    get_active_fleet_sms_drivers,
    get_active_unsubscribed_drivers,
    get_sms_segments_sent_today,
    has_recent_duplicate_sms,
    mark_phone_subscribed,
    parse_eastern_schedule_datetime,
    parse_pasted_tokens,
    preview_daily_automations,
    resolve_audience_recipients,
    resolve_sms_template,
    run_daily_automations,
    sanitize_csv_cell,
    sanitize_sms_gsm7,
    save_uploaded_mms_files,
    sync_justcall_restricted_contacts,
    unblock_justcall_contact,
)

VALID_SMS_TABS = (
    "batch",
    "email",
    "scheduled",
    "direct",
    "templates",
    "automations",
    "logs",
)
MERGE_TAGS = (
    "{NAME}",
    "{driver_name}",
    "{MEDALLION}",
    "{hack}",
    "{lease_type}",
    "{INSPECTION}",
    "{MILERUN}",
    "{STATE_INSPECTION}",
)


def _format_hour_window(hour: int) -> str:
    start_h = int(hour) % 24
    end_h = (start_h + 1) % 24
    s_suffix = "AM" if start_h < 12 else "PM"
    e_suffix = "AM" if end_h < 12 else "PM"
    s12 = start_h % 12 or 12
    e12 = end_h % 12 or 12
    return f"{s12}:00 {s_suffix} – {e12}:00 {e_suffix} ET"


def _automations_schedule_hour_choices(current_hour: int) -> list[tuple[int, str]]:
    hours = list(range(6, 19))  # 6:00 AM – 7:00 AM ET through 6:00 PM – 7:00 PM ET
    if current_hour not in hours and 0 <= current_hour <= 23:
        hours.append(current_hour)
        hours.sort()
    return [(h, _format_hour_window(h)) for h in hours]


@require_GET
def sms_media_public_view(request, token):
    """
    Public unauthenticated read-only MMS image endpoint keyed by UUID token
    so JustCall's servers can fetch attached images cleanly.
    """
    asset = get_object_or_404(SmsMediaAsset, token=token)
    if not asset.file or not asset.file.name:
        raise Http404("Media file not found.")
    try:
        file_handle = asset.file.open("rb")
    except (FileNotFoundError, OSError):
        raise Http404("Media file not found.")
    response = FileResponse(file_handle, content_type=asset.content_type)
    response["Cache-Control"] = "public, max-age=86400"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _describe_audience_spec(spec: dict | None) -> str:
    if not isinstance(spec, dict) or not spec:
        return "Custom Snapshot"
    mode = (spec.get("mode") or "").lower()
    if mode == "none":
        return "Extra Contacts Only"
    if mode in ("entire_fleet", "all_fleet"):
        return "Entire Active Fleet"
    if mode == "wav_only":
        return "WAV Medallions Only"
    parts: list[str] = []
    if mode == "lease_type" or spec.get("lease_types") or spec.get("lease_type"):
        lts = spec.get("lease_types") or ([spec["lease_type"]] if spec.get("lease_type") else [])
        if lts:
            parts.append("Lease: " + ", ".join(str(x) for x in lts))
    if spec.get("medallions"):
        meds = spec["medallions"]
        parts.append(f"Medallions ({len(meds)})" if isinstance(meds, list) else f"Medallions: {meds}")
    if spec.get("driver_hacks") or spec.get("hacks"):
        hacks = spec.get("driver_hacks") or spec.get("hacks")
        parts.append(f"Drivers ({len(hacks)})" if isinstance(hacks, list) else f"Drivers: {hacks}")
    if spec.get("tokens"):
        toks = spec["tokens"]
        parts.append(f"Lookup ({len(toks)})" if isinstance(toks, list) else str(toks))
    if spec.get("role") and spec.get("role") != "ALL":
        parts.append(str(spec["role"]).title())
    if spec.get("due_filter"):
        df_key = str(spec["due_filter"]).strip().upper()
        parts.append(DUE_FILTER_LABELS.get(df_key, df_key))
    if spec.get("unpaid_only"):
        parts.append("Unpaid Balance")
    return " · ".join(parts) or "Filtered Fleet"


def _recent_email_campaigns_context():
    campaigns = list(
        EmailCampaign.objects.select_related("created_by").order_by("-created_at", "-id")[:15]
    )
    has_active_email_campaigns = any(c.is_active for c in campaigns)
    return {
        "email_campaigns": campaigns,
        "has_active_email_campaigns": has_active_email_campaigns,
    }


def _parse_date_param(raw: str):
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        return None


def _build_filtered_logs_queryset(request):
    source = (request.GET.get("source") or "").strip().upper()
    if source not in ("AUTO", "BATCH", "DIRECT"):
        source = ""

    status = (request.GET.get("status") or "").strip().upper()
    valid_statuses = {c[0] for c in SmsMessageLog.Status.choices}
    if status not in valid_statuses:
        status = ""

    date_from = _parse_date_param(request.GET.get("date_from", ""))
    date_to = _parse_date_param(request.GET.get("date_to", ""))
    q = (request.GET.get("q") or "").strip()

    qs = SmsMessageLog.objects.select_related("sent_by", "batch_job").order_by("-created_at", "-id")
    if source:
        qs = qs.filter(source=source)
    if status:
        qs = qs.filter(status=status)
    if date_from:
        start_dt = datetime(date_from.year, date_from.month, date_from.day, tzinfo=EASTERN_TZ)
        qs = qs.filter(created_at__gte=start_dt)
    if date_to:
        end_dt = datetime(date_to.year, date_to.month, date_to.day, tzinfo=EASTERN_TZ) + timedelta(days=1)
        qs = qs.filter(created_at__lt=end_dt)
    if q:
        qs = qs.filter(
            Q(medallion_no__icontains=q)
            | Q(driver_name__icontains=q)
            | Q(phone__icontains=q)
            | Q(hack_license__icontains=q)
            | Q(label__icontains=q)
            | Q(message_body__icontains=q)
            | Q(error_details__icontains=q)
        )

    filters = {
        "source": source,
        "status": status,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "q": q,
    }
    return qs, filters


def _build_filtered_email_logs_queryset(request):
    campaign_id = (request.GET.get("campaign_id") or "").strip()
    status = (request.GET.get("status") or "").strip().upper()
    valid_statuses = {c[0] for c in EmailRecipientLog.Status.choices}
    if status not in valid_statuses:
        status = ""

    date_from = _parse_date_param(request.GET.get("date_from", ""))
    date_to = _parse_date_param(request.GET.get("date_to", ""))
    q = (request.GET.get("q") or "").strip()

    qs = EmailRecipientLog.objects.select_related(
        "campaign", "campaign__created_by"
    ).order_by("-created_at", "-id")
    if campaign_id.isdigit():
        qs = qs.filter(campaign_id=int(campaign_id))
    else:
        campaign_id = ""
    if status:
        qs = qs.filter(status=status)
    if date_from:
        start_dt = datetime(date_from.year, date_from.month, date_from.day, tzinfo=EASTERN_TZ)
        qs = qs.filter(created_at__gte=start_dt)
    if date_to:
        end_dt = datetime(date_to.year, date_to.month, date_to.day, tzinfo=EASTERN_TZ) + timedelta(days=1)
        qs = qs.filter(created_at__lt=end_dt)
    if q:
        qs = qs.filter(
            Q(medallion_no__icontains=q)
            | Q(driver_name__icontains=q)
            | Q(driver_hack__icontains=q)
            | Q(email_address__icontains=q)
            | Q(rendered_subject__icontains=q)
            | Q(campaign__label__icontains=q)
            | Q(error_message__icontains=q)
        )

    filters = {
        "campaign_id": campaign_id,
        "status": status,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "q": q,
    }
    return qs, filters


def _recent_batch_jobs_context():
    jobs = list(
        SmsBatchJob.objects.select_related("created_by").order_by("-created_at", "-id")[:15]
    )
    stuck_by_job: dict[int, int] = {}
    if jobs:
        cutoff = timezone.now() - timedelta(minutes=STUCK_SENDING_MINUTES)
        job_ids = [j.pk for j in jobs]
        for row in (
            SmsBatchRecipient.objects.filter(
                job_id__in=job_ids,
                status=SmsBatchRecipient.Status.SENDING,
            )
            .filter(Q(claimed_at__lte=cutoff) | Q(claimed_at__isnull=True))
            .values("job_id")
            .annotate(cnt=Count("id"))
        ):
            stuck_by_job[row["job_id"]] = int(row["cnt"] or 0)
    for j in jobs:
        j.stuck_sending_count = stuck_by_job.get(j.pk, 0)
    has_active_jobs = any(j.is_active for j in jobs)
    return {"batch_jobs": jobs, "has_active_jobs": has_active_jobs}


def _safe_ops_next(request, fallback: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate.startswith("/ops/"):
        return candidate
    return fallback


@require_module_access("sms")
@require_GET
def dashboard(request):
    """Unified SMS & Email console."""
    tab = (request.GET.get("tab") or "batch").strip().lower()
    if tab == "upcoming":
        if has_module_access(request.user, "inspections"):
            win_param = (request.GET.get("window") or "14").strip().lower()
            due_param = (request.GET.get("due_type") or "ALL").strip().upper()
            mapped_status = {
                "7": "7d",
                "14": "14d",
                "30": "30d",
                "overdue": "overdue",
            }.get(win_param, "14d")
            mapped_type = {
                "TLC_INSPECTION": "tlc",
                "MILE_RUN": "mile_run",
                "STATE_INSPECTION": "state",
                "ALL": "all",
            }.get(due_param, "all")
            return redirect(
                f"{reverse('inspections:dashboard')}?{urlencode({'type': mapped_type, 'status': mapped_status})}"
            )
        tab = "batch"
    elif tab == "optouts":
        tab = "logs"
    elif tab not in VALID_SMS_TABS:
        tab = "batch"

    config = JustCallSettings.get_solo()
    driver_email_config = DriverEmailSettings.get_solo()
    can_write = user_can_write_sms(request.user)
    is_admin = user_is_sms_admin(request.user)

    scheduled_sms_count = SmsBatchJob.objects.filter(
        status=SmsBatchJob.Status.SCHEDULED
    ).count()
    scheduled_email_count = EmailCampaign.objects.filter(
        status=EmailCampaign.Status.SCHEDULED
    ).count()
    active_sms_count = SmsBatchJob.objects.filter(
        status__in=[SmsBatchJob.Status.QUEUED, SmsBatchJob.Status.RUNNING]
    ).count()
    active_email_count = EmailCampaign.objects.filter(
        status__in=[EmailCampaign.Status.QUEUED, EmailCampaign.Status.SENDING]
    ).count()
    active_unsubscribed_drivers = get_active_unsubscribed_drivers()
    active_unsubscribed_count = len(active_unsubscribed_drivers)

    context = {
        "active_tab": tab,
        "config": config,
        "driver_email_config": driver_email_config,
        "sent_last_24h": get_emails_sent_last_24h(),
        "can_write": can_write,
        "is_admin": is_admin,
        "active_unsubscribed_drivers": active_unsubscribed_drivers,
        "active_unsubscribed_count": active_unsubscribed_count,
        "merge_tags": MERGE_TAGS,
        "inline_image_positions": InlineImagePosition.choices,
        "default_preview_email": (request.user.email or "").strip(),
        "max_sms_length": MAX_SMS_LENGTH,
        "sms_segments_today": get_sms_segments_sent_today(),
        "active_jobs_count": active_sms_count + active_email_count,
        "scheduled_count": scheduled_sms_count + scheduled_email_count,
        "lease_type_choices": ("DOV", "WKLY", "MANAGER", "MOD"),
        "due_filter_choices": DUE_FILTER_CHOICES,
        "scheduled_default_min_et": (
            to_eastern(timezone.now() + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
        ),
    }

    if tab == "batch":
        templates_list = list(SmsTemplate.objects.all())
        preload_meds = (request.GET.get("medallions") or "").strip()
        preload_due_filter = (request.GET.get("due_filter") or "").strip().upper()
        if preload_due_filter not in DUE_FILTER_LABELS:
            preload_due_filter = ""
        context.update(
            {
                "templates_list": templates_list,
                "templates_data": [
                    {
                        "id": t.pk,
                        "title": t.title,
                        "body": t.body,
                        "media_urls": t.media_urls,
                    }
                    for t in templates_list
                ],
                "preload_medallions": preload_meds,
                "preload_due_filter": preload_due_filter,
            }
        )
        context.update(_recent_batch_jobs_context())
    elif tab == "email":
        email_templates_list = list(EmailTemplate.objects.filter(is_active=True))
        preload_meds = (request.GET.get("medallions") or "").strip()
        preload_due_filter = (request.GET.get("due_filter") or "").strip().upper()
        if preload_due_filter not in DUE_FILTER_LABELS:
            preload_due_filter = ""
        context.update(
            {
                "email_templates_list": email_templates_list,
                "email_templates_data": [
                    {
                        "id": t.pk,
                        "name": t.name,
                        "subject": t.subject,
                        "body": t.body,
                        "category": t.category,
                        "has_inline_image": t.has_inline_image,
                        "inline_image_url": (
                            reverse("sms:email_inline_image", args=["template", t.pk])
                            if t.has_inline_image
                            else ""
                        ),
                        "inline_image_position": t.inline_image_position,
                        "inline_image_alt": t.inline_image_alt,
                    }
                    for t in email_templates_list
                ],
                "preload_medallions": preload_meds,
                "preload_due_filter": preload_due_filter,
            }
        )
        context.update(_recent_email_campaigns_context())
    elif tab == "scheduled":
        sched_channel = (request.GET.get("channel") or "all").strip().lower()
        if sched_channel not in ("all", "sms", "email"):
            sched_channel = "all"
        sched_q = (request.GET.get("q") or "").strip().lower()

        items: list[dict] = []
        if sched_channel in ("all", "sms"):
            sms_sched = SmsBatchJob.objects.filter(
                status__in=[
                    SmsBatchJob.Status.SCHEDULED,
                    SmsBatchJob.Status.QUEUED,
                    SmsBatchJob.Status.RUNNING,
                ]
            ).select_related("created_by")
            for j in sms_sched:
                if sched_q and sched_q not in (j.label or "").lower() and sched_q not in (j.message_template or "").lower():
                    continue
                if j.refresh_recipients_at_send and j.audience_spec:
                    live_cnt = resolve_audience_recipients(j.audience_spec, channel="sms")["total_matched"]
                else:
                    live_cnt = j.total_count
                sched_dt = j.scheduled_for or j.created_at
                items.append(
                    {
                        "channel": "SMS",
                        "channel_key": "sms",
                        "pk": j.pk,
                        "label": j.label,
                        "preview_text": j.message_template[:140],
                        "status": j.status,
                        "status_display": j.get_status_display(),
                        "scheduled_for": sched_dt,
                        "scheduled_for_input": (
                            to_eastern(j.scheduled_for).strftime("%Y-%m-%dT%H:%M")
                            if j.scheduled_for
                            else ""
                        ),
                        "refresh_recipients_at_send": j.refresh_recipients_at_send,
                        "audience_summary": _describe_audience_spec(j.audience_spec),
                        "live_count": live_cnt,
                        "snapshot_count": j.total_count,
                        "created_by_name": j.created_by.username if j.created_by else "System",
                        "created_at": j.created_at,
                        "is_scheduled": j.is_scheduled,
                        "cancel_url": reverse("sms:batch_cancel", args=[j.pk]),
                        "reschedule_url": reverse("sms:batch_reschedule", args=[j.pk]),
                    }
                )

        if sched_channel in ("all", "email"):
            email_sched = EmailCampaign.objects.filter(
                status__in=[
                    EmailCampaign.Status.SCHEDULED,
                    EmailCampaign.Status.QUEUED,
                    EmailCampaign.Status.SENDING,
                ]
            ).select_related("created_by")
            for c in email_sched:
                if (
                    sched_q
                    and sched_q not in (c.label or "").lower()
                    and sched_q not in (c.subject or "").lower()
                ):
                    continue
                if c.refresh_recipients_at_send and c.audience_spec:
                    live_cnt = resolve_audience_recipients(c.audience_spec, channel="email")["total_matched"]
                else:
                    live_cnt = c.total_recipients
                sched_dt = c.scheduled_for or c.created_at
                items.append(
                    {
                        "channel": "Email",
                        "channel_key": "email",
                        "pk": c.pk,
                        "label": c.label,
                        "preview_text": c.subject[:140],
                        "status": c.status,
                        "status_display": c.get_status_display(),
                        "scheduled_for": sched_dt,
                        "scheduled_for_input": (
                            to_eastern(c.scheduled_for).strftime("%Y-%m-%dT%H:%M")
                            if c.scheduled_for
                            else ""
                        ),
                        "refresh_recipients_at_send": c.refresh_recipients_at_send,
                        "audience_summary": _describe_audience_spec(c.audience_spec),
                        "live_count": live_cnt,
                        "snapshot_count": c.total_recipients,
                        "created_by_name": c.created_by.username if c.created_by else "System",
                        "created_at": c.created_at,
                        "is_scheduled": c.is_scheduled,
                        "has_inline_image": c.has_inline_image,
                        "inline_image_url": (
                            reverse("sms:email_inline_image", args=["campaign", c.pk])
                            if c.has_inline_image
                            else ""
                        ),
                        "cancel_url": reverse("sms:email_campaign_cancel", args=[c.pk]),
                        "reschedule_url": reverse("sms:email_campaign_reschedule", args=[c.pk]),
                    }
                )

        items.sort(key=lambda x: (x["scheduled_for"] or x["created_at"], x["pk"]))
        items, sort_state = apply_table_sort(
            items,
            request,
            {
                "scheduled_for": "scheduled_for",
                "channel": "channel",
                "label": "label",
                "status": "status",
                "live_count": "live_count",
                "created_at": "created_at",
            },
        )
        paginator = Paginator(items, 50)
        context.update(
            {
                "scheduled_page_obj": paginator.get_page(request.GET.get("page")),
                "sched_channel": sched_channel,
                "sched_q": request.GET.get("q", ""),
                "sort_state": sort_state,
            }
        )
    elif tab == "direct":
        context["recent_direct_logs"] = list(
            SmsMessageLog.objects.filter(source=SmsMessageLog.Source.DIRECT)
            .select_related("sent_by")
            .order_by("-created_at")[:15]
        )
    elif tab == "templates":
        context["templates_list"] = list(
            SmsTemplate.objects.select_related("updated_by").all()
        )
        context["email_templates_list"] = list(
            EmailTemplate.objects.select_related("updated_by").all()
        )
        edit_id = request.GET.get("edit")
        if edit_id and edit_id.isdigit():
            context["editing_template"] = SmsTemplate.objects.filter(pk=int(edit_id)).first()
        edit_email_id = request.GET.get("edit_email")
        if edit_email_id and edit_email_id.isdigit():
            context["editing_email_template"] = EmailTemplate.objects.filter(
                pk=int(edit_email_id)
            ).first()
    elif tab == "automations":
        context["rules"] = list(
            SmsAutomationRule.objects.select_related("updated_by").all()
        )
        context["rule_type_choices"] = SmsAutomationRule.RuleType.choices
        context["schedule_hour_choices"] = _automations_schedule_hour_choices(
            config.daily_trigger_hour
        )
        edit_id = request.GET.get("edit")
        if edit_id and edit_id.isdigit():
            context["editing_rule"] = SmsAutomationRule.objects.filter(pk=int(edit_id)).first()

        # Reusable Extra Contacts (Bosses / Management) & Monthly Scheduled Outreach Rules
        all_contacts = list(OutreachContact.objects.select_related("updated_by").all())
        context["outreach_contacts"] = all_contacts
        context["active_outreach_contacts"] = [c for c in all_contacts if c.is_active]
        edit_contact_id = request.GET.get("edit_contact")
        if edit_contact_id and edit_contact_id.isdigit():
            context["editing_contact"] = OutreachContact.objects.filter(
                pk=int(edit_contact_id)
            ).first()

        monthly_rules = list(
            MonthlyOutreachRule.objects.select_related(
                "updated_by", "last_sms_job", "last_email_campaign"
            )
            .prefetch_related("extra_contacts")
            .all()
        )
        for mrule in monthly_rules:
            mrule.next_run_et = compute_next_monthly_run_et(mrule) if mrule.is_active else None
            mrule.audience_summary = _describe_audience_spec(mrule.audience_spec)
            mrule.extra_contacts_list = [
                c for c in mrule.extra_contacts.all() if c.is_active
            ]
            mrule.inactive_extra_count = sum(
                1 for c in mrule.extra_contacts.all() if not c.is_active
            )

        context["monthly_rules"] = monthly_rules
        context["monthly_channel_choices"] = MonthlyOutreachRule.Channel.choices
        context["monthly_audience_mode_choices"] = MonthlyOutreachRuleForm.AUDIENCE_MODE_CHOICES
        context["monthly_audience_role_choices"] = MonthlyOutreachRuleForm.AUDIENCE_ROLE_CHOICES
        context["day_numbers_1_to_31"] = list(range(1, 32))

        edit_monthly_id = request.GET.get("edit_monthly")
        if edit_monthly_id and edit_monthly_id.isdigit():
            em = (
                MonthlyOutreachRule.objects.prefetch_related("extra_contacts")
                .filter(pk=int(edit_monthly_id))
                .first()
            )
            if em is not None:
                spec = em.audience_spec if isinstance(em.audience_spec, dict) else {}
                aud_mode = (spec.get("mode") or "none").strip().lower()
                tokens_list = (
                    spec.get("medallions")
                    or spec.get("driver_hacks")
                    or spec.get("tokens")
                    or []
                )
                context["editing_monthly_rule"] = em
                context["editing_monthly_days"] = set(em.normalized_days)
                context["editing_monthly_extra_ids"] = set(
                    em.extra_contacts.values_list("pk", flat=True)
                )
                context["editing_monthly_aud_mode"] = aud_mode
                context["editing_monthly_aud_role"] = (spec.get("role") or "ALL").upper()
                context["editing_monthly_aud_lease_types"] = set(
                    spec.get("lease_types") or []
                )
                context["editing_monthly_aud_unpaid_only"] = bool(spec.get("unpaid_only"))
                context["editing_monthly_aud_tokens"] = ", ".join(str(t) for t in tokens_list)
                context["editing_monthly_time_str"] = (
                    em.trigger_time.strftime("%H:%M") if em.trigger_time else "09:00"
                )
    elif tab == "logs":
        log_channel = (request.GET.get("channel") or "sms").strip().lower()
        if log_channel not in ("sms", "email"):
            log_channel = "sms"
        context["log_channel"] = log_channel

        if log_channel == "email":
            elogs_qs, elog_filters = _build_filtered_email_logs_queryset(request)
            elogs_qs, sort_state = apply_table_sort(
                elogs_qs,
                request,
                {
                    "time": "created_at",
                    "campaign": ("campaign__label", "id"),
                    "medallion": ("medallion_no", "driver_name"),
                    "email": "email_address",
                    "status": "status",
                },
            )
            paginator = Paginator(elogs_qs, 50)
            page_obj = paginator.get_page(request.GET.get("page"))
            filter_params = {k: v for k, v in elog_filters.items() if v}
            context.update(
                {
                    "email_page_obj": page_obj,
                    "email_log_filters": elog_filters,
                    "email_log_filter_qs": urlencode(filter_params),
                    "email_log_status_choices": EmailRecipientLog.Status.choices,
                    "email_campaigns_choices": list(
                        EmailCampaign.objects.order_by("-created_at")[:50]
                    ),
                    "email_logs_export_url": (
                        f"{reverse('sms:export_email_logs')}?{urlencode(filter_params)}"
                    ),
                    "sort_state": sort_state,
                }
            )
        else:
            logs_qs, log_filters = _build_filtered_logs_queryset(request)
            logs_qs, sort_state = apply_table_sort(
                logs_qs,
                request,
                {
                    "time": "created_at",
                    "source": ("source", "label"),
                    "medallion": ("medallion_no", "driver_name"),
                    "phone": "phone",
                    "status": "status",
                },
            )
            paginator = Paginator(logs_qs, 50)
            page_obj = paginator.get_page(request.GET.get("page"))
            filter_params = {k: v for k, v in log_filters.items() if v}
            context.update(
                {
                    "page_obj": page_obj,
                    "log_filters": log_filters,
                    "log_filter_qs": urlencode(filter_params),
                    "log_source_choices": SmsMessageLog.Source.choices,
                    "log_status_choices": SmsMessageLog.Status.choices,
                    "logs_export_url": f"{reverse('sms:export_logs')}?{urlencode(filter_params)}",
                    "sort_state": sort_state,
                }
            )

    return render(request, "sms/dashboard.html", context)


@require_module_access("sms")
@require_GET
def resolve_recipients(request):
    """
    JSON endpoint powering SMS & Email Composer audience resolution.
    Supports both legacy params (mode=all_fleet|lookup) and rich audience_mode + channel=sms|email.
    """
    channel = (request.GET.get("channel") or "sms").strip().lower()
    if channel not in ("sms", "email"):
        channel = "sms"

    raw_mode = (
        request.GET.get("audience_mode") or request.GET.get("mode") or "lookup"
    ).strip().lower()
    allow_duplicate_phones = (
        request.GET.get("allow_duplicate_phones") or ""
    ).strip().lower() in ("1", "true", "on", "yes")
    dedupe_by_phone = not allow_duplicate_phones
    is_all_fleet = raw_mode in ("all_fleet", "fleet", "entire_fleet")

    if is_all_fleet:
        audience_spec = {"mode": "entire_fleet", "dedupe_by_phone": dedupe_by_phone}
        resolved_mode = "all_fleet"
        res = resolve_audience_recipients(
            audience_spec, channel=channel, dedupe_by_phone=dedupe_by_phone
        )
    else:
        resolved_mode = raw_mode if raw_mode in ("lease_type", "wav_only", "medallions", "drivers", "inspection_filter") else "lookup"
        raw_tokens = (
            request.GET.get("medallions")
            or request.GET.get("tokens")
            or ""
        ).strip()
        raw_drivers = (request.GET.get("driver_hacks") or "").strip()
        role = (request.GET.get("role") or "ALL").strip().upper()
        if role not in ("ALL", "PRIMARY", "SECONDARY"):
            role = "ALL"
        lease_type = (request.GET.get("lease_type") or "").strip().upper()
        lease_types = [
            lt.strip().upper()
            for lt in request.GET.getlist("lease_types")
            if lt.strip()
        ]
        if not lease_types:
            raw_lts = (request.GET.get("lease_types") or "").strip()
            if raw_lts:
                lease_types = parse_pasted_tokens(raw_lts)
        if lease_type and lease_type not in lease_types:
            lease_types.append(lease_type)

        due_filter = (request.GET.get("due_filter") or "").strip().upper()
        unpaid_only = (request.GET.get("unpaid_only") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
        wav_only = (request.GET.get("wav_only") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        ) or raw_mode == "wav_only"

        tokens = parse_pasted_tokens(raw_tokens)
        driver_tokens = parse_pasted_tokens(raw_drivers)
        has_segment_filter = (
            role != "ALL"
            or bool(lease_types)
            or bool(due_filter)
            or unpaid_only
            or wav_only
            or bool(driver_tokens)
        )
        if not tokens and not has_segment_filter:
            return JsonResponse(
                {
                    "mode": "lookup",
                    "channel": channel,
                    "validation_error": (
                        "Enter one or more medallions/hacks, choose a segment filter, "
                        "or select Entire Active Fleet."
                    ),
                    "matched": [],
                    "unmatched": [],
                    "missing_phone": [],
                    "missing_email": [],
                    "audience_spec": {},
                    "live_count": 0,
                }
            )

        audience_spec = {
            "mode": raw_mode if raw_mode in ("lease_type", "wav_only", "medallions", "drivers", "inspection_filter") else "lookup",
            "role": role,
            "lease_types": lease_types,
            "due_filter": due_filter,
            "unpaid_only": unpaid_only,
            "wav_only": wav_only,
            "dedupe_by_phone": dedupe_by_phone,
        }
        if raw_mode == "medallions":
            audience_spec["medallions"] = tokens
        elif raw_mode == "drivers":
            audience_spec["driver_hacks"] = driver_tokens or tokens
        elif tokens:
            audience_spec["tokens"] = tokens

        res = resolve_audience_recipients(
            audience_spec, channel=channel, dedupe_by_phone=dedupe_by_phone
        )

    def _serialize(row: dict) -> dict:
        return {
            "medallion": row["medallion"],
            "hack_license": row["hack_license"],
            "name": row["name"],
            "full_name": row["full_name"],
            "phone": row["phone"],
            "raw_phone": row["raw_phone"],
            "email": row.get("email", ""),
            "email_source": row.get("email_source", ""),
            "role_label": row["role_label"],
            "lease_type": row["lease_type"],
            "is_wav": bool(row.get("is_wav")),
            "inspection": row["inspection"],
            "milerun": row["milerun"],
            "state_inspection": row["state_inspection"],
        }

    missing_serialized = [_serialize(r) for r in res["missing_contact"]]
    return JsonResponse(
        {
            "mode": resolved_mode,
            "channel": channel,
            "validation_error": "",
            "matched": [_serialize(r) for r in res["recipients"]],
            "unmatched": res["unmatched"],
            "missing_phone": missing_serialized if channel == "sms" else [],
            "missing_email": missing_serialized if channel == "email" else [],
            "audience_spec": audience_spec,
            "live_count": res["total_matched"],
            "dedupe_by_phone": dedupe_by_phone,
            "collapsed_duplicate_phones": res.get("collapsed_duplicate_phones", 0),
        }
    )


@sms_write_required
@require_POST
def batch_create(request):
    """Queue (or schedule) a new SmsBatchJob + SmsBatchRecipients."""
    message_template = sanitize_sms_gsm7(
        request.POST.get("message_template") or ""
    ).strip()
    label = (request.POST.get("label") or "").strip()[:150] or "Custom Batch"
    raw_recipients_json = (request.POST.get("recipients_json") or "").strip()
    raw_audience_spec_json = (request.POST.get("audience_spec_json") or "").strip()
    raw_scheduled_for = (request.POST.get("scheduled_for") or "").strip()
    refresh_at_send = (request.POST.get("refresh_recipients_at_send") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    allow_duplicate_phones = (
        request.POST.get("allow_duplicate_phones") or ""
    ).strip().lower() in ("1", "true", "on", "yes")
    dedupe_by_phone = not allow_duplicate_phones

    if not message_template:
        messages.error(request, "SMS message text is required.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")
    if len(message_template) > MAX_SMS_LENGTH:
        messages.error(request, f"SMS message exceeds {MAX_SMS_LENGTH} characters.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    try:
        scheduled_dt = parse_eastern_schedule_datetime(raw_scheduled_for)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    if scheduled_dt is not None and scheduled_dt <= timezone.now():
        messages.error(request, "Scheduled send date & time (Eastern Time) must be in the future.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    audience_spec = {}
    if raw_audience_spec_json:
        try:
            parsed_spec = json.loads(raw_audience_spec_json)
            if isinstance(parsed_spec, dict):
                audience_spec = parsed_spec
        except json.JSONDecodeError:
            audience_spec = {}
    if audience_spec:
        audience_spec["dedupe_by_phone"] = dedupe_by_phone

    try:
        parsed_recipients = json.loads(raw_recipients_json) if raw_recipients_json else []
    except json.JSONDecodeError:
        messages.error(request, "Invalid recipients payload.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    if (
        (not isinstance(parsed_recipients, list) or not parsed_recipients)
        and scheduled_dt is not None
        and refresh_at_send
        and audience_spec
    ):
        parsed_recipients = resolve_audience_recipients(
            audience_spec, channel="sms", dedupe_by_phone=dedupe_by_phone
        )["recipients"]

    if not isinstance(parsed_recipients, list) or not parsed_recipients:
        if not (scheduled_dt is not None and refresh_at_send and audience_spec):
            messages.error(
                request, "Select at least one matched recipient before queueing a batch."
            )
            return redirect(reverse("sms:dashboard") + "?tab=batch")
        parsed_recipients = []

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    has_mms = bool(media_urls)
    recipient_objs: list[SmsBatchRecipient] = []
    seen_keys: set = set()
    estimated_segments = 0
    for item in parsed_recipients:
        if not isinstance(item, dict):
            continue
        phone = clean_phone(item.get("phone"))
        if not phone:
            continue
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        dedup_token = phone if dedupe_by_phone else (med, phone)
        if dedup_token in seen_keys:
            continue
        seen_keys.add(dedup_token)

        rendered = sanitize_sms_gsm7(resolve_sms_template(message_template, item)).strip()[:MAX_SMS_LENGTH]
        seg_cnt = estimate_sms_segments(rendered, has_mms=has_mms)["segments"] or 1
        estimated_segments += seg_cnt
        recipient_objs.append(
            SmsBatchRecipient(
                medallion_no=med,
                hack_license=(item.get("hack_license") or "").strip().upper()[:40],
                driver_name=(item.get("full_name") or item.get("name") or "").strip()[:150],
                phone=phone,
                rendered_body=rendered,
                body_hash=compute_sms_body_hash(rendered),
                segment_count=seg_cnt,
                media_urls=media_urls,
            )
        )

    is_scheduled = scheduled_dt is not None
    if not recipient_objs and not (is_scheduled and refresh_at_send and audience_spec):
        messages.error(request, "No recipients with valid phone numbers were selected.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    config = JustCallSettings.get_solo()
    max_per_job = int(config.max_segments_per_job or 1200)
    daily_cap = int(config.daily_segment_cap or 1500)
    if estimated_segments > max_per_job:
        messages.error(
            request,
            f"Blocked: batch requires ~{estimated_segments} segments, exceeding the "
            f"per-job cap of {max_per_job} segments (configurable in JustCall Settings).",
        )
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    if not is_scheduled:
        used_today = get_sms_segments_sent_today()
        if used_today + estimated_segments > daily_cap:
            remaining = max(0, daily_cap - used_today)
            messages.error(
                request,
                f"Blocked: batch requires ~{estimated_segments} segments, exceeding the "
                f"daily segment cap ({used_today}/{daily_cap} used today, {remaining} remaining).",
            )
            return redirect(reverse("sms:dashboard") + "?tab=batch")

    with transaction.atomic():
        job = SmsBatchJob.objects.create(
            label=label,
            source=SmsBatchJob.Source.BATCH,
            message_template=message_template,
            media_urls=media_urls,
            status=SmsBatchJob.Status.SCHEDULED if is_scheduled else SmsBatchJob.Status.QUEUED,
            scheduled_for=scheduled_dt,
            refresh_recipients_at_send=bool(refresh_at_send),
            dedupe_by_phone=dedupe_by_phone,
            audience_spec=audience_spec,
            total_count=len(recipient_objs),
            estimated_segments=estimated_segments,
            created_by=request.user,
        )
        for rec in recipient_objs:
            rec.job = job
        if recipient_objs:
            SmsBatchRecipient.objects.bulk_create(recipient_objs)

        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(job.pk),
            action="SMS_BATCH_SCHEDULED" if is_scheduled else "SMS_BATCH_QUEUED",
            diff_json={
                "label": job.label,
                "total_count": job.total_count,
                "estimated_segments": job.estimated_segments,
                "dedupe_by_phone": job.dedupe_by_phone,
                "has_mms": bool(media_urls),
                "scheduled_for": job.scheduled_for.isoformat() if job.scheduled_for else None,
                "refresh_recipients_at_send": job.refresh_recipients_at_send,
            },
        )

    if is_scheduled:
        sched_et = to_eastern(scheduled_dt).strftime("%b %d, %Y %I:%M %p %Z")
        messages.success(
            request,
            f"Scheduled SMS batch #{job.pk} ({job.label}) for {sched_et}"
            + (" (audience will refresh at send time)." if job.refresh_recipients_at_send else "."),
        )
        return redirect(reverse("sms:dashboard") + "?tab=scheduled")

    messages.success(
        request,
        f"Queued SMS batch #{job.pk} ({job.label}) for {job.total_count} recipient"
        f"{'s' if job.total_count != 1 else ''} (~{job.estimated_segments} est. segments). "
        "The background worker will dispatch shortly.",
    )
    return redirect(reverse("sms:dashboard") + "?tab=batch")


@require_module_access("sms")
@require_GET
def batch_jobs_partial(request):
    """HTMX polling partial for the Live Batch Jobs panel."""
    ctx = _recent_batch_jobs_context()
    ctx["can_write"] = user_can_write_sms(request.user)
    ctx["is_admin"] = user_is_sms_admin(request.user)
    return render(request, "sms/_batch_jobs_panel.html", ctx)


@sms_write_required
@require_POST
def batch_cancel(request, pk: int):
    """Cancel a SCHEDULED, QUEUED, or RUNNING SmsBatchJob."""
    job = get_object_or_404(SmsBatchJob, pk=pk)
    was_scheduled = job.is_scheduled
    if job.is_cancellable:
        with transaction.atomic():
            job.cancel_requested = True
            update_fields = ["cancel_requested"]
            if job.status in (SmsBatchJob.Status.QUEUED, SmsBatchJob.Status.SCHEDULED):
                job.status = SmsBatchJob.Status.CANCELLED
                job.finished_at = timezone.now()
                job.recipients.filter(status=SmsBatchRecipient.Status.PENDING).update(
                    status=SmsBatchRecipient.Status.CANCELLED
                )
                update_fields.extend(["status", "finished_at"])
            job.save(update_fields=update_fields)
            AuditLog.objects.create(
                actor=request.user,
                module="sms",
                record_id=str(job.pk),
                action="SMS_BATCH_CANCELLED" if was_scheduled else "SMS_BATCH_CANCEL_REQUESTED",
                diff_json={"label": job.label, "status": job.status},
            )
        messages.success(
            request,
            f"{'Cancelled scheduled' if was_scheduled else 'Stop requested for'} SMS batch #{job.pk}.",
        )
    fallback = reverse("sms:dashboard") + ("?tab=scheduled" if was_scheduled else "?tab=batch")
    return redirect(_safe_ops_next(request, fallback))


@sms_write_required
@require_POST
def batch_reschedule(request, pk: int):
    """Update scheduled_for and refresh_recipients_at_send on a SCHEDULED SmsBatchJob."""
    job = get_object_or_404(SmsBatchJob, pk=pk)
    if not job.is_scheduled:
        messages.error(request, "Only pending scheduled SMS batches can be rescheduled.")
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    raw_scheduled_for = (request.POST.get("scheduled_for") or "").strip()
    try:
        new_dt = parse_eastern_schedule_datetime(raw_scheduled_for)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    if new_dt is None or new_dt <= timezone.now():
        messages.error(request, "New scheduled time (Eastern Time) must be in the future.")
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    old_dt = job.scheduled_for
    if "refresh_present" in request.POST:
        refresh_flag = (request.POST.get("refresh_recipients_at_send") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
    else:
        refresh_flag = job.refresh_recipients_at_send

    with transaction.atomic():
        job.scheduled_for = new_dt
        job.refresh_recipients_at_send = refresh_flag
        job.save(update_fields=["scheduled_for", "refresh_recipients_at_send"])
        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(job.pk),
            action="SMS_BATCH_RESCHEDULED",
            diff_json={
                "old_scheduled_for": old_dt.isoformat() if old_dt else None,
                "new_scheduled_for": new_dt.isoformat(),
                "refresh_recipients_at_send": refresh_flag,
            },
        )
    sched_et = to_eastern(new_dt).strftime("%b %d, %Y %I:%M %p %Z")
    messages.success(request, f"Rescheduled SMS batch #{job.pk} to {sched_et}.")
    return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))


@sms_write_required
@require_POST
def batch_retry_failed(request, pk: int):
    """Queue a new SmsBatchJob containing ONLY the FAILED recipients from a finished batch."""
    orig_job = get_object_or_404(SmsBatchJob, pk=pk)
    if orig_job.is_active:
        messages.error(request, "Wait for this batch to finish before retrying failed recipients.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    failed_recipients = list(
        orig_job.recipients.filter(status=SmsBatchRecipient.Status.FAILED).order_by("id")
    )
    if not failed_recipients:
        messages.error(request, f"Batch #{orig_job.pk} has no failed recipients to retry.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    est_segs = 0
    retry_rows: list[tuple[SmsBatchRecipient, str, str, int]] = []
    for r in failed_recipients:
        clean_body = sanitize_sms_gsm7(r.rendered_body).strip()[:MAX_SMS_LENGTH]
        seg_cnt = estimate_sms_segments(clean_body, has_mms=bool(r.media_urls))["segments"] or 1
        est_segs += seg_cnt
        retry_rows.append((r, clean_body, compute_sms_body_hash(clean_body), seg_cnt))

    config = JustCallSettings.get_solo()
    max_per_job = int(config.max_segments_per_job or 1200)
    daily_cap = int(config.daily_segment_cap or 1500)
    if est_segs > max_per_job:
        messages.error(
            request,
            f"Blocked: retry batch requires ~{est_segs} segments, exceeding per-job cap ({max_per_job}).",
        )
        return redirect(reverse("sms:dashboard") + "?tab=batch")
    used_today = get_sms_segments_sent_today()
    if used_today + est_segs > daily_cap:
        messages.error(
            request,
            f"Blocked: retry batch requires ~{est_segs} segments, exceeding daily cap ({used_today}/{daily_cap}).",
        )
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    retry_label = f"Retry: {orig_job.label}"[:150]
    with transaction.atomic():
        new_job = SmsBatchJob.objects.create(
            label=retry_label,
            source=orig_job.source,
            message_template=orig_job.message_template,
            media_urls=orig_job.media_urls,
            dedupe_by_phone=orig_job.dedupe_by_phone,
            status=SmsBatchJob.Status.QUEUED,
            total_count=len(failed_recipients),
            estimated_segments=est_segs,
            created_by=request.user,
        )
        SmsBatchRecipient.objects.bulk_create(
            [
                SmsBatchRecipient(
                    job=new_job,
                    medallion_no=r.medallion_no,
                    hack_license=r.hack_license,
                    driver_name=r.driver_name,
                    phone=r.phone,
                    rendered_body=clean_body,
                    body_hash=bhash,
                    segment_count=seg_cnt,
                    media_urls=r.media_urls,
                    dedup_key=r.dedup_key,
                )
                for r, clean_body, bhash, seg_cnt in retry_rows
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(new_job.pk),
            action="SMS_BATCH_RETRY_QUEUED",
            diff_json={
                "original_job_id": orig_job.pk,
                "retry_count": new_job.total_count,
                "estimated_segments": est_segs,
            },
        )

    messages.success(
        request,
        f"Queued retry batch #{new_job.pk} for {new_job.total_count} failed recipient"
        f"{'s' if new_job.total_count != 1 else ''} (~{est_segs} est. segments).",
    )
    return redirect(reverse("sms:dashboard") + "?tab=batch")


@sms_admin_required
@require_POST
def batch_resolve_stuck(request, pk: int):
    """
    Admin-only recovery for recipients stuck in SENDING > 5 minutes after a worker crash.
    Marks them FAILED (never auto-retries) and completes/cancels the parent job if nothing remains.
    """
    job = get_object_or_404(SmsBatchJob, pk=pk)
    now = timezone.now()
    cutoff = now - timedelta(minutes=STUCK_SENDING_MINUTES)

    with transaction.atomic():
        locked_job = SmsBatchJob.objects.select_for_update().get(pk=job.pk)
        stuck_rows = list(
            locked_job.recipients.select_for_update()
            .filter(status=SmsBatchRecipient.Status.SENDING)
            .filter(Q(claimed_at__lte=cutoff) | Q(claimed_at__isnull=True))
        )
        if not stuck_rows:
            messages.info(request, f"No stuck SENDING recipients (>5m) found on batch #{job.pk}.")
            return redirect(reverse("sms:dashboard") + "?tab=batch")

        log_source = (
            SmsMessageLog.Source.AUTO
            if locked_job.source == SmsBatchJob.Source.AUTO
            else SmsMessageLog.Source.BATCH
        )
        err_msg = "Interrupted while sending (>5m) - marked failed by Admin; verify in JustCall."
        for rec in stuck_rows:
            clean_body = sanitize_sms_gsm7(rec.rendered_body).strip()[:MAX_SMS_LENGTH]
            bhash = rec.body_hash or compute_sms_body_hash(clean_body)
            rec.status = SmsBatchRecipient.Status.FAILED
            rec.error_message = err_msg
            rec.processed_at = now
            rec.save(update_fields=["status", "error_message", "processed_at"])

            SmsMessageLog.objects.create(
                source=log_source,
                label=locked_job.label,
                batch_job=locked_job,
                medallion_no=rec.medallion_no,
                hack_license=rec.hack_license,
                driver_name=rec.driver_name,
                phone=rec.phone,
                status=SmsMessageLog.Status.FAILED,
                error_details=err_msg,
                dedup_key=rec.dedup_key,
                body_hash=bhash,
                segment_count=0,
                message_body=clean_body,
                media_urls=rec.media_urls,
                sent_by=request.user,
            )

        resolved_cnt = len(stuck_rows)
        SmsBatchJob.objects.filter(pk=locked_job.pk).update(
            failed_count=F("failed_count") + resolved_cnt
        )
        still_active = SmsBatchRecipient.objects.filter(
            job=locked_job,
            status__in=[
                SmsBatchRecipient.Status.PENDING,
                SmsBatchRecipient.Status.SENDING,
            ],
        ).exists()
        if not still_active and locked_job.status in (
            SmsBatchJob.Status.QUEUED,
            SmsBatchJob.Status.RUNNING,
        ):
            final_status = (
                SmsBatchJob.Status.CANCELLED
                if locked_job.cancel_requested
                else SmsBatchJob.Status.COMPLETED
            )
            SmsBatchJob.objects.filter(pk=locked_job.pk).update(
                status=final_status,
                finished_at=now,
            )

        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(locked_job.pk),
            action="SMS_BATCH_STUCK_MARKED_FAILED",
            diff_json={"resolved_count": resolved_cnt},
        )

    messages.success(
        request,
        f"Marked {resolved_cnt} interrupted SENDING recipient(s) as Failed on batch #{job.pk}. "
        "Verify delivery in JustCall before retrying.",
    )
    return redirect(reverse("sms:dashboard") + "?tab=batch")


@sms_write_required
@require_POST
def send_direct_sms(request):
    """Send a single direct / test SMS immediately and record it in SmsMessageLog."""
    form = DirectSmsForm(request.POST)
    if not form.is_valid():
        first_err = next(iter(form.errors.values()))[0]
        messages.error(request, first_err)
        return redirect(reverse("sms:dashboard") + "?tab=direct")

    to_phone = form.cleaned_data["to_phone"]
    body = form.cleaned_data["message"]

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=direct")

    config = JustCallSettings.get_solo()
    seg_info = estimate_sms_segments(body, has_mms=bool(media_urls))
    rec_segs = seg_info["segments"] or 1
    bhash = compute_sms_body_hash(body)

    daily_cap = int(config.daily_segment_cap or 1500)
    used_today = get_sms_segments_sent_today()
    if used_today + rec_segs > daily_cap:
        messages.error(
            request,
            f"Blocked: daily SMS segment cap reached ({used_today}/{daily_cap} used today).",
        )
        return redirect(reverse("sms:dashboard") + "?tab=direct")

    allow_override = user_is_sms_admin(request.user) and (
        (request.POST.get("allow_duplicate_override") or "").strip().lower()
        in ("1", "true", "on", "yes")
    )
    is_dup_24h = has_recent_duplicate_sms(to_phone, body)
    if is_dup_24h and not allow_override:
        messages.error(
            request,
            f"Blocked duplicate: an identical message was already sent to {to_phone} within the last 24 hours."
            + (" Check Admin override to resend." if user_is_sms_admin(request.user) else ""),
        )
        return redirect(reverse("sms:dashboard") + "?tab=direct")

    res = call_justcall_api(to_phone, body, settings_obj=config, media_urls=media_urls)
    status = SmsMessageLog.Status.SENT if res["success"] else SmsMessageLog.Status.FAILED
    log = SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="Direct / Test SMS",
        phone=to_phone,
        status=status,
        provider_message_id=res["id"],
        error_details=res["error"][:350],
        body_hash=bhash,
        segment_count=rec_segs if res["success"] else 0,
        message_body=body,
        media_urls=media_urls,
        sent_by=request.user,
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(log.pk),
        action="SMS_DIRECT_SENT" if res["success"] else "SMS_DIRECT_FAILED",
        diff_json={
            "phone": to_phone,
            "status": status,
            "has_mms": bool(media_urls),
            "segment_count": rec_segs,
            "duplicate_override": bool(is_dup_24h and allow_override),
        },
    )

    if res["success"]:
        messages.success(request, f"Direct SMS sent to {to_phone} (ID: {res['id'] or 'OK'}).")
    else:
        messages.error(request, f"Direct SMS failed: {res['error']}")
    return redirect(reverse("sms:dashboard") + "?tab=direct")


# ============================================================================
# Active Unsubscribed Drivers — JustCall Blacklist/DNM Sync & Unblock
# ============================================================================

@sms_write_required
@require_POST
def unsubscribed_sync_and_unblock(request):
    """Fetch JustCall DNM/Blacklist contacts and attempt unblock on all active drivers found."""
    res = sync_justcall_restricted_contacts(auto_unblock_active=True, actor=request.user)
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id="justcall_unsubscribed_sync",
        action="SMS_JUSTCALL_UNSUBSCRIBE_SYNC",
        diff_json={
            k: v
            for k, v in res.items()
            if k in ("success", "fetched_total", "active_restricted_found", "unblocked_count", "unblock_failed_count", "error")
        },
    )
    if not res["success"]:
        messages.error(request, f"JustCall restricted-contacts sync failed: {res['error']}")
    elif res["active_restricted_found"] == 0:
        messages.success(
            request,
            f"Checked {res['fetched_total']} JustCall restricted contact(s): 0 active drivers are currently restricted.",
        )
    else:
        msg = (
            f"Checked {res['fetched_total']} JustCall restricted contact(s): "
            f"{res['active_restricted_found']} active driver(s) found — "
            f"{res['unblocked_count']} unblocked via JustCall API"
        )
        if res["unblock_failed_count"] > 0:
            msg += f", {res['unblock_failed_count']} still restricted (may require driver to text START)."
            messages.warning(request, msg)
        else:
            messages.success(request, msg + ".")
    return redirect(reverse("sms:dashboard") + "?tab=logs")


@sms_write_required
@require_POST
def unsubscribed_unblock_single(request, pk: int):
    """Attempt to remove a single active driver's phone from JustCall DNM / Blacklist."""
    entry = get_object_or_404(SmsUnsubscribedPhone, pk=pk)
    res = unblock_justcall_contact(entry.phone)
    if res["success"]:
        mark_phone_subscribed(
            entry.phone,
            resolved_by=request.user,
            note="Unblocked manually via JustCall API",
        )
        messages.success(
            request,
            f"Removed {entry.phone} from JustCall DNM/Blacklist. "
            "Note: if the driver previously replied STOP at the carrier level, they must also text START to re-enable carrier delivery.",
        )
    else:
        messages.error(request, f"JustCall unblock failed for {entry.phone}: {res['error']}")
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(entry.pk),
        action="SMS_JUSTCALL_UNBLOCK_ATTEMPT",
        diff_json={
            "phone": entry.phone,
            "success": res["success"],
            "error": res.get("error", ""),
        },
    )
    return redirect(reverse("sms:dashboard") + "?tab=logs")


@sms_write_required
@require_POST
def unsubscribed_unblock_all(request):
    """Attempt JustCall DNM / Blacklist unblock for every currently flagged active driver."""
    active_flagged = get_active_unsubscribed_drivers()
    if not active_flagged:
        messages.info(request, "No active drivers are currently flagged as unsubscribed.")
        return redirect(reverse("sms:dashboard") + "?tab=logs")

    unblocked = 0
    failed = 0
    for row in active_flagged:
        res = unblock_justcall_contact(row["phone"])
        if res["success"]:
            mark_phone_subscribed(
                row["phone"],
                resolved_by=request.user,
                note="Bulk unblocked via JustCall API",
            )
            unblocked += 1
        else:
            failed += 1

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id="bulk_unblock",
        action="SMS_JUSTCALL_UNBLOCK_BULK",
        diff_json={"attempted": len(active_flagged), "unblocked": unblocked, "failed": failed},
    )
    if failed == 0:
        messages.success(
            request,
            f"Removed {unblocked} active driver phone(s) from JustCall DNM/Blacklist.",
        )
    else:
        messages.warning(
            request,
            f"Unblocked {unblocked} active driver phone(s); {failed} failed (may require carrier START opt-in).",
        )
    return redirect(reverse("sms:dashboard") + "?tab=logs")


# ============================================================================
# Templates CRUD
# ============================================================================

@sms_write_required
@require_POST
def template_create(request):
    form = SmsTemplateForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=templates")

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=templates")

    try:
        tpl = SmsTemplate.objects.create(
            title=form.cleaned_data["title"],
            body=form.cleaned_data["body"],
            media_urls=media_urls,
            created_by=request.user,
            updated_by=request.user,
        )
    except IntegrityError:
        messages.error(request, f"A template named '{form.cleaned_data['title']}' already exists.")
        return redirect(reverse("sms:dashboard") + "?tab=templates")

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(tpl.pk),
        action="SMS_TEMPLATE_CREATED",
        diff_json={"title": tpl.title},
    )
    messages.success(request, f"Created template '{tpl.title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


@sms_write_required
@require_POST
def template_edit(request, pk: int):
    tpl = get_object_or_404(SmsTemplate, pk=pk)
    form = SmsTemplateForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + f"?tab=templates&edit={tpl.pk}")

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + f"?tab=templates&edit={tpl.pk}")

    old_title = tpl.title
    tpl.title = form.cleaned_data["title"]
    tpl.body = form.cleaned_data["body"]
    tpl.media_urls = media_urls
    tpl.updated_by = request.user
    try:
        tpl.save()
    except IntegrityError:
        messages.error(request, f"Another template named '{tpl.title}' already exists.")
        return redirect(reverse("sms:dashboard") + f"?tab=templates&edit={tpl.pk}")

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(tpl.pk),
        action="SMS_TEMPLATE_UPDATED",
        diff_json={"old_title": old_title, "new_title": tpl.title},
    )
    messages.success(request, f"Updated template '{tpl.title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


@sms_write_required
@require_POST
def template_delete(request, pk: int):
    tpl = get_object_or_404(SmsTemplate, pk=pk)
    title = tpl.title
    tpl_id = str(tpl.pk)
    tpl.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=tpl_id,
        action="SMS_TEMPLATE_DELETED",
        diff_json={"title": title},
    )
    messages.success(request, f"Deleted template '{title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


# ============================================================================
# Automations CRUD, Dry-Run Preview & On-Demand Run
# ============================================================================

@require_module_access("sms")
@require_GET
def automations_preview(request):
    """HTMX Dry-Run preview of today's matching automated SMS reminders."""
    matches = preview_daily_automations()
    sendable_count = sum(
        1
        for m in matches
        if not m["already_sent"] and not m["missing_phone"]
    )
    return render(
        request,
        "sms/_automations_preview.html",
        {
            "matches": matches,
            "sendable_count": sendable_count,
            "today_ny": eastern_today(),
        },
    )


@sms_write_required
@require_POST
def automations_run(request):
    """Manually trigger daily SMS automations now (force=True, idempotent via dedup keys)."""
    res = run_daily_automations(actor=request.user, force=True)
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id="daily_automations",
        action="SMS_AUTOMATIONS_RUN_MANUAL",
        diff_json=res,
    )
    if res.get("skipped"):
        messages.error(request, res.get("reason") or "Daily automations skipped.")
    else:
        messages.success(
            request,
            f"Daily automations complete: {res['matched']} matched, "
            f"{res['sent']} sent, {res['failed']} failed, {res['skipped_count']} skipped.",
        )
    return redirect(reverse("sms:dashboard") + "?tab=automations")


@sms_admin_required
@require_POST
def automations_schedule_update(request):
    """Admin-only inline schedule control on /ops/sms/?tab=automations."""
    config = JustCallSettings.get_solo()
    action = (request.POST.get("action") or "save").strip().lower()
    old_enabled = config.daily_automation_enabled
    old_hour = config.daily_trigger_hour

    if action == "disable":
        config.daily_automation_enabled = False
        config.updated_by = request.user
        config.save(update_fields=["daily_automation_enabled", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id="justcall_settings",
            action="SMS_AUTOMATION_SCHEDULE_UPDATED",
            diff_json={
                "daily_automation_enabled": {"old": old_enabled, "new": False},
            },
        )
        messages.success(request, "Disabled daily automated SMS sending.")
        return redirect(reverse("sms:dashboard") + "?tab=automations")

    raw_hour = (request.POST.get("daily_trigger_hour") or "").strip()
    try:
        new_hour = int(raw_hour)
        if not (0 <= new_hour <= 23):
            raise ValueError("out of range")
    except ValueError:
        messages.error(request, "Select a valid Eastern Time schedule hour (0–23).")
        return redirect(reverse("sms:dashboard") + "?tab=automations")

    config.daily_automation_enabled = True
    config.daily_trigger_hour = new_hour
    config.updated_by = request.user
    config.save(
        update_fields=[
            "daily_automation_enabled",
            "daily_trigger_hour",
            "updated_by",
            "updated_at",
        ]
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id="justcall_settings",
        action="SMS_AUTOMATION_SCHEDULE_UPDATED",
        diff_json={
            "daily_automation_enabled": {"old": old_enabled, "new": True},
            "daily_trigger_hour": {"old": old_hour, "new": new_hour},
        },
    )
    messages.success(
        request,
        f"Saved & enabled daily automated SMS schedule ({config.trigger_window_display}).",
    )
    return redirect(reverse("sms:dashboard") + "?tab=automations")


@sms_write_required
@require_POST
def rule_create(request):
    form = SmsAutomationRuleForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=automations")

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=automations")

    rule = SmsAutomationRule.objects.create(
        title=form.cleaned_data["title"],
        rule_type=form.cleaned_data["rule_type"],
        days_before=form.cleaned_data["days_before"],
        template_body=form.cleaned_data["template_body"],
        media_urls=media_urls,
        is_active=bool(form.cleaned_data["is_active"]),
        created_by=request.user,
        updated_by=request.user,
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(rule.pk),
        action="SMS_RULE_CREATED",
        diff_json={
            "title": rule.title,
            "rule_type": rule.rule_type,
            "days_before": rule.days_before,
        },
    )
    messages.success(request, f"Created automation rule '{rule.title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations")


@sms_write_required
@require_POST
def rule_edit(request, pk: int):
    rule = get_object_or_404(SmsAutomationRule, pk=pk)
    form = SmsAutomationRuleForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + f"?tab=automations&edit={rule.pk}")

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + f"?tab=automations&edit={rule.pk}")

    rule.title = form.cleaned_data["title"]
    rule.rule_type = form.cleaned_data["rule_type"]
    rule.days_before = form.cleaned_data["days_before"]
    rule.template_body = form.cleaned_data["template_body"]
    rule.media_urls = media_urls
    rule.is_active = bool(form.cleaned_data["is_active"])
    rule.updated_by = request.user
    rule.save()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(rule.pk),
        action="SMS_RULE_UPDATED",
        diff_json={
            "title": rule.title,
            "rule_type": rule.rule_type,
            "days_before": rule.days_before,
            "is_active": rule.is_active,
        },
    )
    messages.success(request, f"Updated automation rule '{rule.title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations")


@sms_write_required
@require_POST
def rule_toggle(request, pk: int):
    rule = get_object_or_404(SmsAutomationRule, pk=pk)
    rule.is_active = not rule.is_active
    rule.updated_by = request.user
    rule.save(update_fields=["is_active", "updated_by", "updated_at"])
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(rule.pk),
        action="SMS_RULE_TOGGLED",
        diff_json={"title": rule.title, "is_active": rule.is_active},
    )
    messages.success(
        request,
        f"{'Activated' if rule.is_active else 'Paused'} automation rule '{rule.title}'.",
    )
    return redirect(reverse("sms:dashboard") + "?tab=automations")


@sms_write_required
@require_POST
def rule_delete(request, pk: int):
    rule = get_object_or_404(SmsAutomationRule, pk=pk)
    title = rule.title
    rule_id = str(rule.pk)
    rule.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=rule_id,
        action="SMS_RULE_DELETED",
        diff_json={"title": title},
    )
    messages.success(request, f"Deleted automation rule '{title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations")


# ============================================================================
# Reusable Outreach Contacts (Bosses / Management) & Monthly Outreach Rules
# ============================================================================

@sms_write_required
@require_POST
def outreach_contact_create(request):
    form = OutreachContactForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=automations#outreach-contacts")

    data = form.cleaned_data
    contact = OutreachContact.objects.create(
        name=data["name"],
        role_label=data["role_label"],
        phone=data["phone"],
        email=data["email"],
        is_active=bool(data.get("is_active", True)),
        created_by=request.user,
        updated_by=request.user,
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(contact.pk),
        action="OUTREACH_CONTACT_CREATED",
        diff_json={
            "name": contact.name,
            "role_label": contact.role_label,
            "phone": contact.phone,
            "email": contact.email,
        },
    )
    messages.success(request, f"Added outreach contact '{contact.name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations#outreach-contacts")


@sms_write_required
@require_POST
def outreach_contact_edit(request, pk: int):
    contact = get_object_or_404(OutreachContact, pk=pk)
    form = OutreachContactForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(
            reverse("sms:dashboard") + f"?tab=automations&edit_contact={contact.pk}#outreach-contacts"
        )

    data = form.cleaned_data
    contact.name = data["name"]
    contact.role_label = data["role_label"]
    contact.phone = data["phone"]
    contact.email = data["email"]
    contact.is_active = bool(data.get("is_active"))
    contact.updated_by = request.user
    contact.save()

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(contact.pk),
        action="OUTREACH_CONTACT_UPDATED",
        diff_json={
            "name": contact.name,
            "role_label": contact.role_label,
            "phone": contact.phone,
            "email": contact.email,
            "is_active": contact.is_active,
        },
    )
    messages.success(request, f"Updated outreach contact '{contact.name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations#outreach-contacts")


@sms_write_required
@require_POST
def outreach_contact_toggle(request, pk: int):
    contact = get_object_or_404(OutreachContact, pk=pk)
    contact.is_active = not contact.is_active
    contact.updated_by = request.user
    contact.save(update_fields=["is_active", "updated_by", "updated_at"])
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(contact.pk),
        action="OUTREACH_CONTACT_TOGGLED",
        diff_json={"name": contact.name, "is_active": contact.is_active},
    )
    messages.success(
        request,
        f"{'Activated' if contact.is_active else 'Paused'} outreach contact '{contact.name}'.",
    )
    return redirect(reverse("sms:dashboard") + "?tab=automations#outreach-contacts")


@sms_write_required
@require_POST
def outreach_contact_delete(request, pk: int):
    contact = get_object_or_404(OutreachContact, pk=pk)
    name = contact.name
    cid = str(contact.pk)
    contact.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=cid,
        action="OUTREACH_CONTACT_DELETED",
        diff_json={"name": name},
    )
    messages.success(request, f"Deleted outreach contact '{name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations#outreach-contacts")


@sms_write_required
@require_POST
def monthly_rule_create(request):
    form = MonthlyOutreachRuleForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")

    data = form.cleaned_data
    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")

    uploaded_inline = request.FILES.get("inline_image")
    processed_inline = None
    if uploaded_inline is not None:
        try:
            processed_inline = process_inline_email_image(uploaded_inline)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")

    with transaction.atomic():
        rule = MonthlyOutreachRule.objects.create(
            title=data["title"],
            channel=data["channel"],
            days_of_month=data["days_of_month"],
            trigger_time=data["trigger_time"],
            audience_spec=form.build_audience_spec(),
            dedupe_by_phone=bool(data.get("dedupe_by_phone", True)),
            sms_body=data.get("sms_body", ""),
            media_urls=media_urls,
            email_subject=data.get("email_subject", ""),
            email_body=data.get("email_body", ""),
            inline_image_position=data.get("inline_image_position") or InlineImagePosition.BOTTOM,
            inline_image_alt=data.get("inline_image_alt", ""),
            is_active=bool(data.get("is_active")),
            created_by=request.user,
            updated_by=request.user,
        )
        if processed_inline is not None:
            rule.inline_image.save(processed_inline.name, processed_inline, save=True)
        extra_contacts = data.get("extra_contact_ids")
        if extra_contacts is not None:
            rule.extra_contacts.set(extra_contacts)
        skipped_today = apply_past_time_save_guard(rule)

        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(rule.pk),
            action="MONTHLY_OUTREACH_RULE_CREATED",
            diff_json={
                "title": rule.title,
                "channel": rule.channel,
                "days_of_month": rule.days_of_month,
                "trigger_time": rule.trigger_time.strftime("%H:%M"),
                "audience_spec": rule.audience_spec,
                "extra_contact_ids": list(rule.extra_contacts.values_list("pk", flat=True)),
                "is_active": rule.is_active,
            },
        )

    note = ""
    if skipped_today:
        next_run = compute_next_monthly_run_et(rule)
        next_str = next_run.strftime("%b %d, %Y %I:%M %p %Z") if next_run else "next month"
        note = (
            f" Today's scheduled time already passed — next automatic send is {next_str} "
            "(use Run Now if you want to send today)."
        )
    messages.success(request, f"Created monthly outreach rule '{rule.title}'.{note}")
    return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")


@sms_write_required
@require_POST
def monthly_rule_edit(request, pk: int):
    rule = get_object_or_404(MonthlyOutreachRule, pk=pk)
    form = MonthlyOutreachRuleForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(
            reverse("sms:dashboard") + f"?tab=automations&edit_monthly={rule.pk}#monthly-outreach"
        )

    data = form.cleaned_data
    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(
            reverse("sms:dashboard") + f"?tab=automations&edit_monthly={rule.pk}#monthly-outreach"
        )

    uploaded_inline = request.FILES.get("inline_image")
    processed_inline = None
    if uploaded_inline is not None:
        try:
            processed_inline = process_inline_email_image(uploaded_inline)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(
                reverse("sms:dashboard") + f"?tab=automations&edit_monthly={rule.pk}#monthly-outreach"
            )

    with transaction.atomic():
        rule.title = data["title"]
        rule.channel = data["channel"]
        rule.days_of_month = data["days_of_month"]
        rule.trigger_time = data["trigger_time"]
        rule.audience_spec = form.build_audience_spec()
        rule.dedupe_by_phone = bool(data.get("dedupe_by_phone", True))
        rule.sms_body = data.get("sms_body", "")
        rule.media_urls = media_urls
        rule.email_subject = data.get("email_subject", "")
        rule.email_body = data.get("email_body", "")
        rule.inline_image_position = (
            data.get("inline_image_position") or InlineImagePosition.BOTTOM
        )
        rule.inline_image_alt = data.get("inline_image_alt", "")
        rule.is_active = bool(data.get("is_active"))
        rule.updated_by = request.user
        rule.save()

        if data.get("remove_inline_image") and processed_inline is None:
            if rule.has_inline_image:
                rule.inline_image.delete(save=True)
        elif processed_inline is not None:
            if rule.has_inline_image:
                rule.inline_image.delete(save=False)
            rule.inline_image.save(processed_inline.name, processed_inline, save=True)

        extra_contacts = data.get("extra_contact_ids")
        rule.extra_contacts.set(extra_contacts if extra_contacts is not None else [])
        skipped_today = apply_past_time_save_guard(rule)

        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(rule.pk),
            action="MONTHLY_OUTREACH_RULE_UPDATED",
            diff_json={
                "title": rule.title,
                "channel": rule.channel,
                "days_of_month": rule.days_of_month,
                "trigger_time": rule.trigger_time.strftime("%H:%M"),
                "audience_spec": rule.audience_spec,
                "extra_contact_ids": list(rule.extra_contacts.values_list("pk", flat=True)),
                "is_active": rule.is_active,
            },
        )

    note = ""
    if skipped_today:
        next_run = compute_next_monthly_run_et(rule)
        next_str = next_run.strftime("%b %d, %Y %I:%M %p %Z") if next_run else "next month"
        note = (
            f" Today's scheduled time already passed — next automatic send is {next_str} "
            "(use Run Now if you want to send today)."
        )
    messages.success(request, f"Updated monthly outreach rule '{rule.title}'.{note}")
    return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")


@sms_write_required
@require_POST
def monthly_rule_toggle(request, pk: int):
    rule = get_object_or_404(MonthlyOutreachRule, pk=pk)
    rule.is_active = not rule.is_active
    rule.updated_by = request.user
    rule.save(update_fields=["is_active", "updated_by", "updated_at"])
    skipped_today = apply_past_time_save_guard(rule) if rule.is_active else False
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(rule.pk),
        action="MONTHLY_OUTREACH_RULE_TOGGLED",
        diff_json={"title": rule.title, "is_active": rule.is_active},
    )
    note = ""
    if skipped_today:
        next_run = compute_next_monthly_run_et(rule)
        next_str = next_run.strftime("%b %d, %Y %I:%M %p %Z") if next_run else "next month"
        note = f" Today's scheduled time already passed — next automatic send is {next_str}."
    messages.success(
        request,
        f"{'Activated' if rule.is_active else 'Paused'} monthly outreach rule '{rule.title}'.{note}",
    )
    return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")


@sms_write_required
@require_POST
def monthly_rule_delete(request, pk: int):
    rule = get_object_or_404(MonthlyOutreachRule, pk=pk)
    title = rule.title
    rid = str(rule.pk)
    rule.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=rid,
        action="MONTHLY_OUTREACH_RULE_DELETED",
        diff_json={"title": title},
    )
    messages.success(request, f"Deleted monthly outreach rule '{title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")


@require_module_access("sms")
@require_GET
def monthly_rule_preview(request, pk: int):
    """HTMX Dry-Run preview for a MonthlyOutreachRule (fleet + Bosses/Extra Contacts)."""
    rule = get_object_or_404(
        MonthlyOutreachRule.objects.prefetch_related("extra_contacts"),
        pk=pk,
    )
    preview = preview_monthly_outreach_rule(rule)
    return render(
        request,
        "sms/_monthly_outreach_preview.html",
        {"preview": preview, "rule": rule},
    )


@sms_write_required
@require_POST
def monthly_rule_run(request, pk: int):
    """Manually enqueue a MonthlyOutreachRule immediately for background worker dispatch."""
    rule = get_object_or_404(MonthlyOutreachRule, pk=pk)
    queued_parts: list[str] = []
    errors: list[str] = []

    if rule.uses_sms:
        sms_res = enqueue_due_monthly_sms_rules(
            rule_id=rule.pk,
            force=True,
            actor=request.user,
        )
        if sms_res.get("skipped"):
            errors.append(sms_res.get("reason") or "SMS skipped.")
        elif sms_res.get("jobs"):
            job = sms_res["jobs"][0]
            queued_parts.append(
                f"SMS batch #{job.pk} ({job.total_count} recipient"
                f"{'s' if job.total_count != 1 else ''}, ~{job.estimated_segments} segs)"
            )

    if rule.uses_email:
        email_res = enqueue_due_monthly_email_rules(
            rule_id=rule.pk,
            force=True,
            actor=request.user,
        )
        if email_res.get("skipped"):
            errors.append(email_res.get("reason") or "Email skipped.")
        elif email_res.get("campaigns"):
            camp = email_res["campaigns"][0]
            queued_parts.append(
                f"Email campaign #{camp.pk} ({camp.total_recipients} recipient"
                f"{'s' if camp.total_recipients != 1 else ''})"
            )

    if queued_parts:
        messages.success(
            request,
            f"Queued '{rule.title}': "
            + " and ".join(queued_parts)
            + ". Background workers will dispatch shortly.",
        )
    for err in errors:
        messages.error(request, err)
    if not queued_parts and not errors:
        messages.info(request, f"No sendable content was queued for '{rule.title}'.")
    return redirect(reverse("sms:dashboard") + "?tab=automations#monthly-outreach")


# ============================================================================
# Delivery Log CSV Export
# ============================================================================

@require_module_access("sms")
@require_GET
def export_logs_csv(request):
    """Export filtered SmsMessageLog entries to CSV with Eastern Time timestamps."""
    logs_qs, _ = _build_filtered_logs_queryset(request)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="justcall_sms_logs_{today_str}.csv"'
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Timestamp (ET)",
            "Source",
            "Label",
            "Medallion",
            "Hack License",
            "Driver Name",
            "Phone",
            "Status",
            "Provider Message ID",
            "Error Details",
            "Message Body",
            "Media URLs",
            "Sent By",
        ]
    )
    for log in logs_qs:
        writer.writerow(
            [
                sanitize_csv_cell(format_est_csv_datetime(log.created_at)),
                sanitize_csv_cell(log.get_source_display()),
                sanitize_csv_cell(log.label),
                sanitize_csv_cell(log.medallion_no),
                sanitize_csv_cell(log.hack_license),
                sanitize_csv_cell(log.driver_name),
                sanitize_csv_cell(log.phone),
                sanitize_csv_cell(log.get_status_display()),
                sanitize_csv_cell(log.provider_message_id),
                sanitize_csv_cell(log.error_details),
                sanitize_csv_cell(log.message_body),
                sanitize_csv_cell(log.media_urls),
                sanitize_csv_cell(log.sent_by.username if log.sent_by else ""),
            ]
        )
    return response


# ============================================================================
# Admin Settings -> JustCall SMS (/ops/settings/justcall/)
# ============================================================================

@admin_required
def justcall_settings(request):
    """Admin-only configuration page for JustCall SMS API credentials, pacing, and daily schedule."""
    config = JustCallSettings.get_solo()

    if request.method == "POST":
        form = JustCallSettingsForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            raw_key = (data.get("api_key") or "").strip()
            raw_secret = (data.get("api_secret") or "").strip()
            key_updated = bool(raw_key)
            secret_updated = bool(raw_secret)

            if data.get("max_segments_per_job") is None:
                data["max_segments_per_job"] = config.max_segments_per_job
            if data.get("daily_segment_cap") is None:
                data["daily_segment_cap"] = config.daily_segment_cap

            diff: dict = {}
            for field_name in (
                "is_enabled",
                "from_number",
                "pacing_ms",
                "max_segments_per_job",
                "daily_segment_cap",
                "daily_automation_enabled",
                "daily_trigger_hour",
            ):
                old_val = getattr(config, field_name)
                new_val = data[field_name]
                if old_val != new_val:
                    diff[field_name] = {"old": old_val, "new": new_val}

            with transaction.atomic():
                config.is_enabled = bool(data["is_enabled"])
                config.from_number = data["from_number"]
                config.pacing_ms = int(data["pacing_ms"])
                config.max_segments_per_job = int(data["max_segments_per_job"])
                config.daily_segment_cap = int(data["daily_segment_cap"])
                config.daily_automation_enabled = bool(data["daily_automation_enabled"])
                config.daily_trigger_hour = int(data["daily_trigger_hour"])
                if key_updated:
                    config.set_api_key(raw_key)
                    diff["api_key_updated"] = True
                if secret_updated:
                    config.set_api_secret(raw_secret)
                    diff["api_secret_updated"] = True
                config.updated_by = request.user
                config.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="sms",
                    record_id="justcall_settings",
                    action="JUSTCALL_SETTINGS_UPDATED",
                    diff_json=diff,
                )

            messages.success(
                request,
                "Saved JustCall SMS settings."
                + (
                    " Credentials encrypted and updated."
                    if (key_updated or secret_updated)
                    else ""
                ),
            )
            return redirect("sms_settings:justcall_settings")
    else:
        form = JustCallSettingsForm(
            initial={
                "is_enabled": config.is_enabled,
                "from_number": config.from_number,
                "pacing_ms": config.pacing_ms,
                "max_segments_per_job": config.max_segments_per_job,
                "daily_segment_cap": config.daily_segment_cap,
                "daily_automation_enabled": config.daily_automation_enabled,
                "daily_trigger_hour": config.daily_trigger_hour,
            }
        )

    return render(
        request,
        "sms/justcall_settings.html",
        {
            "config": config,
            "form": form,
            "sms_segments_today": get_sms_segments_sent_today(),
        },
    )


@admin_required
@require_POST
def justcall_settings_test(request):
    """Admin-only Send Test SMS button inside /ops/settings/justcall/ (bypasses 24h dup guard)."""
    form = DirectSmsForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect("sms_settings:justcall_settings")

    to_phone = form.cleaned_data["to_phone"]
    body = form.cleaned_data["message"]
    seg_info = estimate_sms_segments(body)
    bhash = compute_sms_body_hash(body)
    res = call_justcall_api(to_phone, body)
    status = SmsMessageLog.Status.SENT if res["success"] else SmsMessageLog.Status.FAILED

    SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="Admin Settings Test SMS",
        phone=to_phone,
        status=status,
        provider_message_id=res["id"],
        error_details=res["error"][:350],
        body_hash=bhash,
        segment_count=(seg_info["segments"] or 1) if res["success"] else 0,
        message_body=body,
        sent_by=request.user,
    )

    if res["success"]:
        messages.success(request, f"Test SMS sent to {to_phone} (ID: {res['id'] or 'OK'}).")
    else:
        messages.error(request, f"Test SMS failed: {res['error']}")
    return redirect("sms_settings:justcall_settings")


# ============================================================================
# Driver Emailing Campaigns, Templates & Delivery Logs
# ============================================================================

@require_module_access("sms")
@require_GET
def email_inline_image_view(request, kind: str, pk: int):
    """
    Authenticated inline image preview route (/ops/sms/email/image/<kind>/<pk>/)
    serving stored images for EmailCampaign and EmailTemplate without exposing raw media URLs publicly.
    """
    kind_norm = (kind or "").strip().lower()
    if kind_norm == "campaign":
        obj = get_object_or_404(EmailCampaign, pk=pk)
    elif kind_norm == "template":
        obj = get_object_or_404(EmailTemplate, pk=pk)
    elif kind_norm == "monthly_rule":
        obj = get_object_or_404(MonthlyOutreachRule, pk=pk)
    else:
        raise Http404("Unknown inline image kind.")

    if not obj.has_inline_image:
        raise Http404("Inline image not found.")

    try:
        file_handle = obj.inline_image.open("rb")
        header = file_handle.read(16)
        file_handle.seek(0)
    except (FileNotFoundError, OSError):
        raise Http404("Inline image not found.")

    subtype = _detect_image_subtype(header, obj.inline_image.name)
    response = FileResponse(file_handle, content_type=f"image/{subtype}")
    response["Cache-Control"] = "private, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@sms_write_required
@require_POST
def email_preview_send(request):
    """Send 1 live test/preview email to the staff member before blasting the fleet."""
    raw_to = (request.POST.get("preview_to_email") or request.user.email or "").strip()
    to_email = clean_email(raw_to)
    if not to_email:
        return JsonResponse(
            {"success": False, "error": "Enter a valid destination email for the preview send."},
            status=400,
        )

    subject = (request.POST.get("subject") or "").strip()[:255]
    body = (request.POST.get("body") or "").strip()
    if not subject or not body:
        return JsonResponse(
            {"success": False, "error": "Both subject and message body are required for preview."},
            status=400,
        )

    pos = (request.POST.get("inline_image_position") or InlineImagePosition.BOTTOM).strip().upper()
    if pos not in InlineImagePosition.values:
        pos = InlineImagePosition.BOTTOM
    alt = (request.POST.get("inline_image_alt") or "").strip()[:160]

    sample_driver = None
    raw_sample = (request.POST.get("sample_driver_json") or "").strip()
    if raw_sample:
        try:
            parsed = json.loads(raw_sample)
            if isinstance(parsed, dict):
                sample_driver = parsed
        except json.JSONDecodeError:
            sample_driver = None

    uploaded_img = request.FILES.get("inline_image")
    inline_payload = None
    if uploaded_img is None:
        source_tpl_id = (request.POST.get("source_template_id") or "").strip()
        keep_tpl_img = (request.POST.get("keep_template_image") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
        if source_tpl_id.isdigit() and keep_tpl_img:
            tpl = EmailTemplate.objects.filter(pk=int(source_tpl_id)).first()
            if tpl is not None and tpl.has_inline_image:
                inline_payload = load_inline_image_payload(
                    tpl.inline_image, cid_seed=f"tpl-{tpl.pk}"
                )

    res = send_test_driver_email(
        to_email,
        actor=request.user,
        subject=subject,
        body_text=body,
        context_vars=sample_driver,
        uploaded_image=uploaded_img,
        inline_image_payload=inline_payload,
        inline_image_position=pos,
        inline_image_alt=alt,
    )
    if not res["success"]:
        return JsonResponse({"success": False, "error": res["error"]}, status=400)
    delivery = DriverEmailSettings.get_solo().delivery_status
    return JsonResponse(
        {
            "success": True,
            "message": f"Preview email sent to {to_email} via {delivery['provider_label']}.",
        }
    )


@sms_write_required
@require_POST
def email_campaign_create(request):
    """Create a queued or scheduled EmailCampaign from the Send / Schedule Email tab."""
    subject = (request.POST.get("subject") or "").strip()[:255]
    body = (request.POST.get("body") or "").strip()
    label = (request.POST.get("label") or "").strip()[:150] or "Driver Email Campaign"
    raw_recipients_json = (request.POST.get("recipients_json") or "").strip()
    raw_missing_json = (request.POST.get("missing_recipients_json") or "").strip()
    raw_audience_spec_json = (request.POST.get("audience_spec_json") or "").strip()
    raw_scheduled_for = (request.POST.get("scheduled_for") or "").strip()
    refresh_at_send = (request.POST.get("refresh_recipients_at_send") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    if not subject:
        messages.error(request, "Email subject is required.")
        return redirect(reverse("sms:dashboard") + "?tab=email")
    if not body:
        messages.error(request, "Email message body is required.")
        return redirect(reverse("sms:dashboard") + "?tab=email")

    try:
        scheduled_dt = parse_eastern_schedule_datetime(raw_scheduled_for)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=email")

    if scheduled_dt is not None and scheduled_dt <= timezone.now():
        messages.error(request, "Scheduled send date & time (Eastern Time) must be in the future.")
        return redirect(reverse("sms:dashboard") + "?tab=email")

    audience_spec = {}
    if raw_audience_spec_json:
        try:
            parsed_spec = json.loads(raw_audience_spec_json)
            if isinstance(parsed_spec, dict):
                audience_spec = parsed_spec
        except json.JSONDecodeError:
            audience_spec = {}

    try:
        parsed_recipients = json.loads(raw_recipients_json) if raw_recipients_json else []
        parsed_missing = json.loads(raw_missing_json) if raw_missing_json else []
    except json.JSONDecodeError:
        messages.error(request, "Invalid recipients payload.")
        return redirect(reverse("sms:dashboard") + "?tab=email")

    is_scheduled = scheduled_dt is not None
    if not parsed_recipients and not (is_scheduled and refresh_at_send and audience_spec):
        messages.error(
            request,
            "Resolve and select at least one matched driver with an email address.",
        )
        return redirect(reverse("sms:dashboard") + "?tab=email")

    if parsed_recipients and not any(clean_email(r.get("email")) for r in parsed_recipients if isinstance(r, dict)):
        if not (is_scheduled and refresh_at_send and audience_spec):
            messages.error(request, "None of the selected drivers have a valid email address.")
            return redirect(reverse("sms:dashboard") + "?tab=email")

    uploaded_img = request.FILES.get("inline_image")
    processed_inline = None
    if uploaded_img is not None:
        try:
            processed_inline = process_inline_email_image(uploaded_img)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(reverse("sms:dashboard") + "?tab=email")

    source_tpl = None
    source_tpl_id = (request.POST.get("source_template_id") or "").strip()
    if source_tpl_id.isdigit():
        source_tpl = EmailTemplate.objects.filter(pk=int(source_tpl_id)).first()

    if "keep_template_image_present" in request.POST:
        keep_tpl_img = (request.POST.get("keep_template_image") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
    else:
        keep_tpl_img = True

    inline_pos = (request.POST.get("inline_image_position") or InlineImagePosition.BOTTOM).strip().upper()
    inline_alt = (request.POST.get("inline_image_alt") or "").strip()[:160]

    campaign = create_email_campaign(
        subject=subject,
        body=body,
        label=label,
        recipients=parsed_recipients if isinstance(parsed_recipients, list) else [],
        missing_contact=parsed_missing if isinstance(parsed_missing, list) else [],
        audience_spec=audience_spec,
        scheduled_for=scheduled_dt,
        refresh_recipients_at_send=refresh_at_send,
        inline_image_file=processed_inline,
        source_template=source_tpl,
        keep_template_image=keep_tpl_img,
        inline_image_position=inline_pos,
        inline_image_alt=inline_alt,
        created_by=request.user,
    )

    if campaign.is_scheduled:
        sched_et = to_eastern(campaign.scheduled_for).strftime("%b %d, %Y %I:%M %p %Z")
        messages.success(
            request,
            f"Scheduled Email campaign #{campaign.pk} ({campaign.label}) for {sched_et}"
            + (" (audience will refresh at send time)." if campaign.refresh_recipients_at_send else "."),
        )
        return redirect(reverse("sms:dashboard") + "?tab=scheduled")

    messages.success(
        request,
        f"Queued Email campaign #{campaign.pk} ({campaign.label}) for "
        f"{campaign.total_recipients} driver(s)"
        + (f" ({campaign.skipped_count} skipped without email)." if campaign.skipped_count else "."),
    )
    return redirect(reverse("sms:dashboard") + "?tab=email")


@require_module_access("sms")
@require_GET
def email_campaigns_partial(request):
    """HTMX polling partial for Recent Driver Email Campaigns."""
    ctx = _recent_email_campaigns_context()
    ctx["can_write"] = user_can_write_sms(request.user)
    return render(request, "sms/_email_campaigns_panel.html", ctx)


@sms_write_required
@require_POST
def email_campaign_cancel(request, pk: int):
    """Cancel a SCHEDULED, QUEUED, or SENDING EmailCampaign."""
    campaign = get_object_or_404(EmailCampaign, pk=pk)
    was_scheduled = campaign.is_scheduled
    if campaign.is_cancellable:
        with transaction.atomic():
            campaign.cancel_requested = True
            update_fields = ["cancel_requested"]
            if campaign.status in (EmailCampaign.Status.SCHEDULED, EmailCampaign.Status.QUEUED):
                campaign.status = EmailCampaign.Status.CANCELLED
                campaign.completed_at = timezone.now()
                campaign.recipients.filter(status=EmailRecipientLog.Status.PENDING).update(
                    status=EmailRecipientLog.Status.CANCELLED
                )
                update_fields.extend(["status", "completed_at"])
            campaign.save(update_fields=update_fields)
            AuditLog.objects.create(
                actor=request.user,
                module="sms",
                record_id=str(campaign.pk),
                action="EMAIL_CAMPAIGN_CANCELLED",
                diff_json={"label": campaign.label, "status": campaign.status},
            )
        messages.success(
            request,
            f"{'Cancelled scheduled' if was_scheduled else 'Stop requested for'} Email campaign #{campaign.pk}.",
        )
    fallback = reverse("sms:dashboard") + ("?tab=scheduled" if was_scheduled else "?tab=email")
    return redirect(_safe_ops_next(request, fallback))


@sms_write_required
@require_POST
def email_campaign_reschedule(request, pk: int):
    """Update scheduled_for and refresh_recipients_at_send on a SCHEDULED EmailCampaign."""
    campaign = get_object_or_404(EmailCampaign, pk=pk)
    if not campaign.is_scheduled:
        messages.error(request, "Only pending scheduled email campaigns can be rescheduled.")
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    raw_scheduled_for = (request.POST.get("scheduled_for") or "").strip()
    try:
        new_dt = parse_eastern_schedule_datetime(raw_scheduled_for)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    if new_dt is None or new_dt <= timezone.now():
        messages.error(request, "New scheduled time (Eastern Time) must be in the future.")
        return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))

    old_dt = campaign.scheduled_for
    if "refresh_present" in request.POST:
        refresh_flag = (request.POST.get("refresh_recipients_at_send") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
    else:
        refresh_flag = campaign.refresh_recipients_at_send

    with transaction.atomic():
        campaign.scheduled_for = new_dt
        campaign.refresh_recipients_at_send = refresh_flag
        campaign.save(update_fields=["scheduled_for", "refresh_recipients_at_send"])
        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(campaign.pk),
            action="EMAIL_CAMPAIGN_RESCHEDULED",
            diff_json={
                "old_scheduled_for": old_dt.isoformat() if old_dt else None,
                "new_scheduled_for": new_dt.isoformat(),
                "refresh_recipients_at_send": refresh_flag,
            },
        )
    sched_et = to_eastern(new_dt).strftime("%b %d, %Y %I:%M %p %Z")
    messages.success(request, f"Rescheduled Email campaign #{campaign.pk} to {sched_et}.")
    return redirect(_safe_ops_next(request, reverse("sms:dashboard") + "?tab=scheduled"))


@sms_write_required
@require_POST
def email_template_create(request):
    form = EmailTemplateForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=templates")

    uploaded_img = request.FILES.get("inline_image")
    processed_img = None
    if uploaded_img is not None:
        try:
            processed_img = process_inline_email_image(uploaded_img)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(reverse("sms:dashboard") + "?tab=templates")

    try:
        tpl = EmailTemplate.objects.create(
            name=form.cleaned_data["name"],
            subject=form.cleaned_data["subject"],
            body=form.cleaned_data["body"],
            category=form.cleaned_data["category"],
            is_active=bool(form.cleaned_data.get("is_active", True)),
            inline_image_position=form.cleaned_data["inline_image_position"],
            inline_image_alt=form.cleaned_data["inline_image_alt"],
            created_by=request.user,
            updated_by=request.user,
        )
    except IntegrityError:
        messages.error(
            request, f"An email template named '{form.cleaned_data['name']}' already exists."
        )
        return redirect(reverse("sms:dashboard") + "?tab=templates")

    if processed_img is not None:
        tpl.inline_image.save(processed_img.name, processed_img, save=True)

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(tpl.pk),
        action="EMAIL_TEMPLATE_CREATED",
        diff_json={
            "name": tpl.name,
            "subject": tpl.subject,
            "has_inline_image": tpl.has_inline_image,
        },
    )
    messages.success(request, f"Created email template '{tpl.name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


@sms_write_required
@require_POST
def email_template_edit(request, pk: int):
    tpl = get_object_or_404(EmailTemplate, pk=pk)
    form = EmailTemplateForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + f"?tab=templates&edit_email={tpl.pk}")

    uploaded_img = request.FILES.get("inline_image")
    processed_img = None
    if uploaded_img is not None:
        try:
            processed_img = process_inline_email_image(uploaded_img)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(reverse("sms:dashboard") + f"?tab=templates&edit_email={tpl.pk}")

    old_name = tpl.name
    tpl.name = form.cleaned_data["name"]
    tpl.subject = form.cleaned_data["subject"]
    tpl.body = form.cleaned_data["body"]
    tpl.category = form.cleaned_data["category"]
    tpl.is_active = bool(form.cleaned_data.get("is_active"))
    tpl.inline_image_position = form.cleaned_data["inline_image_position"]
    tpl.inline_image_alt = form.cleaned_data["inline_image_alt"]
    tpl.updated_by = request.user
    try:
        tpl.save()
    except IntegrityError:
        messages.error(
            request, f"Another email template named '{tpl.name}' already exists."
        )
        return redirect(reverse("sms:dashboard") + f"?tab=templates&edit_email={tpl.pk}")

    if form.cleaned_data.get("remove_inline_image") and processed_img is None:
        if tpl.has_inline_image:
            tpl.inline_image.delete(save=True)
    elif processed_img is not None:
        if tpl.has_inline_image:
            tpl.inline_image.delete(save=False)
        tpl.inline_image.save(processed_img.name, processed_img, save=True)

    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(tpl.pk),
        action="EMAIL_TEMPLATE_UPDATED",
        diff_json={
            "old_name": old_name,
            "new_name": tpl.name,
            "has_inline_image": tpl.has_inline_image,
        },
    )
    messages.success(request, f"Updated email template '{tpl.name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


@sms_write_required
@require_POST
def email_template_delete(request, pk: int):
    tpl = get_object_or_404(EmailTemplate, pk=pk)
    name = tpl.name
    tpl_id = str(tpl.pk)
    tpl.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=tpl_id,
        action="EMAIL_TEMPLATE_DELETED",
        diff_json={"name": name},
    )
    messages.success(request, f"Deleted email template '{name}'.")
    return redirect(reverse("sms:dashboard") + "?tab=templates")


@require_module_access("sms")
@require_GET
def export_email_logs_csv(request):
    """Export filtered EmailRecipientLog entries to CSV with Eastern Time timestamps."""
    logs_qs, _ = _build_filtered_email_logs_queryset(request)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="driver_email_logs_{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Created (ET)",
            "Sent (ET)",
            "Campaign",
            "Medallion",
            "Hack License",
            "Driver Name",
            "Email Address",
            "Status",
            "Subject",
            "Error Message",
        ]
    )
    for log in logs_qs:
        writer.writerow(
            [
                sanitize_csv_cell(format_est_csv_datetime(log.created_at)),
                sanitize_csv_cell(format_est_csv_datetime(log.sent_at)),
                sanitize_csv_cell(log.campaign.label if log.campaign else ""),
                sanitize_csv_cell(log.medallion_no),
                sanitize_csv_cell(log.driver_hack),
                sanitize_csv_cell(log.driver_name),
                sanitize_csv_cell(log.email_address),
                sanitize_csv_cell(log.get_status_display()),
                sanitize_csv_cell(log.rendered_subject),
                sanitize_csv_cell(log.error_message),
            ]
        )
    return response


# ============================================================================
# Admin Settings -> Driver Email (Google Workspace Gmail API) (/ops/settings/driver-email/)
# ============================================================================

@admin_required
def driver_email_settings(request):
    """Admin-only configuration page for Driver Emailing (drive@qmltaxi.com via Gmail API)."""
    config = DriverEmailSettings.get_solo()
    notifications_smtp = SmtpSettings.get_solo()

    if request.method == "POST":
        form = DriverEmailSettingsForm(request.POST, request.FILES)
        if form.is_valid():
            data = form.cleaned_data
            raw_sa_json = (data.get("service_account_json") or "").strip()
            clear_override = bool(data.get("clear_service_account_override")) and not raw_sa_json

            diff: dict = {}
            for field_name in (
                "is_enabled",
                "from_email",
                "from_display_name",
                "reply_to",
                "daily_send_cap",
                "batch_size",
                "pacing_ms",
            ):
                old_val = getattr(config, field_name)
                new_val = data[field_name]
                if old_val != new_val:
                    diff[field_name] = {"old": old_val, "new": new_val}

            with transaction.atomic():
                config.is_enabled = bool(data["is_enabled"])
                config.from_email = data["from_email"]
                config.from_display_name = data["from_display_name"]
                config.reply_to = data["reply_to"]
                config.daily_send_cap = int(data["daily_send_cap"])
                config.batch_size = int(data["batch_size"])
                config.pacing_ms = int(data["pacing_ms"])
                if raw_sa_json:
                    config.set_service_account_json(raw_sa_json)
                    diff["service_account_override_updated"] = True
                    diff["service_account_client_email"] = config.service_account_client_email
                elif clear_override and config.has_service_account_override:
                    config.clear_service_account_override()
                    diff["service_account_override_cleared"] = True
                config.updated_by = request.user
                config.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="sms",
                    record_id="driver_email_settings",
                    action="DRIVER_EMAIL_SETTINGS_UPDATED",
                    diff_json=diff,
                )

            messages.success(
                request,
                "Saved Driver Email settings."
                + (" Service Account override updated and encrypted." if raw_sa_json else "")
                + (" Reverted to shared Email Settings Service Account." if clear_override else ""),
            )
            return redirect("driver_email_settings:settings")
    else:
        form = DriverEmailSettingsForm(
            initial={
                "is_enabled": config.is_enabled,
                "from_email": config.effective_from_email,
                "from_display_name": config.from_display_name,
                "reply_to": config.reply_to,
                "daily_send_cap": config.daily_send_cap,
                "batch_size": config.batch_size,
                "pacing_ms": config.pacing_ms,
            }
        )

    delivery_status = config.delivery_status
    return render(
        request,
        "sms/driver_email_settings.html",
        {
            "config": config,
            "form": form,
            "delivery_status": delivery_status,
            "notifications_smtp": notifications_smtp,
            "sent_last_24h": get_emails_sent_last_24h(),
        },
    )


@admin_required
@require_POST
def driver_email_settings_test(request):
    """Admin-only 1-click Send Test Email verification inside /ops/settings/driver-email/."""
    form = DriverTestEmailForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect("driver_email_settings:settings")

    res = send_test_driver_email(
        form.cleaned_data["to_email"],
        actor=request.user,
        uploaded_image=request.FILES.get("inline_image"),
    )
    if res["success"]:
        delivery = DriverEmailSettings.get_solo().delivery_status
        messages.success(
            request,
            f"Verification email sent to {form.cleaned_data['to_email']} via {delivery['provider_label']}.",
        )
    else:
        messages.error(request, f"Test email failed: {res['error']}")
    return redirect("driver_email_settings:settings")
