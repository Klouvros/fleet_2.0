from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.contracts.models import (
    ContractDocument,
    OwnerContract,
    OwnerContractExemption,
)
from apps.core.models import AuditLog
from apps.core.time_utils import format_est_datetime
from apps.pos_mirror.models import PosMedallion, PosOwner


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
                timestamp_str = format_est_datetime(timezone.now())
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
                timestamp_str = format_est_datetime(timezone.now())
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


def _format_bekmans_status(status: str | None, status_id: int | None) -> str:
    raw = (status or "").strip()
    if raw:
        return raw
    if status_id is not None:
        return f"Status {status_id}"
    return "Unknown"


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR) on string cells."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def get_bekmans_roster_audit() -> dict:
    """
    Audit Bekman's read-only pos_mirror roster against Fleet 2.0 OwnerContracts.

    Returns 1-to-1 consistent counts and structured lists for both /ops/ and
    /ops/contracts/?tab=cleanup:
      1. inactive_owners_with_active_meds: Inactive/archived owners still holding >=1 active medallion.
      2. orphan_active_medallions: Active medallions with missing/unmatched PosOwner record.
      3. active_owners_zero_meds: Active owners holding 0 active medallions (ready to archive).
      4. counts: Summary totals across all anomaly buckets.
    """
    owners_by_id: dict[int, PosOwner] = {
        owner.owner_id: owner for owner in PosOwner.objects.all()
    }

    active_meds_by_owner: dict[int, list[str]] = defaultdict(list)
    inactive_med_counts_by_owner: Counter[int] = Counter()
    orphan_active_medallions: list[dict] = []

    medallion_rows = (
        PosMedallion.objects.values(
            "owner_id", "medallion_no", "status", "status_id", "taxi_id"
        ).order_by("medallion_no", "taxi_id")
    )
    for row in medallion_rows:
        status_str = (row["status"] or "").strip()
        is_active = row["status_id"] == 0 or status_str.upper() == "ACTIVE"
        owner_id = row["owner_id"]

        if is_active:
            if owner_id is None or owner_id not in owners_by_id:
                orphan_active_medallions.append(
                    {
                        "medallion_no": row["medallion_no"],
                        "status": _format_bekmans_status(row["status"], row["status_id"]),
                    }
                )
            else:
                active_meds_by_owner[owner_id].append(row["medallion_no"])
        elif owner_id is not None:
            inactive_med_counts_by_owner[owner_id] += 1

    orphan_active_medallions.sort(key=lambda item: (item["medallion_no"] or "").upper())

    # Map latest non-terminated contract per owner (preferring EXECUTED over EXPIRED)
    open_contract_by_owner: dict[int, OwnerContract] = {}
    for contract in (
        OwnerContract.objects.exclude(status=OwnerContract.Status.TERMINATED)
        .order_by("status", "-updated_at", "-id")
    ):
        open_contract_by_owner.setdefault(contract.pos_owner_id, contract)

    exempt_owner_ids = set(
        OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
    )

    inactive_owners_with_active_meds: list[dict] = []
    active_owners_zero_meds: list[dict] = []

    for owner_id, owner in owners_by_id.items():
        active_med_nos = sorted(active_meds_by_owner.get(owner_id, []))
        open_contract = open_contract_by_owner.get(owner_id)
        is_exempt = owner_id in exempt_owner_ids
        bekmans_status = _format_bekmans_status(owner.status, owner.status_id)

        if not owner.is_active and active_med_nos:
            if open_contract and open_contract.status == OwnerContract.Status.EXECUTED:
                fleet_status = "Executed"
            elif open_contract and open_contract.status == OwnerContract.Status.EXPIRED:
                fleet_status = "Expired"
            elif is_exempt:
                fleet_status = "Exempt"
            else:
                fleet_status = "Missing"

            inactive_owners_with_active_meds.append(
                {
                    "owner": owner,
                    "pos_owner_id": owner_id,
                    "owner_name": owner.owner_name,
                    "officer_name": owner.officer_name or "",
                    "bekmans_status": bekmans_status,
                    "status_id": owner.status_id,
                    "active_medallion_count": len(active_med_nos),
                    "active_medallion_nos": active_med_nos,
                    "active_medallion_nos_preview": active_med_nos[:6],
                    "active_medallion_nos_extra": max(0, len(active_med_nos) - 6),
                    "current_contract": open_contract,
                    "is_exempt": is_exempt,
                    "fleet_status": fleet_status,
                }
            )
        elif owner.is_active and not active_med_nos:
            if open_contract is not None:
                archive_readiness = "HAS_OPEN_CONTRACT"
                if open_contract.status == OwnerContract.Status.EXECUTED:
                    fleet_status = "Has Open Contract (Executed)"
                else:
                    fleet_status = "Has Open Contract (Expired)"
            else:
                archive_readiness = "SAFE_TO_ARCHIVE"
                fleet_status = "Exempt" if is_exempt else "Safe to Archive"

            active_owners_zero_meds.append(
                {
                    "owner": owner,
                    "pos_owner_id": owner_id,
                    "owner_name": owner.owner_name,
                    "officer_name": owner.officer_name or "",
                    "bekmans_status": bekmans_status,
                    "status_id": owner.status_id,
                    "inactive_medallion_count": inactive_med_counts_by_owner.get(owner_id, 0),
                    "open_contract": open_contract,
                    "is_exempt": is_exempt,
                    "archive_readiness": archive_readiness,
                    "fleet_status": fleet_status,
                }
            )

    inactive_owners_with_active_meds.sort(
        key=lambda item: (
            -item["active_medallion_count"],
            (item["owner_name"] or "").lower(),
        )
    )

    def _archive_sort_key(item: dict):
        contract = item["open_contract"]
        if contract is not None and contract.status == OwnerContract.Status.EXECUTED:
            priority = 0
        elif contract is not None:
            priority = 1
        else:
            priority = 2
        return (priority, (item["owner_name"] or "").lower())

    active_owners_zero_meds.sort(key=_archive_sort_key)

    inactive_with_meds_count = len(inactive_owners_with_active_meds)
    orphan_meds_count = len(orphan_active_medallions)
    critical_count = inactive_with_meds_count + orphan_meds_count
    ready_to_archive_count = len(active_owners_zero_meds)
    archive_with_open_contract_count = sum(
        1
        for item in active_owners_zero_meds
        if item["archive_readiness"] == "HAS_OPEN_CONTRACT"
    )

    return {
        "inactive_owners_with_active_meds": inactive_owners_with_active_meds,
        "orphan_active_medallions": orphan_active_medallions,
        "active_owners_zero_meds": active_owners_zero_meds,
        "counts": {
            "critical_count": critical_count,
            "inactive_with_meds_count": inactive_with_meds_count,
            "orphan_meds_count": orphan_meds_count,
            "ready_to_archive_count": ready_to_archive_count,
            "archive_with_open_contract_count": archive_with_open_contract_count,
            "total_issues": critical_count + ready_to_archive_count,
        },
    }
