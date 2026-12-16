from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import openpyxl
import pytest
import requests
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.crm.forms import CrmCaseForm, CrmOpportunityForm
from apps.crm.importers import import_crm_workbook
from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmOpportunity,
    CrmSettings,
    normalize_crm_hack,
    normalize_crm_medallion,
)
from apps.crm.services import build_insurance_handoff_board, lookup_tlc_license
from apps.driver_requests.models import DriverChangeRequest
from apps.insurance.models import NotApprovedDriver


def _make_crm_user(
    username: str,
    role: str = "Operations",
    *,
    is_superuser: bool = False,
    modules: dict[str, str] | None = None,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        email=f"{username}@qmltaxi.com",
    )
    user.groups.add(group)
    if modules:
        for mod_key, level in modules.items():
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=mod_key,
                defaults={"access_level": level},
            )
    return user


# ============================================================================
# 1. RBAC & Permissions (EDIT, READ_ONLY -> 403 POST, Settings Admin, Superuser)
# ============================================================================

@pytest.mark.django_db
def test_crm_rbac_readonly_edit_unauthorized_settings_and_import(client, seeded_pos_mirror):
    no_access = _make_crm_user("crm_no_access", "Operations", modules={"contracts": ACCESS_EDIT})
    ro_user = _make_crm_user("crm_ro", "Read-Only", modules={"crm": ACCESS_READ_ONLY})
    edit_user = _make_crm_user("crm_edit", "Operations", modules={"crm": ACCESS_EDIT})
    admin_user = _make_crm_user("crm_admin", "Admin", modules={"crm": ACCESS_EDIT})
    super_user = _make_crm_user("crm_super", "Admin", is_superuser=True)

    case = CrmCase.objects.create(medallion_no="1A32", driver_hack="5410001", contact_name="Marcus Alvarez")
    opp = CrmOpportunity.objects.create(driver_hack="5410002", driver_name="Priya Patel", stage="Closed Won", medallion_no="2B14")

    # Unauthorized user gets 403 across all CRM tabs, APIs, and CSV
    client.force_login(no_access)
    for url in (
        reverse("crm:dashboard"),
        reverse("crm:api_lookup_driver") + "?hack=5410001",
        reverse("crm:export"),
    ):
        assert client.get(url).status_code == 403

    # READ_ONLY user can GET all 4 tabs, lookup APIs, and CSV export, sees zero edit actions, gets 403 on POST
    client.force_login(ro_user)
    for tab in ("cases", "opportunities", "insurance_handoff", "contacts"):
        resp = client.get(reverse("crm:dashboard"), {"tab": tab})
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "+ New Return Case" not in html
        assert "Validate Insurance" not in html
        assert "Read-Only Access" in html
    assert client.get(reverse("crm:export"), {"tab": "cases"}).status_code == 200
    assert client.get(reverse("crm:api_lookup_medallion"), {"medallion": "1A32"}).status_code == 200
    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": case.pk})).status_code == 403
    assert client.post(reverse("crm:opportunity_toggle_insurance_validated", kwargs={"pk": opp.pk})).status_code == 403
    assert client.get(reverse("crm:case_create")).status_code == 403
    assert client.get(reverse("crm_settings:crm_settings")).status_code == 403

    # Operations with CRM=EDIT can create/edit and toggle Validated + Insurance Validate, but blocked from Settings & Workbook Import
    client.force_login(edit_user)
    assert client.get(reverse("crm:dashboard")).status_code == 200
    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": case.pk})).status_code == 302
    assert client.post(reverse("crm:opportunity_toggle_insurance_validated", kwargs={"pk": opp.pk})).status_code == 302
    case.refresh_from_db()
    opp.refresh_from_db()
    assert case.validated is True
    assert opp.insurance_validated is True
    assert opp.insurance_validated_by == edit_user
    assert client.get(reverse("crm_settings:crm_settings")).status_code == 403
    assert client.get(reverse("crm:import_workbook")).status_code == 403

    # Non-superuser Admin can manage CRM Settings, but Workbook Import stays Superuser-only
    client.force_login(admin_user)
    assert client.get(reverse("crm_settings:crm_settings")).status_code == 200
    assert client.get(reverse("crm:import_workbook")).status_code == 403

    # Superuser can access Workbook Import
    client.force_login(super_user)
    assert client.get(reverse("crm:import_workbook")).status_code == 200


# ============================================================================
# 2. Admin Dropdown Customization Reflected Immediately in Forms
# ============================================================================

@pytest.mark.django_db
def test_admin_dropdown_customization_updates_crm_forms_live(client):
    admin_user = _make_crm_user("crm_dd_admin", "Admin", modules={"crm": ACCESS_EDIT})
    client.force_login(admin_user)

    # Seeded defaults are active immediately
    initial_opp_sources = [c[0] for c in CrmOpportunityForm().fields["source"].choices]
    assert "Referral" in initial_opp_sources

    # Add a new custom source & custom return reason via Settings POST
    resp_add = client.post(
        reverse("crm_settings:dropdown_create"),
        {"category": "OPPORTUNITY_SOURCE", "label": "TikTok Lead", "sort_order": "5"},
    )
    assert resp_add.status_code == 302
    resp_add_rr = client.post(
        reverse("crm_settings:dropdown_create"),
        {"category": "RETURN_REASON", "label": "Lease Upgrade", "sort_order": "5"},
    )
    assert resp_add_rr.status_code == 302

    # Deactivate "Flyer"
    flyer_opt = CrmDropdownOption.objects.get(category="OPPORTUNITY_SOURCE", label="Flyer")
    resp_toggle = client.post(reverse("crm_settings:dropdown_toggle", kwargs={"pk": flyer_opt.pk}))
    assert resp_toggle.status_code == 302

    updated_sources = [c[0] for c in CrmOpportunityForm().fields["source"].choices]
    assert "TikTok Lead" in updated_sources
    assert "Flyer" not in updated_sources

    updated_reasons = [c[0] for c in CrmCaseForm().fields["return_reason"].choices]
    assert "Lease Upgrade" in updated_reasons


# ============================================================================
# 3. Days In Inventory Math, Unified Insurance Handoff & Add/Remove Pre-Fill
# ============================================================================

@pytest.mark.django_db
def test_days_in_inventory_insurance_handoff_and_driver_requests_prefill(client, seeded_pos_mirror):
    edit_user = _make_crm_user(
        "crm_ops_handoff",
        "Operations",
        modules={"crm": ACCESS_EDIT, "driver_requests": ACCESS_EDIT},
    )
    client.force_login(edit_user)
    today = eastern_today()

    # Case 1: Scheduled (not yet returned -> days_in_inventory is None)
    c_sched = CrmCase.objects.create(
        medallion_no="1A32",
        driver_hack="5410001",
        contact_name="Marcus Alvarez",
        marked="Scheduled",
        upcoming_status="Available",
    )
    assert c_sched.days_in_inventory is None
    assert c_sched.is_in_inventory is False

    # Case 2: Returned 20 days ago, unleased -> open inventory = 20d (triggers >=14d alert!)
    c_inv = CrmCase.objects.create(
        medallion_no="2B14",
        driver_hack="5410002",
        contact_name="Priya Patel",
        marked="Inventory",
        return_date=today - timedelta(days=20),
        upcoming_status="Available",
    )
    assert c_inv.days_in_inventory == 20
    assert c_inv.is_in_inventory is True

    # Case 3: Returned 15 days ago and re-leased 5 days ago -> fixed 10d turnover
    c_leased = CrmCase.objects.create(
        medallion_no="3C47",
        driver_hack="5410003",
        contact_name="David Mensah",
        marked="Inventory",
        return_date=today - timedelta(days=15),
        lease_date=today - timedelta(days=5),
        upcoming_status="Leased",
        upcoming_hack="5410007",
    )
    assert c_leased.days_in_inventory == 10
    assert c_leased.is_in_inventory is False

    # Closed Won Opp
    opp_won = CrmOpportunity.objects.create(
        driver_hack="5410007",
        driver_name="Carlos Mendoza",
        stage="Closed Won",
        medallion_no="2B14",
        close_date=today,
        lease_type="DOV",
    )
    # Open Opp should NOT appear on Insurance Handoff
    CrmOpportunity.objects.create(
        driver_hack="5410099",
        driver_name="Open Lead",
        stage="Open / Quoted",
    )

    handoff = build_insurance_handoff_board(filter_mode="pending")
    keys = {(r["kind"], r["id"]) for r in handoff["rows"]}
    assert ("opportunity", opp_won.pk) in keys
    assert ("case", c_inv.pk) in keys
    assert ("case", c_sched.pk) not in keys

    # 1-click Validate Insurance on Insurance Handoff tab stamps user + timestamp
    r_val = client.post(
        reverse("crm:case_toggle_insurance_validated", kwargs={"pk": c_inv.pk}),
        {"next_tab": "insurance_handoff", "next_filter": "pending"},
    )
    assert r_val.status_code == 302
    c_inv.refresh_from_db()
    assert c_inv.insurance_validated is True
    assert c_inv.insurance_validated_by == edit_user
    assert c_inv.insurance_validated_at is not None

    # Add / Remove Drivers handoff links pre-fill the form cleanly without creating any DB row
    before_req_count = DriverChangeRequest.objects.count()
    r_add_prefill = client.get(
        reverse("driver_requests:new"),
        {
            "prefill_action": "ADD",
            "medallion": "2B14",
            "hack": "5410007",
            "driver_name": "Carlos Mendoza",
            "source": "crm",
        },
    )
    assert r_add_prefill.status_code == 200
    add_html = r_add_prefill.content.decode("utf-8")
    assert 'value="2B14"' in add_html
    assert 'value="5410007"' in add_html
    assert "Carlos Mendoza" in add_html
    assert "Handoff from CRM" in add_html
    assert DriverChangeRequest.objects.count() == before_req_count

    # Visiting /ops/driver-requests/?prefill_action=REMOVE redirects cleanly with prefill intact
    r_rem_redir = client.get(
        "/ops/driver-requests/",
        {
            "prefill_action": "REMOVE",
            "medallion": "2B14",
            "hack": "5410002",
            "driver_name": "Priya Patel",
            "source": "crm",
        },
        follow=True,
    )
    assert r_rem_redir.status_code == 200
    assert 'value="5410002"' in r_rem_redir.content.decode("utf-8")
    assert DriverChangeRequest.objects.count() == before_req_count


# ============================================================================
# 4. NYC Open Data TLC Lookup + Not-Approved Driver Alert + Timeout Fallback
# ============================================================================

@pytest.mark.django_db
def test_nyc_tlc_lookup_caching_not_approved_alert_and_graceful_timeout(client, seeded_pos_mirror):
    edit_user = _make_crm_user("crm_api_user", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)

    NotApprovedDriver.objects.create(
        driver_hack="5410002",
        driver_name="Priya Patel",
        reason="Excessive accidents",
        disposition=NotApprovedDriver.Disposition.ACTIVE_BLOCK,
    )

    future_exp = (eastern_today() + timedelta(days=180)).isoformat()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [
        {
            "license_number": "5410002",
            "name": "PATEL,PRIYA",
            "expiration_date": f"{future_exp}T00:00:00.000",
            "last_date_updated": "2026-12-01T00:00:00.000",
        }
    ]

    with patch("apps.crm.services.requests.get", return_value=mock_resp) as mock_get:
        r1 = client.get(reverse("crm:api_lookup_driver"), {"hack": "5410002"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["tlc"]["found"] is True
        assert d1["tlc"]["active"] is True
        assert d1["tlc"]["expiration_date"] == future_exp
        assert d1["tlc"]["tlc_name"] == "PRIYA PATEL"
        assert d1["bekmans"]["found"] is True
        assert d1["bekmans"]["medallion_no"] == "2B14"
        assert d1["not_approved"] is not None
        assert "Excessive accidents" in d1["not_approved"]["reason"]

        # Second call hits 24h Django cache (requests.get still called only once!)
        r2 = client.get(reverse("crm:api_lookup_driver"), {"hack": "5410002"})
        assert r2.status_code == 200
        assert mock_get.call_count == 1

    # Graceful timeout fallback on uncached hack
    with patch("apps.crm.services.requests.get", side_effect=requests.Timeout("timed out")):
        res_timeout = lookup_tlc_license("5999999")
        assert res_timeout["found"] is False
        assert res_timeout["error"] == "API unavailable"


# ============================================================================
# 5. Streaming QML CRM.xlsx Importer Normalization & Idempotency
# ============================================================================

@pytest.mark.django_db
def test_streaming_crm_workbook_importer_normalization_and_idempotency(tmp_path, seeded_pos_mirror):
    xlsx_path = tmp_path / "QML CRM.xlsx"
    wb = openpyxl.Workbook()

    # Default sheet -> Opportunities
    ws_opp = wb.active
    ws_opp.title = "Opportunities"
    ws_opp.append(
        [
            "Opportunity ID",
            "Date",
            "Hack",
            "Driver Name",
            "Phone",
            "Email",
            "Opportunity Source",
            "Model Looking For",
            "Lease Looking For",
            "Quoted Amount",
            "Stage",
            "Medallion",
            "Lease Type",
            "Vehicle Model",
            "Vehicle Year",
            "Close Date",
            "Validated",
            "Owner",
        ]
    )
    ws_opp.append(
        [
            "OPP-1001",
            "2026-12-01 10:15:00",
            "5410007.0",
            "Carlos Mendoza",
            "917-555-0207",
            "carlos@example.com",
            "fb",
            "RAV 4",
            "wkly",
            825,
            "closed-won",
            "1.0E60",
            "WKLY",
            "Sienna",
            2025,
            "2026-12-02",
            "TRUE",
            "tommy@qmltaxi.com",
        ]
    )
    ws_opp.append(
        [
            "OPP-1002",
            "2026-12-05 11:00:00",
            "5550001",
            "Waitlist Prospect",
            "718-555-0100",
            "",
            "other",
            "any",
            "dov",
            780,
            "waitlist",
            "",
            "",
            "",
            None,
            None,
            "FALSE",
            "evan@qmltaxi.com",
        ]
    )

    # Cases
    ws_case = wb.create_sheet("Cases")
    ws_case.append(
        [
            "Case ID",
            "Date Added",
            "Medallion",
            "Hack",
            "Contact Name",
            "Return Reason",
            "Vehicle Year",
            "Vehicle Model",
            "Marked",
            "Return Date",
            "Upcoming",
            "Validated",
            "Owner",
        ]
    )
    ws_case.append(
        [
            "CASE-2001",
            "2026-12-03",
            "2B14",
            "5410002",
            "Priya Patel",
            "other",
            2024,
            "Toyota Sienna",
            "in inventory",
            "2026-12-04",
            "avail",
            "YES",
            "renu@qmltaxi.com",
        ]
    )

    # Insurance backfill tab
    ws_ins = wb.create_sheet("Insurance")
    ws_ins.append(["Hack", "Medallion", "Date", "Insurance Validated"])
    ws_ins.append(["5410007", "1E60", "2026-12-02", "Yes"])
    ws_ins.append(["5410002", "2B14", "2026-12-04", "Yes"])

    # Contacts: one redundant PosDriver with no CRM meta (should skip), one prospect (should import)
    ws_con = wb.create_sheet("Contacts")
    ws_con.append(["Hack", "First Name", "Last Name", "Phone", "Lead Source", "Contact Owner"])
    ws_con.append(["5410001", "Marcus", "Alvarez", "917-555-0201", "", "QML Fleet"])
    ws_con.append(["5777888", "New", "Prospect", "917-555-9999", "clubhouse", "tommy@qmltaxi.com"])

    # Heavy legacy sheet to skip completely
    ws_skip = wb.create_sheet("TLC_License_Check")
    ws_skip.append(["License", "Name"])
    ws_skip.append(["1111111", "SHOULD BE SKIPPED"])

    wb.save(xlsx_path)

    # 1. Dry run leaves DB completely untouched
    dry_res = import_crm_workbook(str(xlsx_path), dry_run=True)
    assert dry_res["opportunities_created"] == 2
    assert dry_res["cases_created"] == 1
    assert "TLC_License_Check" in dry_res["sheets_skipped"]
    assert CrmOpportunity.objects.count() == 0
    assert CrmCase.objects.count() == 0
    assert CrmContact.objects.count() == 0

    # 2. Commit run via CLI command
    out = StringIO()
    call_command("import_crm_workbook", str(xlsx_path), stdout=out)
    assert "[OK] CRM Workbook Import" in out.getvalue()

    opp1 = CrmOpportunity.objects.get(external_id="OPP-1001")
    assert opp1.driver_hack == "5410007"
    assert opp1.medallion_no == "1E60"
    assert opp1.source == "Facebook"
    assert opp1.model_looking_for == "Toyota RAV4"
    assert opp1.lease_looking_for == "Weekly"
    assert opp1.stage == "Closed Won"
    assert opp1.vehicle_model == "Toyota Sienna"
    assert opp1.validated is True
    assert opp1.insurance_validated is True

    opp2 = CrmOpportunity.objects.get(external_id="OPP-1002")
    assert opp2.stage == "Wait List"
    assert opp2.source == "Other"

    case1 = CrmCase.objects.get(external_id="CASE-2001")
    assert case1.return_reason == "Other"
    assert case1.marked == "Inventory"
    assert case1.upcoming_status == "Available"
    assert case1.validated is True
    assert case1.insurance_validated is True

    assert CrmContact.objects.filter(hack_license="5777888").exists()
    assert not CrmContact.objects.filter(hack_license="5410001").exists()

    # 3. Re-running commit is 100% idempotent (0 new duplicates)
    res2 = import_crm_workbook(str(xlsx_path), dry_run=False)
    assert res2["opportunities_created"] == 0
    assert res2["cases_created"] == 0
    assert CrmOpportunity.objects.count() == 2
    assert CrmCase.objects.count() == 1
    assert CrmContact.objects.count() == 1


# ============================================================================
# 6. /ops/ Scorecard Gating & Attention Counts
# ============================================================================

@pytest.mark.django_db
def test_ops_dashboard_crm_scorecard_visibility_and_counts(client):
    crm_user = _make_crm_user("crm_ops_card", "Operations", modules={"crm": ACCESS_READ_ONLY})
    other_user = _make_crm_user("no_crm_card", "Operations", modules={"contracts": ACCESS_EDIT})
    today = eastern_today()

    CrmCase.objects.create(
        medallion_no="1A32",
        marked="Inventory",
        return_date=today - timedelta(days=16),
        upcoming_status="Available",
    )
    CrmOpportunity.objects.create(
        driver_hack="5410001",
        driver_name="Follow Up Lead",
        stage="Open / Quoted",
        follow_up_date=today - timedelta(days=1),
    )

    client.force_login(crm_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    cards = {c["key"]: c for c in resp.context["attention_cards"]}
    assert "crm_ops_alerts" in cards
    assert cards["crm_ops_alerts"]["severity"] == "red"
    details_joined = " ".join(cards["crm_ops_alerts"]["details"])
    assert "1 vehicle in inventory" in details_joined
    assert "1 overdue follow-up" in details_joined

    client.force_login(other_user)
    resp_other = client.get(reverse("ops_dashboard"))
    assert "crm_ops_alerts" not in {c["key"] for c in resp_other.context["attention_cards"]}


def test_crm_normalization_helpers():
    assert normalize_crm_hack(" 5410001.0 ") == "5410001"
    assert normalize_crm_hack("nan") == ""
    assert normalize_crm_medallion("1.0E60") == "1E60"
    assert normalize_crm_medallion(" 2b14 ") == "2B14"
