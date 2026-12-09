from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.contracts.models import ContractDocument, MedallionContract
from apps.core.models import AuditLog


def _snapshot_contract(contract: MedallionContract) -> dict:
    return {
        "medallion_no": contract.medallion_no,
        "pos_owner_id": contract.pos_owner_id,
        "status": contract.status,
        "counterparty_name": contract.counterparty_name,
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
        "monthly_fee": str(contract.monthly_fee),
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


def save_contract_upload(*, user, cleaned_data: dict) -> tuple[MedallionContract, ContractDocument]:
    """
    Atomically create or update MedallionContract, create versioned ContractDocument,
    and write a core.AuditLog entry.
    """
    medallion_no = cleaned_data["medallion_no"]
    doc_type = cleaned_data["doc_type"]
    pdf_file = cleaned_data["pdf_file"]
    file_sha256 = cleaned_data["file_sha256"]
    note_input = (cleaned_data.get("notes") or "").strip()

    with transaction.atomic():
        existing = (
            MedallionContract.objects.select_for_update()
            .filter(medallion_no=medallion_no)
            .first()
        )
        before_snapshot = _snapshot_contract(existing) if existing else None

        if doc_type == ContractDocument.DocType.ADDENDUM:
            if existing is None:
                raise ValueError("Addendum requires an existing MedallionContract.")
            contract = existing
            next_version = (
                contract.documents.aggregate(max_v=Max("version_number"))["max_v"] or 0
            ) + 1

            # Patch ONLY permitted addendum fields; preserve master dates & current_doc
            contract.monthly_fee = cleaned_data["monthly_fee"]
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

            # Explicitly rewind file stream before saving to disk
            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=next_version,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                monthly_fee=cleaned_data["monthly_fee"],
                notes=note_input,
                uploaded_by=user,
            )
            action = "ADDENDUM"

        elif doc_type == ContractDocument.DocType.TERMINATION:
            if existing is None:
                raise ValueError("Termination requires an existing MedallionContract.")
            contract = existing
            next_version = (
                contract.documents.aggregate(max_v=Max("version_number"))["max_v"] or 0
            ) + 1

            contract.status = MedallionContract.Status.TERMINATED
            contract.auto_email_enabled = False
            contract.effective_date = cleaned_data["effective_date"]
            contract.expiration_date = cleaned_data["expiration_date"]
            contract.monthly_fee = cleaned_data["monthly_fee"]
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
                monthly_fee=cleaned_data["monthly_fee"],
                notes=note_input,
                uploaded_by=user,
            )
            contract.current_doc = document
            contract.save(update_fields=["current_doc", "updated_at"])
            action = "TERMINATE"

        else:
            # NEW or RENEWAL
            if existing is None:
                contract = MedallionContract(
                    medallion_no=medallion_no,
                    pos_owner_id=cleaned_data.get("pos_owner_id"),
                    status=cleaned_data["status"],
                    counterparty_name=cleaned_data["counterparty_name"],
                    counterparty_email=cleaned_data["counterparty_email"],
                    counterparty_phone=cleaned_data.get("counterparty_phone") or "",
                    effective_date=cleaned_data["effective_date"],
                    expiration_date=cleaned_data["expiration_date"],
                    auto_renew=bool(cleaned_data.get("auto_renew")),
                    renewal_term_months=cleaned_data["renewal_term_months"],
                    notice_days=cleaned_data["notice_days"],
                    monthly_fee=cleaned_data["monthly_fee"],
                    auto_email_enabled=bool(cleaned_data.get("auto_email_enabled")),
                    notes=note_input,
                    updated_by=user,
                )
                contract.save()
                next_version = 1
                action = "CREATE"
            else:
                contract = existing
                next_version = (
                    contract.documents.aggregate(max_v=Max("version_number"))["max_v"] or 0
                ) + 1
                if cleaned_data.get("pos_owner_id") is not None:
                    contract.pos_owner_id = cleaned_data["pos_owner_id"]
                contract.status = cleaned_data["status"]
                contract.counterparty_name = cleaned_data["counterparty_name"]
                contract.counterparty_email = cleaned_data["counterparty_email"]
                contract.counterparty_phone = cleaned_data.get("counterparty_phone") or ""
                contract.effective_date = cleaned_data["effective_date"]
                contract.expiration_date = cleaned_data["expiration_date"]
                contract.auto_renew = bool(cleaned_data.get("auto_renew"))
                contract.renewal_term_months = cleaned_data["renewal_term_months"]
                contract.notice_days = cleaned_data["notice_days"]
                contract.monthly_fee = cleaned_data["monthly_fee"]
                contract.auto_email_enabled = bool(cleaned_data.get("auto_email_enabled"))
                if note_input:
                    contract.notes = note_input
                contract.updated_by = user
                contract.save()
                action = "RENEWAL" if doc_type == ContractDocument.DocType.RENEWAL else "UPDATE"

            pdf_file.seek(0)
            document = ContractDocument.objects.create(
                contract=contract,
                version_number=next_version,
                doc_type=doc_type,
                pdf_file=pdf_file,
                file_sha256=file_sha256,
                effective_date=cleaned_data["doc_effective_date"],
                expiration_date=cleaned_data["doc_expiration_date"],
                monthly_fee=cleaned_data["monthly_fee"],
                notes=note_input,
                uploaded_by=user,
            )
            contract.current_doc = document
            contract.save(update_fields=["current_doc", "updated_at"])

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
            record_id=contract.medallion_no,
            action=action,
            diff_json=diff,
        )

    return contract, document


def toggle_contract_auto_email(*, user, contract: MedallionContract) -> MedallionContract:
    """Atomically toggle auto_email_enabled and record an AuditLog entry."""
    with transaction.atomic():
        locked = MedallionContract.objects.select_for_update().get(pk=contract.pk)
        old_value = locked.auto_email_enabled
        locked.auto_email_enabled = not old_value
        locked.updated_by = user
        locked.save(update_fields=["auto_email_enabled", "updated_by", "updated_at"])

        AuditLog.objects.create(
            actor=user,
            module="contracts",
            record_id=locked.medallion_no,
            action="TOGGLE_AUTO_EMAIL",
            diff_json={
                "auto_email_enabled": {
                    "old": old_value,
                    "new": locked.auto_email_enabled,
                }
            },
        )
    return locked
