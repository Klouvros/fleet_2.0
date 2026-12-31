from datetime import date, datetime
from decimal import Decimal
import importlib
import io

import openpyxl
import pytest
from django.apps import apps as django_apps
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.csuite.services import build_medallion_reconciliation_matrix
from apps.insurance.importers import import_atic_policy_data_report
from apps.insurance.models import (
    AticImportRun,
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    get_hereford_status_badge,
    get_liability_status_badge,
)
from apps.insurance.services import (
    compute_liability_summary,
    recompute_atic_active_policies,
    recompute_hereford_active_policies,
)

POLICY_INSURED_HEADERS = [
    "PolicyNumber",
    "RenewalNumber",
    "CorporationName",
    "FirstName",
    "MiddleName",
    "LastName",
    "PolicyEffectiveDate",
    "PolicyExpirationDate",
    "PolicyStatus",
    "Classification",
    "PolicyLineItem",
    "UnderNoticeDate",
]

BILLING_SUMMARY_HEADERS = [
    "PolicyNumber",
    "RenewNumber",
    "GrossPremium",
    "TotalFee",
    "GrossBilledAmount",
    "TotalDueAmount",
]

TEST_TAXI_ID_BASE = 910000


def _build_atic_xlsx_bytes(
    policy_rows: list[list],
    billing_rows: list[list],
    *,
    include_extra_sheets: bool = True,
    pi_headers: list[str] | None = None,
    bs_headers: list[str] | None = None,
) -> bytes:
    wb = openpyxl.Workbook()
    ws_pi = wb.active
    ws_pi.title = "PolicyInsured"
    ws_pi.append(POLICY_INSURED_HEADERS if pi_headers is None else pi_headers)
    for row in policy_rows:
        ws_pi.append(row)

    if include_extra_sheets:
        ws_drv = wb.create_sheet("DriverInfo")
        ws_drv.append(["PolicyNumber", "RenewalNumber", "DriverName"])
        ws_veh = wb.create_sheet("VehicleCoverage")
        ws_veh.append(["PolicyNumber", "RenewalNumber", "VIN"])

    ws_bs = wb.create_sheet("BillingSummary")
    ws_bs.append(BILLING_SUMMARY_HEADERS if bs_headers is None else bs_headers)
    for row in billing_rows:
        ws_bs.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


@pytest.fixture(autouse=True)
def cleanup_synthetic_atic_pos_medallions(sync_writer_conn):
    """Remove only synthetic ATIC test pos_medallions rows via RowExclusiveLock DELETE."""
    yield
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id >= %s;", (TEST_TAXI_ID_BASE,))
    sync_writer_conn.commit()


def _seed_pos_medallions(
    sync_writer_conn,
    entries: list[tuple[int, str, str, str, str, int, str]],
):
    """
    Insert synthetic pos_medallions rows with explicit ins_company:
      (taxi_id, medallion_no, owner_name, ins_policy, ins_company, status_id, status_txt)
    """
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id >= %s;", (TEST_TAXI_ID_BASE,))
        for taxi_id, med_no, owner_name, ins_policy, ins_company, status_id, status_txt in entries:
            assert taxi_id >= TEST_TAXI_ID_BASE
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_medallions (
                    taxi_id, medallion_no, status_id, status, owner_id, owner_name,
                    ins_policy, ins_company
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (taxi_id, med_no, status_id, status_txt, taxi_id, owner_name, ins_policy, ins_company),
            )
    sync_writer_conn.commit()


def _make_staff_user(
    username: str,
    *,
    has_finance: bool = False,
    is_superuser: bool = False,
    access_level: str = ACCESS_EDIT,
) -> User:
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
            defaults={"access_level": access_level},
        )
    return user


# ============================================================================
# 1. Bearer-Token Auth, Fallback, Validation & HTML Spoof Guards
# ============================================================================


@pytest.mark.django_db
def test_atic_api_auth_fallback_and_validation_guards(client, settings, sync_writer_conn):
    url = reverse("insurance_api:atic_import")
    assert url == "/api/insurance/atic/import/"

    # GET rejected with 405
    assert client.get(url).status_code == 405

    # Both tokens unset -> 503
    settings.ATIC_IMPORT_TOKEN = ""
    settings.HEREFORD_IMPORT_TOKEN = ""
    resp = client.post(url)
    assert resp.status_code == 503
    assert resp.json()["ok"] is False

    # Fallback to HEREFORD_IMPORT_TOKEN when ATIC_IMPORT_TOKEN is blank
    settings.HEREFORD_IMPORT_TOKEN = "shared-fallback-token"
    assert client.post(url).status_code == 401
    assert client.post(url, HTTP_AUTHORIZATION="Basic abc").status_code == 401
    assert client.post(url, HTTP_AUTHORIZATION="Bearer wrong-token").status_code == 401

    _seed_pos_medallions(
        sync_writer_conn,
        [(910001, "6L36", "SIX L CORP", "MED004533", "AMERICAN TRANSIT", 0, "ACTIVE")],
    )
    valid_xlsx = _build_atic_xlsx_bytes(
        [["MED004533", 1, "", "John", "", "Doe", "03/01/2026", "03/01/2027", "INFORCE", "TM", "AUTO", None]],
        [["MED004533", 1, 9500.00, 125.00, 2000.00, 0.00]],
    )
    resp_fb = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", valid_xlsx)},
        HTTP_AUTHORIZATION="Bearer shared-fallback-token",
    )
    assert resp_fb.status_code == 200
    assert resp_fb.json()["ok"] is True

    # Explicit ATIC_IMPORT_TOKEN overrides HEREFORD_IMPORT_TOKEN
    settings.ATIC_IMPORT_TOKEN = "dedicated-atic-token"
    assert (
        client.post(
            url,
            {"file": SimpleUploadedFile("Policy_Data.xlsx", valid_xlsx)},
            HTTP_AUTHORIZATION="Bearer shared-fallback-token",
        ).status_code
        == 401
    )

    auth = {"HTTP_AUTHORIZATION": "Bearer dedicated-atic-token"}
    # Missing file
    assert client.post(url, {}, **auth).status_code == 400
    # Non-xlsx rejected
    assert (
        client.post(
            url,
            {"file": SimpleUploadedFile("Policy_Data.csv", b"a,b\n1,2")},
            **auth,
        ).status_code
        == 400
    )
    # HTML spoof rejected
    html_spoof = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", b"<!DOCTYPE html><html><body>Login</body></html>")},
        **auth,
    )
    assert html_spoof.status_code == 400
    assert "HTML" in html_spoof.json()["error"]
    # > 10 MB rejected
    too_big = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", b"PK\x03\x04" + b"0" * (10 * 1024 * 1024))},
        **auth,
    )
    assert too_big.status_code == 400
    assert "10 MB" in too_big.json()["error"]


# ============================================================================
# 2. Forensic Rules: GrossPremium + TotalFee, Name Assembly, Date Formats,
#    Mistyped ins_company, Unmatched BC/TM, Missing-Row Protection & Idempotency
# ============================================================================


@pytest.mark.django_db
def test_atic_forensic_rules_matching_missing_row_and_idempotency(
    client, settings, sync_writer_conn
):
    settings.ATIC_IMPORT_TOKEN = "forensic-token"
    url = reverse("insurance_api:atic_import")
    auth = {"HTTP_AUTHORIZATION": "Bearer forensic-token"}

    _seed_pos_medallions(
        sync_writer_conn,
        [
            # Mistyped as HEREFORD in Bekman's! Must still match strictly via ins_policy
            (910101, "6L36", "SIX L OWNER", "MED004533", "HEREFORD INSURANCE COMPANY", 0, "ACTIVE"),
            (910102, "8B71", "EIGHT B OWNER", "MED004651", "HEREFORD INSURANCE COMPANY", 0, "ACTIVE"),
            # Active in Bekman's under another broker code -> ABSENT from QMB001 Policy_Data.xlsx
            (910103, "2M34", "TWO M OWNER", "C105420", "AMERICAN TRANSIT", 0, "ACTIVE"),
            # Active medallion with blank ins_policy in POS -> fallback to MedallionInsuranceLink
            (910104, "4K22", "FOUR K OWNER", "", "AMERICAN TRANSIT", 0, "ACTIVE"),
            # Same owner name as an unmatched policy -> MUST NOT match by insured_name!
            (910105, "9X99", "JANE M SMITH", "", "AMERICAN TRANSIT", 0, "ACTIVE"),
        ],
    )
    MedallionInsuranceLink.objects.create(
        medallion_no="4K22",
        liability_policy_no="FPT008811",
        lease_type="DOV",
    )

    # Pre-existing active absent-broker ATIC policy C105420 (2M34) -> MUST stay active!
    absent_c105420 = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.ATIC,
        derived_policy="C105420",
        policy_number="C105420",
        medallion_no="2M34",
        insured_name="TWO M OWNER",
        status="",
        annual_premium=Decimal("10450.00"),
        is_active=True,
    )
    # Legacy duplicate blank-status row on 6L36 -> MUST be deactivated when MED004533 wins 6L36
    legacy_6l36 = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.OTHER,
        derived_policy="OLD6L36",
        policy_number="OLD6L36",
        medallion_no="6L36",
        insured_name="LEGACY SIX L",
        status="",
        annual_premium=Decimal("9100.00"),
        is_active=True,
    )

    xlsx_bytes = _build_atic_xlsx_bytes(
        policy_rows=[
            # 1. MED004533 (6L36): blank CorporationName -> First + Middle + Last; MM/DD/YYYY strings;
            #    GrossPremium(10250.50) + TotalFee(175.25) = 10425.75 (NOT GrossBilledAmount 3100.00!)
            [
                " med004533 ",
                2,
                "",
                "  MARCUS ",
                " A. ",
                " ALVAREZ  ",
                "03/01/2026",
                "03/01/2027",
                "INFORCE",
                "TM",
                "Yellow Medallion",
                None,
            ],
            # 2. MED004651 (8B71): UNDER NOTICE, native date/datetime cells, non-blank CorporationName
            [
                "MED004651",
                "1.0",
                "  EIGHT B   CAB CORP ",
                "Ignored",
                "",
                "Name",
                date(2026, 4, 15),
                datetime(2027, 4, 15, 0, 0),
                "UNDER NOTICE",
                "TM",
                "Yellow Medallion",
                "06/10/2026",
            ],
            # 3. FPT008811 (4K22 via MedallionInsuranceLink fallback): YYYY-MM-DD strings
            [
                "FPT008811",
                0,
                None,
                "Elena",
                "",
                "Kosta",
                "2026-05-01",
                "2027-05-01",
                "INFORCE",
                "TM",
                "Medallion",
                None,
            ],
            # 4. Unmatched Black Car (BC) policy whose name matches 9X99 -> MUST remain is_active=False!
            [
                "BC991122",
                1,
                "",
                "JANE",
                "M",
                "SMITH",
                "03/01/2026",
                "03/01/2027",
                "INFORCE",
                "BC",
                "Black Car",
                None,
            ],
            # 5. Unmatched non-QML TM policy -> MUST remain is_active=False!
            [
                "B554433",
                1,
                "OUTSIDE FLEET LLC",
                "",
                "",
                "",
                "03/01/2026",
                "03/01/2027",
                "INFORCE",
                "TM",
                "Yellow Medallion",
                None,
            ],
            # 6. TERMINATED ATIC policy -> MUST be is_active=False!
            [
                "C880011",
                3,
                "TERMINATED CAB LLC",
                "",
                "",
                "",
                "03/01/2025",
                "03/01/2026",
                "TERMINATED",
                "TM",
                "Yellow Medallion",
                None,
            ],
        ],
        billing_rows=[
            ["MED004533", "2", Decimal("10250.50"), Decimal("175.25"), Decimal("3100.00"), Decimal("450.00")],
            ["MED004651", 1, "11,100.00", "200.00", "2500.00", "850.00"],
            ["FPT008811", 0, 9800, 100, 1000, 0],
            ["BC991122", 1, 8000, 150, 2000, 0],
            ["B554433", 1, 9000, 100, 1500, 0],
            ["C880011", 3, 9500, 100, 9600, 0],
        ],
    )

    # Dry-run leaves DB untouched
    dry = import_atic_policy_data_report(xlsx_bytes, source_filename="Policy_Data.xlsx", dry_run=True)
    assert dry["dry_run"] is True
    assert dry["created"] == 6
    assert dry["in_force_count"] == 3
    assert not LiabilityPolicy.objects.filter(policy_number="MED004533").exists()
    assert AticImportRun.objects.count() == 0

    # Live API import
    resp1 = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", xlsx_bytes)},
        **auth,
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["ok"] is True
    assert body1["rows_read"] == 6
    assert body1["created"] == 6
    assert body1["updated"] == 0
    assert body1["in_force_count"] == 3
    assert body1["matched_medallions"] == 3
    assert body1["unmatched_in_force"] == 2  # BC991122 + B554433
    assert body1["unrecognized_statuses"] == []
    # Exact sum: 10425.75 + 11300.00 + 9900.00 = 31625.75 (NOT GrossBilledAmount!)
    assert body1["in_force_premium"] == "31625.75"

    p_med1 = LiabilityPolicy.objects.get(policy_number="MED004533")
    assert p_med1.carrier == LiabilityPolicy.Carrier.ATIC
    assert p_med1.medallion_no == "6L36"
    assert p_med1.is_active is True
    assert p_med1.annual_premium == Decimal("10425.75")
    assert p_med1.insured_name == "MARCUS A. ALVAREZ"
    assert p_med1.effective_date == date(2026, 3, 1)
    assert p_med1.expiration_date == date(2027, 3, 1)
    assert "Class: TM" in p_med1.notes
    assert "Due: $450.00" in p_med1.notes

    p_med2 = LiabilityPolicy.objects.get(policy_number="MED004651")
    assert p_med2.carrier == LiabilityPolicy.Carrier.ATIC
    assert p_med2.medallion_no == "8B71"
    assert p_med2.is_active is True
    assert p_med2.status == "UNDER NOTICE"
    assert p_med2.annual_premium == Decimal("11300.00")
    assert p_med2.insured_name == "EIGHT B CAB CORP"
    assert p_med2.effective_date == date(2026, 4, 15)
    assert p_med2.expiration_date == date(2027, 4, 15)
    assert "Under Notice: 2026-06-10" in p_med2.notes

    p_fpt = LiabilityPolicy.objects.get(policy_number="FPT008811")
    assert p_fpt.medallion_no == "4K22"
    assert p_fpt.is_active is True
    assert p_fpt.insured_name == "Elena Kosta"
    assert p_fpt.effective_date == date(2026, 5, 1)
    assert p_fpt.expiration_date == date(2027, 5, 1)

    # Unmatched BC & non-QML TM strictly inactive; never matched to 9X99 by name
    p_bc = LiabilityPolicy.objects.get(policy_number="BC991122")
    assert p_bc.medallion_no == ""
    assert p_bc.is_active is False
    p_tm_unmatched = LiabilityPolicy.objects.get(policy_number="B554433")
    assert p_tm_unmatched.medallion_no == ""
    assert p_tm_unmatched.is_active is False

    # TERMINATED row strictly inactive
    p_term = LiabilityPolicy.objects.get(policy_number="C880011")
    assert p_term.is_active is False

    # Missing-from-export C105420 (2M34) stays is_active=True!
    absent_c105420.refresh_from_db()
    assert absent_c105420.is_active is True

    # Superseded legacy duplicate on 6L36 deactivated!
    legacy_6l36.refresh_from_db()
    assert legacy_6l36.is_active is False

    # Idempotent re-upload reports created=0, updated=0
    resp2 = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", xlsx_bytes)},
        **auth,
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["created"] == 0
    assert body2["updated"] == 0
    assert AticImportRun.objects.count() == 2

    # Null-premium preservation: if BillingSummary arrives with blank GrossPremium, preserve existing 10425.75
    null_prem_xlsx = _build_atic_xlsx_bytes(
        policy_rows=[
            ["MED004533", 2, "", "MARCUS", "A.", "ALVAREZ", "03/01/2026", "03/01/2027", "UNDER NOTICE", "TM", "Yellow Medallion", None],
        ],
        billing_rows=[
            ["MED004533", 2, None, None, None, None],
        ],
    )
    resp3 = client.post(
        url,
        {"file": SimpleUploadedFile("Policy_Data.xlsx", null_prem_xlsx)},
        **auth,
    )
    assert resp3.status_code == 200
    p_med1.refresh_from_db()
    assert p_med1.annual_premium == Decimal("10425.75")
    assert "Preserved last known premium" in p_med1.notes


# ============================================================================
# 3. Carrier Isolation, Migration 0013 Backfill & Strict Carrier Preservation
# ============================================================================


@pytest.mark.django_db
def test_carrier_isolation_and_migration_0013_backfill(sync_writer_conn):
    _seed_pos_medallions(
        sync_writer_conn,
        [
            (910201, "6L36", "SIX L", "MED004533", "HEREFORD INSURANCE COMPANY", 0, "ACTIVE"),
            (910202, "8B71", "EIGHT B", "MED004651", "HEREFORD INSURANCE COMPANY", 0, "ACTIVE"),
            (910203, "2M34", "TWO M", "C105420", "AMERICAN TRANSIT", 0, "ACTIVE"),
            (910204, "1A01", "ALPHA CAB", "PCA0312841", "HEREFORD INSURANCE COMPANY", 0, "ACTIVE"),
        ],
    )

    # Create ATIC rows (INFORCE & UNDER NOTICE) and Hereford row (In Force)
    p_atic_inforce = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.ATIC,
        derived_policy="MED004533",
        policy_number="MED004533",
        medallion_no="6L36",
        status="INFORCE",
        effective_date=date(2026, 3, 1),
        annual_premium=Decimal("10400.00"),
        is_active=True,
    )
    p_atic_un = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.ATIC,
        derived_policy="MED004651",
        policy_number="MED004651",
        medallion_no="8B71",
        status="UNDER NOTICE",
        effective_date=date(2026, 3, 1),
        annual_premium=Decimal("11200.00"),
        is_active=True,
    )
    p_atic_absent = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.ATIC,
        derived_policy="C105420",
        policy_number="C105420",
        medallion_no="2M34",
        status="",
        annual_premium=Decimal("10500.00"),
        is_active=True,
    )
    p_hereford = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.HEREFORD,
        derived_policy="PCA0312841",
        policy_number="PCA0312841-6",
        medallion_no="1A01",
        status="In Force",
        effective_date=date(2026, 3, 1),
        annual_premium=Decimal("9671.00"),
        is_active=True,
    )

    # Strict carrier preservation on save(): explicit carrier=ATIC is NEVER overwritten
    p_atic_inforce.status = "In Force"  # even if status string looks Hereford-like
    p_atic_inforce.save()
    p_atic_inforce.refresh_from_db()
    assert p_atic_inforce.carrier == LiabilityPolicy.Carrier.ATIC
    p_atic_inforce.status = "INFORCE"
    p_atic_inforce.save()

    # Running recompute_hereford_active_policies() MUST NOT deactivate or flag ATIC rows!
    res_hf = recompute_hereford_active_policies()
    assert res_hf["unrecognized_statuses"] == []
    assert res_hf["deactivated"] == 0
    for pol in (p_atic_inforce, p_atic_un, p_atic_absent, p_hereford):
        pol.refresh_from_db()
        assert pol.is_active is True

    # Running recompute_atic_active_policies() MUST NOT touch Hereford rows or absent C105420!
    res_atic = recompute_atic_active_policies()
    assert res_atic["unrecognized_statuses"] == []
    assert res_atic["deactivated"] == 0
    assert res_atic["preserved_other_carrier"] >= 1
    for pol in (p_atic_inforce, p_atic_un, p_atic_absent, p_hereford):
        pol.refresh_from_db()
        assert pol.is_active is True

    # Verify migration 0013 backfill_liability_policy_carriers classifies MED004533 & MED004651 as ATIC
    # even though their pos_mirror.ins_company is mistyped as HEREFORD!
    mig_0013 = importlib.import_module(
        "apps.insurance.migrations.0013_atic_policy_import_and_carrier_isolation"
    )
    LiabilityPolicy.objects.filter(pk__in=[p_atic_inforce.pk, p_atic_un.pk, p_hereford.pk]).update(
        carrier=LiabilityPolicy.Carrier.OTHER,
        status="",
    )
    p_other = LiabilityPolicy.objects.create(
        carrier=LiabilityPolicy.Carrier.OTHER,
        derived_policy="ZZZ9999",
        policy_number="ZZZ9999",
        medallion_no="",
        status="",
        is_active=False,
    )
    with connection.schema_editor() as schema_editor:
        mig_0013.backfill_liability_policy_carriers(django_apps, schema_editor)

    for pol in (p_atic_inforce, p_atic_un, p_hereford, p_other):
        pol.refresh_from_db()
    assert p_atic_inforce.carrier == LiabilityPolicy.Carrier.ATIC
    assert p_atic_un.carrier == LiabilityPolicy.Carrier.ATIC
    assert p_hereford.carrier == LiabilityPolicy.Carrier.HEREFORD
    assert p_other.carrier == LiabilityPolicy.Carrier.OTHER


# ============================================================================
# 4. Badges (Finance + C-Suite), Manual Upload RBAC, Settings UI, CLI & Query Ceilings
# ============================================================================


@pytest.mark.django_db
def test_atic_badges_manual_upload_rbac_settings_cli_and_query_ceilings(
    client, sync_writer_conn, django_assert_max_num_queries
):
    # Status badge contract (+ backward-compatible alias)
    assert get_liability_status_badge("INFORCE") is None
    assert get_liability_status_badge("In Force") is None
    badge_un = get_liability_status_badge("UNDER NOTICE")
    assert badge_un == {"label": "Under Notice", "tone": "amber", "raw": "UNDER NOTICE"}
    assert get_hereford_status_badge("UNDER NOTICE") == badge_un

    _seed_pos_medallions(
        sync_writer_conn,
        [
            (910301, "6L36", "SIX L", "MED004533", "AMERICAN TRANSIT", 0, "ACTIVE"),
            (910302, "8B71", "EIGHT B", "MED004651", "AMERICAN TRANSIT", 0, "ACTIVE"),
        ],
    )

    xlsx_bytes = _build_atic_xlsx_bytes(
        policy_rows=[
            ["MED004533", 1, "SIX L CORP", "", "", "", "03/01/2026", "03/01/2027", "INFORCE", "TM", "Medallion", None],
            ["MED004651", 1, "EIGHT B CORP", "", "", "", "03/01/2026", "03/01/2027", "UNDER NOTICE", "TM", "Medallion", "06/15/2026"],
            ["B777888", 1, "MYSTERY CORP", "", "", "", "03/01/2026", "03/01/2027", "PENDING AUDIT", "TM", "Medallion", None],
        ],
        billing_rows=[
            ["MED004533", 1, 9500, 100, 1000, 0],
            ["MED004651", 1, 10500, 150, 2000, 500],
            ["B777888", 1, 9000, 100, 1000, 0],
        ],
    )

    # RBAC: Ops-only user & Finance READ_ONLY user blocked (403) from manual ATIC upload & settings reset
    ops_user = _make_staff_user("atic_ops_only", has_finance=False)
    ro_fin = _make_staff_user("atic_ro_fin", has_finance=True, access_level=ACCESS_READ_ONLY)
    edit_fin = _make_staff_user("atic_edit_fin", has_finance=True, is_superuser=True)

    client.force_login(ops_user)
    assert client.post(reverse("insurance:upload_atic_policy_data"), {"atic_file": SimpleUploadedFile("Policy_Data.xlsx", xlsx_bytes)}).status_code == 403

    client.force_login(ro_fin)
    assert client.post(reverse("insurance:upload_atic_policy_data"), {"atic_file": SimpleUploadedFile("Policy_Data.xlsx", xlsx_bytes)}).status_code == 403
    assert client.post(reverse("insurance:save_settings"), {"action": "reset_atic_defaults"}).status_code == 403
    ro_html = client.get(reverse("insurance:finance_dashboard") + "?tab=liability").content.decode("utf-8")
    assert "Upload ATIC Policy_Data.xlsx" not in ro_html

    # Finance EDIT user can manually upload Policy_Data.xlsx
    client.force_login(edit_fin)
    resp_up = client.post(
        reverse("insurance:upload_atic_policy_data"),
        {"atic_file": SimpleUploadedFile("Policy_Data.xlsx", xlsx_bytes)},
    )
    assert resp_up.status_code == 302
    assert AticImportRun.objects.filter(source="MANUAL_UPLOAD").exists()
    assert AticImportRun.objects.first().unrecognized_statuses == ["PENDING AUDIT"]

    # Insurance Finance Summary shows ATIC Sync pill + Unrecognized ATIC Status banner;
    # warm GET stays <= 8 SQL queries (0 extra warm queries for AticImportRun)
    r_cold = client.get(reverse("insurance:finance_dashboard"), {"tab": "summary"})
    assert r_cold.status_code == 200
    summary_html = r_cold.content.decode("utf-8")
    assert "ATIC Sync:" in summary_html
    assert "Unrecognized ATIC Status" in summary_html
    assert "PENDING AUDIT" in summary_html

    with django_assert_max_num_queries(8):
        r_warm = client.get(reverse("insurance:finance_dashboard"), {"tab": "summary"})
        assert r_warm.status_code == 200

    # Insurance Finance Liability table & C-Suite Fleet Medallions render amber 'Under Notice' pill
    liab_html = client.get(reverse("insurance:finance_dashboard"), {"tab": "liability"}).content.decode("utf-8")
    assert "Under Notice" in liab_html
    assert "Upload ATIC Policy_Data.xlsx" in liab_html

    liab_summary = compute_liability_summary()
    row_by_pol = {r["policy_number"]: r for r in liab_summary["rows"]}
    assert row_by_pol["MED004533"]["status_badge"] is None
    assert row_by_pol["MED004651"]["status_badge"]["label"] == "Under Notice"
    assert row_by_pol["MED004651"]["status_badge"]["tone"] == "amber"

    csuite_matrix = build_medallion_reconciliation_matrix()
    csuite_by_med = {r["medallion_no"]: r for r in csuite_matrix["rows"]}
    assert csuite_by_med["8B71"]["liability_status_badge"]["label"] == "Under Notice"
    assert csuite_by_med["6L36"]["liability_status_badge"] is None

    # Settings UI: removing UNDER NOTICE immediately deactivates MED004651 & logs AuditLog diff
    cfg = InsuranceSettings.get_solo()
    resp_save = client.post(
        reverse("insurance:save_settings"),
        {
            "base_rate_mod": str(cfg.base_rate_mod),
            "base_rate_dov": str(cfg.base_rate_dov),
            "base_rate_manager": str(cfg.base_rate_manager),
            "base_rate_wkly": str(cfg.base_rate_wkly),
            "base_rate_default": str(cfg.base_rate_default),
            "broker_commission_pct": str(cfg.broker_commission_pct),
            "atic_tier1_statuses": "INFORCE",
            "atic_tier2_statuses": "",
        },
    )
    assert resp_save.status_code == 302
    p_un = LiabilityPolicy.objects.get(policy_number="MED004651")
    assert p_un.is_active is False
    audit_upd = AuditLog.objects.filter(action="INSURANCE_SETTINGS_UPDATED").order_by("-id").first()
    assert audit_upd.diff_json["changes"]["atic_tier1_statuses"]["after"] == ["INFORCE"]

    # CLI recompute --dry-run leaves DB untouched; 1-click Reset restores UNDER NOTICE & reactivates
    call_command("recompute_atic_active_policies", "--dry-run")
    p_un.refresh_from_db()
    assert p_un.is_active is False

    # /ops/settings/insurance/ surfaces ATIC fields & Reset button under Finance Gate
    admin_settings_html = client.get(reverse("insurance_admin_settings")).content.decode("utf-8")
    assert 'name="atic_tier1_statuses"' in admin_settings_html
    assert 'name="atic_tier2_statuses"' in admin_settings_html

    resp_reset = client.post(
        reverse("insurance_admin_settings"),
        {"section": "finance", "action": "reset_atic_defaults"},
    )
    assert resp_reset.status_code == 302
    p_un.refresh_from_db()
    assert p_un.is_active is True
    assert AuditLog.objects.filter(action="INSURANCE_ATIC_STATUSES_RESET").exists()

    # recompute_atic_active_policies() runs in <= 4 bulk SQL queries (excluding pytest savepoints)
    from django.test.utils import CaptureQueriesContext

    cfg.refresh_from_db()
    p_un.is_active = False
    p_un.save(update_fields=["is_active"])
    with django_assert_max_num_queries(6):
        with CaptureQueriesContext(connection) as ctx:
            res_q = recompute_atic_active_policies(cfg=cfg)
    real_sql = [
        q["sql"]
        for q in ctx.captured_queries
        if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
    ]
    assert len(real_sql) <= 4
    assert res_q["activated"] == 1
    p_un.refresh_from_db()
    assert p_un.is_active is True

    # Live CLI recompute succeeds cleanly
    call_command("recompute_atic_active_policies")
