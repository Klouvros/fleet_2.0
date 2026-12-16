import csv
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.core.permissions import require_module_access
from apps.core.sorting import apply_table_sort
from apps.driver_audit.services import (
    ISSUE_FILTER_CHOICES,
    LEASE_TYPE_FILTER_CHOICES,
    filter_audit_rows,
    get_driver_lease_audit,
    sanitize_csv_cell,
)

COVERED_PAGE_SIZE = 50


def _select_flagged_source(audit: dict, issue: str) -> list[dict]:
    if issue == "missing":
        return audit["missing_drivers"]
    if issue == "paused":
        return audit["paused_presets"]
    return audit["flagged_items"]


@require_module_access("driver_audit")
@require_GET
def driver_audit_dashboard(request):
    raw_tab = request.GET.get("tab", "flagged").strip().lower()
    # Keep ?tab=missing working cleanly as an alias for ?tab=flagged
    if raw_tab in ("flagged", "missing"):
        tab = "flagged"
    elif raw_tab == "covered":
        tab = "covered"
    else:
        tab = "flagged"

    issue = request.GET.get("issue", "all").strip().lower()
    if issue not in ISSUE_FILTER_CHOICES:
        issue = "all"

    query = request.GET.get("q", "").strip()
    lease_type = request.GET.get("lease_type", "").strip().upper()
    if lease_type not in LEASE_TYPE_FILTER_CHOICES:
        lease_type = ""

    audit = get_driver_lease_audit()

    flagged_source = _select_flagged_source(audit, issue)
    filtered_flagged = filter_audit_rows(
        flagged_source,
        query=query,
        lease_type=lease_type,
    )
    filtered_covered = filter_audit_rows(
        audit["covered_drivers"],
        query=query,
        lease_type=lease_type,
    )

    flagged_sorts = {
        "driver": "driver_name",
        "hack": "hack_license",
        "medallion": "medallion_no",
        "lease_type": "lease_type",
        "charge": "amount",
        "issue": "issue_reason",
    }
    covered_sorts = {
        "driver": "driver_name",
        "hack": "hack_license",
        "medallion": "medallion_no",
        "lease_type": "lease_type",
        "charge": "amount",
        "date_from": "date_from",
    }

    if tab == "covered":
        filtered_covered, sort_state = apply_table_sort(filtered_covered, request, covered_sorts)
    else:
        filtered_flagged, sort_state = apply_table_sort(filtered_flagged, request, flagged_sorts)

    covered_paginator = Paginator(filtered_covered, COVERED_PAGE_SIZE)
    covered_page_obj = covered_paginator.get_page(request.GET.get("page"))

    export_params = {}
    if issue in ("missing", "paused"):
        export_params["issue"] = issue
    if query:
        export_params["q"] = query
    if lease_type:
        export_params["lease_type"] = lease_type
    export_query_string = urlencode(export_params)

    context = {
        "tab": tab,
        "issue": issue,
        "query": query,
        "lease_type": lease_type,
        "lease_type_choices": LEASE_TYPE_FILTER_CHOICES,
        "audit": audit,
        "flagged_rows": filtered_flagged,
        "covered_page_obj": covered_page_obj,
        "filtered_flagged_count": len(filtered_flagged),
        "filtered_covered_count": len(filtered_covered),
        "sort_state": sort_state,
        "export_query_string": export_query_string,
    }
    return render(request, "driver_audit/dashboard.html", context)


@require_module_access("driver_audit")
@require_GET
def export_missing_leases_csv(request):
    """Export flagged missing leases and paused presets (all types) matching active filters."""
    issue = request.GET.get("issue", "all").strip().lower()
    if issue not in ISSUE_FILTER_CHOICES:
        issue = "all"

    query = request.GET.get("q", "").strip()
    lease_type = request.GET.get("lease_type", "").strip().upper()
    if lease_type not in LEASE_TYPE_FILTER_CHOICES:
        lease_type = ""

    audit = get_driver_lease_audit()
    rows = filter_audit_rows(
        _select_flagged_source(audit, issue),
        query=query,
        lease_type=lease_type,
    )

    today_str = timezone.localdate().isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="driver-lease-audit-flagged-{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Issue Category",
            "Issue Flag",
            "Driver Name",
            "Driver Status",
            "Hack License",
            "Medallion",
            "Lease Type",
            "Preset Type",
            "Preset Charge",
            "Hire Date",
            "Preset Note",
        ]
    )

    for row in rows:
        hire_str = row["date_hire"].strftime("%Y-%m-%d") if row["date_hire"] else ""
        writer.writerow(
            [
                sanitize_csv_cell(row["issue_category_label"]),
                sanitize_csv_cell(row["issue_reason"]),
                sanitize_csv_cell(row["driver_name"]),
                sanitize_csv_cell(row["driver_status_label"]),
                sanitize_csv_cell(row["hack_license"]),
                sanitize_csv_cell(row["medallion_no"]),
                sanitize_csv_cell(row["lease_type"]),
                sanitize_csv_cell(row.get("preset_type") or ""),
                sanitize_csv_cell(row["lease_charge_display"]),
                sanitize_csv_cell(hire_str),
                sanitize_csv_cell(row["preset_note"]),
            ]
        )

    return response
