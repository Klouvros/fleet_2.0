"""Views for Parts Pricing, Vehicle Fitment & Vendor Audit (`/ops/parts-audit/`)."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import OuterRef, Prefetch, Q, Subquery, Value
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
    PartsCatalogItem,
    PartsSkuMapping,
    PartsVendorQuote,
)
from apps.parts_audit.services import (
    PLATFORM_LABELS,
    get_cached_catalog_options,
    get_parts_audit_subnav_and_vendors,
    get_parts_audit_subnav_counts,
    get_parts_audit_tab1_bundle,
    lookup_vehicle_fitment,
    query_unmapped_high_spend_skus,
    reconcile_parts_audit_exceptions,
)
from apps.pos_mirror.models import PosMedallion, PosPartsOrderLine

PER_PAGE = 50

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


def _build_page_prefix(request) -> str:
    params: list[tuple[str, str]] = []
    for k, vals in request.GET.lists():
        if k in ("page", "show_all"):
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


# ============================================================================
# Tab 1: Exceptions (Default /ops/parts-audit/)
# ============================================================================


@require_GET
@require_module_access("parts_audit")
def exceptions_view(request):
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

    # 1 business SQL query (cached): subnav counts + KPI strip
    bundle = get_parts_audit_tab1_bundle(cost_bearer=cost_bearer)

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
    # 2 business SQL queries: COUNT + 50-row slice
    pagination = _paginate_queryset(qs, request, per_page=PER_PAGE)

    return render(
        request,
        "parts_audit/exceptions.html",
        {
            "pa_nav_active": "exceptions",
            "pa_subnav": bundle["subnav"],
            "kpis": bundle["kpis"],
            "pagination": pagination,
            "exceptions": pagination["items"],
            "sort_state": sort_state,
            "cost_bearer": cost_bearer,
            "status_filter": status_filter,
            "rule_filter": rule_filter,
            "q": q,
            "rule_choices": PartsAuditException.RuleCode.choices,
            "status_choices": PartsAuditException.Status.choices,
            "can_edit": bool(getattr(request, "can_edit_module", False)),
        },
    )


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
# Tab 2: Buying Guide & Price Master (/ops/parts-audit/buying-guide/)
# ============================================================================


@require_GET
@require_module_access("parts_audit")
def buying_guide_view(request):
    subnav = get_parts_audit_subnav_counts()

    fitment_q = (request.GET.get("vehicle") or "").strip()
    platform_filter = (request.GET.get("platform") or "").strip().upper()
    category_filter = (request.GET.get("category") or "").strip().upper()
    inverted_only = (request.GET.get("inverted") or "").strip().lower() in ("1", "true", "yes")
    q = (request.GET.get("q") or "").strip()

    resolved_vehicle = lookup_vehicle_fitment(fitment_q) if fitment_q else None

    qs = PartsCatalogItem.objects.filter(is_active=True).prefetch_related(
        Prefetch(
            "quotes",
            queryset=PartsVendorQuote.objects.filter(is_current=True).order_by(
                "part_grade", "quoted_price", "vendor_id"
            ),
            to_attr="current_quotes",
        )
    )

    if resolved_vehicle is not None:
        v_plat = resolved_vehicle["platform_code"]
        v_year = resolved_vehicle["make_year"]
        qs = qs.filter(
            Q(platform_code=v_plat) | Q(platform_code=PartsCatalogItem.PlatformCode.UNIVERSAL)
        )
        if v_year is not None:
            qs = qs.filter(
                Q(year_min__isnull=True) | Q(year_min__lte=v_year),
                Q(year_max__isnull=True) | Q(year_max__gte=v_year),
            )
    elif platform_filter and platform_filter in dict(PartsCatalogItem.PlatformCode.choices):
        qs = qs.filter(platform_code=platform_filter)

    if category_filter and category_filter in dict(PartsCatalogItem.Category.choices):
        qs = qs.filter(category=category_filter)

    if q:
        qs = qs.filter(
            Q(canonical_name__icontains=q)
            | Q(oem_part_no__icontains=q)
            | Q(approved_af_part_no__icontains=q)
            | Q(notes__icontains=q)
        )

    rows: list[dict] = []
    inverted_count = 0
    for item in qs:
        cur_quotes = getattr(item, "current_quotes", [])
        oe_quotes = [qt for qt in cur_quotes if qt.part_grade == PartsVendorQuote.PartGrade.OE]
        af_quotes = [qt for qt in cur_quotes if qt.part_grade == PartsVendorQuote.PartGrade.AF]
        best_oe = min(oe_quotes, key=lambda qt: qt.quoted_price) if oe_quotes else None
        best_af = min(af_quotes, key=lambda qt: qt.quoted_price) if af_quotes else None
        oe_cheaper = bool(
            best_oe is not None
            and best_af is not None
            and best_oe.quoted_price < best_af.quoted_price
        )
        if oe_cheaper:
            inverted_count += 1
        if inverted_only and not oe_cheaper:
            continue
        rows.append(
            {
                "item": item,
                "oe_quotes": oe_quotes,
                "af_quotes": af_quotes,
                "best_oe": best_oe,
                "best_af": best_af,
                "oe_cheaper_than_af": oe_cheaper,
                "oe_savings_vs_af": (
                    (best_af.quoted_price - best_oe.quoted_price).quantize(Decimal("0.01"))
                    if oe_cheaper
                    else None
                ),
            }
        )

    pagination = paginate_items(rows, request, per_page=PER_PAGE, allow_show_all=False)
    known_vendors = sorted(
        [(vid, name) for vid, name in KNOWN_VENDOR_NAMES.items() if vid != 3],
        key=lambda kv: kv[0],
    )

    return render(
        request,
        "parts_audit/buying_guide.html",
        {
            "pa_nav_active": "buying_guide",
            "pa_subnav": subnav,
            "pagination": pagination,
            "catalog_rows": pagination["items"],
            "inverted_count": inverted_count,
            "fitment_q": fitment_q,
            "resolved_vehicle": resolved_vehicle,
            "vehicle_not_found": bool(fitment_q and resolved_vehicle is None),
            "platform_filter": platform_filter,
            "category_filter": category_filter,
            "inverted_only": inverted_only,
            "q": q,
            "platform_choices": PartsCatalogItem.PlatformCode.choices,
            "category_choices": PartsCatalogItem.Category.choices,
            "spec_rule_choices": PartsCatalogItem.SpecRule.choices,
            "grade_choices": PartsVendorQuote.PartGrade.choices,
            "known_vendors": known_vendors,
            "today_iso": eastern_today().isoformat(),
            "can_edit": bool(getattr(request, "can_edit_module", False)),
        },
    )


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
# Tab 3: Unmapped High-Spend SKUs (/ops/parts-audit/unmapped/)
# ============================================================================


@require_GET
@require_module_access("parts_audit")
def unmapped_skus_view(request):
    bundle = get_parts_audit_subnav_and_vendors()
    q = (request.GET.get("q") or "").strip()
    raw_vendor = (request.GET.get("vendor_id") or "").strip()
    vendor_id = int(raw_vendor) if raw_vendor.isdigit() else None
    raw_page = (request.GET.get("page") or "1").strip()
    page_num = int(raw_page) if raw_page.isdigit() and int(raw_page) >= 1 else 1

    unmapped = query_unmapped_high_spend_skus(
        q=q,
        vendor_id=vendor_id,
        page=page_num,
        per_page=PER_PAGE,
    )
    catalog_options = get_cached_catalog_options()

    # Build a lightweight page descriptor matching _pagination_bar.html
    total_count = unmapped["total_count"]
    total_pages = unmapped["total_pages"]
    cur_page = min(page_num, total_pages)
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

    pagination = {
        "page_obj": _SimplePage(),
        "items": unmapped["rows"],
        "total_count": total_count,
        "start_index": start_idx,
        "end_index": end_idx,
        "per_page": PER_PAGE,
        "show_all": False,
        "allow_show_all": False,
        "has_other_pages": total_pages > 1,
        "page_prefix": _build_page_prefix(request),
    }

    return render(
        request,
        "parts_audit/unmapped_skus.html",
        {
            "pa_nav_active": "unmapped",
            "pa_subnav": bundle["subnav"],
            "vendors": bundle["vendors"],
            "pagination": pagination,
            "skus": unmapped["rows"],
            "mirror_available": unmapped["mirror_available"],
            "catalog_options": catalog_options,
            "platform_choices": PartsCatalogItem.PlatformCode.choices,
            "category_choices": PartsCatalogItem.Category.choices,
            "grade_choices": PartsSkuMapping.ExpectedGrade.choices,
            "q": q,
            "vendor_id": vendor_id,
            "can_edit": bool(getattr(request, "can_edit_module", False)),
        },
    )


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
# Admin Settings (/ops/settings/parts-audit/)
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
                "stock_dump_threshold_usd": str(cfg.stock_dump_threshold_usd),
                "repeat_order_days": cfg.repeat_order_days,
                "warranty_repeat_days": cfg.warranty_repeat_days,
                "excluded_stock_vendor_ids": list(cfg.excluded_stock_vendor_ids or []),
                "sku_outlier_multiplier": str(cfg.sku_outlier_multiplier),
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
                        "stock_dump_threshold_usd": str(saved.stock_dump_threshold_usd),
                        "repeat_order_days": saved.repeat_order_days,
                        "warranty_repeat_days": saved.warranty_repeat_days,
                        "excluded_stock_vendor_ids": list(saved.excluded_stock_vendor_ids or []),
                        "sku_outlier_multiplier": str(saved.sku_outlier_multiplier),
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
            f"Scanned {res['lines_scanned']} external lines: +{res['created_count']} new exceptions, "
            f"~{res['updated_count']} updated.",
        )
    return redirect("parts_audit_settings:settings")
