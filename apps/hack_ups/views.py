import csv
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.permissions import require_module_access
from apps.hack_ups.forms import HackUpVehicleForm
from apps.hack_ups.models import MILESTONE_DEFINITIONS, MILESTONE_MAP, HackUpVehicle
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
    sanitize_csv_cell,
    serialize_vehicle_snapshot,
    sort_active_rows,
)

LEASED_PAGE_SIZE = 50


def _parse_filters(request) -> dict:
    raw_tab = request.GET.get("tab", "active").strip().lower()
    tab = "leased" if raw_tab == "leased" else "active"

    query = request.GET.get("q", "").strip()
    agent = request.GET.get("agent", "").strip().upper()
    if agent not in {c[0] for c in HackUpVehicle.Agent.choices}:
        agent = ""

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
        "agent": agent,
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
            agent=filters["agent"],
            hack_type=filters["hack_type"],
            vehicle_type=filters["vehicle_type"],
            stage=filters["stage"],
        )
        active_rows = sort_active_rows(filtered)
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
            agent=filters["agent"],
            hack_type=filters["hack_type"],
            vehicle_type=filters["vehicle_type"],
        )
        filtered_count = len(filtered)
        paginator = Paginator(filtered, LEASED_PAGE_SIZE)
        leased_page_obj = paginator.get_page(request.GET.get("page"))

    export_params = {"tab": tab}
    for key in ("q", "agent", "hack_type", "vehicle_type", "stage"):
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
        "agent_choices": HackUpVehicle.Agent.choices,
        "hack_type_choices": HackUpVehicle.HackType.choices,
        "vehicle_type_choices": HackUpVehicle.VehicleType.choices,
        "stage_choices": STAGE_FILTER_CHOICES,
        "can_write": can_write,
        "is_admin": is_admin,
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
            messages.success(
                request,
                f"Added Hack Up vehicle ({vehicle.medallion_no or 'Unassigned'} · {vehicle.vehicle_summary}).",
            )
            return redirect("hack_ups:dashboard")
    else:
        form = HackUpVehicleForm(initial={"agent": HackUpVehicle.Agent.QML})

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
def toggle_milestone(request, pk: int, milestone: str):
    if milestone not in MILESTONE_MAP:
        raise Http404("Unknown milestone")

    with transaction.atomic():
        vehicle = get_object_or_404(HackUpVehicle.objects.select_for_update(), pk=pk)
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

    if request.headers.get("HX-Request") == "true":
        active_vehicles = list(HackUpVehicle.objects.filter(leased=False))
        dup_reasons = compute_active_duplicate_reasons(active_vehicles)
        row = build_vehicle_row(
            vehicle,
            duplicate_reason=dup_reasons.get(vehicle.pk, ""),
        )
        just_leased = milestone == "leased" and vehicle.leased
        return render(
            request,
            "hack_ups/_vehicle_row.html",
            {
                "row": row,
                "can_write": True,
                "tab": request.POST.get("tab", "active"),
                "just_leased": just_leased,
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
                agent=filters["agent"],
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
            agent=filters["agent"],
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
        "Agent",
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
        "Reserved TLC License",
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
            sanitize_csv_cell(v.agent),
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
            sanitize_csv_cell(v.reserved_tlc_license),
            sanitize_csv_cell(v.notes),
        ]
        for m in r["milestones"]:
            csv_row.append("YES" if m["checked"] else "")
            csv_row.append(m["date_str"])
        writer.writerow(csv_row)

    return response
