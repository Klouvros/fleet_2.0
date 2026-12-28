"""Views for Parts Pricing, Vehicle Fitment & Vendor Audit (`/ops/parts-audit/`)."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_parts_audit_cache
from apps.core.models import AuditLog
from apps.core.pagination import paginate_items
from apps.core.permissions import admin_required, require_module_access, require_superuser
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_csv_datetime, format_est_datetime
from apps.parts_audit.email_services import run_scheduled_parts_audit_digest
from apps.parts_audit.forms import (
    CatalogItemCreateForm,
    PartsAuditSettingsForm,
    PartsWorkbookUploadForm,
    VendorQuoteUpdateForm,
)
from apps.parts_audit.importers import preload_parts_price_workbook
from apps.parts_audit.models import (
    KNOWN_VENDOR_NAMES,
    PartsAuditException,
    PartsAuditSettings,
    PartsAutoGuideItem,
    PartsCatalogItem,
    PartsSkuBaseline,
    PartsSkuMapping,
    PartsSkuSuggestion,
    PartsVendorQuote,
)
from apps.parts_audit.services import (
    PLATFORM_LABELS,
    get_parts_audit_subnav_and_vendors,
    get_parts_audit_subnav_counts,
    get_parts_audit_tab1_bundle,
    parse_unified_buying_guide_query,
    query_auto_order_guide,
    query_grouped_exceptions,
    reconcile_parts_audit_exceptions,
    resolve_effective_platform,
)
from apps.pos_mirror.models import PosMedallion, PosPartsOrderLine

PER_PAGE = 50
ZERO = Decimal("0.00")

EXCEPTIONS_SORT_MAP = {
    "date": "effective_date",
    "rule": "rule_code",
    "severity": "severity",
    "vendor": "vendor_name",
    "platform": "platform_code",
    "medallion": "medallion_no",
    "variance": "estimated_variance_usd",
    "total": "total",
    "status": "status",
}

ORDERS_SORT_MAP = {
    "date": "effective_date",
    "order_id": "order_id",
    "vendor": "vendor_name",
    "invoice": "vendor_inv",
    "platform": "platform_code",
    "desc": "inventory_desc",
    "qty": "quantity",
    "unit_price": "effective_unit_price",
    "total": "total",
}


def _safe_csv_cell(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def _build_page_prefix(request, *, exclude_keys: tuple[str, ...] = ("page", "show_all")) -> str:
    params: list[tuple[str, str]] = []
    for k, vals in request.GET.lists():
        if k in exclude_keys:
            continue
        for v in vals:
            params.append((k, v))
    qs = urlencode(params)
    return f"?{qs}&" if qs else "?"


def _paginate_queryset(qs, request, *, per_page: int = PER_PAGE) -> dict:
    """SQL-level pagination (1 COUNT + 1 LIMIT/OFFSET slice) compatible with _pagination_bar.html."""
    paginator = Paginator(qs, per_page)
    page_obj = paginator.get_page(request.GET.get("page") or 1)
    total_count = paginator.count
    return {
        "page_obj": page_obj,
        "items": list(page_obj.object_list),
        "total_count": total_count,
        "start_index": page_obj.start_index() if total_count > 0 else 0,
        "end_index": page_obj.end_index() if total_count > 0 else 0,
        "per_page": per_page,
        "show_all": False,
        "allow_show_all": False,
        "has_other_pages": page_obj.has_other_pages(),
        "page_prefix": _build_page_prefix(request),
    }


def _build_simple_pagination(items: list, *, total_count: int, cur_page: int, total_pages: int, request) -> dict:
    start_idx = ((cur_page - 1) * PER_PAGE + 1) if total_count > 0 else 0
    end_idx = min(cur_page * PER_PAGE, total_count)

    class _SimplePage:
        number = cur_page
        has_previous = lambda self: cur_page > 1
        has_next = lambda self: cur_page < total_pages
        previous_page_number = lambda self: max(1, cur_page - 1)
        next_page_number = lambda self: min(total_pages, cur_page + 1)

        class paginator:
            num_pages = total_pages

    return {
        "page_obj": _SimplePage(),
        "items": items,
        "total_count": total_count,
        "start_index": start_idx,
        "end_index": end_idx,
        "per_page": PER_PAGE,
        "show_all": False,
        "allow_show_all": False,
        "has_other_pages": total_pages > 1,
        "page_prefix": _build_page_prefix(request, exclude_keys=("page", "show_all", "dispute_group")),
    }


def _build_dispute_modal_payload(dispute_group_param: str) -> dict | None:
    """Build Vendor Credit Dispute Summary Modal context for `?dispute_group=vid:rule:inv_id`."""
    raw = (dispute_group_param or "").strip()
    if not raw or raw.count(":") != 2:
        return None
    p_vid, p_rule, p_inv = raw.split(":", 2)
    if not (p_vid.isdigit() and p_inv.isdigit()):
        return None
    lines = list(
        PartsAuditException.objects.filter(
            vendor_id=int(p_vid),
            rule_code=p_rule,
            inventory_id=int(p_inv),
            status=PartsAuditException.Status.CREDIT_REQUESTED,
        ).order_by("-effective_date", "-id")[:100]
    )
    if not lines:
        return None

    first = lines[0]
    total_credit = sum(
        (ln.estimated_variance_usd if ln.estimated_variance_usd is not None else ln.total)
        for ln in lines
    ).quantize(Decimal("0.01"))
    copy_lines = [
        f"Subject: Credit Memo Request — {first.vendor_name} — {first.inventory_desc} (${total_credit:,.2f})",
        "",
        f"Hi {first.vendor_name} Billing Team,",
        "",
        f"Please issue a credit memo totaling ${total_credit:,.2f} for the following order(s) on {first.inventory_desc} (SKU #{first.inventory_id}):",
        "",
    ]
    for ln in lines:
        dt_str = ln.effective_date.isoformat() if ln.effective_date else "N/A"
        med_str = ln.medallion_no or ln.platform_code
        inv_str = ln.vendor_inv or f"Order #{ln.order_id}"
        act_str = f"${ln.actual_unit_price:.2f}" if ln.actual_unit_price is not None else f"${ln.total:.2f}"
        exp_str = f"${ln.expected_price:.2f}" if ln.expected_price is not None else "N/A"
        var_val = ln.estimated_variance_usd if ln.estimated_variance_usd is not None else ln.total
        copy_lines.append(
            f"- {dt_str} | Inv: {inv_str} | Medallion: {med_str} | Qty: {ln.quantity.normalize()} | "
            f"Paid: {act_str} vs Expected: {exp_str} | Credit Requested: ${var_val:.2f}"
        )
    copy_lines.extend(["", f"Total Credit Requested: ${total_credit:,.2f}", "Thank you,", "Queens Medallion Leasing Parts Desk"])
    return {
        "vendor_name": first.vendor_name,
        "inventory_desc": first.inventory_desc,
        "inventory_id": first.inventory_id,
        "rule_label": first.get_rule_code_display(),
        "line_count": len(lines),
        "total_credit_usd": total_credit,
        "lines": lines,
        "copy_text": "\n".join(copy_lines),
    }


# ============================================================================
# Tab 1: Grouped Issue Action Center & Raw Lines (/ops/parts-audit/)
# ============================================================================


@require_GET
@require_module_access("parts_audit")
def exceptions_view(request):
    view_mode = (request.GET.get("view") or "grouped").strip().lower()
    if view_mode not in ("grouped", "raw"):
        view_mode = "grouped"

    cost_bearer = (request.GET.get("cost_bearer") or "shop").strip().lower()
    if cost_bearer not in ("shop", "all", "driver"):
        cost_bearer = "shop"

    status_filter = (request.GET.get("status") or "OPEN").strip().upper()
    valid_statuses = set(dict(PartsAuditException.Status.choices).keys()) | {"ALL"}
    if status_filter not in valid_statuses:
        status_filter = "OPEN"

    rule_filter = (request.GET.get("rule") or "").strip().upper()
    if rule_filter not in dict(PartsAuditException.RuleCode.choices):
        rule_filter = ""

    q = (request.GET.get("q") or "").strip()
    raw_page = (request.GET.get("page") or "1").strip()
    page_num = int(raw_page) if raw_page.isdigit() and int(raw_page) >= 1 else 1

    # 1 business SQL query (cached): subnav counts + KPI strip
    bundle = get_parts_audit_tab1_bundle(cost_bearer=cost_bearer)

    dispute_modal = None
    dispute_param = (request.GET.get("dispute_group") or "").strip()
    if dispute_param:
        dispute_modal = _build_dispute_modal_payload(dispute_param)

    ctx = {
        "pa_nav_active": "exceptions",
        "pa_subnav": bundle["subnav"],
        "kpis": bundle["kpis"],
        "view_mode": view_mode,
        "cost_bearer": cost_bearer,
        "status_filter": status_filter,
        "rule_filter": rule_filter,
        "q": q,
        "rule_choices": PartsAuditException.RuleCode.choices,
        "status_choices": PartsAuditException.Status.choices,
        "dispute_modal": dispute_modal,
        "can_edit": bool(getattr(request, "can_edit_module", False)),
    }

    if view_mode == "grouped":
        # 2 business SQL queries: paginated group summary + child lines for displayed cards
        grouped = query_grouped_exceptions(
            cost_bearer=cost_bearer,
            status_filter=status_filter,
            rule_filter=rule_filter,
            q=q,
            page=page_num,
            per_page=PER_PAGE,
        )
        pagination = _build_simple_pagination(
            grouped["groups"],
            total_count=grouped["total_count"],
            cur_page=min(page_num, grouped["total_pages"]),
            total_pages=grouped["total_pages"],
            request=request,
        )
        ctx["groups"] = grouped["groups"]
        ctx["pagination"] = pagination
        ctx["sort_state"] = {"sort": "", "dir": "desc", "sort_param": "sort", "dir_param": "dir"}
    else:
        qs = PartsAuditException.objects.all()
        if cost_bearer == "shop":
            qs = qs.filter(is_driver_charged=False)
        elif cost_bearer == "driver":
            qs = qs.filter(is_driver_charged=True)

        if status_filter != "ALL":
            qs = qs.filter(status=status_filter)

        if rule_filter:
            qs = qs.filter(rule_code=rule_filter)

        if q:
            q_filter = (
                Q(medallion_no__icontains=q)
                | Q(vin__icontains=q)
                | Q(vendor_name__icontains=q)
                | Q(vendor_inv__icontains=q)
                | Q(inventory_desc__icontains=q)
                | Q(details_text__icontains=q)
            )
            if q.isdigit():
                q_filter |= Q(order_id=int(q)) | Q(order_detail_id=int(q)) | Q(inventory_id=int(q))
            qs = qs.filter(q_filter)

        qs, sort_state = apply_table_sort(
            qs,
            request,
            EXCEPTIONS_SORT_MAP,
            default_sort="date",
            default_dir="desc",
        )
        pagination = _paginate_queryset(qs, request, per_page=PER_PAGE)
        ctx["exceptions"] = pagination["items"]
        ctx["pagination"] = pagination
        ctx["sort_state"] = sort_state

    return render(request, "parts_audit/exceptions.html", ctx)


@require_POST
@require_module_access("parts_audit", require_edit=True)
def group_triage_view(request):
    """
    1-click atomic batch triage for a Grouped Action Card `(vendor_id, rule_code, inventory_id)`:
      - `request_credit`: marks open lines CREDIT_REQUESTED + opens Vendor Credit Dispute Summary modal.
      - `accept_new_price`: sets PartsSkuBaseline.approved_unit_price (+ archives/updates quote if mapped)
                            and marks open lines APPROVED_VARIANCE so they stop re-alerting.
      - `resolve_all` / `ignore_all`: batch closes with optional note.
      - `block_generic_sku`: marks PartsSkuMapping.is_generic_blocked=True and resolves group.
    """
    action = (request.POST.get("action") or "").strip().lower()
    raw_vid = (request.POST.get("vendor_id") or "").strip()
    rule_code = (request.POST.get("rule_code") or "").strip().upper()
    raw_inv_id = (request.POST.get("inventory_id") or "").strip()
    cost_bearer = (request.POST.get("cost_bearer") or "shop").strip().lower()
    note = (request.POST.get("resolution_note") or "").strip()[:500]
    next_url = request.POST.get("next") or reverse("parts_audit:dashboard")

    if not (raw_vid.isdigit() and raw_inv_id.isdigit() and rule_code in dict(PartsAuditException.RuleCode.choices)):
        messages.error(request, "Invalid exception group parameters.")
        return redirect(next_url)

    vid = int(raw_vid)
    inv_id = int(raw_inv_id)
    now = timezone.now()
    today = eastern_today()

    with transaction.atomic():
        qs = PartsAuditException.objects.select_for_update().filter(
            vendor_id=vid,
            rule_code=rule_code,
            inventory_id=inv_id,
            status=PartsAuditException.Status.OPEN,
        )
        if cost_bearer == "shop":
            qs = qs.filter(is_driver_charged=False)
        elif cost_bearer == "driver":
            qs = qs.filter(is_driver_charged=True)

        open_lines = list(qs)
        if not open_lines and action != "block_generic_sku":
            messages.info(request, "No open exceptions remain in that group.")
            return redirect(next_url)

        sample_desc = open_lines[0].inventory_desc if open_lines else ""
        sample_vendor = open_lines[0].vendor_name if open_lines else KNOWN_VENDOR_NAMES.get(vid, f"Vendor #{vid}")
        sample_platform = open_lines[0].platform_code if open_lines else "OTHER"

        if action == "request_credit":
            final_note = note or "Credit requested from vendor via Parts Audit Action Center"
            qs.update(
                status=PartsAuditException.Status.CREDIT_REQUESTED,
                resolved_by=request.user,
                resolved_at=now,
                resolution_note=final_note,
                updated_at=now,
            )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=f"{vid}:{rule_code}:{inv_id}",
                action="GROUP_REQUEST_CREDIT",
                diff_json={
                    "vendor_id": vid,
                    "rule_code": rule_code,
                    "inventory_id": inv_id,
                    "count": len(open_lines),
                    "note": final_note,
                },
            )
            invalidate_parts_audit_cache()
            messages.success(
                request,
                f"Marked {len(open_lines)} line(s) for {sample_vendor} as Credit Requested — dispute summary ready below.",
            )
            sep = "&" if "?" in next_url else "?"
            return redirect(f"{next_url}{sep}dispute_group={vid}:{rule_code}:{inv_id}")

        elif action == "accept_new_price":
            # Guardrail #3: set approved_unit_price to max actual_unit_price of open lines in group
            unit_prices = [
                ln.actual_unit_price
                for ln in open_lines
                if ln.actual_unit_price is not None and ln.actual_unit_price > ZERO
            ]
            if not unit_prices:
                for ln in open_lines:
                    if ln.quantity > ZERO and ln.total > ZERO:
                        unit_prices.append((ln.total / ln.quantity).quantize(Decimal("0.01")))
            if not unit_prices:
                messages.error(request, "Could not determine unit price for Accept New Price.")
                return redirect(next_url)

            accepted_price = max(unit_prices).quantize(Decimal("0.01"))
            # Guardrail #2: apply approved_price_cap across ALL PartsAutoGuideItem rows for (vendor_id, inventory_id)
            updated_guide_rows = PartsAutoGuideItem.objects.filter(
                vendor_id=vid,
                inventory_id=inv_id,
            ).update(
                approved_price_cap=accepted_price,
                approved_as_of=today,
                approved_by=request.user,
            )
            if updated_guide_rows == 0:
                eff_plat = resolve_effective_platform(sample_platform, sample_desc)
                PartsAutoGuideItem.objects.create(
                    effective_platform=eff_plat,
                    vendor_id=vid,
                    vendor_name=sample_vendor[:120],
                    inventory_id=inv_id,
                    inventory_desc=sample_desc[:255],
                    baseline_median_price=accepted_price,
                    last_paid_price=accepted_price,
                    buy_count_365d=len(open_lines),
                    is_stable=True,
                    approved_price_cap=accepted_price,
                    approved_as_of=today,
                    approved_by=request.user,
                )

            # If mapped to a catalog item, archive & update the vendor's active quote too
            mapping = PartsSkuMapping.objects.select_related("catalog_item").filter(
                inventory_id=inv_id, catalog_item__isnull=False, is_generic_blocked=False
            ).first()
            quote_updated = False
            if mapping and mapping.catalog_item:
                grade = (
                    mapping.expected_grade
                    if mapping.expected_grade in (PartsVendorQuote.PartGrade.OE, PartsVendorQuote.PartGrade.AF)
                    else (
                        PartsVendorQuote.PartGrade.OE
                        if mapping.catalog_item.spec_rule in ("OE_REQUIRED", "CARB_REQUIRED")
                        else PartsVendorQuote.PartGrade.AF
                    )
                )
                PartsVendorQuote.record_quote(
                    catalog_item=mapping.catalog_item,
                    vendor_id=vid,
                    vendor_name=sample_vendor,
                    part_grade=grade,
                    quoted_price=accepted_price,
                    effective_date=today,
                    updated_by=request.user,
                )
                quote_updated = True

            final_note = note or f"Accepted new unit price ${accepted_price:.2f} (approved {today.isoformat()})"
            qs.update(
                status=PartsAuditException.Status.APPROVED_VARIANCE,
                resolved_by=request.user,
                resolved_at=now,
                resolution_note=final_note,
                updated_at=now,
            )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=f"{vid}:{rule_code}:{inv_id}",
                action="ACCEPT_NEW_PRICE",
                diff_json={
                    "vendor_id": vid,
                    "inventory_id": inv_id,
                    "accepted_unit_price": str(accepted_price),
                    "guide_rows_updated": max(1, updated_guide_rows),
                    "quote_updated": quote_updated,
                    "count": len(open_lines),
                },
            )
            invalidate_parts_audit_cache()
            q_txt = " and updated contract quote" if quote_updated else ""
            messages.success(
                request,
                f"Accepted new price ${accepted_price:.2f} for {sample_desc}{q_txt}; marked {len(open_lines)} line(s) Approved Variance.",
            )
            return redirect(next_url)

        elif action in ("resolve_all", "ignore_all"):
            target_status = (
                PartsAuditException.Status.RESOLVED
                if action == "resolve_all"
                else PartsAuditException.Status.IGNORED
            )
            qs.update(
                status=target_status,
                resolved_by=request.user,
                resolved_at=now,
                resolution_note=note,
                updated_at=now,
            )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=f"{vid}:{rule_code}:{inv_id}",
                action=f"GROUP_{target_status}",
                diff_json={"count": len(open_lines), "note": note},
            )
            invalidate_parts_audit_cache()
            messages.success(
                request,
                f"Marked {len(open_lines)} line(s) as {PartsAuditException.Status(target_status).label}.",
            )
            return redirect(next_url)

        elif action == "block_generic_sku":
            # Guardrail #2: hide ALL PartsAutoGuideItem rows for (vendor_id, inventory_id) + block generic SKU
            hidden_count = PartsAutoGuideItem.objects.filter(
                vendor_id=vid,
                inventory_id=inv_id,
            ).update(is_hidden=True)
            mapping, _ = PartsSkuMapping.objects.update_or_create(
                inventory_id=inv_id,
                defaults={
                    "catalog_item": None,
                    "expected_grade": PartsSkuMapping.ExpectedGrade.UNKNOWN,
                    "is_generic_blocked": True,
                    "last_seen_desc": sample_desc[:255],
                    "mapped_by": request.user,
                },
            )
            if open_lines:
                qs.update(
                    status=PartsAuditException.Status.RESOLVED,
                    resolved_by=request.user,
                    resolved_at=now,
                    resolution_note=note or "Polluted / generic SKU hidden & blocked from Action Center",
                    updated_at=now,
                )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(mapping.pk),
                action="GROUP_BLOCK_GENERIC_SKU",
                diff_json={
                    "vendor_id": vid,
                    "inventory_id": inv_id,
                    "guide_rows_hidden": hidden_count,
                    "resolved_count": len(open_lines),
                },
            )
            invalidate_parts_audit_cache()
            messages.success(
                request,
                f"SKU #{inv_id} hidden from Order Guide & blocked; {len(open_lines)} open line(s) resolved.",
            )
            return redirect(next_url)

    messages.error(request, "Unknown group action.")
    return redirect(next_url)


@require_POST
@require_module_access("parts_audit", require_edit=True)
def triage_exception_view(request, pk: int):
    exc = get_object_or_404(PartsAuditException, pk=pk)
    new_status = (request.POST.get("status") or "").strip().upper()
    note = (request.POST.get("resolution_note") or "").strip()[:500]
    allowed_targets = {
        PartsAuditException.Status.CREDIT_REQUESTED,
        PartsAuditException.Status.APPROVED_VARIANCE,
        PartsAuditException.Status.RESOLVED,
        PartsAuditException.Status.IGNORED,
        PartsAuditException.Status.OPEN,
    }
    if new_status not in allowed_targets:
        messages.error(request, "Invalid exception triage status.")
        return redirect(request.POST.get("next") or reverse("parts_audit:dashboard"))

    old_status = exc.status
    exc.status = new_status
    exc.resolution_note = note
    if new_status == PartsAuditException.Status.OPEN:
        exc.resolved_by = None
        exc.resolved_at = None
    else:
        exc.resolved_by = request.user
        exc.resolved_at = timezone.now()
    exc.save(update_fields=["status", "resolution_note", "resolved_by", "resolved_at", "updated_at"])

    AuditLog.objects.create(
        actor=request.user,
        module="parts_audit",
        record_id=str(exc.pk),
        action="TRIAGE_EXCEPTION",
        diff_json={
            "order_detail_id": exc.order_detail_id,
            "rule_code": exc.rule_code,
            "old_status": old_status,
            "new_status": new_status,
            "note": note,
        },
    )
    invalidate_parts_audit_cache()
    messages.success(
        request,
        f"Exception #{exc.pk} ({exc.get_rule_code_display()}) marked as {exc.get_status_display()}.",
    )
    return redirect(request.POST.get("next") or reverse("parts_audit:dashboard"))


# ============================================================================
# Tab 2: 100% Auto-Generated Order Guide (/ops/parts-audit/buying-guide/)
# ============================================================================


ORDER_GUIDE_PLATFORM_PILLS: tuple[tuple[str, str], ...] = (
    ("", "All"),
    ("TRANSIT", "Transit"),
    ("NV200", "NV200"),
    ("RAV4", "RAV4"),
    ("ESCAPE", "Escape"),
    ("SIENNA", "Sienna"),
    ("PRIUS_V", "Prius V"),
    ("STOCK", "Bulk Stock"),
)


@require_GET
@require_module_access("parts_audit")
def buying_guide_view(request):
    # Query 1: cached subnav counts
    subnav = get_parts_audit_subnav_counts()

    raw_q = (request.GET.get("q") or "").strip()
    explicit_vehicle = (request.GET.get("vehicle") or "").strip()
    platform_filter = (request.GET.get("platform") or "").strip().upper()
    if platform_filter not in dict(ORDER_GUIDE_PLATFORM_PILLS):
        platform_filter = ""

    raw_repeat = request.GET.get("repeat")
    if raw_repeat is None:
        repeat_only = True
    else:
        repeat_only = raw_repeat.strip().lower() not in ("0", "false", "no", "all")

    hide_polluted = (request.GET.get("hide_polluted") or "").strip().lower() in ("1", "true", "yes")
    show_hidden = (request.GET.get("show_hidden") or "").strip().lower() in ("1", "true", "yes")
    raw_page = (request.GET.get("page") or "1").strip()
    page_num = int(raw_page) if raw_page.isdigit() and int(raw_page) >= 1 else 1

    # Query 2 (0 or 1 query): Medallion / VIN lookup from unified search bar
    resolved_vehicle, part_keyword, unmatched_vehicle = parse_unified_buying_guide_query(
        raw_q, explicit_vehicle
    )

    # Query 3: 1 single paginated Postgres query over PartsAutoGuideItem
    guide = query_auto_order_guide(
        resolved_vehicle=resolved_vehicle,
        platform_filter=platform_filter,
        keyword=part_keyword,
        repeat_only=repeat_only,
        hide_polluted=hide_polluted,
        show_hidden=show_hidden,
        page=page_num,
        per_page=PER_PAGE,
    )
    pagination = _build_simple_pagination(
        guide["rows"],
        total_count=guide["total_count"],
        cur_page=min(page_num, guide["total_pages"]),
        total_pages=guide["total_pages"],
        request=request,
    )

    return render(
        request,
        "parts_audit/buying_guide.html",
        {
            "pa_nav_active": "buying_guide",
            "pa_subnav": subnav,
            "pagination": pagination,
            "guide_rows": guide["rows"],
            "fitment_warning": guide["fitment_warning"],
            "unified_q": raw_q or explicit_vehicle,
            "part_keyword": part_keyword,
            "resolved_vehicle": resolved_vehicle,
            "vehicle_not_found": bool(unmatched_vehicle),
            "unmatched_vehicle": unmatched_vehicle,
            "platform_filter": platform_filter,
            "platform_pills": ORDER_GUIDE_PLATFORM_PILLS,
            "repeat_only": repeat_only,
            "hide_polluted": hide_polluted,
            "show_hidden": show_hidden,
            "can_edit": bool(getattr(request, "can_edit_module", False)),
        },
    )


@require_POST
@require_module_access("parts_audit", require_edit=True)
def order_guide_override_view(request, pk: int):
    """Lightweight 1-click Order Guide overrides: Set/Clear Price Cap, Hide/Unhide SKU."""
    item = get_object_or_404(PartsAutoGuideItem, pk=pk)
    action = (request.POST.get("action") or "").strip().lower()
    next_url = request.POST.get("next") or reverse("parts_audit:buying_guide")
    today = eastern_today()

    with transaction.atomic():
        scope_qs = PartsAutoGuideItem.objects.filter(
            vendor_id=item.vendor_id,
            inventory_id=item.inventory_id,
        )
        if action == "set_price_cap":
            raw_cap = (request.POST.get("price_cap") or "").strip().replace("$", "").replace(",", "")
            try:
                cap_val = Decimal(raw_cap).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                cap_val = ZERO
            if cap_val <= ZERO:
                messages.error(request, "Enter a positive dollar price cap (e.g. 85.00).")
                return redirect(next_url)
            scope_qs.update(
                approved_price_cap=cap_val,
                approved_as_of=today,
                approved_by=request.user,
            )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(item.pk),
                action="SET_ORDER_GUIDE_PRICE_CAP",
                diff_json={
                    "vendor_id": item.vendor_id,
                    "inventory_id": item.inventory_id,
                    "inventory_desc": item.inventory_desc,
                    "approved_price_cap": str(cap_val),
                },
            )
            messages.success(
                request,
                f"Set price cap ${cap_val:.2f} for {item.vendor_name} · {item.inventory_desc}.",
            )
        elif action == "clear_price_cap":
            scope_qs.update(
                approved_price_cap=None,
                approved_as_of=None,
                approved_by=None,
            )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(item.pk),
                action="CLEAR_ORDER_GUIDE_PRICE_CAP",
                diff_json={"vendor_id": item.vendor_id, "inventory_id": item.inventory_id},
            )
            messages.info(request, f"Cleared custom price cap for {item.inventory_desc}.")
        elif action == "hide":
            scope_qs.update(is_hidden=True)
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(item.pk),
                action="HIDE_ORDER_GUIDE_SKU",
                diff_json={
                    "vendor_id": item.vendor_id,
                    "inventory_id": item.inventory_id,
                    "inventory_desc": item.inventory_desc,
                },
            )
            messages.success(request, f"Hid SKU #{item.inventory_id} ({item.inventory_desc}) from Order Guide & drift alerts.")
        elif action == "unhide":
            scope_qs.update(is_hidden=False)
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(item.pk),
                action="UNHIDE_ORDER_GUIDE_SKU",
                diff_json={"vendor_id": item.vendor_id, "inventory_id": item.inventory_id},
            )
            messages.success(request, f"Restored SKU #{item.inventory_id} ({item.inventory_desc}) to Order Guide.")
        else:
            messages.error(request, "Unknown Order Guide action.")
            return redirect(next_url)

    invalidate_parts_audit_cache()
    return redirect(next_url)


@require_POST
@require_module_access("parts_audit", require_edit=True)
def catalog_create_view(request):
    form = CatalogItemCreateForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Could not add catalog part: " + "; ".join(
            f"{k}: {', '.join(v)}" for k, v in form.errors.items()
        ))
        return redirect(request.POST.get("next") or reverse("parts_audit:buying_guide"))

    try:
        with transaction.atomic():
            item = form.save()
            init_vid = form.cleaned_data.get("initial_vendor_id")
            init_grade = form.cleaned_data.get("initial_part_grade")
            init_price = form.cleaned_data.get("initial_quoted_price")
            if init_vid and init_grade and init_price:
                vname = (
                    (form.cleaned_data.get("initial_vendor_name") or "").strip()
                    or KNOWN_VENDOR_NAMES.get(int(init_vid), f"Vendor #{init_vid}")
                )
                PartsVendorQuote.record_quote(
                    catalog_item=item,
                    vendor_id=int(init_vid),
                    vendor_name=vname,
                    part_grade=init_grade,
                    quoted_price=init_price,
                    updated_by=request.user,
                )
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(item.pk),
                action="CREATE_CATALOG_ITEM",
                diff_json={
                    "platform_code": item.platform_code,
                    "year_min": item.year_min,
                    "year_max": item.year_max,
                    "category": item.category,
                    "canonical_name": item.canonical_name,
                    "spec_rule": item.spec_rule,
                },
            )
    except IntegrityError:
        messages.error(
            request,
            "A catalog part with the same Platform, Year Range, Category, and Name already exists.",
        )
        return redirect(request.POST.get("next") or reverse("parts_audit:buying_guide"))

    invalidate_parts_audit_cache()
    messages.success(request, f"Added catalog part: {item.canonical_name}.")
    return redirect(request.POST.get("next") or reverse("parts_audit:buying_guide"))


@require_POST
@require_module_access("parts_audit", require_edit=True)
def quote_update_view(request, pk: int):
    item = get_object_or_404(PartsCatalogItem, pk=pk)
    form = VendorQuoteUpdateForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Invalid quote input: " + "; ".join(
            f"{k}: {', '.join(v)}" for k, v in form.errors.items()
        ))
        return redirect(request.POST.get("next") or reverse("parts_audit:buying_guide"))

    cd = form.cleaned_data
    quote, created_new, archived_old = PartsVendorQuote.record_quote(
        catalog_item=item,
        vendor_id=cd["vendor_id"],
        vendor_name=cd["vendor_name"],
        part_grade=cd["part_grade"],
        quoted_price=cd["quoted_price"],
        vendor_part_no=cd.get("vendor_part_no", ""),
        effective_date=cd.get("effective_date"),
        updated_by=request.user,
    )
    if created_new:
        AuditLog.objects.create(
            actor=request.user,
            module="parts_audit",
            record_id=str(quote.pk),
            action="UPDATE_VENDOR_QUOTE",
            diff_json={
                "catalog_item_id": item.pk,
                "canonical_name": item.canonical_name,
                "vendor_id": quote.vendor_id,
                "vendor_name": quote.vendor_name,
                "part_grade": quote.part_grade,
                "quoted_price": str(quote.quoted_price),
                "archived_prior": archived_old,
            },
        )
        invalidate_parts_audit_cache()
        suffix = " (prior quote archived)" if archived_old else ""
        messages.success(
            request,
            f"Saved {quote.vendor_name} {quote.part_grade} quote ${quote.quoted_price} for {item.canonical_name}{suffix}.",
        )
    else:
        messages.info(request, "Quote matches current active price — no change recorded.")
    return redirect(request.POST.get("next") or reverse("parts_audit:buying_guide"))


# ============================================================================
# Legacy /unmapped/ Redirect (Guardrail #4: RBAC-protected 302 -> Order Guide)
# ============================================================================


@require_GET
@require_module_access("parts_audit")
def unmapped_skus_view(request):
    return redirect("parts_audit:buying_guide")


@require_POST
@require_module_access("parts_audit", require_edit=True)
def approve_high_confidence_suggestions_view(request):
    """Atomic 1-click batch approval for all PENDING suggestions with confidence >= 0.85."""
    next_url = request.POST.get("next") or reverse("parts_audit:unmapped_skus")
    now = timezone.now()
    approved_count = 0
    skipped_existing = 0

    with transaction.atomic():
        pending = list(
            PartsSkuSuggestion.objects.select_for_update()
            .select_related("suggested_catalog_item")
            .filter(
                status=PartsSkuSuggestion.Status.PENDING,
                confidence_score__gte=Decimal("0.850"),
            )
        )
        if not pending:
            messages.info(request, "No pending high-confidence (≥85%) SKU suggestions to approve.")
            return redirect(next_url)

        existing_mapped = set(
            PartsSkuMapping.objects.filter(
                inventory_id__in=[s.inventory_id for s in pending]
            ).values_list("inventory_id", flat=True)
        )

        new_mappings: list[PartsSkuMapping] = []
        for s in pending:
            if s.inventory_id in existing_mapped:
                skipped_existing += 1
            else:
                new_mappings.append(
                    PartsSkuMapping(
                        inventory_id=s.inventory_id,
                        catalog_item=s.suggested_catalog_item,
                        expected_grade=s.suggested_grade,
                        is_generic_blocked=False,
                        last_seen_desc=s.inventory_desc[:255],
                        mapped_by=request.user,
                    )
                )
                approved_count += 1
            s.status = PartsSkuSuggestion.Status.APPROVED
            s.reviewed_by = request.user
            s.reviewed_at = now

        if new_mappings:
            PartsSkuMapping.objects.bulk_create(new_mappings, ignore_conflicts=True)
        PartsSkuSuggestion.objects.bulk_update(
            pending, ["status", "reviewed_by", "reviewed_at", "updated_at"]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="parts_audit",
            record_id="batch_suggestions",
            action="BATCH_APPROVE_HIGH_CONF_SUGGESTIONS",
            diff_json={
                "approved_count": approved_count,
                "skipped_existing": skipped_existing,
                "inventory_ids": [m.inventory_id for m in new_mappings],
            },
        )

    invalidate_parts_audit_cache()
    messages.success(
        request,
        f"Approved {approved_count} high-confidence SKU mapping(s) in 1 click"
        + (f" ({skipped_existing} already mapped)." if skipped_existing else "."),
    )
    return redirect(next_url)


@require_POST
@require_module_access("parts_audit", require_edit=True)
def suggestion_action_view(request, pk: int):
    """Per-row 1-click Approve or Dismiss for a PartsSkuSuggestion."""
    action = (request.POST.get("action") or "").strip().lower()
    next_url = request.POST.get("next") or reverse("parts_audit:unmapped_skus")
    now = timezone.now()

    with transaction.atomic():
        sugg = get_object_or_404(
            PartsSkuSuggestion.objects.select_for_update().select_related("suggested_catalog_item"),
            pk=pk,
        )
        if action == "approve":
            mapping, _ = PartsSkuMapping.objects.get_or_create(
                inventory_id=sugg.inventory_id,
                defaults={
                    "catalog_item": sugg.suggested_catalog_item,
                    "expected_grade": sugg.suggested_grade,
                    "is_generic_blocked": False,
                    "last_seen_desc": sugg.inventory_desc[:255],
                    "mapped_by": request.user,
                },
            )
            sugg.status = PartsSkuSuggestion.Status.APPROVED
            sugg.reviewed_by = request.user
            sugg.reviewed_at = now
            sugg.save(update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"])
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(mapping.pk),
                action="APPROVE_SKU_SUGGESTION",
                diff_json={
                    "suggestion_id": sugg.pk,
                    "inventory_id": sugg.inventory_id,
                    "catalog_item_id": sugg.suggested_catalog_item_id,
                    "confidence_score": str(sugg.confidence_score),
                },
            )
            messages.success(
                request,
                f"Mapped SKU #{sugg.inventory_id} to '{sugg.suggested_catalog_item.canonical_name}'.",
            )
        elif action == "dismiss":
            sugg.status = PartsSkuSuggestion.Status.DISMISSED
            sugg.reviewed_by = request.user
            sugg.reviewed_at = now
            sugg.save(update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"])
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id=str(sugg.pk),
                action="DISMISS_SKU_SUGGESTION",
                diff_json={"inventory_id": sugg.inventory_id},
            )
            messages.info(request, f"Dismissed suggestion for SKU #{sugg.inventory_id}.")
        else:
            messages.error(request, "Invalid suggestion action.")
            return redirect(next_url)

    invalidate_parts_audit_cache()
    return redirect(next_url)


@require_POST
@require_module_access("parts_audit", require_edit=True)
def sku_map_view(request):
    action = (request.POST.get("action") or "map_existing").strip().lower()
    raw_inv_id = (request.POST.get("inventory_id") or "").strip()
    last_seen_desc = (request.POST.get("last_seen_desc") or "").strip()[:255]
    expected_grade = (request.POST.get("expected_grade") or "UNKNOWN").strip().upper()
    if expected_grade not in dict(PartsSkuMapping.ExpectedGrade.choices):
        expected_grade = PartsSkuMapping.ExpectedGrade.UNKNOWN

    if not raw_inv_id.isdigit():
        messages.error(request, "Invalid Bekman's inventory ID.")
        return redirect(request.POST.get("next") or reverse("parts_audit:unmapped_skus"))
    inv_id = int(raw_inv_id)

    try:
        with transaction.atomic():
            if action == "mark_generic":
                mapping, _ = PartsSkuMapping.objects.update_or_create(
                    inventory_id=inv_id,
                    defaults={
                        "catalog_item": None,
                        "expected_grade": PartsSkuMapping.ExpectedGrade.UNKNOWN,
                        "is_generic_blocked": True,
                        "last_seen_desc": last_seen_desc,
                        "mapped_by": request.user,
                    },
                )
                PartsSkuSuggestion.objects.filter(
                    inventory_id=inv_id, status=PartsSkuSuggestion.Status.PENDING
                ).update(status=PartsSkuSuggestion.Status.DISMISSED, reviewed_by=request.user, reviewed_at=timezone.now())
                AuditLog.objects.create(
                    actor=request.user,
                    module="parts_audit",
                    record_id=str(mapping.pk),
                    action="MARK_SKU_GENERIC_BLOCKED",
                    diff_json={"inventory_id": inv_id, "last_seen_desc": last_seen_desc},
                )
                messages.success(request, f"SKU #{inv_id} marked as Generic / Blocked.")

            elif action == "create_and_map":
                platform_code = (request.POST.get("platform_code") or "").strip().upper()
                category = (request.POST.get("category") or "MECH").strip().upper()
                canonical_name = (request.POST.get("canonical_name") or "").strip()[:160]
                if (
                    platform_code not in dict(PartsCatalogItem.PlatformCode.choices)
                    or category not in dict(PartsCatalogItem.Category.choices)
                    or not canonical_name
                ):
                    messages.error(
                        request,
                        "Platform, Category, and Canonical Name are required for Create & Map.",
                    )
                    return redirect(request.POST.get("next") or reverse("parts_audit:unmapped_skus"))

                item, _ = PartsCatalogItem.objects.get_or_create(
                    platform_code=platform_code,
                    year_min=None,
                    year_max=None,
                    category=category,
                    canonical_name=canonical_name,
                    defaults={"spec_rule": PartsCatalogItem.SpecRule.AF_APPROVED, "is_active": True},
                )
                mapping, _ = PartsSkuMapping.objects.update_or_create(
                    inventory_id=inv_id,
                    defaults={
                        "catalog_item": item,
                        "expected_grade": expected_grade,
                        "is_generic_blocked": False,
                        "last_seen_desc": last_seen_desc,
                        "mapped_by": request.user,
                    },
                )
                PartsSkuSuggestion.objects.filter(
                    inventory_id=inv_id, status=PartsSkuSuggestion.Status.PENDING
                ).update(status=PartsSkuSuggestion.Status.APPROVED, reviewed_by=request.user, reviewed_at=timezone.now())
                AuditLog.objects.create(
                    actor=request.user,
                    module="parts_audit",
                    record_id=str(mapping.pk),
                    action="CREATE_AND_MAP_SKU",
                    diff_json={
                        "inventory_id": inv_id,
                        "catalog_item_id": item.pk,
                        "canonical_name": item.canonical_name,
                        "expected_grade": expected_grade,
                    },
                )
                messages.success(request, f"Created '{item.canonical_name}' and mapped SKU #{inv_id}.")

            else:
                raw_cat_id = (request.POST.get("catalog_item_id") or "").strip()
                if not raw_cat_id.isdigit():
                    messages.error(request, "Select a catalog part to map this SKU.")
                    return redirect(request.POST.get("next") or reverse("parts_audit:unmapped_skus"))
                item = get_object_or_404(PartsCatalogItem, pk=int(raw_cat_id))
                mapping, _ = PartsSkuMapping.objects.update_or_create(
                    inventory_id=inv_id,
                    defaults={
                        "catalog_item": item,
                        "expected_grade": expected_grade,
                        "is_generic_blocked": False,
                        "last_seen_desc": last_seen_desc,
                        "mapped_by": request.user,
                    },
                )
                PartsSkuSuggestion.objects.filter(
                    inventory_id=inv_id, status=PartsSkuSuggestion.Status.PENDING
                ).update(status=PartsSkuSuggestion.Status.APPROVED, reviewed_by=request.user, reviewed_at=timezone.now())
                AuditLog.objects.create(
                    actor=request.user,
                    module="parts_audit",
                    record_id=str(mapping.pk),
                    action="MAP_SKU_TO_CATALOG",
                    diff_json={
                        "inventory_id": inv_id,
                        "catalog_item_id": item.pk,
                        "canonical_name": item.canonical_name,
                        "expected_grade": expected_grade,
                    },
                )
                messages.success(request, f"Mapped SKU #{inv_id} to '{item.canonical_name}'.")
    except IntegrityError as exc:
        messages.error(request, f"Mapping failed: {exc}")
        return redirect(request.POST.get("next") or reverse("parts_audit:unmapped_skus"))

    invalidate_parts_audit_cache()
    return redirect(request.POST.get("next") or reverse("parts_audit:unmapped_skus"))


# ============================================================================
# Tab 4: Orders Ledger (/ops/parts-audit/orders/ & /orders/export/)
# ============================================================================


def _filter_orders_queryset(request):
    include_internal = (request.GET.get("include_internal") or "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    platform_filter = (request.GET.get("platform") or "").strip().upper()
    raw_vendor = (request.GET.get("vendor_id") or "").strip()
    vendor_id = int(raw_vendor) if raw_vendor.isdigit() else None
    cost_bearer = (request.GET.get("cost_bearer") or "all").strip().lower()
    if cost_bearer not in ("all", "shop", "driver"):
        cost_bearer = "all"

    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    date_from = None
    date_to = None
    if raw_from:
        try:
            date_from = date.fromisoformat(raw_from)
        except ValueError:
            date_from = None
    if raw_to:
        try:
            date_to = date.fromisoformat(raw_to)
        except ValueError:
            date_to = None

    q = (request.GET.get("q") or "").strip()

    med_by_taxi = (
        PosMedallion.objects.filter(taxi_id=OuterRef("taxi_id"))
        .order_by("status_id", "-taxi_id")
        .values("medallion_no")[:1]
    )
    med_by_vin = (
        PosMedallion.objects.filter(vin__iexact=OuterRef("vin"))
        .exclude(vin="")
        .order_by("status_id", "-taxi_id")
        .values("medallion_no")[:1]
    )

    qs = PosPartsOrderLine.objects.annotate(
        resolved_medallion=Coalesce(
            Subquery(med_by_taxi),
            Subquery(med_by_vin),
            Value(""),
        )
    )

    if not include_internal:
        qs = qs.filter(is_internal_qml=False)

    if platform_filter and platform_filter in PLATFORM_LABELS:
        qs = qs.filter(platform_code=platform_filter)

    if vendor_id is not None:
        qs = qs.filter(vendor_id=vendor_id)

    if cost_bearer == "shop":
        qs = qs.filter(is_driver_charged=False)
    elif cost_bearer == "driver":
        qs = qs.filter(is_driver_charged=True)

    if date_from is not None:
        qs = qs.filter(effective_date__gte=date_from)
    if date_to is not None:
        qs = qs.filter(effective_date__lte=date_to)

    if q:
        q_filter = (
            Q(inventory_desc__icontains=q)
            | Q(vendor_inv__icontains=q)
            | Q(vendor_name__icontains=q)
            | Q(vin__icontains=q)
            | Q(resolved_medallion__icontains=q)
        )
        if q.isdigit():
            q_filter |= Q(order_id=int(q)) | Q(order_detail_id=int(q)) | Q(inventory_id=int(q))
        qs = qs.filter(q_filter)

    filters = {
        "include_internal": include_internal,
        "platform_filter": platform_filter,
        "vendor_id": vendor_id,
        "cost_bearer": cost_bearer,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "q": q,
    }
    return qs, filters


@require_GET
@require_module_access("parts_audit")
def orders_ledger_view(request):
    bundle = get_parts_audit_subnav_and_vendors()
    qs, filters = _filter_orders_queryset(request)
    qs, sort_state = apply_table_sort(
        qs,
        request,
        ORDERS_SORT_MAP,
        default_sort="date",
        default_dir="desc",
    )

    mirror_available = True
    try:
        pagination = _paginate_queryset(qs, request, per_page=PER_PAGE)
    except DatabaseError:
        mirror_available = False
        pagination = paginate_items([], request, per_page=PER_PAGE, allow_show_all=False)

    platform_options = [(k, v) for k, v in PLATFORM_LABELS.items() if k != "UNIVERSAL"]

    return render(
        request,
        "parts_audit/orders_ledger.html",
        {
            "pa_nav_active": "orders",
            "pa_subnav": bundle["subnav"],
            "vendors": bundle["vendors"],
            "platform_options": platform_options,
            "pagination": pagination,
            "orders": pagination["items"],
            "sort_state": sort_state,
            "mirror_available": mirror_available,
            **filters,
            "export_qs": request.GET.urlencode(),
        },
    )


@require_GET
@require_module_access("parts_audit")
def orders_export_csv_view(request):
    qs, _ = _filter_orders_queryset(request)
    qs, _ = apply_table_sort(
        qs,
        request,
        ORDERS_SORT_MAP,
        default_sort="date",
        default_dir="desc",
    )

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    stamp = eastern_today().isoformat()
    response["Content-Disposition"] = f'attachment; filename="parts_orders_ledger_{stamp}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Order Detail ID",
            "Order ID",
            "Effective Date",
            "Order Date (ET)",
            "Close Date (ET)",
            "Vendor ID",
            "Vendor Name",
            "Vendor Invoice",
            "Internal QML",
            "Cost Bearer",
            "Medallion",
            "VIN",
            "Platform",
            "Year",
            "Inventory ID",
            "Part Description",
            "Qty",
            "Raw Price",
            "Effective Subtotal",
            "Effective Unit Price",
            "Tax",
            "Total",
        ]
    )

    try:
        for row in qs[:5000]:
            writer.writerow(
                [
                    row.order_detail_id,
                    row.order_id,
                    row.effective_date.isoformat() if row.effective_date else "",
                    format_est_csv_datetime(row.order_date),
                    format_est_csv_datetime(row.close_date),
                    row.vendor_id,
                    _safe_csv_cell(row.vendor_name),
                    _safe_csv_cell(row.vendor_inv),
                    "Yes" if row.is_internal_qml else "No",
                    "Driver-Charged" if row.is_driver_charged else "Shop-Absorbed",
                    _safe_csv_cell(getattr(row, "resolved_medallion", "")),
                    _safe_csv_cell(row.vin),
                    row.platform_code,
                    row.make_year or "",
                    row.inventory_id,
                    _safe_csv_cell(row.inventory_desc),
                    f"{row.quantity.normalize()}",
                    f"{row.raw_price:.2f}",
                    f"{row.effective_subtotal:.2f}",
                    f"{row.effective_unit_price:.2f}" if row.effective_unit_price is not None else "",
                    f"{row.tax:.2f}",
                    f"{row.total:.2f}",
                ]
            )
    except DatabaseError:
        pass

    return response


# ============================================================================
# Superuser Workbook Importer (/ops/parts-audit/import-workbook/)
# ============================================================================


@require_superuser
@require_module_access("parts_audit")
def import_workbook_view(request):
    subnav = get_parts_audit_subnav_counts()
    result = None

    if request.method == "POST":
        form = PartsWorkbookUploadForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded = form.cleaned_data["workbook_file"]
            dry_run = bool(form.cleaned_data.get("dry_run"))
            try:
                result = preload_parts_price_workbook(
                    uploaded,
                    dry_run=dry_run,
                    actor=request.user,
                )
                c = result["counts"]
                if dry_run:
                    messages.info(
                        request,
                        f"Dry-run preview: {c['rows_scanned']} rows parsed, "
                        f"+{c['catalog_created']} new parts, {c['quotes_created']} quotes "
                        f"({c['duplicates_disambiguated']} duplicates disambiguated).",
                    )
                else:
                    messages.success(
                        request,
                        f"Imported Parts & Price workbook: +{c['catalog_created']} new parts, "
                        f"+{c['quotes_created']} quotes ({c['quotes_archived']} archived).",
                    )
            except Exception as exc:  # noqa: BLE001
                messages.error(request, f"Failed to parse workbook: {exc}")
    else:
        form = PartsWorkbookUploadForm()

    return render(
        request,
        "parts_audit/import_workbook.html",
        {
            "pa_nav_active": "import",
            "pa_subnav": subnav,
            "form": form,
            "result": result,
        },
    )


# ============================================================================
# Admin Settings & Test Digest (/ops/settings/parts-audit/)
# ============================================================================


@admin_required
def parts_audit_settings_view(request):
    cfg = PartsAuditSettings.get_solo()
    subnav = get_parts_audit_subnav_counts()

    if request.method == "POST":
        form = PartsAuditSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            before = {
                "price_breach_pct": str(cfg.price_breach_pct),
                "wrong_vendor_pct": str(cfg.wrong_vendor_pct),
                "auto_drift_pct": str(cfg.auto_drift_pct),
                "auto_drift_min_variance_usd": str(cfg.auto_drift_min_variance_usd),
                "stock_dump_threshold_usd": str(cfg.stock_dump_threshold_usd),
                "repeat_order_days": cfg.repeat_order_days,
                "warranty_repeat_days": cfg.warranty_repeat_days,
                "excluded_stock_vendor_ids": list(cfg.excluded_stock_vendor_ids or []),
                "sku_outlier_multiplier": str(cfg.sku_outlier_multiplier),
                "weekly_digest_enabled": cfg.weekly_digest_enabled,
                "weekly_digest_recipients": cfg.weekly_digest_recipients,
                "weekly_digest_hour_et": cfg.weekly_digest_hour_et,
            }
            saved = form.save(commit=False)
            saved.updated_by = request.user
            saved.save()
            AuditLog.objects.create(
                actor=request.user,
                module="parts_audit",
                record_id="settings",
                action="UPDATE_PARTS_AUDIT_SETTINGS",
                diff_json={
                    "before": before,
                    "after": {
                        "price_breach_pct": str(saved.price_breach_pct),
                        "wrong_vendor_pct": str(saved.wrong_vendor_pct),
                        "auto_drift_pct": str(saved.auto_drift_pct),
                        "auto_drift_min_variance_usd": str(saved.auto_drift_min_variance_usd),
                        "stock_dump_threshold_usd": str(saved.stock_dump_threshold_usd),
                        "repeat_order_days": saved.repeat_order_days,
                        "warranty_repeat_days": saved.warranty_repeat_days,
                        "excluded_stock_vendor_ids": list(saved.excluded_stock_vendor_ids or []),
                        "sku_outlier_multiplier": str(saved.sku_outlier_multiplier),
                        "weekly_digest_enabled": saved.weekly_digest_enabled,
                        "weekly_digest_recipients": saved.weekly_digest_recipients,
                        "weekly_digest_hour_et": saved.weekly_digest_hour_et,
                    },
                },
            )
            messages.success(request, "Parts Audit settings saved.")
            return redirect("parts_audit_settings:settings")
    else:
        form = PartsAuditSettingsForm(instance=cfg)

    return render(
        request,
        "parts_audit/settings.html",
        {
            "pa_nav_active": "settings",
            "pa_subnav": subnav,
            "cfg": cfg,
            "form": form,
            "updated_at_est": format_est_datetime(cfg.updated_at),
        },
    )


@require_POST
@admin_required
def run_reconcile_now_view(request):
    res = reconcile_parts_audit_exceptions(lookback_days=45)
    if res.get("skipped"):
        messages.warning(
            request,
            f"Audit reconciliation skipped: {res.get('reason', 'pos_parts_order_lines unavailable')}",
        )
    else:
        AuditLog.objects.create(
            actor=request.user,
            module="parts_audit",
            record_id="reconcile",
            action="MANUAL_RECONCILE_PARTS_AUDIT",
            diff_json=res,
        )
        messages.success(
            request,
            f"Refreshed {res.get('guide_items_refreshed', 0)} Order Guide item(s) and scanned "
            f"{res['lines_scanned']} external lines: +{res['created_count']} new exceptions, "
            f"~{res['updated_count']} updated, {res.get('credit_memos_closed', 0)} credit memos auto-closed.",
        )
    return redirect("parts_audit_settings:settings")


@require_POST
@admin_required
def send_test_digest_view(request):
    try:
        res = run_scheduled_parts_audit_digest(force_test=True, actor=request.user)
        if res["status"] == "SENT":
            messages.success(request, f"Test digest sent: {res['message']}")
        else:
            messages.warning(request, f"Test digest skipped: {res['message']}")
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"Failed to send test digest: {exc}")
    return redirect("parts_audit_settings:settings")
