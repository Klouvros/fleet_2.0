import csv
from decimal import Decimal
from pathlib import Path
import uuid
import zipfile

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.csuite.models import CsuiteSettings
from apps.insurance.forms import (
    InsuranceSettingsForm,
    LiabilityPolicyForm,
    MedallionSurchargeForm,
    WorkersCompPolicyForm,
)
from apps.insurance.importers import (
    import_hereford_statement,
    preload_insurance_workbook,
    preload_wc_workbook,
)
from apps.insurance.models import (
    InsuranceSettings,
    LiabilityPolicy,
    MedallionSurcharge,
    WorkersCompDueItem,
    WorkersCompPolicy,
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
    build_surcharge_medallion_board,
    compute_liability_summary,
    compute_wc_summary,
    get_medallion_drawer_context,
)

FINANCE_TABS = ("summary", "liability", "wc", "settings")
WC_SUBS = ("policies", "allocation", "due")
OPS_TABS = ("surcharges", "ddc", "not_approved", "accidents")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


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
    maps = _load_bekmans_insurance_maps()
    query = (request.GET.get("q") or "").strip()

    lease_type_filter = (request.GET.get("lease_type") or "").strip() if tab == "liability" else ""
    flag_filter = (request.GET.get("flag") or "").strip() if tab == "liability" else ""
    wc_sub = (request.GET.get("sub") or "policies").strip().lower()
    if wc_sub not in WC_SUBS:
        wc_sub = "policies"
    wc_filter = (request.GET.get("filter") or "all").strip().lower() if tab == "wc" else "all"

    liab_summary = compute_liability_summary(
        cfg,
        lease_type_filter=lease_type_filter,
        flag_filter=flag_filter,
        query=query if tab == "liability" else "",
        bekmans_maps=maps,
    )
    wc_summary = compute_wc_summary(
        filter_mode=wc_filter,
        query=query if tab == "wc" else "",
        bekmans_maps=maps,
    )

    combined_annual = (
        Decimal(liab_summary["total_annual_premium"]) + Decimal(wc_summary["total_wc_annual"])
    ).quantize(Decimal("0.01"))
    combined_net_annual = (
        Decimal(liab_summary["total_annual_net"]) + Decimal(wc_summary["total_wc_annual"])
    ).quantize(Decimal("0.01"))

    context = {
        "active_tab": tab,
        "cfg": cfg,
        "csuite_cfg": csuite_cfg,
        "liab": liab_summary,
        "wc": wc_summary,
        "wc_sub": wc_sub,
        "wc_filter": wc_filter,
        "lease_type_filter": lease_type_filter,
        "flag_filter": flag_filter,
        "query": query,
        "combined_annual": combined_annual,
        "combined_net_annual": combined_net_annual,
        "can_edit": user_can_edit_insurance_finance(request.user),
        "is_superuser": bool(request.user.is_superuser),
        "can_view_ops_surcharges": user_can_view_insurance_ops(request.user),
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
                            f"{c['surcharges']} Surcharges.",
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
            target_tab = "liability" if res["statement_type"] == "liability" else "wc"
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
        },
    )


@insurance_finance_edit_required
@require_POST
def save_insurance_settings(request):
    cfg = InsuranceSettings.get_solo()
    form = InsuranceSettingsForm(request.POST, instance=cfg)
    if form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            obj.save()
            AuditLog.objects.create(
                actor=request.user,
                module="insurance_finance",
                record_id="insurance_settings",
                action="INSURANCE_SETTINGS_UPDATED",
                diff_json={
                    "base_rate_mod": str(obj.base_rate_mod),
                    "base_rate_dov": str(obj.base_rate_dov),
                    "base_rate_manager": str(obj.base_rate_manager),
                    "base_rate_wkly": str(obj.base_rate_wkly),
                    "base_rate_default": str(obj.base_rate_default),
                    "broker_commission_pct": str(obj.broker_commission_pct),
                },
            )
        messages.success(request, "Saved Insurance base rates & broker commission settings.")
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
    messages.success(request, f"Marked WC Due {item.policy_number} as Paid / Resolved.")
    return redirect(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due")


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
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_liability_policies_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Derived Policy",
            "Policy Number",
            "Medallion",
            "Insured Name",
            "Lease Type",
            "Effective Date",
            "Annual Premium",
            "Regular Base Rate",
            "Carrier Surcharge / Yr",
            "Carrier Surcharge / Wk",
            "Billed QML / Wk",
            "Unrecovered Gap / Yr",
        ]
    )
    for r in liab["rows"]:
        writer.writerow(
            [
                _sanitize_csv(r["derived_policy"]),
                _sanitize_csv(r["policy_number"]),
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r["insured_name"]),
                _sanitize_csv(r["lease_type"]),
                r["effective_date"].isoformat() if r["effective_date"] else "",
                f"{r['annual_premium']:.2f}",
                f"{r['regular_rate']:.2f}",
                f"{r['carrier_surcharge_annual']:.2f}",
                f"{r['carrier_surcharge_weekly']:.2f}",
                f"{r['billed_weekly']:.2f}",
                f"{r['gap_annual']:.2f}",
            ]
        )
    return response


@insurance_finance_access
@require_GET
def export_wc_csv(request):
    sub = (request.GET.get("sub") or "policies").strip().lower()
    wc = compute_wc_summary(
        filter_mode=(request.GET.get("filter") or "all").strip().lower(),
        query=(request.GET.get("q") or "").strip(),
    )
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_wc_{sub}_{today_str}.csv"'
    writer = csv.writer(response)
    if sub == "allocation":
        writer.writerow(["Medallion", "Owner", "Lease Type", "WC Policy", "Insured Name", "Price / Medallion / Yr", "Status"])
        for r in wc["allocation_rows"]:
            writer.writerow(
                [
                    _sanitize_csv(r["medallion_no"]),
                    _sanitize_csv(r["owner_name"]),
                    _sanitize_csv(r["lease_type"]),
                    _sanitize_csv(r["wc_policy_no"]),
                    _sanitize_csv(r["insured_name"]),
                    f"{r['price_per_medallion']:.2f}",
                    "Missing WC" if r["is_missing"] else "Covered",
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

@insurance_ops_access
@require_GET
def ops_dashboard(request):
    """Medallion-First Surcharges workspace (with Phase 2 scaffolding tabs)."""
    tab = (request.GET.get("tab") or "surcharges").strip().lower()
    if tab not in OPS_TABS:
        tab = "surcharges"

    filter_mode = (request.GET.get("filter") or "all").strip().lower()
    query = (request.GET.get("q") or "").strip()
    board = build_surcharge_medallion_board(filter_mode=filter_mode, query=query)

    return render(
        request,
        "insurance/ops_dashboard.html",
        {
            "active_tab": tab,
            "board": board,
            "query": query,
            "can_edit": user_can_edit_insurance_ops(request.user),
            "reason_choices": MedallionSurcharge.REASON_CHOICES,
        },
    )


@insurance_ops_access
@require_GET
def surcharge_medallion_drawer(request, medallion_no: str):
    """HTMX fragment rendering the slide-over medallion surcharge management drawer."""
    ctx = get_medallion_drawer_context(medallion_no)
    ctx["can_edit"] = user_can_edit_insurance_ops(request.user)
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
    query = (request.GET.get("q") or "").strip()
    board = build_surcharge_medallion_board(filter_mode=filter_mode, query=query)
    today_str = eastern_today().isoformat()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="insurance_surcharges_{today_str}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Medallion",
            "Lease Type",
            "Current Drivers",
            "Carrier Surcharge / Wk",
            "Carrier Surcharge / Yr",
            "QML Billed / Wk",
            "QML Billed / Yr",
            "Bekman's Note / Wk",
            "Bekman's Cross-Check",
            "Reasons",
            "Earliest Expiration",
            "Flags",
        ]
    )
    for r in board["rows"]:
        drv_str = "; ".join(f"{d['name']} ({d['hack']})" for d in r["drivers"])
        flags = []
        if r["under_charged"]:
            flags.append("Under-Charged")
        if r["should_not_be_surcharged"]:
            flags.append("Should Not Be Surcharged")
        if r["bekmans_mismatch"]:
            flags.append(r["cross_check_status"])
        if r["driver_switched_or_left"]:
            flags.append("Driver Switched/Left")
        if r["expiring_soon"]:
            flags.append("Expiring <=30d")
        writer.writerow(
            [
                _sanitize_csv(r["medallion_no"]),
                _sanitize_csv(r["lease_type"]),
                _sanitize_csv(drv_str),
                f"{r['carrier_surcharge_weekly']:.2f}",
                f"{r['carrier_surcharge_annual']:.2f}",
                f"{r['qml_weekly']:.2f}",
                f"{r['qml_annual']:.2f}",
                f"{r['bekmans_weekly']:.2f}",
                _sanitize_csv(r["cross_check_status"]),
                _sanitize_csv(", ".join(r["reason_labels"])),
                r["earliest_expiration"].isoformat() if r["earliest_expiration"] else "",
                _sanitize_csv("; ".join(flags)),
            ]
        )
    return response
