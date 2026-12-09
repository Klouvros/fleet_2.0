import os
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse

from apps.contracts.admin import ContractAlertLogAdmin, ContractDocumentAdmin
from apps.contracts.models import ContractAlertLog, ContractDocument, MedallionContract
from apps.core.models import AuditLog, User


def _make_pdf(name: str = "contract.pdf", unique_tag: str = "v1") -> SimpleUploadedFile:
    content = (
        f"%PDF-1.4\n% Fleet 2.0 synthetic test PDF ({unique_tag})\n"
        f"1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
    ).encode("utf-8")
    return SimpleUploadedFile(name, content, content_type="application/pdf")


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    """Redirect MEDIA_ROOT to pytest tmp_path so test PDFs never pollute the repo."""
    settings.MEDIA_ROOT = tmp_path / "media"
    return settings.MEDIA_ROOT


def _create_staff_user(username: str, group_name: str, *, is_superuser: bool = False) -> User:
    group, _ = Group.objects.get_or_create(name=group_name)
    user = User.objects.create_user(
        username=username,
        password="testpassword123!",
        user_type=User.UserType.STAFF,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    return user


def _valid_upload_payload(medallion_no: str = "1A32", **overrides) -> dict:
    data = {
        "medallion_no": medallion_no,
        "doc_type": ContractDocument.DocType.NEW,
        "status": MedallionContract.Status.EXECUTED,
        "signed_confirmed": "on",
        "counterparty_name": "Harbor Cab Holdings",
        "counterparty_email": "billing@harborcab.example",
        "counterparty_phone": "212-555-0101",
        "effective_date": "2026-01-01",
        "expiration_date": "2027-01-01",
        "auto_renew": "on",
        "renewal_term_months": "12",
        "notice_days": "60",
        "monthly_fee": "765.00",
        "auto_email_enabled": "",
        "notes": "Initial management agreement",
        "pdf_file": _make_pdf(f"{medallion_no}_v1.pdf", unique_tag=f"{medallion_no}-v1"),
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
def test_notice_cutoff_date_auto_calculated_on_save():
    ops_user = _create_staff_user("ops_cutoff", "Operations")

    contract = MedallionContract.objects.create(
        medallion_no="1a32",
        status=MedallionContract.Status.DRAFT,
        counterparty_name="Harbor Cab Holdings",
        counterparty_email="billing@harborcab.example",
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        notice_days=60,
        monthly_fee=Decimal("765.00"),
        updated_by=ops_user,
    )
    assert contract.medallion_no == "1A32"
    assert contract.notice_cutoff_date == date(2027, 1, 1) - timedelta(days=60)

    # Updating notice_days recomputes notice_cutoff_date automatically
    contract.notice_days = 90
    contract.save(update_fields=["notice_days"])
    contract.refresh_from_db()
    assert contract.notice_cutoff_date == date(2027, 1, 1) - timedelta(days=90)


@pytest.mark.django_db
def test_pdf_magic_bytes_sha256_dedup_and_non_zero_file_on_disk(client):
    ops_user = _create_staff_user("ops_pdf", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    # Reject non-.pdf extension
    bad_ext = SimpleUploadedFile("contract.txt", b"%PDF-1.4 fake", content_type="text/plain")
    resp = client.post(upload_url, _valid_upload_payload("1A32", pdf_file=bad_ext))
    assert resp.status_code == 200
    assert MedallionContract.objects.count() == 0

    # Reject .pdf file missing %PDF magic bytes
    bad_magic = SimpleUploadedFile("fake.pdf", b"NOT_A_PDF_HEADER", content_type="application/pdf")
    resp = client.post(upload_url, _valid_upload_payload("1A32", pdf_file=bad_magic))
    assert resp.status_code == 200
    assert MedallionContract.objects.count() == 0

    # Valid upload succeeds and saves non-empty PDF beginning with %PDF on disk (seek(0) guard)
    pdf_bytes = b"%PDF-1.4\n% Unique valid contract payload 1A32\n%%EOF\n"
    good_pdf = SimpleUploadedFile("signed_1a32.pdf", pdf_bytes, content_type="application/pdf")
    resp = client.post(upload_url, _valid_upload_payload("1A32", pdf_file=good_pdf))
    assert resp.status_code == 302

    doc = ContractDocument.objects.get(contract__medallion_no="1A32", version_number=1)
    assert os.path.exists(doc.pdf_file.path)
    assert os.path.getsize(doc.pdf_file.path) > 0
    with open(doc.pdf_file.path, "rb") as fh:
        disk_bytes = fh.read()
    assert disk_bytes.startswith(b"%PDF")
    assert disk_bytes == pdf_bytes

    # Exact duplicate SHA-256 upload on another medallion must be rejected
    dup_pdf = SimpleUploadedFile("dup_copy.pdf", pdf_bytes, content_type="application/pdf")
    dup_resp = client.post(upload_url, _valid_upload_payload("2B14", pdf_file=dup_pdf))
    assert dup_resp.status_code == 200
    assert "Duplicate PDF" in dup_resp.content.decode()
    assert not MedallionContract.objects.filter(medallion_no="2B14").exists()


@pytest.mark.django_db
def test_executed_status_requires_signed_confirmed(client):
    ops_user = _create_staff_user("ops_signed", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    payload = _valid_upload_payload("2B14")
    payload.pop("signed_confirmed")
    resp = client.post(upload_url, payload)
    assert resp.status_code == 200
    assert "signed" in resp.content.decode().lower()
    assert not MedallionContract.objects.filter(medallion_no="2B14").exists()

    # Checking signed_confirmed allows EXECUTED save
    ok_payload = _valid_upload_payload("2B14", signed_confirmed="on")
    ok_resp = client.post(upload_url, ok_payload)
    assert ok_resp.status_code == 302
    assert MedallionContract.objects.get(medallion_no="2B14").status == MedallionContract.Status.EXECUTED


@pytest.mark.django_db
def test_addendum_updates_allowed_fields_and_preserves_master_dates_and_current_doc(client):
    ops_user = _create_staff_user("ops_addendum", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    # Create master contract v1
    resp1 = client.post(upload_url, _valid_upload_payload("3C47"))
    assert resp1.status_code == 302

    master = MedallionContract.objects.get(medallion_no="3C47")
    original_effective = master.effective_date
    original_expiration = master.expiration_date
    original_notice_days = master.notice_days
    original_cutoff = master.notice_cutoff_date
    original_current_doc_id = master.current_doc_id

    # Upload ADDENDUM omitting expiration_date (not required on addendums)
    addendum_payload = {
        "medallion_no": "3C47",
        "doc_type": ContractDocument.DocType.ADDENDUM,
        "monthly_fee": "810.50",
        "counterparty_email": "newbilling@queensboro.example",
        "counterparty_phone": "718-555-9999",
        "auto_email_enabled": "on",
        "notes": "Mid-term fee adjustment signed by owner",
        "pdf_file": _make_pdf("3c47_addendum.pdf", unique_tag="3C47-addendum-v2"),
    }
    resp2 = client.post(upload_url, addendum_payload)
    assert resp2.status_code == 302

    master.refresh_from_db()
    assert master.monthly_fee == Decimal("810.50")
    assert master.counterparty_email == "newbilling@queensboro.example"
    assert master.counterparty_phone == "718-555-9999"
    assert master.auto_email_enabled is True
    assert "Addendum v2: Mid-term fee adjustment signed by owner" in master.notes

    # Master dates and current_doc MUST remain preserved
    assert master.effective_date == original_effective
    assert master.expiration_date == original_expiration
    assert master.notice_days == original_notice_days
    assert master.notice_cutoff_date == original_cutoff
    assert master.current_doc_id == original_current_doc_id

    # v2 ContractDocument created on disk with non-zero %PDF content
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

    resp1 = client.post(upload_url, _valid_upload_payload("4D88", auto_email_enabled="on"))
    assert resp1.status_code == 302

    # Termination allows expiration_date == effective_date
    term_payload = {
        "medallion_no": "4D88",
        "doc_type": ContractDocument.DocType.TERMINATION,
        "effective_date": "2026-08-01",
        "expiration_date": "2026-08-01",
        "monthly_fee": "0.00",
        "notes": "Mutual termination executed",
        "pdf_file": _make_pdf("4d88_term.pdf", unique_tag="4D88-term-v2"),
    }
    resp2 = client.post(upload_url, term_payload)
    assert resp2.status_code == 302

    contract = MedallionContract.objects.get(medallion_no="4D88")
    assert contract.status == MedallionContract.Status.TERMINATED
    assert contract.auto_email_enabled is False
    assert contract.current_doc.version_number == 2


@pytest.mark.django_db
@pytest.mark.parametrize("group_name", ["Customer Service", "Executive"])
def test_read_only_roles_can_view_dashboard_and_pdf_but_get_403_on_upload(client, group_name):
    ops_user = _create_staff_user(f"ops_seed_{group_name[:2]}", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    resp = client.post(reverse("contracts_upload"), _valid_upload_payload("5E19"))
    assert resp.status_code == 302
    doc = ContractDocument.objects.get(contract__medallion_no="5E19", version_number=1)
    client.logout()

    readonly_user = _create_staff_user(f"ro_{group_name.lower().replace(' ', '_')}", group_name)
    assert client.login(username=readonly_user.username, password="testpassword123!")

    # Allowed read-only endpoints
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("contracts_detail", kwargs={"medallion_no": "5E19"})).status_code == 200

    pdf_resp = client.get(reverse("contracts_document_pdf", kwargs={"doc_id": doc.id}))
    assert pdf_resp.status_code == 200
    assert pdf_resp["Content-Type"] == "application/pdf"
    streamed_bytes = b"".join(pdf_resp.streaming_content)
    assert streamed_bytes.startswith(b"%PDF")

    # Blocked write endpoints (GET and POST)
    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.post(reverse("contracts_upload"), _valid_upload_payload("6F05")).status_code == 403
    assert client.get(reverse("contracts_upload_medallion", kwargs={"medallion_no": "5E19"})).status_code == 403
    assert client.post(
        reverse("contracts_upload_medallion", kwargs={"medallion_no": "5E19"}),
        _valid_upload_payload("5E19"),
    ).status_code == 403


@pytest.mark.django_db
def test_operations_cannot_bypass_allow_older_date_while_admin_can(client):
    ops_user = _create_staff_user("ops_backfill", "Operations")
    admin_user = _create_staff_user("admin_backfill", "Admin")
    upload_url = reverse("contracts_upload")

    # Seed existing contract starting 2026-06-01
    assert client.login(username=ops_user.username, password="testpassword123!")
    resp1 = client.post(
        upload_url,
        _valid_upload_payload(
            "6F05",
            effective_date="2026-06-01",
            expiration_date="2027-06-01",
        ),
    )
    assert resp1.status_code == 302

    # Operations attempts backfill with older effective_date and forged allow_older_date=on -> rejected
    older_payload_ops = _valid_upload_payload(
        "6F05",
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2026-01-01",
        expiration_date="2027-01-01",
        allow_older_date="on",
        pdf_file=_make_pdf("6f05_older_ops.pdf", unique_tag="6F05-older-ops"),
    )
    resp_ops = client.post(upload_url, older_payload_ops)
    assert resp_ops.status_code == 200
    assert "Only Admin users" in resp_ops.content.decode()
    assert ContractDocument.objects.filter(contract__medallion_no="6F05").count() == 1

    # Admin submits same older effective_date with allow_older_date=on -> succeeds
    client.logout()
    assert client.login(username=admin_user.username, password="testpassword123!")
    older_payload_admin = _valid_upload_payload(
        "6F05",
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2026-01-01",
        expiration_date="2027-01-01",
        allow_older_date="on",
        pdf_file=_make_pdf("6f05_older_admin.pdf", unique_tag="6F05-older-admin"),
    )
    resp_admin = client.post(upload_url, older_payload_admin)
    assert resp_admin.status_code == 302
    assert ContractDocument.objects.filter(contract__medallion_no="6F05").count() == 2
    assert MedallionContract.objects.get(medallion_no="6F05").effective_date == date(2026, 1, 1)


@pytest.mark.django_db
def test_audit_log_written_on_create_renewal_and_addendum(client):
    ops_user = _create_staff_user("ops_audit", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    # 1. CREATE
    assert client.post(upload_url, _valid_upload_payload("8H23")).status_code == 302

    # 2. RENEWAL
    renewal_payload = _valid_upload_payload(
        "8H23",
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2027-01-01",
        expiration_date="2028-01-01",
        monthly_fee="800.00",
        pdf_file=_make_pdf("8h23_v2.pdf", unique_tag="8H23-renewal-v2"),
    )
    assert client.post(upload_url, renewal_payload).status_code == 302

    # 3. ADDENDUM
    addendum_payload = {
        "medallion_no": "8H23",
        "doc_type": ContractDocument.DocType.ADDENDUM,
        "monthly_fee": "825.00",
        "counterparty_email": "mgmt@triborough.example",
        "notes": "Rate amendment",
        "pdf_file": _make_pdf("8h23_v3.pdf", unique_tag="8H23-addendum-v3"),
    }
    assert client.post(upload_url, addendum_payload).status_code == 302

    logs = list(
        AuditLog.objects.filter(module="contracts", record_id="8H23").order_by("timestamp", "id")
    )
    assert [log.action for log in logs] == ["CREATE", "RENEWAL", "ADDENDUM"]
    assert all(log.actor_id == ops_user.id for log in logs)
    assert logs[2].diff_json["monthly_fee"]["new"] == "825.00"


@pytest.mark.django_db
def test_run_contract_alerts_dry_run_external_email_gating(settings):
    settings.CONTRACTS_OPS_EMAILS = ["ops@fleet.local"]
    settings.CONTRACTS_MGMT_EMAILS = ["mgmt@fleet.local"]
    ops_user = _create_staff_user("ops_alerts", "Operations")

    # Monday 2026-06-01
    as_of = date(2026, 6, 1)

    # 1. EXECUTED + auto_email_enabled=False, 45d to cutoff (60D window) -> external email BLOCKED
    MedallionContract.objects.create(
        medallion_no="1A32",
        status=MedallionContract.Status.EXECUTED,
        counterparty_name="Blocked Owner LLC",
        counterparty_email="blocked@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=45 + 60),
        notice_days=60,
        monthly_fee=Decimal("765.00"),
        auto_email_enabled=False,
        updated_by=ops_user,
    )

    # 2. EXECUTED + auto_email_enabled=True, 45d to cutoff (60D window) -> external email PLANNED
    MedallionContract.objects.create(
        medallion_no="2B14",
        status=MedallionContract.Status.EXECUTED,
        counterparty_name="Enabled Owner LLC",
        counterparty_email="enabled@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=45 + 60),
        notice_days=60,
        monthly_fee=Decimal("820.00"),
        auto_email_enabled=True,
        updated_by=ops_user,
    )

    # 3. SENT + auto_email_enabled=True, 20d to cutoff (30D window) -> external email BLOCKED (not EXECUTED)
    MedallionContract.objects.create(
        medallion_no="3C47",
        status=MedallionContract.Status.SENT,
        counterparty_name="Pending Signature LLC",
        counterparty_email="pending@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=20 + 60),
        notice_days=60,
        monthly_fee=Decimal("750.00"),
        auto_email_enabled=True,
        updated_by=ops_user,
    )

    # 4. EXECUTED, 5d to cutoff (7D window) -> management escalation PLANNED
    MedallionContract.objects.create(
        medallion_no="4D88",
        status=MedallionContract.Status.EXECUTED,
        counterparty_name="Urgent Owner LLC",
        counterparty_email="urgent@example.com",
        effective_date=as_of - timedelta(days=300),
        expiration_date=as_of + timedelta(days=5 + 60),
        notice_days=60,
        monthly_fee=Decimal("845.00"),
        auto_email_enabled=False,
        updated_by=ops_user,
    )

    out = StringIO()
    call_command("run_contract_alerts", "--dry-run", "--as-of", as_of.isoformat(), stdout=out)
    output = out.getvalue()

    assert "blocked@example.com" not in output
    assert "pending@example.com" not in output
    assert "2B14 | 60D | EMAIL -> enabled@example.com" in output
    assert "4D88 | 7D | EMAIL -> mgmt@fleet.local" in output
    assert "MONDAY HEARTBEAT" in output

    # Dry-run MUST NOT write any SENT rows
    assert ContractAlertLog.objects.filter(
        delivery_status=ContractAlertLog.DeliveryStatus.SENT
    ).count() == 0


@pytest.mark.django_db
def test_admin_append_only_permissions():
    admin_user = _create_staff_user("super_admin_test", "Admin", is_superuser=True)
    request = RequestFactory().get("/admin/")
    request.user = admin_user
    site = AdminSite()

    doc_admin = ContractDocumentAdmin(ContractDocument, site)
    assert doc_admin.has_delete_permission(request) is False

    alert_admin = ContractAlertLogAdmin(ContractAlertLog, site)
    assert alert_admin.has_add_permission(request) is False
    assert alert_admin.has_change_permission(request) is False
    assert alert_admin.has_delete_permission(request) is False
