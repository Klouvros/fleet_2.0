from __future__ import annotations

import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.after_hours.forms import (
    AfterHoursSettingsForm,
    parse_category_overrides_from_post,
    parse_dynamic_list_post,
    parse_towing_partners_from_post,
)
from apps.after_hours.models import (
    CATEGORY_OVERRIDE_KEYS,
    AfterHoursCallLog,
    AfterHoursSettings,
    AlertTier,
    CallCategory,
)
from apps.after_hours.services import (
    build_inbound_webhook_response,
    get_cached_after_hours_settings,
    load_driver_card_for_call,
    process_retell_webhook_event,
    verify_retell_signature,
)
from apps.core.cache_utils import invalidate_after_hours_cache
from apps.core.models import AuditLog
from apps.core.permissions import admin_required, require_module_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.sms.services import estimate_sms_segments


def _paginate_queryset(qs, request, *, per_page: int = 50, allow_show_all: bool = True) -> dict:
    """Paginate a QuerySet directly at SQL level (COUNT + LIMIT/OFFSET) matching _pagination_bar.html."""
    show_all = allow_show_all and (request.GET.get("show_all") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    paginator = Paginator(qs, per_page)
    total_count = paginator.count
    if show_all and total_count > 0:
        paginator = Paginator(qs, max(1, total_count))
    page_obj = paginator.get_page(request.GET.get("page") or 1)
    items = list(page_obj.object_list)

    base_params: list[tuple[str, str]] = []
    for k, vals in request.GET.lists():
        if k in ("page", "show_all"):
            continue
        for v in vals:
            base_params.append((k, v))
    base_qs = urlencode(base_params)
    page_prefix = f"?{base_qs}&" if base_qs else "?"

    return {
        "page_obj": page_obj,
        "items": items,
        "total_count": total_count,
        "start_index": page_obj.start_index() if total_count > 0 else 0,
        "end_index": page_obj.end_index() if total_count > 0 else 0,
        "per_page": per_page,
        "show_all": show_all,
        "allow_show_all": allow_show_all,
        "has_other_pages": page_obj.has_other_pages(),
        "page_prefix": page_prefix,
    }


def _parse_eastern_date_bounds(date_str: str | None) -> tuple[datetime, datetime] | None:
    cleaned = (date_str or "").strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        return None
    start_ny = datetime(parsed.year, parsed.month, parsed.day, tzinfo=EASTERN_TZ)
    return start_ny, start_ny + timedelta(days=1)


# ============================================================================
# Retell AI Webhook Endpoints (CSRF-exempt, X-Retell-Signature verified)
# ============================================================================


@csrf_exempt
@require_POST
def retell_inbound_webhook(request):
    """
    POST /api/voice/after-hours/inbound/
    Strict <2s caller lookup returning {"call_inbound": {"dynamic_variables": {...}, "metadata": {...}}}.
    """
    cfg = get_cached_after_hours_settings()
    sig = request.headers.get("X-Retell-Signature")
    if not verify_retell_signature(request.body, sig, cfg.get_retell_api_key()):
        return JsonResponse({"error": "Invalid signature"}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    call_inbound = payload.get("call_inbound") if isinstance(payload.get("call_inbound"), dict) else {}
    from_number = call_inbound.get("from_number") or payload.get("from_number") or ""

    response_data = build_inbound_webhook_response(from_number, cfg=cfg)
    return JsonResponse(response_data, status=200)


@csrf_exempt
@require_POST
def retell_post_call_webhook(request):
    """
    POST /api/voice/after-hours/webhook/
    Handles call_started, call_ended, and call_analyzed idempotently by retell_call_id.
    """
    cfg = get_cached_after_hours_settings()
    sig = request.headers.get("X-Retell-Signature")
    if not verify_retell_signature(request.body, sig, cfg.get_retell_api_key()):
        return JsonResponse({"error": "Invalid signature"}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    result = process_retell_webhook_event(payload, cfg=cfg)
    return JsonResponse(result, status=200)


# ============================================================================
# Operations Morning Review Queue (/ops/after-hours/)
# ============================================================================


@require_module_access("after_hours")
@require_GET
def after_hours_dashboard(request):
    """Paginated (50/page) after-hours call review dashboard with <=10 SQL queries."""
    status_filter = (request.GET.get("status") or "").strip().upper()
    tier_filter = (request.GET.get("alert_tier") or "").strip().upper()
    category_filter = (request.GET.get("category") or "").strip().upper()
    date_filter = (request.GET.get("date") or "").strip()
    le_only = (request.GET.get("le_only") or "").strip() in ("1", "true", "yes")
    q = (request.GET.get("q") or "").strip()

    today_ny = eastern_today()
    start_of_today = datetime(today_ny.year, today_ny.month, today_ny.day, tzinfo=EASTERN_TZ)
    end_of_today = start_of_today + timedelta(days=1)

    kpi = AfterHoursCallLog.objects.aggregate(
        total_count=Count("id"),
        new_count=Count("id", filter=Q(status=AfterHoursCallLog.Status.NEW)),
        emergency_new_count=Count(
            "id",
            filter=Q(status=AfterHoursCallLog.Status.NEW, alert_tier=AlertTier.EMERGENCY),
        ),
        le_count=Count("id", filter=Q(is_law_enforcement=True)),
        today_count=Count(
            "id",
            filter=Q(started_at__gte=start_of_today, started_at__lt=end_of_today)
            | Q(started_at__isnull=True, created_at__gte=start_of_today, created_at__lt=end_of_today),
        ),
    )

    qs = AfterHoursCallLog.objects.select_related("reviewed_by").defer("transcript")

    if status_filter in AfterHoursCallLog.Status.values:
        qs = qs.filter(status=status_filter)
    if tier_filter in AlertTier.values:
        qs = qs.filter(alert_tier=tier_filter)
    if category_filter:
        qs = qs.filter(category=category_filter)
    if le_only:
        qs = qs.filter(is_law_enforcement=True)
    if date_filter:
        bounds = _parse_eastern_date_bounds(date_filter)
        if bounds is not None:
            start_dt, end_dt = bounds
            qs = qs.filter(
                Q(started_at__gte=start_dt, started_at__lt=end_dt)
                | Q(started_at__isnull=True, created_at__gte=start_dt, created_at__lt=end_dt)
            )
    if q:
        qs = qs.filter(
            Q(from_number__icontains=q)
            | Q(callback_phone__icontains=q)
            | Q(caller_name__icontains=q)
            | Q(matched_medallion__icontains=q)
            | Q(medallion_reported__icontains=q)
            | Q(hack_license__icontains=q)
            | Q(summary__icontains=q)
        )

    allowed_sorts = {
        "started_at": "started_at",
        "alert_tier": "alert_tier",
        "category": "category",
        "medallion": "matched_medallion",
        "caller": "caller_name",
        "duration": "duration_seconds",
        "status": "status",
    }
    qs, sort_state = apply_table_sort(
        qs,
        request,
        allowed_sorts,
        default_sort="started_at",
        default_dir="desc",
    )

    pg = _paginate_queryset(qs, request, per_page=50, allow_show_all=True)

    return render(
        request,
        "after_hours/dashboard.html",
        {
            "calls": pg["items"],
            "pg": pg,
            "kpi": kpi,
            "sort_state": sort_state,
            "status_filter": status_filter,
            "tier_filter": tier_filter,
            "category_filter": category_filter,
            "date_filter": date_filter,
            "le_only": le_only,
            "q": q,
            "status_choices": AfterHoursCallLog.Status.choices,
            "tier_choices": AlertTier.choices,
            "category_choices": CallCategory.choices,
            "can_edit": request.can_edit_module,
        },
    )


@require_module_access("after_hours")
@require_GET
def call_detail_drawer(request, pk: int):
    """HTMX expandable drawer with summary, full transcript, recording link, and pos_mirror driver card."""
    call_log = get_object_or_404(
        AfterHoursCallLog.objects.select_related("reviewed_by"),
        pk=pk,
    )
    driver_card = load_driver_card_for_call(call_log)
    return render(
        request,
        "after_hours/_call_drawer.html",
        {
            "call": call_log,
            "driver_card": driver_card,
            "can_edit": request.can_edit_module,
        },
    )


@require_module_access("after_hours")
@require_POST
def call_update_status(request, pk: int):
    """One-click HTMX status update (Mark Reviewed / Resolve / Reopen). READ_ONLY gets 403."""
    target_status = (request.POST.get("status") or "").strip().upper()
    if target_status not in AfterHoursCallLog.Status.values:
        return JsonResponse({"error": "Invalid status"}, status=400)

    with transaction.atomic():
        call_log = get_object_or_404(
            AfterHoursCallLog.objects.select_for_update(),
            pk=pk,
        )
        old_status = call_log.status
        call_log.status = target_status
        if target_status == AfterHoursCallLog.Status.NEW:
            call_log.reviewed_by = None
            call_log.reviewed_at = None
        else:
            call_log.reviewed_by = request.user
            call_log.reviewed_at = timezone.now()
        call_log.save(update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"])

        if old_status != target_status:
            AuditLog.objects.create(
                actor=request.user,
                module="after_hours",
                record_id=str(call_log.pk),
                action="AFTER_HOURS_CALL_STATUS_UPDATED",
                diff_json={
                    "retell_call_id": call_log.retell_call_id,
                    "status": {"old": old_status, "new": target_status},
                },
            )

    invalidate_after_hours_cache()

    if request.headers.get("HX-Request") == "true":
        return render(
            request,
            "after_hours/_call_row.html",
            {
                "call": call_log,
                "can_edit": request.can_edit_module,
            },
        )
    messages.success(request, f"Updated call status to {call_log.get_status_display()}.")
    return redirect("after_hours:dashboard")


# ============================================================================
# Admin Settings UI (/ops/settings/after-hours/)
# ============================================================================


def _build_settings_context(cfg: AfterHoursSettings, form: AfterHoursSettingsForm) -> dict:
    overrides = cfg.get_effective_category_overrides()
    override_rows = [
        {
            "key": key,
            "label": label,
            "current_tier": overrides.get(key, AlertTier.ROUTINE),
        }
        for key, label in CATEGORY_OVERRIDE_KEYS
    ]
    template_previews = {
        "tow": estimate_sms_segments(cfg.driver_sms_tow_template),
        "license": estimate_sms_segments(cfg.driver_sms_license_suspended_template),
        "accident": estimate_sms_segments(cfg.driver_sms_accident_checklist_template),
    }
    return {
        "config": cfg,
        "form": form,
        "towing_partners": cfg.towing_partners or [],
        "towing_partners_json": json.dumps(cfg.towing_partners or []),
        "routine_emails": cfg.get_routine_email_list(),
        "emergency_emails": cfg.get_emergency_email_list(),
        "emergency_sms_list": cfg.get_emergency_sms_list(),
        "override_rows": override_rows,
        "tier_choices": AlertTier.choices,
        "template_previews": template_previews,
    }


@admin_required
def after_hours_settings_view(request):
    """Admin-only configuration page (/ops/settings/after-hours/) with dynamic editable lists."""
    cfg = AfterHoursSettings.get_solo()

    if request.method == "POST":
        post_data = request.POST.copy()
        post_data["routine_email_recipients"] = parse_dynamic_list_post(
            request.POST,
            array_key="routine_email",
            fallback_key="routine_email_recipients",
        )
        post_data["emergency_email_recipients"] = parse_dynamic_list_post(
            request.POST,
            array_key="emergency_email",
            fallback_key="emergency_email_recipients",
        )
        post_data["emergency_sms_recipients"] = parse_dynamic_list_post(
            request.POST,
            array_key="emergency_sms",
            fallback_key="emergency_sms_recipients",
        )
        form = AfterHoursSettingsForm(post_data, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.towing_partners = parse_towing_partners_from_post(
                    request.POST,
                    cfg.towing_partners or [],
                )
                obj.category_alert_overrides = parse_category_overrides_from_post(
                    request.POST,
                    cfg.get_effective_category_overrides(),
                )
                new_api_key = (form.cleaned_data.get("retell_api_key_input") or "").strip()
                if form.cleaned_data.get("clear_retell_api_key"):
                    obj.clear_retell_api_key()
                elif new_api_key:
                    obj.set_retell_api_key(new_api_key)
                obj.updated_by = request.user
                obj.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="after_hours",
                    record_id="after_hours_settings",
                    action="AFTER_HOURS_SETTINGS_UPDATED",
                    diff_json={
                        "is_enabled": obj.is_enabled,
                        "retell_agent_id": obj.retell_agent_id,
                        "retell_api_key_updated": bool(new_api_key),
                        "retell_api_key_cleared": bool(form.cleaned_data.get("clear_retell_api_key")),
                        "towing_partner_count": len(obj.towing_partners or []),
                        "routine_email_count": len(obj.get_routine_email_list()),
                        "emergency_email_count": len(obj.get_emergency_email_list()),
                        "emergency_sms_count": len(obj.get_emergency_sms_list()),
                    },
                )

            invalidate_after_hours_cache()
            messages.success(request, "Saved After-Hours AI Receptionist settings.")
            return redirect("after_hours_settings:settings")
    else:
        form = AfterHoursSettingsForm(instance=cfg)

    return render(
        request,
        "after_hours/settings.html",
        _build_settings_context(cfg, form),
    )


@admin_required
@require_POST
def after_hours_test_lookup_view(request):
    """HTMX preview returning exact dynamic_variables JSON for any phone number."""
    cfg = AfterHoursSettings.get_solo()
    raw_phone = (request.POST.get("test_phone") or "").strip()
    payload = build_inbound_webhook_response(raw_phone, cfg=cfg)
    pretty_json = json.dumps(payload, indent=2)
    return render(
        request,
        "after_hours/_test_lookup_result.html",
        {
            "test_phone": raw_phone,
            "payload": payload,
            "pretty_json": pretty_json,
        },
    )
