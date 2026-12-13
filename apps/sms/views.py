import csv
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.modules import is_admin_user
from apps.core.permissions import admin_required, require_module_access
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_csv_datetime
from apps.sms.forms import (
    DirectSmsForm,
    JustCallSettingsForm,
    SmsAutomationRuleForm,
    SmsOptOutForm,
    SmsTemplateForm,
)
from apps.sms.models import (
    MAX_SMS_LENGTH,
    JustCallSettings,
    SmsAutomationRule,
    SmsBatchJob,
    SmsBatchRecipient,
    SmsMediaAsset,
    SmsMessageLog,
    SmsOptOut,
    SmsTemplate,
)
from apps.sms.permissions import sms_write_required, user_can_write_sms
from apps.sms.services import (
    call_justcall_api,
    clean_phone,
    get_active_fleet_sms_drivers,
    get_upcoming_due_drivers,
    parse_pasted_tokens,
    preview_daily_automations,
    resolve_sms_template,
    run_daily_automations,
    sanitize_csv_cell,
    save_uploaded_mms_files,
)

VALID_SMS_TABS = ("batch", "direct", "upcoming", "templates", "automations", "logs", "optouts")
MERGE_TAGS = ("{NAME}", "{MEDALLION}", "{INSPECTION}", "{MILERUN}", "{STATE_INSPECTION}")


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


def _spawn_background_sms_worker() -> None:
    """
    Spawn a detached process_sms_queue runner so Gunicorn returns immediately.
    Skipped automatically during pytest (IS_TESTING=True).
    """
    if getattr(settings, "IS_TESTING", False):
        return
    manage_py = str(settings.BASE_DIR / "manage.py")
    cmd = [sys.executable, manage_py, "process_sms_queue"]
    try:
        if os.name != "nt" and shutil.which("flock"):
            full_cmd = ["flock", "-n", "/tmp/fleet2_sms_queue.lock"] + cmd
            subprocess.Popen(
                full_cmd,
                cwd=str(settings.BASE_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            subprocess.Popen(
                cmd,
                cwd=str(settings.BASE_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except OSError:
        # Scheduled process_sms_queue timer will still pick up the queued job safely
        pass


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


def _recent_batch_jobs_context():
    jobs = list(
        SmsBatchJob.objects.select_related("created_by").order_by("-created_at", "-id")[:15]
    )
    has_active_jobs = any(j.is_active for j in jobs)
    return {"batch_jobs": jobs, "has_active_jobs": has_active_jobs}


@require_module_access("sms")
@require_GET
def dashboard(request):
    """Main JustCall SMS console with Batch, Direct, Upcoming Due, Templates, Automations, Logs & Opt-Outs tabs."""
    tab = (request.GET.get("tab") or "batch").strip().lower()
    if tab not in VALID_SMS_TABS:
        tab = "batch"

    config = JustCallSettings.get_solo()
    can_write = user_can_write_sms(request.user)
    is_admin = is_admin_user(request.user)

    context = {
        "active_tab": tab,
        "config": config,
        "can_write": can_write,
        "is_admin": is_admin,
        "merge_tags": MERGE_TAGS,
        "max_sms_length": MAX_SMS_LENGTH,
        "optout_count": SmsOptOut.objects.count(),
        "active_jobs_count": SmsBatchJob.objects.filter(
            status__in=[SmsBatchJob.Status.QUEUED, SmsBatchJob.Status.RUNNING]
        ).count(),
    }

    if tab == "batch":
        templates_list = list(SmsTemplate.objects.all())
        preload_meds = (request.GET.get("medallions") or "").strip()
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
            }
        )
        context.update(_recent_batch_jobs_context())
    elif tab == "direct":
        context["recent_direct_logs"] = list(
            SmsMessageLog.objects.filter(source=SmsMessageLog.Source.DIRECT)
            .select_related("sent_by")
            .order_by("-created_at")[:15]
        )
    elif tab == "upcoming":
        window_param = (request.GET.get("window") or "14").strip().lower()
        due_type = (request.GET.get("due_type") or "ALL").strip().upper()
        if due_type not in ("ALL", "TLC_INSPECTION", "MILE_RUN", "STATE_INSPECTION"):
            due_type = "ALL"

        overdue_only = window_param == "overdue"
        try:
            window_days = int(window_param) if not overdue_only else 0
            if not overdue_only and window_days not in (7, 14, 30):
                window_days = 14
        except ValueError:
            window_days = 14

        upcoming_rows = get_upcoming_due_drivers(
            window_days=window_days,
            due_type=due_type,
            overdue_only=overdue_only,
        )
        unique_meds = list(dict.fromkeys(r["medallion"] for r in upcoming_rows))
        context.update(
            {
                "upcoming_rows": upcoming_rows,
                "upcoming_window": "overdue" if overdue_only else str(window_days),
                "upcoming_due_type": due_type,
                "upcoming_medallions_csv": ",".join(unique_meds),
            }
        )
    elif tab == "templates":
        context["templates_list"] = list(
            SmsTemplate.objects.select_related("updated_by").all()
        )
        edit_id = request.GET.get("edit")
        if edit_id and edit_id.isdigit():
            context["editing_template"] = SmsTemplate.objects.filter(pk=int(edit_id)).first()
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
    elif tab == "logs":
        logs_qs, log_filters = _build_filtered_logs_queryset(request)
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
            }
        )
    elif tab == "optouts":
        q_opt = (request.GET.get("q") or "").strip()
        opt_qs = SmsOptOut.objects.select_related("created_by").all()
        if q_opt:
            opt_qs = opt_qs.filter(
                Q(phone__icontains=q_opt)
                | Q(driver_name__icontains=q_opt)
                | Q(hack_license__icontains=q_opt)
                | Q(medallion_no__icontains=q_opt)
                | Q(reason__icontains=q_opt)
            )
        context["optouts"] = list(opt_qs)
        context["optout_q"] = q_opt

    return render(request, "sms/dashboard.html", context)


@require_module_access("sms")
@require_GET
def resolve_recipients(request):
    """
    JSON endpoint powering Batch Composer audience resolution.
    - mode="all_fleet" (or "fleet"): explicitly ignores pasted medallions/filters and returns ALL active drivers.
    - mode="lookup" (or "list"): filters by pasted medallions/hacks + Smart Segment filters, returning
      an inline validation notice when both medallions and segment filters are blank.
    """
    raw_mode = (request.GET.get("mode") or "lookup").strip().lower()
    is_all_fleet = raw_mode in ("all_fleet", "fleet")

    if is_all_fleet:
        res = get_active_fleet_sms_drivers()
        resolved_mode = "all_fleet"
    else:
        resolved_mode = "lookup"
        raw_tokens = (
            request.GET.get("medallions")
            or request.GET.get("tokens")
            or ""
        ).strip()
        role = (request.GET.get("role") or "ALL").strip().upper()
        if role not in ("ALL", "PRIMARY", "SECONDARY"):
            role = "ALL"
        lease_type = (request.GET.get("lease_type") or "").strip().upper()
        due_filter = (request.GET.get("due_filter") or "").strip().upper()
        unpaid_only = (request.GET.get("unpaid_only") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )

        tokens = parse_pasted_tokens(raw_tokens)
        has_segment_filter = (
            role != "ALL" or bool(lease_type) or bool(due_filter) or unpaid_only
        )
        if not tokens and not has_segment_filter:
            return JsonResponse(
                {
                    "mode": "lookup",
                    "validation_error": (
                        "Enter one or more medallions/hacks, choose a segment filter, "
                        "or click Message Entire Fleet."
                    ),
                    "matched": [],
                    "unmatched": [],
                    "missing_phone": [],
                    "opted_out": [],
                }
            )

        res = get_active_fleet_sms_drivers(
            tokens=tokens or None,
            role=role,
            lease_type=lease_type,
            due_filter=due_filter,
            unpaid_only=unpaid_only,
        )

    def _serialize(row: dict) -> dict:
        return {
            "medallion": row["medallion"],
            "hack_license": row["hack_license"],
            "name": row["name"],
            "full_name": row["full_name"],
            "phone": row["phone"],
            "raw_phone": row["raw_phone"],
            "role_label": row["role_label"],
            "lease_type": row["lease_type"],
            "inspection": row["inspection"],
            "milerun": row["milerun"],
            "state_inspection": row["state_inspection"],
        }

    return JsonResponse(
        {
            "mode": resolved_mode,
            "validation_error": "",
            "matched": [_serialize(r) for r in res["matched"]],
            "unmatched": res["unmatched"],
            "missing_phone": [_serialize(r) for r in res["missing_phone"]],
            "opted_out": [_serialize(r) for r in res["opted_out"]],
        }
    )


@sms_write_required
@require_POST
def batch_create(request):
    """Queue a new SmsBatchJob + SmsBatchRecipients and trigger background worker."""
    message_template = (request.POST.get("message_template") or "").strip()
    label = (request.POST.get("label") or "").strip()[:150] or "Custom Batch"
    raw_recipients_json = (request.POST.get("recipients_json") or "").strip()

    if not message_template:
        messages.error(request, "SMS message text is required.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")
    if len(message_template) > MAX_SMS_LENGTH:
        messages.error(request, f"SMS message exceeds {MAX_SMS_LENGTH} characters.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    try:
        parsed_recipients = json.loads(raw_recipients_json) if raw_recipients_json else []
    except json.JSONDecodeError:
        messages.error(request, "Invalid recipients payload.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    if not isinstance(parsed_recipients, list) or not parsed_recipients:
        messages.error(request, "Select at least one matched recipient before queueing a batch.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    try:
        media_urls = save_uploaded_mms_files(
            request.FILES.getlist("media_files"),
            uploaded_by=request.user,
            existing_media_urls=request.POST.get("media_urls", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    recipient_objs: list[SmsBatchRecipient] = []
    seen_pairs: set[tuple[str, str]] = set()
    for item in parsed_recipients:
        if not isinstance(item, dict):
            continue
        phone = clean_phone(item.get("phone"))
        if not phone:
            continue
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        pair_key = (med, phone)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)

        rendered = resolve_sms_template(message_template, item)[:MAX_SMS_LENGTH]
        recipient_objs.append(
            SmsBatchRecipient(
                medallion_no=med,
                hack_license=(item.get("hack_license") or "").strip().upper()[:40],
                driver_name=(item.get("full_name") or item.get("name") or "").strip()[:150],
                phone=phone,
                rendered_body=rendered,
                media_urls=media_urls,
            )
        )

    if not recipient_objs:
        messages.error(request, "No recipients with valid phone numbers were selected.")
        return redirect(reverse("sms:dashboard") + "?tab=batch")

    with transaction.atomic():
        job = SmsBatchJob.objects.create(
            label=label,
            source=SmsBatchJob.Source.BATCH,
            message_template=message_template,
            media_urls=media_urls,
            status=SmsBatchJob.Status.QUEUED,
            total_count=len(recipient_objs),
            created_by=request.user,
        )
        for rec in recipient_objs:
            rec.job = job
        SmsBatchRecipient.objects.bulk_create(recipient_objs)

        AuditLog.objects.create(
            actor=request.user,
            module="sms",
            record_id=str(job.pk),
            action="SMS_BATCH_QUEUED",
            diff_json={
                "label": job.label,
                "total_count": job.total_count,
                "has_mms": bool(media_urls),
            },
        )

    _spawn_background_sms_worker()

    messages.success(
        request,
        f"Queued SMS batch #{job.pk} ({job.label}) for {job.total_count} recipient"
        f"{'s' if job.total_count != 1 else ''}.",
    )
    return redirect(reverse("sms:dashboard") + "?tab=batch")


@require_module_access("sms")
@require_GET
def batch_jobs_partial(request):
    """HTMX polling partial for the Live Batch Jobs panel."""
    ctx = _recent_batch_jobs_context()
    ctx["can_write"] = user_can_write_sms(request.user)
    return render(request, "sms/_batch_jobs_panel.html", ctx)


@sms_write_required
@require_POST
def batch_cancel(request, pk: int):
    """Request mid-batch cancellation of a QUEUED or RUNNING SmsBatchJob."""
    job = get_object_or_404(SmsBatchJob, pk=pk)
    if job.is_active:
        with transaction.atomic():
            job.cancel_requested = True
            update_fields = ["cancel_requested"]
            if job.status == SmsBatchJob.Status.QUEUED:
                job.status = SmsBatchJob.Status.CANCELLED
                job.recipients.filter(status=SmsBatchRecipient.Status.PENDING).update(
                    status=SmsBatchRecipient.Status.CANCELLED
                )
                update_fields.append("status")
            job.save(update_fields=update_fields)
            AuditLog.objects.create(
                actor=request.user,
                module="sms",
                record_id=str(job.pk),
                action="SMS_BATCH_CANCEL_REQUESTED",
                diff_json={"label": job.label, "status": job.status},
            )
        messages.success(request, f"Stop requested for SMS batch #{job.pk}.")
    return redirect(reverse("sms:dashboard") + "?tab=batch")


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

    retry_label = f"Retry: {orig_job.label}"[:150]
    with transaction.atomic():
        new_job = SmsBatchJob.objects.create(
            label=retry_label,
            source=orig_job.source,
            message_template=orig_job.message_template,
            media_urls=orig_job.media_urls,
            status=SmsBatchJob.Status.QUEUED,
            total_count=len(failed_recipients),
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
                    rendered_body=r.rendered_body,
                    media_urls=r.media_urls,
                    dedup_key=r.dedup_key,
                )
                for r in failed_recipients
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
            },
        )

    _spawn_background_sms_worker()

    messages.success(
        request,
        f"Queued retry batch #{new_job.pk} for {new_job.total_count} failed recipient"
        f"{'s' if new_job.total_count != 1 else ''}.",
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

    if SmsOptOut.objects.filter(phone=to_phone).exists():
        SmsMessageLog.objects.create(
            source=SmsMessageLog.Source.DIRECT,
            label="Direct / Test SMS",
            phone=to_phone,
            status=SmsMessageLog.Status.SKIPPED_OPT_OUT,
            error_details="Phone is on Opt-Out list",
            message_body=body,
            media_urls=media_urls,
            sent_by=request.user,
        )
        messages.error(request, f"Blocked: {to_phone} is on the SMS Opt-Out (Do-Not-Text) list.")
        return redirect(reverse("sms:dashboard") + "?tab=direct")

    res = call_justcall_api(to_phone, body, media_urls=media_urls)
    status = SmsMessageLog.Status.SENT if res["success"] else SmsMessageLog.Status.FAILED
    log = SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="Direct / Test SMS",
        phone=to_phone,
        status=status,
        provider_message_id=res["id"],
        error_details=res["error"][:350],
        message_body=body,
        media_urls=media_urls,
        sent_by=request.user,
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(log.pk),
        action="SMS_DIRECT_SENT" if res["success"] else "SMS_DIRECT_FAILED",
        diff_json={"phone": to_phone, "status": status, "has_mms": bool(media_urls)},
    )

    if res["success"]:
        messages.success(request, f"Direct SMS sent to {to_phone} (ID: {res['id'] or 'OK'}).")
    else:
        messages.error(request, f"Direct SMS failed: {res['error']}")
    return redirect(reverse("sms:dashboard") + "?tab=direct")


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
        if not m["already_sent"] and not m["is_opted_out"] and not m["missing_phone"]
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


@admin_required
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
# Opt-Outs (Do-Not-Text) Management
# ============================================================================

@sms_write_required
@require_POST
def optout_create(request):
    form = SmsOptOutForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect(reverse("sms:dashboard") + "?tab=optouts")

    phone = form.cleaned_data["phone"]
    obj, created = SmsOptOut.objects.update_or_create(
        phone=phone,
        defaults={
            "driver_name": form.cleaned_data.get("driver_name") or "",
            "hack_license": form.cleaned_data.get("hack_license") or "",
            "medallion_no": form.cleaned_data.get("medallion_no") or "",
            "reason": form.cleaned_data.get("reason") or "Driver opted out",
            "created_by": request.user,
        },
    )
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=str(obj.pk),
        action="SMS_OPTOUT_ADDED" if created else "SMS_OPTOUT_UPDATED",
        diff_json={"phone": obj.phone, "reason": obj.reason},
    )
    messages.success(request, f"Added {obj.phone} to the SMS Opt-Out (Do-Not-Text) list.")
    return redirect(reverse("sms:dashboard") + "?tab=optouts")


@sms_write_required
@require_POST
def optout_delete(request, pk: int):
    obj = get_object_or_404(SmsOptOut, pk=pk)
    phone = obj.phone
    obj_id = str(obj.pk)
    obj.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="sms",
        record_id=obj_id,
        action="SMS_OPTOUT_REMOVED",
        diff_json={"phone": phone},
    )
    messages.success(request, f"Removed {phone} from the SMS Opt-Out list.")
    return redirect(reverse("sms:dashboard") + "?tab=optouts")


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

            diff: dict = {}
            for field_name in (
                "is_enabled",
                "from_number",
                "pacing_ms",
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
        },
    )


@admin_required
@require_POST
def justcall_settings_test(request):
    """Admin-only Send Test SMS button inside /ops/settings/justcall/."""
    form = DirectSmsForm(request.POST)
    if not form.is_valid():
        messages.error(request, next(iter(form.errors.values()))[0])
        return redirect("sms_settings:justcall_settings")

    to_phone = form.cleaned_data["to_phone"]
    body = form.cleaned_data["message"]
    res = call_justcall_api(to_phone, body)
    status = SmsMessageLog.Status.SENT if res["success"] else SmsMessageLog.Status.FAILED

    SmsMessageLog.objects.create(
        source=SmsMessageLog.Source.DIRECT,
        label="Admin Settings Test SMS",
        phone=to_phone,
        status=status,
        provider_message_id=res["id"],
        error_details=res["error"][:350],
        message_body=body,
        sent_by=request.user,
    )

    if res["success"]:
        messages.success(request, f"Test SMS sent to {to_phone} (ID: {res['id'] or 'OK'}).")
    else:
        messages.error(request, f"Test SMS failed: {res['error']}")
    return redirect("sms_settings:justcall_settings")
