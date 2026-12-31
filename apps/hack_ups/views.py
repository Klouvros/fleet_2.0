import csv
from datetime import date
import tempfile
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_ops_dashboard_cache
from apps.core.models import AuditLog
from apps.core.permissions import admin_required, require_module_access
from apps.core.sorting import apply_table_sort
from apps.hack_ups.forms import HackUpSettingsForm, HackUpVehicleForm, VehicleModelForm
from apps.hack_ups.importers import import_hack_ups_workbook
from apps.hack_ups.models import (
    MILESTONE_DEFINITIONS,
    MILESTONE_MAP,
    RE_HACK_EXCLUDED_MILESTONES,
    HackUpSettings,
    HackUpVehicle,
    VehicleModel,
)
from apps.hack_ups.permissions import (
    hack_ups_admin_required,
    hack_ups_write_required,
    user_can_write_hack_ups,
    user_is_hack_ups_admin,
)
from apps.hack_ups.services import (
    STAGE_FILTER_CHOICES,
    VALID_STAGE_KEYS,
    build_vehicle_row,
    compute_active_duplicate_reasons,
    filter_hack_up_rows,
    get_hack_ups_kpis,
    get_hack_ups_purge_counts,
    purge_hack_ups_data,
    sanitize_csv_cell,
    serialize_vehicle_snapshot,
    sort_active_rows,
)
from apps.tif.services import handle_hack_up_completed

LEASED_PAGE_SIZE = 50


def _parse_filters(request) -> dict:
    raw_tab = request.GET.get("tab", "active").strip().lower()
    tab = "leased" if raw_tab == "leased" else "active"

    query = request.GET.get("q", "").strip()

    hack_type = request.GET.get("hack_type", "").strip()
    if hack_type not in {c[0] for c in HackUpVehicle.HackType.choices}:
        hack_type = ""

    vehicle_type = request.GET.get("vehicle_type", "").strip().upper()
    if vehicle_type not in {c[0] for c in HackUpVehicle.VehicleType.choices}:
        vehicle_type = ""

    stage = request.GET.get("stage", "").strip()
    if stage not in VALID_STAGE_KEYS:
        stage = ""

    return {
        "tab": tab,
        "query": query,
        "hack_type": hack_type,
        "vehicle_type": vehicle_type,
        "stage": stage,
    }


@require_module_access("hack_ups")
@require_GET
def hack_ups_dashboard(request):
    filters = _parse_filters(request)
    tab = filters["tab"]
    today = timezone.localdate()
    kpis = get_hack_ups_kpis(as_of=today)

    can_write = user_can_write_hack_ups(request.user)
    is_admin = user_is_hack_ups_admin(request.user)

    active_rows: list[dict] = []
    leased_page_obj = None
    filtered_count = 0

    hack_up_sorts = {
        "stage": "stage_sort",
        "medallion": "vehicle.medallion_no",
        "vehicle": ("vehicle.vehicle_year", "vehicle.vehicle_model"),
        "tlc_appt": "vehicle.tlc_appt_date",
        "days": "days_to_hack_up",
    }

    if tab == "active":
        active_vehicles = list(HackUpVehicle.objects.filter(leased=False))
        dup_reasons = compute_active_duplicate_reasons(active_vehicles)
        built = [
            build_vehicle_row(
                v,
                duplicate_reason=dup_reasons.get(v.pk, ""),
                as_of=today,
            )
            for v in active_vehicles
        ]
        filtered = filter_hack_up_rows(
            built,
            query=filters["query"],
            hack_type=filters["hack_type"],
            vehicle_type=filters["vehicle_type"],
            stage=filters["stage"],
        )
        active_rows = sort_active_rows(filtered)
        active_rows, sort_state = apply_table_sort(active_rows, request, hack_up_sorts)
        filtered_count = len(active_rows)
    else:
        leased_vehicles = list(
            HackUpVehicle.objects.filter(leased=True).order_by(
                F("leased_date").desc(nulls_last=True),
                "-updated_at",
                "-id",
            )
        )
        built = [build_vehicle_row(v, as_of=today) for v in leased_vehicles]
        filtered = filter_hack_up_rows(
            built,
            query=filters["query"],
            hack_type=filters["hack_type"],
            vehicle_type=filters["vehicle_type"],
        )
        filtered, sort_state = apply_table_sort(filtered, request, hack_up_sorts)
        filtered_count = len(filtered)
        paginator = Paginator(filtered, LEASED_PAGE_SIZE)
        leased_page_obj = paginator.get_page(request.GET.get("page"))

    export_params = {"tab": tab}
    for key in ("q", "hack_type", "vehicle_type", "stage"):
        val = filters["query"] if key == "q" else filters[key]
        if val:
            export_params[key] = val
    export_query_string = urlencode(export_params)

    context = {
        "tab": tab,
        "kpis": kpis,
        "filters": filters,
        "active_rows": active_rows,
        "leased_page_obj": leased_page_obj,
        "filtered_count": filtered_count,
        "milestones": MILESTONE_DEFINITIONS,
        "hack_type_choices": HackUpVehicle.HackType.choices,
        "vehicle_type_choices": HackUpVehicle.VehicleType.choices,
        "stage_choices": STAGE_FILTER_CHOICES,
        "can_write": can_write,
        "is_admin": is_admin,
        "sort_state": sort_state,
        "export_query_string": export_query_string,
    }
    return render(request, "hack_ups/dashboard.html", context)


@require_module_access("hack_ups")
@hack_ups_write_required
def hack_up_create(request):
    if request.method == "POST":
        form = HackUpVehicleForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                vehicle = form.save(commit=False)
                vehicle.created_by = request.user
                vehicle.updated_by = request.user
                vehicle.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="hack_ups",
                    record_id=str(vehicle.pk),
                    action="HACK_UP_CREATED",
                    diff_json=serialize_vehicle_snapshot(vehicle),
                )
            if vehicle.hack_up:
                handle_hack_up_completed(vehicle, actor=request.user)
            messages.success(
                request,
                f"Added Hack Up vehicle ({vehicle.medallion_no or 'Unassigned'} · {vehicle.vehicle_summary}).",
            )
            return redirect("hack_ups:dashboard")
    else:
        hu_cfg = HackUpSettings.get_solo()
        form = HackUpVehicleForm(
            initial={
                "hack_type": hu_cfg.default_hack_type,
                "vehicle_type": hu_cfg.default_vehicle_type,
            }
        )

    return render(
        request,
        "hack_ups/vehicle_form.html",
        {
            "form": form,
            "is_edit": False,
            "vehicle": None,
            "is_admin": user_is_hack_ups_admin(request.user),
        },
    )


@require_module_access("hack_ups")
@hack_ups_write_required
def hack_up_edit(request, pk: int):
    vehicle = get_object_or_404(HackUpVehicle, pk=pk)

    if request.method == "POST":
        before = serialize_vehicle_snapshot(vehicle)
        form = HackUpVehicleForm(request.POST, instance=vehicle)
        if form.is_valid():
            with transaction.atomic():
                updated = form.save(commit=False)
                updated.updated_by = request.user
                updated.save()
                after = serialize_vehicle_snapshot(updated)
                diff = {
                    key: {"old": before[key], "new": after[key]}
                    for key in after
                    if before.get(key) != after.get(key)
                }
                AuditLog.objects.create(
                    actor=request.user,
                    module="hack_ups",
                    record_id=str(updated.pk),
                    action="HACK_UP_UPDATED",
                    diff_json=diff,
                )
            if updated.hack_up:
                handle_hack_up_completed(updated, actor=request.user)
            messages.success(
                request,
                f"Updated Hack Up vehicle ({updated.medallion_no or 'Unassigned'} · {updated.vehicle_summary}).",
            )
            target_tab = "leased" if updated.leased else "active"
            return redirect(f"{redirect('hack_ups:dashboard').url}?tab={target_tab}")
    else:
        form = HackUpVehicleForm(instance=vehicle)

    return render(
        request,
        "hack_ups/vehicle_form.html",
        {
            "form": form,
            "is_edit": True,
            "vehicle": vehicle,
            "is_admin": user_is_hack_ups_admin(request.user),
        },
    )


@require_module_access("hack_ups")
@hack_ups_write_required
@require_POST
def update_tlc_appt(request, pk: int):
    """Inline HTMX update for HackUpVehicle.tlc_appt_date (accepts YYYY-MM-DD or blank to clear)."""
    raw_date = (request.POST.get("tlc_appt_date") or "").strip()
    if raw_date:
        try:
            new_date = date.fromisoformat(raw_date)
        except ValueError:
            return HttpResponse("Invalid TLC appointment date format (expected YYYY-MM-DD).", status=400)
    else:
        new_date = None

    with transaction.atomic():
        vehicle = get_object_or_404(HackUpVehicle.objects.select_for_update(), pk=pk)
        old_date = vehicle.tlc_appt_date
        if old_date != new_date:
            vehicle.tlc_appt_date = new_date
            vehicle.updated_by = request.user
            vehicle.save(update_fields=["tlc_appt_date", "updated_by", "updated_at"])
            AuditLog.objects.create(
                actor=request.user,
                module="hack_ups",
                record_id=str(vehicle.pk),
                action="HACK_UP_TLC_APPT_UPDATED",
                diff_json={
                    "tlc_appt_date": {
                        "old": old_date.isoformat() if old_date else None,
                        "new": new_date.isoformat() if new_date else None,
                    }
                },
            )
    invalidate_ops_dashboard_cache()

    if request.headers.get("HX-Request") == "true":
        tab = (request.POST.get("tab") or "active").strip().lower()
        if tab not in ("active", "leased"):
            tab = "active"
        kpis = get_hack_ups_kpis()
        active_vehicles = list(HackUpVehicle.objects.filter(leased=False))
        dup_reasons = compute_active_duplicate_reasons(active_vehicles)
        row = build_vehicle_row(
            vehicle,
            duplicate_reason=dup_reasons.get(vehicle.pk, ""),
        )
        cur_qs = parse_qs(urlparse(request.headers.get("HX-Current-URL") or "").query)
        cur_stage = (cur_qs.get("stage") or [""])[0].strip()
        if cur_stage not in VALID_STAGE_KEYS:
            cur_stage = ""
        return render(
            request,
            "hack_ups/_toggle_response.html",
            {
                "row": row,
                "kpis": kpis,
                "can_write": True,
                "tab": tab,
                "filters": {"stage": cur_stage},
                "remove_row": False,
            },
        )

    return redirect("hack_ups:dashboard")


@require_module_access("hack_ups")
@hack_ups_write_required
@require_POST
def toggle_milestone(request, pk: int, milestone: str):
    if milestone not in MILESTONE_MAP:
        raise Http404("Unknown milestone")

    with transaction.atomic():
        vehicle = get_object_or_404(HackUpVehicle.objects.select_for_update(), pk=pk)
        if vehicle.is_rehack and milestone in RE_HACK_EXCLUDED_MILESTONES:
            return HttpResponse(
                "Ordered and Delivered milestones do not apply to Re-Hack vehicles.",
                status=400,
            )
        if "value" in request.POST:
            raw = str(request.POST.get("value") or "").strip().lower()
            target_value = raw in ("1", "true", "on", "yes")
        else:
            target_value = not bool(getattr(vehicle, milestone))

        diff = vehicle.toggle_milestone(milestone, target_value, actor=request.user)
        AuditLog.objects.create(
            actor=request.user,
            module="hack_ups",
            record_id=str(vehicle.pk),
            action="HACK_UP_MILESTONE_TOGGLED",
            diff_json=diff,
        )

    if milestone == "hack_up" and vehicle.hack_up:
        handle_hack_up_completed(vehicle, actor=request.user)

    if request.headers.get("HX-Request") == "true":
        tab = (request.POST.get("tab") or "active").strip().lower()
        if tab not in ("active", "leased"):
            tab = "active"

        kpis = get_hack_ups_kpis()
        moved_out_of_tab = (
            milestone == "leased"
            and ((tab == "active" and vehicle.leased) or (tab == "leased" and not vehicle.leased))
        )

        row = None
        if not moved_out_of_tab:
            active_vehicles = list(HackUpVehicle.objects.filter(leased=False))
            dup_reasons = compute_active_duplicate_reasons(active_vehicles)
            row = build_vehicle_row(
                vehicle,
                duplicate_reason=dup_reasons.get(vehicle.pk, ""),
            )

        cur_qs = parse_qs(urlparse(request.headers.get("HX-Current-URL") or "").query)
        cur_stage = (cur_qs.get("stage") or [""])[0].strip()
        if cur_stage not in VALID_STAGE_KEYS:
            cur_stage = ""
        return render(
            request,
            "hack_ups/_toggle_response.html",
            {
                "row": row,
                "kpis": kpis,
                "can_write": True,
                "tab": tab,
                "filters": {"stage": cur_stage},
                "remove_row": moved_out_of_tab,
            },
        )

    return redirect("hack_ups:dashboard")


@require_module_access("hack_ups")
@hack_ups_admin_required
@require_POST
def hack_up_delete(request, pk: int):
    with transaction.atomic():
        vehicle = get_object_or_404(HackUpVehicle.objects.select_for_update(), pk=pk)
        snapshot = serialize_vehicle_snapshot(vehicle)
        label = f"{vehicle.medallion_no or 'Unassigned'} ({vehicle.vehicle_summary})"
        AuditLog.objects.create(
            actor=request.user,
            module="hack_ups",
            record_id=str(vehicle.pk),
            action="HACK_UP_DELETED",
            diff_json=snapshot,
        )
        vehicle.delete()

    messages.success(request, f"Deleted Hack Up vehicle {label}.")
    return redirect("hack_ups:dashboard")


@require_module_access("hack_ups")
@require_GET
def export_hack_ups_csv(request):
    filters = _parse_filters(request)
    tab = filters["tab"]
    today = timezone.localdate()

    if tab == "active":
        vehicles = list(HackUpVehicle.objects.filter(leased=False))
        dup_reasons = compute_active_duplicate_reasons(vehicles)
        rows = sort_active_rows(
            filter_hack_up_rows(
                [
                    build_vehicle_row(v, duplicate_reason=dup_reasons.get(v.pk, ""), as_of=today)
                    for v in vehicles
                ],
                query=filters["query"],
                hack_type=filters["hack_type"],
                vehicle_type=filters["vehicle_type"],
                stage=filters["stage"],
            )
        )
    else:
        vehicles = list(
            HackUpVehicle.objects.filter(leased=True).order_by(
                F("leased_date").desc(nulls_last=True),
                "-updated_at",
                "-id",
            )
        )
        rows = filter_hack_up_rows(
            [build_vehicle_row(v, as_of=today) for v in vehicles],
            query=filters["query"],
            hack_type=filters["hack_type"],
            vehicle_type=filters["vehicle_type"],
        )

    today_str = today.isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="hack-ups-{tab}-{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    header = [
        "Stage",
        "Duplicate",
        "Medallion",
        "Old Med",
        "Hack Type",
        "Vehicle Type",
        "Year",
        "Model",
        "VIN",
        "TLC Appt Date",
        "Time to TLC (Days)",
        "Days to Hack Up",
        "Notes",
    ]
    for _, _, _, full_label in MILESTONE_DEFINITIONS:
        header.append(full_label)
        header.append(f"{full_label} Date")
    writer.writerow(header)

    for r in rows:
        v = r["vehicle"]
        csv_row = [
            sanitize_csv_cell(r["stage_label"]),
            sanitize_csv_cell(r["duplicate_reason"]),
            sanitize_csv_cell(v.medallion_no or "Unassigned"),
            sanitize_csv_cell(v.old_med),
            sanitize_csv_cell(v.hack_type),
            sanitize_csv_cell(v.vehicle_type),
            str(v.vehicle_year) if v.vehicle_year else "",
            sanitize_csv_cell(v.vehicle_model),
            sanitize_csv_cell(v.vin),
            v.tlc_appt_date.isoformat() if v.tlc_appt_date else "",
            str(r["time_to_tlc"]) if r["time_to_tlc"] is not None else "",
            str(r["days_to_hack_up"]) if r["days_to_hack_up"] is not None else "",
            sanitize_csv_cell(v.notes),
        ]
        for m in r["milestones"]:
            csv_row.append("YES" if m["checked"] else "")
            csv_row.append(m["date_str"])
        writer.writerow(csv_row)

    return response


# ============================================================================
# Admin Settings -> Vehicle Models CRUD (/ops/settings/vehicle-models/)
# ============================================================================

def _vehicle_model_usage_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in (
        HackUpVehicle.objects.exclude(vehicle_model="")
        .values("vehicle_model")
        .annotate(cnt=Count("id"))
    ):
        key = (row["vehicle_model"] or "").strip().upper()
        if key:
            counts[key] = counts.get(key, 0) + int(row["cnt"])
    return counts


@admin_required
@require_GET
def vehicle_models_list(request):
    usage_by_name = _vehicle_model_usage_counts()
    models_rows = [
        {
            "model": vm,
            "usage_count": usage_by_name.get(vm.name.upper(), 0),
        }
        for vm in VehicleModel.objects.all()
    ]
    return render(
        request,
        "hack_ups/vehicle_models_settings.html",
        {
            "models_rows": models_rows,
            "create_form": VehicleModelForm(),
        },
    )


@admin_required
@require_POST
def vehicle_model_create(request):
    form = VehicleModelForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            vm = form.save()
            AuditLog.objects.create(
                actor=request.user,
                module="hack_ups",
                record_id=f"vehicle_model:{vm.pk}",
                action="VEHICLE_MODEL_CREATED",
                diff_json={
                    "name": vm.name,
                    "sort_order": vm.sort_order,
                    "is_active": vm.is_active,
                },
            )
        messages.success(request, f"Added vehicle model '{vm.name}'.")
        return redirect("hack_ups_settings:list")

    usage_by_name = _vehicle_model_usage_counts()
    models_rows = [
        {
            "model": vm,
            "usage_count": usage_by_name.get(vm.name.upper(), 0),
        }
        for vm in VehicleModel.objects.all()
    ]
    return render(
        request,
        "hack_ups/vehicle_models_settings.html",
        {
            "models_rows": models_rows,
            "create_form": form,
        },
    )


@admin_required
def vehicle_model_edit(request, pk: int):
    vm = get_object_or_404(VehicleModel, pk=pk)
    usage_count = HackUpVehicle.objects.filter(vehicle_model__iexact=vm.name).count()

    if request.method == "POST":
        old_name = vm.name
        old_sort = vm.sort_order
        form = VehicleModelForm(request.POST, instance=vm)
        if form.is_valid():
            with transaction.atomic():
                updated = form.save()
                cascaded_count = 0
                if old_name != updated.name:
                    cascaded_count = HackUpVehicle.objects.filter(
                        vehicle_model__iexact=old_name
                    ).update(vehicle_model=updated.name)
                AuditLog.objects.create(
                    actor=request.user,
                    module="hack_ups",
                    record_id=f"vehicle_model:{updated.pk}",
                    action="VEHICLE_MODEL_UPDATED",
                    diff_json={
                        "name": {"old": old_name, "new": updated.name},
                        "sort_order": {"old": old_sort, "new": updated.sort_order},
                        "cascaded_vehicles": cascaded_count,
                    },
                )
            msg = f"Updated vehicle model '{updated.name}'."
            if cascaded_count:
                msg += f" Updated {cascaded_count} existing Hack Up vehicle(s) to match."
            messages.success(request, msg)
            return redirect("hack_ups_settings:list")
    else:
        form = VehicleModelForm(instance=vm)

    return render(
        request,
        "hack_ups/vehicle_model_edit.html",
        {
            "vehicle_model": vm,
            "form": form,
            "usage_count": usage_count,
        },
    )


@admin_required
@require_POST
def vehicle_model_toggle(request, pk: int):
    with transaction.atomic():
        vm = get_object_or_404(VehicleModel.objects.select_for_update(), pk=pk)
        old_val = vm.is_active
        vm.is_active = not old_val
        vm.save(update_fields=["is_active", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="hack_ups",
            record_id=f"vehicle_model:{vm.pk}",
            action="VEHICLE_MODEL_TOGGLED",
            diff_json={
                "name": vm.name,
                "is_active": {"old": old_val, "new": vm.is_active},
            },
        )

    state = "activated" if vm.is_active else "deactivated"
    messages.success(request, f"Vehicle model '{vm.name}' {state}.")
    return redirect("hack_ups_settings:list")


@admin_required
@require_POST
def vehicle_model_delete(request, pk: int):
    with transaction.atomic():
        vm = get_object_or_404(VehicleModel.objects.select_for_update(), pk=pk)
        usage_count = HackUpVehicle.objects.filter(vehicle_model__iexact=vm.name).count()
        if usage_count > 0:
            messages.error(
                request,
                f"Cannot delete '{vm.name}' because {usage_count} Hack Up vehicle"
                f"{'s' if usage_count != 1 else ''} currently use it. Deactivate it instead.",
            )
            return redirect("hack_ups_settings:list")

        name = vm.name
        vm_id = vm.pk
        vm.delete()
        AuditLog.objects.create(
            actor=request.user,
            module="hack_ups",
            record_id=f"vehicle_model:{vm_id}",
            action="VEHICLE_MODEL_DELETED",
            diff_json={"name": name},
        )

    messages.success(request, f"Deleted vehicle model '{name}'.")
    return redirect("hack_ups_settings:list")


@admin_required
def hack_up_settings_view(request):
    """Admin-only configuration page for Hack Ups -> TIF notification & vehicle defaults."""
    cfg = HackUpSettings.get_solo()
    if request.method == "POST":
        form = HackUpSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="hack_ups",
                    record_id="hack_up_settings",
                    action="HACK_UP_SETTINGS_UPDATED",
                    diff_json={
                        "auto_notify_tif_on_wav_complete": obj.auto_notify_tif_on_wav_complete,
                        "default_hack_type": obj.default_hack_type,
                        "default_vehicle_type": obj.default_vehicle_type,
                        "notes": obj.notes,
                    },
                )
            messages.success(request, "Saved Hack Ups settings.")
            return redirect("hack_up_admin_settings")
    else:
        form = HackUpSettingsForm(instance=cfg)

    return render(
        request,
        "hack_ups/hack_up_settings.html",
        {
            "config": cfg,
            "form": form,
        },
    )


def _staged_hack_ups_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "fleet2_hack_ups_imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def import_hack_ups_workbook_view(request):
    """Superuser-only streaming Hack Ups.xlsx (`TLC Appts Live`) preloader with dry-run preview."""
    if not request.user.is_authenticated:
        return redirect("login")
    if not (request.user.is_superuser and getattr(request.user, "is_staff_user", True)):
        return HttpResponseForbidden("Superuser access is required to import Hack Ups workbooks.")

    preview = None
    staged_token = ""
    staged_filename = ""
    include_all_agents = False

    if request.method == "POST":
        action = (request.POST.get("action") or "preview").strip().lower()
        include_all_agents = (request.POST.get("include_all_agents") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        )
        if action == "commit":
            token = (request.POST.get("staged_token") or "").strip()
            session_token = request.session.get("hack_ups_import_staged_token", "")
            if not token or token != session_token:
                messages.error(request, "Invalid or expired staged workbook session. Please upload again.")
                return redirect("hack_ups:import_workbook")
            staged_path = _staged_hack_ups_dir() / f"{token}.xlsx"
            if not staged_path.is_file():
                messages.error(request, "Staged workbook file not found. Please upload again.")
                return redirect("hack_ups:import_workbook")
            session_include_all = bool(
                request.session.get("hack_ups_import_include_all", False)
            )
            if "include_all_present" in request.POST:
                use_include_all = include_all_agents
            else:
                use_include_all = session_include_all
            try:
                res = import_hack_ups_workbook(
                    str(staged_path),
                    include_all_agents=use_include_all,
                    dry_run=False,
                    actor=request.user,
                )
                messages.success(
                    request,
                    f"Hack Ups Workbook imported ({res['matched_rows']} rows): "
                    f"+{res['created']} created, {res['updated']} updated, {res['unchanged']} unchanged.",
                )
            finally:
                staged_path.unlink(missing_ok=True)
                request.session.pop("hack_ups_import_staged_token", None)
                request.session.pop("hack_ups_import_staged_name", None)
                request.session.pop("hack_ups_import_include_all", None)
            return redirect("hack_ups:dashboard")

        uploaded = request.FILES.get("workbook")
        if not uploaded:
            messages.error(request, "Select a Hack Ups .xlsx workbook to preview.")
        elif not uploaded.name.lower().endswith(".xlsx"):
            messages.error(request, "Only .xlsx Excel workbooks are supported.")
        else:
            token = uuid.uuid4().hex
            staged_path = _staged_hack_ups_dir() / f"{token}.xlsx"
            with open(staged_path, "wb+") as dest:
                for chunk in uploaded.chunks():
                    dest.write(chunk)
            try:
                preview = import_hack_ups_workbook(
                    str(staged_path),
                    include_all_agents=include_all_agents,
                    dry_run=True,
                    actor=request.user,
                )
                staged_token = token
                staged_filename = uploaded.name
                request.session["hack_ups_import_staged_token"] = token
                request.session["hack_ups_import_staged_name"] = uploaded.name
                request.session["hack_ups_import_include_all"] = include_all_agents
            except Exception as exc:  # noqa: BLE001
                staged_path.unlink(missing_ok=True)
                messages.error(request, f"Could not parse workbook: {exc}")

    return render(
        request,
        "hack_ups/import_workbook.html",
        {
            "preview": preview,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
            "include_all_agents": include_all_agents,
            "purge_counts": get_hack_ups_purge_counts(),
        },
    )


@require_POST
def purge_hack_ups_data_view(request):
    """Superuser-only pre-transition purge of HackUpVehicle rows (preserves VehicleModel & Settings)."""
    if not request.user.is_authenticated:
        return redirect("login")
    if not (request.user.is_superuser and getattr(request.user, "is_staff_user", True)):
        return HttpResponseForbidden("Superuser access is required to purge Hack Ups data.")

    confirm = (request.POST.get("confirm_phrase") or "").strip().upper()
    if confirm != "PURGE":
        messages.error(request, "Purge cancelled: type PURGE exactly to confirm.")
        return redirect("hack_ups:import_workbook")

    deleted = purge_hack_ups_data(actor=request.user)
    messages.success(
        request,
        f"Purged Hack Ups data: {deleted['hack_up_vehicles']} vehicles removed. "
        "Vehicle Models and Hack Ups Settings were preserved.",
    )
    return redirect("hack_ups:import_workbook")
