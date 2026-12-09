import os
from datetime import timedelta

from django.contrib import messages
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from apps.contracts.forms import ContractUploadForm
from apps.contracts.models import ContractDocument, MedallionContract
from apps.contracts.permissions import (
    contracts_write_required,
    user_can_write_contracts,
    user_is_contract_admin,
)
from apps.contracts.services import save_contract_upload, toggle_contract_auto_email
from apps.core.permissions import staff_required
from apps.pos_mirror.models import PosMedallion


def _build_prefill_initial(medallion_no: str) -> tuple[dict, MedallionContract | None, PosMedallion | None]:
    """Build initial form data from MedallionContract if present, else PosMedallion."""
    normalized = (medallion_no or "").strip().upper()
    if not normalized:
        return {
            "doc_type": ContractDocument.DocType.NEW,
            "status": MedallionContract.Status.DRAFT,
            "auto_renew": True,
            "renewal_term_months": 12,
            "notice_days": 60,
            "auto_email_enabled": False,
        }, None, None

    existing = (
        MedallionContract.objects.select_related("current_doc")
        .prefetch_related("documents__uploaded_by")
        .filter(medallion_no=normalized)
        .first()
    )
    pos_medallion = PosMedallion.objects.filter(medallion_no__iexact=normalized).first()

    if existing:
        initial = {
            "medallion_no": existing.medallion_no,
            "pos_owner_id": existing.pos_owner_id,
            "doc_type": ContractDocument.DocType.RENEWAL,
            "status": existing.status,
            "counterparty_name": existing.counterparty_name,
            "counterparty_email": existing.counterparty_email,
            "counterparty_phone": existing.counterparty_phone,
            "effective_date": existing.effective_date,
            "expiration_date": existing.expiration_date,
            "auto_renew": existing.auto_renew,
            "renewal_term_months": existing.renewal_term_months,
            "notice_days": existing.notice_days,
            "monthly_fee": existing.monthly_fee,
            "auto_email_enabled": existing.auto_email_enabled,
            "notes": "",
        }
        return initial, existing, pos_medallion

    initial = {
        "medallion_no": normalized,
        "doc_type": ContractDocument.DocType.NEW,
        "status": MedallionContract.Status.DRAFT,
        "auto_renew": True,
        "renewal_term_months": 12,
        "notice_days": 60,
        "auto_email_enabled": False,
    }
    if pos_medallion:
        initial["pos_owner_id"] = pos_medallion.owner_id
        initial["counterparty_name"] = pos_medallion.company_name or pos_medallion.owner_name
        initial["counterparty_email"] = pos_medallion.owner_email or ""
        if pos_medallion.dr_manager_lease and pos_medallion.dr_manager_lease > 0:
            initial["monthly_fee"] = pos_medallion.dr_manager_lease

    return initial, None, pos_medallion


@staff_required
@require_GET
def contracts_dashboard(request):
    today = timezone.localdate()
    urgent_limit = today + timedelta(days=14)
    review_limit = today + timedelta(days=60)

    tab = request.GET.get("tab", "tracked").strip().lower()
    if tab not in ("tracked", "missing"):
        tab = "tracked"

    query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip().upper()

    all_contracts = MedallionContract.objects.all()
    tracked_medallion_nos = set(
        all_contracts.values_list("medallion_no", flat=True)
    )

    active_pos_medallions = PosMedallion.objects.filter(status__iexact="ACTIVE")
    missing_pos_qs = active_pos_medallions.exclude(
        medallion_no__in=tracked_medallion_nos
    )

    active_contract_statuses = [
        MedallionContract.Status.DRAFT,
        MedallionContract.Status.SENT,
        MedallionContract.Status.EXECUTED,
    ]
    active_contracts = all_contracts.filter(status__in=active_contract_statuses)

    kpis = {
        "total_tracked": all_contracts.count(),
        "uncontracted_active": missing_pos_qs.count(),
        "urgent_count": active_contracts.filter(
            notice_cutoff_date__lte=urgent_limit
        ).count(),
        "review_window_count": active_contracts.filter(
            notice_cutoff_date__gt=urgent_limit,
            notice_cutoff_date__lte=review_limit,
        ).count(),
        "auto_email_enabled": all_contracts.filter(auto_email_enabled=True).count(),
    }

    contracts = all_contracts.select_related("current_doc").order_by(
        "notice_cutoff_date", "medallion_no"
    )
    if query:
        contracts = contracts.filter(
            Q(medallion_no__icontains=query) | Q(counterparty_name__icontains=query)
        )
    if status_filter and status_filter in MedallionContract.Status.values:
        contracts = contracts.filter(status=status_filter)

    missing_medallions = missing_pos_qs.order_by("medallion_no")
    if query:
        missing_medallions = missing_medallions.filter(
            Q(medallion_no__icontains=query)
            | Q(owner_name__icontains=query)
            | Q(company_name__icontains=query)
            | Q(owner_email__icontains=query)
        )

    context = {
        "tab": tab,
        "query": query,
        "status_filter": status_filter,
        "status_choices": MedallionContract.Status.choices,
        "kpis": kpis,
        "contracts": contracts,
        "missing_medallions": missing_medallions,
        "can_write": user_can_write_contracts(request.user),
    }

    if request.headers.get("HX-Request") == "true":
        return render(request, "contracts/_contracts_table.html", context)

    return render(request, "contracts/dashboard.html", context)


@staff_required
@contracts_write_required
def upload_contract(request, medallion_no: str = ""):
    is_admin = user_is_contract_admin(request.user)
    normalized_medallion = (medallion_no or request.POST.get("medallion_no") or "").strip().upper()

    pos_medallions = list(
        PosMedallion.objects.values_list("medallion_no", "company_name", "owner_name").order_by("medallion_no")
    )

    if request.method == "POST":
        form = ContractUploadForm(request.POST, request.FILES, user=request.user)
        existing_contract = (
            MedallionContract.objects.select_related("current_doc")
            .prefetch_related("documents__uploaded_by")
            .filter(medallion_no=normalized_medallion)
            .first()
            if normalized_medallion
            else None
        )
        pos_medallion = (
            PosMedallion.objects.filter(medallion_no__iexact=normalized_medallion).first()
            if normalized_medallion
            else None
        )

        if form.is_valid():
            contract, document = save_contract_upload(
                user=request.user,
                cleaned_data=form.cleaned_data,
            )
            messages.success(
                request,
                f"Saved {contract.medallion_no} ({document.doc_type} v{document.version_number}).",
            )
            return redirect("contracts_detail", medallion_no=contract.medallion_no)
    else:
        initial, existing_contract, pos_medallion = _build_prefill_initial(normalized_medallion)
        form = ContractUploadForm(initial=initial, user=request.user)

    current_doc_url = (
        reverse("contracts_document_pdf", kwargs={"doc_id": existing_contract.current_doc_id})
        if existing_contract and existing_contract.current_doc_id
        else ""
    )
    documents = existing_contract.documents.all() if existing_contract else []

    context = {
        "form": form,
        "selected_medallion_no": normalized_medallion,
        "existing_contract": existing_contract,
        "pos_medallion": pos_medallion,
        "pos_medallions": pos_medallions,
        "documents": documents,
        "current_doc_url": current_doc_url,
        "is_contract_admin": is_admin,
    }
    return render(request, "contracts/upload.html", context)


@staff_required
@contracts_write_required
@require_GET
def htmx_prefill(request):
    medallion_no = request.GET.get("medallion_no", "").strip().upper()
    initial, existing_contract, pos_medallion = _build_prefill_initial(medallion_no)
    form = ContractUploadForm(initial=initial, user=request.user)

    current_doc_url = (
        reverse("contracts_document_pdf", kwargs={"doc_id": existing_contract.current_doc_id})
        if existing_contract and existing_contract.current_doc_id
        else ""
    )
    documents = existing_contract.documents.all() if existing_contract else []

    context = {
        "form": form,
        "selected_medallion_no": medallion_no,
        "existing_contract": existing_contract,
        "pos_medallion": pos_medallion,
        "documents": documents,
        "current_doc_url": current_doc_url,
        "is_contract_admin": user_is_contract_admin(request.user),
    }
    return render(request, "contracts/_upload_form_panel.html", context)


@staff_required
@require_GET
def contract_detail(request, medallion_no: str):
    normalized = medallion_no.strip().upper()
    contract = get_object_or_404(
        MedallionContract.objects.select_related("current_doc", "updated_by").prefetch_related(
            "documents__uploaded_by",
            "alert_logs",
        ),
        medallion_no=normalized,
    )
    pos_medallion = PosMedallion.objects.filter(medallion_no__iexact=normalized).first()

    context = {
        "contract": contract,
        "pos_medallion": pos_medallion,
        "documents": contract.documents.all(),
        "alert_logs": contract.alert_logs.all()[:50],
        "can_write": user_can_write_contracts(request.user),
    }
    return render(request, "contracts/detail.html", context)


@staff_required
@contracts_write_required
@require_POST
def toggle_auto_email(request, medallion_no: str):
    contract = get_object_or_404(
        MedallionContract,
        medallion_no=medallion_no.strip().upper(),
    )
    contract = toggle_contract_auto_email(user=request.user, contract=contract)

    if request.headers.get("HX-Request") == "true":
        return render(
            request,
            "contracts/_auto_email_toggle.html",
            {"contract": contract, "can_write": True},
        )

    messages.success(
        request,
        f"Auto-email {'enabled' if contract.auto_email_enabled else 'disabled'} for {contract.medallion_no}.",
    )
    next_url = request.POST.get("next") or reverse("contracts_dashboard")
    return redirect(next_url)


@staff_required
@require_GET
@xframe_options_sameorigin
def stream_contract_pdf(request, doc_id: int):
    document = get_object_or_404(ContractDocument, pk=doc_id)
    if not document.pdf_file:
        raise Http404("Contract PDF file not found.")

    try:
        file_handle = document.pdf_file.open("rb")
    except FileNotFoundError as exc:
        raise Http404("Contract PDF file missing on storage.") from exc

    filename = os.path.basename(document.pdf_file.name)
    response = FileResponse(file_handle, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
