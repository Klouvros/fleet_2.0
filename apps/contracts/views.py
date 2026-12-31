import csv
import os
from collections import Counter, defaultdict
from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from apps.contracts.forms import (
    ContractAlertSettingsForm,
    ContractUploadForm,
    get_active_owner_contract,
)
from apps.contracts.models import (
    ContractAlertSettings,
    ContractDocument,
    OwnerContract,
    OwnerContractExemption,
)
from apps.core.models import AuditLog
from apps.contracts.permissions import (
    contracts_admin_required,
    contracts_write_required,
    user_can_write_contracts,
    user_is_contract_admin,
)
from apps.contracts.services import (
    delete_owner_contract,
    exempt_owner_from_contract,
    get_bekmans_roster_audit,
    remove_owner_contract_exemption,
    sanitize_csv_cell,
    save_contract_upload,
    toggle_contract_auto_email,
)
from apps.core.permissions import admin_required, require_module_access
from apps.core.sorting import apply_table_sort
from apps.pos_mirror.models import PosMedallion, PosOwner


def _load_active_medallions_by_owner() -> dict[int, list[dict]]:
    """Roll up live active POS medallions by owner_id in Python without cross-schema FKs."""
    medallions_by_owner: dict[int, list[dict]] = defaultdict(list)

    rows = (
        PosMedallion.objects.active()
        .values("owner_id", "medallion_no", "status", "plate")
        .order_by("medallion_no", "taxi_id")
    )
    for row in rows:
        medallions_by_owner[row["owner_id"]].append(row)

    return medallions_by_owner


def _parse_owner_id(raw_value) -> int | None:
    if raw_value in (None, ""):
        return None
    try:
        parsed = int(raw_value)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _build_prefill_initial(
    owner_id: int | None,
) -> tuple[dict, OwnerContract | None, PosOwner | None, list[dict]]:
    """Build initial form data from latest non-terminated OwnerContract if present, else PosOwner."""
    if owner_id is None:
        return {
            "doc_type": ContractDocument.DocType.NEW,
            "status": OwnerContract.Status.EXECUTED,
            "auto_renew": True,
            "renewal_term_months": 12,
            "notice_days": 60,
            "auto_email_enabled": False,
        }, None, None, []

    existing = (
        OwnerContract.objects.select_related("current_doc")
        .prefetch_related("documents__uploaded_by")
        .filter(pos_owner_id=owner_id)
        .exclude(status=OwnerContract.Status.TERMINATED)
        .order_by("status", "-updated_at", "-id")
        .first()
    )
    pos_owner = PosOwner.objects.filter(owner_id=owner_id).first()
    owner_medallions = list(
        PosMedallion.objects.active()
        .filter(owner_id=owner_id)
        .values("medallion_no", "plate", "status")
        .order_by("medallion_no", "taxi_id")
    )

    if existing:
        initial = {
            "pos_owner_id": existing.pos_owner_id,
            "doc_type": ContractDocument.DocType.RENEWAL,
            "status": existing.status,
            "counterparty_name": existing.counterparty_name,
            "officer_name": existing.officer_name,
            "counterparty_email": existing.counterparty_email,
            "counterparty_phone": existing.counterparty_phone,
            "effective_date": existing.effective_date,
            "expiration_date": existing.expiration_date,
            "auto_renew": existing.auto_renew,
            "renewal_term_months": existing.renewal_term_months,
            "notice_days": existing.notice_days,
            "auto_email_enabled": existing.auto_email_enabled,
            "notes": "",
        }
        return initial, existing, pos_owner, owner_medallions

    initial = {
        "pos_owner_id": owner_id,
        "doc_type": ContractDocument.DocType.NEW,
        "status": OwnerContract.Status.EXECUTED,
        "auto_renew": True,
        "renewal_term_months": 12,
        "notice_days": 60,
        "auto_email_enabled": False,
    }
    if pos_owner:
        initial["counterparty_name"] = pos_owner.owner_name
        initial["officer_name"] = pos_owner.officer_name or ""
        initial["counterparty_email"] = pos_owner.corp_email or ""
        initial["counterparty_phone"] = pos_owner.cell_phone or pos_owner.phone or ""

    return initial, None, pos_owner, owner_medallions


@require_module_access("contracts")
@require_GET
def contracts_dashboard(request):
    today = timezone.localdate()
    urgent_limit = today + timedelta(days=14)
    review_limit = today + timedelta(days=60)

    tab = request.GET.get("tab", "tracked").strip().lower()
    if tab not in ("tracked", "missing", "exempt", "cleanup"):
        tab = "tracked"

    query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip().upper()
    window = request.GET.get("window", "").strip().lower()
    if window not in ("urgent", "review", "auto_email"):
        window = ""
    archive_filter = request.GET.get("archive_filter", "all").strip().lower()
    if archive_filter not in ("all", "open_contract", "safe"):
        archive_filter = "all"

    roster_audit = get_bekmans_roster_audit()

    medallions_by_owner = _load_active_medallions_by_owner()

    all_contracts = OwnerContract.objects.all()
    tracked_owner_ids = set(all_contracts.values_list("pos_owner_id", flat=True))
    covered_owner_ids = set(
        all_contracts.filter(
            status__in=[OwnerContract.Status.EXECUTED, OwnerContract.Status.EXPIRED]
        ).values_list("pos_owner_id", flat=True)
    )

    exemptions_by_owner = {
        ex.pos_owner_id: ex
        for ex in OwnerContractExemption.objects.select_related("exempted_by")
    }
    exempt_owner_ids = set(exemptions_by_owner.keys())

    active_owners_qs = PosOwner.objects.with_active_medallions()
    missing_owners_qs = active_owners_qs.exclude(owner_id__in=covered_owner_ids).exclude(
        owner_id__in=exempt_owner_ids
    )
    # Keep all existing OwnerContractExemption records visible for Admin/Ops review or removal
    exempt_owners_qs = PosOwner.objects.filter(owner_id__in=exempt_owner_ids)

    pos_owners_by_id = {
        owner.owner_id: owner
        for owner in PosOwner.objects.filter(owner_id__in=tracked_owner_ids)
    }

    executed_contracts = all_contracts.filter(status=OwnerContract.Status.EXECUTED)
    auto_renewing_q = Q(
        auto_renew=True,
        notice_cutoff_date__lt=today,
        expiration_date__gte=today,
    )

    kpis = {
        "total_tracked": all_contracts.count(),
        "uncontracted_active": missing_owners_qs.count(),
        "exempt_count": exempt_owners_qs.count(),
        "urgent_count": executed_contracts.filter(
            notice_cutoff_date__lte=urgent_limit
        )
        .exclude(auto_renewing_q)
        .count(),
        "review_window_count": executed_contracts.filter(
            notice_cutoff_date__gt=urgent_limit,
            notice_cutoff_date__lte=review_limit,
        ).count(),
        "auto_email_enabled": all_contracts.filter(auto_email_enabled=True).count(),
    }

    # Find owner_ids whose live active medallions match the search query
    matching_medallion_owner_ids: set[int] = set()
    if query:
        q_lower = query.lower()
        for owner_id, meds in medallions_by_owner.items():
            if any(q_lower in (m["medallion_no"] or "").lower() for m in meds):
                matching_medallion_owner_ids.add(owner_id)

    contracts_qs = all_contracts.select_related("current_doc").order_by(
        "notice_cutoff_date", "counterparty_name"
    )
    if query:
        contract_q = (
            Q(counterparty_name__icontains=query)
            | Q(officer_name__icontains=query)
            | Q(counterparty_email__icontains=query)
            | Q(pos_owner_id__in=matching_medallion_owner_ids)
        )
        parsed_q_int = _parse_owner_id(query)
        if parsed_q_int is not None:
            contract_q |= Q(pos_owner_id=parsed_q_int)
        contracts_qs = contracts_qs.filter(contract_q)
    if status_filter and status_filter in OwnerContract.Status.values:
        contracts_qs = contracts_qs.filter(status=status_filter)
    if window == "urgent":
        contracts_qs = contracts_qs.filter(
            status=OwnerContract.Status.EXECUTED,
            notice_cutoff_date__lte=urgent_limit,
        ).exclude(auto_renewing_q)
    elif window == "review":
        contracts_qs = contracts_qs.filter(
            status=OwnerContract.Status.EXECUTED,
            notice_cutoff_date__gt=urgent_limit,
            notice_cutoff_date__lte=review_limit,
        )
    elif window == "auto_email":
        contracts_qs = contracts_qs.filter(auto_email_enabled=True)

    contract_rows = []
    for contract in contracts_qs:
        meds = medallions_by_owner.get(contract.pos_owner_id, [])
        pos_owner = pos_owners_by_id.get(contract.pos_owner_id)
        contract_rows.append(
            {
                "contract": contract,
                "medallions": meds,
                "medallion_count": len(meds),
                "medallion_numbers": [m["medallion_no"] for m in meds],
                "pos_owner_inactive": bool(pos_owner and not pos_owner.is_active),
            }
        )

    def _filter_pos_owner_qs(qs):
        if not query:
            return qs.order_by("owner_name", "owner_id")
        owner_q = (
            Q(owner_name__icontains=query)
            | Q(officer_name__icontains=query)
            | Q(corp_email__icontains=query)
            | Q(owner_id__in=matching_medallion_owner_ids)
        )
        parsed_q_int = _parse_owner_id(query)
        if parsed_q_int is not None:
            owner_q |= Q(owner_id=parsed_q_int)
        return qs.filter(owner_q).order_by("owner_name", "owner_id")

    missing_owner_rows = []
    for owner in _filter_pos_owner_qs(missing_owners_qs):
        meds = medallions_by_owner.get(owner.owner_id, [])
        missing_owner_rows.append(
            {
                "owner": owner,
                "medallions": meds,
                "medallion_count": len(meds),
                "medallion_numbers": [m["medallion_no"] for m in meds],
            }
        )

    exempt_owner_rows = []
    for owner in _filter_pos_owner_qs(exempt_owners_qs):
        meds = medallions_by_owner.get(owner.owner_id, [])
        exempt_owner_rows.append(
            {
                "owner": owner,
                "exemption": exemptions_by_owner[owner.owner_id],
                "medallions": meds,
                "medallion_count": len(meds),
                "medallion_numbers": [m["medallion_no"] for m in meds],
            }
        )

    cleanup_inactive_rows = roster_audit["inactive_owners_with_active_meds"]
    cleanup_orphan_medallions = roster_audit["orphan_active_medallions"]
    cleanup_archive_rows = roster_audit["active_owners_zero_meds"]

    if query:
        q_lower = query.lower()
        cleanup_inactive_rows = [
            item
            for item in cleanup_inactive_rows
            if q_lower in (item["owner_name"] or "").lower()
            or q_lower in (item["officer_name"] or "").lower()
            or any(q_lower in (m or "").lower() for m in item["active_medallion_nos"])
        ]
        cleanup_orphan_medallions = [
            item
            for item in cleanup_orphan_medallions
            if q_lower in (item["medallion_no"] or "").lower()
        ]
        cleanup_archive_rows = [
            item
            for item in cleanup_archive_rows
            if q_lower in (item["owner_name"] or "").lower()
            or q_lower in (item["officer_name"] or "").lower()
        ]

    if archive_filter == "open_contract":
        cleanup_archive_rows = [
            item
            for item in cleanup_archive_rows
            if item["archive_readiness"] == "HAS_OPEN_CONTRACT"
        ]
    elif archive_filter == "safe":
        cleanup_archive_rows = [
            item
            for item in cleanup_archive_rows
            if item["archive_readiness"] == "SAFE_TO_ARCHIVE"
        ]

    sort_state = {"sort": "", "dir": "asc", "sort_param": "sort", "dir_param": "dir"}
    if tab == "missing":
        missing_owner_rows, sort_state = apply_table_sort(
            missing_owner_rows,
            request,
            {
                "owner": "owner.owner_name",
                "officer": "owner.officer_name",
                "medallions": "medallion_count",
                "contact": "owner.corp_email",
            },
        )
    elif tab == "exempt":
        exempt_owner_rows, sort_state = apply_table_sort(
            exempt_owner_rows,
            request,
            {
                "owner": "owner.owner_name",
                "officer": "owner.officer_name",
                "medallions": "medallion_count",
                "reason": "exemption.reason",
                "exempted": "exemption.exempted_at",
            },
        )
    elif tab == "tracked":
        contract_rows, sort_state = apply_table_sort(
            contract_rows,
            request,
            {
                "owner": "contract.counterparty_name",
                "officer": "contract.officer_name",
                "medallions": "medallion_count",
                "status": "contract.status",
                "cutoff": "contract.notice_cutoff_date",
                "expiration": "contract.expiration_date",
                "auto_renew": "contract.auto_renew",
                "auto_email": "contract.auto_email_enabled",
            },
        )

    context = {
        "tab": tab,
        "query": query,
        "status_filter": status_filter,
        "window": window,
        "archive_filter": archive_filter,
        "status_choices": OwnerContract.Status.choices,
        "kpis": kpis,
        "contract_rows": contract_rows,
        "missing_owner_rows": missing_owner_rows,
        "exempt_owner_rows": exempt_owner_rows,
        "roster_audit": roster_audit,
        "cleanup_inactive_rows": cleanup_inactive_rows,
        "cleanup_orphan_medallions": cleanup_orphan_medallions,
        "cleanup_archive_rows": cleanup_archive_rows,
        "sort_state": sort_state,
        "can_write": user_can_write_contracts(request.user),
        "is_contract_admin": user_is_contract_admin(request.user),
    }

    if request.headers.get("HX-Request") == "true":
        return render(request, "contracts/_contracts_table.html", context)

    return render(request, "contracts/dashboard.html", context)


@require_module_access("contracts")
@contracts_write_required
def upload_contract(request, owner_id: int | None = None):
    is_admin = user_is_contract_admin(request.user)
    selected_owner_id = (
        owner_id
        if owner_id is not None
        else _parse_owner_id(request.POST.get("pos_owner_id") or request.GET.get("owner_id"))
    )

    if request.method == "POST":
        form = ContractUploadForm(request.POST, request.FILES, user=request.user)
        existing_contract = (
            get_active_owner_contract(selected_owner_id)
            if selected_owner_id is not None
            else None
        )
        pos_owner = (
            PosOwner.objects.filter(owner_id=selected_owner_id).first()
            if selected_owner_id is not None
            else None
        )
        owner_medallions = (
            list(
                PosMedallion.objects.active()
                .filter(owner_id=selected_owner_id)
                .values("medallion_no", "plate", "status")
                .order_by("medallion_no", "taxi_id")
            )
            if selected_owner_id is not None
            else []
        )

        if form.is_valid():
            contract, document = save_contract_upload(
                user=request.user,
                cleaned_data=form.cleaned_data,
            )
            messages.success(
                request,
                f"Saved contract for {contract.counterparty_name} "
                f"({document.doc_type} v{document.version_number}).",
            )
            return redirect("contracts_detail", contract_id=contract.id)
    else:
        initial, existing_contract, pos_owner, owner_medallions = _build_prefill_initial(
            selected_owner_id
        )
        form = ContractUploadForm(initial=initial, user=request.user)

    # Dropdown shows active, non-exempt Bekman's owners with >=1 active medallion,
    # plus the existing contract's owner if editing/renewing a contract whose owner went inactive or now has 0 active medallions.
    exempt_owner_ids = set(
        OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
    )
    eligible_owner_ids = set(
        PosOwner.objects.with_active_medallions()
        .exclude(owner_id__in=exempt_owner_ids)
        .values_list("owner_id", flat=True)
    )
    if existing_contract is not None:
        eligible_owner_ids.add(existing_contract.pos_owner_id)
    elif selected_owner_id is not None and (
        OwnerContract.objects.filter(pos_owner_id=selected_owner_id).exists()
        or PosMedallion.objects.active().filter(owner_id=selected_owner_id).exists()
    ):
        eligible_owner_ids.add(selected_owner_id)

    dropdown_owners = list(
        PosOwner.objects.filter(owner_id__in=eligible_owner_ids).order_by(
            "owner_name", "officer_name", "owner_id"
        )
    )
    owner_name_counts = Counter(
        (o.owner_name or "").strip().lower() for o in dropdown_owners
    )
    pos_owners = []
    for o in dropdown_owners:
        norm_name = (o.owner_name or "").strip().lower()
        label = o.owner_name
        if owner_name_counts[norm_name] > 1 and o.officer_name:
            label = f"{label} ({o.officer_name})"
        if not o.is_active:
            label = f"{label} [Bekman's Inactive]"
        pos_owners.append(
            {
                "owner_id": o.owner_id,
                "owner_name": o.owner_name,
                "officer_name": o.officer_name,
                "status": o.status,
                "is_active": o.is_active,
                "display_label": label,
            }
        )

    current_doc_url = (
        reverse("contracts_document_pdf", kwargs={"doc_id": existing_contract.current_doc_id})
        if existing_contract and existing_contract.current_doc_id
        else ""
    )
    documents = existing_contract.documents.all() if existing_contract else []

    context = {
        "form": form,
        "selected_owner_id": selected_owner_id,
        "existing_contract": existing_contract,
        "pos_owner": pos_owner,
        "pos_owners": pos_owners,
        "owner_medallions": owner_medallions,
        "documents": documents,
        "current_doc_url": current_doc_url,
        "is_contract_admin": is_admin,
    }
    return render(request, "contracts/upload.html", context)


@require_module_access("contracts")
@contracts_write_required
@require_GET
def htmx_prefill(request):
    owner_id = _parse_owner_id(
        request.GET.get("owner_id") or request.GET.get("pos_owner_id")
    )
    initial, existing_contract, pos_owner, owner_medallions = _build_prefill_initial(owner_id)
    form = ContractUploadForm(initial=initial, user=request.user)

    current_doc_url = (
        reverse("contracts_document_pdf", kwargs={"doc_id": existing_contract.current_doc_id})
        if existing_contract and existing_contract.current_doc_id
        else ""
    )
    documents = existing_contract.documents.all() if existing_contract else []

    context = {
        "form": form,
        "selected_owner_id": owner_id,
        "existing_contract": existing_contract,
        "pos_owner": pos_owner,
        "owner_medallions": owner_medallions,
        "documents": documents,
        "current_doc_url": current_doc_url,
        "is_contract_admin": user_is_contract_admin(request.user),
    }
    return render(request, "contracts/_upload_form_panel.html", context)


@require_module_access("contracts")
@require_GET
def contract_detail(request, contract_id: int):
    contract = get_object_or_404(
        OwnerContract.objects.select_related("current_doc", "updated_by").prefetch_related(
            "documents__uploaded_by",
            "alert_logs",
        ),
        pk=contract_id,
    )
    pos_owner = PosOwner.objects.filter(owner_id=contract.pos_owner_id).first()
    owner_medallions = list(
        PosMedallion.objects.active()
        .filter(owner_id=contract.pos_owner_id)
        .values("medallion_no", "plate", "status", "tlc_inspection_due")
        .order_by("medallion_no", "taxi_id")
    )
    current_doc_url = (
        reverse("contracts_document_pdf", kwargs={"doc_id": contract.current_doc_id})
        if contract.current_doc_id
        else ""
    )

    context = {
        "contract": contract,
        "pos_owner": pos_owner,
        "pos_owner_inactive": bool(pos_owner and not pos_owner.is_active),
        "owner_medallions": owner_medallions,
        "documents": contract.documents.all(),
        "alert_logs": contract.alert_logs.all()[:50],
        "current_doc_url": current_doc_url,
        "can_write": user_can_write_contracts(request.user),
        "is_contract_admin": user_is_contract_admin(request.user),
    }
    return render(request, "contracts/detail.html", context)


@require_module_access("contracts")
@contracts_write_required
@require_POST
def toggle_auto_email(request, contract_id: int):
    contract = get_object_or_404(OwnerContract, pk=contract_id)
    contract = toggle_contract_auto_email(user=request.user, contract=contract)

    if request.headers.get("HX-Request") == "true":
        return render(
            request,
            "contracts/_auto_email_toggle.html",
            {"contract": contract, "can_write": True},
        )

    messages.success(
        request,
        f"Auto-email {'enabled' if contract.auto_email_enabled else 'disabled'} "
        f"for {contract.counterparty_name}.",
    )
    next_url = request.POST.get("next") or reverse("contracts_dashboard")
    return redirect(next_url)


@require_module_access("contracts")
@contracts_admin_required
@require_POST
def delete_contract(request, contract_id: int):
    contract = get_object_or_404(OwnerContract, pk=contract_id)
    owner_name = contract.counterparty_name
    delete_owner_contract(user=request.user, contract=contract)
    messages.success(
        request,
        f"Deleted contract for {owner_name} and removed stored PDFs.",
    )
    return redirect("contracts_dashboard")


@require_module_access("contracts")
@contracts_write_required
@require_POST
def exempt_owner(request, pos_owner_id: int):
    reason = request.POST.get("reason", "Executive / No Contract Required")
    pos_owner = PosOwner.objects.filter(owner_id=pos_owner_id).first()
    owner_label = pos_owner.owner_name if pos_owner else "Owner"
    exemption, created = exempt_owner_from_contract(
        user=request.user,
        pos_owner_id=pos_owner_id,
        reason=reason,
    )
    if created:
        messages.success(
            request,
            f"{owner_label} marked exempt ({exemption.reason}).",
        )
    else:
        messages.info(request, f"{owner_label} is already exempt.")

    next_url = request.POST.get("next") or (reverse("contracts_dashboard") + "?tab=missing")
    return redirect(next_url)


@require_module_access("contracts")
@contracts_write_required
@require_POST
def remove_exemption(request, pos_owner_id: int):
    pos_owner = PosOwner.objects.filter(owner_id=pos_owner_id).first()
    owner_label = pos_owner.owner_name if pos_owner else "Owner"
    removed = remove_owner_contract_exemption(
        user=request.user,
        pos_owner_id=pos_owner_id,
    )
    if removed:
        messages.success(request, f"Removed contract exemption for {owner_label}.")
    else:
        messages.info(request, f"No active exemption found for {owner_label}.")

    next_url = request.POST.get("next") or (reverse("contracts_dashboard") + "?tab=exempt")
    return redirect(next_url)


@require_module_access("contracts")
@require_GET
@xframe_options_sameorigin
def stream_contract_pdf(request, doc_id: int):
    document = get_object_or_404(ContractDocument, pk=doc_id)
    if not document.pdf_file:
        raise Http404("Contract PDF file not found.")

    try:
        from botocore.exceptions import ClientError
    except ImportError:
        ClientError = None  # type: ignore[assignment]

    try:
        # Stream strictly via storage API (.open("rb")) — never touch .path (fails on S3/Spaces)
        file_handle = document.pdf_file.open("rb")
    except FileNotFoundError as exc:
        raise Http404("Contract PDF file missing on storage.") from exc
    except Exception as exc:
        if ClientError is not None and isinstance(exc, ClientError):
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            if error_code in ("NoSuchKey", "404", "NotFound"):
                raise Http404("Contract PDF object missing on Spaces storage.") from exc
        raise

    filename = os.path.basename(document.pdf_file.name)
    response = FileResponse(file_handle, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


@admin_required
def contract_alert_settings_view(request):
    """Admin-only configuration page for Owner Contract alerts (/ops/settings/contracts/)."""
    cfg = ContractAlertSettings.get_solo()
    tracked_fields = (
        "ops_emails",
        "mgmt_emails",
        "mgmt_sms_numbers",
        "urgent_window_days",
        "review_window_days",
        "monday_heartbeat_enabled",
        "sms_alerts_enabled",
    )
    if request.method == "POST":
        before = {f: getattr(cfg, f) for f in tracked_fields}
        form = ContractAlertSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                diff = {
                    f: {"old": before[f], "new": getattr(obj, f)}
                    for f in tracked_fields
                    if before[f] != getattr(obj, f)
                }
                AuditLog.objects.create(
                    actor=request.user,
                    module="contracts",
                    record_id="contract_alert_settings",
                    action="CONTRACT_ALERT_SETTINGS_UPDATED",
                    diff_json={"changed_fields": diff},
                )
            messages.success(request, "Saved Owner Contract alert settings.")
            return redirect("contracts_settings:settings")
    else:
        form = ContractAlertSettingsForm(instance=cfg)

    return render(
        request,
        "contracts/settings.html",
        {"config": cfg, "form": form},
    )


@require_module_access("contracts")
@require_GET
def export_bekmans_cleanup_csv(request):
    """Export Bekman's Data Hygiene / Cleanup audit rows as an Excel-safe CSV (no numeric owner IDs)."""
    audit = get_bekmans_roster_audit()
    today_str = timezone.localdate().isoformat()

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="bekmans-cleanup-{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Issue Type",
            "Priority",
            "Owner Name",
            "Officer",
            "Bekman's Status",
            "Active Medallion Count",
            "Active Medallion Numbers",
            "Historical Meds Count",
            "Fleet 2.0 Status",
            "Recommended Action",
        ]
    )

    for item in audit["inactive_owners_with_active_meds"]:
        writer.writerow(
            [
                sanitize_csv_cell("Inactive Owner With Active Medallions"),
                sanitize_csv_cell("Critical"),
                sanitize_csv_cell(item["owner_name"]),
                sanitize_csv_cell(item["officer_name"]),
                sanitize_csv_cell(item["bekmans_status"]),
                item["active_medallion_count"],
                sanitize_csv_cell(", ".join(item["active_medallion_nos"])),
                "",
                sanitize_csv_cell(item["fleet_status"]),
                sanitize_csv_cell(
                    "Reactivate owner or transfer active medallions in Bekman's"
                ),
            ]
        )

    for orphan in audit["orphan_active_medallions"]:
        writer.writerow(
            [
                sanitize_csv_cell("Orphan Active Medallion"),
                sanitize_csv_cell("Critical"),
                sanitize_csv_cell("No Matching Owner in Bekman's"),
                "",
                sanitize_csv_cell(orphan["status"]),
                1,
                sanitize_csv_cell(orphan["medallion_no"]),
                "",
                sanitize_csv_cell("Unlinked"),
                sanitize_csv_cell("Assign medallion to an active owner in Bekman's"),
            ]
        )

    for item in audit["active_owners_zero_meds"]:
        has_open = item["archive_readiness"] == "HAS_OPEN_CONTRACT"
        writer.writerow(
            [
                sanitize_csv_cell("Active Owner With 0 Active Medallions"),
                sanitize_csv_cell("High" if has_open else "Standard"),
                sanitize_csv_cell(item["owner_name"]),
                sanitize_csv_cell(item["officer_name"]),
                sanitize_csv_cell(item["bekmans_status"]),
                0,
                "",
                item["inactive_medallion_count"],
                sanitize_csv_cell(item["fleet_status"]),
                sanitize_csv_cell(
                    "Terminate open Fleet 2.0 contract before archiving owner in Bekman's"
                    if has_open
                    else "Archive owner in Bekman's"
                ),
            ]
        )

    return response


@admin_required
def contract_alert_settings_view(request):
    """Admin-only configuration page for Owner Contract alerts (/ops/settings/contracts/)."""
    cfg = ContractAlertSettings.get_solo()
    tracked_fields = (
        "ops_emails",
        "mgmt_emails",
        "mgmt_sms_numbers",
        "urgent_window_days",
        "review_window_days",
        "monday_heartbeat_enabled",
        "sms_alerts_enabled",
    )
    if request.method == "POST":
        before = {f: getattr(cfg, f) for f in tracked_fields}
        form = ContractAlertSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                diff = {
                    f: {"old": before[f], "new": getattr(obj, f)}
                    for f in tracked_fields
                    if before[f] != getattr(obj, f)
                }
                AuditLog.objects.create(
                    actor=request.user,
                    module="contracts",
                    record_id="contract_alert_settings",
                    action="CONTRACT_ALERT_SETTINGS_UPDATED",
                    diff_json={"changed_fields": diff},
                )
            messages.success(request, "Saved Owner Contract alert settings.")
            return redirect("contracts_settings:settings")
    else:
        form = ContractAlertSettingsForm(instance=cfg)

    return render(
        request,
        "contracts/settings.html",
        {"config": cfg, "form": form},
    )
