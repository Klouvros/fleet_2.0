import csv
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.core.permissions import require_module_access
from apps.driver_audit.services import (
    ISSUE_FILTER_CHOICES,
    LEASE_TYPE_FILTER_CHOICES,
    filter_audit_rows,
    get_driver_lease_audit,
    sanitize_csv_cell,
)

COVERED_PAGE_SIZE = 50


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

    filtered_flagged = filter_audit_rows(
        audit["flagged_drivers"],
        query=query,
        lease_type=lease_type,
        issue=issue,
    )
    filtered_covered = filter_audit_rows(
        audit["covered_drivers"],
        query=query,
        lease_type=lease_type,
    )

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
        "export_query_string": export_query_string,
    }
    return render(request, "driver_audit/dashboard.html", context)


@require_module_access("driver_audit")
@require_GET
def export_missing_leases_csv(request):
    """Export flagged primary active drivers (missing or paused MEDALLION LEASE preset)."""
    issue = request.GET.get("issue", "all").strip().lower()
    if issue not in ISSUE_FILTER_CHOICES:
        issue = "all"

    query = request.GET.get("q", "").strip()
    lease_type = request.GET.get("lease_type", "").strip().upper()
    if lease_type not in LEASE_TYPE_FILTER_CHOICES:
        lease_type = ""

    audit = get_driver_lease_audit()
    rows = filter_audit_rows(
        audit["flagged_drivers"],
        query=query,
        lease_type=lease_type,
        issue=issue,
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
            "Hack License",
            "Medallion",
            "Lease Type",
            "Lease Charge",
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
                sanitize_csv_cell(row["hack_license"]),
                sanitize_csv_cell(row["medallion_no"]),
                sanitize_csv_cell(row["lease_type"]),
                sanitize_csv_cell(row["lease_charge_display"]),
                sanitize_csv_cell(hire_str),
                sanitize_csv_cell(row["preset_note"]),
            ]
        )

    return response
