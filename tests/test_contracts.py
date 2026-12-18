import csv
import html
import os
from datetime import date, timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse

from apps.contracts.admin import (
    ContractAlertLogAdmin,
    ContractDocumentAdmin,
    OwnerContractAdmin,
)
from apps.contracts.models import (
    ContractAlertLog,
    ContractDocument,
    OwnerContract,
    OwnerContractExemption,
    add_months,
)
from apps.contracts.services import get_bekmans_roster_audit, sanitize_csv_cell
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.pos_mirror.models import PosOwner


def _make_pdf(name: str = "contract.pdf", unique_tag: str = "v1") -> SimpleUploadedFile:
    content = (
        f"%PDF-1.4\n% Fleet 2.0 synthetic owner test PDF ({unique_tag})\n"
        f"1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
    ).encode("utf-8")
    return SimpleUploadedFile(name, content, content_type="application/pdf")


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    """Redirect MEDIA_ROOT to pytest tmp_path so test PDFs never pollute the repo."""
    settings.MEDIA_ROOT = tmp_path / "media"
    return settings.MEDIA_ROOT


def _create_staff_user(
    username: str,
    group_name: str,
    *,
    is_superuser: bool = False,
    grant_contracts: bool = True,
) -> User:
    group, _ = Group.objects.get_or_create(name=group_name)
    user = User.objects.create_user(
        username=username,
        password="testpassword123!",
        user_type=User.UserType.STAFF,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    if grant_contracts and not is_superuser:
        level = (
            StaffModuleAccess.AccessLevel.EDIT
            if group_name in ("Admin", "Operations")
            else StaffModuleAccess.AccessLevel.READ_ONLY
        )
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="contracts",
            defaults={"access_level": level},
        )
    return user


def _valid_upload_payload(pos_owner_id: int = 501, **overrides) -> dict:
    data = {
        "pos_owner_id": str(pos_owner_id),
        "doc_type": ContractDocument.DocType.NEW,
        "status": OwnerContract.Status.EXECUTED,
        "counterparty_name": "Harbor Cab Holdings LLC",
        "officer_name": "Arthur Pendelton",
        "counterparty_email": "billing@harborcab.example",
        "counterparty_phone": "917-555-1101",
        "effective_date": "2026-01-01",
        "expiration_date": "2027-01-01",
        "auto_renew": "on",
        "renewal_term_months": "12",
        "notice_days": "60",
        "auto_email_enabled": "",
        "notes": "Initial owner management agreement",
        "pdf_file": _make_pdf(f"owner_{pos_owner_id}_v1.pdf", unique_tag=f"owner-{pos_owner_id}-v1"),
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
def test_owner_contract_statuses_no_money_fields_and_notice_cutoff():
    assert OwnerContract.Status.values == ["EXECUTED", "EXPIRED", "TERMINATED"]
    assert not hasattr(OwnerContract, "monthly_fee")
    assert not hasattr(ContractDocument, "monthly_fee")
    assert not hasattr(OwnerContract, "medallion_no")

    ops_user = _create_staff_user("ops_cutoff", "Operations")

    contract = OwnerContract.objects.create(
        pos_owner_id=501,
        counterparty_name="Harbor Cab Holdings LLC",
        officer_name="Arthur Pendelton",
        counterparty_email="billing@harborcab.example",
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        notice_days=60,
        updated_by=ops_user,
    )
    assert contract.status == OwnerContract.Status.EXECUTED
    assert contract.notice_cutoff_date == date(2027, 1, 1) - timedelta(days=60)

    contract.notice_days = 90
    contract.save(update_fields=["notice_days"])
    contract.refresh_from_db()
    assert contract.notice_cutoff_date == date(2027, 1, 1) - timedelta(days=90)


@pytest.mark.django_db
def test_pdf_magic_bytes_sha256_dedup_and_non_zero_file_on_disk(client, tmp_path):
    ops_user = _create_staff_user("ops_pdf", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    # Reject non-.pdf extension
    bad_ext = SimpleUploadedFile("contract.txt", b"%PDF-1.4 fake", content_type="text/plain")
    resp = client.post(upload_url, _valid_upload_payload(501, pdf_file=bad_ext))
    assert resp.status_code == 200
    assert OwnerContract.objects.count() == 0

    # Reject .pdf file missing %PDF magic bytes
    bad_magic = SimpleUploadedFile("fake.pdf", b"NOT_A_PDF_HEADER", content_type="application/pdf")
    resp = client.post(upload_url, _valid_upload_payload(501, pdf_file=bad_magic))
    assert resp.status_code == 200
    assert OwnerContract.objects.count() == 0

    # Valid upload saves EXECUTED directly without signed_confirmed checkbox, non-zero %PDF inside tmp_path
    pdf_bytes = b"%PDF-1.4\n% Unique valid owner contract payload 501\n%%EOF\n"
    good_pdf = SimpleUploadedFile("signed_501.pdf", pdf_bytes, content_type="application/pdf")
    resp = client.post(upload_url, _valid_upload_payload(501, pdf_file=good_pdf))
    assert resp.status_code == 302

    doc = ContractDocument.objects.get(contract__pos_owner_id=501, version_number=1)
    assert doc.pdf_file.name.startswith("contracts/owner_501/")
    assert doc.pdf_file.name.endswith("_NEW_v1.pdf")
    assert Path(doc.pdf_file.path).resolve().is_relative_to(tmp_path.resolve())
    assert os.path.exists(doc.pdf_file.path)
    assert os.path.getsize(doc.pdf_file.path) > 0
    with open(doc.pdf_file.path, "rb") as fh:
        disk_bytes = fh.read()
    assert disk_bytes.startswith(b"%PDF")
    assert disk_bytes == pdf_bytes

    # Exact duplicate SHA-256 upload on another owner must be rejected
    dup_pdf = SimpleUploadedFile("dup_copy.pdf", pdf_bytes, content_type="application/pdf")
    dup_resp = client.post(upload_url, _valid_upload_payload(502, pdf_file=dup_pdf))
    assert dup_resp.status_code == 200
    assert "Duplicate PDF" in dup_resp.content.decode()
    assert not OwnerContract.objects.filter(pos_owner_id=502).exists()


@pytest.mark.django_db
def test_upload_new_auto_terminates_existing_executed_contract(client):
    ops_user = _create_staff_user("ops_auto_term", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    # Upload initial EXECUTED contract #1 with auto_email_enabled=True
    resp1 = client.post(
        upload_url,
        _valid_upload_payload(
            501,
            auto_email_enabled="on",
            effective_date="2026-01-01",
            expiration_date="2027-01-01",
            pdf_file=_make_pdf("owner_501_first.pdf", unique_tag="501-first-new"),
        ),
    )
    assert resp1.status_code == 302
    first_contract = OwnerContract.objects.get(pos_owner_id=501)
    assert first_contract.status == OwnerContract.Status.EXECUTED
    assert first_contract.auto_email_enabled is True

    # Upload a second NEW contract for the same owner -> auto-terminates #1 and creates #2
    resp2 = client.post(
        upload_url,
        _valid_upload_payload(
            501,
            doc_type=ContractDocument.DocType.NEW,
            effective_date="2026-06-01",
            expiration_date="2027-06-01",
            pdf_file=_make_pdf("owner_501_second.pdf", unique_tag="501-second-new"),
        ),
    )
    assert resp2.status_code == 302

    first_contract.refresh_from_db()
    assert first_contract.status == OwnerContract.Status.TERMINATED
    assert first_contract.auto_email_enabled is False

    second_contract = OwnerContract.objects.get(
        pos_owner_id=501,
        status=OwnerContract.Status.EXECUTED,
    )
    assert second_contract.id != first_contract.id
    assert second_contract.current_doc.version_number == 1

    # Both contracts have distinct detail views
    assert client.get(reverse("contracts_detail", kwargs={"contract_id": first_contract.id})).status_code == 200
    assert client.get(reverse("contracts_detail", kwargs={"contract_id": second_contract.id})).status_code == 200

    # AuditLog captured CONTRACT_AUTO_TERMINATED and CONTRACT_CREATED
    actions = list(
        AuditLog.objects.filter(module="contracts", record_id="501")
        .order_by("timestamp", "id")
        .values_list("action", flat=True)
    )
    assert "CONTRACT_AUTO_TERMINATED" in actions
    assert actions.count("CONTRACT_CREATED") == 2


@pytest.mark.django_db
def test_admin_can_delete_contract_and_non_admins_get_403(
    client, django_capture_on_commit_callbacks
):
    ops_user = _create_staff_user("ops_del_seed", "Operations")
    admin_user = _create_staff_user("admin_del", "Admin")
    cs_user = _create_staff_user("cs_del", "Customer Service")
    exec_user = _create_staff_user("exec_del", "Executive")

    assert client.login(username=ops_user.username, password="testpassword123!")
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(502)).status_code == 302
    contract = OwnerContract.objects.get(pos_owner_id=502)
    doc = contract.current_doc
    pdf_path = Path(doc.pdf_file.path)
    assert pdf_path.exists()

    delete_url = reverse("contracts_delete", kwargs={"contract_id": contract.id})

    # Operations, Customer Service, and Executive must all receive HTTP 403
    for non_admin in (ops_user, cs_user, exec_user):
        client.logout()
        assert client.login(username=non_admin.username, password="testpassword123!")
        assert client.post(delete_url).status_code == 403
        assert OwnerContract.objects.filter(pk=contract.id).exists()

    # Admin can delete; AuditLog captures full snapshot and on_commit deletes stored PDF via storage API
    client.logout()
    assert client.login(username=admin_user.username, password="testpassword123!")
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        del_resp = client.post(delete_url)
    assert del_resp.status_code == 302
    assert len(callbacks) == 1

    assert not OwnerContract.objects.filter(pk=contract.id).exists()
    assert not ContractDocument.objects.filter(pk=doc.id).exists()
    assert not pdf_path.exists()

    audit = AuditLog.objects.get(
        module="contracts",
        record_id="502",
        action="CONTRACT_DELETED",
    )
    assert audit.actor_id == admin_user.id
    assert audit.diff_json["deleted"]["contract_id"] == contract.id
    assert len(audit.diff_json["deleted"]["documents"]) == 1


@pytest.mark.django_db
def test_addendum_updates_allowed_fields_and_preserves_master_dates_and_current_doc(client):
    ops_user = _create_staff_user("ops_addendum", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    assert client.post(upload_url, _valid_upload_payload(503)).status_code == 302

    master = OwnerContract.objects.get(pos_owner_id=503)
    original_effective = master.effective_date
    original_expiration = master.expiration_date
    original_notice_days = master.notice_days
    original_cutoff = master.notice_cutoff_date
    original_status = master.status
    original_current_doc_id = master.current_doc_id

    addendum_payload = {
        "pos_owner_id": "503",
        "doc_type": ContractDocument.DocType.ADDENDUM,
        "officer_name": "Priya Kulkarni",
        "counterparty_email": "newbilling@queensboro.example",
        "counterparty_phone": "718-555-9999",
        "auto_email_enabled": "on",
        "notes": "Updated officer contact and email notice preference",
        "pdf_file": _make_pdf("owner_503_addendum.pdf", unique_tag="503-addendum-v2"),
    }
    resp2 = client.post(upload_url, addendum_payload)
    assert resp2.status_code == 302

    master.refresh_from_db()
    assert master.officer_name == "Priya Kulkarni"
    assert master.counterparty_email == "newbilling@queensboro.example"
    assert master.counterparty_phone == "718-555-9999"
    assert master.auto_email_enabled is True
    assert "Addendum v2: Updated officer contact and email notice preference" in master.notes

    assert master.effective_date == original_effective
    assert master.expiration_date == original_expiration
    assert master.notice_days == original_notice_days
    assert master.notice_cutoff_date == original_cutoff
    assert master.status == original_status
    assert master.current_doc_id == original_current_doc_id

    doc_v2 = ContractDocument.objects.get(contract=master, version_number=2)
    assert doc_v2.doc_type == ContractDocument.DocType.ADDENDUM
    assert doc_v2.expiration_date == original_expiration
    assert os.path.getsize(doc_v2.pdf_file.path) > 0
    with open(doc_v2.pdf_file.path, "rb") as fh:
        assert fh.read(4) == b"%PDF"


@pytest.mark.django_db
def test_termination_sets_terminated_and_disables_auto_email(client):
    ops_user = _create_staff_user("ops_term", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    assert client.post(upload_url, _valid_upload_payload(504, auto_email_enabled="on")).status_code == 302

    term_payload = {
        "pos_owner_id": "504",
        "doc_type": ContractDocument.DocType.TERMINATION,
        "effective_date": "2026-08-01",
        "expiration_date": "2026-08-01",
        "notes": "Mutual termination executed",
        "pdf_file": _make_pdf("owner_504_term.pdf", unique_tag="504-term-v2"),
    }
    resp2 = client.post(upload_url, term_payload)
    assert resp2.status_code == 302

    contract = OwnerContract.objects.get(pos_owner_id=504)
    assert contract.status == OwnerContract.Status.TERMINATED
    assert contract.auto_email_enabled is False
    assert contract.current_doc.version_number == 2


@pytest.mark.django_db
def test_infinite_auto_renewal_expiration_and_cycle_alerts(settings, seeded_pos_mirror):
    # Pure stdlib add_months edge cases (leap year + end-of-month clamping)
    assert add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_months(date(2025, 1, 31), 1) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)

    settings.CONTRACTS_OPS_EMAILS = ["ops@fleet.local"]
    settings.CONTRACTS_MGMT_EMAILS = ["mgmt@fleet.local"]
    ops_user = _create_staff_user("ops_rollover", "Operations")

    # 1. Auto-renewing contract expired across 3 cycles
    auto_contract = OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Harbor Cab Holdings LLC",
        counterparty_email="billing@harborcab.example",
        effective_date=date(2023, 6, 15),
        expiration_date=date(2024, 6, 15),
        auto_renew=True,
        renewal_term_months=12,
        notice_days=60,
        auto_email_enabled=True,
        updated_by=ops_user,
    )
    # Record a prior-cycle SENT alert for 2026-06-15 to verify next cycle gets fresh alerts
    ContractAlertLog.objects.create(
        contract=auto_contract,
        document_id=0,
        cycle_expiration_date=date(2026, 6, 15),
        milestone=ContractAlertLog.Milestone.M60,
        channel=ContractAlertLog.Channel.EMAIL,
        recipient="billing@harborcab.example",
        delivery_status=ContractAlertLog.DeliveryStatus.SENT,
    )

    outcome = auto_contract.advance_auto_renewal_if_due(as_of=date(2026, 7, 1))
    assert outcome == "CONTRACT_AUTO_RENEWED"
    auto_contract.refresh_from_db()
    assert auto_contract.effective_date == date(2023, 6, 15)  # preserved
    assert auto_contract.expiration_date == date(2027, 6, 15)
    assert auto_contract.notice_cutoff_date == date(2027, 6, 15) - timedelta(days=60)

    renew_log = AuditLog.objects.get(
        module="contracts",
        record_id="501",
        action="CONTRACT_AUTO_RENEWED",
    )
    assert renew_log.diff_json["cycles_advanced"] == 3

    # Next cycle (45 days before 2027-04-16 cutoff) triggers a fresh 60D alert without colliding with 2026 log
    out_next = StringIO()
    next_cycle_check_date = auto_contract.notice_cutoff_date - timedelta(days=45)
    call_command(
        "run_contract_alerts",
        "--dry-run",
        "--as-of",
        next_cycle_check_date.isoformat(),
        stdout=out_next,
    )
    assert "cycle=2027-06-15) | 60D | EMAIL -> billing@harborcab.example" in out_next.getvalue()

    # 2. Auto-renewing contract inside [notice_cutoff_date < today <= expiration_date] -> informational, NO OVERDUE
    out_info = StringIO()
    in_window_date = auto_contract.notice_cutoff_date + timedelta(days=10)
    call_command(
        "run_contract_alerts",
        "--dry-run",
        "--as-of",
        in_window_date.isoformat(),
        stdout=out_info,
    )
    info_output = out_info.getvalue()
    assert "Auto-Renewing on 2027-06-15" in info_output
    assert "OVERDUE" not in info_output
    assert "planned=0" in info_output

    # 3. Non-auto-renewing expired contract transitions to EXPIRED and disables auto_email
    non_auto_contract = OwnerContract.objects.create(
        pos_owner_id=502,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Midtown Transit Group",
        counterparty_email="ops@midtowntransit.example",
        effective_date=date(2025, 5, 1),
        expiration_date=date(2026, 5, 1),
        auto_renew=False,
        notice_days=60,
        auto_email_enabled=True,
        updated_by=ops_user,
    )
    exp_outcome = non_auto_contract.advance_auto_renewal_if_due(as_of=date(2026, 6, 1))
    assert exp_outcome == "CONTRACT_EXPIRED"
    non_auto_contract.refresh_from_db()
    assert non_auto_contract.status == OwnerContract.Status.EXPIRED
    assert non_auto_contract.auto_email_enabled is False
    assert AuditLog.objects.filter(
        module="contracts",
        record_id="502",
        action="CONTRACT_EXPIRED",
    ).exists()


@pytest.mark.django_db
def test_owner_contract_exemption_workflow_and_rbac(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_exempt", "Operations")
    cs_user = _create_staff_user("cs_exempt", "Customer Service")
    exec_user = _create_staff_user("exec_exempt", "Executive")

    exempt_url = reverse("contracts_exempt_owner", kwargs={"pos_owner_id": 502})
    remove_url = reverse("contracts_remove_exemption", kwargs={"pos_owner_id": 502})

    # Customer Service and Executive get 403 on both exempt and remove endpoints
    for ro_user in (cs_user, exec_user):
        client.logout()
        assert client.login(username=ro_user.username, password="testpassword123!")
        assert client.post(exempt_url).status_code == 403
        assert client.post(remove_url).status_code == 403

    # Operations can exempt Owner #502 in 1 click
    client.logout()
    assert client.login(username=ops_user.username, password="testpassword123!")
    before_missing = client.get(reverse("contracts_dashboard") + "?tab=missing")
    before_count = before_missing.context["kpis"]["uncontracted_active"]
    assert before_count == 7

    resp_exempt = client.post(exempt_url)
    assert resp_exempt.status_code == 302
    assert OwnerContractExemption.objects.filter(pos_owner_id=502).exists()
    assert AuditLog.objects.filter(
        module="contracts",
        record_id="502",
        action="OWNER_CONTRACT_EXEMPTED",
    ).exists()

    # Removed from Missing Contracts, KPI count decremented, excluded from default upload dropdown
    after_missing = client.get(reverse("contracts_dashboard") + "?tab=missing")
    assert after_missing.context["kpis"]["uncontracted_active"] == before_count - 1
    assert 502 not in {r["owner"].owner_id for r in after_missing.context["missing_owner_rows"]}
    after_missing_body = html.unescape(after_missing.content.decode())
    assert "Midtown Transit Group marked exempt" in after_missing_body
    assert "Owner #" not in after_missing_body
    after_missing_table = client.get(
        reverse("contracts_dashboard") + "?tab=missing",
        HTTP_HX_REQUEST="true",
    )
    assert "Midtown Transit Group" not in after_missing_table.content.decode()

    upload_resp = client.get(reverse("contracts_upload"))
    dropdown_ids = {o["owner_id"] for o in upload_resp.context["pos_owners"]}
    assert 502 not in dropdown_ids

    # Appears on Exempt Owners tab without numeric owner ID
    exempt_tab = client.get(reverse("contracts_dashboard") + "?tab=exempt")
    assert exempt_tab.status_code == 200
    exempt_body = html.unescape(exempt_tab.content.decode())
    assert "Midtown Transit Group" in exempt_body
    assert "Owner #" not in exempt_body
    assert "#502" not in exempt_body
    assert exempt_tab.context["kpis"]["exempt_count"] == 1

    # 1-click Remove Exemption restores Owner #502 back to Missing Contracts
    resp_remove = client.post(remove_url)
    assert resp_remove.status_code == 302
    assert not OwnerContractExemption.objects.filter(pos_owner_id=502).exists()
    assert AuditLog.objects.filter(
        module="contracts",
        record_id="502",
        action="OWNER_EXEMPTION_REMOVED",
    ).exists()

    restored_missing = client.get(reverse("contracts_dashboard") + "?tab=missing")
    assert restored_missing.context["kpis"]["uncontracted_active"] == before_count
    assert "Midtown Transit Group" in restored_missing.content.decode()

    # Uploading a contract for a previously exempted owner automatically clears the exemption
    assert client.post(exempt_url).status_code == 302
    assert OwnerContractExemption.objects.filter(pos_owner_id=502).exists()
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(502)).status_code == 302
    assert not OwnerContractExemption.objects.filter(pos_owner_id=502).exists()


@pytest.mark.django_db
def test_dashboard_live_medallion_rollup_missing_owners_and_htmx_prefill(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_rollup", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")

    assert client.post(reverse("contracts_upload"), _valid_upload_payload(501)).status_code == 302
    contract_501 = OwnerContract.objects.get(pos_owner_id=501)

    owner_501 = PosOwner.objects.get(owner_id=501)
    owner_502 = PosOwner.objects.get(owner_id=502)
    assert owner_501.pos_exp_date is not None
    assert owner_502.pos_exp_date is not None
    legacy_exp_501 = owner_501.pos_exp_date.strftime("%Y-%m-%d")
    legacy_exp_502 = owner_502.pos_exp_date.strftime("%Y-%m-%d")
    assert legacy_exp_501 != "2027-01-01"
    assert legacy_exp_502 != "2027-01-01"

    dash_resp = client.get(reverse("contracts_dashboard"))
    assert dash_resp.status_code == 200
    body = html.unescape(dash_resp.content.decode())
    assert "Medallion Owner Contracts" in body
    assert "Harbor Cab Holdings LLC" in body
    assert "1A32" in body
    assert "6F05" in body
    assert "1K55" in body
    assert "Expiration Date" in body
    assert "2027-01-01" in body
    assert legacy_exp_501 not in body
    assert "POS Exp Date" not in body
    assert "Owner #" not in body
    assert "#501" not in body
    contract_row = next(r for r in dash_resp.context["contract_rows"] if r["contract"].pos_owner_id == 501)
    assert contract_row["medallion_count"] == 3
    assert contract_row["medallion_numbers"] == ["1A32", "1K55", "6F05"]
    assert contract_row["pos_owner_inactive"] is False

    missing_resp = client.get(reverse("contracts_dashboard") + "?tab=missing")
    assert missing_resp.status_code == 200
    missing_body = html.unescape(missing_resp.content.decode())
    assert "Midtown Transit Group" in missing_body
    assert "Harbor Cab Holdings LLC" not in missing_body
    assert "Hudson Metro Leasing" not in missing_body
    assert "Sunnyside Transit LLC" not in missing_body
    assert "Gramercy Fleet Associates" not in missing_body
    assert legacy_exp_502 not in missing_body
    assert "POS Exp Date" not in missing_body
    assert "Owner #" not in missing_body
    assert "#502" not in missing_body
    assert missing_resp.context["kpis"]["uncontracted_active"] == 6

    upload_get = client.get(reverse("contracts_upload"))
    assert upload_get.status_code == 200
    upload_body = html.unescape(upload_get.content.decode())
    assert "Medallion Owner Contracts" in upload_body
    assert "Bekman's Owner" in upload_body
    assert "#502" not in upload_body
    assert "Owner #" not in upload_body
    dropdown_by_id = {o["owner_id"]: o for o in upload_get.context["pos_owners"]}
    assert 502 in dropdown_by_id
    assert dropdown_by_id[502]["display_label"] == "Midtown Transit Group"
    assert 506 not in dropdown_by_id
    assert 507 not in dropdown_by_id
    assert 509 not in dropdown_by_id

    prefill_resp = client.get(reverse("contracts_htmx_prefill") + "?owner_id=502")
    assert prefill_resp.status_code == 200
    prefill_body = html.unescape(prefill_resp.content.decode())
    assert "Pre-filled from Bekman's for" in prefill_body
    assert "Synced Bekman's Reference (Read-Only)" in prefill_body
    assert "Midtown Transit Group" in prefill_body
    assert "Miriam Goldstein" in prefill_body
    assert "ops@midtowntransit.example" in prefill_body
    assert "2B14" in prefill_body
    assert "8H23" in prefill_body
    assert legacy_exp_502 not in prefill_body
    assert "POS Exp Date" not in prefill_body
    assert "Owner #" not in prefill_body
    assert "#502" not in prefill_body

    detail_resp = client.get(reverse("contracts_detail", kwargs={"contract_id": contract_501.id}))
    assert detail_resp.status_code == 200
    detail_body = html.unescape(detail_resp.content.decode())
    assert "Medallion Owner Contracts" in detail_body
    assert "2027-01-01" in detail_body
    assert legacy_exp_501 not in detail_body
    assert "POS Exp Date" not in detail_body
    assert "Owner #" not in detail_body
    assert "#501" not in detail_body


@pytest.mark.django_db
def test_active_filter_edge_cases_and_pos_inactive_badge(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_active_edge", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")

    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO pos_mirror.pos_owners (
                    owner_id, owner_name, officer_name, status_id, status, tco,
                    corp_email, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, 1, %s, NOW())
                ON CONFLICT (owner_id) DO UPDATE SET
                    owner_name = EXCLUDED.owner_name,
                    status_id = EXCLUDED.status_id,
                    status = EXCLUDED.status,
                    synced_at = NOW();
                """,
                [
                    (951, "Zero StatusId Owner LLC", "Zed Zero", 0, "OPEN", "zero@example.com"),
                    (952, "Active Text Owner LLC", "Amy Active", 9, "ACTIVE", "active@example.com"),
                    (953, "Closed Inactive Owner LLC", "Carl Closed", 3, "CLOSED", "closed@example.com"),
                    (954, "Duplicate Fleet LLC", "Alice One", 0, "ACTIVE", "dup1@example.com"),
                    (955, "duplicate fleet llc", "Bob Two", 0, "ACTIVE", "dup2@example.com"),
                ],
            )
            cur.executemany(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, status_id, status,
                    owner_id, owner_name, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (taxi_id) DO UPDATE SET
                    status_id = EXCLUDED.status_id,
                    status = EXCLUDED.status,
                    owner_id = EXCLUDED.owner_id,
                    synced_at = NOW();
                """,
                [
                    (9951, "9Z51", "Y9951C", 0, "ACTIVE", 951, "Zero StatusId Owner LLC"),
                    (9952, "9Z52", "Y9952C", 0, "ACTIVE", 952, "Active Text Owner LLC"),
                    (9953, "9Z53", "Y9953C", 0, "ACTIVE", 953, "Closed Inactive Owner LLC"),
                    (9954, "9Z54", "Y9954C", 0, "ACTIVE", 954, "Duplicate Fleet LLC"),
                    (9955, "9Z55", "Y9955C", 0, "ACTIVE", 955, "duplicate fleet llc"),
                ],
            )
        seeded_pos_mirror.commit()

        missing_resp = client.get(reverse("contracts_dashboard") + "?tab=missing")
        missing_ids = {row["owner"].owner_id for row in missing_resp.context["missing_owner_rows"]}
        assert 951 in missing_ids
        assert 952 in missing_ids
        assert 953 not in missing_ids
        assert 506 not in missing_ids
        assert missing_resp.context["kpis"]["uncontracted_active"] == len(missing_ids)

        upload_resp = client.get(reverse("contracts_upload"))
        dropdown_by_id = {o["owner_id"]: o for o in upload_resp.context["pos_owners"]}
        assert 951 in dropdown_by_id
        assert 952 in dropdown_by_id
        assert 953 not in dropdown_by_id
        # Unique names show only owner_name; duplicate names (case-insensitive) append (officer_name), never numeric ID
        assert dropdown_by_id[951]["display_label"] == "Zero StatusId Owner LLC"
        assert dropdown_by_id[954]["display_label"] == "Duplicate Fleet LLC (Alice One)"
        assert dropdown_by_id[955]["display_label"] == "duplicate fleet llc (Bob Two)"
        upload_html = html.unescape(upload_resp.content.decode())
        assert "#954" not in upload_html
        assert "#955" not in upload_html

        contract_506 = OwnerContract.objects.create(
            pos_owner_id=506,
            status=OwnerContract.Status.EXECUTED,
            counterparty_name="Hudson Metro Leasing",
            officer_name="Bernard Kline",
            counterparty_email="lease@hudsonmetro.example",
            effective_date=date(2026, 1, 1),
            expiration_date=date(2027, 1, 1),
            updated_by=ops_user,
        )

        tracked_resp = client.get(reverse("contracts_dashboard"))
        assert tracked_resp.status_code == 200
        tracked_body = html.unescape(tracked_resp.content.decode())
        assert "Hudson Metro Leasing" in tracked_body
        assert "Bekman's Inactive" in tracked_body
        row_506 = next(r for r in tracked_resp.context["contract_rows"] if r["contract"].pos_owner_id == 506)
        assert row_506["pos_owner_inactive"] is True
        assert row_506["medallion_count"] == 0

        detail_resp = client.get(reverse("contracts_detail", kwargs={"contract_id": contract_506.id}))
        assert detail_resp.status_code == 200
        assert "Bekman's Inactive" in html.unescape(detail_resp.content.decode())
        assert detail_resp.context["pos_owner_inactive"] is True
        assert detail_resp.context["owner_medallions"] == []

        edit_upload_resp = client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 506}))
        assert edit_upload_resp.status_code == 200
        edit_dropdown_ids = {o["owner_id"] for o in edit_upload_resp.context["pos_owners"]}
        assert 506 in edit_dropdown_ids
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (9951, 9952, 9953, 9954, 9955);"
            )
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id IN (951, 952, 953, 954, 955);")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_zero_active_medallion_owners_hidden_from_missing_upload_and_scorecard(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_zero_meds", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")

    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_owners (
                    owner_id, owner_name, officer_name, status_id, status, tco,
                    corp_email, synced_at
                )
                VALUES (960, 'Zero Meds Active LLC', 'Zara Zero', 0, 'ACTIVE', 0, 'zero@meds.example', NOW())
                ON CONFLICT (owner_id) DO UPDATE SET
                    owner_name = EXCLUDED.owner_name,
                    status_id = EXCLUDED.status_id,
                    status = EXCLUDED.status,
                    synced_at = NOW();
                """
            )
        seeded_pos_mirror.commit()

        # Both 960 (0 medallions) and 509 (only inactive medallion 5P04) must be excluded from with_active_medallions()
        eligible_ids = set(
            PosOwner.objects.with_active_medallions().values_list("owner_id", flat=True)
        )
        assert 960 not in eligible_ids
        assert 509 not in eligible_ids
        assert len(eligible_ids) == 7

        # Excluded from /ops/contracts/?tab=missing
        missing_resp = client.get(reverse("contracts_dashboard") + "?tab=missing")
        assert missing_resp.status_code == 200
        missing_ids = {r["owner"].owner_id for r in missing_resp.context["missing_owner_rows"]}
        assert 960 not in missing_ids
        assert 509 not in missing_ids
        assert missing_resp.context["kpis"]["uncontracted_active"] == 7
        missing_body = html.unescape(missing_resp.content.decode())
        assert "Zero Meds Active LLC" not in missing_body
        assert "Gramercy Fleet Associates" not in missing_body

        # Excluded from /ops/contracts/upload/ dropdown
        upload_resp = client.get(reverse("contracts_upload"))
        assert upload_resp.status_code == 200
        dropdown_ids = {o["owner_id"] for o in upload_resp.context["pos_owners"]}
        assert 960 not in dropdown_ids
        assert 509 not in dropdown_ids

        # Excluded from /ops/ Missing Contracts card (still 7, excluding 960 and 509)
        ops_resp = client.get("/ops/")
        assert ops_resp.status_code == 200
        ops_cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        assert ops_cards["missing_contracts"]["count"] == 7
        assert ops_cards["bekmans_roster_health"]["count"] == 2

        # Existing OwnerContract for a 0-active-medallion owner STILL appears on Tracked Contracts with "0 Active Meds" badge
        contract_960 = OwnerContract.objects.create(
            pos_owner_id=960,
            status=OwnerContract.Status.EXECUTED,
            counterparty_name="Zero Meds Active LLC",
            officer_name="Zara Zero",
            counterparty_email="zero@meds.example",
            effective_date=date(2026, 1, 1),
            expiration_date=date(2027, 1, 1),
            updated_by=ops_user,
        )
        tracked_resp = client.get(reverse("contracts_dashboard") + "?tab=tracked")
        assert tracked_resp.status_code == 200
        tracked_body = html.unescape(tracked_resp.content.decode())
        assert "Zero Meds Active LLC" in tracked_body
        assert "0 Active Meds" in tracked_body

        # Detail view also shows "0 Active Meds" badge
        detail_resp = client.get(reverse("contracts_detail", kwargs={"contract_id": contract_960.id}))
        assert detail_resp.status_code == 200
        assert "0 Active Meds" in html.unescape(detail_resp.content.decode())

        # Direct upload/renewal URL for an existing 0-medallion contract still includes that owner in dropdown
        edit_960_resp = client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 960}))
        assert edit_960_resp.status_code == 200
        edit_960_ids = {o["owner_id"] for o in edit_960_resp.context["pos_owners"]}
        assert 960 in edit_960_ids

        # Existing exemption for a 0-active-medallion owner (509) remains visible on Exempt Owners tab
        OwnerContractExemption.objects.create(pos_owner_id=509, exempted_by=ops_user)
        exempt_resp = client.get(reverse("contracts_dashboard") + "?tab=exempt")
        assert exempt_resp.status_code == 200
        assert "Gramercy Fleet Associates" in html.unescape(exempt_resp.content.decode())
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id = 960;")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
@pytest.mark.parametrize("group_name", ["Customer Service", "Executive"])
def test_read_only_roles_can_view_dashboard_and_pdf_but_get_403_on_upload(client, group_name):
    ops_user = _create_staff_user(f"ops_seed_{group_name[:2]}", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    resp = client.post(reverse("contracts_upload"), _valid_upload_payload(505))
    assert resp.status_code == 302
    contract = OwnerContract.objects.get(pos_owner_id=505)
    doc = ContractDocument.objects.get(contract=contract, version_number=1)
    client.logout()

    readonly_user = _create_staff_user(f"ro_{group_name.lower().replace(' ', '_')}", group_name)
    assert client.login(username=readonly_user.username, password="testpassword123!")

    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("contracts_detail", kwargs={"contract_id": contract.id})).status_code == 200

    pdf_resp = client.get(reverse("contracts_document_pdf", kwargs={"doc_id": doc.id}))
    assert pdf_resp.status_code == 200
    assert pdf_resp["Content-Type"] == "application/pdf"
    streamed_bytes = b"".join(pdf_resp.streaming_content)
    assert streamed_bytes.startswith(b"%PDF")

    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(508)).status_code == 403
    assert client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 505})).status_code == 403
    assert client.post(
        reverse("contracts_upload_owner", kwargs={"owner_id": 505}),
        _valid_upload_payload(505),
    ).status_code == 403
    assert client.get(reverse("contracts_htmx_prefill") + "?owner_id=505").status_code == 403
    assert client.post(reverse("contracts_toggle_auto_email", kwargs={"contract_id": contract.id})).status_code == 403
    assert client.post(reverse("contracts_delete", kwargs={"contract_id": contract.id})).status_code == 403


@pytest.mark.django_db
def test_operations_cannot_bypass_allow_older_date_while_admin_can(client):
    ops_user = _create_staff_user("ops_backfill", "Operations")
    admin_user = _create_staff_user("admin_backfill", "Admin")
    upload_url = reverse("contracts_upload")

    assert client.login(username=ops_user.username, password="testpassword123!")
    resp1 = client.post(
        upload_url,
        _valid_upload_payload(
            508,
            effective_date="2026-06-01",
            expiration_date="2027-06-01",
        ),
    )
    assert resp1.status_code == 302

    older_payload_ops = _valid_upload_payload(
        508,
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2026-01-01",
        expiration_date="2027-01-01",
        allow_older_date="on",
        pdf_file=_make_pdf("owner_508_older_ops.pdf", unique_tag="508-older-ops"),
    )
    resp_ops = client.post(upload_url, older_payload_ops)
    assert resp_ops.status_code == 200
    assert "Only Admin users" in resp_ops.content.decode()
    assert ContractDocument.objects.filter(contract__pos_owner_id=508).count() == 1

    client.logout()
    assert client.login(username=admin_user.username, password="testpassword123!")
    older_payload_admin = _valid_upload_payload(
        508,
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2026-01-01",
        expiration_date="2027-01-01",
        allow_older_date="on",
        pdf_file=_make_pdf("owner_508_older_admin.pdf", unique_tag="508-older-admin"),
    )
    resp_admin = client.post(upload_url, older_payload_admin)
    assert resp_admin.status_code == 302
    assert ContractDocument.objects.filter(contract__pos_owner_id=508).count() == 2
    assert OwnerContract.objects.get(pos_owner_id=508).effective_date == date(2026, 1, 1)


@pytest.mark.django_db
def test_audit_log_written_on_create_renewal_and_addendum(client):
    ops_user = _create_staff_user("ops_audit", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    assert client.post(upload_url, _valid_upload_payload(509)).status_code == 302

    renewal_payload = _valid_upload_payload(
        509,
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2027-01-01",
        expiration_date="2028-01-01",
        pdf_file=_make_pdf("owner_509_v2.pdf", unique_tag="509-renewal-v2"),
    )
    assert client.post(upload_url, renewal_payload).status_code == 302

    addendum_payload = {
        "pos_owner_id": "509",
        "doc_type": ContractDocument.DocType.ADDENDUM,
        "officer_name": "Natalie Cho-Smith",
        "counterparty_email": "team@gramercyfleet.example",
        "notes": "Officer name update",
        "pdf_file": _make_pdf("owner_509_v3.pdf", unique_tag="509-addendum-v3"),
    }
    assert client.post(upload_url, addendum_payload).status_code == 302

    logs = list(
        AuditLog.objects.filter(module="contracts", record_id="509").order_by("timestamp", "id")
    )
    assert [log.action for log in logs] == ["CONTRACT_CREATED", "RENEWAL", "ADDENDUM"]
    assert all(log.actor_id == ops_user.id for log in logs)
    assert logs[2].diff_json["officer_name"]["new"] == "Natalie Cho-Smith"


@pytest.mark.django_db
def test_run_contract_alerts_dry_run_external_email_gating(settings, seeded_pos_mirror):
    settings.CONTRACTS_OPS_EMAILS = ["ops@fleet.local"]
    settings.CONTRACTS_MGMT_EMAILS = ["mgmt@fleet.local"]
    ops_user = _create_staff_user("ops_alerts", "Operations")

    # Monday 2026-06-01
    as_of = date(2026, 6, 1)

    # 1. EXECUTED + auto_email_enabled=False, 45d to cutoff (60D) -> external email BLOCKED
    OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Harbor Cab Holdings LLC",
        officer_name="Arthur Pendelton",
        counterparty_email="blocked@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=45 + 60),
        notice_days=60,
        auto_email_enabled=False,
        updated_by=ops_user,
    )

    # 2. EXECUTED + auto_email_enabled=True, 45d to cutoff (60D) -> external email PLANNED (with live medallions)
    OwnerContract.objects.create(
        pos_owner_id=502,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Midtown Transit Group",
        officer_name="Miriam Goldstein",
        counterparty_email="enabled@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=45 + 60),
        notice_days=60,
        auto_email_enabled=True,
        updated_by=ops_user,
    )

    # 3. EXPIRED + auto_email_enabled=True -> external email BLOCKED (not EXECUTED)
    OwnerContract.objects.create(
        pos_owner_id=503,
        status=OwnerContract.Status.EXPIRED,
        counterparty_name="Queensboro Medallion Corp",
        counterparty_email="expired@example.com",
        effective_date=as_of - timedelta(days=400),
        expiration_date=as_of - timedelta(days=10),
        notice_days=60,
        auto_email_enabled=True,
        updated_by=ops_user,
    )

    # 4. EXECUTED, 5d to cutoff (7D) -> management escalation PLANNED
    OwnerContract.objects.create(
        pos_owner_id=504,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="East River Mobility LLC",
        counterparty_email="urgent@example.com",
        effective_date=as_of - timedelta(days=300),
        expiration_date=as_of + timedelta(days=5 + 60),
        notice_days=60,
        auto_email_enabled=False,
        updated_by=ops_user,
    )

    out = StringIO()
    call_command("run_contract_alerts", "--dry-run", "--as-of", as_of.isoformat(), stdout=out)
    output = out.getvalue()

    assert "blocked@example.com" not in output
    assert "expired@example.com" not in output
    assert "Owner #502 (Midtown Transit Group; medallions=2B14,8H23;" in output
    assert "| 60D | EMAIL -> enabled@example.com" in output
    assert "Owner #504 (East River Mobility LLC; medallions=3M12,4D88;" in output
    assert "| 7D | EMAIL -> mgmt@fleet.local" in output
    assert "MONDAY HEARTBEAT" in output
    assert "$" not in output

    assert ContractAlertLog.objects.filter(
        delivery_status=ContractAlertLog.DeliveryStatus.SENT
    ).count() == 0


@pytest.mark.django_db
def test_admin_permissions_for_contracts_documents_and_alerts():
    admin_user = _create_staff_user("super_admin_test", "Admin", is_superuser=True)
    ops_user = _create_staff_user("ops_admin_perm_test", "Operations")
    site = AdminSite()

    admin_req = RequestFactory().get("/admin/")
    admin_req.user = admin_user
    ops_req = RequestFactory().get("/admin/")
    ops_req.user = ops_user

    contract_admin = OwnerContractAdmin(OwnerContract, site)
    assert contract_admin.has_delete_permission(admin_req) is True
    assert contract_admin.has_delete_permission(ops_req) is False

    doc_admin = ContractDocumentAdmin(ContractDocument, site)
    assert doc_admin.has_delete_permission(admin_req) is False

    alert_admin = ContractAlertLogAdmin(ContractAlertLog, site)
    assert alert_admin.has_add_permission(admin_req) is False
    assert alert_admin.has_change_permission(admin_req) is False
    assert alert_admin.has_delete_permission(admin_req) is False


@pytest.mark.django_db
def test_bekmans_cleanup_tab_audit_csv_export_and_inactive_owner_upload(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_cleanup", "Operations")
    cs_user = _create_staff_user("cs_cleanup", "Customer Service")
    driver_user = User.objects.create_user(
        username="driver_cleanup",
        password="testpassword123!",
        user_type=User.UserType.DRIVER,
    )

    # Sanity-check spreadsheet formula neutralization helper
    assert sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_csv_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert sanitize_csv_cell("-2+3") == "'-2+3"
    assert sanitize_csv_cell("@SUM(1+1)") == "'@SUM(1+1)"
    assert sanitize_csv_cell("Normal Fleet LLC") == "Normal Fleet LLC"

    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO pos_mirror.pos_owners (
                    owner_id, owner_name, officer_name, status_id, status, tco,
                    corp_email, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, 0, %s, NOW())
                ON CONFLICT (owner_id) DO UPDATE SET
                    owner_name = EXCLUDED.owner_name,
                    officer_name = EXCLUDED.officer_name,
                    status_id = EXCLUDED.status_id,
                    status = EXCLUDED.status,
                    synced_at = NOW();
                """,
                [
                    (971, "Archived Holding Corp", "Victor Vance", 2, "ARCHIVED", "archived@holding.example"),
                    (973, "=Evil Formula Owner", "Eve Excel", 0, "ACTIVE", "eve@formula.example"),
                    (974, "Open Contract Zero Meds LLC", "Oscar Open", 0, "ACTIVE", "oscar@open.example"),
                ],
            )
            cur.executemany(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, plate, status_id, status,
                    owner_id, owner_name, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (taxi_id) DO UPDATE SET
                    medallion_no = EXCLUDED.medallion_no,
                    status_id = EXCLUDED.status_id,
                    status = EXCLUDED.status,
                    owner_id = EXCLUDED.owner_id,
                    synced_at = NOW();
                """,
                [
                    (9971, "8Z71", "Y9971C", 0, "ACTIVE", 971, "Archived Holding Corp"),
                    (9972, "8Z72", "Y9972C", 0, "ACTIVE", 99972, "Missing Owner Corp"),
                ],
            )
        seeded_pos_mirror.commit()

        # Owner 974 has an open EXECUTED contract despite holding 0 active medallions
        contract_974 = OwnerContract.objects.create(
            pos_owner_id=974,
            status=OwnerContract.Status.EXECUTED,
            counterparty_name="Open Contract Zero Meds LLC",
            officer_name="Oscar Open",
            counterparty_email="oscar@open.example",
            effective_date=date(2026, 1, 1),
            expiration_date=date(2027, 1, 1),
            updated_by=ops_user,
        )

        # 1. Verify centralized audit service counts & ordering
        audit = get_bekmans_roster_audit()
        assert audit["counts"]["inactive_with_meds_count"] == 1
        assert audit["counts"]["orphan_meds_count"] == 1
        assert audit["counts"]["critical_count"] == 2
        # Seeded 509 (Gramercy Fleet Associates) + 973 + 974 = 3 active owners with 0 active meds
        assert audit["counts"]["ready_to_archive_count"] == 3
        assert audit["counts"]["archive_with_open_contract_count"] == 1
        assert audit["counts"]["total_issues"] == 5

        assert audit["inactive_owners_with_active_meds"][0]["owner_name"] == "Archived Holding Corp"
        assert audit["inactive_owners_with_active_meds"][0]["active_medallion_nos"] == ["8Z71"]
        assert audit["orphan_active_medallions"] == [{"medallion_no": "8Z72", "status": "ACTIVE"}]
        # Owner with open EXECUTED contract must be sorted first in Card 2
        assert audit["active_owners_zero_meds"][0]["owner_name"] == "Open Contract Zero Meds LLC"
        assert audit["active_owners_zero_meds"][0]["archive_readiness"] == "HAS_OPEN_CONTRACT"
        safe_by_name = {
            item["owner_name"]: item for item in audit["active_owners_zero_meds"][1:]
        }
        assert safe_by_name["Gramercy Fleet Associates"]["archive_readiness"] == "SAFE_TO_ARCHIVE"
        assert safe_by_name["=Evil Formula Owner"]["archive_readiness"] == "SAFE_TO_ARCHIVE"

        # 2. Verify CSV export RBAC (unauthenticated -> 302, DRIVER -> 403, STAFF -> 200)
        export_url = reverse("contracts_cleanup_export")
        assert client.get(export_url).status_code == 302

        assert client.login(username=driver_user.username, password="testpassword123!")
        assert client.get(export_url).status_code == 403
        client.logout()

        assert client.login(username=cs_user.username, password="testpassword123!")
        cs_csv_resp = client.get(export_url)
        assert cs_csv_resp.status_code == 200
        assert cs_csv_resp["Content-Type"].startswith("text/csv")
        csv_text = cs_csv_resp.content.decode("utf-8")
        rows = list(csv.reader(StringIO(csv_text)))
        assert rows[0] == [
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
        # Verify all anomaly categories and Excel formula neutralization, with NO raw numeric owner IDs
        assert any(r[2] == "Archived Holding Corp" and r[6] == "8Z71" and r[1] == "Critical" for r in rows[1:])
        assert any(r[0] == "Orphan Active Medallion" and r[6] == "8Z72" and r[1] == "Critical" for r in rows[1:])
        assert any(
            r[2] == "Open Contract Zero Meds LLC" and r[8] == "Has Open Contract (Executed)"
            for r in rows[1:]
        )
        assert any(r[2] == "'=Evil Formula Owner" for r in rows[1:])
        for forbidden_id in ("971", "99972", "973", "974", "509"):
            assert forbidden_id not in csv_text
        client.logout()

        # 3. Verify Cleanup tab UI, filters, search, and /ops/ Scorecard Roster Health 1-to-1 match
        assert client.login(username=ops_user.username, password="testpassword123!")
        cleanup_resp = client.get(reverse("contracts_dashboard") + "?tab=cleanup")
        assert cleanup_resp.status_code == 200
        cleanup_body = html.unescape(cleanup_resp.content.decode())
        assert "Inactive or Archived Owners With Active Medallions" in cleanup_body
        assert "Archived Holding Corp" in cleanup_body
        assert "8Z71" in cleanup_body
        assert "Orphan Active Medallions" in cleanup_body
        assert "8Z72" in cleanup_body
        assert "Open Contract Zero Meds LLC" in cleanup_body
        assert "Has Open Contract" in cleanup_body
        assert "Safe to Archive" in cleanup_body
        assert "Download Cleanup CSV" in cleanup_body
        assert "Owner #" not in cleanup_body
        assert "#971" not in cleanup_body
        assert "#974" not in cleanup_body

        # Quick filters on Card 2
        open_only = client.get(reverse("contracts_dashboard") + "?tab=cleanup&archive_filter=open_contract")
        assert [r["owner_name"] for r in open_only.context["cleanup_archive_rows"]] == [
            "Open Contract Zero Meds LLC"
        ]
        safe_only = client.get(reverse("contracts_dashboard") + "?tab=cleanup&archive_filter=safe")
        safe_names = {r["owner_name"] for r in safe_only.context["cleanup_archive_rows"]}
        assert "Open Contract Zero Meds LLC" not in safe_names
        assert "Gramercy Fleet Associates" in safe_names

        # Search filters Card 1 by medallion number
        med_search = client.get(reverse("contracts_dashboard") + "?tab=cleanup&q=8Z71")
        assert [r["owner_name"] for r in med_search.context["cleanup_inactive_rows"]] == [
            "Archived Holding Corp"
        ]

        # /ops/ Exception Dashboard Bekman's Roster Health card matches audit counts 1-to-1
        ops_resp = client.get("/ops/")
        assert ops_resp.status_code == 200
        ops_cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
        roster_card = ops_cards["bekmans_roster_health"]
        assert roster_card["count"] == audit["counts"]["total_issues"]
        assert roster_card["severity"] == "red"
        assert roster_card["url"] == "/ops/contracts/?tab=cleanup"
        assert roster_card["details"] == [
            "1 Inactive w/ Active Meds",
            "1 Orphan Active Meds",
            "3 Active w/ 0 Meds to Archive",
        ]
        ops_body = html.unescape(ops_resp.content.decode())
        assert "1 Inactive w/ Active Meds" in ops_body
        assert "1 Orphan Active Meds" in ops_body
        assert "3 Active w/ 0 Meds to Archive" in ops_body
        assert "/ops/contracts/?tab=cleanup" in ops_body

        # 4. Clicking Add Contract from Card 1 for inactive owner 971 holding active med 8Z71 works cleanly
        upload_971_url = reverse("contracts_upload_owner", kwargs={"owner_id": 971})
        upload_get = client.get(upload_971_url)
        assert upload_get.status_code == 200
        dropdown_by_id = {o["owner_id"]: o for o in upload_get.context["pos_owners"]}
        assert 971 in dropdown_by_id
        assert "[Bekman's Inactive]" in dropdown_by_id[971]["display_label"]

        upload_post = client.post(
            upload_971_url,
            _valid_upload_payload(
                971,
                counterparty_name="Archived Holding Corp",
                officer_name="Victor Vance",
                counterparty_email="archived@holding.example",
                pdf_file=_make_pdf("owner_971_v1.pdf", unique_tag="owner-971-inactive-active-meds"),
            ),
        )
        assert upload_post.status_code == 302
        contract_971 = OwnerContract.objects.get(pos_owner_id=971)

        # Tracked Contracts and Detail must highlight EXECUTED contract on inactive owner w/ active meds in red
        tracked_resp = client.get(reverse("contracts_dashboard") + "?tab=tracked")
        tracked_body = html.unescape(tracked_resp.content.decode())
        assert "Bekman's Inactive (Active Meds)" in tracked_body
        # Contract 974 (0 active meds) keeps amber 0 Active Meds badge
        assert "0 Active Meds" in tracked_body

        detail_971 = client.get(reverse("contracts_detail", kwargs={"contract_id": contract_971.id}))
        assert detail_971.status_code == 200
        assert "Bekman's Inactive (Active Meds)" in html.unescape(detail_971.content.decode())
        assert contract_974.id is not None
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (9971, 9972);")
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id IN (971, 973, 974);")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_non_admin_without_contracts_module_gets_403_on_all_contract_endpoints(client, seeded_pos_mirror):
    # Seed a contract using an Operations user WITH contracts access
    ops_with = _create_staff_user("ops_with_contracts", "Operations", grant_contracts=True)
    assert client.login(username=ops_with.username, password="testpassword123!")
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(501)).status_code == 302
    contract = OwnerContract.objects.get(pos_owner_id=501)
    doc = contract.current_doc
    client.logout()

    # Operations user WITHOUT contracts module access receives 403 on EVERY contracts endpoint
    ops_without = _create_staff_user("ops_no_contracts", "Operations", grant_contracts=False)
    assert client.login(username=ops_without.username, password="testpassword123!")

    assert client.get(reverse("contracts_dashboard")).status_code == 403
    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(502)).status_code == 403
    assert client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 502})).status_code == 403
    assert client.get(reverse("contracts_htmx_prefill") + "?owner_id=502").status_code == 403
    assert client.get(reverse("contracts_detail", kwargs={"contract_id": contract.id})).status_code == 403
    assert client.get(reverse("contracts_document_pdf", kwargs={"doc_id": doc.id})).status_code == 403
    assert client.post(reverse("contracts_toggle_auto_email", kwargs={"contract_id": contract.id})).status_code == 403
    assert client.post(reverse("contracts_exempt_owner", kwargs={"pos_owner_id": 502})).status_code == 403
    assert client.post(reverse("contracts_remove_exemption", kwargs={"pos_owner_id": 502})).status_code == 403
    assert client.post(reverse("contracts_delete", kwargs={"contract_id": contract.id})).status_code == 403
    assert client.get(reverse("contracts_cleanup_export")).status_code == 403


@pytest.mark.django_db
def test_contracts_tracked_window_filters(client):
    from apps.core.time_utils import eastern_today

    ops_user = _create_staff_user("ops_contract_windows", "Operations", grant_contracts=True)
    assert client.login(username=ops_user.username, password="testpassword123!")
    today = eastern_today()

    # Urgent: expiration within <= 15 days and non-auto-renewing
    c_urgent = OwnerContract.objects.create(
        pos_owner_id=601,
        counterparty_name="Urgent Owner Corp",
        counterparty_email="urgent@example.com",
        effective_date=today - timedelta(days=355),
        expiration_date=today + timedelta(days=10),
        auto_renew=False,
        notice_days=30,
        auto_email_enabled=True,
        updated_by=ops_user,
    )
    # Review: notice window active (urgent_limit < notice_cutoff_date <= review_limit)
    c_review = OwnerContract.objects.create(
        pos_owner_id=602,
        counterparty_name="Review Owner Corp",
        counterparty_email="review@example.com",
        effective_date=today - timedelta(days=275),
        expiration_date=today + timedelta(days=90),
        notice_days=60,
        auto_email_enabled=False,
        updated_by=ops_user,
    )
    # Safe: well outside notice window
    c_safe = OwnerContract.objects.create(
        pos_owner_id=603,
        counterparty_name="Safe Owner Corp",
        counterparty_email="safe@example.com",
        effective_date=today - timedelta(days=60),
        expiration_date=today + timedelta(days=300),
        notice_days=60,
        auto_email_enabled=False,
        updated_by=ops_user,
    )

    resp_urgent = client.get(reverse("contracts_dashboard"), {"tab": "tracked", "window": "urgent"})
    assert resp_urgent.status_code == 200
    assert [r["contract"].id for r in resp_urgent.context["contract_rows"]] == [c_urgent.id]

    resp_review = client.get(reverse("contracts_dashboard"), {"tab": "tracked", "window": "review"})
    assert resp_review.status_code == 200
    assert [r["contract"].id for r in resp_review.context["contract_rows"]] == [c_review.id]

    resp_auto = client.get(reverse("contracts_dashboard"), {"tab": "tracked", "window": "auto_email"})
    assert resp_auto.status_code == 200
    assert [r["contract"].id for r in resp_auto.context["contract_rows"]] == [c_urgent.id]

    resp_all = client.get(reverse("contracts_dashboard"), {"tab": "tracked"})
    assert resp_all.status_code == 200
    assert {r["contract"].id for r in resp_all.context["contract_rows"]} == {c_urgent.id, c_review.id, c_safe.id}
