"""Views for Finance-gated Toll Transactions Reconciliation & Admin Settings."""

import csv
from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.core.cache_utils import invalidate_tolls_cache
from apps.core.models import AuditLog
from apps.core.modules import can_manage_toll_settings
from apps.core.pagination import paginate_items
from apps.core.permissions import require_module_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime
from apps.tolls.forms import TollResolutionForm, TollSettingsForm
from apps.tolls.models import TollReconciliation, TollSettings
from apps.tolls.services import (
    OPEN_TOLL_STATUSES,
    RESOLVED_TOLL_STATUSES,
    build_tag_summary_rows,
    get_tolls_kpi_summary,
    sync_unassigned_tolls_from_mirror,
)

QUEUE_SORT_MAP = {
    "tag": "tag",
    "note": "tag_note",
    "medallion": ("suggested_medallion", "assigned_medallion"),
    "amount": "toll_amount",
    "tran_date": "tran_datetime",
    "post_date": "post_date",
    "status": "status",
}

TAG_SORT_MAP = {
    "tag": "tag",
    "note": "tag_note",
    "medallion": "suggested_medallion",
    "count": "toll_count",
    "total": "total_amount",
    "oldest": "oldest_tran",
    "newest": "newest_tran",
}


def _filter_tolls_queryset(request, tab: str, lookback_days: int):
    cutoff_date = eastern_today() - timedelta(days=max(1, int(lookback_days or 30)))
    qs = TollReconciliation.objects.filter(post_date__gte=cutoff_date).select_related("resolved_by")

    if tab == "resolved":
        qs = qs.filter(status__in=RESOLVED_TOLL_STATUSES)
    else:
        qs = qs.filter(status__in=OPEN_TOLL_STATUSES)

    status_filter = (request.GET.get("status") or "").strip().upper()
    if status_filter and status_filter in dict(TollReconciliation.Status.choices):
        qs = qs.filter(status=status_filter)

    tag_filter = (request.GET.get("tag") or "").strip()
    if tag_filter:
        qs = qs.filter(tag__iexact=tag_filter)

    match_filter = (request.GET.get("match") or "all").strip().lower()
    if match_filter == "medallion":
        qs = qs.exclude(suggested_medallion="")
    elif match_filter == "non_medallion":
        qs = qs.filter(suggested_medallion="")

    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(tag__icontains=q)
            | Q(tag_note__icontains=q)
            | Q(suggested_medallion__icontains=q)
            | Q(assigned_medallion__icontains=q)
            | Q(resolution_notes__icontains=q)
        )

    return qs, {
        "q": q,
        "status_filter": status_filter,
        "tag_filter": tag_filter,
        "match_filter": match_filter,
        "cutoff_date": cutoff_date,
    }


@require_module_access("tolls")
def dashboard(request):
    """Unified Finance-gated Toll Transactions dashboard (/ops/finance/tolls/)."""
    cfg = TollSettings.get_solo()
    tab = (request.GET.get("tab") or "unresolved").strip().lower()
    if tab not in ("unresolved", "by_tag", "resolved", "settings"):
        tab = "unresolved"

    kpi = get_tolls_kpi_summary(cfg.lookback_days)
    can_edit = bool(getattr(request, "can_edit_module", False))
    can_manage_settings = can_manage_toll_settings(request.user)

    ctx = {
        "tab": tab,
        "cfg": cfg,
        "kpi": kpi,
        "can_edit": can_edit,
        "can_manage_settings": can_manage_settings,
        "status_choices": TollReconciliation.Status.choices,
        "open_status_choices": [
            (TollReconciliation.Status.UNRESOLVED, "Unresolved"),
            (TollReconciliation.Status.IN_REVIEW, "In Review"),
        ],
        "resolved_status_choices": [
            (TollReconciliation.Status.RESOLVED_BEKMANS, "Assigned in Bekman's"),
            (TollReconciliation.Status.COMPANY_EXPENSE, "Company / Office Expense"),
            (TollReconciliation.Status.DISPUTED, "Disputed / Waived"),
        ],
    }

    if tab == "by_tag":
        raw_tags = build_tag_summary_rows(cfg.lookback_days)
        q = (request.GET.get("q") or "").strip().lower()
        match_filter = (request.GET.get("match") or "all").strip().lower()
        filtered = []
        for r in raw_tags:
            if match_filter == "medallion" and not r["suggested_medallion"]:
                continue
            if match_filter == "non_medallion" and r["suggested_medallion"]:
                continue
            if q and not (
                q in (r["tag"] or "").lower()
                or q in (r["tag_note"] or "").lower()
                or q in (r["suggested_medallion"] or "").lower()
            ):
                continue
            filtered.append(r)
        sorted_tags, sort_state = apply_table_sort(
            filtered,
            request,
            TAG_SORT_MAP,
            default_sort="total",
            default_dir="desc",
        )
        pg = paginate_items(sorted_tags, request, per_page=50)
        ctx.update(
            {
                "q": (request.GET.get("q") or "").strip(),
                "match_filter": match_filter,
                "tag_rows": pg["items"],
                "pg": pg,
                "sort_state": sort_state,
            }
        )
    elif tab == "settings":
        ctx["settings_form"] = TollSettingsForm(instance=cfg)
    else:
        qs, fctx = _filter_tolls_queryset(request, tab, cfg.lookback_days)
        sorted_qs, sort_state = apply_table_sort(
            qs,
            request,
            QUEUE_SORT_MAP,
            default_sort="tran_date",
            default_dir="desc",
        )
        pg = paginate_items(list(sorted_qs), request, per_page=50)
        ctx.update(fctx)
        ctx.update(
            {
                "toll_rows": pg["items"],
                "pg": pg,
                "sort_state": sort_state,
            }
        )

    return render(request, "tolls/dashboard.html", ctx)


@require_module_access("tolls", require_edit=True)
@require_POST
def sync_now(request):
    """Trigger immediate sync from `pos_mirror.pos_unassigned_tolls`."""
    res = sync_unassigned_tolls_from_mirror()
    AuditLog.objects.create(
        actor=request.user,
        module="tolls",
        record_id="sync_mirror",
        action="TOLLS_SYNCED_FROM_MIRROR",
        diff_json={
            k: v
            for k, v in res.items()
            if k in ("skipped", "reason", "lookback_days", "created_count", "auto_resolved_count", "reopened_count")
        },
    )
    if res.get("skipped"):
        messages.warning(request, f"Toll sync skipped ({res.get('reason', 'unavailable')}).")
    else:
        messages.success(
            request,
            f"Synced unassigned tolls ({res['lookback_days']}d window): "
            f"{res['created_count']} new, {res['auto_resolved_count']} auto-resolved, {res['reopened_count']} reopened.",
        )
    next_tab = (request.POST.get("next_tab") or "unresolved").strip().lower()
    return redirect(reverse("tolls:dashboard") + f"?tab={next_tab}")


@require_module_access("tolls", require_edit=True)
@require_POST
def update_toll_status(request, pk: int):
    """Update reconciliation status, assigned medallion, and notes on a single toll."""
    rec = get_object_or_404(TollReconciliation, pk=pk)
    old_state = {
        "status": rec.status,
        "assigned_medallion": rec.assigned_medallion,
        "resolution_notes": rec.resolution_notes,
    }
    form = TollResolutionForm(request.POST, instance=rec)
    if not form.is_valid():
        messages.error(request, "Invalid toll update submission.")
        return redirect(reverse("tolls:dashboard") + "?tab=unresolved")

    with transaction.atomic():
        updated = form.save(commit=False)
        if updated.status in RESOLVED_TOLL_STATUSES:
            updated.resolved_at = timezone.now()
            updated.resolved_by = request.user
        else:
            updated.resolved_at = None
            updated.resolved_by = None
        updated.save()
        AuditLog.objects.create(
            actor=request.user,
            module="tolls",
            record_id=str(updated.pk),
            action="TOLL_STATUS_UPDATED",
            diff_json={
                "old": old_state,
                "new": {
                    "status": updated.status,
                    "assigned_medallion": updated.assigned_medallion,
                    "resolution_notes": updated.resolution_notes,
                },
            },
        )
    invalidate_tolls_cache()
    messages.success(
        request,
        f"Updated tag {updated.tag} (${updated.toll_amount}) -> {updated.get_status_display()}.",
    )
    next_url = (request.POST.get("next_url") or "").strip()
    if next_url.startswith("/ops/finance/tolls/"):
        return redirect(next_url)
    return redirect(reverse("tolls:dashboard") + "?tab=unresolved")


@require_module_access("tolls", require_edit=True)
@require_POST
def bulk_update_tolls(request):
    """Bulk update selected toll IDs or all open tolls for a given E-ZPass tag."""
    new_status = (request.POST.get("status") or "").strip().upper()
    if new_status not in dict(TollReconciliation.Status.choices):
        messages.error(request, "Choose a valid target status for bulk update.")
        return redirect(reverse("tolls:dashboard") + "?tab=unresolved")

    notes = (request.POST.get("resolution_notes") or "").strip()
    assigned_med = (request.POST.get("assigned_medallion") or "").strip().upper()
    bulk_tag = (request.POST.get("tag") or "").strip()
    raw_ids = request.POST.getlist("toll_ids")

    cfg = TollSettings.get_solo()
    cutoff_date = eastern_today() - timedelta(days=max(1, int(cfg.lookback_days or 30)))

    if bulk_tag:
        qs = TollReconciliation.objects.filter(
            post_date__gte=cutoff_date,
            tag__iexact=bulk_tag,
            status__in=OPEN_TOLL_STATUSES,
        )
    elif raw_ids:
        clean_ids = [int(x) for x in raw_ids if str(x).isdigit()]
        qs = TollReconciliation.objects.filter(pk__in=clean_ids)
    else:
        messages.warning(request, "Select one or more tolls first.")
        return redirect(reverse("tolls:dashboard") + "?tab=unresolved")

    rows = list(qs)
    if not rows:
        messages.info(request, "No matching toll transactions found to update.")
        return redirect(reverse("tolls:dashboard") + "?tab=unresolved")

    now = timezone.now()
    is_resolved = new_status in RESOLVED_TOLL_STATUSES
    for row in rows:
        row.status = new_status
        if assigned_med:
            row.assigned_medallion = assigned_med
        if notes:
            row.resolution_notes = notes
        row.resolved_at = now if is_resolved else None
        row.resolved_by = request.user if is_resolved else None

    with transaction.atomic():
        TollReconciliation.objects.bulk_update(
            rows,
            [
                "status",
                "assigned_medallion",
                "resolution_notes",
                "resolved_at",
                "resolved_by",
                "updated_at",
            ],
            batch_size=500,
        )
        AuditLog.objects.create(
            actor=request.user,
            module="tolls",
            record_id=bulk_tag or f"{len(rows)}_tolls",
            action="TOLLS_BULK_STATUS_UPDATED",
            diff_json={
                "count": len(rows),
                "status": new_status,
                "tag": bulk_tag,
                "assigned_medallion": assigned_med,
            },
        )
    invalidate_tolls_cache()
    messages.success(
        request,
        f"Updated {len(rows)} toll transaction{'s' if len(rows) != 1 else ''} to {TollReconciliation.Status(new_status).label}.",
    )
    next_url = (request.POST.get("next_url") or "").strip()
    if next_url.startswith("/ops/finance/tolls/"):
        return redirect(next_url)
    return redirect(reverse("tolls:dashboard") + "?tab=unresolved")


@require_module_access("tolls")
def export_csv(request):
    """Export filtered toll reconciliation rows with Eastern Time timestamps."""
    cfg = TollSettings.get_solo()
    tab = (request.GET.get("tab") or "unresolved").strip().lower()
    qs, _ = _filter_tolls_queryset(request, tab, cfg.lookback_days)
    sorted_qs, _ = apply_table_sort(
        qs, request, QUEUE_SORT_MAP, default_sort="tran_date", default_dir="desc"
    )

    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = (
        f'attachment; filename="toll_reconciliations_{tab}_{eastern_today().isoformat()}.csv"'
    )
    writer = csv.writer(resp)
    writer.writerow(
        [
            "Tag",
            "Bekmans Tag Note",
            "Suggested Medallion",
            "Assigned Medallion",
            "Toll Amount ($)",
            "Transaction Time (ET)",
            "Post Date",
            "Status",
            "In Bekmans Unassigned",
            "Resolution Notes",
            "Resolved By",
            "Resolved At (ET)",
        ]
    )
    for row in sorted_qs:
        writer.writerow(
            [
                row.tag,
                row.tag_note,
                row.suggested_medallion,
                row.assigned_medallion,
                f"{row.toll_amount:.2f}",
                format_est_csv_datetime(row.tran_datetime),
                row.post_date.isoformat(),
                row.get_status_display(),
                "Yes" if row.still_unassigned_in_bekmans else "No",
                row.resolution_notes,
                row.resolved_by.username if row.resolved_by else "",
                format_est_csv_datetime(row.resolved_at),
            ]
        )
    return resp


def _handle_toll_settings_save(request, redirect_url: str):
    if not can_manage_toll_settings(request.user):
        return HttpResponseForbidden("Forbidden: requires Finance Toll Admin permission.")

    cfg = TollSettings.get_solo()
    old_days = cfg.lookback_days
    form = TollSettingsForm(request.POST, instance=cfg)
    if form.is_valid():
        with transaction.atomic():
            saved = form.save(commit=False)
            saved.updated_by = request.user
            saved.save()
            AuditLog.objects.create(
                actor=request.user,
                module="tolls",
                record_id="toll_settings",
                action="TOLL_SETTINGS_UPDATED",
                diff_json={"lookback_days": {"old": old_days, "new": saved.lookback_days}},
            )
        sync_unassigned_tolls_from_mirror()
        invalidate_tolls_cache()
        messages.success(
            request,
            f"Toll lookback window updated to {saved.lookback_days} days and reconciled against mirror.",
        )
    else:
        messages.error(request, "Lookback days must be between 1 and 365.")
    return redirect(redirect_url)


@require_module_access("tolls", require_edit=True)
@require_POST
def toll_settings_save(request):
    """Inline settings save from /ops/finance/tolls/?tab=settings."""
    return _handle_toll_settings_save(request, reverse("tolls:dashboard") + "?tab=settings")


@require_module_access("tolls")
def toll_settings_view(request):
    """Admin Settings hub view at /ops/settings/tolls/."""
    if not can_manage_toll_settings(request.user):
        return HttpResponseForbidden("Forbidden: requires Finance Toll Admin permission.")

    cfg = TollSettings.get_solo()
    if request.method == "POST":
        return _handle_toll_settings_save(request, reverse("tolls_settings:toll_settings"))

    form = TollSettingsForm(instance=cfg)
    return render(
        request,
        "tolls/settings.html",
        {
            "cfg": cfg,
            "form": form,
        },
    )
