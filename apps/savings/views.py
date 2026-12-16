import csv
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.core.permissions import require_module_access
from apps.core.sorting import apply_table_sort
from apps.savings.services import (
    BALANCE_FILTER_CHOICES,
    filter_balance_rows,
    filter_preset_rows,
    get_driver_savings_summary,
    get_hack_savings_ledger,
    normalize_hack_license,
    parse_optional_date,
    sanitize_csv_cell,
)

SUMMARY_PAGE_SIZE = 50


def _resolve_dashboard_tab(raw_tab: str, negative_count: int) -> str:
    cleaned = (raw_tab or "").strip().lower()
    if cleaned in ("negative", "summary", "presets"):
        return cleaned
    return "negative" if negative_count > 0 else "summary"


@require_module_access("savings")
@require_GET
def savings_dashboard(request):
    summary = get_driver_savings_summary()
    tab = _resolve_dashboard_tab(request.GET.get("tab", ""), summary["negative_count"])
    query = request.GET.get("q", "").strip()

    balance_filter = request.GET.get("filter", "nonzero").strip().lower()
    if balance_filter not in BALANCE_FILTER_CHOICES:
        balance_filter = "nonzero"

    filtered_negative = filter_balance_rows(
        summary["negative_drivers"],
        query=query,
        balance_filter="all",
    )
    filtered_summary = filter_balance_rows(
        summary["all_balances"],
        query=query,
        balance_filter=balance_filter,
    )
    filtered_presets = filter_preset_rows(
        summary["active_presets"],
        query=query,
    )

    balance_sorts = {
        "driver": "driver_name",
        "hack": "hack_license",
        "medallion": "medallion_no",
        "status": "status_label",
        "balance": "balance",
        "preset": "active_preset_amount",
        "tx_count": "tx_count",
        "last_tx": "last_tx_date",
    }
    preset_sorts = {
        "driver": "driver_name",
        "hack": "hack_license",
        "medallion": "medallion_no",
        "status": "status_label",
        "amount": "weekly_amount",
    }

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    if tab == "negative":
        filtered_negative, sort_state = apply_table_sort(filtered_negative, request, balance_sorts)
    elif tab == "presets":
        filtered_presets, sort_state = apply_table_sort(filtered_presets, request, preset_sorts)
    else:
        filtered_summary, sort_state = apply_table_sort(filtered_summary, request, balance_sorts)

    summary_paginator = Paginator(filtered_summary, SUMMARY_PAGE_SIZE)
    summary_page_obj = summary_paginator.get_page(request.GET.get("page"))

    export_params = {"tab": tab}
    if query:
        export_params["q"] = query
    if tab == "summary" and balance_filter:
        export_params["filter"] = balance_filter
    export_query_string = urlencode(export_params)

    context = {
        "summary": summary,
        "tab": tab,
        "query": query,
        "balance_filter": balance_filter,
        "negative_rows": filtered_negative,
        "summary_page_obj": summary_page_obj,
        "filtered_summary_count": len(filtered_summary),
        "preset_rows": filtered_presets,
        "sort_state": sort_state,
        "export_query_string": export_query_string,
    }
    return render(request, "savings/dashboard.html", context)


@require_module_access("savings")
@require_GET
def export_savings_csv(request):
    """Export Driver Savings rows for the active tab and search/filter parameters."""
    summary = get_driver_savings_summary()
    tab = _resolve_dashboard_tab(request.GET.get("tab", ""), summary["negative_count"])
    query = request.GET.get("q", "").strip()

    balance_filter = request.GET.get("filter", "nonzero").strip().lower()
    if balance_filter not in BALANCE_FILTER_CHOICES:
        balance_filter = "nonzero"

    today_str = timezone.localdate().isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="driver-savings-{tab}-{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)

    if tab == "presets":
        rows = filter_preset_rows(summary["active_presets"], query=query)
        writer.writerow(
            [
                "Driver Name",
                "Hack License",
                "Medallion",
                "Driver Status",
                "Weekly Amount",
                "Frequency",
                "Preset Note",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    sanitize_csv_cell(row["driver_name"]),
                    sanitize_csv_cell(row["hack_license"]),
                    sanitize_csv_cell(row["medallion_no"]),
                    sanitize_csv_cell(row["status_label"]),
                    f"{row['weekly_amount']:.2f}",
                    sanitize_csv_cell(row["per_type"]),
                    sanitize_csv_cell(row["note"]),
                ]
            )
    else:
        if tab == "negative":
            rows = filter_balance_rows(
                summary["negative_drivers"],
                query=query,
                balance_filter="all",
            )
        else:
            rows = filter_balance_rows(
                summary["all_balances"],
                query=query,
                balance_filter=balance_filter,
            )

        writer.writerow(
            [
                "Driver Name",
                "Hack License",
                "Medallion",
                "Driver Status",
                "Current Balance",
                "Active Weekly Preset",
                "Transactions",
                "Last Transaction",
            ]
        )
        for row in rows:
            last_tx_str = (
                row["last_tx_date"].strftime("%Y-%m-%d") if row["last_tx_date"] else ""
            )
            preset_val = (
                f"{row['active_preset_amount']:.2f}"
                if row["active_preset_amount"] is not None
                else ""
            )
            writer.writerow(
                [
                    sanitize_csv_cell(row["driver_name"]),
                    sanitize_csv_cell(row["hack_license"]),
                    sanitize_csv_cell(row["medallion_no"]),
                    sanitize_csv_cell(row["status_label"]),
                    f"{row['balance']:.2f}",
                    preset_val,
                    str(row["tx_count"]),
                    sanitize_csv_cell(last_tx_str),
                ]
            )

    return response


@require_module_access("savings")
@require_GET
def ledger_lookup(request):
    """Quick Hack License jump-search redirecting cleanly to the ledger page."""
    hack = normalize_hack_license(request.GET.get("hack", ""))
    if not hack:
        messages.error(request, "Enter a Hack License number to open a driver savings ledger.")
        return redirect("savings:dashboard")
    return redirect("savings:ledger", hack_license=hack)


@require_module_access("savings")
@require_GET
def savings_ledger(request, hack_license: str):
    raw_from = request.GET.get("date_from", "").strip()
    raw_to = request.GET.get("date_to", "").strip()
    date_from = parse_optional_date(raw_from)
    date_to = parse_optional_date(raw_to)

    ledger = get_hack_savings_ledger(
        hack_license,
        date_from=date_from,
        date_to=date_to,
    )

    filter_params = {}
    if date_from:
        filter_params["date_from"] = date_from.isoformat()
    if date_to:
        filter_params["date_to"] = date_to.isoformat()
    filter_query_string = urlencode(filter_params)

    context = {
        "ledger": ledger,
        "date_from_str": date_from.isoformat() if date_from else "",
        "date_to_str": date_to.isoformat() if date_to else "",
        "filter_query_string": filter_query_string,
    }
    return render(request, "savings/ledger.html", context)


@require_module_access("savings")
@require_GET
def export_ledger_csv(request, hack_license: str):
    date_from = parse_optional_date(request.GET.get("date_from", ""))
    date_to = parse_optional_date(request.GET.get("date_to", ""))

    ledger = get_hack_savings_ledger(
        hack_license,
        date_from=date_from,
        date_to=date_to,
    )

    safe_hack = "".join(c for c in ledger["hack_license"] if c.isalnum() or c in ("-", "_")) or "driver"
    today_str = timezone.localdate().isoformat()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="driver-savings-ledger-{safe_hack}-{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Date",
            "Hack License",
            "Driver Name",
            "Receipt ID",
            "Type",
            "Amount",
            "Running Balance",
        ]
    )
    for tx in ledger["transactions"]:
        tx_date_str = (
            tx["transaction_date"].strftime("%Y-%m-%d") if tx["transaction_date"] else ""
        )
        writer.writerow(
            [
                sanitize_csv_cell(tx_date_str),
                sanitize_csv_cell(ledger["hack_license"]),
                sanitize_csv_cell(ledger["driver_name"]),
                sanitize_csv_cell(tx["receipt_id"]),
                sanitize_csv_cell(tx["tx_type"]),
                f"{tx['amount']:.2f}",
                f"{tx['running_balance']:.2f}",
            ]
        )

    return response


@require_module_access("savings")
@require_GET
def print_savings_statement(request, hack_license: str):
    date_from = parse_optional_date(request.GET.get("date_from", ""))
    date_to = parse_optional_date(request.GET.get("date_to", ""))

    ledger = get_hack_savings_ledger(
        hack_license,
        date_from=date_from,
        date_to=date_to,
    )

    filter_params = {}
    if date_from:
        filter_params["date_from"] = date_from.isoformat()
    if date_to:
        filter_params["date_to"] = date_to.isoformat()
    filter_query_string = urlencode(filter_params)

    return render(
        request,
        "savings/print_statement.html",
        {
            "ledger": ledger,
            "statement_date": timezone.localdate(),
            "generated_at": timezone.now(),
            "filter_query_string": filter_query_string,
        },
    )
