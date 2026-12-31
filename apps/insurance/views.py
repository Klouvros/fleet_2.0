import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import secrets
import uuid
import zipfile

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import (
    invalidate_csuite_cache,
    invalidate_insurance_cache,
    invalidate_ops_dashboard_cache,
)
from apps.core.models import AuditLog
from apps.core.modules import user_has_finance_access
from apps.core.pagination import paginate_items
from apps.core.permissions import admin_required, staff_required, user_is_ops_admin
from apps.core.security import log_sensitive_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_datetime
from apps.csuite.models import CsuiteSettings
from apps.insurance.forms import (
    AccidentRecordForm,
    DdcComplianceItemForm,
    DriverWatchListEntryForm,
    InsuranceBekmansKeywordsForm,
    InsuranceSettingsForm,
    LiabilityPolicyForm,
    MedallionSurchargeForm,
    NotApprovedDriverForm,
    WorkersCompPolicyForm,
)
from apps.insurance.importers import (
    ATIC_MAX_UPLOAD_BYTES,
    HEREFORD_MAX_UPLOAD_BYTES,
    import_accidents_file,
    import_atic_policy_data_report,
    import_hereford_policy_list_report,
    import_hereford_statement,
    preload_insurance_workbook,
    preload_wc_workbook,
)
from apps.insurance.models import (
    AccidentRecord,
    AticImportRun,
    DdcComplianceItem,
    DriverWatchListEntry,
    HerefordImportRun,
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    NotApprovedDriver,
    SurchargeReason,
    WcPaymentBatch,
    WorkersCompDueItem,
    WorkersCompPolicy,
    default_atic_tier1_statuses,
    default_atic_tier2_statuses,
    default_hereford_tier1_statuses,
    default_hereford_tier2_statuses,
    default_hereford_tier3_statuses,
    normalize_hack_license,
    normalize_medallion_excel,
)
from apps.insurance.permissions import (
    insurance_finance_access,
    insurance_finance_edit_required,
    insurance_ops_access,
    insurance_ops_edit_required,
    user_can_edit_insurance_finance,
    user_can_edit_insurance_ops,
    user_can_view_insurance_ops,
)
from apps.insurance.services import (
    _load_bekmans_insurance_maps,
    _split_surcharge_keywords,
    build_accidents_analytics,
    build_ddc_board,
    build_not_approved_board,
    build_peters_watch_list,
    build_surcharge_medallion_board,
    compute_liability_summary,
    compute_wc_summary,
    evaluate_wc_compliance,
    get_bekmans_accidents_sync_status,
    get_insurance_purge_counts,
    get_latest_atic_import_run,
    get_latest_hereford_import_run,
    get_medallion_drawer_context,
    parse_bekmans_surcharge_note,
    purge_insurance_data,
    recompute_atic_active_policies,
    recompute_hereford_active_policies,
    sync_accidents_from_bekmans,
)
from apps.insurance.wc_batches import (
    build_wc_batch_invoice_xlsx,
    rebuild_draft_wc_batches,
)

FINANCE_TABS = ("summary", "liability", "flagged", "wc", "settings")
WC_SUBS = ("policies", "allocation", "due")
OPS_TABS = ("surcharges", "ddc", "not_approved", "accidents", "watch_list", "peters_list")
ACCIDENT_SUBS = ("summary", "worst_drivers", "log")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _parse_iso_date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _sanitize_csv(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def _staged_upload_dir() -> Path:
    d = Path(settings.MEDIA_ROOT) / "tmp_insurance_uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ============================================================================
# 1. Finance-Gated Insurance Financials (/ops/finance/insurance/)
# ============================================================================

@insurance_finance_access
@require_GET
def finance_dashboard(request):
    """Finance-Gated Insurance Financials console (Summary, Liability, WC, Settings)."""
    tab = (request.GET.get("tab") or "summary").strip().lower()
    if tab not in FINANCE_TABS:
        tab = "summary"

    cfg = InsuranceSettings.get_solo()
    csuite_cfg = CsuiteSettings.get_solo()
    query = (request.GET.get("q") or "").strip()

    lease_type_filter = (request.GET.get("lease_type") or "").strip() if tab in ("liability", "flagged") else ""
    flag_filter = (request.GET.get("flag") or "").strip() if tab == "liability" else ""
    wc_sub = (request.GET.get("sub") or "policies").strip().lower()
    if wc_sub not in WC_SUBS:
        wc_sub = "policies"
    wc_filter = (request.GET.get("filter") or "all").strip().lower() if tab == "wc" else "all"

    liab_summary = compute_liability_summary(
        lease_type_filter=lease_type_filter,
        flag_filter=flag_filter,
        query=query if tab in ("liability", "flagged") else "",
    )
    wc_summary = compute_wc_summary(
        filter_mode=wc_filter,
        query=query if tab == "wc" else "",
    )

    combined_annual = (
        Decimal(liab_summary["total_annual_premium"]) + Decimal(wc_summary["total_wc_annual"])
    ).quantize(Decimal("0.01"))
    combined_net_annual = (
        Decimal(liab_summary["total_annual_net"]) + Decimal(wc_summary["total_wc_annual"])
    ).quantize(Decimal("0.01"))

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    flagged_pg = None
    if tab == "liability":
        liab_summary["rows"], sort_state = apply_table_sort(
            liab_summary["rows"],
            request,
            {
                "medallion": ("medallion_no", "derived_policy"),
                "insured": "insured_name",
                "lease_type": "lease_type",
                "annual": "annual_premium",
                "regular": "regular_rate",
                "surcharge": "carrier_surcharge_annual",
                "billed": "billed_weekly",
                "gap": "gap_annual",
            },
        )
    elif tab == "flagged":
        liab_summary["flagged_no_reason_rows"], sort_state = apply_table_sort(
            liab_summary["flagged_no_reason_rows"],
            request,
            {
                "medallion": ("medallion_no", "derived_policy"),
                "insured": "insured_name",
                "lease_type": "lease_type",
                "hire_date": "hire_date",
                "annual": "annual_premium",
                "regular": "regular_rate",
                "surcharge": "carrier_surcharge_annual",
                "billed": "billed_weekly",
            },
        )
        flagged_pg = paginate_items(liab_summary["flagged_no_reason_rows"], request, per_page=50)
    elif tab == "wc":
        if wc_sub == "allocation":
            wc_summary["allocation_rows"], sort_state = apply_table_sort(
                wc_summary["allocation_rows"],
                request,
                {
                    "medallion": "medallion_no",
                    "owner": "owner_name",
                    "lease_type": "lease_type",
                    "drivers": "active_driver_count",
                    "policy": "wc_policy_no",
                    "insured": "insured_name",
                    "price": "price_per_medallion",
                    "status": "wc_compliance_label",
                },
            )
        elif wc_sub == "due":
            wc_summary["due_rows"], sort_state = apply_table_sort(
                wc_summary["due_rows"],
                request,
                {
                    "policy": ("policy_number", "medallion_no"),
                    "insured": "insured_name",
                    "asof_due": "asof_due_amt",
                    "total_due": "pol_total_due",
                    "due_date": "computed_due_date",
                    "cancel": "can_date",
                },
            )
        else:
            wc_summary["policy_rows"], sort_state = apply_table_sort(
                wc_summary["policy_rows"],
                request,
                {
                    "policy": "policy_number",
                    "insured": "insured_name",
                    "pay_plan": "pay_plan",
                    "annual": "annual_premium",
                    "medallions": "linked_medallion_count",
                    "price": "price_per_medallion",
                },
            )

    context = {
        "active_tab": tab,
        "cfg": cfg,
        "csuite_cfg": csuite_cfg,
        "liab": liab_summary,
        "flagged_pg": flagged_pg,
        "wc": wc_summary,
        "wc_sub": wc_sub,
        "wc_filter": wc_filter,
        "lease_type_filter": lease_type_filter,
        "flag_filter": flag_filter,
        "query": query,
        "sort_state": sort_state,
        "combined_annual": combined_annual,
        "combined_net_annual": combined_net_annual,
        "can_edit": user_can_edit_insurance_finance(request.user),
        "can_approve_wc_exemption": bool(
            user_can_edit_insurance_finance(request.user)
            and user_is_ops_admin(request.user)
        ),
        "can_manage_surcharge_exemption": bool(
            user_can_edit_insurance_finance(request.user)
            and user_is_ops_admin(request.user)
        ),
        "is_superuser": bool(request.user.is_superuser),
        "can_view_ops_surcharges": user_can_view_insurance_ops(request.user),
        "latest_hereford_run": get_latest_hereford_import_run(),
        "latest_atic_run": get_latest_atic_import_run(),
    }
    if tab == "settings":
        context["settings_form"] = InsuranceSettingsForm(instance=cfg)

    return render(request, "insurance/finance_dashboard.html", context)


@insurance_finance_edit_required
def upload_statements_view(request):
    """
    1-Click Hereford Statement Uploader (Finance EDIT) + Superuser Full Workbook Preloaders
    (Insurance.xlsx & Workers Comp Policies.xlsx) with 2-step Dry-Run Preview -> Commit.
    """
    statement_preview = None
    workbook_preview = None
    staged_token = ""
    staged_filename = ""
    staged_mode = ""
    staged_stmt_type = "auto"
    staged_deactivate = False

    if request.method == "POST":
        action = (request.POST.get("action") or "statement_preview").strip().lower()

        # --- Superuser-only Workbook Preloaders ---
        if action in ("workbook_preview", "workbook_commit"):
            if not request.user.is_superuser:
                return HttpResponseForbidden("Only Superusers may run full workbook preloads.")

            wb_kind = (request.POST.get("workbook_kind") or "insurance_xlsx").strip().lower()
            if wb_kind not in ("insurance_xlsx", "wc_xlsx"):
                messages.error(request, "Invalid workbook type.")
                return redirect("insurance:upload_statements")

            if action == "workbook_commit":
                token = (request.POST.get("staged_token") or "").strip()
                if not token or token != request.session.get("ins_wb_staged_token", ""):
                    messages.error(request, "Workbook preview expired. Please upload again.")
                    return redirect("insurance:upload_statements")
                staged_path = _staged_upload_dir() / f"{token}.xlsx"
                if not staged_path.is_file():
                    messages.error(request, "Staged workbook file not found. Please upload again.")
                    return redirect("insurance:upload_statements")
                try:
                    if wb_kind == "insurance_xlsx":
                        res = preload_insurance_workbook(staged_path, dry_run=False, actor=request.user)
                        c = res["counts"]
                        messages.success(
                            request,
                            f"Preloaded Insurance.xlsx: {c['liability_policies']} Liability Policies, "
                            f"{c['medallion_links']} Medallion Links, {c['wc_due_items']} WC Due items, "
                            f"{c['surcharges']} Surcharges, {c['ddc_items']} DDC items, "
                            f"{c['not_approved_drivers']} Not Approved, {c['accidents']} Accidents, "
                            f"{c['peters_watch_list']} Watch List entries.",
                        )
                    else:
                        res = preload_wc_workbook(staged_path, dry_run=False, actor=request.user)
                        c = res["counts"]
                        messages.success(
                            request,
                            f"Preloaded Workers Comp Policies.xlsx: {c['wc_policies']} WC Policies, "
                            f"{c['fleet_links']} Fleet Links ({c['linked_medallions']} matched).",
                        )
                except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                    messages.error(request, f"Workbook preload failed: {exc}")
                    return redirect("insurance:upload_statements")
                finally:
                    staged_path.unlink(missing_ok=True)
                    request.session.pop("ins_wb_staged_token", None)
                return redirect(reverse("insurance:finance_dashboard") + "?tab=summary")

            uploaded = request.FILES.get("workbook_file")
            if not uploaded or not uploaded.name.lower().endswith(".xlsx"):
                messages.error(request, "Please select a .xlsx workbook file.")
                return redirect("insurance:upload_statements")
            token = uuid.uuid4().hex
            staged_path = _staged_upload_dir() / f"{token}.xlsx"
            with staged_path.open("wb") as out:
                for chunk in uploaded.chunks():
                    out.write(chunk)
            try:
                if wb_kind == "insurance_xlsx":
                    workbook_preview = preload_insurance_workbook(staged_path, dry_run=True, actor=request.user)
                else:
                    workbook_preview = preload_wc_workbook(staged_path, dry_run=True, actor=request.user)
                request.session["ins_wb_staged_token"] = token
                staged_token = token
                staged_filename = uploaded.name
                staged_mode = wb_kind
            except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                staged_path.unlink(missing_ok=True)
                messages.error(request, f"Could not preview workbook: {exc}")
                return redirect("insurance:upload_statements")

        # --- 1-Click Hereford Statement Uploader (Finance EDIT) ---
        elif action == "statement_commit":
            token = (request.POST.get("staged_token") or "").strip()
            ext = (request.POST.get("staged_ext") or ".csv").strip().lower()
            if ext not in (".csv", ".xlsx"):
                ext = ".csv"
            if not token or token != request.session.get("ins_stmt_staged_token", ""):
                messages.error(request, "Statement preview expired. Please upload again.")
                return redirect("insurance:upload_statements")
            staged_path = _staged_upload_dir() / f"{token}{ext}"
            if not staged_path.is_file():
                messages.error(request, "Staged statement file not found. Please upload again.")
                return redirect("insurance:upload_statements")
            stype = (request.POST.get("statement_type") or "auto").strip().lower()
            deact = (request.POST.get("deactivate_missing") or "").strip().lower() in ("1", "true", "on")
            orig_name = request.session.get("ins_stmt_staged_name", f"statement{ext}")
            try:
                res = import_hereford_statement(
                    staged_path,
                    orig_name,
                    statement_type=stype,
                    deactivate_missing=deact,
                    dry_run=False,
                    actor=request.user,
                )
                messages.success(
                    request,
                    f"Committed {res['statement_label']}: {res['parsed_count']} rows processed.",
                )
            except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                messages.error(request, f"Statement import failed: {exc}")
                return redirect("insurance:upload_statements")
            finally:
                staged_path.unlink(missing_ok=True)
                request.session.pop("ins_stmt_staged_token", None)
                request.session.pop("ins_stmt_staged_name", None)
            target_tab = (
                "liability"
                if res["statement_type"] == "liability"
                else ("wc&sub=due" if res["statement_type"] == "wc_due" else "wc")
            )
            return redirect(reverse("insurance:finance_dashboard") + f"?tab={target_tab}")

        else:
            uploaded = request.FILES.get("statement_file")
            if not uploaded:
                messages.error(request, "Please select a Hereford CSV or XLSX statement file.")
                return redirect("insurance:upload_statements")
            lower_name = uploaded.name.lower()
            if not (lower_name.endswith(".csv") or lower_name.endswith(".xlsx")):
                messages.error(request, "Only .csv and .xlsx files are supported.")
                return redirect("insurance:upload_statements")
            ext = ".xlsx" if lower_name.endswith(".xlsx") else ".csv"
            stype = (request.POST.get("statement_type") or "auto").strip().lower()
            deact = (request.POST.get("deactivate_missing") or "").strip().lower() in ("1", "true", "on")

            token = uuid.uuid4().hex
            staged_path = _staged_upload_dir() / f"{token}{ext}"
            with staged_path.open("wb") as out:
                for chunk in uploaded.chunks():
                    out.write(chunk)
            try:
                statement_preview = import_hereford_statement(
                    staged_path,
                    uploaded.name,
                    statement_type=stype,
                    deactivate_missing=deact,
                    dry_run=True,
                    actor=request.user,
                )
                request.session["ins_stmt_staged_token"] = token
                request.session["ins_stmt_staged_name"] = uploaded.name
                staged_token = token
                staged_filename = uploaded.name
                staged_stmt_type = statement_preview["statement_type"]
                staged_deactivate = deact
            except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                staged_path.unlink(missing_ok=True)
                messages.error(request, f"Could not parse statement: {exc}")
                return redirect("insurance:upload_statements")

    return render(
        request,
        "insurance/upload_statements.html",
        {
            "statement_preview": statement_preview,
            "workbook_preview": workbook_preview,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
            "staged_ext": ".xlsx" if staged_filename.lower().endswith(".xlsx") else ".csv",
            "staged_mode": staged_mode,
            "staged_stmt_type": staged_stmt_type,
            "staged_deactivate": staged_deactivate,
            "is_superuser": bool(request.user.is_superuser),
            "cfg": InsuranceSettings.get_solo(),
            "purge_counts": get_insurance_purge_counts() if request.user.is_superuser else {},
        },
    )


@insurance_finance_edit_required
@require_POST
def upload_atic_policy_data_view(request):
    """Manual Finance-Gated ATIC Policy_Data.xlsx uploader (Finance EDIT only; READ_ONLY -> 403)."""
    upload = request.FILES.get("atic_file") or request.FILES.get("file")
    next_tab = (request.POST.get("next_tab") or "liability").strip().lower()
    if next_tab not in FINANCE_TABS:
        next_tab = "liability"
    redirect_url = (
        reverse("insurance:upload_statements")
        if request.POST.get("from_upload_page") == "1"
        else reverse("insurance:finance_dashboard") + f"?tab={next_tab}"
    )

    if upload is None:
        messages.error(request, "Please select an ATIC Policy_Data.xlsx file to upload.")
        return redirect(redirect_url)
    if (getattr(upload, "size", 0) or 0) > ATIC_MAX_UPLOAD_BYTES:
        messages.error(request, "Uploaded ATIC workbook exceeds the 10 MB limit.")
        return redirect(redirect_url)

    try:
        res = import_atic_policy_data_report(
            upload,
            source_filename=upload.name or "Policy_Data.xlsx",
            actor=request.user,
            dry_run=False,
            source="MANUAL_UPLOAD",
        )
    except ValueError as exc:
        messages.error(request, f"ATIC Policy_Data import failed: {exc}")
        return redirect(redirect_url)

    unrec_note = (
        f" Unrecognized status(es): {', '.join(res['unrecognized_statuses'])}."
        if res.get("unrecognized_statuses")
        else ""
    )
    messages.success(
        request,
        f"Imported ATIC {res['filename']}: {res['rows_read']} rows read, "
        f"+{res['created']} created, {res['updated']} updated, "
        f"{res['in_force_count']} active ({res['matched_medallions']} matched, "
        f"{res['unmatched_in_force']} unmatched).{unrec_note}",
    )
    return redirect(reverse("insurance:finance_dashboard") + "?tab=liability")


@insurance_finance_edit_required
@require_POST
def purge_insurance_data_view(request):
    """Superuser-only pre-transition purge of Insurance & Surcharges tables (preserves InsuranceSettings)."""
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only Superusers may purge Insurance & Surcharges data.")

    confirm = (request.POST.get("confirm_phrase") or "").strip().upper()
    if confirm != "PURGE":
        messages.error(request, "Purge cancelled: type PURGE exactly to confirm.")
        return redirect("insurance:upload_statements")

    preserve_exemptions = (request.POST.get("preserve_exemptions") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    preserve_bekmans_accidents = (
        request.POST.get("preserve_bekmans_accidents") or ""
    ).strip().lower() in ("1", "true", "on", "yes")

    deleted = purge_insurance_data(
        preserve_exemptions=preserve_exemptions,
        preserve_bekmans_accidents=preserve_bekmans_accidents,
        actor=request.user,
    )
    messages.success(
        request,
        f"Purged Insurance & Surcharges data: {deleted['liability_policies']} Liability, "
        f"{deleted['wc_policies']} WC Policies, {deleted['wc_due_items']} WC Due, "
        f"{deleted['medallion_links']} Medallion Links, {deleted['surcharge_reasons']} Surcharge Reasons, "
        f"{deleted['surcharges']} Surcharges, {deleted['ddc_items']} DDC, "
        f"{deleted['not_approved_drivers']} Not Approved, {deleted['accidents']} Accidents, "
        f"{deleted['watch_list_entries']} Watch List. Insurance Settings were preserved.",
    )
    return redirect("insurance:upload_statements")


def _snapshot_insurance_settings(cfg: InsuranceSettings) -> dict:
    return {
        "base_rate_mod": str(cfg.base_rate_mod),
        "base_rate_dov": str(cfg.base_rate_dov),
        "base_rate_manager": str(cfg.base_rate_manager),
        "base_rate_wkly": str(cfg.base_rate_wkly),
        "base_rate_default": str(cfg.base_rate_default),
        "base_rate_mod_under_2yr": str(cfg.base_rate_mod_under_2yr),
        "base_rate_dov_under_2yr": str(cfg.base_rate_dov_under_2yr),
        "base_rate_manager_under_2yr": str(cfg.base_rate_manager_under_2yr),
        "base_rate_wkly_under_2yr": str(cfg.base_rate_wkly_under_2yr),
        "base_rate_default_under_2yr": str(cfg.base_rate_default_under_2yr),
        "broker_commission_pct": str(cfg.broker_commission_pct),
        "bekmans_surcharge_keywords": cfg.bekmans_surcharge_keywords,
        "surcharge_reason_options": cfg.surcharge_reason_options,
        "wc_excluded_managing_cos": cfg.wc_excluded_managing_cos,
        "wc_annual_payment_splits": cfg.wc_annual_payment_splits,
        "wc_batch_target_override": (
            str(cfg.wc_batch_target_override)
            if cfg.wc_batch_target_override is not None
            else None
        ),
        "hereford_tier1_statuses": cfg.get_hereford_tier_statuses(1),
        "hereford_tier2_statuses": cfg.get_hereford_tier_statuses(2),
        "hereford_tier3_statuses": cfg.get_hereford_tier_statuses(3),
        "atic_tier1_statuses": cfg.get_atic_tier_statuses(1),
        "atic_tier2_statuses": cfg.get_atic_tier_statuses(2),
    }


def _diff_insurance_settings(before: dict, after: dict) -> dict:
    changes: dict = {}
    for key, after_val in after.items():
        before_val = before.get(key)
        if before_val != after_val:
            changes[key] = {"before": before_val, "after": after_val}
    return {
        "before": before,
        "after": after,
        "changes": changes,
    }


def _hereford_tiers_changed(before: dict, after: dict) -> bool:
    return any(
        before.get(k) != after.get(k)
        for k in (
            "hereford_tier1_statuses",
            "hereford_tier2_statuses",
            "hereford_tier3_statuses",
        )
    )


def _atic_tiers_changed(before: dict, after: dict) -> bool:
    return any(
        before.get(k) != after.get(k)
        for k in (
            "atic_tier1_statuses",
            "atic_tier2_statuses",
        )
    )


def _reset_hereford_statuses_to_defaults(cfg: InsuranceSettings, actor) -> dict:
    before = _snapshot_insurance_settings(cfg)
    cfg.hereford_tier1_statuses = default_hereford_tier1_statuses()
    cfg.hereford_tier2_statuses = default_hereford_tier2_statuses()
    cfg.hereford_tier3_statuses = default_hereford_tier3_statuses()
    cfg.updated_by = actor
    with transaction.atomic():
        cfg.save(
            update_fields=[
                "hereford_tier1_statuses",
                "hereford_tier2_statuses",
                "hereford_tier3_statuses",
                "updated_by",
                "updated_at",
            ]
        )
        after = _snapshot_insurance_settings(cfg)
        AuditLog.objects.create(
            actor=actor,
            module="insurance_finance",
            record_id="insurance_settings",
            action="INSURANCE_HEREFORD_STATUSES_RESET",
            diff_json=_diff_insurance_settings(before, after),
        )
    recompute_res = recompute_hereford_active_policies(cfg=cfg, actor=actor)
    invalidate_insurance_cache()
    invalidate_csuite_cache()
    return recompute_res


def _reset_atic_statuses_to_defaults(cfg: InsuranceSettings, actor) -> dict:
    before = _snapshot_insurance_settings(cfg)
    cfg.atic_tier1_statuses = default_atic_tier1_statuses()
    cfg.atic_tier2_statuses = default_atic_tier2_statuses()
    cfg.updated_by = actor
    with transaction.atomic():
        cfg.save(
            update_fields=[
                "atic_tier1_statuses",
                "atic_tier2_statuses",
                "updated_by",
                "updated_at",
            ]
        )
        after = _snapshot_insurance_settings(cfg)
        AuditLog.objects.create(
            actor=actor,
            module="insurance_finance",
            record_id="insurance_settings",
            action="INSURANCE_ATIC_STATUSES_RESET",
            diff_json=_diff_insurance_settings(before, after),
        )
    recompute_res = recompute_atic_active_policies(cfg=cfg, actor=actor)
    invalidate_insurance_cache()
    invalidate_csuite_cache()
    return recompute_res


@insurance_finance_edit_required
@require_POST
def save_insurance_settings(request):
    cfg = InsuranceSettings.get_solo()
    action = (request.POST.get("action") or "save").strip().lower()
    if action == "reset_hereford_defaults":
        res = _reset_hereford_statuses_to_defaults(cfg, request.user)
        messages.success(
            request,
            "Reset Hereford status tiers to default and re-evaluated policies "
            f"(+{res['activated']} activated, {res['deactivated']} deactivated).",
        )
        return redirect(reverse("insurance:finance_dashboard") + "?tab=settings")
    if action == "reset_atic_defaults":
        res = _reset_atic_statuses_to_defaults(cfg, request.user)
        messages.success(
            request,
            "Reset ATIC status tiers to default and re-evaluated ATIC policies "
            f"(+{res['activated']} activated, {res['deactivated']} deactivated).",
        )
        return redirect(reverse("insurance:finance_dashboard") + "?tab=settings")

    before = _snapshot_insurance_settings(cfg)
    form = InsuranceSettingsForm(request.POST, instance=cfg)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            obj.save()
            after = _snapshot_insurance_settings(obj)
            AuditLog.objects.create(
                actor=request.user,
                module="insurance_finance",
                record_id="insurance_settings",
                action="INSURANCE_SETTINGS_UPDATED",
                diff_json=_diff_insurance_settings(before, after),
            )
        recompute_parts: list[str] = []
        if _hereford_tiers_changed(before, after):
            res = recompute_hereford_active_policies(cfg=obj, actor=request.user)
            recompute_parts.append(
                f"Re-evaluated Hereford policies (+{res['activated']} activated, "
                f"{res['deactivated']} deactivated)."
            )
        if _atic_tiers_changed(before, after):
            res_atic = recompute_atic_active_policies(cfg=obj, actor=request.user)
            recompute_parts.append(
                f"Re-evaluated ATIC policies (+{res_atic['activated']} activated, "
                f"{res_atic['deactivated']} deactivated)."
            )
        invalidate_insurance_cache()
        invalidate_csuite_cache()
        recompute_msg = (" " + " ".join(recompute_parts)) if recompute_parts else ""
        messages.success(
            request,
            f"Saved Insurance settings, carrier status rules & Bekman's keywords.{recompute_msg}",
        )
    else:
        first_err = next(iter(form.errors.values()))[0]
        messages.error(request, f"Could not save settings: {first_err}")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=settings")


@insurance_finance_edit_required
@require_POST
def toggle_csuite_insurance_link(request):
    """1-click toggle linking Live Liability Insurance or Live Workers' Comp to C-Suite P&L."""
    target = (request.POST.get("target") or "").strip().lower()
    if target not in ("liability", "wc"):
        messages.error(request, "Invalid link target.")
        return redirect(reverse("insurance:finance_dashboard") + "?tab=settings")

    csuite_cfg = CsuiteSettings.get_solo()
    field = "link_live_liability_insurance" if target == "liability" else "link_live_workers_comp"
    old_val = bool(getattr(csuite_cfg, field))
    new_val = not old_val
    setattr(csuite_cfg, field, new_val)
    csuite_cfg.updated_by = request.user
    with transaction.atomic():
        csuite_cfg.save(update_fields=[field, "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id="csuite_settings",
            action="INSURANCE_CSUITE_LINK_TOGGLED",
            diff_json={field: {"old": old_val, "new": new_val}},
        )

    lbl = "Liability Insurance" if target == "liability" else "Workers' Comp"
    state = "Linked Live to C-Suite" if new_val else "Unlinked (Using Static C-Suite Budget)"
    messages.success(request, f"{lbl}: {state}.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=settings")


@insurance_finance_edit_required
def liability_policy_create(request):
    return _finance_policy_form_view(
        request,
        form_class=LiabilityPolicyForm,
        title="Add Liability Policy",
        back_url=reverse("insurance:finance_dashboard") + "?tab=liability",
        audit_action="INSURANCE_LIABILITY_POLICY_CREATED",
        label_fn=lambda o: f"Liability Policy {o.derived_policy}",
    )


@insurance_finance_edit_required
def liability_policy_edit(request, pk: int):
    obj = get_object_or_404(LiabilityPolicy, pk=pk)
    return _finance_policy_form_view(
        request,
        form_class=LiabilityPolicyForm,
        instance=obj,
        title=f"Edit Liability Policy: {obj.derived_policy}",
        back_url=reverse("insurance:finance_dashboard") + "?tab=liability",
        audit_action="INSURANCE_LIABILITY_POLICY_UPDATED",
        label_fn=lambda o: f"Liability Policy {o.derived_policy}",
    )


@insurance_finance_edit_required
def wc_policy_create(request):
    return _finance_policy_form_view(
        request,
        form_class=WorkersCompPolicyForm,
        title="Add Workers' Comp Policy",
        back_url=reverse("insurance:finance_dashboard") + "?tab=wc&sub=policies",
        audit_action="INSURANCE_WC_POLICY_CREATED",
        label_fn=lambda o: f"WC Policy {o.policy_number}",
    )


@insurance_finance_edit_required
def wc_policy_edit(request, pk: int):
    obj = get_object_or_404(WorkersCompPolicy, pk=pk)
    return _finance_policy_form_view(
        request,
        form_class=WorkersCompPolicyForm,
        instance=obj,
        title=f"Edit WC Policy: {obj.policy_number}",
        back_url=reverse("insurance:finance_dashboard") + "?tab=wc&sub=policies",
        audit_action="INSURANCE_WC_POLICY_UPDATED",
        label_fn=lambda o: f"WC Policy {o.policy_number}",
    )


def _finance_policy_form_view(request, *, form_class, instance=None, title, back_url, audit_action, label_fn):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="insurance_finance",
                    record_id=str(obj.pk),
                    action=audit_action,
                    diff_json={"label": label_fn(obj)},
                )
            invalidate_insurance_cache()
            messages.success(request, f"Saved {label_fn(obj)}.")
            return redirect(back_url)
    else:
        form = form_class(instance=instance)

    return render(
        request,
        "insurance/policy_form.html",
        {
            "form": form,
            "form_title": title,
            "back_url": back_url,
            "is_edit": instance is not None,
        },
    )


@insurance_finance_edit_required
@require_POST
def wc_due_resolve(request, pk: int):
    item = get_object_or_404(WorkersCompDueItem, pk=pk)
    with transaction.atomic():
        item.is_resolved = True
        item.resolved_at = timezone.now()
        item.resolved_by = request.user
        item.save(update_fields=["is_resolved", "resolved_at", "resolved_by"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=str(item.pk),
            action="INSURANCE_WC_DUE_RESOLVED",
            diff_json={"policy_number": item.policy_number, "asof_due_amt": str(item.asof_due_amt)},
        )
    invalidate_insurance_cache()
    messages.success(request, f"Marked WC Due {item.policy_number} as Paid / Resolved.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_batches_rebuild(request):
    """Recalculate all DRAFT WC payment batches with optional target $ override and start pay date."""
    raw_target = (request.POST.get("target_amount") or "").strip().replace("$", "").replace(",", "")
    raw_start = (request.POST.get("start_pay_date") or "").strip()
    save_default = (request.POST.get("save_target_default") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    target_override = None
    if raw_target:
        try:
            target_override = Decimal(raw_target)
            if target_override <= Decimal("0.00"):
                messages.error(request, "Target batch amount must be greater than $0.00.")
                return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")
        except (InvalidOperation, ValueError):
            messages.error(request, "Invalid target batch amount.")
            return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")

    start_pay_date = _parse_iso_date(raw_start)
    if raw_start and start_pay_date is None:
        messages.error(request, "Invalid start pay date (expected YYYY-MM-DD).")
        return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")

    if save_default:
        cfg = InsuranceSettings.get_solo()
        cfg.wc_batch_target_override = target_override
        cfg.updated_by = request.user
        cfg.save(update_fields=["wc_batch_target_override", "updated_by", "updated_at"])

    res = rebuild_draft_wc_batches(
        start_pay_date=start_pay_date,
        target_override=target_override,
        actor=request.user,
    )
    plan = res["plan"]
    messages.success(
        request,
        f"Rebuilt WC payment batches (target ${plan['target_cap']:,.2f}, ±5%: ${plan['target_low']:,.0f}–${plan['target_high']:,.0f}): "
        f"{len(plan['asap_items'])} ASAP, {len(plan['scheduled_batches'])} semi-monthly batch(es), "
        f"{len(plan['deferred_items'])} deferred to next cycle, "
        f"{len(plan['fixed_weekly_items'])} fixed weekly, {len(plan['excluded_items'])} excluded.",
    )
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_due_item_update(request, pk: int):
    """Inline update of a WC Due item's medallion, due date override, pay amount, or batch assignment."""
    item = get_object_or_404(WorkersCompDueItem, pk=pk)
    raw_med = request.POST.get("medallion_no")
    raw_due = request.POST.get("due_date_override")
    raw_pay = request.POST.get("pay_amount_override")
    raw_batch_id = request.POST.get("batch_id")
    save_link = (request.POST.get("save_medallion_link") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    changes: dict = {}
    with transaction.atomic():
        if raw_med is not None:
            new_med = normalize_medallion_excel(raw_med)[:20]
            if new_med != item.medallion_no:
                changes["medallion_no"] = {"old": item.medallion_no, "new": new_med}
                item.medallion_no = new_med
                item.medallion_match_source = (
                    WorkersCompDueItem.MedallionMatchSource.MANUAL
                    if new_med
                    else WorkersCompDueItem.MedallionMatchSource.NONE
                )
            if save_link and new_med and "(" not in new_med:
                lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=new_med)
                lnk.wc_policy_no = item.policy_number
                lnk.save(update_fields=["wc_policy_no", "updated_at"])
                changes["medallion_link_saved"] = new_med

        if raw_due is not None:
            cleaned_due = raw_due.strip()
            if cleaned_due:
                parsed_due = _parse_iso_date(cleaned_due)
                if parsed_due is None:
                    messages.error(request, "Invalid due date format (expected YYYY-MM-DD).")
                    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")
                if parsed_due != item.due_date_override:
                    changes["due_date_override"] = {
                        "old": item.due_date_override.isoformat() if item.due_date_override else None,
                        "new": parsed_due.isoformat(),
                    }
                    item.due_date_override = parsed_due
            elif item.due_date_override is not None:
                changes["due_date_override"] = {
                    "old": item.due_date_override.isoformat(),
                    "new": None,
                }
                item.due_date_override = None

        if raw_pay is not None:
            cleaned_pay = raw_pay.strip().replace("$", "").replace(",", "")
            if cleaned_pay:
                try:
                    parsed_pay = Decimal(cleaned_pay)
                except (InvalidOperation, ValueError):
                    messages.error(request, "Invalid pay amount.")
                    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")
                if parsed_pay != item.pay_amount_override:
                    changes["pay_amount_override"] = {
                        "old": str(item.pay_amount_override) if item.pay_amount_override is not None else None,
                        "new": str(parsed_pay),
                    }
                    item.pay_amount_override = parsed_pay
            elif item.pay_amount_override is not None:
                changes["pay_amount_override"] = {
                    "old": str(item.pay_amount_override),
                    "new": None,
                }
                item.pay_amount_override = None

        if raw_batch_id is not None and raw_batch_id.strip().isdigit():
            target_batch = WcPaymentBatch.objects.filter(
                pk=int(raw_batch_id.strip()),
                status=WcPaymentBatch.Status.DRAFT,
            ).first()
            if target_batch is not None and target_batch.pk != item.batch_id:
                changes["batch_id"] = {"old": item.batch_id, "new": target_batch.pk}
                item.batch = target_batch
                item.is_excluded = target_batch.batch_type == WcPaymentBatch.BatchType.EXCLUDED

        item.save()
        if changes:
            AuditLog.objects.create(
                actor=request.user,
                module="insurance_finance",
                record_id=str(item.pk),
                action="INSURANCE_WC_DUE_UPDATED",
                diff_json={"policy_number": item.policy_number, **changes},
            )
    invalidate_insurance_cache()
    messages.success(request, f"Updated WC Due {item.policy_number}.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_due_item_exclude(request, pk: int):
    """Manually remove a non-QML or unwanted WC Due item from active payment batches."""
    item = get_object_or_404(WorkersCompDueItem, pk=pk)
    always_exclude = (request.POST.get("always_exclude_policy") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    reason = (request.POST.get("excluded_reason") or "").strip()[:160] or (
        "Excluded (Not QML — always ignore)" if always_exclude else "Removed manually (Not QML)"
    )

    with transaction.atomic():
        excl_batch, _ = WcPaymentBatch.objects.get_or_create(
            batch_type=WcPaymentBatch.BatchType.EXCLUDED,
            status=WcPaymentBatch.Status.DRAFT,
            defaults={
                "name": "Excluded / Non-QML",
                "sort_order": 990,
                "created_by": request.user,
            },
        )
        item.is_excluded = True
        item.excluded_reason = reason
        item.batch = excl_batch
        item.save(update_fields=["is_excluded", "excluded_reason", "batch"])

        if always_exclude:
            pol = WorkersCompPolicy.objects.filter(policy_number=item.policy_number).first()
            if pol is not None:
                pol.payment_schedule_mode = WorkersCompPolicy.PaymentScheduleMode.EXCLUDED
                pol.updated_by = request.user
                pol.save(update_fields=["payment_schedule_mode", "updated_by", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=str(item.pk),
            action="INSURANCE_WC_DUE_EXCLUDED",
            diff_json={
                "policy_number": item.policy_number,
                "reason": reason,
                "always_exclude_policy": always_exclude,
            },
        )
    invalidate_insurance_cache()
    messages.success(
        request,
        f"Removed {item.policy_number} ({item.insured_name or 'policy'}) from active payment batches"
        + (" and marked policy Always Excluded." if always_exclude else "."),
    )
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_due_item_restore(request, pk: int):
    """Restore a previously excluded WC Due item back into active payment planning."""
    item = get_object_or_404(WorkersCompDueItem, pk=pk)
    with transaction.atomic():
        item.is_excluded = False
        item.excluded_reason = ""
        item.batch = None
        item.save(update_fields=["is_excluded", "excluded_reason", "batch"])

        pol = WorkersCompPolicy.objects.filter(policy_number=item.policy_number).first()
        if pol is not None and pol.payment_schedule_mode == WorkersCompPolicy.PaymentScheduleMode.EXCLUDED:
            pol.payment_schedule_mode = WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL
            pol.updated_by = request.user
            pol.save(update_fields=["payment_schedule_mode", "updated_by", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=str(item.pk),
            action="INSURANCE_WC_DUE_RESTORED",
            diff_json={"policy_number": item.policy_number},
        )
    rebuild_draft_wc_batches(actor=request.user, write_audit=False)
    messages.success(request, f"Restored {item.policy_number} into active WC payment batches.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_batch_mark_paid(request, pk: int):
    """1-click resolve all unresolved items in a Draft WC payment batch and mark the batch PAID."""
    batch = get_object_or_404(WcPaymentBatch, pk=pk)
    now_ts = timezone.now()
    with transaction.atomic():
        open_items = list(batch.items.filter(is_resolved=False, is_excluded=False))
        resolved_count = len(open_items)
        total_paid = sum((it.effective_pay_amount for it in open_items), Decimal("0.00"))
        if open_items:
            WorkersCompDueItem.objects.filter(pk__in=[it.pk for it in open_items]).update(
                is_resolved=True,
                resolved_at=now_ts,
                resolved_by=request.user,
            )
        batch.status = WcPaymentBatch.Status.PAID
        batch.paid_at = now_ts
        batch.paid_by = request.user
        batch.save(update_fields=["status", "paid_at", "paid_by"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=str(batch.pk),
            action="INSURANCE_WC_BATCH_MARKED_PAID",
            diff_json={
                "batch_name": batch.name,
                "pay_date": batch.pay_date.isoformat() if batch.pay_date else None,
                "resolved_count": resolved_count,
                "total_paid": str(total_paid),
            },
        )
    invalidate_insurance_cache()
    messages.success(
        request,
        f"Marked '{batch.name}' Paid ({resolved_count} policies, ${total_paid:,.2f}).",
    )
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_edit_required
@require_POST
def wc_batch_update_date(request, pk: int):
    """Inline update of a Draft WC batch's pay date (and label)."""
    batch = get_object_or_404(WcPaymentBatch, pk=pk, status=WcPaymentBatch.Status.DRAFT)
    raw_date = (request.POST.get("pay_date") or "").strip()
    parsed = _parse_iso_date(raw_date)
    if parsed is None:
        messages.error(request, "Invalid batch pay date (expected YYYY-MM-DD).")
        return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")

    with transaction.atomic():
        old_dt = batch.pay_date
        batch.pay_date = parsed
        if batch.batch_type == WcPaymentBatch.BatchType.SCHEDULED and "—" in batch.name:
            prefix = batch.name.split("—", 1)[0].strip()
            batch.name = f"{prefix} — {parsed.strftime('%b %d, %Y')}"
        batch.save(update_fields=["pay_date", "name"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=str(batch.pk),
            action="INSURANCE_WC_BATCH_DATE_UPDATED",
            diff_json={
                "old_pay_date": old_dt.isoformat() if old_dt else None,
                "new_pay_date": parsed.isoformat(),
            },
        )
    invalidate_insurance_cache()
    messages.success(request, f"Updated batch pay date to {parsed.strftime('%b %d, %Y')}.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


@insurance_finance_access
@require_GET
def export_wc_batch_xlsx(request):
    """Download formatted Excel (.xlsx) WC Batch Invoice Schedule with text-safe Medallions."""
    wc = compute_wc_summary(
        filter_mode=(request.GET.get("filter") or "all").strip().lower(),
        query=(request.GET.get("q") or "").strip(),
    )
    xlsx_bytes = build_wc_batch_invoice_xlsx(wc["batch_board"])
    today_str = eastern_today().isoformat()
    filename = f"QML_WC_Batch_Invoice_{today_str}.xlsx"
    log_sensitive_access(
        request,
        module="insurance_finance",
        action="FINANCE_EXPORT",
        record_id="export_wc_batch_xlsx",
        extra={"filename": filename},
    )
    response = HttpResponse(
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@insurance_finance_edit_required
@require_POST
def wc_exemption_approve(request, medallion_no: str):
    """Admin + Finance Gate action approving MOD 1-driver Workers' Comp exemption."""
    if not user_is_ops_admin(request.user):
        return HttpResponseForbidden("Admin access is required to approve WC exemptions.")
    med = (medallion_no or "").strip().upper()
    notes = (request.POST.get("wc_exempt_notes") or "").strip()[:255]
    maps = _load_bekmans_insurance_maps()
    lease_type = maps.get("lease_type_by_med", {}).get(med, "")
    drivers = maps.get("drivers_by_med", {}).get(med, [])
    driver_count = len(drivers)

    comp = evaluate_wc_compliance(
        has_wc_policy=False,
        lease_type=lease_type,
        active_driver_count=driver_count,
        wc_exempt_approved=True,
    )
    if comp["is_violation"]:
        messages.error(
            request,
            f"Cannot approve MOD WC exemption for {med}: {comp['reason']}.",
        )
        return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=allocation")

    with transaction.atomic():
        lnk, _ = MedallionInsuranceLink.objects.get_or_create(
            medallion_no=med,
            defaults={
                "lease_type": lease_type,
                "source": MedallionInsuranceLink.Source.BEKMANS,
            },
        )
        lnk.wc_exempt_approved = True
        lnk.wc_exempt_approved_by = request.user
        lnk.wc_exempt_approved_at = timezone.now()
        if notes:
            lnk.wc_exempt_notes = notes
        if lease_type and not lnk.lease_type:
            lnk.lease_type = lease_type
        lnk.save()
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=med,
            action="INSURANCE_WC_EXEMPTION_APPROVED",
            diff_json={
                "medallion_no": med,
                "lease_type": lease_type,
                "active_driver_count": driver_count,
                "notes": lnk.wc_exempt_notes,
            },
        )
    invalidate_insurance_cache()
    invalidate_csuite_cache()
    invalidate_ops_dashboard_cache()
    messages.success(request, f"Approved MOD 1-driver Workers' Comp exemption for {med}.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=allocation")


@insurance_finance_edit_required
@require_POST
def wc_exemption_revoke(request, medallion_no: str):
    """Admin + Finance Gate action revoking MOD 1-driver Workers' Comp exemption."""
    if not user_is_ops_admin(request.user):
        return HttpResponseForbidden("Admin access is required to revoke WC exemptions.")
    med = (medallion_no or "").strip().upper()
    with transaction.atomic():
        lnk = MedallionInsuranceLink.objects.filter(medallion_no=med).first()
        if lnk is not None:
            old_approved = lnk.wc_exempt_approved
            lnk.wc_exempt_approved = False
            lnk.wc_exempt_approved_by = None
            lnk.wc_exempt_approved_at = None
            lnk.save(
                update_fields=[
                    "wc_exempt_approved",
                    "wc_exempt_approved_by",
                    "wc_exempt_approved_at",
                    "updated_at",
                ]
            )
            AuditLog.objects.create(
                actor=request.user,
                module="insurance_finance",
                record_id=med,
                action="INSURANCE_WC_EXEMPTION_REVOKED",
                diff_json={"medallion_no": med, "was_approved": old_approved},
            )
    invalidate_insurance_cache()
    invalidate_csuite_cache()
    invalidate_ops_dashboard_cache()
    messages.success(request, f"Revoked MOD Workers' Comp exemption for {med}.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=allocation")


@insurance_finance_access
@require_GET
def export_liability_csv(request):
    lease_type_filter = (request.GET.get("lease_type") or "").strip()
    flag_filter = (request.GET.get("flag") or "").strip()
    query = (request.GET.get("q") or "").strip()
    liab = compute_liability_summary(
        lease_type_filter=lease_type_filter, flag_filter=flag_filter, query=query
    )
    today_str = eastern_today().isoformat()
    filename = f"insurance_liability_policies_{today_str}.csv"
    log_sensitive_access(
        request,
        module="insurance_finance",
        action="FINANCE_EXPORT",
        record_id="export_liability_csv",
        extra={"filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Derived Policy",
            "Policy Number",
            "Medallion",
            "Policy Status",
            "Insured Name",
            "Lease Type",
            "Medallion Hire Date",
            "Longevity Tier",
            "Effective Date",
            "Annual Premium",
            "Regular Base Rate",
            "Carrier Surcharge / Yr",
            "Carrier Surcharge / Wk",
            "Billed QML / Wk",
            "Unrecovered Gap / Yr",
            "Active Surcharge Reasons",
            "Admin Exempt",
            "Flagged (No Reason)",
        ]
    )
    for r in liab["rows"]:
        reasons_str = "; ".join(sr.summary_text for sr in r.get("active_reasons", []))
        longevity_lbl = "Override" if r.get("is_rate_overridden") else ("2+ Yr Discount" if r.get("has_longevity") else "< 2 Yr Rate")
        prem_str = "Pending" if r.get("is_premium_pending") else f"{r['annual_premium']:.2f}"
        writer.writerow(
            [
                _sanitize_csv(r["derived_policy"]),
                _sanitize_csv(r["policy_number"]),
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r.get("status") or ""),
                _sanitize_csv(r["insured_name"]),
                _sanitize_csv(r["lease_type"]),
                r["hire_date"].isoformat() if r.get("hire_date") else "",
                longevity_lbl,
                r["effective_date"].isoformat() if r["effective_date"] else "",
                prem_str,
                f"{r['regular_rate']:.2f}",
                f"{r['carrier_surcharge_annual']:.2f}",
                f"{r['carrier_surcharge_weekly']:.2f}",
                f"{r['billed_weekly']:.2f}",
                f"{r['gap_annual']:.2f}",
                _sanitize_csv(reasons_str),
                "Yes" if r.get("surcharge_exempt") else "No",
                "Yes" if r.get("surcharged_no_reason") else "No",
            ]
        )
    return response


@insurance_finance_access
@require_GET
def export_flagged_liability_csv(request):
    lease_type_filter = (request.GET.get("lease_type") or "").strip()
    query = (request.GET.get("q") or "").strip()
    liab = compute_liability_summary(
        lease_type_filter=lease_type_filter,
        query=query,
    )
    today_str = eastern_today().isoformat()
    filename = f"insurance_flagged_no_reason_{today_str}.csv"
    log_sensitive_access(
        request,
        module="insurance_finance",
        action="FINANCE_EXPORT",
        record_id="export_flagged_liability_csv",
        extra={"filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Derived Policy",
            "Policy Number",
            "Medallion",
            "Insured Name",
            "Lease Type",
            "Medallion Hire Date",
            "Longevity Tier",
            "Effective Date",
            "Current Drivers (Bekman's)",
            "Annual Premium",
            "Regular Base Rate",
            "Carrier Surcharge / Yr",
            "Carrier Surcharge / Wk",
            "Bekman's Billed / Wk",
        ]
    )
    for r in liab["flagged_no_reason_rows"]:
        drv_str = "; ".join(f"{d['name']} ({d['hack']}) [{d['role']}]" for d in r.get("drivers", []))
        longevity_lbl = "Override" if r.get("is_rate_overridden") else ("2+ Yr Discount" if r.get("has_longevity") else "< 2 Yr Rate")
        writer.writerow(
            [
                _sanitize_csv(r["derived_policy"]),
                _sanitize_csv(r["policy_number"]),
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r["insured_name"]),
                _sanitize_csv(r["lease_type"]),
                r["hire_date"].isoformat() if r.get("hire_date") else "",
                longevity_lbl,
                r["effective_date"].isoformat() if r["effective_date"] else "",
                _sanitize_csv(drv_str),
                "Pending" if r.get("is_premium_pending") else f"{r['annual_premium']:.2f}",
                f"{r['regular_rate']:.2f}",
                f"{r['carrier_surcharge_annual']:.2f}",
                f"{r['carrier_surcharge_weekly']:.2f}",
                f"{r['billed_weekly']:.2f}",
            ]
        )
    return response


@insurance_finance_edit_required
@require_POST
def finance_medallion_exemption_toggle(request, medallion_no: str):
    """Finance Gate + Admin action to grant/revoke Surcharge Admin Exemption directly from Flagged Analysis."""
    if not user_is_ops_admin(request.user):
        return HttpResponseForbidden("Admin access is required to manage surcharge exemptions.")

    med = (medallion_no or "").strip().upper()[:20]
    action = (request.POST.get("action") or "grant").strip().lower()
    exempt_note = (request.POST.get("surcharge_exempt_note") or "").strip()[:255]
    now = timezone.now()

    with transaction.atomic():
        lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=med)
        old_exempt = bool(lnk.surcharge_exempt)
        old_note = lnk.surcharge_exempt_note
        if action == "grant":
            new_exempt = True
        elif action == "revoke":
            new_exempt = False
        else:
            new_exempt = not old_exempt

        lnk.surcharge_exempt = new_exempt
        if new_exempt:
            lnk.surcharge_exempt_note = exempt_note
            lnk.surcharge_exempt_by = request.user
            lnk.surcharge_exempt_at = now
        else:
            lnk.surcharge_exempt_note = ""
            lnk.surcharge_exempt_by = None
            lnk.surcharge_exempt_at = None
        lnk.save(
            update_fields=[
                "surcharge_exempt",
                "surcharge_exempt_note",
                "surcharge_exempt_by",
                "surcharge_exempt_at",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_finance",
            record_id=med,
            action="INSURANCE_SURCHARGE_EXEMPTION_UPDATED",
            diff_json={
                "medallion_no": med,
                "surcharge_exempt": {"old": old_exempt, "new": new_exempt},
                "surcharge_exempt_note": {"old": old_note, "new": lnk.surcharge_exempt_note},
            },
        )
    invalidate_insurance_cache()

    if new_exempt:
        messages.success(request, f"Marked medallion {med} as Admin Exempt (removed from Flagged Analysis).")
    else:
        messages.success(request, f"Removed Admin Exemption from medallion {med}.")

    next_tab = (request.POST.get("next_tab") or "flagged").strip().lower()
    if next_tab not in FINANCE_TABS:
        next_tab = "flagged"
    url = reverse("insurance:finance_dashboard") + f"?tab={next_tab}"
    next_lt = (request.POST.get("next_lease_type") or "").strip()
    next_q = (request.POST.get("next_q") or "").strip()
    if next_lt:
        url += f"&lease_type={next_lt}"
    if next_q:
        url += f"&q={next_q}"
    return redirect(url)


@insurance_finance_access
@require_GET
def export_wc_csv(request):
    sub = (request.GET.get("sub") or "policies").strip().lower()
    wc = compute_wc_summary(
        filter_mode=(request.GET.get("filter") or "all").strip().lower(),
        query=(request.GET.get("q") or "").strip(),
    )
    today_str = eastern_today().isoformat()
    filename = f"insurance_wc_{sub}_{today_str}.csv"
    log_sensitive_access(
        request,
        module="insurance_finance",
        action="FINANCE_EXPORT",
        record_id="export_wc_csv",
        extra={"sub": sub, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    if sub == "allocation":
        writer.writerow(["Medallion", "Owner", "Lease Type", "Active Drivers", "WC Policy", "Insured Name", "Price / Medallion / Yr", "Status", "Notes"])
        for r in wc["allocation_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["owner_name"]),
                    _sanitize_csv(r["lease_type"]),
                    str(r.get("active_driver_count", 0)),
                    _sanitize_csv(r["wc_policy_no"]),
                    _sanitize_csv(r["insured_name"]),
                    f"{r['price_per_medallion']:.2f}",
                    _sanitize_csv(r.get("wc_compliance_label", "Missing WC" if r["is_missing"] else "Covered")),
                    _sanitize_csv(r.get("wc_compliance_reason", "")),
                ]
            )
    elif sub == "due":
        writer.writerow(["Policy", "Medallion", "Insured Name", "Pay Plan", "Eff Date", "Pol Annual", "Paid Amt", "ASOF Due", "Can Date", "Can Pend", "Computed Due Date"])
        for r in wc["due_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["policy_number"]),
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["insured_name"]),
                    _sanitize_csv(r["pay_plan"]),
                    r["eff_date"].isoformat() if r["eff_date"] else "",
                    f"{r['pol_annual']:.2f}",
                    f"{r['paid_amt']:.2f}",
                    f"{r['asof_due_amt']:.2f}",
                    r["can_date"].isoformat() if r["can_date"] else "",
                    _sanitize_csv(r["can_pend"]),
                    r["computed_due_date"].isoformat() if r["computed_due_date"] else "",
                ]
            )
    else:
        writer.writerow(["Policy Number", "Insured Name", "Pay Plan", "Annual Premium", "Linked Medallions", "Price / Medallion"])
        for r in wc["policy_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["policy_number"]),
                    _sanitize_csv(r["insured_name"]),
                    _sanitize_csv(r["pay_plan"]),
                    f"{r['annual_premium']:.2f}",
                    r["linked_medallion_count"],
                    f"{r['price_per_medallion']:.2f}",
                ]
            )
    return response


# ============================================================================
# 2. Operations-Safe Insurance & Surcharges (/ops/insurance/)
#    NEVER exposes broker commission %, fleet liability cost, or WC spend.
# ============================================================================

def _resolve_accident_date_range(request) -> tuple[str, date | None, date | None]:
    preset = (request.GET.get("range") or "all").strip().lower()
    today = eastern_today()
    date_from = _parse_iso_date(request.GET.get("date_from"))
    date_to = _parse_iso_date(request.GET.get("date_to"))
    if date_from or date_to:
        return "custom", date_from, date_to
    if preset == "90d":
        return "90d", today - timedelta(days=90), today
    if preset == "12m":
        return "12m", today - timedelta(days=365), today
    if preset == "ytd":
        return "ytd", date(today.year, 1, 1), today
    return "all", None, None


@insurance_ops_access
@require_GET
def ops_dashboard(request):
    """Unified 5-tab Insurance & Surcharges Operations console (Zero Finance secrets)."""
    tab = (request.GET.get("tab") or "surcharges").strip().lower()
    if tab not in OPS_TABS:
        tab = "surcharges"
    if tab == "peters_list":
        tab = "watch_list"

    query = (request.GET.get("q") or "").strip()
    can_edit = user_can_edit_insurance_ops(request.user)
    is_ops_admin = bool(can_edit and user_is_ops_admin(request.user))
    context: dict = {
        "active_tab": tab,
        "query": query,
        "can_edit": can_edit,
        "is_ops_admin": is_ops_admin,
        "reason_choices": MedallionSurcharge.REASON_CHOICES,
    }

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    if tab == "surcharges":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        lease_type_filter = (request.GET.get("lease_type") or "").strip()
        board = build_surcharge_medallion_board(
            filter_mode=filter_mode,
            lease_type_filter=lease_type_filter,
            query=query,
        )
        board["rows"], sort_state = apply_table_sort(
            board["rows"],
            request,
            {
                "medallion": ("medallion_no", "derived_liability_policy"),
                "insured": "insured_name",
                "lease_type": "lease_type",
                "hire_date": "hire_date",
                "annual": "annual_premium",
                "regular": "regular_rate",
                "carrier": "carrier_surcharge_annual",
                "qml": "qml_weekly",
                "bekmans": "bekmans_weekly",
                "gap": "gap_annual",
                "cross_check": "cross_check_status",
            },
        )
        context["board"] = board
        context["lease_type_filter"] = board.get("lease_type_filter", "")
        context["surcharges_pg"] = paginate_items(board["rows"], request, per_page=50)
    elif tab == "ddc":
        filter_mode = (request.GET.get("filter") or "open").strip().lower()
        ddc_board = build_ddc_board(filter_mode=filter_mode, q=query)
        ddc_board["rows"], sort_state = apply_table_sort(
            ddc_board["rows"],
            request,
            {
                "driver": "driver_name",
                "medallion": "medallion_no",
                "status": "status_label",
                "last_contact": "last_contacted_date",
            },
        )
        context["ddc"] = ddc_board
    elif tab == "not_approved":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        na_board = build_not_approved_board(filter_mode=filter_mode, q=query)
        na_board["rows"], sort_state = apply_table_sort(
            na_board["rows"],
            request,
            {
                "driver": "driver_name",
                "medallion": ("live_medallion", "medallion_no"),
                "declined_date": "declined_date",
                "disposition": "disposition_label",
            },
        )
        context["not_approved"] = na_board
    elif tab == "accidents":
        acc_sub = (request.GET.get("sub") or "summary").strip().lower()
        if acc_sub not in ACCIDENT_SUBS:
            acc_sub = "summary"
        range_preset, date_from, date_to = _resolve_accident_date_range(request)
        status_f = (request.GET.get("status") or "").strip().upper()
        claim_against_us_f = (request.GET.get("claim_against_us") or "").strip().lower()
        if claim_against_us_f not in ("yes", "no"):
            claim_against_us_f = ""
        lease_f = (request.GET.get("lease_type") or "").strip()
        role_f = (request.GET.get("role") or "").strip()
        cause_f = (request.GET.get("cause") or "").strip()
        raw_page = (request.GET.get("page") or "1").strip()
        page_num = int(raw_page) if raw_page.isdigit() else 1
        acc_log_sorts = {
            "date": "accident_datetime",
            "medallion": "medallion_no",
            "driver": "driver_name",
            "status": "accident_status",
            "incident": "incident_type",
            "lease": ("lease_type", "driver_role"),
        }
        accidents_data = build_accidents_analytics(
            date_from=date_from,
            date_to=date_to,
            status_filter=status_f,
            claim_against_us_filter=claim_against_us_f,
            lease_filter=lease_f,
            role_filter=role_f,
            cause_filter=cause_f,
            q=query,
            page_number=page_num,
            log_sort_fn=(
                (lambda qs: apply_table_sort(qs, request, acc_log_sorts))
                if acc_sub == "log"
                else None
            ),
        )
        if acc_sub == "worst_drivers":
            accidents_data["worst_drivers"], sort_state = apply_table_sort(
                accidents_data["worst_drivers"],
                request,
                {
                    "driver": "driver_name",
                    "medallion": "current_medallion",
                    "total": "total_accidents",
                    "claims": "claims",
                    "claims_against_us": "claims_against_us",
                    "last_accident": "last_accident_date",
                },
            )
        elif acc_sub == "log":
            sort_state = accidents_data.get("log_sort_state", sort_state)
        context.update(
            {
                "acc_sub": acc_sub,
                "range_preset": range_preset,
                "date_from_str": date_from.isoformat() if date_from else "",
                "date_to_str": date_to.isoformat() if date_to else "",
                "status_filter": status_f,
                "claim_against_us_filter": claim_against_us_f,
                "lease_filter": lease_f,
                "role_filter": role_f,
                "cause_filter": cause_f,
                "accident_status_choices": AccidentRecord.AccidentStatus.choices,
                "bekmans_sync_status": get_bekmans_accidents_sync_status(),
                "accidents": accidents_data,
            }
        )
    elif tab == "watch_list":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        peters_board = build_peters_watch_list(filter_mode=filter_mode, q=query)
        peters_board["rows"], sort_state = apply_table_sort(
            peters_board["rows"],
            request,
            {
                "driver": "driver_name",
                "medallion": "current_medallion",
                "total": "total_accidents",
                "new_accidents": "new_accidents",
                "status": "is_active_in_fleet",
            },
        )
        context["peters"] = peters_board
    context["sort_state"] = sort_state

    return render(request, "insurance/ops_dashboard.html", context)


def _find_surcharge_board_row(medallion_no: str) -> tuple[dict | None, dict]:
    board = build_surcharge_medallion_board(filter_mode="all", query="")
    row = next((r for r in board["rows"] if r["medallion_no"] == medallion_no), None)
    return row, board


def _resolve_reason_target_from_post(request, medallion_no: str) -> tuple[str, str, str, str | None]:
    """
    Parse target selection from POST (`target` = "MEDALLION" or "DRIVER:<hack>",
    or explicit `scope` + `driver_hack`/`driver_name`).
    Returns `(scope, driver_hack, driver_name, error_msg)`.
    """
    raw_target = (request.POST.get("target") or "").strip()
    if raw_target:
        if raw_target.upper() == "MEDALLION":
            return SurchargeReason.Scope.MEDALLION, "", "", None
        if raw_target.upper().startswith("DRIVER:"):
            hack = normalize_hack_license(raw_target.split(":", 1)[1])
            scope = SurchargeReason.Scope.DRIVER
        else:
            hack = normalize_hack_license(raw_target)
            scope = SurchargeReason.Scope.DRIVER
    else:
        raw_scope = (request.POST.get("scope") or SurchargeReason.Scope.MEDALLION).strip().upper()
        if raw_scope != SurchargeReason.Scope.DRIVER:
            return SurchargeReason.Scope.MEDALLION, "", "", None
        scope = SurchargeReason.Scope.DRIVER
        hack = normalize_hack_license(request.POST.get("driver_hack"))

    if not hack:
        return scope, "", "", "Select a specific active driver or choose Medallion-Level."

    maps = _load_bekmans_insurance_maps()
    drivers_on_med = maps.get("drivers_by_med", {}).get(medallion_no, [])
    driver_name = (request.POST.get("driver_name") or "").strip()[:150]
    matched = next(
        (d for d in drivers_on_med if normalize_hack_license(d.get("hack")) == hack),
        None,
    )
    if matched is not None:
        driver_name = (matched.get("name") or driver_name or hack)[:150]
    elif maps.get("has_live_mirror"):
        return scope, hack, driver_name, f"Driver ({hack}) is not currently active on medallion {medallion_no}."

    return SurchargeReason.Scope.DRIVER, hack, driver_name, None


def _render_surcharge_row_htmx_or_redirect(
    request,
    medallion_no: str,
    *,
    saved_reason: bool = False,
    saved_note: bool = False,
    saved_exemption: bool = False,
    error_message: str = "",
):
    next_filter = (request.POST.get("next_filter") or "all").strip().lower()
    next_lease_type = (request.POST.get("next_lease_type") or "").strip()
    next_q = (request.POST.get("next_q") or "").strip()
    from_drawer = (request.POST.get("from_drawer") or "").strip().lower() in ("1", "true", "yes")

    if request.headers.get("HX-Request") == "true":
        row, board = _find_surcharge_board_row(medallion_no)
        board["filter_mode"] = next_filter
        board["lease_type_filter"] = next_lease_type
        if from_drawer:
            ctx = get_medallion_drawer_context(medallion_no)
            ctx["board"]["filter_mode"] = next_filter
            ctx["board"]["lease_type_filter"] = next_lease_type
            ctx.update(
                {
                    "query": next_q,
                    "lease_type_filter": next_lease_type,
                    "can_edit": True,
                    "is_ops_admin": user_is_ops_admin(request.user),
                    "saved_reason": saved_reason,
                    "saved_note": saved_note,
                    "saved_exemption": saved_exemption,
                    "drawer_error": error_message,
                    "has_table_row": row is not None,
                }
            )
            return render(request, "insurance/_surcharge_drawer_with_oob.html", ctx)
        if row is not None:
            tpl = (
                "insurance/_surcharge_row.html"
                if (saved_note and not saved_reason and not saved_exemption)
                else "insurance/_surcharge_row_with_kpis.html"
            )
            return render(
                request,
                tpl,
                {
                    "row": row,
                    "board": board,
                    "query": next_q,
                    "lease_type_filter": next_lease_type,
                    "can_edit": True,
                    "is_ops_admin": user_is_ops_admin(request.user),
                    "saved_reason": saved_reason,
                    "saved_note": saved_note,
                },
            )

    url = reverse("insurance:ops_dashboard") + f"?tab=surcharges&filter={next_filter}"
    if next_lease_type:
        url += f"&lease_type={next_lease_type}"
    if next_q:
        url += f"&q={next_q}"
    return redirect(url)


@insurance_ops_edit_required
@require_POST
def surcharge_reason_create(request, medallion_no: str):
    """Add an editable driver-scoped or medallion-level surcharge reason (insurance_ops EDIT)."""
    med = (medallion_no or "").strip().upper()[:20]
    scope, driver_hack, driver_name, target_err = _resolve_reason_target_from_post(request, med)
    reason_label = (request.POST.get("reason_label") or "").strip()[:120]
    custom_reason = (request.POST.get("custom_reason") or "").strip()[:120]
    if custom_reason and (not reason_label or reason_label.upper() == "OTHER"):
        reason_label = custom_reason
    reason_note = (request.POST.get("reason_note") or "").strip()[:255]

    if target_err:
        if request.headers.get("HX-Request") != "true":
            messages.error(request, target_err)
        return _render_surcharge_row_htmx_or_redirect(request, med, error_message=target_err)
    if not reason_label:
        err_msg = "Please select or enter a surcharge reason."
        if request.headers.get("HX-Request") != "true":
            messages.error(request, err_msg)
        return _render_surcharge_row_htmx_or_redirect(request, med, error_message=err_msg)

    with transaction.atomic():
        obj = SurchargeReason.objects.create(
            medallion_no=med,
            scope=scope,
            driver_hack=driver_hack,
            driver_name=driver_name,
            reason_label=reason_label,
            reason_note=reason_note,
            is_active=True,
            created_by=request.user,
            updated_by=request.user,
        )
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_SURCHARGE_REASON_CREATED",
            diff_json={
                "medallion_no": obj.medallion_no,
                "scope": obj.scope,
                "driver_hack": obj.driver_hack,
                "driver_name": obj.driver_name,
                "reason_label": obj.reason_label,
                "reason_note": obj.reason_note,
            },
        )
    invalidate_insurance_cache()
    if request.headers.get("HX-Request") != "true":
        messages.success(request, f"Added surcharge reason on {med} ({obj.target_label}: {obj.reason_label}).")
    return _render_surcharge_row_htmx_or_redirect(request, med, saved_reason=True)


@insurance_ops_edit_required
@require_POST
def surcharge_reason_update(request, pk: int):
    """Edit an existing active surcharge reason's scope/driver, reason label, or note."""
    obj = get_object_or_404(SurchargeReason, pk=pk)
    med = obj.medallion_no.upper()
    scope, driver_hack, driver_name, target_err = _resolve_reason_target_from_post(request, med)
    reason_label = (request.POST.get("reason_label") or "").strip()[:120]
    custom_reason = (request.POST.get("custom_reason") or "").strip()[:120]
    if custom_reason and (not reason_label or reason_label.upper() == "OTHER"):
        reason_label = custom_reason
    reason_note = (request.POST.get("reason_note") or "").strip()[:255]

    if target_err:
        if request.headers.get("HX-Request") != "true":
            messages.error(request, target_err)
        return _render_surcharge_row_htmx_or_redirect(request, med, error_message=target_err)
    if not reason_label:
        err_msg = "Please select or enter a surcharge reason."
        if request.headers.get("HX-Request") != "true":
            messages.error(request, err_msg)
        return _render_surcharge_row_htmx_or_redirect(request, med, error_message=err_msg)

    old_snapshot = {
        "scope": obj.scope,
        "driver_hack": obj.driver_hack,
        "reason_label": obj.reason_label,
        "reason_note": obj.reason_note,
    }
    with transaction.atomic():
        obj.scope = scope
        obj.driver_hack = driver_hack
        obj.driver_name = driver_name
        obj.reason_label = reason_label
        obj.reason_note = reason_note
        obj.updated_by = request.user
        obj.save()
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_SURCHARGE_REASON_UPDATED",
            diff_json={
                "medallion_no": obj.medallion_no,
                "old": old_snapshot,
                "new": {
                    "scope": obj.scope,
                    "driver_hack": obj.driver_hack,
                    "reason_label": obj.reason_label,
                    "reason_note": obj.reason_note,
                },
            },
        )
    invalidate_insurance_cache()
    if request.headers.get("HX-Request") != "true":
        messages.success(request, f"Updated surcharge reason on {med}.")
    return _render_surcharge_row_htmx_or_redirect(request, med, saved_reason=True)


@insurance_ops_edit_required
@require_POST
def surcharge_reason_remove(request, pk: int):
    """Deactivate/remove a surcharge reason from a medallion."""
    obj = get_object_or_404(SurchargeReason, pk=pk)
    med = obj.medallion_no.upper()
    with transaction.atomic():
        obj.is_active = False
        obj.ended_at = timezone.now()
        obj.ended_reason = "Removed by staff"
        obj.updated_by = request.user
        obj.save(update_fields=["is_active", "ended_at", "ended_reason", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_SURCHARGE_REASON_REMOVED",
            diff_json={
                "medallion_no": med,
                "scope": obj.scope,
                "driver_hack": obj.driver_hack,
                "reason_label": obj.reason_label,
            },
        )
    invalidate_insurance_cache()
    if request.headers.get("HX-Request") != "true":
        messages.success(request, f"Removed surcharge reason on {med}.")
    return _render_surcharge_row_htmx_or_redirect(request, med)


@insurance_ops_edit_required
@require_POST
def medallion_staff_notes_save(request, medallion_no: str):
    """Save Staff Notes on a medallion in Insurance & Surcharges (insurance_ops EDIT)."""
    med = (medallion_no or "").strip().upper()[:20]
    notes_text = (request.POST.get("staff_notes") or "").strip()
    now = timezone.now()

    with transaction.atomic():
        lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=med)
        old_notes = lnk.staff_notes
        lnk.staff_notes = notes_text
        lnk.staff_notes_updated_at = now
        lnk.staff_notes_updated_by = request.user
        lnk.save(update_fields=["staff_notes", "staff_notes_updated_at", "staff_notes_updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=med,
            action="INSURANCE_STAFF_NOTES_UPDATED",
            diff_json={
                "medallion_no": med,
                "staff_notes": {"old": old_notes, "new": notes_text},
            },
        )
    invalidate_insurance_cache()

    if request.headers.get("HX-Request") != "true":
        messages.success(request, f"Saved notes for medallion {med}.")
    return _render_surcharge_row_htmx_or_redirect(request, med, saved_note=True)


@insurance_ops_edit_required
@require_POST
def medallion_admin_exemption_toggle(request, medallion_no: str):
    """Admin-only action to grant or revoke a Surcharge Admin Exemption (with optional note)."""
    if not user_is_ops_admin(request.user):
        return HttpResponseForbidden("Admin access is required to manage surcharge exemptions.")

    med = (medallion_no or "").strip().upper()[:20]
    action = (request.POST.get("action") or "toggle").strip().lower()
    exempt_note = (request.POST.get("surcharge_exempt_note") or "").strip()[:255]
    now = timezone.now()

    with transaction.atomic():
        lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=med)
        old_exempt = bool(lnk.surcharge_exempt)
        old_note = lnk.surcharge_exempt_note

        if action == "grant":
            new_exempt = True
        elif action == "revoke":
            new_exempt = False
        else:
            new_exempt = not old_exempt

        lnk.surcharge_exempt = new_exempt
        if new_exempt:
            lnk.surcharge_exempt_note = exempt_note
            lnk.surcharge_exempt_by = request.user
            lnk.surcharge_exempt_at = now
        else:
            lnk.surcharge_exempt_note = ""
            lnk.surcharge_exempt_by = None
            lnk.surcharge_exempt_at = None
        lnk.save(
            update_fields=[
                "surcharge_exempt",
                "surcharge_exempt_note",
                "surcharge_exempt_by",
                "surcharge_exempt_at",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=med,
            action="INSURANCE_SURCHARGE_EXEMPTION_UPDATED",
            diff_json={
                "medallion_no": med,
                "surcharge_exempt": {"old": old_exempt, "new": new_exempt},
                "surcharge_exempt_note": {"old": old_note, "new": lnk.surcharge_exempt_note},
            },
        )
    invalidate_insurance_cache()

    if request.headers.get("HX-Request") != "true":
        if new_exempt:
            messages.success(request, f"Marked medallion {med} as Admin Exempt.")
        else:
            messages.success(request, f"Removed Admin Exemption from medallion {med}.")
    return _render_surcharge_row_htmx_or_redirect(request, med, saved_exemption=True)


@insurance_ops_access
@require_GET
def surcharge_medallion_drawer(request, medallion_no: str):
    """HTMX fragment rendering the slide-over medallion surcharge management drawer."""
    ctx = get_medallion_drawer_context(medallion_no)
    next_filter = (request.GET.get("filter") or "all").strip().lower()
    next_lease_type = (request.GET.get("lease_type") or "").strip()
    next_q = (request.GET.get("q") or "").strip()
    ctx["board"]["filter_mode"] = next_filter
    ctx["board"]["lease_type_filter"] = next_lease_type
    ctx["query"] = next_q
    ctx["lease_type_filter"] = next_lease_type
    ctx["can_edit"] = user_can_edit_insurance_ops(request.user)
    ctx["is_ops_admin"] = user_is_ops_admin(request.user)
    return render(request, "insurance/_surcharge_drawer.html", ctx)


@insurance_ops_edit_required
@require_POST
def surcharge_create(request):
    """Create a structured MedallionSurcharge from the slide-over drawer or form."""
    form = MedallionSurchargeForm(request.POST)
    next_filter = (request.POST.get("next_filter") or "all").strip().lower()
    next_q = (request.POST.get("next_q") or "").strip()
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.status = MedallionSurcharge.Status.ACTIVE
            obj.created_by = request.user
            obj.updated_by = request.user
            if not obj.effective_date:
                obj.effective_date = eastern_today()
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="insurance_ops",
                record_id=str(obj.pk),
                action="INSURANCE_SURCHARGE_CREATED",
                diff_json={
                    "medallion_no": obj.medallion_no,
                    "driver_hack": obj.driver_hack,
                    "weekly_amount": str(obj.weekly_amount),
                    "reason_codes": obj.reason_codes,
                },
            )
        messages.success(
            request,
            f"Added ${obj.weekly_amount}/wk surcharge on medallion {obj.medallion_no}.",
        )
    else:
        first_err = next(iter(form.errors.values()))[0]
        messages.error(request, f"Could not add surcharge: {first_err}")

    url = reverse("insurance:ops_dashboard") + f"?tab=surcharges&filter={next_filter}"
    if next_q:
        url += f"&q={next_q}"
    return redirect(url)


@insurance_ops_edit_required
def surcharge_edit(request, pk: int):
    obj = get_object_or_404(MedallionSurcharge, pk=pk)
    back_url = reverse("insurance:ops_dashboard") + "?tab=surcharges"
    if request.method == "POST":
        form = MedallionSurchargeForm(request.POST, instance=obj)
        if form.is_valid():
            with transaction.atomic():
                updated = form.save(commit=False)
                updated.updated_by = request.user
                updated.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="insurance_ops",
                    record_id=str(updated.pk),
                    action="INSURANCE_SURCHARGE_UPDATED",
                    diff_json={
                        "medallion_no": updated.medallion_no,
                        "weekly_amount": str(updated.weekly_amount),
                        "reason_codes": updated.reason_codes,
                    },
                )
            messages.success(request, f"Updated surcharge on medallion {updated.medallion_no}.")
            return redirect(back_url)
    else:
        form = MedallionSurchargeForm(instance=obj)

    return render(
        request,
        "insurance/surcharge_form.html",
        {
            "form": form,
            "surcharge": obj,
            "back_url": back_url,
            "reason_choices": MedallionSurcharge.REASON_CHOICES,
        },
    )


@insurance_ops_edit_required
@require_POST
def surcharge_end(request, pk: int):
    obj = get_object_or_404(MedallionSurcharge, pk=pk)
    reason = (request.POST.get("ended_reason") or "Ended by staff").strip()[:160]
    with transaction.atomic():
        obj.status = MedallionSurcharge.Status.ENDED
        obj.ended_at = timezone.now()
        obj.ended_reason = reason
        obj.updated_by = request.user
        obj.save(update_fields=["status", "ended_at", "ended_reason", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_SURCHARGE_ENDED",
            diff_json={
                "medallion_no": obj.medallion_no,
                "weekly_amount": str(obj.weekly_amount),
                "ended_reason": reason,
            },
        )
    messages.success(request, f"Ended surcharge on medallion {obj.medallion_no}.")
    return redirect(reverse("insurance:ops_dashboard") + "?tab=surcharges")


@insurance_ops_access
@require_GET
def export_surcharges_csv(request):
    filter_mode = (request.GET.get("filter") or "all").strip().lower()
    lease_type_filter = (request.GET.get("lease_type") or "").strip()
    query = (request.GET.get("q") or "").strip()
    board = build_surcharge_medallion_board(
        filter_mode=filter_mode,
        lease_type_filter=lease_type_filter,
        query=query,
    )
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_surcharges_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Liability Policy",
            "Insured",
            "Lease Type",
            "Hire Date",
            "Longevity Tier",
            "Current Drivers",
            "Annual Premium",
            "Regular Base",
            "Carrier Surcharge / Wk",
            "Carrier Surcharge / Yr",
            "Bekman's Primary Note / Wk",
            "Bekman's Primary Note / Yr",
            "Bekman's Primary Note Raw",
            "Surcharge Reasons",
            "Admin Exempt",
            "Admin Exemption Note",
            "Staff Notes",
            "Flags",
        ]
    )
    for r in board["rows"]:
        drv_str = "; ".join(f"{d['name']} ({d['hack']}) [{d['role']}]" for d in r["drivers"])
        reasons_str = "; ".join(sr.summary_text for sr in r.get("active_reasons", []))
        flags = []
        if r["surcharge_exempt"]:
            flags.append("Admin Exempt")
        if r.get("surcharged_no_reason"):
            flags.append("Surcharged - No Reason")
        if r["under_charged"]:
            flags.append("Under-Charged")
        if r["should_not_be_surcharged"]:
            flags.append("Should Not Be Surcharged")
        longevity_lbl = (
            "Override"
            if r.get("is_rate_overridden")
            else ("2+ Yr" if r.get("has_longevity") else "< 2 Yr")
        )
        writer.writerow(
            [
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r.get("liability_policy_no", "")),
                _sanitize_csv(r.get("insured_name", "")),
                _sanitize_csv(r["lease_type"]),
                r["hire_date"].isoformat() if r.get("hire_date") else "",
                longevity_lbl,
                _sanitize_csv(drv_str),
                f"{r['annual_premium']:.2f}" if r.get("annual_premium") is not None else "",
                f"{r['regular_rate']:.2f}" if r.get("regular_rate") is not None else "",
                f"{r['carrier_surcharge_weekly']:.2f}",
                f"{r['carrier_surcharge_annual']:.2f}",
                f"{r['bekmans_weekly']:.2f}",
                f"{r['bekmans_annual']:.2f}",
                _sanitize_csv(r["raw_bekmans_note"]),
                _sanitize_csv(reasons_str),
                "Yes" if r["surcharge_exempt"] else "No",
                _sanitize_csv(r["surcharge_exempt_note"]),
                _sanitize_csv(r["staff_notes"]),
                _sanitize_csv("; ".join(flags)),
            ]
        )
    return response


# ============================================================================
# 3. Phase 2 Ops CRUD, Actions, Accidents CSV Uploader & CSV Exports
# ============================================================================

def _ops_crud_form(request, *, form_class, instance=None, initial=None, title, back_url, audit_action, label_fn):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                if instance is None and hasattr(obj, "created_by"):
                    obj.created_by = request.user
                if hasattr(obj, "updated_by"):
                    obj.updated_by = request.user
                if isinstance(obj, AccidentRecord):
                    obj.accident_datetime = form.cleaned_data["resolved_accident_datetime"]
                    obj.accident_date = form.cleaned_data["resolved_accident_date"]
                    obj.source = AccidentRecord.Source.MANUAL
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="insurance_ops",
                    record_id=str(obj.pk),
                    action=audit_action,
                    diff_json={"label": label_fn(obj)},
                )
            messages.success(request, f"Saved {label_fn(obj)}.")
            return redirect(back_url)
    else:
        form = form_class(instance=instance, initial=initial or {})

    return render(
        request,
        "insurance/ops_record_form.html",
        {
            "form": form,
            "form_title": title,
            "back_url": back_url,
            "is_edit": instance is not None,
        },
    )


# --- DDC List CRUD & Actions ---

@insurance_ops_edit_required
def ddc_create(request):
    initial = {
        "medallion_no": (request.GET.get("medallion") or "").strip().upper(),
        "driver_hack": (request.GET.get("hack") or "").strip().upper(),
        "driver_name": (request.GET.get("name") or "").strip(),
        "first_requested_date": eastern_today(),
    }
    return _ops_crud_form(
        request,
        form_class=DdcComplianceItemForm,
        initial=initial,
        title="Add DDC Follow-Up",
        back_url=reverse("insurance:ops_dashboard") + "?tab=ddc",
        audit_action="INSURANCE_DDC_CREATED",
        label_fn=lambda o: f"DDC item for {o.driver_name}",
    )


@insurance_ops_edit_required
def ddc_edit(request, pk: int):
    obj = get_object_or_404(DdcComplianceItem, pk=pk)
    return _ops_crud_form(
        request,
        form_class=DdcComplianceItemForm,
        instance=obj,
        title=f"Edit DDC Follow-Up: {obj.driver_name}",
        back_url=reverse("insurance:ops_dashboard") + "?tab=ddc",
        audit_action="INSURANCE_DDC_UPDATED",
        label_fn=lambda o: f"DDC item for {o.driver_name}",
    )


@insurance_ops_edit_required
@require_POST
def ddc_log_outreach(request, pk: int):
    obj = get_object_or_404(DdcComplianceItem, pk=pk)
    today = eastern_today()
    new_status = (request.POST.get("status") or DdcComplianceItem.Status.MESSAGE_SENT).strip().upper()
    if new_status not in (
        DdcComplianceItem.Status.MESSAGE_SENT,
        DdcComplianceItem.Status.NO_ANSWER,
        DdcComplianceItem.Status.RECEIPT_ONLY,
    ):
        new_status = DdcComplianceItem.Status.MESSAGE_SENT
    date_lbl = today.strftime("%m/%d/%y")
    trail = (obj.contact_history or "").strip()
    new_trail = f"{trail}, {date_lbl}" if trail else date_lbl
    with transaction.atomic():
        obj.status = new_status
        obj.last_contacted_date = today
        if not obj.first_requested_date:
            obj.first_requested_date = today
        obj.contact_history = new_trail
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "status",
                "last_contacted_date",
                "first_requested_date",
                "contact_history",
                "updated_by",
                "updated_at",
            ]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_DDC_OUTREACH_LOGGED",
            diff_json={"driver_name": obj.driver_name, "status": new_status, "date": date_lbl},
        )
    messages.success(request, f"Logged DDC outreach for {obj.driver_name} ({date_lbl}).")
    return redirect(reverse("insurance:ops_dashboard") + "?tab=ddc")


@insurance_ops_edit_required
@require_POST
def ddc_mark_received(request, pk: int):
    obj = get_object_or_404(DdcComplianceItem, pk=pk)
    with transaction.atomic():
        obj.status = DdcComplianceItem.Status.COMPLETED
        obj.completed_at = timezone.now()
        obj.completed_by = request.user
        obj.updated_by = request.user
        obj.save(
            update_fields=["status", "completed_at", "completed_by", "updated_by", "updated_at"]
        )
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_DDC_COMPLETED",
            diff_json={"driver_name": obj.driver_name, "driver_hack": obj.driver_hack},
        )
    messages.success(request, f"Marked DDC received for {obj.driver_name}.")
    return redirect(reverse("insurance:ops_dashboard") + "?tab=ddc")


@insurance_ops_access
@require_GET
def export_ddc_csv(request):
    ddc = build_ddc_board(
        filter_mode=(request.GET.get("filter") or "open").strip().lower(),
        q=(request.GET.get("q") or "").strip(),
    )
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_ddc_list_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Driver Name",
            "Hack",
            "Medallion",
            "Phone",
            "Active in Bekman's",
            "Status",
            "First Requested",
            "Last Contacted",
            "Contact History",
            "No DDC Surcharge",
            "Notes",
        ]
    )
    for r in ddc["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["driver_name"]),
                _sanitize_csv(r["driver_hack"]),
                _sanitize_csv(r["live_medallion"]),
                _sanitize_csv(r["phone"]),
                "Yes" if r["is_active_driver"] else "No",
                _sanitize_csv(r["status_label"]),
                r["first_requested_date"].isoformat() if r["first_requested_date"] else "",
                r["last_contacted_date"].isoformat() if r["last_contacted_date"] else "",
                _sanitize_csv(r["contact_history"]),
                "Yes" if r["has_no_ddc_surcharge"] else "No",
                _sanitize_csv(r["notes"]),
            ]
        )
    return response


# --- Not Approved Drivers CRUD & Actions ---

@insurance_ops_edit_required
def not_approved_create(request):
    initial = {
        "driver_hack": (request.GET.get("hack") or "").strip().upper(),
        "driver_name": (request.GET.get("name") or "").strip(),
        "medallion_no": (request.GET.get("medallion") or "").strip().upper(),
        "declined_date": eastern_today(),
    }
    return _ops_crud_form(
        request,
        form_class=NotApprovedDriverForm,
        initial=initial,
        title="Add Carrier-Declined (Not Approved) Driver",
        back_url=reverse("insurance:ops_dashboard") + "?tab=not_approved",
        audit_action="INSURANCE_NOT_APPROVED_CREATED",
        label_fn=lambda o: f"Not Approved Driver {o.driver_name} ({o.driver_hack})",
    )


@insurance_ops_edit_required
def not_approved_edit(request, pk: int):
    obj = get_object_or_404(NotApprovedDriver, pk=pk)
    return _ops_crud_form(
        request,
        form_class=NotApprovedDriverForm,
        instance=obj,
        title=f"Edit Not Approved Driver: {obj.driver_name}",
        back_url=reverse("insurance:ops_dashboard") + "?tab=not_approved",
        audit_action="INSURANCE_NOT_APPROVED_UPDATED",
        label_fn=lambda o: f"Not Approved Driver {o.driver_name} ({o.driver_hack})",
    )


@insurance_ops_edit_required
@require_POST
def not_approved_set_disposition(request, pk: int):
    obj = get_object_or_404(NotApprovedDriver, pk=pk)
    disp = (request.POST.get("disposition") or "").strip().upper()
    valid = {c[0] for c in NotApprovedDriver.Disposition.choices}
    if disp not in valid:
        messages.error(request, "Invalid disposition.")
        return redirect(reverse("insurance:ops_dashboard") + "?tab=not_approved")
    old_disp = obj.disposition
    with transaction.atomic():
        obj.disposition = disp
        obj.updated_by = request.user
        obj.save(update_fields=["disposition", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_NOT_APPROVED_DISPOSITION_CHANGED",
            diff_json={
                "driver_hack": obj.driver_hack,
                "disposition": {"old": old_disp, "new": disp},
            },
        )
    messages.success(request, f"Updated {obj.driver_name} to {obj.get_disposition_display()}.")
    return redirect(reverse("insurance:ops_dashboard") + "?tab=not_approved")


@insurance_ops_access
@require_GET
def export_not_approved_csv(request):
    na = build_not_approved_board(
        filter_mode=(request.GET.get("filter") or "all").strip().lower(),
        q=(request.GET.get("q") or "").strip(),
    )
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_not_approved_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Driver Name",
            "Hack",
            "Medallion at Decline",
            "Still Active in Fleet",
            "Live Medallion",
            "Declined Date",
            "Reason",
            "Disposition",
            "Notes",
        ]
    )
    for r in na["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["driver_name"]),
                _sanitize_csv(r["driver_hack"]),
                _sanitize_csv(r["medallion_no"]),
                "YES - ALERT" if r["is_still_active_in_fleet"] else "No",
                _sanitize_csv(r["live_medallion"]),
                r["declined_date"].isoformat() if r["declined_date"] else "",
                _sanitize_csv(r["reason"]),
                _sanitize_csv(r["disposition_label"]),
                _sanitize_csv(r["notes"]),
            ]
        )
    return response


# --- Accidents CRUD, CSV Uploader & Export ---

@insurance_ops_edit_required
def accident_create(request):
    initial = {
        "accident_date_input": eastern_today(),
        "medallion_no": (request.GET.get("medallion") or "").strip().upper(),
        "driver_hack": (request.GET.get("hack") or "").strip().upper(),
        "driver_name": (request.GET.get("name") or "").strip(),
    }
    return _ops_crud_form(
        request,
        form_class=AccidentRecordForm,
        initial=initial,
        title="Log Accident Record",
        back_url=reverse("insurance:ops_dashboard") + "?tab=accidents&sub=log",
        audit_action="INSURANCE_ACCIDENT_LOGGED",
        label_fn=lambda o: f"Accident {o.accident_date} ({o.medallion_no or o.driver_hack})",
    )


@insurance_ops_edit_required
@require_POST
def accidents_sync_from_bekmans(request):
    """Manual Sync from Bekman's button for Accidents & Analytics (Ops EDIT)."""
    res = sync_accidents_from_bekmans(actor=request.user, write_audit=True)
    invalidate_insurance_cache()
    if res.get("skipped"):
        messages.info(
            request,
            "No Bekman's accident records found in the POS mirror yet. "
            "Run sync_pos.py to pull dbo.ACCIDENTS first.",
        )
    else:
        messages.success(
            request,
            f"Synced {res['pos_total']} Bekman's accident records: "
            f"{res['created']} new, {res['upgraded']} upgraded from workbook, "
            f"{res['updated']} updated, {res['unchanged']} unchanged.",
        )
    next_tab = (request.POST.get("next_tab") or "accidents").strip().lower()
    if next_tab not in ("accidents", "watch_list", "peters_list"):
        next_tab = "accidents"
    if next_tab == "peters_list":
        next_tab = "watch_list"
    next_sub = (request.POST.get("next_sub") or "").strip().lower()
    url = reverse("insurance:ops_dashboard") + f"?tab={next_tab}"
    if next_tab == "accidents" and next_sub in ACCIDENT_SUBS:
        url += f"&sub={next_sub}"
    return redirect(url)


@insurance_ops_edit_required
def accidents_upload_view(request):
    """Dry-Run Preview -> Commit uploader for Bekman's Accidents CSV/XLSX exports (Ops EDIT)."""
    preview_data = None
    staged_token = ""
    staged_filename = ""
    staged_ext = ".csv"

    if request.method == "POST":
        step = (request.POST.get("step") or "preview").strip().lower()
        if step == "commit":
            token = (request.POST.get("staged_token") or "").strip()
            ext = (request.POST.get("staged_ext") or ".csv").strip().lower()
            if ext not in (".csv", ".xlsx"):
                ext = ".csv"
            if not token or token != request.session.get("ins_acc_staged_token", ""):
                messages.error(request, "Upload preview expired. Please upload again.")
                return redirect("insurance:accidents_upload")
            staged_path = _staged_upload_dir() / f"{token}{ext}"
            if not staged_path.is_file():
                messages.error(request, "Staged file not found. Please upload again.")
                return redirect("insurance:accidents_upload")
            orig_name = request.session.get("ins_acc_staged_name", f"accidents{ext}")
            try:
                res = import_accidents_file(staged_path, orig_name, dry_run=False, actor=request.user)
                messages.success(
                    request,
                    f"Imported Accidents: {res['new_count']} new records added "
                    f"({res['duplicate_count']} existing duplicates skipped).",
                )
            except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                messages.error(request, f"Accidents import failed: {exc}")
                return redirect("insurance:accidents_upload")
            finally:
                staged_path.unlink(missing_ok=True)
                request.session.pop("ins_acc_staged_token", None)
                request.session.pop("ins_acc_staged_name", None)
            return redirect(reverse("insurance:ops_dashboard") + "?tab=accidents")

        uploaded = request.FILES.get("accidents_file")
        if not uploaded:
            messages.error(request, "Select a .csv or .xlsx Accidents export file.")
            return redirect("insurance:accidents_upload")
        low_name = uploaded.name.lower()
        if not (low_name.endswith(".csv") or low_name.endswith(".xlsx")):
            messages.error(request, "Only .csv and .xlsx files are supported.")
            return redirect("insurance:accidents_upload")
        ext = ".xlsx" if low_name.endswith(".xlsx") else ".csv"
        token = uuid.uuid4().hex
        staged_path = _staged_upload_dir() / f"{token}{ext}"
        with staged_path.open("wb") as out:
            for chunk in uploaded.chunks():
                out.write(chunk)
        try:
            preview_data = import_accidents_file(staged_path, uploaded.name, dry_run=True, actor=request.user)
            request.session["ins_acc_staged_token"] = token
            request.session["ins_acc_staged_name"] = uploaded.name
            staged_token = token
            staged_filename = uploaded.name
            staged_ext = ext
        except (zipfile.BadZipFile, KeyError, ValueError) as exc:
            staged_path.unlink(missing_ok=True)
            messages.error(request, f"Could not parse Accidents file: {exc}")
            return redirect("insurance:accidents_upload")

    return render(
        request,
        "insurance/accidents_upload.html",
        {
            "preview_data": preview_data,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
            "staged_ext": staged_ext,
        },
    )


@insurance_ops_access
@require_GET
def export_accidents_csv(request):
    _preset, date_from, date_to = _resolve_accident_date_range(request)
    qs = AccidentRecord.objects.all().order_by("-accident_datetime", "-id")
    if date_from:
        qs = qs.filter(accident_date__gte=date_from)
    if date_to:
        qs = qs.filter(accident_date__lte=date_to)
    status_f = (request.GET.get("status") or "").strip().upper()
    if status_f:
        qs = qs.filter(accident_status=status_f)
    cau_f = (request.GET.get("claim_against_us") or "").strip().lower()
    if cau_f == "yes":
        qs = qs.filter(has_claim_note=True)
    elif cau_f == "no":
        qs = qs.filter(has_claim_note=False)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_accidents_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Accident Date/Time (ET)",
            "Medallion",
            "Driver Hack",
            "Driver Name",
            "Status",
            "Claim Against Us",
            "Incident Type",
            "Claim Note",
            "Lease Type",
            "Driver Role",
            "Source",
        ]
    )
    for rec in qs:
        writer.writerow(
            [
                format_est_datetime(rec.accident_datetime),
                _sanitize_csv(rec.medallion_no),
                _sanitize_csv(rec.driver_hack),
                _sanitize_csv(rec.driver_name),
                _sanitize_csv(rec.get_accident_status_display()),
                "Yes" if rec.has_claim_note else "No",
                _sanitize_csv(rec.incident_type),
                _sanitize_csv(rec.secondary_note),
                _sanitize_csv(rec.lease_type),
                _sanitize_csv(rec.driver_role),
                _sanitize_csv(rec.get_source_display()),
            ]
        )
    return response


# --- Watch List CRUD, Reset Baseline & Export ---

@insurance_ops_edit_required
def watch_list_create(request):
    raw_hack = (request.GET.get("hack") or "").strip().upper()
    raw_base = (request.GET.get("baseline") or "").strip()
    if raw_base.isdigit():
        baseline_val = int(raw_base)
    elif raw_hack:
        baseline_val = AccidentRecord.objects.filter(driver_hack=raw_hack).count()
    else:
        baseline_val = 0
    initial = {
        "driver_hack": raw_hack,
        "driver_name": (request.GET.get("name") or "").strip(),
        "baseline_accidents": baseline_val,
        "baseline_date": eastern_today(),
    }
    return _ops_crud_form(
        request,
        form_class=DriverWatchListEntryForm,
        initial=initial,
        title="Add Driver to Watch List",
        back_url=reverse("insurance:ops_dashboard") + "?tab=watch_list",
        audit_action="INSURANCE_WATCH_LIST_CREATED",
        label_fn=lambda o: f"Watch List entry for {o.driver_name} ({o.driver_hack})",
    )


@insurance_ops_edit_required
def watch_list_edit(request, pk: int):
    obj = get_object_or_404(DriverWatchListEntry, pk=pk)
    return _ops_crud_form(
        request,
        form_class=DriverWatchListEntryForm,
        instance=obj,
        title=f"Edit Watch List: {obj.driver_name}",
        back_url=reverse("insurance:ops_dashboard") + "?tab=watch_list",
        audit_action="INSURANCE_WATCH_LIST_UPDATED",
        label_fn=lambda o: f"Watch List entry for {o.driver_name} ({o.driver_hack})",
    )


@insurance_ops_edit_required
@require_POST
def watch_list_reset_baseline(request, pk: int):
    obj = get_object_or_404(DriverWatchListEntry, pk=pk)
    current_total = AccidentRecord.objects.filter(driver_hack=obj.driver_hack).count()
    old_base = obj.baseline_accidents
    today = eastern_today()
    with transaction.atomic():
        obj.baseline_accidents = current_total
        obj.baseline_date = today
        obj.updated_by = request.user
        obj.save(update_fields=["baseline_accidents", "baseline_date", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="insurance_ops",
            record_id=str(obj.pk),
            action="INSURANCE_WATCH_LIST_BASELINE_RESET",
            diff_json={
                "driver_hack": obj.driver_hack,
                "baseline_accidents": {"old": old_base, "new": current_total},
            },
        )
    messages.success(
        request,
        f"Reset baseline for {obj.driver_name} from {old_base} to {current_total} accidents.",
    )
    return redirect(reverse("insurance:ops_dashboard") + "?tab=watch_list")


@insurance_ops_access
@require_GET
def export_watch_list_csv(request):
    wl = build_peters_watch_list(
        filter_mode=(request.GET.get("filter") or "all").strip().lower(),
        q=(request.GET.get("q") or "").strip(),
    )
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_watch_list_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Driver Name",
            "Hack",
            "Role",
            "Current Medallion",
            "Active in Fleet",
            "Baseline Accidents",
            "Total Accidents",
            "New Accidents",
            "Claims",
            "Claims Against Us",
            "Last Accident",
            "Status",
            "Note 1",
            "Note 2",
            "Note 3",
        ]
    )
    for r in wl["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["driver_name"]),
                _sanitize_csv(r["driver_hack"]),
                _sanitize_csv(r["driver_role"]),
                _sanitize_csv(r["current_medallion"]),
                "Yes" if r["is_active_in_fleet"] else "No",
                r["baseline_accidents"],
                r["total_accidents"],
                r["new_accidents"],
                r["total_claims"],
                r["claims_against_us"],
                r["last_accident_date"].isoformat() if r["last_accident_date"] else "",
                _sanitize_csv(r["status_label"]),
                _sanitize_csv(r["note_1"]),
                _sanitize_csv(r["note_2"]),
                _sanitize_csv(r["note_3"]),
            ]
        )
    return response


# ============================================================================
# Admin Settings Hub -> Insurance Settings & Live Note Tester
# ============================================================================

@admin_required
def insurance_admin_settings_view(request):
    """
    Admin configuration page under /ops/settings/insurance/.
    - All Staff Admins can manage Bekman's lease-note surcharge keywords & run the live note tester.
    - Liability Base Rates, Broker Commission %, and C-Suite Links require Finance Gate + Superuser/Finance Edit.
    """
    cfg = InsuranceSettings.get_solo()
    csuite_cfg = CsuiteSettings.get_solo()
    has_fin = user_has_finance_access(request.user)
    can_edit_finance = bool(has_fin and user_can_edit_insurance_finance(request.user))

    keywords_form = InsuranceBekmansKeywordsForm(instance=cfg)
    finance_form = InsuranceSettingsForm(instance=cfg) if has_fin else None

    if request.method == "POST":
        section = (request.POST.get("section") or "keywords").strip().lower()
        if section == "finance":
            if not can_edit_finance:
                return HttpResponseForbidden(
                    "Finance Gate access with Insurance Financials Edit permission is required to modify rates."
                )
            action = (request.POST.get("action") or "save").strip().lower()
            if action == "reset_hereford_defaults":
                res = _reset_hereford_statuses_to_defaults(cfg, request.user)
                messages.success(
                    request,
                    "Reset Hereford status tiers to default and re-evaluated policies "
                    f"(+{res['activated']} activated, {res['deactivated']} deactivated).",
                )
                return redirect("insurance_admin_settings")
            if action == "reset_atic_defaults":
                res = _reset_atic_statuses_to_defaults(cfg, request.user)
                messages.success(
                    request,
                    "Reset ATIC status tiers to default and re-evaluated ATIC policies "
                    f"(+{res['activated']} activated, {res['deactivated']} deactivated).",
                )
                return redirect("insurance_admin_settings")

            before = _snapshot_insurance_settings(cfg)
            finance_form = InsuranceSettingsForm(request.POST, instance=cfg)
            if finance_form.is_valid():
                with transaction.atomic():
                    obj = finance_form.save(commit=False)
                    obj.updated_by = request.user
                    obj.save()
                    after = _snapshot_insurance_settings(obj)
                    AuditLog.objects.create(
                        actor=request.user,
                        module="insurance_finance",
                        record_id="insurance_settings",
                        action="INSURANCE_SETTINGS_UPDATED",
                        diff_json=_diff_insurance_settings(before, after),
                    )
                recompute_parts: list[str] = []
                if _hereford_tiers_changed(before, after):
                    res = recompute_hereford_active_policies(cfg=obj, actor=request.user)
                    recompute_parts.append(
                        f"Re-evaluated Hereford policies (+{res['activated']} activated, "
                        f"{res['deactivated']} deactivated)."
                    )
                if _atic_tiers_changed(before, after):
                    res_atic = recompute_atic_active_policies(cfg=obj, actor=request.user)
                    recompute_parts.append(
                        f"Re-evaluated ATIC policies (+{res_atic['activated']} activated, "
                        f"{res_atic['deactivated']} deactivated)."
                    )
                invalidate_insurance_cache()
                invalidate_csuite_cache()
                recompute_msg = (" " + " ".join(recompute_parts)) if recompute_parts else ""
                messages.success(
                    request,
                    f"Saved Finance base rates, commission, WC defaults & carrier status rules.{recompute_msg}",
                )
                return redirect("insurance_admin_settings")
        else:
            keywords_form = InsuranceBekmansKeywordsForm(request.POST, instance=cfg)
            if keywords_form.is_valid():
                with transaction.atomic():
                    obj = keywords_form.save(commit=False)
                    obj.updated_by = request.user
                    obj.save(
                        update_fields=[
                            "bekmans_surcharge_keywords",
                            "surcharge_reason_options",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                    AuditLog.objects.create(
                        actor=request.user,
                        module="insurance_ops",
                        record_id="insurance_settings",
                        action="INSURANCE_BEKMANS_KEYWORDS_UPDATED",
                        diff_json={
                            "bekmans_surcharge_keywords": obj.bekmans_surcharge_keywords,
                            "surcharge_reason_options": obj.surcharge_reason_options,
                        },
                    )
                invalidate_insurance_cache()
                messages.success(request, "Saved Bekman's keywords & surcharge reason options.")
                return redirect("insurance_admin_settings")

    return render(
        request,
        "insurance/admin_settings.html",
        {
            "config": cfg,
            "csuite_cfg": csuite_cfg,
            "keywords_form": keywords_form,
            "finance_form": finance_form,
            "has_finance_section": has_fin,
            "can_edit_finance": can_edit_finance,
            "active_keywords": cfg.get_bekmans_surcharge_keywords(),
            "active_reason_options": cfg.get_surcharge_reason_options(),
        },
    )


@staff_required
@require_POST
def test_bekmans_surcharge_note_view(request):
    """Test a sample Bekman's lease note against saved or draft surcharge keywords."""
    if not (user_is_ops_admin(request.user) or user_can_edit_insurance_finance(request.user)):
        return HttpResponseForbidden("Admin or Insurance Finance access required.")

    sample_note = (request.POST.get("sample_note") or "").strip()
    raw_keywords = request.POST.get("keywords")
    if raw_keywords is not None and raw_keywords.strip():
        kw_list = _split_surcharge_keywords(raw_keywords)
    else:
        kw_list = InsuranceSettings.get_solo().get_bekmans_surcharge_keywords()

    parsed = parse_bekmans_surcharge_note(sample_note, keywords=kw_list)
    if request.headers.get("Accept", "").startswith("application/json") or request.POST.get("format") == "json":
        from django.http import JsonResponse

        return JsonResponse(
            {
                "detected": parsed["detected"],
                "total_weekly": f"{parsed['total_weekly']:.2f}",
                "amounts": [f"{a:.2f}" for a in parsed["amounts"]],
                "matched_snippets": parsed["matched_snippets"],
                "matched_keywords": parsed.get("matched_keywords", []),
                "ignored_snippets": parsed.get("ignored_snippets", []),
            }
        )

    return render(
        request,
        "insurance/_note_test_result.html",
        {
            "sample_note": sample_note,
            "parsed": parsed,
        },
    )


# ============================================================================
# Automated Hereford Liability PolicyListReport API (Bearer Token Auth)
# ============================================================================


@csrf_exempt
@require_POST
def hereford_liability_import_api(request):
    """
    POST /api/insurance/hereford-import/
    Bearer-token authenticated streaming importer for Hereford PolicyListReport (.xlsx / .csv).
    """
    expected_token = (getattr(settings, "HEREFORD_IMPORT_TOKEN", "") or "").strip()
    if not expected_token:
        return JsonResponse(
            {"ok": False, "error": "Hereford import token is not configured."},
            status=503,
        )

    auth_header = (request.headers.get("Authorization") or "").strip()
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return JsonResponse(
            {"ok": False, "error": "Missing or malformed Authorization Bearer token."},
            status=401,
        )
    provided_token = parts[1].strip()
    if not provided_token or not secrets.compare_digest(provided_token, expected_token):
        return JsonResponse(
            {"ok": False, "error": "Invalid bearer token."},
            status=401,
        )

    upload = request.FILES.get("file")
    if upload is None:
        return JsonResponse(
            {"ok": False, "error": "Missing multipart upload field 'file'."},
            status=400,
        )
    if (getattr(upload, "size", 0) or 0) > HEREFORD_MAX_UPLOAD_BYTES:
        return JsonResponse(
            {"ok": False, "error": "Uploaded file exceeds 10 MB limit."},
            status=400,
        )

    try:
        summary = import_hereford_policy_list_report(
            upload,
            upload.name or "PolicyListReport.xlsx",
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse(summary, status=200)


# ============================================================================
# Automated ATIC Liability Policy_Data.xlsx API (Bearer Token Auth)
# ============================================================================


@csrf_exempt
@require_POST
def atic_liability_import_api(request):
    """
    POST /api/insurance/atic/import/
    Bearer-token authenticated streaming importer for ATIC Policy_Data.xlsx.
    Authenticates via ATIC_IMPORT_TOKEN (with fallback to HEREFORD_IMPORT_TOKEN).
    """
    expected_token = (
        (getattr(settings, "ATIC_IMPORT_TOKEN", "") or "").strip()
        or (getattr(settings, "HEREFORD_IMPORT_TOKEN", "") or "").strip()
    )
    if not expected_token:
        return JsonResponse(
            {"ok": False, "error": "ATIC import token is not configured."},
            status=503,
        )

    auth_header = (request.headers.get("Authorization") or "").strip()
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return JsonResponse(
            {"ok": False, "error": "Missing or malformed Authorization Bearer token."},
            status=401,
        )
    provided_token = parts[1].strip()
    if not provided_token or not secrets.compare_digest(provided_token, expected_token):
        return JsonResponse(
            {"ok": False, "error": "Invalid bearer token."},
            status=401,
        )

    upload = request.FILES.get("file")
    if upload is None:
        return JsonResponse(
            {"ok": False, "error": "Missing multipart upload field 'file'."},
            status=400,
        )
    if (getattr(upload, "size", 0) or 0) > ATIC_MAX_UPLOAD_BYTES:
        return JsonResponse(
            {"ok": False, "error": "Uploaded file exceeds 10 MB limit."},
            status=400,
        )

    try:
        summary = import_atic_policy_data_report(
            upload,
            source_filename=upload.name or "Policy_Data.xlsx",
            actor=None,
            dry_run=False,
            source="API_BEARER",
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse(summary, status=200)
