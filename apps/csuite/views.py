import csv
import uuid
import zipfile
from datetime import date
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.permissions import require_module_access, require_superuser
from apps.core.time_utils import eastern_today, format_est_datetime
from apps.csuite.curb_payments import sync_csuite_curb_payments
from apps.csuite.forms import (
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
    CsuiteSettings,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
)
from apps.csuite.permissions import csuite_edit_required, user_can_edit_csuite
from apps.csuite.services import compute_csuite_snapshot
from apps.csuite.weekly_services import (
    build_driver_health_context,
    build_weekly_report_context,
    build_weekly_series,
    compute_per_medallion_weekly_pnl,
    get_curb_settlements_and_chargebacks,
)

VALID_TABS = (
    "summary",
    "weekly_report",
    "weekly_pnl",
    "driver_health",
    "medallion_pnl",
    "budget",
    "loans",
    "ownership",
    "growth",
)
VALID_WEEKLY_PNL_SUBS = ("ledger", "settlements", "chargebacks")
VALID_LOAN_SUBS = ("medallion", "vehicle", "sba")
VALID_OWNERSHIP_SUBS = ("cap_table", "distributions", "splits")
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
    """Unified 9-tab C-Suite Financials console (Phase 1 + Phase 2 live weekly analytics)."""
    tab = (request.GET.get("tab") or "summary").strip().lower()
    if tab not in VALID_TABS:
        tab = "summary"

    snapshot = compute_csuite_snapshot()
    can_edit = user_can_edit_csuite(request.user)
    is_superuser = bool(request.user.is_superuser)
    query = (request.GET.get("q") or "").strip()
    q_lower = query.lower()
    req_week_end = _parse_iso_date(request.GET.get("week_end"))

    context = {
        "active_tab": tab,
        "snapshot": snapshot,
        "cfg": snapshot["settings"],
        "can_edit": can_edit,
        "is_superuser": is_superuser,
        "query": query,
    }

    if tab == "weekly_report":
        context["weekly_report"] = build_weekly_report_context(
            week_end=req_week_end,
            snapshot=snapshot,
        )

    elif tab == "weekly_pnl":
        sub = (request.GET.get("sub") or "ledger").strip().lower()
        if sub not in VALID_WEEKLY_PNL_SUBS:
            sub = "ledger"
        raw_year = (request.GET.get("year") or "").strip()
        req_year = int(raw_year) if raw_year.isdigit() else None
        series = build_weekly_series(year=req_year, snapshot=snapshot)
        curb_data = get_curb_settlements_and_chargebacks()
        context.update(
            {
                "weekly_pnl_sub": sub,
                "weekly_series": series,
                "curb_data": curb_data,
            }
        )

    elif tab == "driver_health":
        context["driver_health"] = build_driver_health_context(
            week_end=req_week_end,
            snapshot=snapshot,
        )

    elif tab == "medallion_pnl":
        filter_mode = (request.GET.get("filter") or "all").strip().lower()
        lender_filter = (request.GET.get("lender") or "").strip()
        context["medallion_pnl"] = compute_per_medallion_weekly_pnl(
            week_end=req_week_end,
            filter_mode=filter_mode,
            lender=lender_filter,
            query=query,
            snapshot=snapshot,
        )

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
        context.update(
            {
                "budget_rows": filtered,
                "budget_categories": categories,
                "category_filter": cat_filter,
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

        if sub == "cap_table":
            rows = snapshot["ownership"]["cap_table"]
            if q_lower:
                rows = [r for r in rows if q_lower in r["owner"].lower()]
        elif sub == "distributions":
            rows = snapshot["distributions"]["rows"]
            if q_lower:
                rows = [
                    r
                    for r in rows
                    if q_lower in r["medallion_no"].lower()
                    or q_lower in r["corporation"].lower()
                    or q_lower in r["lender"].lower()
                ]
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
            }
        )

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
                    "exec_payroll_annual": str(obj.exec_payroll_annual),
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
    title: str,
    back_url: str,
    audit_action: str,
    record_label_fn,
    delete_url: str = "",
):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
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
        form = form_class(instance=instance)

    return render(
        request,
        "csuite/record_form.html",
        {
            "form": form,
            "form_title": title,
            "back_url": back_url,
            "delete_url": delete_url,
            "is_edit": instance is not None,
        },
    )


def _crud_delete_view(request, *, model_cls, pk: int, back_url: str, audit_action: str, label_fn):
    obj = get_object_or_404(model_cls, pk=pk)
    label = label_fn(obj)
    obj_id = str(obj.pk)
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
    return _crud_form_view(
        request,
        form_class=MedallionLoanForm,
        title="Add Medallion Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=medallion",
        audit_action="CSUITE_MEDALLION_LOAN_CREATED",
        record_label_fn=lambda o: f"Medallion Loan {o.medallion_no} ({o.lender})",
    )


@csuite_edit_required
def medallion_loan_edit(request, pk: int):
    obj = get_object_or_404(MedallionLoan, pk=pk)
    return _crud_form_view(
        request,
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
    return _crud_form_view(
        request,
        form_class=VehicleLoanForm,
        title="Add Vehicle Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=vehicle",
        audit_action="CSUITE_VEHICLE_LOAN_CREATED",
        record_label_fn=lambda o: f"Vehicle Loan {o.vin}",
    )


@csuite_edit_required
def vehicle_loan_edit(request, pk: int):
    obj = get_object_or_404(VehicleLoan, pk=pk)
    return _crud_form_view(
        request,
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
    return _crud_form_view(
        request,
        form_class=SbaLoanForm,
        title="Add SBA Loan",
        back_url=reverse("csuite:dashboard") + "?tab=loans&sub=sba",
        audit_action="CSUITE_SBA_LOAN_CREATED",
        record_label_fn=lambda o: f"SBA Loan {o.loan_number}",
    )


@csuite_edit_required
def sba_loan_edit(request, pk: int):
    obj = get_object_or_404(SbaLoan, pk=pk)
    return _crud_form_view(
        request,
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
    return _crud_form_view(
        request,
        form_class=MedallionDistributionForm,
        title="Add Medallion Distribution",
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=distributions",
        audit_action="CSUITE_DISTRIBUTION_CREATED",
        record_label_fn=lambda o: f"Distribution {o.medallion_no}",
    )


@csuite_edit_required
def distribution_edit(request, pk: int):
    obj = get_object_or_404(MedallionDistribution, pk=pk)
    return _crud_form_view(
        request,
        form_class=MedallionDistributionForm,
        instance=obj,
        title=f"Edit Distribution: {obj.medallion_no}",
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=distributions",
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
def ownership_create(request):
    return _crud_form_view(
        request,
        form_class=MedallionOwnershipForm,
        title="Add Ownership Split",
        back_url=reverse("csuite:dashboard") + "?tab=ownership&sub=splits",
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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_run_rate_pnl_{today_str}.csv"'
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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_{sub}_loans_{today_str}.csv"'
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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_{sub}_{today_str}.csv"'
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
        writer.writerow(["Medallion", "Corporation", "Monthly Distribution", "Lender", "Loan Payment", "Over Reg", "Notes"])
        for r in snapshot["distributions"]["rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["corporation"]),
                    f"{r['monthly_distribution']:.2f}",
                    _sanitize_csv(r["lender"]),
                    f"{r['loan_payment']:.2f}",
                    f"{r['over_reg']:.2f}",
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
def export_weekly_pnl_csv(request):
    raw_year = (request.GET.get("year") or "").strip()
    req_year = int(raw_year) if raw_year.isdigit() else None
    series = build_weekly_series(year=req_year)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_weekly_pnl_{today_str}.csv"'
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
            "Loans",
            "Self Insurance",
            "Insider Lease",
            "Exec Distributions",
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
                f"{r['loans']:.2f}",
                f"{r['self_insurance']:.2f}",
                f"{r['insider_lease_payments']:.2f}",
                f"{r['exec_distributions']:.2f}",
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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_curb_settlements_{today_str}.csv"'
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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="csuite_medallion_pnl_{wk_str}.csv"'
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
