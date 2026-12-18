"""Views for the Fleet Inspections & Mile Runs Operations module."""

from __future__ import annotations

import csv
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

from apps.core.modules import has_module_access, is_admin_user
from apps.core.permissions import require_module_access
from apps.core.sorting import apply_table_sort
from apps.inspections.services import get_fleet_inspection_compliance

HANDOFF_DUE_FILTER_MAP = {
    ("all", "overdue"): "OVERDUE",
    ("tlc", "overdue"): "TLC_OVERDUE",
    ("mile_run", "overdue"): "MILE_OVERDUE",
    ("state", "overdue"): "STATE_OVERDUE",
    ("all", "7d"): "ANY_7D",
    ("all", "14d"): "ANY_14D",
    ("all", "30d"): "ANY_30D",
    ("tlc", "7d"): "TLC_7D",
    ("tlc", "14d"): "TLC_14D",
    ("tlc", "30d"): "TLC_30D",
    ("mile_run", "7d"): "MILE_7D",
    ("mile_run", "14d"): "MILE_14D",
    ("mile_run", "30d"): "MILE_30D",
    ("state", "7d"): "STATE_7D",
    ("state", "14d"): "STATE_14D",
    ("state", "30d"): "STATE_30D",
}

LEGACY_DUE_TYPE_MAP = {
    "ALL": "all",
    "TLC_INSPECTION": "tlc",
    "MILE_RUN": "mile_run",
    "STATE_INSPECTION": "state",
}

LEGACY_WINDOW_MAP = {
    "7": "7d",
    "14": "14d",
    "30": "30d",
    "overdue": "overdue",
}

WINDOW_DAYS_MAP = {
    "7d": 7,
    "14d": 14,
    "30d": 30,
}


def _sanitize_csv_cell(val) -> str:
    if val is None:
        return ""
    text = str(val)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def _filter_inspection_rows(request) -> tuple[dict, dict]:
    """Filter and sort active medallion compliance rows for /ops/inspections/ and CSV export."""
    raw_type = (request.GET.get("type") or "").strip().lower()
    if not raw_type:
        legacy_due = (request.GET.get("due_type") or "").strip().upper()
        raw_type = LEGACY_DUE_TYPE_MAP.get(legacy_due, "all")
    req_type = raw_type if raw_type in ("all", "tlc", "mile_run", "state") else "all"

    q = (request.GET.get("q") or "").strip()
    q_lower = q.lower()

    raw_status = (request.GET.get("status") or "").strip().lower()
    if not raw_status:
        legacy_win = (request.GET.get("window") or "").strip().lower()
        raw_status = LEGACY_WINDOW_MAP.get(legacy_win, "")
    if not raw_status:
        raw_status = "all" if q else "overdue"
    req_status = (
        raw_status
        if raw_status in ("overdue", "due_soon", "7d", "14d", "30d", "missing", "all")
        else "overdue"
    )

    comp = get_fleet_inspection_compliance()
    rows = comp["rows"]
    target_status = {
        "overdue": "OVERDUE",
        "due_soon": "DUE_SOON",
        "missing": "MISSING",
    }.get(req_status, "")

    win_days = WINDOW_DAYS_MAP.get(req_status)
    filtered: list[dict] = []
    for row in rows:
        win_delta = None
        if req_status == "overdue":
            if req_type == "all":
                if not row["any_overdue"]:
                    continue
            elif row[f"{req_type}_status"] != "OVERDUE":
                continue
        elif req_status == "due_soon":
            if req_type == "all":
                if not row["any_due_soon"]:
                    continue
            elif row[f"{req_type}_status"] != "DUE_SOON":
                continue
        elif win_days is not None:
            if req_type == "all":
                matching_deltas = [
                    row[k]["delta"]
                    for k in ("tlc", "mile_run", "state")
                    if row[k]["delta"] is not None and 0 <= row[k]["delta"] <= win_days
                ]
                if not matching_deltas:
                    continue
                win_delta = min(matching_deltas)
            else:
                d = row[req_type]["delta"]
                if d is None or not (0 <= d <= win_days):
                    continue
                win_delta = d
        elif req_status == "missing":
            if req_type == "all":
                if not row["any_missing"]:
                    continue
            elif row[f"{req_type}_status"] != "MISSING":
                continue

        if q_lower:
            driver_tokens: list[str] = []
            for drv in row.get("drivers", []):
                driver_tokens.extend(
                    (
                        drv.get("driver_name", ""),
                        drv.get("hack_license", ""),
                        drv.get("phone", ""),
                    )
                )
            haystack = " ".join(
                (
                    row["medallion_no"],
                    row["driver_name"],
                    row["hack_license"],
                    row["driver_phone"],
                    row["plate"],
                    row["vin"],
                    row["vehicle_desc"],
                    *driver_tokens,
                )
            ).lower()
            if q_lower not in haystack:
                continue

        if win_days is not None:
            type_delta = win_delta
        elif req_type != "all":
            type_delta = row[req_type]["delta"]
        else:
            type_delta = row["worst_delta"]

        item = dict(row)
        item["active_delta"] = type_delta
        filtered.append(item)

    if not request.GET.get("sort"):
        filtered.sort(
            key=lambda r: (
                0 if r["active_delta"] is not None else 1,
                r["active_delta"] if r["active_delta"] is not None else 99999,
                r["medallion_no"],
            )
        )

    filtered, sort_state = apply_table_sort(
        filtered,
        request,
        {
            "medallion": "medallion_no",
            "driver": "driver_name",
            "tlc_date": "tlc_date",
            "mile_run_date": "mile_run_date",
            "state_date": "state_date",
            "days_delta": "active_delta",
        },
    )

    filters = {
        "type": req_type,
        "status": req_status,
        "q": q,
        "target_status": target_status,
    }
    return comp, {
        "filters": filters,
        "rows": filtered,
        "sort_state": sort_state,
    }


def _build_comms_handoff_urls(
    filters: dict,
    filtered_meds_csv: str,
    total_filtered: int,
) -> tuple[str, str]:
    """
    Build 1-click SMS & Email composer URLs.
    Prefer structured `due_filter=` when no search query is active so scheduled sends
    retain live send-time fleet refresh and avoid long URLs.
    """
    if total_filtered <= 0:
        return "", ""

    sms_base = reverse("sms:dashboard")
    due_filter = (
        HANDOFF_DUE_FILTER_MAP.get((filters["type"], filters["status"]), "")
        if not filters["q"]
        else ""
    )
    if due_filter:
        return (
            f"{sms_base}?{urlencode({'tab': 'batch', 'due_filter': due_filter})}",
            f"{sms_base}?{urlencode({'tab': 'email', 'due_filter': due_filter})}",
        )
    if filtered_meds_csv:
        return (
            f"{sms_base}?{urlencode({'tab': 'batch', 'medallions': filtered_meds_csv})}",
            f"{sms_base}?{urlencode({'tab': 'email', 'medallions': filtered_meds_csv})}",
        )
    return "", ""


@require_module_access("inspections")
@require_GET
def inspections_dashboard(request):
    """Sortable, paginated Fleet Inspections & Mile Runs drill-down (/ops/inspections/)."""
    comp, parsed = _filter_inspection_rows(request)
    rows = parsed["rows"]
    filters = parsed["filters"]
    sort_state = parsed["sort_state"]

    paginator = Paginator(rows, 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    filtered_meds = list(dict.fromkeys(r["medallion_no"] for r in rows if r["medallion_no"]))
    filtered_meds_csv = ",".join(filtered_meds)
    can_access_sms = has_module_access(request.user, "sms")
    is_admin = is_admin_user(request.user)
    sms_handoff_url, email_handoff_url = _build_comms_handoff_urls(
        filters, filtered_meds_csv, len(rows)
    )

    filter_params = {
        "type": filters["type"],
        "status": filters["status"],
    }
    if filters["q"]:
        filter_params["q"] = filters["q"]

    return render(
        request,
        "inspections/dashboard.html",
        {
            "as_of": comp["as_of"],
            "warn_days": comp["warn_days"],
            "summary": comp["summary"],
            "filters": filters,
            "page_obj": page_obj,
            "total_filtered": len(rows),
            "sort_state": sort_state,
            "filter_qs": urlencode(filter_params),
            "export_url": f"{reverse('inspections:export_csv')}?{urlencode(filter_params)}",
            "filtered_medallions_csv": filtered_meds_csv,
            "sms_handoff_url": sms_handoff_url,
            "email_handoff_url": email_handoff_url,
            "can_access_sms": can_access_sms,
            "is_admin": is_admin,
        },
    )


@require_module_access("inspections")
@require_GET
def inspections_export_csv(request):
    """Export filtered Fleet Inspections & Mile Runs rows cleanly to CSV."""
    comp, parsed = _filter_inspection_rows(request)
    today_str = comp["as_of"].isoformat()

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="fleet_inspections_{today_str}.csv"'
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Plate",
            "VIN",
            "Vehicle",
            "Driver",
            "Hack License",
            "Driver Phone",
            "Secondary Driver(s)",
            "TLC Inspection Date",
            "TLC Time (ET)",
            "TLC Status",
            "Mile Run Date",
            "Mile Run Status",
            "State Inspection Date",
            "State Status",
            "Worst Days Delta",
        ]
    )
    for row in parsed["rows"]:
        secondary_str = "; ".join(
            f"{d['driver_name']} ({d['hack_license'] or d['role_label']})"
            for d in row.get("secondary_drivers", [])
            if d.get("driver_name") or d.get("hack_license")
        )
        writer.writerow(
            [
                _sanitize_csv_cell(row["medallion_no"]),
                _sanitize_csv_cell(row["plate"]),
                _sanitize_csv_cell(row["vin"]),
                _sanitize_csv_cell(row["vehicle_desc"]),
                _sanitize_csv_cell(row["driver_name"]),
                _sanitize_csv_cell(row["hack_license"]),
                _sanitize_csv_cell(row["driver_phone"]),
                _sanitize_csv_cell(secondary_str),
                _sanitize_csv_cell(row["tlc_date"].isoformat() if row["tlc_date"] else ""),
                _sanitize_csv_cell(row.get("tlc_time_display", "")),
                _sanitize_csv_cell(row["tlc"]["status_label"]),
                _sanitize_csv_cell(row["mile_run_date"].isoformat() if row["mile_run_date"] else ""),
                _sanitize_csv_cell(row["mile_run"]["status_label"]),
                _sanitize_csv_cell(row["state_date"].isoformat() if row["state_date"] else ""),
                _sanitize_csv_cell(row["state"]["status_label"]),
                _sanitize_csv_cell(row["active_delta"] if row["active_delta"] is not None else ""),
            ]
        )
    return response
