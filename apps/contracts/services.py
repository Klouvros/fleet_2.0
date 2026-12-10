from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.contracts.models import (
    ContractDocument,
    OwnerContract,
    OwnerContractExemption,
)
from apps.core.models import AuditLog


def _snapshot_contract(contract: OwnerContract) -> dict:
    return {
        "contract_id": contract.id,
        "pos_owner_id": contract.pos_owner_id,
        "status": contract.status,
        "counterparty_name": contract.counterparty_name,
        "officer_name": contract.officer_name,
        "counterparty_email": contract.counterparty_email,
        "counterparty_phone": contract.counterparty_phone,
        "effective_date": contract.effective_date.isoformat() if contract.effective_date else None,
        "expiration_date": contract.expiration_date.isoformat() if contract.expiration_date else None,
        "auto_renew": contract.auto_renew,
        "renewal_term_months": contract.renewal_term_months,
        "notice_days": contract.notice_days,
        "notice_cutoff_date": (
            contract.notice_cutoff_date.isoformat() if contract.notice_cutoff_date else None
        ),
        "auto_email_enabled": contract.auto_email_enabled,
        "current_doc_id": contract.current_doc_id,
        "notes": contract.notes,
    }


def _compute_diff(before: dict | None, after: dict) -> dict:
    if before is None:
        return {"created": after}
    changes = {}
    for key, new_val in after.items():
        old_val = before.get(key)
        if old_val != new_val:
            changes[key] = {"old": old_val, "new": new_val}
    return changes


def save_contract_upload(*, user, cleaned_data: dict) -> tuple[OwnerContract, ContractDocument]:
    """
    Atomically save OwnerContract upload (NEW auto-terminates prior non-terminated contracts,
    RENEWAL/ADDENDUM/TERMINATION operate on the owner's current non-terminated contract),
    create versioned ContractDocument, clear any owner exemption, advance auto-renewal if
    backfilled with an expired date, and write core.AuditLog.
    """
    pos_owner_id = cleaned_data["pos_owner_id"]
    doc_type = cleaned_data["doc_type"]
    pdf_file = cleaned_data["pdf_file"]
    file_sha256 = cleaned_data["file_sha256"]
    note_input = (cleaned_data.get("notes") or "").strip()

    with transaction.atomic():
        # Uploading a contract automatically clears any prior owner exemption
        exemption = (
            OwnerContractExemption.objects.select_for_update()
            .filter(pos_owner_id=pos_owner_id)
            .first()
        )
        if exemption is not None:
            exemption_reason = exemption.reason
            exemption.delete()
            AuditLog.objects.create(
                actor=user,
                module="contracts",
                record_id=str(pos_owner_id),
                action="OWNER_EXEMPTION_REMOVED",
                diff_json={
                    "pos_owner_id": pos_owner_id,
                    "reason": exemption_reason,
                    "cleared_by_contract_upload": True,
                },
            )

        if doc_type == ContractDocument.DocType.NEW:
            # Auto-terminate any existing non-terminated contracts for this owner
            prior_active_contracts = list(
                OwnerContract.objects.select_for_update()
                .filter(pos_owner_id=pos_owner_id)
                .exclude(status=OwnerContract.Status.TERMINATED)
                .order_by("id")
            )
            for prior in prior_active_contracts:
                prior_before = _snapshot_contract(prior)
                prior.status = OwnerContract.Status.TERMINATED
                prior.auto_email_enabled = False
                prior.updated_by = user
                prior.save(update_fields=["status", "auto_email_enabled", "updated_by", "updated_at"])
                AuditLog.objects.create(
                    actor=user,
                    module="contracts",
                    record_id=str(prior.pos_owner_id),
                    action="CONTRACT_AUTO_TERMINATED",
                    diff_json=_compute_diff(prior_before, _snapshot_contract(prior)),
                )

            contract = OwnerContract(
                pos_owner_id=pos_owner_id,
                status=cleaned_data.get("status") or OwnerContract.Status.EXECUTED,
                counterparty_name=cleaned_data["counterparty_name"],
                officer_name=cleaned_data.get("officer_name") or "",
                counterparty_email=cleaned_data["counterparty_email"],
                counterparty_phone=cleaned_data.get("counterparty_phone") or "",
                effective_date=cleaned_data["effective_date"],
                expiration_date=cleaned_data["expiration_date"],
                auto_renew=bool(cleaned_data.get("auto_renew")),
                renewal_term_months=cleaned_data["renewal_term_months"],
                notice_days=cleaned_data["notice_days"],
                auto_email_enabled=bool(cleaned_data.get("auto_email_enabled")),
                notes=note_input,
                updated_by=user,
            )
            contract.save()

            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=1,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                notes=note_input,
                uploaded_by=user,
            )
            contract.current_doc = document
            contract.save(update_fields=["current_doc", "updated_at"])

            after_snapshot = _snapshot_contract(contract)
            diff = _compute_diff(None, after_snapshot)
            diff["document"] = {
                "id": document.id,
                "version_number": document.version_number,
                "doc_type": document.doc_type,
                "file_sha256": document.file_sha256,
            }
            AuditLog.objects.create(
                actor=user,
                module="contracts",
                record_id=str(contract.pos_owner_id),
                action="CONTRACT_CREATED",
                diff_json=diff,
            )

            # Backfilled auto-renewing agreements immediately roll forward to active cycle
            if contract.status == OwnerContract.Status.EXECUTED and contract.auto_renew:
                contract.advance_auto_renewal_if_due(actor=user)

            return contract, document

        # RENEWAL, ADDENDUM, TERMINATION operate on latest non-terminated contract
        existing = (
            OwnerContract.objects.select_for_update()
            .filter(pos_owner_id=pos_owner_id)
            .exclude(status=OwnerContract.Status.TERMINATED)
            .order_by("status", "-updated_at", "-id")
            .first()
        )
        if existing is None:
            raise ValueError(f"{doc_type} requires an existing active OwnerContract.")

        before_snapshot = _snapshot_contract(existing)
        contract = existing
        next_version = (
            contract.documents.aggregate(max_v=Max("version_number"))["max_v"] or 0
        ) + 1

        if doc_type == ContractDocument.DocType.ADDENDUM:
            if cleaned_data.get("officer_name") is not None:
                contract.officer_name = cleaned_data["officer_name"]
            if cleaned_data.get("counterparty_email"):
                contract.counterparty_email = cleaned_data["counterparty_email"]
            if cleaned_data.get("counterparty_phone") is not None:
                contract.counterparty_phone = cleaned_data["counterparty_phone"]
            contract.auto_email_enabled = bool(cleaned_data.get("auto_email_enabled"))

            if note_input:
                timestamp_str = timezone.now().strftime("%Y-%m-%d %H:%M UTC")
                appended = f"[{timestamp_str}] Addendum v{next_version}: {note_input}"
                contract.notes = (
                    f"{contract.notes}\n{appended}".strip()
                    if contract.notes
                    else appended
                )
            contract.updated_by = user
            contract.save()

            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=next_version,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                notes=note_input,
                uploaded_by=user,
            )
            action = "ADDENDUM"

        elif doc_type == ContractDocument.DocType.TERMINATION:
            contract.status = OwnerContract.Status.TERMINATED
            contract.auto_email_enabled = False
            contract.effective_date = cleaned_data["effective_date"]
            contract.expiration_date = cleaned_data["expiration_date"]
            if note_input:
                timestamp_str = timezone.now().strftime("%Y-%m-%d %H:%M UTC")
                appended = f"[{timestamp_str}] Termination v{next_version}: {note_input}"
                contract.notes = (
                    f"{contract.notes}\n{appended}".strip()
                    if contract.notes
                    else appended
                )
            contract.updated_by = user
            contract.save()

            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=next_version,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                notes=note_input,
                uploaded_by=user,
            )
            contract.current_doc = document
            contract.save(update_fields=["current_doc", "updated_at"])
            action = "TERMINATE"

        else:
            # RENEWAL
            contract.status = cleaned_data.get("status") or OwnerContract.Status.EXECUTED
            contract.counterparty_name = cleaned_data["counterparty_name"]
            contract.officer_name = cleaned_data.get("officer_name") or ""
            contract.counterparty_email = cleaned_data["counterparty_email"]
            contract.counterparty_phone = cleaned_data.get("counterparty_phone") or ""
            contract.effective_date = cleaned_data["effective_date"]
            contract.expiration_date = cleaned_data["expiration_date"]
            contract.auto_renew = bool(cleaned_data.get("auto_renew"))
            contract.renewal_term_months = cleaned_data["renewal_term_months"]
            contract.notice_days = cleaned_data["notice_days"]
            contract.auto_email_enabled = bool(cleaned_data.get("auto_email_enabled"))
            if note_input:
                contract.notes = note_input
            contract.updated_by = user
            contract.save()

            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=next_version,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                notes=note_input,
                uploaded_by=user,
            )
            contract.current_doc = document
            contract.save(update_fields=["current_doc", "updated_at"])
            action = "RENEWAL"

        after_snapshot = _snapshot_contract(contract)
        diff = _compute_diff(before_snapshot, after_snapshot)
        diff["document"] = {
            "id": document.id,
            "version_number": document.version_number,
            "doc_type": document.doc_type,
            "file_sha256": document.file_sha256,
        }
        AuditLog.objects.create(
            actor=user,
            module="contracts",
            record_id=str(contract.pos_owner_id),
            action=action,
            diff_json=diff,
        )

        # Backfilled auto-renewing renewals immediately roll forward to active cycle
        if (
            doc_type == ContractDocument.DocType.RENEWAL
            and contract.status == OwnerContract.Status.EXECUTED
            and contract.auto_renew
        ):
            contract.advance_auto_renewal_if_due(actor=user)

    return contract, document


def delete_owner_contract(*, user, contract: OwnerContract) -> dict:
    """
    Admin-only atomic deletion:
    1. Write complete JSON snapshot of contract + documents to core.AuditLog (`CONTRACT_DELETED`).
    2. Collect associated PDF storage keys + storage backend references.
    3. Delete OwnerContract (cascading ContractDocument and ContractAlertLog rows).
    4. Register transaction.on_commit() to delete stored PDF blobs via Django's storage API.
    """
    with transaction.atomic():
        locked = OwnerContract.objects.select_for_update().get(pk=contract.pk)
        docs = list(locked.documents.all().order_by("version_number"))

        snapshot = _snapshot_contract(locked)
        snapshot["documents"] = [
            {
                "id": doc.id,
                "version_number": doc.version_number,
                "doc_type": doc.doc_type,
                "pdf_file": doc.pdf_file.name,
                "file_sha256": doc.file_sha256,
                "effective_date": doc.effective_date.isoformat(),
                "expiration_date": doc.expiration_date.isoformat(),
                "uploaded_by_id": doc.uploaded_by_id,
                "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
            }
            for doc in docs
        ]

        blobs_to_delete = [
            (doc.pdf_file.storage, doc.pdf_file.name)
            for doc in docs
            if doc.pdf_file and doc.pdf_file.name
        ]

        AuditLog.objects.create(
            actor=user,
            module="contracts",
            record_id=str(locked.pos_owner_id),
            action="CONTRACT_DELETED",
            diff_json={"deleted": snapshot},
        )

        if locked.current_doc_id is not None:
            locked.current_doc = None
            locked.save(update_fields=["current_doc"])

        locked.delete()

        def _cleanup_blobs():
            for storage, key in blobs_to_delete:
                try:
                    storage.delete(key)
                except Exception:  # noqa: BLE001
                    pass

        transaction.on_commit(_cleanup_blobs)

    return snapshot


def toggle_contract_auto_email(*, user, contract: OwnerContract) -> OwnerContract:
    """Atomically toggle auto_email_enabled and record an AuditLog entry."""
    with transaction.atomic():
        locked = OwnerContract.objects.select_for_update().get(pk=contract.pk)
        old_value = locked.auto_email_enabled
        locked.auto_email_enabled = not old_value
        locked.updated_by = user
        locked.save(update_fields=["auto_email_enabled", "updated_by", "updated_at"])

        AuditLog.objects.create(
            actor=user,
            module="contracts",
            record_id=str(locked.pos_owner_id),
            action="TOGGLE_AUTO_EMAIL",
            diff_json={
                "contract_id": locked.id,
                "auto_email_enabled": {
                    "old": old_value,
                    "new": locked.auto_email_enabled,
                },
            },
        )
    return locked


def exempt_owner_from_contract(
    *,
    user,
    pos_owner_id: int,
    reason: str = "Executive / No Contract Required",
) -> tuple[OwnerContractExemption, bool]:
    """Idempotently mark a POS owner exempt and write AuditLog."""
    cleaned_reason = (reason or "").strip() or "Executive / No Contract Required"
    with transaction.atomic():
        exemption, created = OwnerContractExemption.objects.get_or_create(
            pos_owner_id=pos_owner_id,
            defaults={
                "reason": cleaned_reason[:120],
                "exempted_by": user,
            },
        )
        if created:
            AuditLog.objects.create(
                actor=user,
                module="contracts",
                record_id=str(pos_owner_id),
                action="OWNER_CONTRACT_EXEMPTED",
                diff_json={
                    "pos_owner_id": pos_owner_id,
                    "reason": exemption.reason,
                },
            )
    return exemption, created


def remove_owner_contract_exemption(*, user, pos_owner_id: int) -> bool:
    """Remove an OwnerContractExemption if present and write AuditLog."""
    with transaction.atomic():
        exemption = (
            OwnerContractExemption.objects.select_for_update()
            .filter(pos_owner_id=pos_owner_id)
            .first()
        )
        if exemption is None:
            return False
        reason = exemption.reason
        exemption.delete()
        AuditLog.objects.create(
            actor=user,
            module="contracts",
            record_id=str(pos_owner_id),
            action="OWNER_EXEMPTION_REMOVED",
            diff_json={
                "pos_owner_id": pos_owner_id,
                "reason": reason,
            },
        )
        return True
