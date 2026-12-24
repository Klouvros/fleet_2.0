from datetime import date, datetime
from decimal import Decimal
import io

import openpyxl
import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.permissions import ACCESS_EDIT
from apps.insurance.models import (
    HerefordImportRun,
    InsuranceSettings,
    LiabilityPolicy,
)
from apps.insurance.services import compute_liability_summary

LIVE_HEADERS = [
    "Classification",
    "Status",
    "Effective_date",
    "AnnualPremium",
    "PolicyNumber",
    "InsuredType",
    "InsuredName",
]


def _build_xlsx_bytes(rows: list[list], headers: list[str] | None = None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(LIVE_HEADERS if headers is None else headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


TEST_TAXI_ID_BASE = 900000


@pytest.fixture(autouse=True)
def cleanup_synthetic_pos_medallions(sync_writer_conn):
    """Remove only synthetic test pos_medallions rows via DELETE (RowExclusiveLock — never deadlocks with Django SELECT)."""
    yield
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id >= %s;", (TEST_TAXI_ID_BASE,))
    sync_writer_conn.commit()


def _seed_pos_medallions(sync_writer_conn, entries: list[tuple[int, str, str, str, int, str]]):
    """Insert synthetic pos_medallions rows as sync_writer (taxi_id >= 900000 to avoid seed_mock_pos rows)."""
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id >= %s;", (TEST_TAXI_ID_BASE,))
        for taxi_id, med_no, owner_name, ins_policy, status_id, status_txt in entries:
            assert taxi_id >= TEST_TAXI_ID_BASE
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, status_id, status, owner_id, owner_name, ins_policy
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (taxi_id, med_no, status_id, status_txt, taxi_id, owner_name, ins_policy),
            )
    sync_writer_conn.commit()


def _make_staff_user(username: str, *, has_finance: bool = False, is_superuser: bool = False) -> User:
    group, _ = Group.objects.get_or_create(name="Finance" if has_finance else "Operations")
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        has_finance_access=has_finance,
    )
    user.groups.add(group)
    if has_finance and not is_superuser:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="insurance_finance",
            defaults={"access_level": ACCESS_EDIT},
        )
    return user


@pytest.mark.django_db
def test_hereford_api_auth_and_method_gates(client, settings):
    url = reverse("insurance_api:hereford_import")
    assert url == "/api/insurance/hereford-import/"

    # GET rejected with 405
    resp = client.get(url)
    assert resp.status_code == 405

    # Unset token -> 503
    settings.HEREFORD_IMPORT_TOKEN = ""
    resp = client.post(url)
    assert resp.status_code == 503
    assert resp.json()["ok"] is False

    # Configured token: missing / malformed / invalid -> 401
    settings.HEREFORD_IMPORT_TOKEN = "super-secret-hereford-token-2026"

    resp = client.post(url)
    assert resp.status_code == 401

    resp = client.post(url, HTTP_AUTHORIZATION="Basic abc123")
    assert resp.status_code == 401

    resp = client.post(url, HTTP_AUTHORIZATION="Bearer wrong-token")
    assert resp.status_code == 401


@pytest.mark.django_db
def test_hereford_api_rejects_bad_uploads_and_html_spoof(client, settings):
    settings.HEREFORD_IMPORT_TOKEN = "test-hereford-token"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer test-hereford-token"}

    # Missing file field
    resp = client.post(url, {}, **auth)
    assert resp.status_code == 400

    # Unsupported extension
    bad_ext = SimpleUploadedFile("report.txt", b"hello", content_type="text/plain")
    resp = client.post(url, {"file": bad_ext}, **auth)
    assert resp.status_code == 400

    # HTML login page saved as .xlsx
    html_spoof = SimpleUploadedFile(
        "PolicyListReport.xlsx",
        b"<!DOCTYPE html><html><body>Please log in</body></html>",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp = client.post(url, {"file": html_spoof}, **auth)
    assert resp.status_code == 400
    assert "HTML" in resp.json()["error"]

    # Non-ZIP garbage saved as .xlsx
    corrupt_xlsx = SimpleUploadedFile("PolicyListReport.xlsx", b"not a zip archive at all")
    resp = client.post(url, {"file": corrupt_xlsx}, **auth)
    assert resp.status_code == 400

    # Missing required headers
    bad_hdr_bytes = _build_xlsx_bytes([["Foo", "Bar"]], headers=["PolicyNumber", "InsuredName"])
    bad_hdr_file = SimpleUploadedFile("PolicyListReport.xlsx", bad_hdr_bytes)
    resp = client.post(url, {"file": bad_hdr_file}, **auth)
    assert resp.status_code == 400
    assert "Missing required" in resp.json()["error"]

    # > 10 MB upload rejected with 400
    big_file = SimpleUploadedFile("PolicyListReport.csv", b"a" * (10 * 1024 * 1024 + 10))
    resp = client.post(url, {"file": big_file}, **auth)
    assert resp.status_code == 400
    assert "10 MB" in resp.json()["error"]


@pytest.mark.django_db
def test_hereford_xlsx_import_matching_quirks_idempotency_and_csuite_safety(
    client, settings, sync_writer_conn
):
    settings.HEREFORD_IMPORT_TOKEN = "live-test-token-123"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer live-test-token-123"}

    # Seed pos_mirror medallions with non-suffixed 10-char INSPOLICY
    # Two medallions share identical corporate owner_name; only 1A01 has INSPOLICY set!
    _seed_pos_medallions(
        sync_writer_conn,
        [
            (900101, "1A01", "DUAL CORP LLC", "PCA0312841", 0, "ACTIVE"),
            (900102, "1A02", "DUAL CORP LLC", "", 0, "ACTIVE"),
            (900103, "2B05", "MOHAMMAD M ROHMAN", "PCA0999001", 0, "ACTIVE"),
            (900104, "9Z99", "RETIRED CORP", "PCA0888001", 2, "INACTIVE"),
        ],
    )

    # Pre-existing legacy non-suffixed active LiabilityPolicy for PCA0312841
    legacy_row = LiabilityPolicy.objects.create(
        derived_policy="PCA0312841",
        policy_number="PCA0312841",
        medallion_no="1A01",
        insured_name="DUAL CORP LLC",
        annual_premium=Decimal("9500.00"),
        is_active=True,
    )

    xlsx_bytes = _build_xlsx_bytes(
        [
            # Expired prior renewal of PCA0312841 -> matched to 1A01, is_active=False
            [
                "Yellow Medallion",
                "Expired",
                "03/01/2024",
                "9671",
                "PCA0312841-4",
                "Corporation",
                "DUAL CORP LLC   ",
            ],
            # Overlapping In-Force renewal 1 (older effective_date) -> is_active=False
            [
                "Yellow Medallion",
                "In-Force",
                "03/01/2025",
                "10100.50",
                "PCA0312841-5",
                "Corporation",
                "DUAL CORP LLC ",
            ],
            # Overlapping In-Force renewal 2 (newer effective_date, Excel datetime) -> winner is_active=True!
            [
                "Yellow Medallion",
                "In-Force",
                datetime(2026, 3, 1, 0, 0),
                10500,
                "PCA0312841-6",
                "Corporation",
                "DUAL CORP LLC  ",
            ],
            # Second corporate policy for DUAL CORP LLC with NO pos_mirror INSPOLICY -> MUST NOT match 1A02 by InsuredName!
            [
                "Luxury Car Service",
                "In-Force",
                "04/15/2026",
                "4640",
                "PCA0777777-1",
                "Corporation",
                "DUAL CORP LLC",
            ],
            # Matched In-Force individual owner driver with trailing whitespace
            [
                "Yellow Medallion",
                "In-Force",
                "05/01/2026",
                "$11,102.00",
                "PCA0999001-2",
                "Individual- Owner Driver",
                "MOHAMMAD M ROHMAN   ",
            ],
            # Rating-Suspended with blank AnnualPremium -> annual_premium=None, is_active=False
            [
                "Yellow Medallion",
                "Rating-Suspended",
                "06/01/2026",
                "",
                "PCA0555555-1",
                "Individual- Owner Driver",
                "SUSPENDED DRIVER ",
            ],
            # Policy whose base_policy only belongs to INACTIVE medallion 9Z99 -> unmatched, is_active=False
            [
                "Yellow Medallion",
                "In-Force",
                "07/01/2026",
                "8000",
                "PCA0888001-3",
                "Corporation",
                "RETIRED CORP",
            ],
        ]
    )

    upload = SimpleUploadedFile(
        "PolicyListReport.xlsx",
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp = client.post(url, {"file": upload}, **auth)
    assert resp.status_code == 200
    data = resp.json()
    assert data == {
        "ok": True,
        "rows_read": 7,
        "created": 7,
        "updated": 0,
        "in_force_count": 5,
        "in_force_premium": "44342.50",
        "matched_medallions": 2,
        "unmatched_in_force": 2,
    }

    # Verify DB fields & data quirks
    p_exp = LiabilityPolicy.objects.get(policy_number="PCA0312841-4")
    assert p_exp.derived_policy == "PCA0312841"
    assert p_exp.base_policy == "PCA0312841"
    assert p_exp.medallion_no == "1A01"
    assert p_exp.linked_medallion == "1A01"
    assert p_exp.insured_name == "DUAL CORP LLC"
    assert p_exp.effective_date == date(2024, 3, 1)
    assert p_exp.annual_premium == Decimal("9671.00")
    assert p_exp.is_active is False

    # Overlapping renewal winner: -6 active, -5 inactive, legacy non-suffixed row deactivated!
    assert LiabilityPolicy.objects.get(policy_number="PCA0312841-5").is_active is False
    p_win = LiabilityPolicy.objects.get(policy_number="PCA0312841-6")
    assert p_win.is_active is True
    assert p_win.effective_date == date(2026, 3, 1)
    legacy_row.refresh_from_db()
    assert legacy_row.is_active is False

    # NEVER matched by InsuredName (Luxury Car Service stays unmatched & inactive -> protects C-Suite P&L)
    p_lux = LiabilityPolicy.objects.get(policy_number="PCA0777777-1")
    assert p_lux.medallion_no == ""
    assert p_lux.classification == "Luxury Car Service"
    assert p_lux.is_active is False

    # Trailing whitespace stripped on MOHAMMAD M ROHMAN
    p_ind = LiabilityPolicy.objects.get(policy_number="PCA0999001-2")
    assert p_ind.insured_name == "MOHAMMAD M ROHMAN"
    assert p_ind.medallion_no == "2B05"
    assert p_ind.annual_premium == Decimal("11102.00")
    assert p_ind.is_active is True

    # Rating-Suspended blank premium -> None
    p_susp = LiabilityPolicy.objects.get(policy_number="PCA0555555-1")
    assert p_susp.annual_premium is None
    assert p_susp.insured_name == "SUSPENDED DRIVER"
    assert p_susp.is_active is False

    # C-Suite / Finance compute_liability_summary only sees the 2 active fleet policies (10500 + 11102 = 21602)
    liab_summary = compute_liability_summary()
    assert liab_summary["active_count"] == 2
    assert liab_summary["total_annual_premium"] == Decimal("21602.00")

    # Audit trail created
    run = HerefordImportRun.objects.first()
    assert run is not None
    assert run.rows_read == 7
    assert run.created == 7
    assert run.updated == 0
    assert run.in_force_count == 5
    assert run.total_in_force_premium == Decimal("44342.50")
    assert run.matched_medallions_count == 2
    assert run.unmatched_in_force_count == 2
    assert InsuranceSettings.get_solo().last_liability_upload_at is not None
    assert AuditLog.objects.filter(action="HEREFORD_LIABILITY_API_IMPORTED").count() == 1

    # Idempotency: re-posting identical file returns created=0, updated=0
    upload_again = SimpleUploadedFile("PolicyListReport.xlsx", xlsx_bytes)
    resp2 = client.post(url, {"file": upload_again}, **auth)
    assert resp2.status_code == 200
    assert resp2.json()["created"] == 0
    assert resp2.json()["updated"] == 0

    # Changing 1 policy premium returns created=0, updated=1
    mod_bytes = _build_xlsx_bytes(
        [
            [
                "Yellow Medallion",
                "In-Force",
                "05/01/2026",
                "11250.00",
                "PCA0999001-2",
                "Individual- Owner Driver",
                "MOHAMMAD M ROHMAN",
            ],
        ]
    )
    resp3 = client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", mod_bytes)}, **auth)
    assert resp3.status_code == 200
    assert resp3.json()["created"] == 0
    assert resp3.json()["updated"] == 1
    assert LiabilityPolicy.objects.get(policy_number="PCA0999001-2").annual_premium == Decimal("11250.00")


@pytest.mark.django_db
def test_hereford_csv_import_and_constant_query_budget(
    client, settings, sync_writer_conn, django_assert_max_num_queries
):
    settings.HEREFORD_IMPORT_TOKEN = "csv-token-xyz"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer csv-token-xyz"}

    _seed_pos_medallions(
        sync_writer_conn,
        [(900200 + i, f"3C{i:02d}", f"CORP {i}", f"PCA10000{i:02d}", 0, "ACTIVE") for i in range(1, 26)],
    )

    lines = [",".join(LIVE_HEADERS)]
    for i in range(1, 51):
        prem = "" if i % 10 == 0 else str(9000 + i)
        status = "Rating-Suspended" if i % 10 == 0 else "In-Force"
        lines.append(
            f"Yellow Medallion,{status},03/01/2026,{prem},PCA10000{i:02d}-1,Corporation,CORP {i}   "
        )
    csv_bytes = ("\n".join(lines)).encode("utf-8")

    # Constant O(1) query budget regardless of 50 rows:
    # 1 pos_mirror + 1 existing + 1 bulk_create + 1 settings update + 1 HerefordImportRun + 1 AuditLog (+ savepoints)
    with django_assert_max_num_queries(9):
        resp = client.post(
            url,
            {"file": SimpleUploadedFile("PolicyListReport.csv", csv_bytes, content_type="text/csv")},
            **auth,
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["rows_read"] == 50
    assert body["created"] == 50
    assert body["updated"] == 0
    assert body["in_force_count"] == 45
    assert body["matched_medallions"] == 23  # 1..25 minus 10 and 20 (Rating-Suspended)
    assert body["unmatched_in_force"] == 22  # 26..50 minus 30, 40, 50


@pytest.mark.django_db
def test_finance_dashboard_displays_hereford_sync_badge_and_enforces_rbac(
    client, settings, sync_writer_conn
):
    settings.HEREFORD_IMPORT_TOKEN = "badge-token-999"
    _seed_pos_medallions(
        sync_writer_conn,
        [(900301, "4D11", "ALPHA LLC", "PCA2000001", 0, "ACTIVE")],
    )
    xlsx_bytes = _build_xlsx_bytes(
        [
            ["Yellow Medallion", "In-Force", "03/01/2026", "9671", "PCA2000001-1", "Corporation", "ALPHA LLC"],
        ]
    )
    api_resp = client.post(
        reverse("insurance_api:hereford_import"),
        {"file": SimpleUploadedFile("PolicyListReport.xlsx", xlsx_bytes)},
        HTTP_AUTHORIZATION="Bearer badge-token-999",
    )
    assert api_resp.status_code == 200

    # Non-finance user is blocked from /ops/finance/insurance/
    ops_user = _make_staff_user("ops_only_hereford_test", has_finance=False)
    client.force_login(ops_user)
    resp_denied = client.get(reverse("insurance:finance_dashboard"))
    assert resp_denied.status_code == 403

    # Finance user sees Hereford API Sync badge on Summary tab
    fin_user = _make_staff_user("fin_user_hereford_test", has_finance=True)
    client.force_login(fin_user)
    resp_ok = client.get(reverse("insurance:finance_dashboard") + "?tab=summary")
    assert resp_ok.status_code == 200
    html = resp_ok.content.decode("utf-8")
    assert "Hereford API Sync:" in html
    assert "1 in-force (1 matched)" in html


@pytest.mark.django_db
def test_hereford_xlsx_magic_bytes_skip_html_check_vs_html_renamed_to_xlsx(
    client, settings, sync_writer_conn
):
    """Valid PK\\x03\\x04 .xlsx (even with HTML-like bytes in ZIP metadata) returns 200; HTML renamed to .xlsx returns 400."""
    import zipfile

    settings.HEREFORD_IMPORT_TOKEN = "sniff-test-token-456"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer sniff-test-token-456"}

    _seed_pos_medallions(
        sync_writer_conn,
        [(900401, "5E12", "SNIFF TEST LLC", "PCA3000001", 0, "ACTIVE")],
    )

    # Build a minimal valid .xlsx starting with PK\x03\x04 and inject an uncompressed ZIP entry
    # whose filename contains "<head" / "<html" inside the first 2048 bytes to guarantee
    # valid OOXML workbooks never trigger HTML false positives.
    base_xlsx = _build_xlsx_bytes(
        [
            [
                "Yellow Medallion",
                "In-Force",
                "03/01/2026",
                "9671",
                "PCA3000001-1",
                "Corporation",
                "SNIFF TEST LLC",
            ]
        ]
    )
    patched_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base_xlsx), "r") as zin, zipfile.ZipFile(
        patched_buf, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        zout.writestr("custom_<html>_<head>_noop.txt", b"ignored", compress_type=zipfile.ZIP_STORED)
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename))
    valid_xlsx_bytes = patched_buf.getvalue()
    assert valid_xlsx_bytes.startswith(b"PK\x03\x04")
    assert b"<html" in valid_xlsx_bytes[:2048].lower()

    resp_valid = client.post(
        url,
        {
            "file": SimpleUploadedFile(
                "PolicyListReport.xlsx",
                valid_xlsx_bytes,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        **auth,
    )
    assert resp_valid.status_code == 200
    assert resp_valid.json()["ok"] is True
    assert resp_valid.json()["rows_read"] == 1
    assert resp_valid.json()["matched_medallions"] == 1

    # HTML document renamed to .xlsx -> 400 with HTML error
    html_as_xlsx = SimpleUploadedFile(
        "PolicyListReport.xlsx",
        b"  <!DOCTYPE html>\n<html><head><title>Login</title></head><body>Sign in</body></html>",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp_html_xlsx = client.post(url, {"file": html_as_xlsx}, **auth)
    assert resp_html_xlsx.status_code == 400
    assert "HTML" in resp_html_xlsx.json()["error"]

    # HTML document renamed to .csv -> 400 with HTML error
    html_as_csv = SimpleUploadedFile(
        "PolicyListReport.csv",
        b"<html><body>Session expired</body></html>",
        content_type="text/csv",
    )
    resp_html_csv = client.post(url, {"file": html_as_csv}, **auth)
    assert resp_html_csv.status_code == 400
    assert "HTML" in resp_html_csv.json()["error"]
