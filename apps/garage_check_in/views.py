import csv
from datetime import datetime, timedelta
from decimal import Decimal
import io
from urllib.parse import urlencode
import uuid

from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import DurationField, ExpressionWrapper, F, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_ops_dashboard_cache
from apps.core.models import AuditLog
from apps.core.modules import is_garage_only_user
from apps.core.permissions import admin_required, require_module_access, require_superuser
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime
from apps.garage_check_in.forms import (
    GarageCheckInCreateForm,
    GarageCheckInSettingsForm,
    GarageMechanicForm,
)
from apps.garage_check_in.importers import import_garage_check_in_workbook
from apps.garage_check_in.models import (
    GarageCheckInRecord,
    GarageCheckInSettings,
    GarageMechanic,
)
from apps.garage_check_in.permissions import (
    garage_admin_required,
    garage_write_required,
    user_can_write_garage,
    user_is_garage_admin,
)
from apps.garage_check_in.services import (
    apply_lookup_snapshots_to_record,
    get_garage_live_kpis,
    lookup_medallion_for_garage,
    sanitize_csv_cell,
)

MAX_WORKBOOK_UPLOAD_BYTES = 10 * 1024 * 1024


def _parse_date_param(raw: str):
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        return None


def _resolve_kiosk_mode(request) -> tuple[bool, bool]:
    """
    Return `(is_kiosk_mode, can_exit_kiosk)`:
    - Single-module garage-only users are permanently locked into kiosk mode (`can_exit_kiosk = False`).
    - Multi-module / Admin users can toggle `?kiosk=1` / `?kiosk=0` via session.
    """
    if is_garage_only_user(request.user):
        return True, False

    raw_kiosk = (request.GET.get("kiosk") or "").strip()
    if raw_kiosk == "1":
        request.session["garage_kiosk_mode"] = True
    elif raw_kiosk == "0":
        request.session["garage_kiosk_mode"] = False
    return bool(request.session.get("garage_kiosk_mode", False)), True


def _base_template_for_kiosk(is_kiosk_mode: bool) -> str:
    return "garage_check_in/base_kiosk.html" if is_kiosk_mode else "base.html"


def _format_hours_label(hours: Decimal | None) -> str:
    val = Decimal(hours or 0).quantize(Decimal("0.01"))
    if val == val.to_integral_value():
        return f"{int(val)}h"
    return f"{val.normalize()}h"


def _filter_history_queryset(request, base_qs, *, wkly_duration_hours: Decimal | None = None):
    q = (request.GET.get("q") or "").strip()
    date_from = _parse_date_param(request.GET.get("date_from", ""))
    date_to = _parse_date_param(request.GET.get("date_to", ""))
    reason = (request.GET.get("reason") or "").strip()
    mechanic_id = (request.GET.get("mechanic") or "").strip()
    lease_type = (request.GET.get("lease_type") or "").strip().upper()
    accident = (request.GET.get("accident") or "").strip().lower()
    flagged_only = (request.GET.get("flagged_only") or "").strip() in ("1", "true", "on")

    qs = base_qs
    if q:
        qs = qs.filter(
            Q(medallion_no__icontains=q)
            | Q(issue_description__icontains=q)
            | Q(driver_name_snapshot__icontains=q)
            | Q(hack_license_snapshot__icontains=q)
            | Q(cell_phone_snapshot__icontains=q)
            | Q(mechanic__name__icontains=q)
        )
    if date_from:
        qs = qs.filter(checked_in_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(checked_in_at__date__lte=date_to)
    if reason:
        qs = qs.filter(reason=reason)
    if mechanic_id.isdigit():
        qs = qs.filter(mechanic_id=int(mechanic_id))
    elif mechanic_id == "unassigned":
        qs = qs.filter(mechanic__isnull=True)
    if lease_type:
        qs = qs.filter(lease_type_snapshot__iexact=lease_type)
    if accident == "yes":
        qs = qs.filter(is_accident=True)
    elif accident == "no":
        qs = qs.filter(is_accident=False)
    if flagged_only:
        flag_q = (
            Q(flag_expired_tlc=True)
            | Q(flag_expired_mile_run=True)
            | Q(flag_expired_state=True)
            | Q(flag_high_installments=True)
            | Q(flag_high_balance=True)
        )
        thresh_hours = Decimal(wkly_duration_hours or 0)
        if thresh_hours > Decimal("0"):
            thresh_delta = timedelta(seconds=int(thresh_hours * Decimal("3600")))
            qs = qs.annotate(
                _history_duration=ExpressionWrapper(
                    F("checked_out_at") - F("checked_in_at"),
                    output_field=DurationField(),
                )
            )
            flag_q |= Q(
                lease_type_snapshot__iexact="WKLY",
                checked_out=True,
                checked_out_at__isnull=False,
                _history_duration__gt=thresh_delta,
            )
        qs = qs.filter(flag_q)

    filters = {
        "q": q,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "reason": reason,
        "mechanic": mechanic_id if (mechanic_id.isdigit() or mechanic_id == "unassigned") else "",
        "lease_type": lease_type,
        "accident": accident if accident in ("yes", "no") else "",
        "flagged_only": "1" if flagged_only else "",
    }
    return qs, filters


def _new_form_context(form: GarageCheckInCreateForm) -> dict:
    active_mechanics = list(GarageMechanic.objects.filter(is_active=True))
    selected_reason = form["reason"].value() or GarageCheckInRecord.Reason.REPAIR
    med_val = (form["medallion_no"].value() or "").strip()
    initial_lookup = lookup_medallion_for_garage(med_val) if med_val else None
    return {
        "form": form,
        "selected_reason": selected_reason,
        "reason_choices": GarageCheckInRecord.Reason.choices,
        "active_mechanics": active_mechanics,
        "initial_lookup": initial_lookup,
    }


@require_module_access("garage_check_in")
@require_GET
def garage_dashboard(request):
    """Main Garage Check-In screen with 3 tabs: In Garage, + New Garage Check-In, History."""
    tab = (request.GET.get("tab") or "live").strip().lower()
    if tab not in ("live", "new", "history"):
        tab = "live"

    can_write = user_can_write_garage(request.user)
    if tab == "new" and not can_write:
        return render(request, "403.html", status=403)

    is_kiosk_mode, can_exit_kiosk = _resolve_kiosk_mode(request)
    kpis = get_garage_live_kpis()
    active_mechanics = list(GarageMechanic.objects.filter(is_active=True))
    all_mechanics = list(GarageMechanic.objects.all())
    cfg = GarageCheckInSettings.get_solo()

    context = {
        "active_tab": tab,
        "can_write": can_write,
        "is_garage_admin": user_is_garage_admin(request.user),
        "is_kiosk_mode": is_kiosk_mode,
        "can_exit_kiosk": can_exit_kiosk,
        "base_template": _base_template_for_kiosk(is_kiosk_mode),
        "kpis": kpis,
        "active_mechanics": active_mechanics,
        "all_mechanics": all_mechanics,
        "garage_settings": cfg,
        "wkly_duration_label": _format_hours_label(cfg.wkly_history_duration_hours),
        "reason_choices": GarageCheckInRecord.Reason.choices,
        "history_count": GarageCheckInRecord.objects.filter(checked_out=True).count(),
    }

    if tab == "new":
        initial_med = (request.GET.get("medallion") or "").strip().upper()
        form = GarageCheckInCreateForm(
            initial={
                "reason": GarageCheckInRecord.Reason.REPAIR,
                "medallion_no": initial_med,
            }
        )
        context.update(_new_form_context(form))
    elif tab == "live":
        live_records = list(
            GarageCheckInRecord.objects.filter(checked_out=False)
            .select_related("mechanic", "checked_in_by")
            .order_by("checked_in_at", "id")
        )
        context["live_records"] = live_records
    elif tab == "history":
        base_qs = (
            GarageCheckInRecord.objects.filter(checked_out=True)
            .select_related("mechanic", "checked_in_by", "checked_out_by")
            .order_by("-checked_out_at", "-checked_in_at", "-id")
        )
        filtered_qs, filters = _filter_history_queryset(
            request,
            base_qs,
            wkly_duration_hours=cfg.wkly_history_duration_hours,
        )
        filtered_qs, sort_state = apply_table_sort(
            filtered_qs,
            request,
            {
                "checked_in": "checked_in_at",
                "checked_out": "checked_out_at",
                "medallion": "medallion_no",
                "reason": "reason",
                "lease_type": "lease_type_snapshot",
                "installments": "installments_snapshot",
                "balance": "driver_balance_snapshot",
                "mechanic": "mechanic__name",
            },
        )
        paginator = Paginator(filtered_qs, 50)
        page_obj = paginator.get_page(request.GET.get("page"))
        wkly_thresh = cfg.wkly_history_duration_hours
        for rec in page_obj.object_list:
            rec.wkly_duration_flagged = rec.is_wkly_over_duration(wkly_thresh)

        export_params = {"scope": "history", **{k: v for k, v in filters.items() if v}}
        pagination_params = {"tab": "history", **{k: v for k, v in filters.items() if v}}
        if sort_state["sort"]:
            pagination_params["sort"] = sort_state["sort"]
            pagination_params["dir"] = sort_state["dir"]
        context.update(
            {
                "page_obj": page_obj,
                "history_filters": filters,
                "sort_state": sort_state,
                "history_export_url": f"{reverse('garage_check_in:export')}?{urlencode(export_params)}",
                "pagination_qs": urlencode(pagination_params),
            }
        )

    return render(request, "garage_check_in/dashboard.html", context)


@garage_write_required
def new_garage_check_in(request):
    """Create a new Garage Check-In record capturing live Bekman's compliance & balance flags."""
    is_kiosk_mode, can_exit_kiosk = _resolve_kiosk_mode(request)
    cfg = GarageCheckInSettings.get_solo()

    if request.method == "GET":
        initial_med = (request.GET.get("medallion") or "").strip().upper()
        form = GarageCheckInCreateForm(
            initial={
                "reason": GarageCheckInRecord.Reason.REPAIR,
                "medallion_no": initial_med,
            }
        )
        context = {
            "active_tab": "new",
            "can_write": True,
            "is_garage_admin": user_is_garage_admin(request.user),
            "is_kiosk_mode": is_kiosk_mode,
            "can_exit_kiosk": can_exit_kiosk,
            "base_template": _base_template_for_kiosk(is_kiosk_mode),
            "kpis": get_garage_live_kpis(),
            "garage_settings": cfg,
            "wkly_duration_label": _format_hours_label(cfg.wkly_history_duration_hours),
            "history_count": GarageCheckInRecord.objects.filter(checked_out=True).count(),
        }
        context.update(_new_form_context(form))
        return render(request, "garage_check_in/dashboard.html", context)

    form = GarageCheckInCreateForm(request.POST)
    if not form.is_valid():
        context = {
            "active_tab": "new",
            "can_write": True,
            "is_garage_admin": user_is_garage_admin(request.user),
            "is_kiosk_mode": is_kiosk_mode,
            "can_exit_kiosk": can_exit_kiosk,
            "base_template": _base_template_for_kiosk(is_kiosk_mode),
            "kpis": get_garage_live_kpis(),
            "garage_settings": cfg,
            "wkly_duration_label": _format_hours_label(cfg.wkly_history_duration_hours),
            "history_count": GarageCheckInRecord.objects.filter(checked_out=True).count(),
        }
        context.update(_new_form_context(form))
        return render(request, "garage_check_in/dashboard.html", context, status=400)

    med_no = form.cleaned_data["medallion_no"]
    lookup = lookup_medallion_for_garage(med_no)

    with transaction.atomic():
        record: GarageCheckInRecord = form.save(commit=False)
        record.checked_in_by = request.user
        apply_lookup_snapshots_to_record(record, lookup)
        record.save()

        AuditLog.objects.create(
            actor=request.user,
            module="garage_check_in",
            record_id=str(record.pk),
            action="GARAGE_CHECK_IN_CREATED",
            diff_json={
                "medallion_no": record.medallion_no,
                "reason": record.reason,
                "is_accident": record.is_accident,
                "mechanic": record.mechanic.name if record.mechanic else None,
                "lease_type": record.lease_type_snapshot,
                "flags": record.active_flag_labels,
            },
        )
    invalidate_ops_dashboard_cache()

    if record.has_any_flag:
        flags_str = ", ".join(record.active_flag_labels)
        messages.error(
            request,
            f"Checked in {record.medallion_no} ({record.get_reason_display()}) — FLAGGED: {flags_str}.",
        )
    else:
        messages.success(
            request,
            f"Checked in {record.medallion_no} ({record.get_reason_display()}).",
        )
    return redirect(reverse("garage_check_in:dashboard") + "?tab=live")


@require_module_access("garage_check_in")
@require_GET
def lookup_medallion(request):
    """Live HTMX / JSON medallion lookup against Bekman's pos_mirror."""
    raw_med = (
        request.GET.get("medallion_no")
        or request.GET.get("medallion")
        or ""
    ).strip()
    result = lookup_medallion_for_garage(raw_med)

    wants_json = (
        request.GET.get("format") == "json"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if wants_json:
        return JsonResponse(
            {
                "query": result["query"],
                "found": result["found"],
                "is_active_medallion": result["is_active_medallion"],
                "medallion_no": result["medallion_no"],
                "plate": result.get("plate", ""),
                "make_year": result.get("make_year", ""),
                "model": result.get("model", ""),
                "lease_type": result.get("lease_type", ""),
                "driver_name": result.get("driver_name", ""),
                "hack_license": result.get("hack_license", ""),
                "cell_phone": result.get("cell_phone", ""),
                "installments_remaining": str(result.get("installments_remaining", Decimal("0.00"))),
                "balance_owed": str(result.get("balance_owed", Decimal("0.00"))),
                "flag_expired_tlc": result.get("flag_expired_tlc", False),
                "flag_expired_mile_run": result.get("flag_expired_mile_run", False),
                "flag_expired_state": result.get("flag_expired_state", False),
                "flag_high_installments": result.get("flag_high_installments", False),
                "flag_high_balance": result.get("flag_high_balance", False),
                "alerts": result.get("alerts", []),
            }
        )

    return render(
        request,
        "garage_check_in/_medallion_lookup_result.html",
        {
            "query": raw_med,
            "result": result,
        },
    )


@require_module_access("garage_check_in")
@require_GET
def live_table_partial(request):
    """HTMX partial returning live KPIs + open garage queue for 20-second auto-refresh."""
    active_mechanics = list(GarageMechanic.objects.filter(is_active=True))
    live_records = list(
        GarageCheckInRecord.objects.filter(checked_out=False)
        .select_related("mechanic", "checked_in_by")
        .order_by("checked_in_at", "id")
    )
    return render(
        request,
        "garage_check_in/_live_queue_panel.html",
        {
            "live_records": live_records,
            "kpis": get_garage_live_kpis(),
            "can_write": user_can_write_garage(request.user),
            "active_mechanics": active_mechanics,
        },
    )


@garage_write_required
@require_POST
def assign_mechanic(request, pk: int):
    """Assign or update Mechanic on an open Garage Check-In record."""
    record = get_object_or_404(GarageCheckInRecord.objects.select_related("mechanic"), pk=pk)
    raw_mech_id = (request.POST.get("mechanic") or "").strip()

    old_mech = record.mechanic
    if raw_mech_id:
        new_mech = get_object_or_404(GarageMechanic, pk=int(raw_mech_id))
    else:
        new_mech = None

    if new_mech != old_mech:
        with transaction.atomic():
            record.mechanic = new_mech
            record.save(update_fields=["mechanic"])

            AuditLog.objects.create(
                actor=request.user,
                module="garage_check_in",
                record_id=str(record.pk),
                action="GARAGE_MECHANIC_ASSIGNED",
                diff_json={
                    "medallion_no": record.medallion_no,
                    "old_mechanic": old_mech.name if old_mech else None,
                    "new_mechanic": new_mech.name if new_mech else None,
                },
            )
        invalidate_ops_dashboard_cache()

    if request.headers.get("HX-Request"):
        return render(
            request,
            "garage_check_in/_live_row_with_kpis.html",
            {
                "record": record,
                "kpis": get_garage_live_kpis(),
                "can_write": True,
                "active_mechanics": list(GarageMechanic.objects.filter(is_active=True)),
            },
        )

    messages.success(
        request,
        f"Updated mechanic for {record.medallion_no} to {new_mech.name if new_mech else 'Unassigned'}.",
    )
    return redirect(reverse("garage_check_in:dashboard") + "?tab=live")


@garage_write_required
@require_POST
def checkout_record(request, pk: int):
    """Check out a vehicle from the garage."""
    record = get_object_or_404(GarageCheckInRecord.objects.select_related("mechanic"), pk=pk)
    resolution_notes = (request.POST.get("resolution_notes") or "").strip()

    if not record.checked_out:
        with transaction.atomic():
            record.checked_out = True
            record.checked_out_at = timezone.now()
            record.checked_out_by = request.user
            if resolution_notes:
                record.resolution_notes = resolution_notes
            record.save(
                update_fields=[
                    "checked_out",
                    "checked_out_at",
                    "checked_out_by",
                    "resolution_notes",
                ]
            )

            AuditLog.objects.create(
                actor=request.user,
                module="garage_check_in",
                record_id=str(record.pk),
                action="GARAGE_CHECKED_OUT",
                diff_json={
                    "medallion_no": record.medallion_no,
                    "mechanic": record.mechanic.name if record.mechanic else None,
                    "duration_minutes": record.duration_minutes,
                    "resolution_notes": record.resolution_notes,
                },
            )
        invalidate_ops_dashboard_cache()

    if request.headers.get("HX-Request"):
        return render(
            request,
            "garage_check_in/_live_kpi_strip.html",
            {
                "kpis": get_garage_live_kpis(),
                "oob": True,
            },
        )

    messages.success(request, f"Checked out {record.medallion_no} from garage.")
    return redirect(reverse("garage_check_in:dashboard") + "?tab=live")


@garage_admin_required
@require_POST
def delete_garage_record(request, pk: int):
    """Admin-only permanent deletion of a checked-out historical GarageCheckInRecord."""
    record = get_object_or_404(GarageCheckInRecord, pk=pk)
    if not record.checked_out:
        return HttpResponse(
            "Only checked-out historical garage records can be deleted.",
            status=400,
        )

    med_label = record.medallion_no or f"#{record.pk}"
    snapshot = {
        "record_id": record.pk,
        "medallion_no": record.medallion_no,
        "reason": record.reason,
        "checked_in_at": record.checked_in_at.isoformat() if record.checked_in_at else None,
    }
    with transaction.atomic():
        AuditLog.objects.create(
            actor=request.user,
            module="garage_check_in",
            record_id=str(record.pk),
            action="GARAGE_CHECK_IN_DELETED",
            diff_json=snapshot,
        )
        record.delete()
    invalidate_ops_dashboard_cache()

    if request.headers.get("HX-Request"):
        return HttpResponse("")

    messages.success(request, f"Deleted historical garage record for {med_label}.")
    return_qs = (request.POST.get("return_qs") or "").strip().lstrip("?")
    if return_qs and "tab=history" in return_qs:
        return redirect(f"{reverse('garage_check_in:dashboard')}?{return_qs}")
    return redirect(reverse("garage_check_in:dashboard") + "?tab=history")


@require_module_access("garage_check_in")
@require_GET
def export_garage_csv(request):
    """Export live or historical Garage Check-In records to CSV in Eastern Time."""
    scope = (request.GET.get("scope") or "history").strip().lower()
    response = HttpResponse(content_type="text/csv")
    today_str = eastern_today().isoformat()
    writer = csv.writer(response)

    cfg = GarageCheckInSettings.get_solo()
    wkly_thresh = cfg.wkly_history_duration_hours
    wkly_label = _format_hours_label(wkly_thresh)

    if scope == "live":
        response["Content-Disposition"] = (
            f'attachment; filename="garage_in_garage_{today_str}.csv"'
        )
        qs = (
            GarageCheckInRecord.objects.filter(checked_out=False)
            .select_related("mechanic", "checked_in_by")
            .order_by("checked_in_at", "id")
        )
    else:
        response["Content-Disposition"] = (
            f'attachment; filename="garage_check_in_history_{today_str}.csv"'
        )
        base_qs = (
            GarageCheckInRecord.objects.filter(checked_out=True)
            .select_related("mechanic", "checked_in_by", "checked_out_by")
            .order_by("-checked_out_at", "-checked_in_at", "-id")
        )
        qs, _ = _filter_history_queryset(
            request,
            base_qs,
            wkly_duration_hours=wkly_thresh,
        )

    writer.writerow(
        [
            "Repair ID",
            "Checked In (ET)",
            "Medallion",
            "Lease Type",
            "Installments",
            "Balance Owed",
            "Reason",
            "Issue",
            "Accident",
            "Mechanic",
            "Flags",
            "TLC Inspection",
            "Mile Run",
            "State Inspection",
            "Year",
            "Model",
            "Driver",
            "Cell Phone",
            "Checked Out",
            "Check Out Time (ET)",
            "Duration",
            "Hours",
        ]
    )

    for rec in qs:
        accident_str = (
            "Yes" if rec.is_accident is True else ("No" if rec.is_accident is False else "")
        )
        row_flags = list(rec.active_flag_labels)
        if scope != "live" and rec.is_wkly_over_duration(wkly_thresh):
            row_flags.append(f"WKLY > {wkly_label}")
        writer.writerow(
            [
                sanitize_csv_cell(rec.external_repair_id),
                sanitize_csv_cell(format_est_csv_datetime(rec.checked_in_at)),
                sanitize_csv_cell(rec.medallion_no),
                sanitize_csv_cell(rec.lease_type_snapshot),
                sanitize_csv_cell(rec.installments_snapshot if rec.installments_snapshot is not None else ""),
                sanitize_csv_cell(rec.balance_owed if rec.driver_balance_snapshot is not None else ""),
                sanitize_csv_cell(rec.reason),
                sanitize_csv_cell(rec.issue_description),
                sanitize_csv_cell(accident_str),
                sanitize_csv_cell(rec.mechanic.name if rec.mechanic else ""),
                sanitize_csv_cell(", ".join(row_flags)),
                sanitize_csv_cell(format_est_csv_datetime(rec.tlc_inspection_snapshot) if rec.tlc_inspection_snapshot else ""),
                sanitize_csv_cell(rec.mile_run_snapshot.isoformat() if rec.mile_run_snapshot else ""),
                sanitize_csv_cell(rec.state_inspection_snapshot.isoformat() if rec.state_inspection_snapshot else ""),
                sanitize_csv_cell(rec.vehicle_year_snapshot),
                sanitize_csv_cell(rec.vehicle_model_snapshot),
                sanitize_csv_cell(rec.driver_name_snapshot),
                sanitize_csv_cell(rec.cell_phone_snapshot),
                sanitize_csv_cell("TRUE" if rec.checked_out else "FALSE"),
                sanitize_csv_cell(format_est_csv_datetime(rec.checked_out_at) if rec.checked_out_at else ""),
                sanitize_csv_cell(rec.duration_display),
                sanitize_csv_cell(rec.duration_hours),
            ]
        )
    return response


# ---------------------------------------------------------------------------
# Admin Settings: Garage Check-In (/ops/settings/garage-check-in/)
# ---------------------------------------------------------------------------


@admin_required
def garage_settings(request):
    """Admin-only Settings page for Garage Check-In thresholds, Mechanics, and Superuser importer."""
    config = GarageCheckInSettings.get_solo()

    if request.method == "POST":
        form = GarageCheckInSettingsForm(request.POST, instance=config)
        if form.is_valid():
            old_inst = config.high_installments_threshold
            old_bal = config.high_balance_threshold
            old_wkly_hours = config.wkly_history_duration_hours
            old_state = config.flag_expired_state_inspection
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="garage_check_in",
                    record_id="garage_settings",
                    action="GARAGE_SETTINGS_UPDATED",
                    diff_json={
                        "high_installments_threshold": {
                            "old": str(old_inst),
                            "new": str(obj.high_installments_threshold),
                        },
                        "high_balance_threshold": {
                            "old": str(old_bal),
                            "new": str(obj.high_balance_threshold),
                        },
                        "wkly_history_duration_hours": {
                            "old": str(old_wkly_hours),
                            "new": str(obj.wkly_history_duration_hours),
                        },
                        "flag_expired_state_inspection": {
                            "old": old_state,
                            "new": obj.flag_expired_state_inspection,
                        },
                    },
                )
            invalidate_ops_dashboard_cache()
            messages.success(request, "Saved Garage Check-In alert thresholds.")
            return redirect("garage_check_in_settings:settings")
    else:
        form = GarageCheckInSettingsForm(instance=config)

    mechanics = list(GarageMechanic.objects.all())
    add_mechanic_form = GarageMechanicForm(initial={"is_active": True, "sort_order": 10})
    import_preview = request.session.pop("garage_import_preview", None)

    return render(
        request,
        "garage_check_in/settings.html",
        {
            "config": config,
            "form": form,
            "mechanics": mechanics,
            "add_mechanic_form": add_mechanic_form,
            "import_preview": import_preview,
        },
    )


@admin_required
@require_POST
def mechanic_create(request):
    form = GarageMechanicForm(request.POST)
    if form.is_valid():
        mech = form.save()
        AuditLog.objects.create(
            actor=request.user,
            module="garage_check_in",
            record_id=str(mech.pk),
            action="GARAGE_MECHANIC_CREATED",
            diff_json={"name": mech.name, "sort_order": mech.sort_order},
        )
        messages.success(request, f"Added mechanic '{mech.name}'.")
    else:
        err_text = "; ".join(f"{f}: {', '.join(e)}" for f, e in form.errors.items())
        messages.error(request, f"Could not add mechanic ({err_text}).")
    return redirect("garage_check_in_settings:settings")


@admin_required
def mechanic_edit(request, pk: int):
    mech = get_object_or_404(GarageMechanic, pk=pk)
    if request.method == "POST":
        form = GarageMechanicForm(request.POST, instance=mech)
        if form.is_valid():
            old_name = mech.name
            obj = form.save()
            AuditLog.objects.create(
                actor=request.user,
                module="garage_check_in",
                record_id=str(obj.pk),
                action="GARAGE_MECHANIC_UPDATED",
                diff_json={"old_name": old_name, "new_name": obj.name, "is_active": obj.is_active},
            )
            messages.success(request, f"Updated mechanic '{obj.name}'.")
            return redirect("garage_check_in_settings:settings")
    else:
        form = GarageMechanicForm(instance=mech)
    return render(
        request,
        "garage_check_in/mechanic_edit.html",
        {"mechanic": mech, "form": form},
    )


@admin_required
@require_POST
def mechanic_toggle(request, pk: int):
    mech = get_object_or_404(GarageMechanic, pk=pk)
    mech.is_active = not mech.is_active
    mech.save(update_fields=["is_active"])
    AuditLog.objects.create(
        actor=request.user,
        module="garage_check_in",
        record_id=str(mech.pk),
        action="GARAGE_MECHANIC_TOGGLED",
        diff_json={"name": mech.name, "is_active": mech.is_active},
    )
    messages.success(
        request,
        f"{'Activated' if mech.is_active else 'Deactivated'} mechanic '{mech.name}'.",
    )
    return redirect("garage_check_in_settings:settings")


@admin_required
@require_POST
def mechanic_delete(request, pk: int):
    mech = get_object_or_404(GarageMechanic, pk=pk)
    name = mech.name
    AuditLog.objects.create(
        actor=request.user,
        module="garage_check_in",
        record_id=str(mech.pk),
        action="GARAGE_MECHANIC_DELETED",
        diff_json={"name": name},
    )
    mech.delete()
    messages.success(request, f"Deleted mechanic '{name}'.")
    return redirect("garage_check_in_settings:settings")


@require_superuser
@require_POST
def import_workbook_view(request):
    """Superuser-only Excel workbook Dry Run / Commit importer for Garage Check-In history."""
    mode = (request.POST.get("mode") or "dry_run").strip().lower()
    staged_token = (request.POST.get("staged_token") or "").strip()
    uploaded = request.FILES.get("workbook")

    raw_bytes: bytes | None = None
    cache_key = ""

    if uploaded is not None:
        if uploaded.size > MAX_WORKBOOK_UPLOAD_BYTES:
            messages.error(request, "Workbook exceeds 10 MB upload limit.")
            return redirect("garage_check_in_settings:settings")
        if not uploaded.name.lower().endswith(".xlsx"):
            messages.error(request, "Please upload a valid .xlsx Excel workbook.")
            return redirect("garage_check_in_settings:settings")
        raw_bytes = uploaded.read()
    elif staged_token:
        cache_key = f"garage_import:{request.user.pk}:{staged_token}"
        raw_bytes = cache.get(cache_key)

    if not raw_bytes:
        messages.error(
            request,
            "Select a .xlsx workbook to preview or import (staged preview expires after 15 minutes).",
        )
        return redirect("garage_check_in_settings:settings")

    try:
        if mode == "commit":
            result = import_garage_check_in_workbook(
                io.BytesIO(raw_bytes),
                dry_run=False,
                actor=request.user,
            )
            if cache_key:
                cache.delete(cache_key)
            messages.success(
                request,
                f"Imported {result['total_rows']} rows from '{result['sheet_name']}': "
                f"{result['created']} created, {result['updated']} updated, {result['skipped']} skipped.",
            )
            return redirect("garage_check_in_settings:settings")

        result = import_garage_check_in_workbook(
            io.BytesIO(raw_bytes),
            dry_run=True,
            actor=request.user,
        )
        new_token = uuid.uuid4().hex
        cache.set(
            f"garage_import:{request.user.pk}:{new_token}",
            raw_bytes,
            timeout=900,
        )
        result["staged_token"] = new_token
        result["filename"] = uploaded.name if uploaded is not None else "Staged Workbook"
        request.session["garage_import_preview"] = result
        messages.success(
            request,
            f"Dry-run preview ready: {result['total_rows']} rows parsed "
            f"({result['created']} new, {result['updated']} updates).",
        )
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"Failed to parse Excel workbook: {exc}")

    return redirect("garage_check_in_settings:settings")
