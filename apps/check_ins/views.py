import csv
from datetime import datetime
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.check_ins.forms import (
    CheckInAssigneeForm,
    CheckInCreateForm,
    SlackCheckInSettingsForm,
)
from apps.check_ins.models import (
    CheckInAssignee,
    CheckInRecord,
    CheckInSlackLog,
    SlackCheckInSettings,
)
from apps.check_ins.permissions import (
    check_ins_write_required,
    user_can_write_check_ins,
)
from apps.check_ins.services import (
    HOW_HEARD_PRESETS,
    NY_TZ,
    QUICK_REASON_CHIPS,
    RELATIONSHIP_CARD_META,
    get_live_queue_kpis,
    lookup_driver_by_hack,
    sanitize_csv_cell,
    send_check_in_assignment_slack,
    send_test_slack_message,
)
from apps.core.models import AuditLog, User
from apps.core.permissions import admin_required, require_module_access


def _get_grouped_active_assignees() -> tuple[list[CheckInAssignee], list[CheckInAssignee]]:
    active = list(CheckInAssignee.objects.filter(is_active=True))
    groups = [a for a in active if a.is_group]
    reps = [a for a in active if not a.is_group]
    return groups, reps


def _parse_date_param(raw: str):
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        return None


def _filter_history_queryset(request, base_qs):
    q = (request.GET.get("q") or "").strip()
    date_from = _parse_date_param(request.GET.get("date_from", ""))
    date_to = _parse_date_param(request.GET.get("date_to", ""))
    relationship = (request.GET.get("relationship") or "").strip()
    assignee_id = (request.GET.get("assignee") or "").strip()
    serviced_by_id = (request.GET.get("serviced_by") or "").strip()

    qs = base_qs
    if q:
        qs = qs.filter(
            Q(visitor_name__icontains=q)
            | Q(hack_license__icontains=q)
            | Q(medallion_no__icontains=q)
            | Q(reason_for_visit__icontains=q)
            | Q(owner_medallions_or_corp__icontains=q)
            | Q(phone__icontains=q)
        )
    if date_from:
        qs = qs.filter(checked_in_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(checked_in_at__date__lte=date_to)
    if relationship:
        qs = qs.filter(relationship=relationship)
    if assignee_id.isdigit():
        qs = qs.filter(assigned_to_id=int(assignee_id))
    if serviced_by_id.isdigit():
        qs = qs.filter(serviced_by_id=int(serviced_by_id))

    filters = {
        "q": q,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "relationship": relationship,
        "assignee": assignee_id if assignee_id.isdigit() else "",
        "serviced_by": serviced_by_id if serviced_by_id.isdigit() else "",
    }
    return qs, filters


def _new_form_context(form: CheckInCreateForm) -> dict:
    group_assignees, rep_assignees = _get_grouped_active_assignees()
    selected_relationship = (
        form["relationship"].value() or CheckInRecord.Relationship.CURRENT_QML_DRIVER
    )
    return {
        "form": form,
        "selected_relationship": selected_relationship,
        "relationship_cards": RELATIONSHIP_CARD_META,
        "quick_reason_chips": QUICK_REASON_CHIPS,
        "how_heard_presets": HOW_HEARD_PRESETS,
        "group_assignees": group_assignees,
        "rep_assignees": rep_assignees,
    }


@require_module_access("check_ins")
@require_GET
def check_ins_dashboard(request):
    """Main Check-In screen with 4 tabs: Live Service, New Check-In, Medallion Owners, History."""
    tab = (request.GET.get("tab") or "live").strip().lower()
    if tab not in ("live", "new", "owners", "history"):
        tab = "live"

    can_write = user_can_write_check_ins(request.user)
    if tab == "new" and not can_write:
        return render(request, "403.html", status=403)

    kpis = get_live_queue_kpis()
    group_assignees, rep_assignees = _get_grouped_active_assignees()
    all_assignees = list(CheckInAssignee.objects.all())
    slack_settings_obj = SlackCheckInSettings.get_solo()

    context = {
        "active_tab": tab,
        "can_write": can_write,
        "kpis": kpis,
        "group_assignees": group_assignees,
        "rep_assignees": rep_assignees,
        "all_assignees": all_assignees,
        "slack_enabled": slack_settings_obj.is_enabled,
        "slack_configured": slack_settings_obj.has_webhook_url,
        "relationship_choices": CheckInRecord.Relationship.choices,
        "owners_count": CheckInRecord.objects.filter(
            relationship__in=CheckInRecord.MEDALLION_OWNER_RELATIONSHIPS
        ).count(),
        "history_count": CheckInRecord.objects.filter(serviced=True).count(),
    }

    if tab == "new":
        initial_rel = request.GET.get("relationship") or CheckInRecord.Relationship.CURRENT_QML_DRIVER
        form = CheckInCreateForm(initial={"relationship": initial_rel})
        context.update(_new_form_context(form))
    elif tab == "live":
        context["live_records"] = list(
            CheckInRecord.objects.filter(serviced=False)
            .select_related("assigned_to", "checked_in_by")
            .order_by("checked_in_at", "id")
        )
    elif tab == "owners":
        owner_status = (request.GET.get("owner_status") or "all").strip().lower()
        owner_q = (request.GET.get("q") or "").strip()
        owners_qs = (
            CheckInRecord.objects.filter(
                relationship__in=CheckInRecord.MEDALLION_OWNER_RELATIONSHIPS
            )
            .select_related("assigned_to", "serviced_by", "checked_in_by")
            .order_by("serviced", "-checked_in_at", "-id")
        )
        if owner_status == "open":
            owners_qs = owners_qs.filter(serviced=False)
        elif owner_status == "completed":
            owners_qs = owners_qs.filter(serviced=True)
        if owner_q:
            owners_qs = owners_qs.filter(
                Q(visitor_name__icontains=owner_q)
                | Q(owner_medallions_or_corp__icontains=owner_q)
                | Q(medallion_no__icontains=owner_q)
                | Q(phone__icontains=owner_q)
                | Q(reason_for_visit__icontains=owner_q)
            )
        export_params = {"scope": "owners"}
        if owner_q:
            export_params["q"] = owner_q
        if owner_status in ("open", "completed"):
            export_params["owner_status"] = owner_status
        context.update(
            {
                "owner_records": list(owners_qs),
                "owner_status": owner_status,
                "owner_q": owner_q,
                "owners_export_url": f"{reverse('check_ins:export')}?{urlencode(export_params)}",
            }
        )
    elif tab == "history":
        base_qs = (
            CheckInRecord.objects.filter(serviced=True)
            .select_related("assigned_to", "serviced_by", "checked_in_by")
            .order_by("-serviced_at", "-checked_in_at", "-id")
        )
        filtered_qs, filters = _filter_history_queryset(request, base_qs)
        paginator = Paginator(filtered_qs, 50)
        page_obj = paginator.get_page(request.GET.get("page"))

        serviced_staff = list(
            User.objects.filter(user_type=User.UserType.STAFF)
            .order_by("first_name", "last_name", "username")
        )
        export_params = {"scope": "history", **{k: v for k, v in filters.items() if v}}
        pagination_params = {"tab": "history", **{k: v for k, v in filters.items() if v}}
        context.update(
            {
                "page_obj": page_obj,
                "history_filters": filters,
                "serviced_staff": serviced_staff,
                "history_export_url": f"{reverse('check_ins:export')}?{urlencode(export_params)}",
                "pagination_qs": urlencode(pagination_params),
            }
        )

    return render(request, "check_ins/dashboard.html", context)


@check_ins_write_required
def new_check_in(request):
    """Create a new Check-In record; fires Slack immediately if assigned_to is chosen."""
    if request.method == "GET":
        initial_rel = (
            request.GET.get("relationship") or CheckInRecord.Relationship.CURRENT_QML_DRIVER
        )
        form = CheckInCreateForm(initial={"relationship": initial_rel})
        slack_settings_obj = SlackCheckInSettings.get_solo()
        context = {
            "active_tab": "new",
            "can_write": True,
            "kpis": get_live_queue_kpis(),
            "slack_enabled": slack_settings_obj.is_enabled,
            "slack_configured": slack_settings_obj.has_webhook_url,
            "owners_count": CheckInRecord.objects.filter(
                relationship__in=CheckInRecord.MEDALLION_OWNER_RELATIONSHIPS
            ).count(),
            "history_count": CheckInRecord.objects.filter(serviced=True).count(),
        }
        context.update(_new_form_context(form))
        return render(request, "check_ins/dashboard.html", context)

    form = CheckInCreateForm(request.POST)
    if not form.is_valid():
        slack_settings_obj = SlackCheckInSettings.get_solo()
        context = {
            "active_tab": "new",
            "can_write": True,
            "kpis": get_live_queue_kpis(),
            "slack_enabled": slack_settings_obj.is_enabled,
            "slack_configured": slack_settings_obj.has_webhook_url,
            "owners_count": CheckInRecord.objects.filter(
                relationship__in=CheckInRecord.MEDALLION_OWNER_RELATIONSHIPS
            ).count(),
            "history_count": CheckInRecord.objects.filter(serviced=True).count(),
        }
        context.update(_new_form_context(form))
        return render(request, "check_ins/dashboard.html", context, status=400)

    with transaction.atomic():
        record: CheckInRecord = form.save(commit=False)
        record.checked_in_by = request.user
        if record.assigned_to is not None:
            record.assigned_at = timezone.now()
        record.save()

        AuditLog.objects.create(
            actor=request.user,
            module="check_ins",
            record_id=str(record.pk),
            action="CHECK_IN_CREATED",
            diff_json={
                "relationship": record.relationship,
                "visitor_name": record.visitor_name,
                "hack_license": record.hack_license,
                "medallion_no": record.medallion_no,
                "assigned_to": record.assigned_to.name if record.assigned_to else None,
            },
        )

    visitor_label = (
        record.visitor_name or record.hack_license or record.owner_medallions_or_corp or "Visitor"
    )
    if record.assigned_to is not None:
        slack_log = send_check_in_assignment_slack(record)
        if slack_log and slack_log.status == CheckInSlackLog.Status.SENT:
            messages.success(
                request,
                f"Checked in {visitor_label} and notified {record.assigned_to.name} in Slack.",
            )
        elif slack_log and slack_log.status == CheckInSlackLog.Status.SKIPPED_DISABLED:
            messages.success(
                request,
                f"Checked in {visitor_label} and assigned to {record.assigned_to.name} (Slack alerts disabled).",
            )
        else:
            messages.error(
                request,
                f"Checked in {visitor_label} and assigned to {record.assigned_to.name}, but Slack notification failed. You can retry from Live Service.",
            )
    else:
        messages.success(request, f"Checked in {visitor_label} (unassigned).")

    return redirect(reverse("check_ins:dashboard") + "?tab=live")


@require_module_access("check_ins")
@require_GET
def lookup_hack(request):
    """Live HTMX / JSON driver lookup by Hack License against pos_mirror.pos_drivers."""
    hack = (request.GET.get("hack") or request.GET.get("hack_license") or "").strip()
    result = lookup_driver_by_hack(hack)

    wants_json = (
        request.GET.get("format") == "json"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if wants_json:
        if result is None:
            return JsonResponse({"found": False, "hack_license": hack})
        return JsonResponse(result)

    return render(
        request,
        "check_ins/_hack_lookup_result.html",
        {
            "query": hack,
            "result": result,
        },
    )


@require_module_access("check_ins")
@require_GET
def live_table_partial(request):
    """HTMX partial returning live KPIs + waiting queue for 20-second auto-refresh."""
    group_assignees, rep_assignees = _get_grouped_active_assignees()
    live_records = list(
        CheckInRecord.objects.filter(serviced=False)
        .select_related("assigned_to", "checked_in_by")
        .order_by("checked_in_at", "id")
    )
    return render(
        request,
        "check_ins/_live_queue_panel.html",
        {
            "live_records": live_records,
            "kpis": get_live_queue_kpis(),
            "can_write": user_can_write_check_ins(request.user),
            "group_assignees": group_assignees,
            "rep_assignees": rep_assignees,
        },
    )


@check_ins_write_required
@require_POST
def assign_check_in(request, pk: int):
    """Assign or reassign a waiting visitor to a Rep/Group and fire Slack only on new assignment."""
    record = get_object_or_404(CheckInRecord.objects.select_related("assigned_to"), pk=pk)
    raw_assignee_id = (request.POST.get("assigned_to") or "").strip()

    old_assignee = record.assigned_to
    old_assignee_id = record.assigned_to_id

    if raw_assignee_id:
        new_assignee = get_object_or_404(CheckInAssignee, pk=int(raw_assignee_id))
    else:
        new_assignee = None

    changed = new_assignee != old_assignee
    if changed:
        with transaction.atomic():
            record.assigned_to = new_assignee
            record.assigned_at = timezone.now() if new_assignee is not None else None
            if new_assignee is None:
                record.last_slack_status = ""
            record.save(update_fields=["assigned_to", "assigned_at", "last_slack_status"])

            AuditLog.objects.create(
                actor=request.user,
                module="check_ins",
                record_id=str(record.pk),
                action="CHECK_IN_ASSIGNED",
                diff_json={
                    "old_assignee": old_assignee.name if old_assignee else None,
                    "new_assignee": new_assignee.name if new_assignee else None,
                },
            )

        if new_assignee is not None and new_assignee.pk != old_assignee_id:
            send_check_in_assignment_slack(record)

    if request.headers.get("HX-Request"):
        group_assignees, rep_assignees = _get_grouped_active_assignees()
        return render(
            request,
            "check_ins/_live_row_with_kpis.html",
            {
                "record": record,
                "kpis": get_live_queue_kpis(),
                "can_write": True,
                "group_assignees": group_assignees,
                "rep_assignees": rep_assignees,
            },
        )

    if changed and new_assignee is not None:
        if record.last_slack_status == CheckInSlackLog.Status.SENT:
            messages.success(request, f"Assigned to {new_assignee.name} and notified Slack.")
        elif record.last_slack_status == CheckInSlackLog.Status.FAILED:
            messages.error(request, f"Assigned to {new_assignee.name}, but Slack delivery failed.")
        else:
            messages.success(request, f"Assigned to {new_assignee.name}.")
    return redirect(reverse("check_ins:dashboard") + "?tab=live")


@check_ins_write_required
@require_POST
def resend_slack(request, pk: int):
    """Retry sending the Slack alert for an assigned check-in record."""
    record = get_object_or_404(CheckInRecord.objects.select_related("assigned_to"), pk=pk)
    if record.assigned_to is not None:
        slack_log = send_check_in_assignment_slack(record)
        AuditLog.objects.create(
            actor=request.user,
            module="check_ins",
            record_id=str(record.pk),
            action="CHECK_IN_SLACK_RESENT",
            diff_json={
                "assignee": record.assigned_to.name,
                "status": slack_log.status if slack_log else "",
            },
        )

    if request.headers.get("HX-Request"):
        group_assignees, rep_assignees = _get_grouped_active_assignees()
        return render(
            request,
            "check_ins/_live_row_with_kpis.html",
            {
                "record": record,
                "kpis": get_live_queue_kpis(),
                "can_write": True,
                "group_assignees": group_assignees,
                "rep_assignees": rep_assignees,
            },
        )
    return redirect(reverse("check_ins:dashboard") + "?tab=live")


@check_ins_write_required
@require_POST
def complete_check_in(request, pk: int):
    """Mark a check-in visit as completed (does NOT fire Slack)."""
    record = get_object_or_404(CheckInRecord.objects.select_related("assigned_to"), pk=pk)
    resolution_notes = (request.POST.get("resolution_notes") or "").strip()

    with transaction.atomic():
        record.serviced = True
        record.serviced_at = timezone.now()
        record.serviced_by = request.user
        if resolution_notes:
            record.resolution_notes = resolution_notes
        record.save(update_fields=["serviced", "serviced_at", "serviced_by", "resolution_notes"])

        AuditLog.objects.create(
            actor=request.user,
            module="check_ins",
            record_id=str(record.pk),
            action="CHECK_IN_COMPLETED",
            diff_json={
                "visitor_name": record.visitor_name,
                "assigned_to": record.assigned_to.name if record.assigned_to else None,
                "wait_minutes": record.wait_minutes,
                "resolution_notes": record.resolution_notes,
            },
        )

    if request.headers.get("HX-Request"):
        return render(
            request,
            "check_ins/_live_kpi_strip.html",
            {
                "kpis": get_live_queue_kpis(),
                "oob": True,
            },
        )

    messages.success(
        request,
        f"Marked {record.visitor_name or record.hack_license or 'visit'} as completed.",
    )
    return redirect(reverse("check_ins:dashboard") + "?tab=live")


@admin_required
@require_POST
def delete_check_in(request, pk: int):
    """Admin-only permanent deletion of a completed historical CheckInRecord."""
    record = get_object_or_404(CheckInRecord, pk=pk)
    if not record.serviced:
        return HttpResponse(
            "Only completed historical check-in records can be deleted.",
            status=400,
        )

    visitor_label = (
        record.visitor_name or record.hack_license or record.owner_medallions_or_corp or f"#{record.pk}"
    )
    snapshot = {
        "record_id": record.pk,
        "visitor_name": record.visitor_name,
        "hack_license": record.hack_license,
        "medallion_no": record.medallion_no,
        "relationship": record.relationship,
        "checked_in_at": record.checked_in_at.isoformat() if record.checked_in_at else None,
    }

    with transaction.atomic():
        AuditLog.objects.create(
            actor=request.user,
            module="check_ins",
            record_id=str(record.pk),
            action="CHECK_IN_DELETED",
            diff_json=snapshot,
        )
        record.delete()

    if request.headers.get("HX-Request"):
        return HttpResponse("")

    messages.success(request, f"Deleted historical check-in record for {visitor_label}.")
    return_qs = (request.POST.get("return_qs") or "").strip().lstrip("?")
    if return_qs and "tab=history" in return_qs:
        return redirect(f"{reverse('check_ins:dashboard')}?{return_qs}")
    return redirect(reverse("check_ins:dashboard") + "?tab=history")


@require_module_access("check_ins")
@require_GET
def export_check_ins_csv(request):
    """Export Medallion Owner inquiries or Historical Service check-ins to CSV."""
    scope = (request.GET.get("scope") or "history").strip().lower()
    response = HttpResponse(content_type="text/csv")
    today_str = timezone.localdate().isoformat()

    writer = csv.writer(response)
    if scope == "owners":
        response["Content-Disposition"] = (
            f'attachment; filename="check_ins_medallion_owners_{today_str}.csv"'
        )
        qs = (
            CheckInRecord.objects.filter(
                relationship__in=CheckInRecord.MEDALLION_OWNER_RELATIONSHIPS
            )
            .select_related("assigned_to", "serviced_by")
            .order_by("serviced", "-checked_in_at", "-id")
        )
        owner_status = (request.GET.get("owner_status") or "all").strip().lower()
        owner_q = (request.GET.get("q") or "").strip()
        if owner_status == "open":
            qs = qs.filter(serviced=False)
        elif owner_status == "completed":
            qs = qs.filter(serviced=True)
        if owner_q:
            qs = qs.filter(
                Q(visitor_name__icontains=owner_q)
                | Q(owner_medallions_or_corp__icontains=owner_q)
                | Q(medallion_no__icontains=owner_q)
                | Q(phone__icontains=owner_q)
                | Q(reason_for_visit__icontains=owner_q)
            )
        writer.writerow(
            [
                "Checked In",
                "Relationship",
                "Name",
                "Phone",
                "Email",
                "Medallion / Corp",
                "Buy or Sell",
                "Has Loan",
                "Loan Payoff Est.",
                "Reason for Visit",
                "Assigned Rep / Group",
                "Status",
                "Serviced At",
            ]
        )
        for rec in qs:
            ny_in = rec.checked_in_at.astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p")
            ny_out = (
                rec.serviced_at.astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p")
                if rec.serviced_at
                else ""
            )
            has_loan_str = (
                "Yes" if rec.has_medallion_loan is True else ("No" if rec.has_medallion_loan is False else "")
            )
            writer.writerow(
                [
                    sanitize_csv_cell(ny_in),
                    sanitize_csv_cell(rec.relationship),
                    sanitize_csv_cell(rec.visitor_name),
                    sanitize_csv_cell(rec.phone),
                    sanitize_csv_cell(rec.email),
                    sanitize_csv_cell(rec.owner_medallions_or_corp or rec.medallion_no),
                    sanitize_csv_cell(rec.buy_or_sell),
                    sanitize_csv_cell(has_loan_str),
                    sanitize_csv_cell(rec.loan_payoff_estimate),
                    sanitize_csv_cell(rec.reason_for_visit),
                    sanitize_csv_cell(rec.assigned_to.name if rec.assigned_to else "Unassigned"),
                    sanitize_csv_cell("Completed" if rec.serviced else "Waiting"),
                    sanitize_csv_cell(ny_out),
                ]
            )
        return response

    response["Content-Disposition"] = (
        f'attachment; filename="check_ins_history_{today_str}.csv"'
    )
    base_qs = (
        CheckInRecord.objects.filter(serviced=True)
        .select_related("assigned_to", "serviced_by", "checked_in_by")
        .order_by("-serviced_at", "-checked_in_at", "-id")
    )
    filtered_qs, _ = _filter_history_queryset(request, base_qs)
    writer.writerow(
        [
            "Checked In",
            "Completed At",
            "Wait Time",
            "Relationship",
            "Visitor Name",
            "Hack License",
            "Medallion",
            "Role / Lease",
            "Phone",
            "Reason for Visit",
            "Assigned Rep / Group",
            "Serviced By",
            "Resolution Notes",
        ]
    )
    for rec in filtered_qs:
        ny_in = rec.checked_in_at.astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p")
        ny_out = (
            rec.serviced_at.astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p")
            if rec.serviced_at
            else ""
        )
        writer.writerow(
            [
                sanitize_csv_cell(ny_in),
                sanitize_csv_cell(ny_out),
                sanitize_csv_cell(rec.wait_display),
                sanitize_csv_cell(rec.relationship),
                sanitize_csv_cell(rec.visitor_name),
                sanitize_csv_cell(rec.hack_license),
                sanitize_csv_cell(rec.display_medallion),
                sanitize_csv_cell(rec.driver_role_snapshot),
                sanitize_csv_cell(rec.phone),
                sanitize_csv_cell(rec.reason_for_visit),
                sanitize_csv_cell(rec.assigned_to.name if rec.assigned_to else "Unassigned"),
                sanitize_csv_cell(rec.serviced_by.username if rec.serviced_by else ""),
                sanitize_csv_cell(rec.resolution_notes),
            ]
        )
    return response


# ---------------------------------------------------------------------------
# Admin Settings: Check-In & Slack (/ops/settings/slack/)
# ---------------------------------------------------------------------------


@admin_required
def slack_settings(request):
    """Admin-only Settings tab for Check-In Slack Webhook, Assignees, and Delivery Log."""
    config = SlackCheckInSettings.get_solo()

    if request.method == "POST":
        form = SlackCheckInSettingsForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            raw_webhook = data.get("webhook_url") or ""
            webhook_updated = bool(raw_webhook)

            diff: dict = {}
            if config.is_enabled != bool(data["is_enabled"]):
                diff["is_enabled"] = {
                    "old": config.is_enabled,
                    "new": bool(data["is_enabled"]),
                }
            if config.channel_label != data["channel_label"]:
                diff["channel_label"] = {
                    "old": config.channel_label,
                    "new": data["channel_label"],
                }

            with transaction.atomic():
                config.is_enabled = bool(data["is_enabled"])
                config.channel_label = data["channel_label"]
                if webhook_updated:
                    config.set_webhook_url(raw_webhook)
                    diff["webhook_url_updated"] = True
                config.updated_by = request.user
                config.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="check_ins",
                    record_id="slack_settings",
                    action="CHECK_IN_SLACK_SETTINGS_UPDATED",
                    diff_json=diff,
                )

            messages.success(
                request,
                "Saved Check-In Slack settings."
                + (" Webhook URL updated and encrypted." if webhook_updated else ""),
            )
            return redirect("check_ins_settings:slack_settings")
    else:
        form = SlackCheckInSettingsForm(
            initial={
                "is_enabled": config.is_enabled,
                "channel_label": config.channel_label,
            }
        )

    assignees = list(CheckInAssignee.objects.all())
    add_assignee_form = CheckInAssigneeForm(initial={"is_active": True, "sort_order": 10})
    recent_logs = list(
        CheckInSlackLog.objects.select_related("check_in").order_by("-created_at", "-id")[:20]
    )

    return render(
        request,
        "check_ins/slack_settings.html",
        {
            "config": config,
            "form": form,
            "assignees": assignees,
            "add_assignee_form": add_assignee_form,
            "recent_logs": recent_logs,
        },
    )


@admin_required
@require_POST
def slack_test(request):
    ok, msg = send_test_slack_message(request.user)
    AuditLog.objects.create(
        actor=request.user,
        module="check_ins",
        record_id="slack_settings",
        action="CHECK_IN_SLACK_TEST_SENT" if ok else "CHECK_IN_SLACK_TEST_FAILED",
        diff_json={"message": msg},
    )
    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    return redirect("check_ins_settings:slack_settings")


@admin_required
@require_POST
def assignee_create(request):
    form = CheckInAssigneeForm(request.POST)
    if form.is_valid():
        assignee = form.save()
        AuditLog.objects.create(
            actor=request.user,
            module="check_ins",
            record_id=str(assignee.pk),
            action="CHECK_IN_ASSIGNEE_CREATED",
            diff_json={
                "name": assignee.name,
                "is_group": assignee.is_group,
                "slack_user_ids": assignee.slack_user_ids,
            },
        )
        messages.success(request, f"Added Check-In assignee '{assignee.name}'.")
    else:
        err_text = "; ".join(
            f"{field}: {', '.join(errs)}" for field, errs in form.errors.items()
        )
        messages.error(request, f"Could not add assignee ({err_text}).")
    return redirect("check_ins_settings:slack_settings")


@admin_required
def assignee_edit(request, pk: int):
    assignee = get_object_or_404(CheckInAssignee, pk=pk)
    if request.method == "POST":
        old_data = {
            "name": assignee.name,
            "is_group": assignee.is_group,
            "slack_user_ids": assignee.slack_user_ids,
            "member_labels": assignee.member_labels,
            "is_active": assignee.is_active,
            "sort_order": assignee.sort_order,
        }
        form = CheckInAssigneeForm(request.POST, instance=assignee)
        if form.is_valid():
            updated = form.save()
            AuditLog.objects.create(
                actor=request.user,
                module="check_ins",
                record_id=str(updated.pk),
                action="CHECK_IN_ASSIGNEE_UPDATED",
                diff_json={
                    "old": old_data,
                    "new": {
                        "name": updated.name,
                        "is_group": updated.is_group,
                        "slack_user_ids": updated.slack_user_ids,
                        "member_labels": updated.member_labels,
                        "is_active": updated.is_active,
                        "sort_order": updated.sort_order,
                    },
                },
            )
            messages.success(request, f"Updated '{updated.name}'.")
            return redirect("check_ins_settings:slack_settings")
    else:
        form = CheckInAssigneeForm(instance=assignee)

    return render(
        request,
        "check_ins/assignee_edit.html",
        {
            "assignee": assignee,
            "form": form,
        },
    )


@admin_required
@require_POST
def assignee_toggle(request, pk: int):
    assignee = get_object_or_404(CheckInAssignee, pk=pk)
    assignee.is_active = not assignee.is_active
    assignee.save(update_fields=["is_active"])
    AuditLog.objects.create(
        actor=request.user,
        module="check_ins",
        record_id=str(assignee.pk),
        action="CHECK_IN_ASSIGNEE_TOGGLED",
        diff_json={"name": assignee.name, "is_active": assignee.is_active},
    )
    state_label = "activated" if assignee.is_active else "deactivated"
    messages.success(request, f"{assignee.name} {state_label}.")
    return redirect("check_ins_settings:slack_settings")


@admin_required
@require_POST
def assignee_delete(request, pk: int):
    assignee = get_object_or_404(CheckInAssignee, pk=pk)
    name = assignee.name
    assignee_id = str(assignee.pk)
    assignee.delete()
    AuditLog.objects.create(
        actor=request.user,
        module="check_ins",
        record_id=assignee_id,
        action="CHECK_IN_ASSIGNEE_DELETED",
        diff_json={"name": name},
    )
    messages.success(request, f"Deleted Check-In assignee '{name}'.")
    return redirect("check_ins_settings:slack_settings")
