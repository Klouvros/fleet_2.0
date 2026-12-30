"""Operations & Admin Settings views for Weekly Driver & Medallion Statements."""

from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import DatabaseError, connection, transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import (
    CACHE_NS_STATEMENTS,
    cached_call,
    invalidate_statements_cache,
)
from apps.core.models import AuditLog
from apps.core.permissions import admin_required, require_module_access
from apps.core.security import log_sensitive_access
from apps.core.sorting import apply_table_sort
from apps.statements.email_services import (
    run_scheduled_statement_dispatch,
    send_or_resend_statement_delivery,
    send_test_statement_email,
)
from apps.statements.forms import StatementSettingsForm
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings
from apps.statements.pdf_builder import render_statement_pdf, statement_pdf_filename
from apps.statements.services import _norm_hack, build_statement_payload, reconcile_statements

DASHBOARD_PAGE_SIZE = 50


def _parse_iso_date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _get_statement_dashboard_meta() -> dict[str, Any]:
    """Single-query KPI rollup + StatementSettings snapshot cached under CACHE_NS_STATEMENTS."""

    def _compute() -> dict[str, Any]:
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM statements_record WHERE reconciliation_status = 'MATCHED') AS reconciled_cnt,
                    (SELECT COUNT(*) FROM statements_record WHERE reconciliation_status = 'MISMATCH_HELD') AS held_cnt,
                    (SELECT COUNT(*) FROM statements_delivery WHERE status = 'SENT') AS sent_cnt,
                    (SELECT COUNT(*) FROM statements_delivery WHERE status IN ('QUEUED', 'SENDING')) AS queued_cnt,
                    (SELECT COUNT(*) FROM statements_delivery WHERE status = 'SKIPPED_NO_EMAIL') AS missing_email_cnt,
                    (SELECT COUNT(*) FROM statements_delivery WHERE status = 'FAILED') AS failed_cnt,
                    (
                        SELECT json_build_object(
                            'shadow_mode_enabled', shadow_mode_enabled,
                            'shadow_recipient_email', shadow_recipient_email,
                            'auto_send_enabled', auto_send_enabled,
                            'auto_send_hour_et', auto_send_hour_et,
                            'auto_send_cutoff_date', auto_send_cutoff_date,
                            'send_secondary_statements', send_secondary_statements,
                            'batch_size_per_tick', batch_size_per_tick
                        )
                        FROM statements_settings
                        WHERE id = 1
                        LIMIT 1
                    ) AS cfg_json
                """
            )
            row = cur.fetchone()
        raw_cfg = row[6] if row and len(row) > 6 else None
        if isinstance(raw_cfg, str):
            import json

            raw_cfg = json.loads(raw_cfg)
        cfg_dict = raw_cfg if isinstance(raw_cfg, dict) else {
            "shadow_mode_enabled": True,
            "shadow_recipient_email": "kosta@qmltaxi.com",
            "auto_send_enabled": False,
            "auto_send_hour_et": 15,
            "auto_send_cutoff_date": None,
            "send_secondary_statements": True,
            "batch_size_per_tick": 40,
        }
        return {
            "kpis": {
                "reconciled": int(row[0] or 0),
                "held_mismatch": int(row[1] or 0),
                "sent": int(row[2] or 0),
                "queued_pending": int(row[3] or 0),
                "missing_email": int(row[4] or 0),
                "failed": int(row[5] or 0),
            },
            "config": cfg_dict,
        }

    return cached_call(CACHE_NS_STATEMENTS, "dashboard_meta:v1", _compute, timeout=300)


def _get_statement_kpis() -> dict[str, int]:
    return _get_statement_dashboard_meta()["kpis"]


def _load_secondary_drivers_for_receipts(
    receipt_ids: list[int],
    primary_hack_by_rid: dict[int, str],
    primary_id_by_rid: dict[int, int],
) -> dict[int, list[dict[str, Any]]]:
    """
    Single bulk SQL query resolving all Secondary shift drivers across ALL 4 child tables
    (pos_receipt_cc_trans, pos_receipt_trip_summary, pos_receipt_ezpass, pos_receipt_tickets)
    by normalized hack license (`LTRIM(REGEXP_REPLACE(COALESCE(col, ''), '[^0-9]', '', 'g'), '0')`),
    joined to prioritized PosDriver rows (with deterministic `-int(norm_hack)` fallback).
    """
    if not receipt_ids:
        return {}
    result: dict[int, list[dict[str, Any]]] = {}
    try:
        with connection.cursor() as cur:
            cur.execute(
                """
                WITH shift_hacks AS (
                    SELECT DISTINCT
                        receipt_id,
                        LTRIM(REGEXP_REPLACE(COALESCE(dr_prof_lic, ''), '[^0-9]', '', 'g'), '0') AS norm_hack
                    FROM pos_mirror.pos_receipt_cc_trans
                    WHERE receipt_id = ANY(%s)
                      AND LTRIM(REGEXP_REPLACE(COALESCE(dr_prof_lic, ''), '[^0-9]', '', 'g'), '0') <> ''
                    UNION
                    SELECT DISTINCT
                        receipt_id,
                        LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') AS norm_hack
                    FROM pos_mirror.pos_receipt_trip_summary
                    WHERE receipt_id = ANY(%s)
                      AND LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') <> ''
                    UNION
                    SELECT DISTINCT
                        receipt_id,
                        LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') AS norm_hack
                    FROM pos_mirror.pos_receipt_ezpass
                    WHERE receipt_id = ANY(%s)
                      AND LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') <> ''
                    UNION
                    SELECT DISTINCT
                        receipt_id,
                        LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') AS norm_hack
                    FROM pos_mirror.pos_receipt_tickets
                    WHERE receipt_id = ANY(%s)
                      AND LTRIM(REGEXP_REPLACE(COALESCE(driver_lic, ''), '[^0-9]', '', 'g'), '0') <> ''
                ),
                best_drivers AS (
                    SELECT DISTINCT ON (LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0'))
                        LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0') AS norm_hack,
                        driver_id,
                        TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) AS full_name,
                        UPPER(TRIM(COALESCE(hack_license, ''))) AS hack_license
                    FROM pos_mirror.pos_drivers
                    WHERE LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0') <> ''
                    ORDER BY
                        LTRIM(REGEXP_REPLACE(COALESCE(hack_license, ''), '[^0-9]', '', 'g'), '0'),
                        CASE WHEN status_id = 0 THEN 0 WHEN status_id = 1 THEN 1 ELSE 2 END,
                        driver_id DESC
                )
                SELECT
                    s.receipt_id,
                    s.norm_hack,
                    bd.driver_id,
                    bd.full_name,
                    bd.hack_license
                FROM shift_hacks s
                LEFT JOIN best_drivers bd ON bd.norm_hack = s.norm_hack
                ORDER BY s.receipt_id, COALESCE(bd.full_name, s.norm_hack), s.norm_hack
                """,
                [receipt_ids, receipt_ids, receipt_ids, receipt_ids],
            )
            for rid, norm_hack, drv_id, full_name, raw_hack in cur.fetchall():
                rid_int = int(rid)
                nh = (norm_hack or "").strip()
                if not nh:
                    continue
                if primary_hack_by_rid.get(rid_int, "") and nh == primary_hack_by_rid[rid_int]:
                    continue
                resolved_id = int(drv_id) if drv_id is not None else -int(nh)
                if resolved_id == primary_id_by_rid.get(rid_int, 0):
                    continue
                result.setdefault(rid_int, []).append(
                    {
                        "driver_id": resolved_id,
                        "driver_name": (full_name or "").strip() or f"Driver (Hack {nh})",
                        "driver_hack": (raw_hack or nh).strip(),
                    }
                )
    except DatabaseError:
        return {}
    return result


@require_module_access("statements")
@require_GET
def statements_dashboard(request):
    """Paginated Weekly Driver & Medallion Statements Operations dashboard (<= 10 queries cold-cache)."""
    meta = _get_statement_dashboard_meta()
    cfg = meta["config"]
    kpis = meta["kpis"]

    q = (request.GET.get("q") or "").strip()
    date_from_raw = (request.GET.get("date_from") or "").strip()
    date_to_raw = (request.GET.get("date_to") or "").strip()
    recon_filter = (request.GET.get("recon") or "all").strip().upper()
    delivery_filter = (request.GET.get("delivery") or "all").strip().upper()

    date_from = _parse_iso_date(date_from_raw)
    date_to = _parse_iso_date(date_to_raw)

    qs = StatementRecord.objects.all()
    if date_from:
        qs = qs.filter(receipt_date__gte=date_from)
    if date_to:
        qs = qs.filter(receipt_date__lte=date_to)
    if recon_filter in (
        StatementRecord.ReconciliationStatus.MATCHED,
        StatementRecord.ReconciliationStatus.MISMATCH_HELD,
    ):
        qs = qs.filter(reconciliation_status=recon_filter)
    if q:
        q_filter = (
            Q(medallion_no__icontains=q)
            | Q(primary_driver_name__icontains=q)
            | Q(primary_driver_hack__icontains=q)
        )
        if q.isdigit():
            q_filter |= Q(receipt_id=int(q))
        qs = qs.filter(q_filter)

    if delivery_filter in (
        StatementDelivery.Status.SENT,
        StatementDelivery.Status.QUEUED,
        StatementDelivery.Status.FAILED,
        StatementDelivery.Status.SKIPPED_NO_EMAIL,
        StatementDelivery.Status.HELD_MISMATCH,
    ):
        qs = qs.filter(deliveries__status=delivery_filter).distinct()
    elif delivery_filter == "UNSENT":
        qs = qs.exclude(deliveries__status=StatementDelivery.Status.SENT).distinct()

    qs, sort_state = apply_table_sort(
        qs,
        request,
        {
            "receipt_id": "receipt_id",
            "date": "receipt_date",
            "medallion": "medallion_no",
            "driver": "primary_driver_name",
            "cc_earnings": "cc_earnings_total",
            "charges": "total_charges",
            "payment": "payment_amount",
            "status": "reconciliation_status",
        },
        default_sort="date",
        default_dir="desc",
    )

    qs = qs.prefetch_related(
        Prefetch(
            "deliveries",
            queryset=StatementDelivery.objects.order_by("recipient_role", "driver_name", "id"),
        )
    )

    raw_page = (request.GET.get("page") or "1").strip()
    try:
        page_num = max(1, int(raw_page))
    except ValueError:
        page_num = 1

    # Fast-path page 1: fetch 51 rows so single-page results skip a separate COUNT(*) query
    if page_num == 1:
        probe = list(qs[: DASHBOARD_PAGE_SIZE + 1])
        if len(probe) <= DASHBOARD_PAGE_SIZE:
            paginator = Paginator(probe, DASHBOARD_PAGE_SIZE)
            page_obj = paginator.get_page(1)
            page_records = probe
        else:
            paginator = Paginator(qs, DASHBOARD_PAGE_SIZE)
            page_obj = paginator.get_page(1)
            page_records = probe[:DASHBOARD_PAGE_SIZE]
    else:
        paginator = Paginator(qs, DASHBOARD_PAGE_SIZE)
        page_obj = paginator.get_page(page_num)
        page_records = list(page_obj.object_list)

    # Resolve any multi-driver secondary PDF preview buttons in 1 single bulk query (only if needed)
    multi_rids = [rec.receipt_id for rec in page_records if rec.driver_count > 1]
    primary_hack_by_rid = {rec.receipt_id: _norm_hack(rec.primary_driver_hack) for rec in page_records}
    primary_id_by_rid = {rec.receipt_id: int(rec.primary_driver_id) for rec in page_records}
    secondary_by_rid = (
        _load_secondary_drivers_for_receipts(multi_rids, primary_hack_by_rid, primary_id_by_rid)
        if multi_rids
        else {}
    )

    rows: list[dict[str, Any]] = []
    for rec in page_records:
        deliveries = list(rec.deliveries.all())
        primary_delivery = next(
            (d for d in deliveries if d.recipient_role == StatementDelivery.RecipientRole.PRIMARY),
            None,
        )
        sec_deliveries_by_drv = {
            int(d.driver_id): d
            for d in deliveries
            if d.recipient_role == StatementDelivery.RecipientRole.SECONDARY
        }
        sec_list: list[dict[str, Any]] = []
        seen_sec_ids: set[int] = set()
        for drv_id, deliv in sec_deliveries_by_drv.items():
            seen_sec_ids.add(drv_id)
            sec_list.append(
                {
                    "driver_id": drv_id,
                    "driver_name": deliv.driver_name or f"Driver #{drv_id}",
                    "driver_hack": deliv.driver_hack,
                    "delivery": deliv,
                }
            )
        for s_info in secondary_by_rid.get(rec.receipt_id, []):
            if s_info["driver_id"] not in seen_sec_ids:
                seen_sec_ids.add(s_info["driver_id"])
                sec_list.append(
                    {
                        "driver_id": s_info["driver_id"],
                        "driver_name": s_info["driver_name"],
                        "driver_hack": s_info["driver_hack"],
                        "delivery": None,
                    }
                )

        rows.append(
            {
                "record": rec,
                "primary_delivery": primary_delivery,
                "secondary_items": sec_list,
                "is_payout": rec.payment_amount < 0,
                "payout_abs": abs(rec.payment_amount),
                "ending_abs": abs(rec.ending_balance),
            }
        )

    filter_params: dict[str, str] = {}
    if q:
        filter_params["q"] = q
    if date_from_raw:
        filter_params["date_from"] = date_from_raw
    if date_to_raw:
        filter_params["date_to"] = date_to_raw
    if recon_filter != "ALL":
        filter_params["recon"] = recon_filter
    if delivery_filter != "ALL":
        filter_params["delivery"] = delivery_filter

    sort_params: dict[str, str] = {}
    if sort_state.get("sort"):
        sort_params["sort"] = sort_state["sort"]
        sort_params["dir"] = sort_state["dir"]

    return render(
        request,
        "statements/dashboard.html",
        {
            "config": cfg,
            "kpis": kpis,
            "rows": rows,
            "page_obj": page_obj,
            "sort_state": sort_state,
            "filter_qs": urlencode(filter_params),
            "sort_qs": urlencode(sort_params),
            "filters": {
                "q": q,
                "date_from": date_from_raw,
                "date_to": date_to_raw,
                "recon": recon_filter,
                "delivery": delivery_filter,
            },
            "can_edit": request.can_edit_module,
            "staff_email": (getattr(request.user, "email", "") or "").strip() or cfg.get("shadow_recipient_email", "kosta@qmltaxi.com"),
        },
    )


@require_module_access("statements")
@require_GET
def statement_pdf_preview(request, receipt_id: int, driver_id: int, role: str):
    """Compile and stream a Primary or Secondary Typst PDF in memory (READ_ONLY & EDIT allowed)."""
    norm_role = (role or "").strip().upper()
    if norm_role not in (
        StatementDelivery.RecipientRole.PRIMARY,
        StatementDelivery.RecipientRole.SECONDARY,
    ):
        raise Http404("Invalid statement role.")

    payload = build_statement_payload(receipt_id, driver_id=driver_id, role=norm_role)
    if payload is None:
        raise Http404(f"Statement #{receipt_id} not found in mirror.")

    pdf_bytes = render_statement_pdf(payload, role=norm_role)
    filename = statement_pdf_filename(payload, norm_role)
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"

    log_sensitive_access(
        request,
        module="statements",
        action=(
            "STATEMENT_PDF_DOWNLOAD"
            if disposition == "attachment"
            else "STATEMENT_PDF_PREVIEW"
        ),
        record_id=str(receipt_id),
        extra={
            "receipt_id": receipt_id,
            "driver_id": driver_id,
            "role": norm_role,
            "disposition": disposition,
            "filename": filename,
        },
    )

    resp = HttpResponse(pdf_bytes, content_type="application/pdf")
    resp["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@require_module_access("statements", require_edit=True)
@require_POST
def statement_send_test(request, receipt_id: int):
    """Send a `[TEST]` statement PDF email to the requesting staff user's email (EDIT only)."""
    stmt = get_object_or_404(StatementRecord, receipt_id=receipt_id)
    role = (request.POST.get("role") or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    if role not in (
        StatementDelivery.RecipientRole.PRIMARY,
        StatementDelivery.RecipientRole.SECONDARY,
    ):
        role = StatementDelivery.RecipientRole.PRIMARY
    raw_driver_id = (request.POST.get("driver_id") or "").strip()
    try:
        driver_id = int(raw_driver_id) if raw_driver_id else int(stmt.primary_driver_id)
    except ValueError:
        driver_id = int(stmt.primary_driver_id)

    cfg = StatementSettings.get_solo()
    to_email = (request.POST.get("to_email") or getattr(request.user, "email", "") or cfg.shadow_recipient_email).strip()
    res = send_test_statement_email(
        receipt_id=stmt.receipt_id,
        driver_id=driver_id,
        role=role,
        to_email=to_email,
        actor=request.user,
    )
    if res["success"]:
        messages.success(
            request,
            f"Sent [TEST] {role.title()} statement #{stmt.receipt_id} to {to_email}.",
        )
    else:
        messages.error(request, f"Test send failed: {res['error']}")
    return redirect("statements:dashboard")


@require_module_access("statements", require_edit=True)
@require_POST
def statement_send_delivery(request, receipt_id: int, driver_id: int, role: str):
    """Manually send or resend a Primary/Secondary statement email (EDIT only, AuditLog)."""
    stmt = get_object_or_404(StatementRecord, receipt_id=receipt_id)
    norm_role = (role or "").strip().upper()
    if norm_role not in (
        StatementDelivery.RecipientRole.PRIMARY,
        StatementDelivery.RecipientRole.SECONDARY,
    ):
        messages.error(request, "Invalid statement role.")
        return redirect("statements:dashboard")

    if stmt.reconciliation_status != StatementRecord.ReconciliationStatus.MATCHED:
        messages.error(
            request,
            f"Statement #{stmt.receipt_id} is HELD due to a reconciliation mismatch ({stmt.reconciliation_diff}). Fix in Bekman's and reconcile first.",
        )
        return redirect("statements:dashboard")

    res = send_or_resend_statement_delivery(
        statement=stmt,
        driver_id=driver_id,
        role=norm_role,
        actor=request.user,
    )
    if res["success"]:
        deliv = res["delivery"]
        shadow_tag = " [SHADOW]" if deliv.is_shadow else ""
        messages.success(
            request,
            f"Sent {norm_role.title()} statement #{stmt.receipt_id}{shadow_tag} to {deliv.recipient_email}.",
        )
    else:
        messages.error(request, f"Send failed for #{stmt.receipt_id}: {res['error']}")
    return redirect("statements:dashboard")


@require_module_access("statements", require_edit=True)
@require_POST
def statements_reconcile_now(request):
    """Manually trigger statement reconciliation against pos_mirror (EDIT only, AuditLog)."""
    res = reconcile_statements(send_mismatch_alerts=True)
    if res.get("skipped"):
        messages.warning(request, f"Reconciliation skipped: {res.get('reason')}")
    else:
        AuditLog.objects.create(
            actor=request.user,
            module="statements",
            record_id="reconcile_now",
            action="STATEMENTS_RECONCILED_MANUAL",
            diff_json={
                "processed": res.get("processed", 0),
                "created": res.get("created", 0),
                "updated": res.get("updated", 0),
                "matched": res.get("matched", 0),
                "held": res.get("held", 0),
            },
        )
        messages.success(
            request,
            f"Reconciled {res['processed']} statement(s): {res['matched']} matched, "
            f"{res['held']} held mismatch (+{res['created']} new / ~{res['updated']} updated).",
        )
    return redirect("statements:dashboard")


@admin_required
def statement_settings_view(request):
    """Admin-only configuration page for Weekly Statements (/ops/settings/statements/)."""
    cfg = StatementSettings.get_solo()
    if request.method == "POST":
        form = StatementSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="statements",
                    record_id="statement_settings",
                    action="STATEMENT_SETTINGS_UPDATED",
                    diff_json={
                        "shadow_mode_enabled": obj.shadow_mode_enabled,
                        "shadow_recipient_email": obj.shadow_recipient_email,
                        "auto_send_enabled": obj.auto_send_enabled,
                        "auto_send_hour_et": obj.auto_send_hour_et,
                        "auto_send_cutoff_date": (
                            obj.auto_send_cutoff_date.isoformat()
                            if obj.auto_send_cutoff_date
                            else None
                        ),
                        "send_secondary_statements": obj.send_secondary_statements,
                        "batch_size_per_tick": obj.batch_size_per_tick,
                    },
                )
            invalidate_statements_cache()
            messages.success(request, "Saved Weekly Statement settings.")
            return redirect("statements_settings:settings")
    else:
        form = StatementSettingsForm(instance=cfg)

    return render(
        request,
        "statements/settings.html",
        {
            "config": cfg,
            "form": form,
            "kpis": _get_statement_kpis(),
        },
    )


@admin_required
@require_POST
def statement_settings_run_dispatch(request):
    """Admin button: run the 3:00 PM ET auto-dispatch check immediately using live guards."""
    res = run_scheduled_statement_dispatch(actor=request.user)
    status = res.get("status", "UNKNOWN")
    msg = res.get("message", "")
    if status in ("SENT", "PARTIAL"):
        messages.success(request, f"Auto-dispatch check ({status}): {msg}")
    elif status == "FAILED":
        messages.error(request, f"Auto-dispatch check FAILED: {msg}")
    else:
        messages.info(request, f"Auto-dispatch check ({status}): {msg}")
    return redirect("statements_settings:settings")
