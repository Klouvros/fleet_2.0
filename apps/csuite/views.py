import csv
import uuid
import zipfile
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_POST

from apps.core.cache_utils import invalidate_csuite_cache, invalidate_tif_cache
from apps.core.models import AuditLog
from apps.core.pagination import paginate_items
from apps.core.permissions import require_module_access, require_superuser
from apps.core.security import log_sensitive_access
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today, format_est_datetime
from apps.csuite.curb_payments import sync_csuite_curb_payments
from apps.csuite.email_services import send_csuite_weekly_report_email
from apps.csuite.forms import (
    CsuiteReportEmailConfigForm,
    CsuiteSettingsForm,
    MedallionDistributionForm,
    MedallionLoanForm,
    MedallionOwnershipForm,
    RecurringLineItemForm,
    SbaLoanForm,
    VehicleLoanForm,
)
from apps.csuite.importer import import_csuite_workbook
from apps.csuite.models import (
    BeneficialOwnerGroup,
    CsuiteReportEmailConfig,
    CsuiteReportEmailLog,
    CsuiteSettings,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    PartnerGroup,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    normalize_beneficial_owner_key,
)
from apps.notifications.models import SmtpSettings
from apps.csuite.permissions import csuite_edit_required, user_can_edit_csuite
from apps.csuite.services import (
    PROFIT_FLOW_PERIODS,
    build_medallion_reconciliation_matrix,
    compute_csuite_snapshot,
    compute_loan_preview,
    compute_profit_flow_breakdown,
    lookup_bekmans_asset,
    safe_sync_csuite_medallions_from_bekmans,
    sync_csuite_medallions_from_bekmans,
)
from apps.csuite.weekly_services import (
    build_driver_health_context,
    build_weekly_report_context,
    build_weekly_series,
    compute_per_medallion_weekly_pnl,
    get_curb_settlements_and_chargebacks,
    lock_week,
    safe_lock_completed_csuite_weeks,
)
from apps.tif.services import sync_tif_enrollments_from_bekmans

VALID_TABS = (
    "summary",
    "profit_flow",
    "weekly_report",
    "weekly_pnl",
    "driver_health",
    "medallion_pnl",
    "budget",
    "loans",
    "ownership",
    "medallions",
    "growth",
)
VALID_PROFIT_FLOW_GROUPS = (
    "all",
    PartnerGroup.MESSADOS,
    PartnerGroup.GEORGITON,
    PartnerGroup.SHARED_50_50,
    PartnerGroup.PUBLIC,
    PartnerGroup.OTHER,
    PartnerGroup.UNASSIGNED,
)
VALID_WEEKLY_PNL_SUBS = ("ledger", "settlements", "chargebacks")
VALID_LOAN_SUBS = ("medallion", "vehicle", "sba")
VALID_OWNERSHIP_SUBS = ("cap_table", "distributions", "splits")
VALID_DIST_FILTERS = ("all", "excess", "loaned", "excluded", "public")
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


def _staged_workbook_dir() -> Path:
    d = Path(settings.MEDIA_ROOT) / "tmp_csuite_imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


@require_module_access("csuite")
@require_GET
def dashboard(request):
    """Unified 10-tab C-Suite Financials console (Phase 1 + Phase 2 + Fleet Medallions Tie-In)."""
    tab = (request.GET.get("tab") or "summary").strip().lower()
    if tab not in VALID_TABS:
        tab = "summary"

    snapshot = compute_csuite_snapshot()
    can_edit = user_can_edit_csuite(request.user)
    is_superuser = bool(request.user.is_superuser)
    query = (request.GET.get("q") or "").strip()
    q_lower = query.lower()
    req_week_end = _parse_iso_date(request.GET.get("week_end"))

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    context = {
        "active_tab": tab,
        "snapshot": snapshot,
        "cfg": snapshot["settings"],
        "can_edit": can_edit,
        "is_superuser": is_superuser,
        "query": query,
        "sort_state": sort_state,
    }

    if tab == "summary":
        context["profit_flow"] = compute_profit_flow_breakdown(
            snapshot=snapshot,
            period="annual",
        )

    elif tab == "profit_flow":
        period = (request.GET.get("period") or "annual").strip().lower()
        if period not in PROFIT_FLOW_PERIODS:
            period = "annual"
        group_filter = (request.GET.get("group") or "all").strip()
        if group_filter not in VALID_PROFIT_FLOW_GROUPS:
            group_filter = "all"
        selected_bo_key = (request.GET.get("bo") or "").strip()

        pf = compute_profit_flow_breakdown(snapshot=snapshot, period=period)
        all_bo_rows = pf["beneficial_owners"]
        group_counts = {
            "all": len(all_bo_rows),
            PartnerGroup.MESSADOS: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.MESSADOS),
            PartnerGroup.GEORGITON: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.GEORGITON),
            PartnerGroup.SHARED_50_50: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.SHARED_50_50),
            PartnerGroup.PUBLIC: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.PUBLIC),
            PartnerGroup.OTHER: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.OTHER),
            PartnerGroup.UNASSIGNED: sum(1 for r in all_bo_rows if r["partner_group"] == PartnerGroup.UNASSIGNED),
        }

        bo_filtered = all_bo_rows
        if group_filter != "all":
            bo_filtered = [r for r in bo_filtered if r["partner_group"] == group_filter]
        if q_lower:
            bo_filtered = [
                r
                for r in bo_filtered
                if q_lower in r["beneficial_owner"].lower()
                or q_lower in r["partner_group_label"].lower()
            ]

        bo_sorted, sort_state = apply_table_sort(
            bo_filtered,
            request,
            {
                "owner": "beneficial_owner",
                "group": "partner_group_label",
                "medallions": "medallions",
                "excess_lease": "excess_lease_display",
                "loan_over_base": "loan_over_base_display",
                "exec_dist": "exec_dist_display",
                "add_backs": "add_backs_display",
                "total": "total_display",
                "pct_np": "pct_of_net_profit",
                "base_lease_memo": "base_lease_memo_display",
            },
        )

        selected_bo = None
        selected_bo_meds_pg = None
        if selected_bo_key:
            selected_bo = next(
                (r for r in all_bo_rows if r["norm_key"] == selected_bo_key),
                None,
            )
            if selected_bo is not None:
                selected_bo_meds_pg = paginate_items(
                    selected_bo["medallion_items"], request, per_page=50
                )

        context.update(
            {
                "profit_flow": pf,
                "pf_period": period,
                "pf_group_filter": group_filter,
                "pf_group_counts": group_counts,
                "pf_bo_rows": bo_sorted,
                "pf_selected_bo": selected_bo,
                "pf_selected_bo_meds_pg": selected_bo_meds_pg,
                "sort_state": sort_state,
            }
        )

    elif tab == "weekly_report":
        email_cfg = CsuiteReportEmailConfig.get_solo()
        context["weekly_report"] = build_weekly_report_context(
            week_end=req_week_end,
            snapshot=snapshot,
        )
        context["report_email_config"] = email_cfg
        context["report_email_form"] = CsuiteReportEmailConfigForm(instance=email_cfg)
        context["report_email_logs"] = list(CsuiteReportEmailLog.objects.all()[:10])
        context["smtp_configured"] = SmtpSettings.get_solo().is_configured

    elif tab == "weekly_pnl":
        sub = (request.GET.get("sub") or "ledger").strip().lower()
        if sub not in VALID_WEEKLY_PNL_SUBS:
            sub = "ledger"
        raw_year = (request.GET.get("year") or "").strip()
        req_year = int(raw_year) if raw_year.isdigit() else None
        series = build_weekly_series(year=req_year, snapshot=snapshot)
        curb_data = get_curb_settlements_and_chargebacks()
        ledger_rows, sort_state = apply_table_sort(
            series["rows_desc"],
            request,
            {
                "week": ("year", "week_number"),
                "date": "week_end",
                "source": "source",
                "curb_net": "curb_net",
                "reimb": "reimbursements",
                "ez_tix": "ez_pass_and_tickets",
                "cash_flow": "cash_flow",
                "net_profit": "net_profit",
                "meds": "meds_paid_out",
                "lease_per_med": "actual_lease_charged",
                "cc_per_med": "cc_per_med",
                "ytd_cf": "net_cash_flow_ytd",
            },
        )
        weekly_pnl_pg = paginate_items(ledger_rows, request, per_page=52)
        context.update(
            {
                "weekly_pnl_sub": sub,
                "weekly_series": series,
                "weekly_pnl_pg": weekly_pnl_pg,
                "curb_data": curb_data,
                "sort_state": sort_state,
            }
        )

    elif tab == "driver_health":
        email_cfg = CsuiteReportEmailConfig.get_solo()
        context["driver_health"] = build_driver_health_context(
            week_end=req_week_end,
            snapshot=snapshot,
        )
        context["report_email_config"] = email_cfg
        context["report_email_form"] = CsuiteReportEmailConfigForm(instance=email_cfg)
        context["report_email_logs"] = list(CsuiteReportEmailLog.objects.all()[:10])
        context["smtp_configured"] = SmtpSettings.get_solo().is_configured

    elif tab == "medallion_pnl":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        lender_filter = (request.GET.get("lender") or "").strip()
        mp = compute_per_medallion_weekly_pnl(
            week_end=req_week_end,
            filter_mode=filter_mode,
            lender=lender_filter,
            query=query,
            snapshot=snapshot,
        )
        sorted_mp_rows, sort_state = apply_table_sort(
            mp["rows"],
            request,
            {
                "medallion": "medallion_no",
                "lender": "lender",
                "owners": "owners",
                "cc_card": "cc_card_amount",
                "payout": "payment_amount",
                "ezpass": "ez_pass_amount",
                "tickets": "ticket_amount",
                "savings": "savings_amount",
                "cc_proc": "cc_processing",
                "car_loan": "car_payment",
                "med_lease": "medallion_lease",
                "grand_total": "grand_total",
            },
        )
        medallion_pnl_pg = paginate_items(sorted_mp_rows, request, per_page=50)
        context["medallion_pnl"] = mp
        context["medallion_pnl_pg"] = medallion_pnl_pg
        context["sort_state"] = sort_state

    elif tab == "budget":
        cat_filter = (request.GET.get("category") or "").strip()
        all_rows = snapshot["budget"]["rows"]
        categories = sorted({r["category"] for r in all_rows if r["category"]})
        filtered = all_rows
        if cat_filter:
            filtered = [r for r in filtered if r["category"] == cat_filter]
        if q_lower:
            filtered = [
                r
                for r in filtered
                if q_lower in r["account"].lower()
                or q_lower in r["description"].lower()
                or q_lower in r["category"].lower()
                or q_lower in r["note"].lower()
            ]
        filtered, sort_state = apply_table_sort(
            filtered,
            request,
            {
                "account": "account",
                "category": "category",
                "calc_mode": "calc_mode_label",
                "per_car": "per_car",
                "monthly": "monthly",
                "annual": "annual",
                "pct_gross": "pct_of_gross",
            },
        )
        is_budget_filtered = bool(cat_filter or q_lower)
        two_places = Decimal("0.01")
        filtered_per_car = sum((r["per_car"] for r in filtered), Decimal("0.00")).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        filtered_monthly = sum((r["monthly"] for r in filtered), Decimal("0.00")).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        filtered_annual = sum((r["annual"] for r in filtered), Decimal("0.00")).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        gross_inc_yr = snapshot["budget"]["gross_income_yearly"]
        filtered_pct_gross = (
            ((filtered_annual / gross_inc_yr) * Decimal("100")).quantize(
                two_places, rounding=ROUND_HALF_UP
            )
            if gross_inc_yr > Decimal("0.00")
            else Decimal("0.00")
        )
        context.update(
            {
                "budget_rows": filtered,
                "budget_categories": categories,
                "category_filter": cat_filter,
                "is_budget_filtered": is_budget_filtered,
                "budget_filtered_per_car": filtered_per_car,
                "budget_filtered_monthly": filtered_monthly,
                "budget_filtered_annual": filtered_annual,
                "budget_filtered_pct_gross": filtered_pct_gross,
                "sort_state": sort_state,
            }
        )

    elif tab == "loans":
        sub = (request.GET.get("sub") or "medallion").strip().lower()
        if sub not in VALID_LOAN_SUBS:
            sub = "medallion"
        lender_filter = (request.GET.get("lender") or "").strip()
        maturing_only = (request.GET.get("maturing") or "").strip().lower() in ("1", "true", "yes")

        if sub == "medallion":
            rows = snapshot["loans"]["medallion_rows"]
            lenders = [s["lender"] for s in snapshot["loans"]["medallion_lender_summaries"]]
        elif sub == "vehicle":
            rows = snapshot["loans"]["vehicle_rows"]
            lenders = [s["lender"] for s in snapshot["loans"]["vehicle_lender_summaries"]]
        else:
            rows = snapshot["loans"]["sba_rows"]
            lenders = sorted({r["lender"] for r in rows if r["lender"]})

        filtered = rows
        if lender_filter:
            filtered = [r for r in filtered if r["lender"] == lender_filter]
        if maturing_only:
            filtered = [r for r in filtered if r["maturing_soon"]]
        if q_lower:
            if sub == "medallion":
                filtered = [
                    r
                    for r in filtered
                    if q_lower in r["medallion_no"].lower()
                    or q_lower in r["company"].lower()
                    or q_lower in r["lender"].lower()
                    or q_lower in r["loan_number"].lower()
                ]
            elif sub == "vehicle":
                filtered = [
                    r
                    for r in filtered
                    if q_lower in r["vin"].lower()
                    or q_lower in r["medallion_no"].lower()
                    or q_lower in r["make"].lower()
                    or q_lower in r["model"].lower()
                    or q_lower in r["lender"].lower()
                    or q_lower in r["holding_corp"].lower()
                ]
            else:
                filtered = [
                    r
                    for r in filtered
                    if q_lower in r["company"].lower()
                    or q_lower in r["loan_number"].lower()
                    or q_lower in r["lender"].lower()
                ]

        context.update(
            {
                "loan_sub": sub,
                "loan_rows": filtered,
                "loan_lenders": lenders,
                "lender_filter": lender_filter,
                "maturing_only": maturing_only,
            }
        )

    elif tab == "ownership":
        sub = (request.GET.get("sub") or "cap_table").strip().lower()
        if sub not in VALID_OWNERSHIP_SUBS:
            sub = "cap_table"
        owner_filter = (request.GET.get("owner") or "").strip()
        dist_filter = (request.GET.get("dist_filter") or "all").strip().lower()
        if dist_filter not in VALID_DIST_FILTERS:
            dist_filter = "all"
        dist_filter_counts: dict[str, int] = {}
        sort_state = {}

        if sub == "cap_table":
            rows = snapshot["ownership"]["cap_table"]
            if q_lower:
                rows = [r for r in rows if q_lower in r["owner"].lower()]
        elif sub == "distributions":
            all_dist_rows = snapshot["distributions"]["rows"]
            dist_filter_counts = {
                "all": len(all_dist_rows),
                "excess": sum(1 for r in all_dist_rows if r["over_reg"] > Decimal("0.00")),
                "loaned": sum(1 for r in all_dist_rows if r["loan_payment"] != Decimal("0.00")),
                "excluded": sum(1 for r in all_dist_rows if r["is_excluded"]),
                "public": sum(1 for r in all_dist_rows if r["is_all_public"]),
            }
            rows = all_dist_rows
            if dist_filter == "excess":
                rows = [r for r in rows if r["over_reg"] > Decimal("0.00")]
            elif dist_filter == "loaned":
                rows = [r for r in rows if r["loan_payment"] != Decimal("0.00")]
            elif dist_filter == "excluded":
                rows = [r for r in rows if r["is_excluded"]]
            elif dist_filter == "public":
                rows = [r for r in rows if r["is_all_public"]]
            if q_lower:
                rows = [
                    r
                    for r in rows
                    if q_lower in r["medallion_no"].lower()
                    or q_lower in r["corporation"].lower()
                    or q_lower in r["lender"].lower()
                    or q_lower in r["notes"].lower()
                ]
            rows, sort_state = apply_table_sort(
                rows,
                request,
                {
                    "medallion": "medallion_no",
                    "corporation": "corporation",
                    "monthly_dist": "monthly_distribution",
                    "lender": "lender",
                    "loan_pmt": "loan_payment",
                    "base_lease": "base_lease_cash_monthly",
                    "loan_over_base": "loan_over_base_monthly",
                    "over_reg": "over_reg",
                    "rule": ("is_excluded", "is_all_public"),
                },
            )
        else:
            rows = snapshot["ownership"]["rows"]
            if owner_filter:
                rows = [r for r in rows if r["owner"] == owner_filter]
            if q_lower:
                rows = [
                    r
                    for r in rows
                    if q_lower in r["medallion_no"].lower()
                    or q_lower in r["owner"].lower()
                    or q_lower in r["corporation"].lower()
                    or q_lower in r["beneficial_owner"].lower()
                ]

        context.update(
            {
                "ownership_sub": sub,
                "ownership_view_rows": rows,
                "owner_filter": owner_filter,
                "dist_filter": dist_filter,
                "dist_filter_counts": dist_filter_counts,
                "sort_state": sort_state,
            }
        )

    elif tab == "medallions":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        matrix = build_medallion_reconciliation_matrix(
            filter_mode=filter_mode,
            query=query,
            snapshot=snapshot,
        )
        sorted_med_rows, sort_state = apply_table_sort(
            matrix["rows"],
            request,
            {
                "medallion": "medallion_no",
                "owner": "owner_name",
                "shares": "total_shares",
                "status": "has_any_gap",
            },
        )
        context["medallions_matrix"] = matrix
        context["medallions_pg"] = paginate_items(sorted_med_rows, request, per_page=50)
        context["sort_state"] = sort_state

    elif tab == "growth":
        context["settings_form"] = CsuiteSettingsForm(instance=snapshot["settings"])

    return render(request, "csuite/dashboard.html", context)


# ============================================================================
# Assumptions / Settings Saves
# ============================================================================

@csuite_edit_required
@require_POST
def save_settings(request):
    cfg = CsuiteSettings.get_solo()
    form = CsuiteSettingsForm(request.POST, instance=cfg)
    if form.is_valid():
        safe_lock_completed_csuite_weeks(actor=request.user)
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="csuite",
                record_id="csuite_settings",
                action="CSUITE_SETTINGS_UPDATED",
                diff_json={
                    "target_growth_rate_pct": str(obj.target_growth_rate_pct),
                    "retirement_years": str(obj.retirement_years),
                    "base_lease_rate_monthly": str(obj.base_lease_rate_monthly),
                    "medallion_market_value": str(obj.medallion_market_value),
                    "link_live_tif_forecast": obj.link_live_tif_forecast,
                    "use_live_weekly_baselines": obj.use_live_weekly_baselines,
                },
            )
        messages.success(request, "Saved C-Suite growth model & financial assumptions.")
    else:
        first_err = next(iter(form.errors.values()))[0]
        messages.error(request, f"Could not save assumptions: {first_err}")
    return redirect(reverse("csuite:dashboard") + "?tab=growth")


@csuite_edit_required
@require_POST
def toggle_live_tif(request):
    safe_lock_completed_csuite_weeks(actor=request.user)
    cfg = CsuiteSettings.get_solo()
    old_val = cfg.link_live_tif_forecast
    cfg.link_live_tif_forecast = not old_val
    cfg.updated_by = request.user
    with transaction.atomic():
        cfg.save(update_fields=["link_live_tif_forecast", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id="csuite_settings",
            action="CSUITE_TIF_LINK_TOGGLED",
            diff_json={"link_live_tif_forecast": {"old": old_val, "new": cfg.link_live_tif_forecast}},
        )
    state_lbl = "Linked to Live TIF Forecast" if cfg.link_live_tif_forecast else "Using Static Workbook TIF Budget"
    messages.success(request, f"TIF P&L line updated: {state_lbl}.")
    next_tab = (request.POST.get("next_tab") or "budget").strip()
    if next_tab not in VALID_TABS:
        next_tab = "budget"
    return redirect(reverse("csuite:dashboard") + f"?tab={next_tab}")


@csuite_edit_required
@require_POST
def toggle_live_insurance(request):
    """1-click toggle for live Liability Insurance or Workers' Comp links into C-Suite Run-Rate P&L."""
    target = (request.POST.get("target") or "").strip().lower()
    if target not in ("liability", "wc"):
        messages.error(request, "Invalid insurance link target.")
        return redirect(reverse("csuite:dashboard") + "?tab=growth")

    safe_lock_completed_csuite_weeks(actor=request.user)
    cfg = CsuiteSettings.get_solo()
    field_name = "link_live_liability_insurance" if target == "liability" else "link_live_workers_comp"
    old_val = bool(getattr(cfg, field_name))
    new_val = not old_val
    setattr(cfg, field_name, new_val)
    cfg.updated_by = request.user
    with transaction.atomic():
        cfg.save(update_fields=[field_name, "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id="csuite_settings",
            action="CSUITE_INSURANCE_LINK_TOGGLED",
            diff_json={field_name: {"old": old_val, "new": new_val}},
        )

    invalidate_csuite_cache()

    label = (
        "Fleet Liability Insurance (Drivers)"
        if target == "liability"
        else "Fleet Workers' Comp (Drivers)"
    )
    state = "Linked to Live Driver Insurance Financials" if new_val else "Using Static Workbook Budget"
    messages.success(request, f"C-Suite {label} P&L line updated: {state}.")
    next_url = (request.POST.get("next_url") or "").strip()
    if next_url.startswith("/ops/"):
        return redirect(next_url)
    return redirect(reverse("csuite:dashboard") + "?tab=growth")


# ============================================================================
# Superuser-Only Streaming Workbook Importer
# ============================================================================

@require_superuser
@require_module_access("csuite", require_edit=True)
def import_workbook_view(request):
    """Superuser-only 2-step streaming .xlsx preloader (Preview -> Commit)."""
    preview_data = None
    staged_token = ""
    staged_filename = ""

    if request.method == "POST":
        step = (request.POST.get("step") or "preview").strip().lower()
        if step == "commit":
            token = (request.POST.get("staged_token") or "").strip()
            session_token = request.session.get("csuite_import_staged_token", "")
            if not token or token != session_token:
                messages.error(request, "Workbook preview expired or invalid. Please upload again.")
                return redirect("csuite:import_workbook")
            staged_path = _staged_workbook_dir() / f"{token}.xlsx"
            if not staged_path.is_file():
                messages.error(request, "Staged workbook file not found. Please upload again.")
                return redirect("csuite:import_workbook")
            try:
                res = import_csuite_workbook(staged_path, dry_run=False, actor=request.user)
            except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                messages.error(request, f"Workbook import failed: {exc}")
                return redirect("csuite:import_workbook")
            finally:
                staged_path.unlink(missing_ok=True)
                request.session.pop("csuite_import_staged_token", None)
                request.session.pop("csuite_import_staged_name", None)

            c = res["counts"]
            messages.success(
                request,
                f"Imported C-Suite workbook: {c['medallion_loans']} Medallion Loans, "
                f"{c['vehicle_loans']} Vehicle Loans, {c['sba_loans']} SBA Loans, "
                f"{c['distributions']} Distributions, {c['ownerships']} Ownership Splits, "
                f"{c['recurring_lines']} Recurring P&L Lines, "
                f"{c['curb_settlements']} Curb Settlements, {c['weekly_history']} Weekly History rows.",
            )
            return redirect(reverse("csuite:dashboard") + "?tab=summary")

        uploaded = request.FILES.get("workbook")
        if not uploaded:
            messages.error(request, "Select a .xlsx workbook file to preview.")
            return redirect("csuite:import_workbook")
        if not uploaded.name.lower().endswith(".xlsx"):
            messages.error(request, "Only .xlsx Excel files are supported.")
            return redirect("csuite:import_workbook")

        token = uuid.uuid4().hex
        staged_path = _staged_workbook_dir() / f"{token}.xlsx"
        with staged_path.open("wb") as out:
            for chunk in uploaded.chunks():
                out.write(chunk)

        try:
            preview_data = import_csuite_workbook(staged_path, dry_run=True, actor=request.user)
            request.session["csuite_import_staged_token"] = token
            request.session["csuite_import_staged_name"] = uploaded.name
            staged_token = token
            staged_filename = uploaded.name
        except (zipfile.BadZipFile, KeyError, ValueError) as exc:
            staged_path.unlink(missing_ok=True)
            messages.error(request, f"Could not parse workbook: {exc}")
            return redirect("csuite:import_workbook")

    return render(
        request,
        "csuite/import_workbook.html",
        {
            "preview_data": preview_data,
            "staged_token": staged_token,
            "staged_filename": staged_filename,
        },
    )


# ============================================================================
# Generic CRUD Helpers
# ============================================================================

def _crud_form_view(
    request,
    *,
    form_class,
    instance=None,
    initial: dict | None = None,
    title: str,
    back_url: str,
    audit_action: str,
    record_label_fn,
    delete_url: str = "",
):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            safe_lock_completed_csuite_weeks(actor=request.user)
            with transaction.atomic():
                obj = form.save(commit=False)
                if hasattr(obj, "updated_by"):
                    obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="csuite",
                    record_id=str(obj.pk),
                    action=audit_action,
                    diff_json={"label": record_label_fn(obj)},
                )
            messages.success(request, f"Saved {record_label_fn(obj)}.")
            return redirect(back_url)
    else:
        form = form_class(instance=instance, initial=initial or {})

    return render(
        request,
        "csuite/record_form.html",
        {
            "form": form,
            "form_title": title,
            "back_url": back_url,
            "delete_url": delete_url,
            "is_edit": instance is not None,
            "category_choices": (
                [c[0] for c in RecurringLineItem.CATEGORY_CHOICES]
                if form_class is RecurringLineItemForm
                else []
            ),
        },
    )


def _extract_loan_preview_params(form, loan_type: str) -> dict:
    """Build initial preview parameter dict from bound POST or unbound initial/instance."""
    params: dict = {}
    for name in form.fields:
        if form.is_bound:
            params[name] = form.data.get(name, "")
        else:
            val = form.initial.get(name)
            if val is None and getattr(form.instance, "pk", None):
                val = getattr(form.instance, name, "")
            if hasattr(val, "isoformat"):
                val = val.isoformat()
            params[name] = "" if val is None else str(val)
    return params


def _loan_form_view(
    request,
    *,
    loan_type: str,
    form_class,
    instance=None,
    initial: dict | None = None,
    title: str,
    back_url: str,
    audit_action: str,
    record_label_fn,
    delete_url: str = "",
):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            safe_lock_completed_csuite_weeks(actor=request.user)
            with transaction.atomic():
                obj = form.save(commit=False)
                if hasattr(obj, "updated_by"):
                    obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="csuite",
                    record_id=str(obj.pk),
                    action=audit_action,
                    diff_json={"label": record_label_fn(obj)},
                )
            messages.success(request, f"Saved {record_label_fn(obj)}.")
            return redirect(back_url)
    else:
        form = form_class(instance=instance, initial=initial or {})

    primary_names = getattr(form_class, "PRIMARY_FIELDS", tuple(form.fields.keys()))
    advanced_names = getattr(form_class, "ADVANCED_FIELDS", ())
    primary_fields = [form[n] for n in primary_names if n in form.fields]
    advanced_fields = [form[n] for n in advanced_names if n in form.fields]

    has_advanced_errors = any(form[n].errors for n in advanced_names if n in form.fields)
    has_advanced_values = False
    if instance is not None and instance.pk:
        for n in advanced_names:
            if n == "custom_loan_amount" and form.initial.get("custom_loan_amount"):
                has_advanced_values = True
            elif hasattr(instance, n):
                v = getattr(instance, n, None)
                if v is not None and str(v) not in ("", "0", "0.00", "0.00000", "False"):
                    if n not in ("loan_amount", "down_payment"):
                        has_advanced_values = True

    initial_preview = compute_loan_preview(loan_type, _extract_loan_preview_params(form, loan_type))

    return render(
        request,
        "csuite/loan_form.html",
        {
            "form": form,
            "loan_type": loan_type,
            "primary_fields": primary_fields,
            "advanced_fields": advanced_fields,
            "has_advanced_errors": has_advanced_errors,
            "has_advanced_values": has_advanced_values,
            "initial_preview": initial_preview,
            "form_title": title,
            "back_url": back_url,
            "delete_url": delete_url,
            "is_edit": instance is not None,
            "cfg": CsuiteSettings.get_solo(),
        },
    )


def _crud_delete_view(request, *, model_cls, pk: int, back_url: str, audit_action: str, label_fn):
    obj = get_object_or_404(model_cls, pk=pk)
    label = label_fn(obj)
    obj_id = str(obj.pk)
    safe_lock_completed_csuite_weeks(actor=request.user)
    with transaction.atomic():
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id=obj_id,
            action=audit_action,
            diff_json={"label": label},
        )
        obj.delete()
    messages.success(request, f"Deleted {label}.")
    return redirect(back_url)


# --- Budget CRUD ---

@csuite_edit_required
def budget_create(request):
    return _crud_form_view(
        request,
        form_class=RecurringLineItemForm,
        title="Add Recurring P&L Line Item",
        back_url=reverse("csuite:dashboard") + "?tab=budget",
        audit_action="CSUITE_BUDGET_LINE_CREATED",
        record_label_fn=lambda o: f"P&L Line '{o.account}'",
    )


@csuite_edit_required
def budget_edit(request, pk: int):
    obj = get_object_or_404(RecurringLineItem, pk=pk)
    return _crud_form_view(
        request,
        form_class=RecurringLineItemForm,
        instance=obj,
        title=f"Edit P&L Line: {obj.account}",
        back_url=reverse("csuite:dashboard") + "?tab=budget",
        audit_action="CSUITE_BUDGET_LINE_UPDATED",
        record_label_fn=lambda o: f"P&L Line '{o.account}'",
        delete_url=reverse("csuite:budget_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def budget_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=RecurringLineItem,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=budget",
        audit_action="CSUITE_BUDGET_LINE_DELETED",
        label_fn=lambda o: f"P&L Line '{o.account}'",
    )


# --- Medallion Loan CRUD ---

@csuite_edit_required
def medallion_loan_create(request):
    initial: dict = {}
    med = (request.GET.get("medallion") or "").strip().upper()
    if med:
        initial["medallion_no"] = med
        asset = lookup_bekmans_asset(medallion=med)
        if asset.get("found") and asset.get("company"):
            initial["company"] = asset["company"]
    return _loan_form_view(
        request,
        loan_type="medallion",
        form_class=MedallionLoanForm,
        initial=initial,
        title="Add Medallion Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=medallion",
        audit_action="CSUITE_MEDALLION_LOAN_CREATED",
        record_label_fn=lambda o: f"Medallion Loan {o.medallion_no} ({o.lender})",
    )


@csuite_edit_required
def medallion_loan_edit(request, pk: int):
    obj = get_object_or_404(MedallionLoan, pk=pk)
    return _loan_form_view(
        request,
        loan_type="medallion",
        form_class=MedallionLoanForm,
        instance=obj,
        title=f"Edit Medallion Loan: {obj.medallion_no}",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=medallion",
        audit_action="CSUITE_MEDALLION_LOAN_UPDATED",
        record_label_fn=lambda o: f"Medallion Loan {o.medallion_no} ({o.lender})",
        delete_url=reverse("csuite:medallion_loan_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def medallion_loan_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=MedallionLoan,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=medallion",
        audit_action="CSUITE_MEDALLION_LOAN_DELETED",
        label_fn=lambda o: f"Medallion Loan {o.medallion_no} ({o.lender})",
    )


# --- Vehicle Loan CRUD ---

@csuite_edit_required
def vehicle_loan_create(request):
    initial: dict = {}
    vin = (request.GET.get("vin") or "").strip().upper()
    med = (request.GET.get("medallion") or "").strip().upper()
    if vin:
        initial["vin"] = vin
        asset = lookup_bekmans_asset(vin=vin)
    elif med:
        asset = lookup_bekmans_asset(medallion=med)
        if asset.get("found") and asset.get("vin"):
            initial["vin"] = asset["vin"]
    else:
        asset = {}
    if asset.get("found"):
        for k in ("vehicle_year", "make", "model", "is_wav"):
            if asset.get(k) not in (None, ""):
                initial[k] = asset[k]
        if asset.get("company"):
            initial["holding_corp"] = asset["company"]
    return _loan_form_view(
        request,
        loan_type="vehicle",
        form_class=VehicleLoanForm,
        initial=initial,
        title="Add Vehicle Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=vehicle",
        audit_action="CSUITE_VEHICLE_LOAN_CREATED",
        record_label_fn=lambda o: f"Vehicle Loan {o.vin}",
    )


@csuite_edit_required
def vehicle_loan_edit(request, pk: int):
    obj = get_object_or_404(VehicleLoan, pk=pk)
    return _loan_form_view(
        request,
        loan_type="vehicle",
        form_class=VehicleLoanForm,
        instance=obj,
        title=f"Edit Vehicle Loan: {obj.vin}",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=vehicle",
        audit_action="CSUITE_VEHICLE_LOAN_UPDATED",
        record_label_fn=lambda o: f"Vehicle Loan {o.vin}",
        delete_url=reverse("csuite:vehicle_loan_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def vehicle_loan_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=VehicleLoan,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=vehicle",
        audit_action="CSUITE_VEHICLE_LOAN_DELETED",
        label_fn=lambda o: f"Vehicle Loan {o.vin}",
    )


# --- SBA Loan CRUD ---

@csuite_edit_required
def sba_loan_create(request):
    return _loan_form_view(
        request,
        loan_type="sba",
        form_class=SbaLoanForm,
        title="Add SBA Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=sba",
        audit_action="CSUITE_SBA_LOAN_CREATED",
        record_label_fn=lambda o: f"SBA Loan {o.loan_number}",
    )


@csuite_edit_required
def sba_loan_edit(request, pk: int):
    obj = get_object_or_404(SbaLoan, pk=pk)
    return _loan_form_view(
        request,
        loan_type="sba",
        form_class=SbaLoanForm,
        instance=obj,
        title=f"Edit SBA Loan: {obj.loan_number}",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=sba",
        audit_action="CSUITE_SBA_LOAN_UPDATED",
        record_label_fn=lambda o: f"SBA Loan {o.loan_number}",
        delete_url=reverse("csuite:sba_loan_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def sba_loan_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=SbaLoan,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=sba",
        audit_action="CSUITE_SBA_LOAN_DELETED",
        label_fn=lambda o: f"SBA Loan {o.loan_number}",
    )


# --- Distribution & Ownership CRUD ---

@csuite_edit_required
def distribution_create(request):
    initial: dict = {}
    med = (request.GET.get("medallion") or "").strip().upper()
    if med:
        initial["medallion_no"] = med
        asset = lookup_bekmans_asset(medallion=med)
        if asset.get("found") and asset.get("company"):
            initial["corporation"] = asset["company"]
    return _crud_form_view(
        request,
        form_class=MedallionDistributionForm,
        initial=initial,
        title="Add Medallion Distribution",
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=distributions",
        audit_action="CSUITE_DISTRIBUTION_CREATED",
        record_label_fn=lambda o: f"Distribution {o.medallion_no}",
    )


@csuite_edit_required
def distribution_edit(request, pk: int):
    obj = get_object_or_404(MedallionDistribution, pk=pk)
    next_tab = (request.GET.get("next") or "").strip().lower()
    back_url = (
        reverse("csuite:dashboard") + "?tab=medallions"
        if next_tab == "medallions"
        else reverse("csuite:dashboard") + "?tab=ownership&sub=distributions"
    )
    return _crud_form_view(
        request,
        form_class=MedallionDistributionForm,
        instance=obj,
        title=f"Edit Distribution: {obj.medallion_no}",
        back_url=back_url,
        audit_action="CSUITE_DISTRIBUTION_UPDATED",
        record_label_fn=lambda o: f"Distribution {o.medallion_no}",
        delete_url=reverse("csuite:distribution_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def distribution_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=MedallionDistribution,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=distributions",
        audit_action="CSUITE_DISTRIBUTION_DELETED",
        label_fn=lambda o: f"Distribution {o.medallion_no}",
    )


@csuite_edit_required
@require_POST
def distribution_toggle_exclude(request, pk: int):
    obj = get_object_or_404(MedallionDistribution, pk=pk)
    safe_lock_completed_csuite_weeks(actor=request.user)
    old_val = bool(obj.exclude_from_excess)
    new_val = not old_val
    with transaction.atomic():
        obj.exclude_from_excess = new_val
        obj.updated_by = request.user
        obj.save(update_fields=["exclude_from_excess", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id=str(obj.pk),
            action="CSUITE_DISTRIBUTION_TOGGLE_EXCLUDE",
            diff_json={
                "medallion_no": obj.medallion_no,
                "exclude_from_excess": {"old": old_val, "new": new_val},
            },
        )
    invalidate_csuite_cache()
    state_label = "Excluded from Excess Lease" if new_val else "Included in Base-Lease Excess calculation"
    messages.success(request, f"{obj.medallion_no}: {state_label}.")

    params: dict[str, str] = {"tab": "ownership", "sub": "distributions"}
    req_filter = (request.POST.get("dist_filter") or "").strip().lower()
    if req_filter in VALID_DIST_FILTERS and req_filter != "all":
        params["dist_filter"] = req_filter
    req_q = (request.POST.get("q") or "").strip()
    if req_q:
        params["q"] = req_q
    return redirect(f"{reverse('csuite:dashboard')}?{urlencode(params)}")


@csuite_edit_required
def ownership_create(request):
    initial: dict = {}
    med = (request.GET.get("medallion") or "").strip().upper()
    if med:
        initial["medallion_no"] = med
        asset = lookup_bekmans_asset(medallion=med)
        if asset.get("found") and asset.get("company"):
            initial["corporation"] = asset["company"]
    next_tab = (request.GET.get("next") or "").strip().lower()
    back_url = (
        reverse("csuite:dashboard") + "?tab=medallions"
        if next_tab == "medallions"
        else reverse("csuite:dashboard") + "?tab=ownership&sub=splits"
    )
    return _crud_form_view(
        request,
        form_class=MedallionOwnershipForm,
        initial=initial,
        title="Add Ownership Split",
        back_url=back_url,
        audit_action="CSUITE_OWNERSHIP_CREATED",
        record_label_fn=lambda o: f"Ownership {o.medallion_no} ({o.owner})",
    )


@csuite_edit_required
def ownership_edit(request, pk: int):
    obj = get_object_or_404(MedallionOwnership, pk=pk)
    return _crud_form_view(
        request,
        form_class=MedallionOwnershipForm,
        instance=obj,
        title=f"Edit Ownership: {obj.medallion_no} ({obj.owner})",
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=splits",
        audit_action="CSUITE_OWNERSHIP_UPDATED",
        record_label_fn=lambda o: f"Ownership {o.medallion_no} ({o.owner})",
        delete_url=reverse("csuite:ownership_delete", args=[obj.pk]),
    )


@csuite_edit_required
@require_POST
def ownership_delete(request, pk: int):
    return _crud_delete_view(
        request,
        model_cls=MedallionOwnership,
        pk=pk,
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=splits",
        audit_action="CSUITE_OWNERSHIP_DELETED",
        label_fn=lambda o: f"Ownership {o.medallion_no} ({o.owner})",
    )


# ============================================================================
# CSV Exports (Available to both READ_ONLY and EDIT Finance users)
# ============================================================================

@require_module_access("csuite")
@require_GET
def export_budget_csv(request):
    snapshot = compute_csuite_snapshot()
    today_str = eastern_today().isoformat()
    filename = f"csuite_run_rate_pnl_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_budget_csv",
        extra={"filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        ["Account", "Description", "Category", "Calc Mode", "Per Car", "Monthly", "Annual", "% of Gross", "Note"]
    )
    for r in snapshot["budget"]["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["account"]),
                _sanitize_csv(r["description"]),
                _sanitize_csv(r["category"]),
                _sanitize_csv(r["calc_mode_label"]),
                f"{r['per_car']:.2f}",
                f"{r['monthly']:.2f}",
                f"{r['annual']:.2f}",
                f"{r['pct_of_gross']:.2f}%",
                _sanitize_csv(r["note"]),
            ]
        )
    return response


@require_module_access("csuite")
@require_GET
def export_loans_csv(request):
    sub = (request.GET.get("sub") or "medallion").strip().lower()
    if sub not in VALID_LOAN_SUBS:
        sub = "medallion"
    snapshot = compute_csuite_snapshot()
    today_str = eastern_today().isoformat()
    filename = f"csuite_{sub}_loans_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_loans_csv",
        extra={"sub": sub, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)

    if sub == "medallion":
        writer.writerow(
            [
                "Medallion",
                "Company",
                "Lender",
                "Loan Number",
                "Current Balance",
                "Monthly Payment",
                "Upcoming Principal",
                "Upcoming Interest",
                "Payments Left",
                "Maturity Date",
                "Rate %",
                "Total Balloon",
            ]
        )
        for r in snapshot["loans"]["medallion_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["company"]),
                    _sanitize_csv(r["lender"]),
                    _sanitize_csv(r["loan_number"]),
                    f"{r['current_balance']:.2f}",
                    f"{r['monthly_payment']:.2f}",
                    f"{r['upcoming_principal']:.2f}",
                    f"{r['upcoming_interest']:.2f}",
                    r["payments_left"],
                    r["maturity_date"].isoformat() if r["maturity_date"] else "",
                    f"{r['rate_pct']:.3f}%",
                    f"{r['total_balloon']:.2f}",
                ]
            )
    elif sub == "vehicle":
        writer.writerow(
            [
                "VIN",
                "Medallion",
                "Year",
                "Make",
                "Model",
                "WAV",
                "Lender",
                "Loan Amount",
                "Current Balance",
                "Monthly Payment",
                "Payments Left",
                "Maturity Date",
                "Rate %",
            ]
        )
        for r in snapshot["loans"]["vehicle_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["vin"]),
                    _sanitize_csv(r["medallion_no"]),
                    r["vehicle_year"] or "",
                    _sanitize_csv(r["make"]),
                    _sanitize_csv(r["model"]),
                    "Yes" if r["is_wav"] else "No",
                    _sanitize_csv(r["lender"]),
                    f"{r['loan_amount']:.2f}",
                    f"{r['current_balance']:.2f}",
                    f"{r['monthly_payment']:.2f}",
                    r["payments_left"],
                    r["maturity_date"].isoformat() if r["maturity_date"] else "",
                    f"{r['rate_pct']:.3f}%",
                ]
            )
    else:
        writer.writerow(
            [
                "Company",
                "Lender",
                "Loan Number",
                "Note A",
                "Current Balance",
                "Monthly Payment",
                "Payments Left",
                "Maturity Date",
                "Rate %",
                "Balloon",
            ]
        )
        for r in snapshot["loans"]["sba_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["company"]),
                    _sanitize_csv(r["lender"]),
                    _sanitize_csv(r["loan_number"]),
                    f"{r['note_a']:.2f}",
                    f"{r['current_balance']:.2f}",
                    f"{r['monthly_payment']:.2f}",
                    r["payments_left"],
                    r["maturity_date"].isoformat() if r["maturity_date"] else "",
                    f"{r['rate_pct']:.3f}%",
                    f"{r['balloon']:.2f}",
                ]
            )
    return response


@require_module_access("csuite")
@require_GET
def export_ownership_csv(request):
    sub = (request.GET.get("sub") or "cap_table").strip().lower()
    if sub not in VALID_OWNERSHIP_SUBS:
        sub = "cap_table"
    snapshot = compute_csuite_snapshot()
    today_str = eastern_today().isoformat()
    filename = f"csuite_{sub}_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_ownership_csv",
        extra={"sub": sub, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)

    if sub == "cap_table":
        writer.writerow(["Owner", "Type", "Medallions", "Monthly", "Yearly", "$/Medallion/Mo", "% of Fleet"])
        for r in snapshot["ownership"]["cap_table"]:
            writer.writerow(
                [
                    _sanitize_csv(r["owner"]),
                    "Public" if r["is_public"] else "Executive",
                    f"{r['medallions']:.2f}",
                    f"{r['monthly']:.2f}",
                    f"{r['yearly']:.2f}",
                    f"{r['per_medallion_monthly']:.2f}",
                    f"{r['fleet_pct']:.2f}%",
                ]
            )
    elif sub == "distributions":
        writer.writerow(
            [
                "Medallion",
                "Corporation",
                "Monthly Distribution",
                "Lender",
                "Loan Payment",
                "Base / 3rd-Party Lease",
                "Loan > Base",
                "Excess Lease (Over Reg)",
                "Operating Lease Cost",
                "Exclusion",
                "Notes",
            ]
        )
        for r in snapshot["distributions"]["rows"]:
            if r["is_all_public"]:
                excl_label = "Public (Auto)"
            elif r["exclude_from_excess"]:
                excl_label = "Excluded (Manual)"
            else:
                excl_label = "Base Lease"
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["corporation"]),
                    f"{r['monthly_distribution']:.2f}",
                    _sanitize_csv(r["lender"]),
                    f"{r['loan_payment']:.2f}",
                    f"{r['base_lease_cash_monthly']:.2f}",
                    f"{r['loan_over_base_monthly']:.2f}",
                    f"{r['over_reg']:.2f}",
                    f"{r['operating_lease_cost_monthly']:.2f}",
                    excl_label,
                    _sanitize_csv(r["notes"]),
                ]
            )
    else:
        writer.writerow(["Medallion", "Corporation", "Owner", "Shares", "Beneficial Owner", "Monthly Share", "Yearly Share", "Note"])
        for r in snapshot["ownership"]["rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["corporation"]),
                    _sanitize_csv(r["owner"]),
                    f"{r['shares']:.4f}",
                    _sanitize_csv(r["beneficial_owner"]),
                    f"{r['monthly_share']:.2f}",
                    f"{r['yearly_share']:.2f}",
                    _sanitize_csv(r["note"]),
                ]
            )
    return response


# ============================================================================
# Phase 2: Curb Sync Action, Printable Weekly Brief & Phase 2 CSV Exports
# ============================================================================

@csuite_edit_required
@require_POST
def sync_curb_payments_view(request):
    """On-demand Curb Get_Payments + Get_Manual_Payments sync (EDIT Finance users only)."""
    raw_days = (request.POST.get("days") or "14").strip()
    try:
        days = max(1, min(90, int(raw_days)))
    except ValueError:
        days = 14

    res = sync_csuite_curb_payments(days=days, actor=request.user)
    if res.get("skipped"):
        messages.warning(request, f"Curb sync skipped: {res.get('reason', 'not configured')}.")
    elif res.get("errors"):
        messages.warning(
            request,
            f"Curb sync finished with warnings ({res['settlements_synced']} settlements, "
            f"{res['chargebacks_synced']} chargebacks): {res['errors'][0]}",
        )
    else:
        messages.success(
            request,
            f"Synced Curb settlements ({res['start_date']} to {res['end_date']}): "
            f"{res['settlements_synced']} settlement days upserted, "
            f"{res['chargebacks_synced']} chargebacks synced.",
        )

    next_tab = (request.POST.get("next_tab") or "weekly_pnl").strip().lower()
    if next_tab not in VALID_TABS:
        next_tab = "weekly_pnl"
    sub = (request.POST.get("sub") or "").strip().lower()
    url = reverse("csuite:dashboard") + f"?tab={next_tab}"
    if next_tab == "weekly_pnl" and sub in VALID_WEEKLY_PNL_SUBS:
        url += f"&sub={sub}"
    return redirect(url)


@require_module_access("csuite")
@require_GET
def weekly_report_print_view(request):
    """Clean standalone printable Executive Weekly Brief (WeeklyInfo2)."""
    req_week_end = _parse_iso_date(request.GET.get("week_end"))
    snapshot = compute_csuite_snapshot()
    report = build_weekly_report_context(week_end=req_week_end, snapshot=snapshot)
    return render(
        request,
        "csuite/weekly_report_print.html",
        {
            "snapshot": snapshot,
            "weekly_report": report,
            "printed_at": format_est_datetime(timezone.now()),
        },
    )


@require_module_access("csuite")
@require_GET
def driver_health_print_view(request):
    """Clean standalone printable Driver Financial Health report."""
    req_week_end = _parse_iso_date(request.GET.get("week_end"))
    snapshot = compute_csuite_snapshot()
    dh = build_driver_health_context(week_end=req_week_end, snapshot=snapshot)
    return render(
        request,
        "csuite/driver_health_print.html",
        {
            "snapshot": snapshot,
            "driver_health": dh,
            "printed_at": format_est_datetime(timezone.now()),
        },
    )


@require_module_access("csuite")
@require_GET
def weekly_packet_print_view(request):
    """Combined printable Weekly Executive Brief + Driver Health packet."""
    req_week_end = _parse_iso_date(request.GET.get("week_end"))
    snapshot = compute_csuite_snapshot()
    report = build_weekly_report_context(week_end=req_week_end, snapshot=snapshot)
    dh = build_driver_health_context(week_end=req_week_end, snapshot=snapshot)
    return render(
        request,
        "csuite/weekly_packet_print.html",
        {
            "snapshot": snapshot,
            "weekly_report": report,
            "driver_health": dh,
            "printed_at": format_est_datetime(timezone.now()),
        },
    )


@csuite_edit_required
@require_POST
def save_report_email_settings(request):
    """Save editable automated executive email schedule, sender, and recipients."""
    email_cfg = CsuiteReportEmailConfig.get_solo()
    form = CsuiteReportEmailConfigForm(request.POST, instance=email_cfg)
    req_week_end = _parse_iso_date(request.POST.get("week_end"))
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="csuite",
                record_id="csuite_report_email_config",
                action="CSUITE_REPORT_EMAIL_CONFIG_UPDATED",
                diff_json={
                    "is_enabled": obj.is_enabled,
                    "sender_email": obj.sender_email,
                    "recipients": obj.get_recipient_list(),
                    "send_day_of_week": int(obj.send_day_of_week),
                    "send_hour_est": int(obj.send_hour_est),
                    "include_weekly_report": obj.include_weekly_report,
                    "include_driver_health": obj.include_driver_health,
                    "require_locked_week": obj.require_locked_week,
                },
            )
        messages.success(request, "Saved C-Suite executive email schedule and recipients.")
    else:
        first_err = next(iter(form.errors.values()))[0]
        messages.error(request, f"Could not save email settings: {first_err}")

    url = reverse("csuite:dashboard") + "?tab=weekly_report"
    if req_week_end:
        url += f"&week_end={req_week_end.isoformat()}"
    return redirect(url + "#executive-email-panel")


@csuite_edit_required
@require_POST
def send_report_email_now(request):
    """Manually email the selected week's Executive Brief / Driver Health report now."""
    req_week_end = _parse_iso_date(request.POST.get("week_end"))
    next_tab = (request.POST.get("next_tab") or "weekly_report").strip().lower()
    if next_tab not in ("weekly_report", "driver_health"):
        next_tab = "weekly_report"

    inc_wr = request.POST.get("include_weekly_report") in ("1", "true", "on", "yes")
    inc_dh = request.POST.get("include_driver_health") in ("1", "true", "on", "yes")
    sender_override = (request.POST.get("sender_email") or "").strip() or None
    recipient_override = (request.POST.get("override_recipients") or "").strip() or None

    res = send_csuite_weekly_report_email(
        week_end=req_week_end,
        recipients=recipient_override,
        sender_email=sender_override,
        include_weekly_report=inc_wr,
        include_driver_health=inc_dh,
        trigger_type=CsuiteReportEmailLog.TriggerType.MANUAL,
        actor=request.user,
    )
    if res.get("sent"):
        wk = res["week"]
        messages.success(
            request,
            f"Sent Week {wk['week_number']} ({res['included_reports']}) email from "
            f"{res['sender_email']} to {', '.join(res['recipients'])}.",
        )
    else:
        messages.error(request, f"Could not send executive email: {res.get('error', 'Unknown error')}")

    url = reverse("csuite:dashboard") + f"?tab={next_tab}"
    if req_week_end:
        url += f"&week_end={req_week_end.isoformat()}"
    return redirect(url + ("#executive-email-panel" if next_tab == "weekly_report" else ""))


@require_module_access("csuite")
@require_GET
def export_weekly_pnl_csv(request):
    raw_year = (request.GET.get("year") or "").strip()
    req_year = int(raw_year) if raw_year.isdigit() else None
    series = build_weekly_series(year=req_year)
    today_str = eastern_today().isoformat()
    filename = f"csuite_weekly_pnl_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_weekly_pnl_csv",
        extra={"year": req_year, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Week #",
            "Start Date",
            "End Date",
            "Source",
            "Curb Net",
            "Other Income",
            "Reimbursements",
            "EZPass",
            "Tickets",
            "Medallion Expenses",
            "Overhead",
            "Operating Debt Service",
            "Owner Medallion Loans",
            "Self Insurance",
            "Insider Lease",
            "Exec Distributions",
            "Add-Backs",
            "Cash Flow",
            "Net Profit",
            "Meds Paid",
            "Actual Lease",
            "6-Wk Avg Lease",
            "Total Curb",
            "CC/Med",
            "CC Rate %",
            "Inventory Rate %",
            "YTD Cash Flow",
        ]
    )
    for r in series["rows_desc"]:
        writer.writerow(
            [
                r["week_number"],
                r["week_start"].isoformat(),
                r["week_end"].isoformat(),
                r["source"],
                f"{r['curb_net']:.2f}",
                f"{r['other_income']:.2f}",
                f"{r['reimbursements']:.2f}",
                f"{r['ez_pass']:.2f}",
                f"{r['tickets']:.2f}",
                f"{r['medallion_expenses']:.2f}",
                f"{r['overhead']:.2f}",
                f"{r['operating_loans']:.2f}",
                f"{r['medallion_loans']:.2f}",
                f"{r['self_insurance']:.2f}",
                f"{r['insider_lease_payments']:.2f}",
                f"{r['exec_distributions']:.2f}",
                f"{r['add_backs_weekly']:.2f}",
                f"{r['cash_flow']:.2f}",
                f"{r['net_profit']:.2f}",
                r["meds_paid_out"],
                f"{r['actual_lease_charged']:.2f}",
                f"{r['average_lease']:.2f}",
                f"{r['total_curb']:.2f}",
                f"{r['cc_per_med']:.2f}",
                f"{(r['cc_rate'] * 100):.3f}%",
                f"{(r['inventory_rate'] * 100):.2f}%",
                f"{r['net_cash_flow_ytd']:.2f}",
            ]
        )
    return response


@require_module_access("csuite")
@require_GET
def export_curb_settlements_csv(request):
    today_str = eastern_today().isoformat()
    filename = f"csuite_curb_settlements_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_curb_settlements_csv",
        extra={"filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Receipt Date",
            "Payment ID",
            "Source",
            "Sub Total",
            "Processing Fees",
            "Deductions (Govt Fees)",
            "Service Fee",
            "Disbursement Fee",
            "Chargebacks",
            "Net Total",
            "Processing Rate %",
            "Status",
        ]
    )
    for s in CurbSettlementDay.objects.all().order_by("-receipt_date"):
        writer.writerow(
            [
                s.receipt_date.isoformat(),
                _sanitize_csv(s.payment_id),
                s.source,
                f"{s.sub_total:.2f}",
                f"{s.processing_fees:.2f}",
                f"{s.deductions:.2f}",
                f"{s.service_fee:.2f}",
                f"{s.disbursement_fee:.2f}",
                f"{s.chargebacks:.2f}",
                f"{s.total:.2f}",
                f"{(s.processing_rate * 100):.4f}%",
                _sanitize_csv(s.status),
            ]
        )
    return response


@require_module_access("csuite")
@require_GET
def export_medallion_pnl_csv(request):
    req_week_end = _parse_iso_date(request.GET.get("week_end"))
    filter_mode = (request.GET.get("filter") or "all").strip().lower()
    lender_filter = (request.GET.get("lender") or "").strip()
    query = (request.GET.get("q") or "").strip()
    data = compute_per_medallion_weekly_pnl(
        week_end=req_week_end,
        filter_mode=filter_mode,
        lender=lender_filter,
        query=query,
    )
    wk_str = data["week_end"].isoformat()
    filename = f"csuite_medallion_pnl_{wk_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_medallion_pnl_csv",
        extra={"week_end": wk_str, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Lender",
            "Owners",
            "Receipts",
            "Credit Cards",
            "Driver Payouts",
            "EZ-Pass",
            "Tickets",
            "Savings",
            "CC Processing",
            "Car Loan (Wk)",
            "Medallion Lease (Wk)",
            "Grand Total",
        ]
    )
    for r in data["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r["lender"]),
                _sanitize_csv(r["owners"]),
                r["receipt_count"],
                f"{r['cc_card_amount']:.2f}",
                f"{r['payment_amount']:.2f}",
                f"{r['ez_pass_amount']:.2f}",
                f"{r['ticket_amount']:.2f}",
                f"{r['savings_amount']:.2f}",
                f"{r['cc_processing']:.2f}",
                f"{r['car_payment']:.2f}",
                f"{r['medallion_lease']:.2f}",
                f"{r['grand_total']:.2f}",
            ]
        )
    return response


# ============================================================================
# Part 2 & 3: Loan Autofill APIs, Fleet Medallion Sync & Matrix CSV Export
# ============================================================================

@require_module_access("csuite")
@require_GET
def lookup_asset_api(request):
    """Live Bekman's PosMedallion + Distribution lookup for loan form autofill."""
    vin = (request.GET.get("vin") or "").strip()
    medallion = (request.GET.get("medallion") or "").strip()
    data = lookup_bekmans_asset(vin=vin, medallion=medallion)
    return JsonResponse(data)


@require_module_access("csuite")
@require_GET
def loan_preview_api(request):
    """Live server-side Excel-identical loan formula preview endpoint."""
    loan_type = (request.GET.get("loan_type") or "medallion").strip().lower()
    as_of = _parse_iso_date(request.GET.get("as_of"))
    data = compute_loan_preview(loan_type, request.GET, as_of=as_of)
    return JsonResponse(data)


@csuite_edit_required
@require_POST
def sync_medallions_view(request):
    """Synchronize C-Suite MedallionDistribution and TIF WAV Enrollments from Bekman's."""
    safe_lock_completed_csuite_weeks(actor=request.user)
    csuite_res = sync_csuite_medallions_from_bekmans(actor=request.user)
    tif_res = sync_tif_enrollments_from_bekmans(send_emails=True, actor=request.user)
    invalidate_csuite_cache()
    invalidate_tif_cache()

    if csuite_res.get("skipped"):
        messages.warning(
            request,
            f"Fleet medallion sync skipped: {csuite_res.get('reason', 'Bekman mirror unavailable')}",
        )
    else:
        tif_note = (
            "TIF sync skipped"
            if tif_res.get("skipped")
            else (
                f"TIF WAVs: +{tif_res.get('created_count', 0)} added, "
                f"{tif_res.get('rehack_count', 0)} re-hacks, "
                f"{tif_res.get('removed_count', 0)} removed"
            )
        )
        messages.success(
            request,
            f"Synced {csuite_res['active_count']} active Bekman's medallions: "
            f"+{csuite_res['created_count']} added, {csuite_res['reactivated_count']} reactivated, "
            f"{csuite_res['deactivated_count']} deactivated. ({tif_note}).",
        )

    next_tab = (request.POST.get("next_tab") or "medallions").strip().lower()
    if next_tab not in VALID_TABS:
        next_tab = "medallions"
    return redirect(reverse("csuite:dashboard") + f"?tab={next_tab}")


@require_module_access("csuite")
@require_GET
def export_medallions_csv(request):
    """CSV export of Fleet Medallions cross-module reconciliation matrix."""
    filter_mode = (request.GET.get("filter") or "all").strip().lower()
    query = (request.GET.get("q") or "").strip()
    matrix = build_medallion_reconciliation_matrix(filter_mode=filter_mode, query=query)
    today_str = eastern_today().isoformat()
    filename = f"csuite_fleet_medallions_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_medallions_csv",
        extra={"filter": filter_mode, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Bekman's Status",
            "VIN",
            "Plate",
            "Vehicle",
            "WAV",
            "Owner (Bekman's)",
            "Distribution / Mo",
            "Dist Needs Setup",
            "Ownership Splits",
            "Total Shares %",
            "TIF Status",
            "TLC Hack-Up Date",
            "Medallion Loans",
            "Vehicle Loans",
            "Contract Status",
            "Gaps",
        ]
    )
    for r in matrix["rows"]:
        dist = r["distribution"]
        tif_enr = r["tif_enrollment"]
        contract = r["contract"]
        if contract is not None:
            contract_label = contract.get_status_display()
        elif r["is_contract_exempt"]:
            contract_label = "Exempt"
        else:
            contract_label = "Missing"
        own_str = "; ".join(f"{o.owner} ({o.shares * 100:.1f}%)" for o in r["ownerships"])
        writer.writerow(
            [
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r["pos_status"]),
                _sanitize_csv(r["vin"]),
                _sanitize_csv(r["plate"]),
                _sanitize_csv(r["vehicle_label"]),
                "Yes" if r["is_wav"] else "No",
                _sanitize_csv(r["owner_name"]),
                f"{dist.monthly_distribution:.2f}" if dist else "",
                "Yes" if r["dist_needs_setup"] else "No",
                _sanitize_csv(own_str),
                f"{r['total_shares_pct']:.2f}%",
                _sanitize_csv(tif_enr.get_status_display()) if tif_enr else ("Missing WAV" if r["is_wav"] else "N/A"),
                tif_enr.initial_hack_up_date.isoformat() if (tif_enr and tif_enr.initial_hack_up_date) else "",
                len(r["medallion_loans"]),
                len(r["vehicle_loans"]),
                _sanitize_csv(contract_label),
                _sanitize_csv("; ".join(r["gap_labels"])),
            ]
        )
    return response


def _handle_week_lock_action(request, week_end_str: str, *, force_refresh: bool):
    """Shared handler for locking or Superuser re-locking a completed C-Suite week."""
    next_tab = (request.POST.get("next_tab") or "weekly_report").strip().lower()
    if next_tab not in ("weekly_report", "weekly_pnl", "driver_health", "medallion_pnl"):
        next_tab = "weekly_report"

    parsed_date = _parse_iso_date(week_end_str)
    if parsed_date is None:
        messages.error(request, "Invalid week ending date.")
        return redirect(reverse("csuite:dashboard") + f"?tab={next_tab}")

    res = lock_week(
        parsed_date,
        actor=request.user,
        force_refresh=force_refresh,
        require_curb=False,
    )
    if res.get("locked"):
        verb = "Re-locked" if force_refresh else "Locked"
        messages.success(
            request,
            f"{verb} Week {res['week_number']} (ending {parsed_date.isoformat()}) — "
            f"Free Cash Flow ${res['cash_flow']:.2f} across {res['meds_paid_out']} medallions.",
        )
    else:
        messages.warning(request, res.get("reason") or "Could not lock week.")

    url = reverse("csuite:dashboard") + f"?tab={next_tab}"
    if next_tab != "weekly_pnl":
        url += f"&week_end={parsed_date.isoformat()}"
    return redirect(url)


@csuite_edit_required
@require_POST
def lock_week_view(request, week_end: str):
    """Lock a completed C-Suite week into an immutable snapshot (EDIT Finance users)."""
    return _handle_week_lock_action(request, week_end, force_refresh=False)


@require_superuser
@csuite_edit_required
@require_POST
def relock_week_view(request, week_end: str):
    """Superuser-only escape hatch to refresh & re-lock a completed week from live data."""
    return _handle_week_lock_action(request, week_end, force_refresh=True)


# ============================================================================
# Profit Flow: Partner Group Tagging & CSV Export
# ============================================================================

def _profit_flow_redirect_url(request) -> str:
    params: dict[str, str] = {"tab": "profit_flow"}
    period = (request.POST.get("period") or "").strip().lower()
    if period in PROFIT_FLOW_PERIODS and period != "annual":
        params["period"] = period
    group = (request.POST.get("group") or "").strip()
    if group in VALID_PROFIT_FLOW_GROUPS and group != "all":
        params["group"] = group
    bo = (request.POST.get("bo") or "").strip()
    if bo:
        params["bo"] = bo
    return f"{reverse('csuite:dashboard')}?{urlencode(params)}"


@csuite_edit_required
@require_POST
def save_owner_partner_group(request):
    """Assign or update a Beneficial Owner / Cap-Table Owner's Partner Group."""
    display_name = (request.POST.get("display_name") or "").strip()
    partner_group = (request.POST.get("partner_group") or "").strip()
    valid_pgs = {choice[0] for choice in PartnerGroup.choices}

    if not display_name:
        messages.error(request, "Beneficial owner name is required.")
        return redirect(_profit_flow_redirect_url(request))
    if partner_group not in valid_pgs:
        messages.error(request, "Invalid partner group selection.")
        return redirect(_profit_flow_redirect_url(request))

    norm_key = normalize_beneficial_owner_key(display_name)
    with transaction.atomic():
        existing = BeneficialOwnerGroup.objects.filter(normalized_name=norm_key).first()
        old_pg = existing.partner_group if existing else PartnerGroup.UNASSIGNED
        obj, _ = BeneficialOwnerGroup.objects.update_or_create(
            normalized_name=norm_key,
            defaults={
                "display_name": display_name[:120],
                "partner_group": partner_group,
                "updated_by": request.user,
            },
        )
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id=str(obj.pk),
            action="CSUITE_OWNER_PARTNER_GROUP_UPDATED",
            diff_json={
                "display_name": obj.display_name,
                "partner_group": {"old": old_pg, "new": obj.partner_group},
            },
        )
    invalidate_csuite_cache()
    messages.success(
        request,
        f"Mapped '{obj.display_name}' to {obj.get_partner_group_display()}.",
    )
    return redirect(_profit_flow_redirect_url(request))


@csuite_edit_required
@require_POST
def save_budget_line_partner_group(request):
    """Inline-tag a Run-Rate P&L line (Executive Distributions / Add Backs) to a Partner Group."""
    line_id = (request.POST.get("line_id") or "").strip()
    partner_group = (request.POST.get("partner_group") or "").strip()
    beneficial_owner = (request.POST.get("beneficial_owner") or "").strip()[:100]
    valid_pgs = {choice[0] for choice in PartnerGroup.choices}

    if not line_id.isdigit():
        messages.error(request, "Invalid P&L line item ID.")
        return redirect(_profit_flow_redirect_url(request))
    if partner_group not in valid_pgs:
        messages.error(request, "Invalid partner group selection.")
        return redirect(_profit_flow_redirect_url(request))

    obj = get_object_or_404(RecurringLineItem, pk=int(line_id))
    old_pg = obj.partner_group
    old_bo = obj.beneficial_owner
    with transaction.atomic():
        obj.partner_group = partner_group
        obj.beneficial_owner = beneficial_owner
        obj.updated_by = request.user
        obj.save(update_fields=["partner_group", "beneficial_owner", "updated_by", "updated_at"])
        AuditLog.objects.create(
            actor=request.user,
            module="csuite",
            record_id=str(obj.pk),
            action="CSUITE_BUDGET_LINE_PARTNER_GROUP_UPDATED",
            diff_json={
                "account": obj.account,
                "partner_group": {"old": old_pg, "new": obj.partner_group},
                "beneficial_owner": {"old": old_bo, "new": obj.beneficial_owner},
            },
        )
    invalidate_csuite_cache()
    messages.success(
        request,
        f"Tagged '{obj.account}' -> {obj.get_partner_group_display()}"
        + (f" ({obj.beneficial_owner})" if obj.beneficial_owner else "")
        + ".",
    )
    return redirect(_profit_flow_redirect_url(request))


@require_module_access("csuite")
@require_GET
def export_profit_flow_csv(request):
    """Export Net Profit Flow by Partner Group & Beneficial Owner (with Base Lease memo)."""
    period = (request.GET.get("period") or "annual").strip().lower()
    if period not in PROFIT_FLOW_PERIODS:
        period = "annual"
    pf = compute_profit_flow_breakdown(period=period)
    today_str = eastern_today().isoformat()
    filename = f"csuite_profit_flow_{period}_{today_str}.csv"
    log_sensitive_access(
        request,
        module="csuite",
        action="FINANCE_EXPORT",
        record_id="export_profit_flow_csv",
        extra={"period": period, "filename": filename},
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Section",
            "Name",
            "Partner Group",
            "Period",
            "Medallions",
            "Excess Lease (> Base)",
            "Medallion Loans (> Base)",
            "Executive Distributions",
            "Add-Backs",
            "Total Net Profit Flow",
            "% of Net Profit",
            "% of Partner Split",
            "Variance vs 50/50",
            "Base Lease (Memo)",
        ]
    )
    for grp in (pf["messados"], pf["georgiton"], pf["public"], pf["other"], pf["unassigned"]):
        if grp["key"] in (PartnerGroup.OTHER, PartnerGroup.UNASSIGNED) and grp["total_annual"] == Decimal("0.00"):
            continue
        writer.writerow(
            [
                "Partner Group",
                _sanitize_csv(grp["label"]),
                _sanitize_csv(grp["label"]),
                pf["period_label"],
                f"{grp['medallions']:.2f}",
                f"{grp['excess_lease_display']:.2f}",
                f"{grp['loan_over_base_display']:.2f}",
                f"{grp['exec_dist_display']:.2f}",
                f"{grp['add_backs_display']:.2f}",
                f"{grp['total_display']:.2f}",
                f"{grp['pct_of_net_profit']:.2f}%",
                f"{grp['pct_of_partner_split']:.2f}%" if grp["pct_of_partner_split"] is not None else "",
                f"{grp['variance_display']:.2f}" if grp["variance_display"] is not None else "",
                f"{grp['base_lease_memo_display']:.2f}",
            ]
        )
    writer.writerow(
        [
            "Reconciliation",
            "Retained Free Cash Flow" if not pf["is_over_distributed"] else "Over-Distributed Deficit",
            "Retained in QML",
            pf["period_label"],
            "",
            "",
            "",
            "",
            "",
            f"{pf['retained_display']:.2f}",
            "",
            "",
            "",
            "",
        ]
    )
    writer.writerow(
        [
            "Reconciliation",
            "Current Net Profit (Total)",
            "All",
            pf["period_label"],
            "",
            f"{pf['channels'][0]['amount_display']:.2f}",
            f"{pf['channels'][1]['amount_display']:.2f}",
            f"{pf['channels'][2]['amount_display']:.2f}",
            f"{pf['channels'][3]['amount_display']:.2f}",
            f"{pf['current_net_profit_display']:.2f}",
            "100.00%",
            "",
            "",
            f"{pf['total_base_lease_memo_display']:.2f}",
        ]
    )
    for row in pf["beneficial_owners"]:
        writer.writerow(
            [
                "Beneficial Owner",
                _sanitize_csv(row["beneficial_owner"]),
                _sanitize_csv(row["partner_group_label"]),
                pf["period_label"],
                f"{row['medallions']:.2f}",
                f"{row['excess_lease_display']:.2f}",
                f"{row['loan_over_base_display']:.2f}",
                f"{row['exec_dist_display']:.2f}",
                f"{row['add_backs_display']:.2f}",
                f"{row['total_display']:.2f}",
                f"{row['pct_of_net_profit']:.2f}%",
                f"{row['pct_of_partner_split']:.2f}%" if row["pct_of_partner_split"] is not None else "",
                "",
                f"{row['base_lease_memo_display']:.2f}",
            ]
        )
    return response
