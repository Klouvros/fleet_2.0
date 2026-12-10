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

from apps.contracts.admin import ContractAlertLogAdmin, ContractDocumentAdmin
from apps.contracts.models import ContractAlertLog, ContractDocument, OwnerContract
from apps.core.models import AuditLog, User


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


def _valid_upload_payload(pos_owner_id: int = 501, **overrides) -> dict:
    data = {
        "pos_owner_id": str(pos_owner_id),
        "doc_type": ContractDocument.DocType.NEW,
        "status": OwnerContract.Status.EXECUTED,
        "signed_confirmed": "on",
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
def test_owner_contract_has_no_money_fields_and_computes_notice_cutoff():
    assert not hasattr(OwnerContract, "monthly_fee")
    assert not hasattr(ContractDocument, "monthly_fee")
    assert not hasattr(OwnerContract, "medallion_no")

    ops_user = _create_staff_user("ops_cutoff", "Operations")

    contract = OwnerContract.objects.create(
        pos_owner_id=501,
        status=OwnerContract.Status.DRAFT,
        counterparty_name="Harbor Cab Holdings LLC",
        officer_name="Arthur Pendelton",
        counterparty_email="billing@harborcab.example",
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        notice_days=60,
        updated_by=ops_user,
    )
    assert contract.notice_cutoff_date == date(2027, 1, 1) - timedelta(days=60)

    # Updating notice_days recomputes notice_cutoff_date automatically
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

    # Valid upload succeeds and saves non-empty PDF beginning with %PDF on disk (seek(0) guard)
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
def test_executed_status_requires_signed_confirmed(client):
    ops_user = _create_staff_user("ops_signed", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    upload_url = reverse("contracts_upload")

    payload = _valid_upload_payload(502)
    payload.pop("signed_confirmed")
    resp = client.post(upload_url, payload)
    assert resp.status_code == 200
    assert "signed" in resp.content.decode().lower()
    assert not OwnerContract.objects.filter(pos_owner_id=502).exists()

    ok_resp = client.post(upload_url, _valid_upload_payload(502, signed_confirmed="on"))
    assert ok_resp.status_code == 302
    assert OwnerContract.objects.get(pos_owner_id=502).status == OwnerContract.Status.EXECUTED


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

    # Upload ADDENDUM omitting expiration_date (not required on addendums)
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

    # Master dates, status, and current_doc MUST remain preserved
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
def test_dashboard_live_medallion_rollup_missing_owners_and_htmx_prefill(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_rollup", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")

    # Create contract for multi-medallion owner #501 (owns 1A32, 6F05, 1K55)
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(501)).status_code == 302

    # Tracked tab shows owner #501 with its 3 active synced medallions (excluding inactive duplicate Y199432C)
    dash_resp = client.get(reverse("contracts_dashboard"))
    assert dash_resp.status_code == 200
    body = dash_resp.content.decode()
    assert "Harbor Cab Holdings LLC" in body
    assert "1A32" in body
    assert "6F05" in body
    assert "1K55" in body
    contract_row = next(r for r in dash_resp.context["contract_rows"] if r["contract"].pos_owner_id == 501)
    assert contract_row["medallion_count"] == 3
    assert contract_row["medallion_numbers"] == ["1A32", "1K55", "6F05"]
    assert contract_row["pos_owner_inactive"] is False

    # Missing tab lists uncontracted active POS owners and EXCLUDES inactive owners (#506, #507)
    missing_resp = client.get(reverse("contracts_dashboard") + "?tab=missing")
    assert missing_resp.status_code == 200
    missing_body = missing_resp.content.decode()
    assert "Midtown Transit Group" in missing_body
    assert "Harbor Cab Holdings LLC" not in missing_body
    assert "Hudson Metro Leasing" not in missing_body
    assert "Sunnyside Transit LLC" not in missing_body
    assert missing_resp.context["kpis"]["uncontracted_active"] == 7

    # Upload dropdown excludes inactive owners (#506, #507)
    upload_get = client.get(reverse("contracts_upload"))
    assert upload_get.status_code == 200
    dropdown_ids = {o["owner_id"] for o in upload_get.context["pos_owners"]}
    assert 502 in dropdown_ids
    assert 506 not in dropdown_ids
    assert 507 not in dropdown_ids

    # HTMX prefill pulls from PosOwner for uncontracted owner #502 (with live active medallions & pos_exp_date)
    prefill_resp = client.get(reverse("contracts_htmx_prefill") + "?owner_id=502")
    assert prefill_resp.status_code == 200
    prefill_body = prefill_resp.content.decode()
    assert "Midtown Transit Group" in prefill_body
    assert "Miriam Goldstein" in prefill_body
    assert "ops@midtowntransit.example" in prefill_body
    assert "2B14" in prefill_body
    assert "8H23" in prefill_body


@pytest.mark.django_db
def test_active_filter_edge_cases_and_pos_inactive_badge(client, seeded_pos_mirror):
    ops_user = _create_staff_user("ops_active_edge", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")

    try:
        # Insert 2 edge-case active owners via sync_writer:
        #   951: status_id=0 with non-"ACTIVE" text label -> MUST be included as active
        #   952: status_id=9 with status="ACTIVE" -> MUST be included as active
        #   953: status_id=3 with status="CLOSED" -> MUST be excluded as inactive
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
                ],
            )
        seeded_pos_mirror.commit()

        # Verify Missing Contracts & upload dropdown include 951 and 952, but exclude 953 (and 506, 507)
        missing_resp = client.get(reverse("contracts_dashboard") + "?tab=missing")
        missing_ids = {row["owner"].owner_id for row in missing_resp.context["missing_owner_rows"]}
        assert 951 in missing_ids
        assert 952 in missing_ids
        assert 953 not in missing_ids
        assert 506 not in missing_ids
        assert missing_resp.context["kpis"]["uncontracted_active"] == len(missing_ids)

        upload_resp = client.get(reverse("contracts_upload"))
        dropdown_ids = {o["owner_id"] for o in upload_resp.context["pos_owners"]}
        assert 951 in dropdown_ids
        assert 952 in dropdown_ids
        assert 953 not in dropdown_ids

        # Existing contract for an inactive owner (#506) remains visible with POS Inactive badge
        OwnerContract.objects.create(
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
        tracked_body = tracked_resp.content.decode()
        assert "Hudson Metro Leasing" in tracked_body
        assert "POS Inactive" in tracked_body
        row_506 = next(r for r in tracked_resp.context["contract_rows"] if r["contract"].pos_owner_id == 506)
        assert row_506["pos_owner_inactive"] is True
        assert row_506["medallion_count"] == 0  # 7G61 is inactive, so 0 active medallions

        detail_resp = client.get(reverse("contracts_detail", kwargs={"owner_id": 506}))
        assert detail_resp.status_code == 200
        assert "POS Inactive" in detail_resp.content.decode()
        assert detail_resp.context["pos_owner_inactive"] is True
        assert detail_resp.context["owner_medallions"] == []

        # Editing an existing contract whose owner became inactive still includes #506 in dropdown
        edit_upload_resp = client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 506}))
        assert edit_upload_resp.status_code == 200
        edit_dropdown_ids = {o["owner_id"] for o in edit_upload_resp.context["pos_owners"]}
        assert 506 in edit_dropdown_ids
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id IN (951, 952, 953);")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
@pytest.mark.parametrize("group_name", ["Customer Service", "Executive"])
def test_read_only_roles_can_view_dashboard_and_pdf_but_get_403_on_upload(client, group_name):
    ops_user = _create_staff_user(f"ops_seed_{group_name[:2]}", "Operations")
    assert client.login(username=ops_user.username, password="testpassword123!")
    resp = client.post(reverse("contracts_upload"), _valid_upload_payload(505))
    assert resp.status_code == 302
    doc = ContractDocument.objects.get(contract__pos_owner_id=505, version_number=1)
    client.logout()

    readonly_user = _create_staff_user(f"ro_{group_name.lower().replace(' ', '_')}", group_name)
    assert client.login(username=readonly_user.username, password="testpassword123!")

    # Allowed read-only endpoints
    assert client.get(reverse("contracts_dashboard")).status_code == 200
    assert client.get(reverse("contracts_detail", kwargs={"owner_id": 505})).status_code == 200

    pdf_resp = client.get(reverse("contracts_document_pdf", kwargs={"doc_id": doc.id}))
    assert pdf_resp.status_code == 200
    assert pdf_resp["Content-Type"] == "application/pdf"
    streamed_bytes = b"".join(pdf_resp.streaming_content)
    assert streamed_bytes.startswith(b"%PDF")

    # Blocked write endpoints
    assert client.get(reverse("contracts_upload")).status_code == 403
    assert client.post(reverse("contracts_upload"), _valid_upload_payload(508)).status_code == 403
    assert client.get(reverse("contracts_upload_owner", kwargs={"owner_id": 505})).status_code == 403
    assert client.post(
        reverse("contracts_upload_owner", kwargs={"owner_id": 505}),
        _valid_upload_payload(505),
    ).status_code == 403
    assert client.get(reverse("contracts_htmx_prefill") + "?owner_id=505").status_code == 403
    assert client.post(reverse("contracts_toggle_auto_email", kwargs={"owner_id": 505})).status_code == 403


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

    # Operations attempts backfill with older effective_date and forged allow_older_date=on -> rejected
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

    # Admin submits same older effective_date with allow_older_date=on -> succeeds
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

    # 1. CREATE
    assert client.post(upload_url, _valid_upload_payload(509)).status_code == 302

    # 2. RENEWAL
    renewal_payload = _valid_upload_payload(
        509,
        doc_type=ContractDocument.DocType.RENEWAL,
        effective_date="2027-01-01",
        expiration_date="2028-01-01",
        pdf_file=_make_pdf("owner_509_v2.pdf", unique_tag="509-renewal-v2"),
    )
    assert client.post(upload_url, renewal_payload).status_code == 302

    # 3. ADDENDUM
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
    assert [log.action for log in logs] == ["CREATE", "RENEWAL", "ADDENDUM"]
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

    # 3. SENT + auto_email_enabled=True, 20d to cutoff (30D) -> external email BLOCKED (not EXECUTED)
    OwnerContract.objects.create(
        pos_owner_id=503,
        status=OwnerContract.Status.SENT,
        counterparty_name="Queensboro Medallion Corp",
        counterparty_email="pending@example.com",
        effective_date=as_of - timedelta(days=200),
        expiration_date=as_of + timedelta(days=20 + 60),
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
    assert "pending@example.com" not in output
    assert "Owner #502 (Midtown Transit Group; medallions=2B14,8H23) | 60D | EMAIL -> enabled@example.com" in output
    assert "Owner #504 (East River Mobility LLC; medallions=3M12,4D88) | 7D | EMAIL -> mgmt@fleet.local" in output
    assert "MONDAY HEARTBEAT" in output
    assert "$" not in output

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
