from datetime import date, datetime
from decimal import Decimal
import io

import openpyxl
import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.csuite.models import CsuiteSettings, RecurringLineItem
from apps.csuite.services import build_medallion_reconciliation_matrix, compute_csuite_snapshot
from apps.insurance.models import (
    HerefordImportRun,
    InsuranceSettings,
    LiabilityPolicy,
)
from apps.insurance.services import (
    build_surcharge_medallion_board,
    compute_liability_summary,
    recompute_hereford_active_policies,
)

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
        "in_force_count": 2,
        "in_force_premium": "21602.00",
        "matched_medallions": 2,
        "unmatched_in_force": 3,
        "unrecognized_statuses": [],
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

    # Audit trail created (deduplicated metrics match Insurance & C-Suite totals)
    run = HerefordImportRun.objects.first()
    assert run is not None
    assert run.rows_read == 7
    assert run.created == 7
    assert run.updated == 0
    assert run.in_force_count == 2
    assert run.total_in_force_premium == Decimal("21602.00")
    assert run.matched_medallions_count == 2
    assert run.unmatched_in_force_count == 3
    assert run.unrecognized_statuses == []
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
    assert body["in_force_count"] == 25  # 1..25 matched (10 & 20 active via Tier 3 Rating-Suspended fallback)
    assert body["matched_medallions"] == 25
    assert body["unmatched_in_force"] == 25  # 26..50 unmatched active-tier base policies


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


@pytest.mark.django_db
def test_hereford_tiered_precedence_and_overlap_deduplication(
    client, settings, sync_writer_conn
):
    """
    Mirrors the 2026-12-30 production audit:
    - Tier 1 variants (Non-Renewed, Pending Cancellation), non-overlapping Tier 2 (Ready for Booking),
      and non-overlapping Tier 3 (LOCKED - RATING IN PROGRESS with null premium) become active.
    - Stale 2024/2025 Ready for Booking / Rating - Suspended / Underwriter approval required rows
      overlapping an active 2026 In Force row on the same derived_policy NEVER override or double-count.
    """
    settings.HEREFORD_IMPORT_TOKEN = "tier-test-token"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer tier-test-token"}

    _seed_pos_medallions(
        sync_writer_conn,
        [
            (900501, "1B17", "CORP 1B17", "PCA5000001", 0, "ACTIVE"),
            (900502, "3M22", "CORP 3M22", "PCA5000002", 0, "ACTIVE"),
            (900503, "4H57", "CORP 4H57", "PCA5000003", 0, "ACTIVE"),
            (900504, "5B71", "CORP 5B71", "PCA5000004", 0, "ACTIVE"),
            (900505, "5C88", "CORP 5C88", "PCA5000005", 0, "ACTIVE"),
            (900506, "5G18", "CORP 5G18", "PCA5000006", 0, "ACTIVE"),
            (900507, "8E54", "CORP 8E54", "PCA5000007", 0, "ACTIVE"),
            (900508, "8H78", "CORP 8H78", "PCA5000008", 0, "ACTIVE"),
        ],
    )

    xlsx_bytes = _build_xlsx_bytes(
        [
            # Tier 1: In Force (Pending Cancellation)
            ["Yellow Medallion", "In Force (Pending Cancellation)", "03/01/2026", "11621", "PCA5000001-6", "Corporation", "CORP 1B17"],
            ["Yellow Medallion", "In Force (Pending Cancellation)", "03/01/2026", "11621", "PCA5000002-6", "Corporation", "CORP 3M22"],
            ["Yellow Medallion", "In Force (Pending Cancellation)", "03/01/2026", "11621", "PCA5000007-6", "Corporation", "CORP 8E54"],
            # Tier 1: In Force (Non-Renewed)
            ["Yellow Medallion", "In Force (Non-Renewed)", "03/01/2026", "11762", "PCA5000004-6", "Corporation", "CORP 5B71"],
            ["Yellow Medallion", "In Force (Non-Renewed)", "03/01/2026", "11763", "PCA5000005-6", "Corporation", "CORP 5C88"],
            # Tier 2: Non-overlapping Ready for Booking (4H57) -> becomes active!
            ["Yellow Medallion", "Ready for Booking", "03/01/2026", "10646", "PCA5000003-6", "Corporation", "CORP 4H57"],
            # Tier 3: Non-overlapping LOCKED - RATING IN PROGRESS with blank premium (5G18) -> becomes active!
            ["Yellow Medallion", "LOCKED - RATING IN PROGRESS", "03/01/2026", "", "PCA5000006-6", "Corporation", "CORP 5G18"],
            # 8H78: Active 2026 In Force PLUS stale overlapping 2025 Ready for Booking, Rating - Suspended, and UW approval!
            ["Yellow Medallion", "In Force", "03/01/2026", "9671", "PCA5000008-6", "Corporation", "CORP 8H78"],
            ["Yellow Medallion", "Ready for Booking", "03/01/2025", "10500", "PCA5000008-5", "Corporation", "CORP 8H78"],
            ["Yellow Medallion", "Rating - Suspended", "03/01/2024", "", "PCA5000008-4", "Corporation", "CORP 8H78"],
            ["Yellow Medallion", "Underwriter approval required", "03/01/2027", "12000", "PCA5000008-7", "Corporation", "CORP 8H78"],
        ]
    )

    resp = client.post(
        url,
        {"file": SimpleUploadedFile("PolicyListReport.xlsx", xlsx_bytes)},
        **auth,
    )
    assert resp.status_code == 200
    body = resp.json()
    expected_total = Decimal("11621") * 3 + Decimal("11762") + Decimal("11763") + Decimal("10646") + Decimal("9671")
    assert body["in_force_count"] == 8
    assert body["matched_medallions"] == 8
    assert body["in_force_premium"] == f"{expected_total:.2f}"
    assert body["unmatched_in_force"] == 0

    # Strictly 1 active policy per derived_policy / medallion
    active_pnos = set(LiabilityPolicy.objects.filter(is_active=True).values_list("policy_number", flat=True))
    assert active_pnos == {
        "PCA5000001-6",
        "PCA5000002-6",
        "PCA5000003-6",
        "PCA5000004-6",
        "PCA5000005-6",
        "PCA5000006-6",
        "PCA5000007-6",
        "PCA5000008-6",
    }
    # Even a newer-dated Tier 2 (2027 UW approval required) loses to Tier 1 (2026 In Force)!
    assert LiabilityPolicy.objects.get(policy_number="PCA5000008-7").is_active is False
    assert LiabilityPolicy.objects.get(policy_number="PCA5000008-5").is_active is False
    assert LiabilityPolicy.objects.get(policy_number="PCA5000008-4").is_active is False

    # Insurance summary & HerefordImportRun match identically
    summary = compute_liability_summary()
    run = HerefordImportRun.objects.first()
    assert summary["active_count"] == 8
    assert summary["priced_active_count"] == 7
    assert summary["pending_premium_count"] == 1
    assert summary["total_annual_premium"] == expected_total
    assert run.in_force_count == summary["active_count"]
    assert run.total_in_force_premium == summary["total_annual_premium"]


@pytest.mark.django_db
def test_hereford_preserve_last_known_premium_on_rating_lock_and_idempotency(
    client, settings, sync_writer_conn
):
    settings.HEREFORD_IMPORT_TOKEN = "preserve-prem-token"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer preserve-prem-token"}

    _seed_pos_medallions(
        sync_writer_conn,
        [(900520, "5G18", "LOCKED CORP", "PCA6000001", 0, "ACTIVE")],
    )

    # Initial import with In Force & $11,102.00
    initial_xlsx = _build_xlsx_bytes(
        [["Yellow Medallion", "In Force", "03/01/2026", "11102.00", "PCA6000001-6", "Corporation", "LOCKED CORP"]]
    )
    assert client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", initial_xlsx)}, **auth).status_code == 200
    pol = LiabilityPolicy.objects.get(policy_number="PCA6000001-6")
    assert pol.annual_premium == Decimal("11102.00")
    assert pol.is_active is True

    # Next day Hereford temporarily locks rating and sends blank AnnualPremium
    locked_xlsx = _build_xlsx_bytes(
        [["Yellow Medallion", "LOCKED - RATING IN PROGRESS", "03/01/2026", "", "PCA6000001-6", "Corporation", "LOCKED CORP"]]
    )
    resp2 = client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", locked_xlsx)}, **auth)
    assert resp2.status_code == 200
    assert resp2.json()["updated"] == 1
    assert resp2.json()["in_force_premium"] == "11102.00"

    pol.refresh_from_db()
    assert pol.status == "LOCKED - RATING IN PROGRESS"
    assert pol.is_active is True
    assert pol.annual_premium == Decimal("11102.00")
    assert "Preserved last known premium" in pol.notes

    audit = AuditLog.objects.filter(action="HEREFORD_LIABILITY_API_IMPORTED").order_by("-id").first()
    assert len(audit.diff_json["preserved_premium_policies"]) == 1
    assert audit.diff_json["preserved_premium_policies"][0]["policy_number"] == "PCA6000001-6"

    # Re-uploading identical locked file is idempotent (updated == 0)
    resp3 = client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", locked_xlsx)}, **auth)
    assert resp3.status_code == 200
    assert resp3.json()["created"] == 0
    assert resp3.json()["updated"] == 0


@pytest.mark.django_db
def test_hereford_per_medallion_single_active_and_legacy_blank_status_switch(
    client, settings, sync_writer_conn
):
    """
    Guardrails #2 & #3:
    - Blank-status non-Hereford active policy (C203452 on 7K01) stays untouched.
    - Medallion 4H57 switching from an active legacy status="" row under a DIFFERENT derived_policy
      to a winning Tier 2 Hereford policy cleanly deactivates the legacy row (at most 1 active per medallion).
    - Two Hereford policies under DIFFERENT derived_policy values linked to the same medallion
      keep strictly the single highest-ranked winner active and log the collision.
    """
    settings.HEREFORD_IMPORT_TOKEN = "med-guard-token"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer med-guard-token"}

    _seed_pos_medallions(
        sync_writer_conn,
        [
            (900531, "4H57", "SWITCH CORP", "PCA7000001", 0, "ACTIVE"),
            (900532, "7K01", "NON HEREFORD CORP", "C203452", 0, "ACTIVE"),
            (900533, "9X11", "COLLISION CORP", "PCA7000009-2", 0, "ACTIVE"),
        ],
    )

    # Legitimate non-Hereford blank-status active policy -> MUST remain untouched
    non_hereford = LiabilityPolicy.objects.create(
        derived_policy="C203452",
        policy_number="C203452",
        medallion_no="7K01",
        insured_name="NON HEREFORD CORP",
        status="",
        annual_premium=Decimal("10200.00"),
        is_active=True,
    )
    # Legacy blank-status active policy on 4H57 under a DIFFERENT derived_policy
    legacy_diff_derived = LiabilityPolicy.objects.create(
        derived_policy="LEGACY9999",
        policy_number="LEGACY9999",
        medallion_no="4H57",
        insured_name="SWITCH CORP",
        status="",
        annual_premium=Decimal("9800.00"),
        is_active=True,
    )

    xlsx_bytes = _build_xlsx_bytes(
        [
            ["Yellow Medallion", "Ready for Booking", "03/01/2026", "10646", "PCA7000001-1", "Corporation", "SWITCH CORP"],
            ["Yellow Medallion", "In Force", "03/01/2026", "11102", "PCA7000009-2", "Corporation", "COLLISION CORP"],
            # Lower-tier same-base policy on 9X11 -> beaten by Tier 1
            ["Yellow Medallion", "Ready for Booking", "03/01/2027", "11500", "PCA7000009-3", "Corporation", "COLLISION CORP"],
        ]
    )
    resp = client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", xlsx_bytes)}, **auth)
    assert resp.status_code == 200

    non_hereford.refresh_from_db()
    legacy_diff_derived.refresh_from_db()
    new_hereford = LiabilityPolicy.objects.get(policy_number="PCA7000001-1")

    assert non_hereford.is_active is True
    assert legacy_diff_derived.is_active is False
    assert new_hereford.is_active is True
    assert new_hereford.medallion_no == "4H57"
    assert LiabilityPolicy.objects.filter(is_active=True, medallion_no="4H57").count() == 1

    # Also verify cross-derived_policy medallion collision directly via recompute_hereford_active_policies
    # Suppose 9X11 also has a second Hereford row with different derived_policy mapped via another active row
    # (or test select_hereford_winning_policies directly for two distinct derived_policy on same medallion)
    from apps.insurance.services import select_hereford_winning_policies

    cfg = InsuranceSettings.get_solo()
    sel = select_hereford_winning_policies(
        [
            {
                "policy_number": "PCA8000001-1",
                "base_policy": "PCA8000001",
                "linked_medallion": "9X11",
                "status": "Ready for Booking",
                "effective_date": date(2026, 3, 1),
                "annual_premium": Decimal("10000.00"),
            },
            {
                "policy_number": "PCA8000002-1",
                "base_policy": "PCA8000002",
                "linked_medallion": "9X11",
                "status": "In Force (Non-Renewed)",
                "effective_date": date(2026, 1, 1),
                "annual_premium": Decimal("11000.00"),
            },
        ],
        rank_map=cfg.get_hereford_tier_rank_map(),
    )
    assert list(sel["winning_policies"].keys()) == ["PCA8000002-1"]
    assert len(sel["medallion_collisions"]) == 1
    assert sel["medallion_collisions"][0]["medallion_no"] == "9X11"
    assert sel["medallion_collisions"][0]["winner_policy"] == "PCA8000002-1"
    assert sel["medallion_collisions"][0]["displaced_policy"] == "PCA8000001-1"


@pytest.mark.django_db
def test_null_premium_safety_in_insurance_csuite_pnl_and_badges(
    client, sync_writer_conn
):
    """
    Guardrail #1:
    - annual_premium=None never raises TypeError in Insurance services, Ops Surcharges, CSV export, or C-Suite P&L.
    - Unpriced active policy is excluded from BOTH numerator and denominator of avg_annual_premium &
      monthly_net_per_car (using priced_active_count), while active_count stays inclusive and
      pending_premium_count is exposed.
    - Status badges and 'Pending Premium / Rating' render on Insurance Finance and C-Suite Fleet Medallions.
    """
    _seed_pos_medallions(
        sync_writer_conn,
        [
            (900541, "1A10", "PRICED ONE LLC", "PCA9000001", 0, "ACTIVE"),
            (900542, "1A20", "PRICED TWO LLC", "PCA9000002", 0, "ACTIVE"),
            (900543, "5G18", "LOCKED RATING LLC", "PCA9000003", 0, "ACTIVE"),
        ],
    )
    LiabilityPolicy.objects.create(
        derived_policy="PCA9000001",
        policy_number="PCA9000001-1",
        medallion_no="1A10",
        insured_name="PRICED ONE LLC",
        status="In Force (Non-Renewed)",
        lease_type="DOV",
        annual_premium=Decimal("10000.00"),
        is_active=True,
    )
    LiabilityPolicy.objects.create(
        derived_policy="PCA9000002",
        policy_number="PCA9000002-1",
        medallion_no="1A20",
        insured_name="PRICED TWO LLC",
        status="In Force (Pending Cancellation)",
        lease_type="DOV",
        annual_premium=Decimal("12000.00"),
        is_active=True,
    )
    LiabilityPolicy.objects.create(
        derived_policy="PCA9000003",
        policy_number="PCA9000003-1",
        medallion_no="5G18",
        insured_name="LOCKED RATING LLC",
        status="LOCKED - RATING IN PROGRESS",
        lease_type="WKLY",
        annual_premium=None,
        is_active=True,
    )

    liab = compute_liability_summary()
    assert liab["active_count"] == 3
    assert liab["priced_active_count"] == 2
    assert liab["pending_premium_count"] == 1
    assert liab["total_annual_premium"] == Decimal("22000.00")
    # Average strictly over 2 priced policies: (10000 + 12000) / 2 = 11000.00
    assert liab["avg_annual_premium"] == Decimal("11000.00")
    # Net factor 0.91: (11000 * 0.91) / 12 = 834.1667
    assert liab["monthly_net_per_car"] == Decimal("834.1667")

    locked_row = next(r for r in liab["rows"] if r["medallion_no"] == "5G18")
    assert locked_row["is_premium_pending"] is True
    assert locked_row["annual_premium"] == Decimal("0.00")
    assert locked_row["carrier_surcharge_annual"] == Decimal("0.00")
    assert locked_row["is_surcharged"] is False
    assert locked_row["status_badge"]["label"] == "Rating In Progress"

    # Ops Surcharges board also handles null premium without TypeError
    ops_board = build_surcharge_medallion_board()
    ops_locked = next(r for r in ops_board["rows"] if r["medallion_no"] == "5G18")
    assert ops_locked["is_premium_pending"] is True
    assert ops_locked["annual_premium"] is None
    assert ops_locked["carrier_surcharge_annual"] == Decimal("0.00")

    # C-Suite Run-Rate P&L linked to live Liability Insurance succeeds cleanly using priced_active_count avg
    csuite_cfg = CsuiteSettings.get_solo()
    csuite_cfg.link_live_liability_insurance = True
    csuite_cfg.save(update_fields=["link_live_liability_insurance"])
    RecurringLineItem.objects.create(
        category="Expense",
        account="Insurance: Liability",
        calc_mode=RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE,
        is_active=True,
    )
    snap = compute_csuite_snapshot()
    assert snap["budget"]["live_liability_monthly_net"] == Decimal("834.1667")

    # C-Suite Fleet Medallions matrix surfaces status badge & pending rating pill
    matrix = build_medallion_reconciliation_matrix()
    m_5g18 = next(r for r in matrix["rows"] if r["medallion_no"] == "5G18")
    assert m_5g18["missing_liability_policy"] is False
    assert m_5g18["liability_premium_pending"] is True
    assert m_5g18["liability_status_badge"]["label"] == "Rating In Progress"

    # UI & CSV render cleanly
    fin_user = _make_staff_user("fin_badge_test", has_finance=True, is_superuser=True)
    client.force_login(fin_user)

    resp_liab = client.get(reverse("insurance:finance_dashboard") + "?tab=liability")
    assert resp_liab.status_code == 200
    liab_html = resp_liab.content.decode("utf-8")
    assert "Pending Premium / Rating" in liab_html
    assert "Non-Renewed" in liab_html
    assert "Pending Cancellation" in liab_html
    assert "Rating In Progress" in liab_html

    resp_csv = client.get(reverse("insurance:export_liability"))
    assert resp_csv.status_code == 200
    csv_txt = resp_csv.content.decode("utf-8")
    assert "Policy Status" in csv_txt
    assert "Pending" in csv_txt

    resp_csuite = client.get(reverse("csuite:dashboard") + "?tab=medallions")
    assert resp_csuite.status_code == 200
    csuite_html = resp_csuite.content.decode("utf-8")
    assert "Rating In Progress" in csuite_html
    assert "Pending Premium / Rating" in csuite_html


@pytest.mark.django_db
def test_unrecognized_status_tracking_and_finance_warning_banner(
    client, settings, sync_writer_conn
):
    settings.HEREFORD_IMPORT_TOKEN = "unrec-token"
    url = reverse("insurance_api:hereford_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer unrec-token"}

    _seed_pos_medallions(
        sync_writer_conn,
        [(900551, "6D64", "UNREC CORP", "PCA9500001", 0, "ACTIVE")],
    )
    xlsx_bytes = _build_xlsx_bytes(
        [
            ["Yellow Medallion", "Expired", "03/01/2024", "9000", "PCA9500001-4", "Corporation", "UNREC CORP"],
            ["Yellow Medallion", "Cancelled", "03/01/2025", "9200", "PCA9500001-5", "Corporation", "UNREC CORP"],
            ["Yellow Medallion", "Underwriting Hold - Special", "03/01/2026", "10500", "PCA9500001-6", "Corporation", "UNREC CORP"],
        ]
    )
    resp = client.post(url, {"file": SimpleUploadedFile("PolicyListReport.xlsx", xlsx_bytes)}, **auth)
    assert resp.status_code == 200
    assert resp.json()["unrecognized_statuses"] == ["Underwriting Hold - Special"]

    run = HerefordImportRun.objects.first()
    assert run.unrecognized_statuses == ["Underwriting Hold - Special"]
    audit = AuditLog.objects.filter(action="HEREFORD_LIABILITY_API_IMPORTED").order_by("-id").first()
    assert audit.diff_json["unrecognized_statuses"] == ["Underwriting Hold - Special"]

    fin_user = _make_staff_user("fin_unrec_test", has_finance=True, is_superuser=True)
    client.force_login(fin_user)
    resp_dash = client.get(reverse("insurance:finance_dashboard") + "?tab=summary")
    assert resp_dash.status_code == 200
    html = resp_dash.content.decode("utf-8")
    assert "Unrecognized Hereford Status" in html
    assert "Underwriting Hold - Special" in html


@pytest.mark.django_db
def test_recompute_hereford_active_policies_service_command_and_settings_ui(
    client, sync_writer_conn, django_assert_max_num_queries
):
    """
    Tests:
    - recompute_hereford_active_policies() runs in <= 4 core queries (+1 AuditLog), activates Tier 1/2/3,
      deactivates superseded legacy status="" row on different derived_policy, preserves unrelated blank-status rows,
      and keeps unmatched policies inactive.
    - Management command `recompute_hereford_active_policies` works with --dry-run and live mode.
    - Editing Hereford tier lists in UI immediately re-evaluates existing rows, writes before/after AuditLog diff,
      1-click Reset to Default restores defaults, and /ops/settings/insurance/ surfaces WC + Hereford fields under Finance Gate RBAC.
    """
    _seed_pos_medallions(
        sync_writer_conn,
        [
            (900561, "5B71", "CORP 5B71", "PCA9600001", 0, "ACTIVE"),
            (900562, "5G18", "CORP 5G18", "PCA9600002", 0, "ACTIVE"),
            (900563, "7K02", "NON HEREFORD 2", "MED000429", 0, "ACTIVE"),
        ],
    )

    p_nonrenew = LiabilityPolicy.objects.create(
        derived_policy="PCA9600001",
        policy_number="PCA9600001-6",
        medallion_no="5B71",
        status="In Force (Non-Renewed)",
        effective_date=date(2026, 3, 1),
        annual_premium=Decimal("11762.00"),
        is_active=False,
    )
    p_locked = LiabilityPolicy.objects.create(
        derived_policy="PCA9600002",
        policy_number="PCA9600002-6",
        medallion_no="5G18",
        status="LOCKED - RATING IN PROGRESS",
        effective_date=date(2026, 3, 1),
        annual_premium=None,
        is_active=False,
    )
    p_unmatched = LiabilityPolicy.objects.create(
        derived_policy="PCA9699999",
        policy_number="PCA9699999-1",
        medallion_no="",
        status="In Force",
        effective_date=date(2026, 3, 1),
        annual_premium=Decimal("9000.00"),
        is_active=True,  # stale active unmatched -> must be deactivated!
    )
    p_legacy_superseded = LiabilityPolicy.objects.create(
        derived_policy="OLDLEGACY1",
        policy_number="OLDLEGACY1",
        medallion_no="5B71",
        status="",
        annual_premium=Decimal("9500.00"),
        is_active=True,  # different derived_policy on 5B71 -> must be deactivated!
    )
    p_non_hereford = LiabilityPolicy.objects.create(
        derived_policy="MED000429",
        policy_number="MED000429",
        medallion_no="7K02",
        status="",
        annual_premium=Decimal("10400.00"),
        is_active=True,  # unrelated non-Hereford -> MUST stay active!
    )

    # Dry-run management command leaves DB untouched
    call_command("recompute_hereford_active_policies", "--dry-run")
    p_nonrenew.refresh_from_db()
    assert p_nonrenew.is_active is False

    # Live recompute runs in <= 4 bulk queries (with cfg pre-loaded, 1 PosMed + 1 LiabilityPolicy + 1 bulk_update + 1 AuditLog)
    cfg = InsuranceSettings.get_solo()
    with django_assert_max_num_queries(6):
        res = recompute_hereford_active_policies(cfg=cfg)

    assert res["activated"] == 2
    assert res["deactivated"] == 1
    assert res["legacy_deactivated"] == 1
    assert res["preserved_blank_status"] == 1

    for obj in (p_nonrenew, p_locked, p_unmatched, p_legacy_superseded, p_non_hereford):
        obj.refresh_from_db()
    assert p_nonrenew.is_active is True
    assert p_locked.is_active is True
    assert p_unmatched.is_active is False
    assert p_legacy_superseded.is_active is False
    assert p_non_hereford.is_active is True

    # RBAC check: Finance READ_ONLY user blocked (403) from saving/resetting settings
    ro_fin = _make_staff_user("ro_fin_hereford_settings", has_finance=True)
    StaffModuleAccess.objects.update_or_create(
        user=ro_fin,
        module_key="insurance_finance",
        defaults={"access_level": ACCESS_READ_ONLY},
    )
    client.force_login(ro_fin)
    assert client.post(reverse("insurance:save_settings"), {"action": "reset_hereford_defaults"}).status_code == 403

    # Superuser / Finance EDIT user sees unified WC + Hereford fields on /ops/settings/insurance/
    admin_fin = _make_staff_user("admin_fin_hereford_settings", has_finance=True, is_superuser=True)
    client.force_login(admin_fin)
    admin_settings_html = client.get(reverse("insurance_admin_settings")).content.decode("utf-8")
    assert 'name="wc_excluded_managing_cos"' in admin_settings_html
    assert 'name="wc_annual_payment_splits"' in admin_settings_html
    assert 'name="wc_batch_target_override"' in admin_settings_html
    assert 'name="hereford_tier1_statuses"' in admin_settings_html
    assert 'name="hereford_tier2_statuses"' in admin_settings_html
    assert 'name="hereford_tier3_statuses"' in admin_settings_html

    # Clearing Tier 3 via UI immediately deactivates p_locked and records before/after AuditLog diff
    resp_clear_t3 = client.post(
        reverse("insurance:save_settings"),
        {
            "base_rate_mod": str(cfg.base_rate_mod),
            "base_rate_dov": str(cfg.base_rate_dov),
            "base_rate_manager": str(cfg.base_rate_manager),
            "base_rate_wkly": str(cfg.base_rate_wkly),
            "base_rate_default": str(cfg.base_rate_default),
            "broker_commission_pct": str(cfg.broker_commission_pct),
            "hereford_tier1_statuses": "In Force\nIn Force (Non-Renewed)\nIn Force (Pending Cancellation)",
            "hereford_tier2_statuses": "Ready for Booking\nUnderwriter approval required",
            "hereford_tier3_statuses": "",
        },
    )
    assert resp_clear_t3.status_code == 302
    p_locked.refresh_from_db()
    assert p_locked.is_active is False
    cfg.refresh_from_db()
    assert cfg.get_hereford_tier_statuses(3) == []

    settings_audit = AuditLog.objects.filter(action="INSURANCE_SETTINGS_UPDATED").order_by("-id").first()
    assert "hereford_tier3_statuses" in settings_audit.diff_json["changes"]
    assert settings_audit.diff_json["changes"]["hereford_tier3_statuses"]["after"] == []

    # 1-click Reset to Default restores Tier 3 and immediately reactivates p_locked
    resp_reset = client.post(
        reverse("insurance_admin_settings"),
        {"section": "finance", "action": "reset_hereford_defaults"},
    )
    assert resp_reset.status_code == 302
    p_locked.refresh_from_db()
    assert p_locked.is_active is True
    cfg.refresh_from_db()
    assert "LOCKED - RATING IN PROGRESS" in cfg.get_hereford_tier_statuses(3)
    assert AuditLog.objects.filter(action="INSURANCE_HEREFORD_STATUSES_RESET").exists()
