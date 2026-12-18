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
from apps.crm.email_services import (
    build_inventory_report_context,
    run_scheduled_crm_inventory_email,
)
from apps.crm.forms import CrmCaseForm, CrmOpportunityForm
from apps.crm.importers import import_crm_workbook
from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmInventoryReportEmailConfig,
    CrmInventoryReportEmailLog,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
    normalize_crm_hack,
    normalize_crm_medallion,
)
from apps.crm.services import (
    build_cases_board,
    build_contacts_board,
    build_insurance_handoff_board,
    build_opportunities_board,
    build_price_management_board,
    build_return_history_board,
    lookup_tlc_license,
    sync_crm_tlc_statuses,
)
from apps.driver_requests.models import DriverChangeItem, DriverChangeRequest
from apps.insurance.models import LiabilityPolicy, MedallionInsuranceLink, NotApprovedDriver
from apps.notifications.models import SmtpSettings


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
    confirmed_case = CrmCase.objects.create(
        medallion_no="3C47",
        driver_hack="5410003",
        contact_name="David Mensah",
        marked="Inventory",
        return_date=eastern_today(),
    )
    opp = CrmOpportunity.objects.create(driver_hack="5410002", driver_name="Priya Patel", stage="Closed Won", medallion_no="2B14")
    open_opp = CrmOpportunity.objects.create(driver_hack="5410088", driver_name="Open Lead", stage="Open / Quoted")

    # Unauthorized user gets 403 across all CRM tabs, APIs, and CSV
    client.force_login(no_access)
    for url in (
        reverse("crm:dashboard"),
        reverse("crm:api_lookup_driver") + "?hack=5410001",
        reverse("crm:export"),
    ):
        assert client.get(url).status_code == 403

    # READ_ONLY user can GET all 6 tabs, lookup APIs, and CSV export, sees zero edit actions, gets 403 on POST
    client.force_login(ro_user)
    for tab in (
        "cases",
        "return_history",
        "opportunities",
        "price_management",
        "insurance_handoff",
        "contacts",
    ):
        resp = client.get(reverse("crm:dashboard"), {"tab": tab})
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "+ New Return Case" not in html
        assert "Validate Insurance" not in html
        assert "Undo Validate" not in html
        assert "Read-Only Access" in html
        assert client.get(reverse("crm:export"), {"tab": tab}).status_code == 200
    assert client.get(reverse("crm:api_lookup_medallion"), {"medallion": "1A32"}).status_code == 200
    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": confirmed_case.pk})).status_code == 403
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp.pk})).status_code == 403
    assert client.post(reverse("crm:opportunity_toggle_insurance_validated", kwargs={"pk": opp.pk})).status_code == 403
    assert client.get(reverse("crm:case_create")).status_code == 403
    assert client.get(reverse("crm_settings:crm_settings")).status_code == 403

    # Operations with CRM=EDIT can create/edit, toggle Insurance Validate, and validate eligible Confirmed Returns / Closed Won Opps,
    # while remaining BLOCKED (403) from Admin-only Settings & Superuser Workbook Import
    client.force_login(edit_user)
    assert client.get(reverse("crm:dashboard")).status_code == 200
    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": case.pk})).status_code == 400
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": open_opp.pk})).status_code == 400
    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": confirmed_case.pk})).status_code == 302
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp.pk})).status_code == 302
    confirmed_case.refresh_from_db()
    opp.refresh_from_db()
    assert confirmed_case.validated is True
    assert confirmed_case.validated_by == edit_user
    assert confirmed_case.validated_at is not None
    assert opp.validated is True
    assert opp.validated_by == edit_user
    assert opp.validated_at is not None

    assert client.post(reverse("crm:opportunity_toggle_insurance_validated", kwargs={"pk": opp.pk})).status_code == 302
    opp.refresh_from_db()
    assert opp.insurance_validated is True
    assert opp.insurance_validated_by == edit_user
    assert client.get(reverse("crm_settings:crm_settings")).status_code == 403
    assert client.get(reverse("crm:import_workbook")).status_code == 403

    # Non-superuser Admin can manage CRM Settings (and cannot access Superuser Workbook Import)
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
# 3. Days In Inventory Math & Standalone Insurance Handoff
# ============================================================================

@pytest.mark.django_db
def test_days_in_inventory_and_standalone_insurance_handoff(client, seeded_pos_mirror):
    edit_user = _make_crm_user(
        "crm_ops_handoff",
        "Operations",
        modules={"crm": ACCESS_EDIT},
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

    # 1-click Validate Insurance on Insurance Handoff tab stamps user + timestamp without touching DriverChangeRequest
    r_val = client.post(
        reverse("crm:case_toggle_insurance_validated", kwargs={"pk": c_inv.pk}),
        {"next_tab": "insurance_handoff", "next_filter": "pending"},
    )
    assert r_val.status_code == 302
    c_inv.refresh_from_db()
    assert c_inv.insurance_validated is True
    assert c_inv.insurance_validated_by == edit_user
    assert c_inv.insurance_validated_at is not None
    assert DriverChangeRequest.objects.count() == 0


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
    # Workbook preloaders must never auto-generate DriverChangeRequests
    assert DriverChangeRequest.objects.count() == 0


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
        driver_hack="5410001",
        contact_name="Marcus Alvarez",
        marked="Inventory",
        return_date=today - timedelta(days=16),
        upcoming_status="Available",
        validated=False,
        insurance_validated=False,
    )
    CrmOpportunity.objects.create(
        driver_hack="5410001",
        driver_name="Follow Up Lead",
        stage="Open / Quoted",
        follow_up_date=today - timedelta(days=1),
    )
    CrmOpportunity.objects.create(
        driver_hack="5410007",
        driver_name="Won Unvalidated",
        stage="Closed Won",
        medallion_no="2B14",
        close_date=today,
        validated=False,
        insurance_validated=False,
    )

    client.force_login(crm_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    cards = {c["key"]: c for c in resp.context["attention_cards"]}

    # 1. Pipeline & Inventory card (no longer mixes in Insurance Handoff)
    assert "crm_ops_alerts" in cards
    assert cards["crm_ops_alerts"]["severity"] == "red"
    assert cards["crm_ops_alerts"]["count"] == 2
    details_joined = " ".join(cards["crm_ops_alerts"]["details"])
    assert "1 vehicle in inventory" in details_joined
    assert "1 overdue follow-up" in details_joined
    assert "insurance" not in details_joined.lower()

    # 2. Separate Validations Needed card (Price Management + Return History)
    assert "crm_pending_validations" in cards
    assert cards["crm_pending_validations"]["count"] == 2
    pill_labels = [p["label"] for p in cards["crm_pending_validations"]["pills"]]
    pill_urls = [p["url"] for p in cards["crm_pending_validations"]["pills"]]
    assert "1 Price Management" in pill_labels
    assert "1 Return History" in pill_labels
    assert any("tab=price_management" in u for u in pill_urls)
    assert any("tab=return_history" in u for u in pill_urls)

    # 3. Separate Insurance Handoff card
    assert "crm_insurance_handoff" in cards
    assert cards["crm_insurance_handoff"]["count"] == 2
    assert "tab=insurance_handoff" in cards["crm_insurance_handoff"]["url"]
    handoff_details = " ".join(cards["crm_insurance_handoff"]["details"])
    assert "1 add pending validation" in handoff_details
    assert "1 return pending validation" in handoff_details

    client.force_login(other_user)
    resp_other = client.get(reverse("ops_dashboard"))
    other_keys = {c["key"] for c in resp_other.context["attention_cards"]}
    assert "crm_ops_alerts" not in other_keys
    assert "crm_pending_validations" not in other_keys
    assert "crm_insurance_handoff" not in other_keys


def test_crm_normalization_helpers():
    assert normalize_crm_hack(" 5410001.0 ") == "5410001"
    assert normalize_crm_hack("nan") == ""
    assert normalize_crm_medallion("1.0E60") == "1E60"
    assert normalize_crm_medallion(" 2b14 ") == "2B14"


@pytest.mark.django_db
def test_opportunity_form_conditional_sections_and_clean(client):
    edit_user = _make_crm_user("crm_stage_ui", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)

    # New opportunity defaults to Open / Quoted -> both Closed Won Terms and Lost Reason are hidden
    resp_new = client.get(reverse("crm:opportunity_create"))
    assert resp_new.status_code == 200
    html_new = resp_new.content.decode("utf-8")
    assert 'id="opp-closed-won-section" class="pt-4 border-t border-slate-200 hidden"' in html_new
    assert 'id="opp-lost-reason-group" class="hidden"' in html_new

    opp_won = CrmOpportunity.objects.create(
        driver_hack="5410010",
        driver_name="Won Driver",
        stage="Closed Won",
        medallion_no="1A32",
        close_date=eastern_today(),
    )
    resp_won = client.get(reverse("crm:opportunity_edit", kwargs={"pk": opp_won.pk}))
    assert resp_won.status_code == 200
    html_won = resp_won.content.decode("utf-8")
    assert 'id="opp-closed-won-section" class="pt-4 border-t border-slate-200 "' in html_won
    assert 'id="opp-lost-reason-group" class="hidden"' in html_won

    opp_lost = CrmOpportunity.objects.create(
        driver_hack="5410011",
        driver_name="Lost Driver",
        stage="Closed Lost",
        lost_reason="Price",
        close_date=eastern_today(),
    )
    resp_lost = client.get(reverse("crm:opportunity_edit", kwargs={"pk": opp_lost.pk}))
    assert resp_lost.status_code == 200
    html_lost = resp_lost.content.decode("utf-8")
    assert 'id="opp-closed-won-section" class="pt-4 border-t border-slate-200 hidden"' in html_lost
    assert 'id="opp-lost-reason-group" class=""' in html_lost

    # Form clean() clears lost_reason when stage is not Closed Lost
    form_open = CrmOpportunityForm(
        data={
            "driver_hack": "5410012",
            "driver_name": "Quoted Lead",
            "stage": "Open / Quoted",
            "lost_reason": "Price",
        }
    )
    assert form_open.is_valid(), form_open.errors
    assert form_open.cleaned_data["lost_reason"] == ""

    form_lost = CrmOpportunityForm(
        data={
            "driver_hack": "5410013",
            "driver_name": "Lost Lead",
            "stage": "Closed Lost",
            "lost_reason": "Price",
        }
    )
    assert form_lost.is_valid(), form_lost.errors
    assert form_lost.cleaned_data["lost_reason"] == "Price"


@pytest.mark.django_db
def test_validation_scope_and_confirmed_return_definition(client):
    ro_user = _make_crm_user("crm_val_ro", "Read-Only", modules={"crm": ACCESS_READ_ONLY})
    edit_user = _make_crm_user("crm_val_ops", "Operations", modules={"crm": ACCESS_EDIT})
    today = eastern_today()

    # Scheduled is NOT in inventory, NOT confirmed return, and NOT insurance handoff
    c_sched = CrmCase.objects.create(medallion_no="1A32", marked="Scheduled")
    # Unavailable & New without driver: IN inventory & Return History, NOT in Insurance Handoff
    c_unavail = CrmCase.objects.create(medallion_no="2B14", marked="Unavailable", return_date=None)
    c_new_no_drv = CrmCase.objects.create(medallion_no="6F05", marked="New")
    # Unavailable & New WITH driver: IN inventory, Return History, AND Insurance Handoff
    c_unavail_drv = CrmCase.objects.create(
        medallion_no="5E10", marked="Unavailable", driver_hack="5410005", return_date=today
    )
    c_new_drv = CrmCase.objects.create(
        medallion_no="7G61", marked="New", contact_name="New Driver"
    )
    # Inventory & Medallion Returned: IN inventory, Return History, AND Insurance Handoff
    c_inv = CrmCase.objects.create(medallion_no="3C47", marked="Inventory", return_date=today)
    c_med_ret = CrmCase.objects.create(medallion_no="8H23", marked="Medallion Returned")
    # Medallion Returned to Owner: NOT in inventory, YES in Return History & Insurance Handoff
    c_ret_owner = CrmCase.objects.create(medallion_no="4D97", marked="Medallion Returned to Owner")

    assert c_sched.is_in_inventory is False
    assert c_sched.is_confirmed_return is False
    assert c_sched.is_insurance_handoff_candidate is False

    assert c_unavail.is_in_inventory is True
    assert c_unavail.is_confirmed_return is True
    assert c_unavail.is_insurance_handoff_candidate is False

    assert c_new_no_drv.is_in_inventory is True
    assert c_new_no_drv.is_confirmed_return is True
    assert c_new_no_drv.is_insurance_handoff_candidate is False

    assert c_unavail_drv.is_in_inventory is True
    assert c_unavail_drv.is_confirmed_return is True
    assert c_unavail_drv.is_insurance_handoff_candidate is True

    assert c_new_drv.is_in_inventory is True
    assert c_new_drv.is_confirmed_return is True
    assert c_new_drv.is_insurance_handoff_candidate is True

    assert c_inv.is_in_inventory is True
    assert c_med_ret.is_in_inventory is True
    assert c_med_ret.is_insurance_handoff_candidate is True

    assert c_ret_owner.is_in_inventory is False
    assert c_ret_owner.is_confirmed_return is True
    assert c_ret_owner.is_insurance_handoff_candidate is True

    # Opportunities: only Closed Won counts in unvalidated KPI/filter
    opp_open = CrmOpportunity.objects.create(driver_name="Open", stage="Open / Quoted")
    opp_lost = CrmOpportunity.objects.create(driver_name="Lost", stage="Closed Lost", lost_reason="Price")
    opp_won = CrmOpportunity.objects.create(driver_name="Won", stage="Closed Won", medallion_no="3C47", driver_hack="5410001")

    # build_cases_board restricts to inventory/scheduled/available/reserved; all/unvalidated fallback to inventory
    inv_board = build_cases_board(filter_mode="inventory")
    assert {r["id"] for r in inv_board["rows"]} == {
        c_unavail.pk,
        c_new_no_drv.pk,
        c_unavail_drv.pk,
        c_new_drv.pk,
        c_inv.pk,
        c_med_ret.pk,
    }
    fallback_all = build_cases_board(filter_mode="all")
    assert fallback_all["filter_mode"] == "inventory"
    assert {r["id"] for r in fallback_all["rows"]} == {r["id"] for r in inv_board["rows"]}
    fallback_unval = build_cases_board(filter_mode="unvalidated")
    assert fallback_unval["filter_mode"] == "inventory"

    # Return History includes Inventory, Medallion Returned, Medallion Returned to Owner, New, Unavailable
    ret_board = build_return_history_board(filter_mode="pending")
    assert {r["id"] for r in ret_board["rows"]} == {
        c_unavail.pk,
        c_new_no_drv.pk,
        c_unavail_drv.pk,
        c_new_drv.pk,
        c_inv.pk,
        c_med_ret.pk,
        c_ret_owner.pk,
    }

    opps_board = build_opportunities_board(filter_mode="unvalidated")
    assert opps_board["kpis"]["unvalidated_count"] == 1
    assert [r["id"] for r in opps_board["rows"]] == [opp_won.pk]

    handoff = build_insurance_handoff_board(filter_mode="all")
    handoff_case_ids = {r["id"] for r in handoff["rows"] if r["kind"] == "case"}
    assert c_unavail.pk not in handoff_case_ids
    assert c_new_no_drv.pk not in handoff_case_ids
    assert c_sched.pk not in handoff_case_ids
    assert handoff_case_ids == {
        c_unavail_drv.pk,
        c_new_drv.pk,
        c_inv.pk,
        c_med_ret.pk,
        c_ret_owner.pk,
    }

    # READ_ONLY user sees Unvalidated pill and no Validate button
    client.force_login(ro_user)
    resp_ro_opp = client.get(reverse("crm:dashboard"), {"tab": "opportunities", "filter": "all"})
    assert "Unvalidated" in resp_ro_opp.content.decode("utf-8")
    assert reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_won.pk}) not in resp_ro_opp.content.decode("utf-8")

    # CRM EDIT user sees inline Validate button on Opportunities/Cases and can toggle eligible rows
    client.force_login(edit_user)
    resp_ops_opp = client.get(reverse("crm:dashboard"), {"tab": "opportunities", "filter": "all"})
    assert reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_won.pk}) in resp_ops_opp.content.decode("utf-8")
    resp_ops_case = client.get(reverse("crm:dashboard"), {"tab": "cases", "filter": "inventory"})
    assert reverse("crm:case_toggle_validated", kwargs={"pk": c_inv.pk}) in resp_ops_case.content.decode("utf-8")

    assert client.post(reverse("crm:case_toggle_validated", kwargs={"pk": c_sched.pk})).status_code == 400
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_open.pk})).status_code == 400
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_lost.pk})).status_code == 400
    assert client.post(reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_won.pk})).status_code == 302
    opp_won.refresh_from_db()
    assert opp_won.validated is True
    assert opp_won.validated_by == edit_user

    # Moving Closed Won back to Open / Quoted clears validated
    resp_edit = client.post(
        reverse("crm:opportunity_edit", kwargs={"pk": opp_won.pk}),
        {
            "driver_hack": "5410001",
            "driver_name": "Won",
            "stage": "Open / Quoted",
            "medallion_no": "3C47",
        },
    )
    assert resp_edit.status_code == 302
    opp_won.refresh_from_db()
    assert opp_won.validated is False
    assert opp_won.validated_by is None


@pytest.mark.django_db
def test_crm_and_driver_requests_are_completely_decoupled(client, seeded_pos_mirror):
    ops_user = _make_crm_user(
        "crm_decoupled_ops",
        "Operations",
        modules={"crm": ACCESS_EDIT, "driver_requests": ACCESS_EDIT},
    )
    client.force_login(ops_user)

    # 1. Creating & editing a Closed Won opportunity creates ZERO DriverChangeRequests
    resp_won = client.post(
        reverse("crm:opportunity_create"),
        {
            "driver_hack": "5410007",
            "driver_name": "Carlos Mendoza",
            "stage": "Closed Won",
            "medallion_no": "2B14",
            "lease_type": "DOV",
            "lease_amount": "850.00",
        },
    )
    assert resp_won.status_code == 302
    opp = CrmOpportunity.objects.get(driver_hack="5410007")
    assert DriverChangeRequest.objects.count() == 0

    # 2. Creating a case and marking it returned creates ZERO DriverChangeRequests
    case_sched = CrmCase.objects.create(
        medallion_no="2B14",
        driver_hack="5410002",
        contact_name="Priya Patel",
        marked="Scheduled",
        upcoming_hack="5410007",
    )
    resp_ret = client.post(
        reverse("crm:case_mark_returned", kwargs={"pk": case_sched.pk}),
        {"next_filter": "inventory"},
    )
    assert resp_ret.status_code == 302
    assert DriverChangeRequest.objects.count() == 0

    # 3. Toggling insurance_validated in CRM creates ZERO DriverChangeRequests
    client.post(
        reverse("crm:opportunity_toggle_insurance_validated", kwargs={"pk": opp.pk}),
        {"next_tab": "insurance_handoff", "next_filter": "pending"},
    )
    client.post(
        reverse("crm:case_toggle_insurance_validated", kwargs={"pk": case_sched.pk}),
        {"next_tab": "insurance_handoff", "next_filter": "pending"},
    )
    assert DriverChangeRequest.objects.count() == 0

    # 4. No handoff links to Add/Remove Drivers appear in CRM dashboard tabs or forms
    dr_new_url = reverse("driver_requests:new")
    for tab, flt in (
        ("cases", "inventory"),
        ("cases", "scheduled"),
        ("return_history", "all"),
        ("opportunities", "all"),
        ("price_management", "all"),
        ("insurance_handoff", "all"),
    ):
        resp_tab = client.get(reverse("crm:dashboard"), {"tab": tab, "filter": flt})
        assert resp_tab.status_code == 200
        html_tab = resp_tab.content.decode("utf-8")
        assert dr_new_url not in html_tab
        assert "Queue Add Primary" not in html_tab
        assert "Queue Remove Primary" not in html_tab

    resp_case_form = client.get(reverse("crm:case_edit", kwargs={"pk": case_sched.pk}))
    assert dr_new_url not in resp_case_form.content.decode("utf-8")
    resp_opp_form = client.get(reverse("crm:opportunity_edit", kwargs={"pk": opp.pk}))
    assert dr_new_url not in resp_opp_form.content.decode("utf-8")


@pytest.mark.django_db
def test_crm_price_management_tab_details_validation_and_csv(client):
    ro_user = _make_crm_user("pm_ro", "Read-Only", modules={"crm": ACCESS_READ_ONLY})
    edit_user = _make_crm_user("pm_ops", "Operations", modules={"crm": ACCESS_EDIT})
    today = eastern_today()

    opp_won = CrmOpportunity.objects.create(
        driver_hack="5410007",
        driver_name="Carlos Mendoza",
        phone="917-555-0207",
        email="carlos@example.com",
        source="Referral",
        owner="tommy@qmltaxi.com",
        stage="Closed Won",
        close_date=today,
        medallion_no="1E60",
        lease_type="DOV",
        vehicle_year=2025,
        vehicle_model="Toyota Sienna",
        quoted_amount=Decimal("900.00"),
        lease_amount=Decimal("850.00"),
        deposit=Decimal("1000.00"),
        deposit_weekly=Decimal("100.00"),
        deposit_weeks=10,
        deposit_notes="Split over 10 weeks",
        discount_amount=Decimal("50.00"),
        discount_term="4 weeks",
        discount_notes="Intro promo discount",
        starting_days_free=3,
        starting_discount=Decimal("150.00"),
        note="Manager check promo terms",
    )
    opp_open = CrmOpportunity.objects.create(
        driver_hack="5410099",
        driver_name="Open Prospect",
        stage="Open / Quoted",
        quoted_amount=Decimal("825.00"),
    )

    board = build_price_management_board(filter_mode="pending")
    assert board["kpis"]["total_count"] == 1
    assert board["kpis"]["pending_count"] == 1
    assert board["kpis"]["validated_count"] == 0
    assert board["kpis"]["with_concessions_count"] == 1
    assert [r["id"] for r in board["rows"]] == [opp_won.pk]

    # CRM EDIT user sees full Closed Won deal details and can Validate & Undo from Price Management tab
    client.force_login(edit_user)
    resp = client.get(reverse("crm:dashboard"), {"tab": "price_management", "filter": "pending"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Carlos Mendoza" in html
    assert "Open Prospect" not in html
    assert "1E60" in html
    assert "$850.00/wk" in html
    assert "Quoted: $900.00" in html
    assert "Deposit: $1000.00" in html
    assert "$100.00/wk" in html
    assert "10 wks" in html
    assert "Split over 10 weeks" in html
    assert "-$50.00" in html
    assert "(4 weeks)" in html
    assert "Intro promo discount" in html
    assert "3 starting days free" in html
    assert "Starting Disc: $150.00" in html
    assert "Manager check promo terms" in html

    # Validate redirects back to price_management tab with filter & q preserved
    resp_val = client.post(
        reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_won.pk}),
        {"next_tab": "price_management", "next_filter": "pending", "next_q": "1E60"},
    )
    assert resp_val.status_code == 302
    assert "tab=price_management" in resp_val.url
    assert "filter=pending" in resp_val.url
    assert "q=1E60" in resp_val.url

    opp_won.refresh_from_db()
    assert opp_won.validated is True
    assert opp_won.validated_by == edit_user
    assert opp_won.validated_at is not None

    # Validated filter shows validated stamp
    resp_v = client.get(reverse("crm:dashboard"), {"tab": "price_management", "filter": "validated"})
    assert resp_v.status_code == 200
    html_v = resp_v.content.decode("utf-8")
    assert "Carlos Mendoza" in html_v
    assert "by pm_ops" in html_v
    assert "Undo Validate" in html_v

    # Search & sort work cleanly
    resp_search = client.get(
        reverse("crm:dashboard"),
        {"tab": "price_management", "filter": "all", "q": "Intro promo", "sort": "lease_amount", "dir": "desc"},
    )
    assert resp_search.status_code == 200
    assert "Carlos Mendoza" in resp_search.content.decode("utf-8")

    # CSV export includes all Price Management fields
    resp_csv = client.get(reverse("crm:export"), {"tab": "price_management", "filter": "all"})
    assert resp_csv.status_code == 200
    csv_text = resp_csv.content.decode("utf-8")
    assert "Security Deposit" in csv_text
    assert "Starting Days Free" in csv_text
    assert "Split over 10 weeks" in csv_text
    assert "Intro promo discount" in csv_text
    assert "pm_ops" in csv_text

    # READ_ONLY user cannot toggle validation
    client.force_login(ro_user)
    assert client.post(
        reverse("crm:opportunity_toggle_validated", kwargs={"pk": opp_won.pk}),
        {"next_tab": "price_management"},
    ).status_code == 403


@pytest.mark.django_db
def test_crm_return_history_tab_details_validation_and_csv(client):
    ro_user = _make_crm_user("rh_ro", "Read-Only", modules={"crm": ACCESS_READ_ONLY})
    edit_user = _make_crm_user("rh_ops", "Operations", modules={"crm": ACCESS_EDIT})
    today = eastern_today()

    # Pure Scheduled case with no return_date must NOT appear in Return History
    CrmCase.objects.create(
        medallion_no="9Z99",
        driver_hack="5499999",
        contact_name="Scheduled Only Driver",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=3),
    )

    ret_case = CrmCase.objects.create(
        medallion_no="3C47",
        driver_hack="5410003",
        contact_name="David Mensah",
        scheduled_return_date=today - timedelta(days=6),
        return_date=today - timedelta(days=5),
        return_reason="Switch",
        vehicle_year=2024,
        vehicle_model="Toyota RAV4",
        marked="Inventory",
        upcoming_status="Reserved",
        upcoming_hack="5410077",
        lease_date=today - timedelta(days=1),
        owner="renu@qmltaxi.com",
        note="Returned clean with spare key",
    )

    board = build_return_history_board(filter_mode="pending", as_of=today)
    assert board["kpis"]["total_count"] == 1
    assert board["kpis"]["pending_count"] == 1
    assert board["kpis"]["validated_count"] == 0
    assert board["kpis"]["avg_days_in_inventory"] == 4
    assert [r["id"] for r in board["rows"]] == [ret_case.pk]

    client.force_login(edit_user)
    resp = client.get(reverse("crm:dashboard"), {"tab": "return_history", "filter": "pending"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "David Mensah" in html
    assert "Scheduled Only Driver" not in html
    assert "3C47" in html
    assert "2024 Toyota RAV4" in html
    assert "Switch" in html
    assert "4d in inv" in html
    assert "Next Hack: 5410077" in html
    assert "Returned clean with spare key" in html

    # Validate redirects back to return_history tab with filter & q preserved
    resp_val = client.post(
        reverse("crm:case_toggle_validated", kwargs={"pk": ret_case.pk}),
        {"next_tab": "return_history", "next_filter": "pending", "next_q": "3C47"},
    )
    assert resp_val.status_code == 302
    assert "tab=return_history" in resp_val.url
    assert "filter=pending" in resp_val.url
    assert "q=3C47" in resp_val.url

    ret_case.refresh_from_db()
    assert ret_case.validated is True
    assert ret_case.validated_by == edit_user
    assert ret_case.validated_at is not None

    resp_v = client.get(reverse("crm:dashboard"), {"tab": "return_history", "filter": "validated"})
    assert resp_v.status_code == 200
    html_v = resp_v.content.decode("utf-8")
    assert "David Mensah" in html_v
    assert "by rh_ops" in html_v
    assert "Undo Validate" in html_v

    # Search & sort work cleanly
    resp_search = client.get(
        reverse("crm:dashboard"),
        {"tab": "return_history", "filter": "all", "q": "spare key", "sort": "return_date", "dir": "desc"},
    )
    assert resp_search.status_code == 200
    assert "David Mensah" in resp_search.content.decode("utf-8")

    # CSV export includes Return History details & audit trail
    resp_csv = client.get(reverse("crm:export"), {"tab": "return_history", "filter": "all"})
    assert resp_csv.status_code == 200
    csv_text = resp_csv.content.decode("utf-8")
    assert "Actual Return Date" in csv_text
    assert "Returned clean with spare key" in csv_text
    assert "rh_ops" in csv_text

    # READ_ONLY user cannot toggle validation
    client.force_login(ro_user)
    assert client.post(
        reverse("crm:case_toggle_validated", kwargs={"pk": ret_case.pk}),
        {"next_tab": "return_history"},
    ).status_code == 403


@pytest.mark.django_db
def test_crm_cases_subtabs_auto_sort_ins_badge_removal_and_form_safeguard(client):
    edit_user = _make_crm_user("crm_subtabs", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)
    today = eastern_today()

    # Create In Inventory cases across group types with varied days_in_inventory & None
    c_inv_10 = CrmCase.objects.create(
        medallion_no="1A32",
        marked="Inventory",
        return_date=today - timedelta(days=10),
        upcoming_status="Available",
    )
    c_inv_5 = CrmCase.objects.create(
        medallion_no="1B99",
        marked="Inventory",
        return_date=today - timedelta(days=5),
        upcoming_status="Available",
    )
    c_unavail_1 = CrmCase.objects.create(
        medallion_no="2A11",
        marked="Unavailable",
        return_date=today - timedelta(days=1),
        upcoming_status="Available",
    )
    c_inv_2 = CrmCase.objects.create(
        medallion_no="2B14",
        marked="Medallion Returned",
        return_date=today - timedelta(days=2),
        upcoming_status="Reserved",
    )
    c_inv_none = CrmCase.objects.create(
        medallion_no="3C47",
        marked="New",
        return_date=None,
        upcoming_status="Available",
    )
    # Medallion Returned to Owner should NOT appear in In Inventory
    CrmCase.objects.create(
        medallion_no="4D88",
        marked="Medallion Returned to Owner",
        upcoming_status="Available",
    )

    # Create Scheduled cases with varied scheduled_return_date & None
    c_sched_late = CrmCase.objects.create(
        medallion_no="5E19",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=5),
    )
    c_sched_soon = CrmCase.objects.create(
        medallion_no="6F05",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=1),
    )
    c_sched_none = CrmCase.objects.create(
        medallion_no="7G61",
        marked="Scheduled",
        scheduled_return_date=None,
    )

    # Closed Won opp for Price Management / Opportunities Ins-badge check
    CrmOpportunity.objects.create(
        driver_hack="5410007",
        driver_name="Carlos Mendoza",
        stage="Closed Won",
        medallion_no="1A32",
        close_date=today,
    )

    # 1. Default In Inventory groups by Inventory -> Unavailable -> Medallion Returned -> New,
    # sorting ascending by days_in_inventory (min first, None last) within each group
    resp_inv = client.get(reverse("crm:dashboard"), {"tab": "cases", "filter": "inventory"})
    assert resp_inv.status_code == 200
    inv_ids = [r["id"] for r in resp_inv.context["cases_pg"]["items"]]
    assert inv_ids == [c_inv_5.pk, c_inv_10.pk, c_unavail_1.pk, c_inv_2.pk, c_inv_none.pk]
    html_inv = resp_inv.content.decode("utf-8")
    assert 'data-return-group="Inventory"' in html_inv
    assert 'data-return-group="Unavailable"' in html_inv
    assert 'data-return-group="Medallion Returned"' in html_inv
    assert "filter=inventory" in html_inv
    assert "filter=scheduled" in html_inv
    assert "filter=available" in html_inv
    assert "filter=reserved" in html_inv
    assert "filter=unvalidated" not in html_inv
    assert "filter=all" not in html_inv
    assert "Ins: OK" not in html_inv
    assert "Ins: Pending" not in html_inv

    # 2. Scheduled Returns auto-sorts ascending by scheduled_return_date (earliest first, None last)
    resp_sched = client.get(reverse("crm:dashboard"), {"tab": "cases", "filter": "scheduled"})
    assert resp_sched.status_code == 200
    sched_ids = [r["id"] for r in resp_sched.context["cases_pg"]["items"]]
    assert sched_ids == [c_sched_soon.pk, c_sched_late.pk, c_sched_none.pk]

    # 3. Ins: OK / Ins: Pending badges removed from return_history, price_management, opportunities
    for tab_name in ("return_history", "price_management", "opportunities"):
        resp_tab = client.get(reverse("crm:dashboard"), {"tab": tab_name, "filter": "all"})
        assert resp_tab.status_code == 200
        tab_html = resp_tab.content.decode("utf-8")
        assert "Ins: OK" not in tab_html
        assert "Ins: Pending" not in tab_html

    # CSV export retains Insurance Validated column
    csv_cases = client.get(reverse("crm:export"), {"tab": "cases", "filter": "inventory"}).content.decode("utf-8")
    assert "Insurance Validated" in csv_cases

    # 4. CrmCaseForm auto-switches marked="Scheduled" -> "Inventory" when return_date is provided
    form = CrmCaseForm(
        data={
            "date_added": today.isoformat(),
            "medallion_no": "9J74",
            "marked": "Scheduled",
            "return_date": today.isoformat(),
            "upcoming_status": "Available",
        }
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["marked"] == "Inventory"


@pytest.mark.django_db
def test_crm_insurance_handoff_policy_number_resolution_search_sort_and_csv(client, seeded_pos_mirror):
    edit_user = _make_crm_user("crm_ins_pol", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)
    today = eastern_today()

    # 1. 1A32 resolves from PosMedallion (active AT-889101 prioritized over inactive AT-889000)
    opp_pos = CrmOpportunity.objects.create(
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        stage="Closed Won",
        medallion_no="1A32",
        close_date=today,
    )
    # 2. 9Z01 resolves from LiabilityPolicy fallback
    LiabilityPolicy.objects.create(
        derived_policy="LP9001001",
        policy_number="LP-9001001-A",
        medallion_no="9Z01",
        is_active=True,
    )
    case_lp = CrmCase.objects.create(
        medallion_no="9Z01",
        marked="Inventory",
        return_date=today,
    )
    # 3. 9Z02 resolves from MedallionInsuranceLink fallback
    MedallionInsuranceLink.objects.create(
        medallion_no="9Z02",
        liability_policy_no="LNK-778899",
    )
    case_lnk = CrmCase.objects.create(
        medallion_no="9Z02",
        marked="Medallion Returned to Owner",
    )

    resp = client.get(reverse("crm:dashboard"), {"tab": "insurance_handoff", "filter": "pending"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Policy #" in html
    assert "AT-889101" in html
    assert "AT-889000" not in html
    assert "LP-9001001-A" in html
    assert "LNK-778899" in html

    # Search by policy # works
    resp_q = client.get(
        reverse("crm:dashboard"),
        {"tab": "insurance_handoff", "filter": "pending", "q": "LP-9001001"},
    )
    assert resp_q.status_code == 200
    assert [r["id"] for r in resp_q.context["ins_pg"]["items"]] == [case_lp.pk]

    # Sort by policy ascending works
    resp_sort = client.get(
        reverse("crm:dashboard"),
        {"tab": "insurance_handoff", "filter": "pending", "sort": "policy", "dir": "asc"},
    )
    assert resp_sort.status_code == 200
    sorted_pols = [r["policy_number"] for r in resp_sort.context["ins_pg"]["items"]]
    assert sorted_pols == ["AT-889101", "LNK-778899", "LP-9001001-A"]

    # CSV export includes Policy #
    resp_csv = client.get(reverse("crm:export"), {"tab": "insurance_handoff", "filter": "pending"})
    assert resp_csv.status_code == 200
    csv_text = resp_csv.content.decode("utf-8")
    assert "Policy #" in csv_text
    assert "AT-889101" in csv_text
    assert "LP-9001001-A" in csv_text
    assert "LNK-778899" in csv_text
    assert opp_pos.pk > 0 and case_lnk.pk > 0


@pytest.mark.django_db
def test_crm_case_edit_from_inventory_back_to_scheduled(client):
    edit_user = _make_crm_user("crm_revert", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)
    today = eastern_today()

    case = CrmCase.objects.create(
        date_added=today,
        medallion_no="8K12",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=2),
        upcoming_status="Available",
    )

    # 1. Mark returned -> transitions to Inventory with return_date/return_datetime set
    resp_ret = client.post(
        reverse("crm:case_mark_returned", kwargs={"pk": case.pk}),
        {"next_filter": "inventory"},
    )
    assert resp_ret.status_code == 302
    case.refresh_from_db()
    assert case.marked == "Inventory"
    assert case.return_date == today
    assert case.return_datetime is not None

    # Validate + insurance-validate the returned case
    client.post(reverse("crm:case_toggle_validated", kwargs={"pk": case.pk}))
    client.post(reverse("crm:case_toggle_insurance_validated", kwargs={"pk": case.pk}))
    case.refresh_from_db()
    assert case.validated is True
    assert case.insurance_validated is True

    # 2. Revert back to Scheduled via case_edit even if return_date is still in POST payload
    resp_edit = client.post(
        reverse("crm:case_edit", kwargs={"pk": case.pk}),
        {
            "date_added": today.isoformat(),
            "medallion_no": "8K12",
            "marked": "Scheduled",
            "scheduled_return_date": (today + timedelta(days=2)).isoformat(),
            "return_date": today.isoformat(),
            "upcoming_status": "Available",
        },
    )
    assert resp_edit.status_code == 302
    assert "tab=cases" in resp_edit.url
    assert "filter=scheduled" in resp_edit.url

    case.refresh_from_db()
    assert case.marked == "Scheduled"
    assert case.return_date is None
    assert case.return_datetime is None
    assert case.validated is False
    assert case.insurance_validated is False

    # 3. Attempting to revert a leased Inventory case back to Scheduled raises field error on lease_date
    leased_case = CrmCase.objects.create(
        date_added=today,
        medallion_no="8K13",
        marked="Inventory",
        return_date=today - timedelta(days=3),
        lease_date=today,
        upcoming_status="Available",
    )
    resp_leased = client.post(
        reverse("crm:case_edit", kwargs={"pk": leased_case.pk}),
        {
            "date_added": today.isoformat(),
            "medallion_no": "8K13",
            "marked": "Scheduled",
            "lease_date": today.isoformat(),
            "upcoming_status": "Available",
        },
    )
    assert resp_leased.status_code == 400
    assert "lease_date" in resp_leased.context["form"].errors
    leased_case.refresh_from_db()
    assert leased_case.marked == "Inventory"

    # 4. Editing an already-Scheduled case with return_date provided still auto-switches to Inventory
    sched_form = CrmCaseForm(
        data={
            "date_added": today.isoformat(),
            "medallion_no": "8K12",
            "marked": "Scheduled",
            "return_date": today.isoformat(),
            "upcoming_status": "Available",
        },
        instance=case,
    )
    assert sched_form.is_valid(), sched_form.errors
    assert sched_form.cleaned_data["marked"] == "Inventory"


# ============================================================================
# 11. Auto-TLC Batch Sync, No Manual TLC Buttons & Strict Prospects Filter
# ============================================================================

@pytest.mark.django_db
def test_crm_auto_tlc_batch_sync_and_no_manual_button(client, seeded_pos_mirror):
    edit_user = _make_crm_user("crm_tlc_auto", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)
    today = eastern_today()

    # Contacts: one active TLC, one expired TLC, one not found on TLC list
    c_active = CrmContact.objects.create(
        hack_license="5900001", first_name="Elena", last_name="Vega", phone="917-555-1001"
    )
    c_expired = CrmContact.objects.create(
        hack_license="5900002", first_name="Omar", last_name="Khan", phone="917-555-1002"
    )
    CrmContact.objects.create(
        hack_license="5900003", first_name="Ghost", last_name="Driver"
    )

    future_exp = (today + timedelta(days=120)).isoformat()
    past_exp = (today - timedelta(days=15)).isoformat()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [
        {
            "license_number": "5900001",
            "name": "VEGA,ELENA",
            "expiration_date": f"{future_exp}T00:00:00.000",
            "last_date_updated": "2026-12-10T00:00:00.000",
        },
        {
            "license_number": "5900002",
            "name": "KHAN,OMAR",
            "expiration_date": f"{past_exp}T00:00:00.000",
            "last_date_updated": "2026-12-10T00:00:00.000",
        },
    ]

    with patch("apps.crm.services.requests.Session.get", return_value=mock_resp) as mock_get:
        res = sync_crm_tlc_statuses(
            hacks=["5900001", "5900002", "5900003"],
            batch_size=50,
            max_batches_per_run=5,
        )
    assert mock_get.call_count == 1
    assert "$where" in mock_get.call_args.kwargs["params"]
    assert "$select" in mock_get.call_args.kwargs["params"]
    assert res["checked"] == 3
    assert res["active"] == 1
    assert res["expired"] == 1
    assert res["not_found"] == 1

    st1 = CrmTlcStatus.objects.get(hack_license="5900001")
    st2 = CrmTlcStatus.objects.get(hack_license="5900002")
    st3 = CrmTlcStatus.objects.get(hack_license="5900003")
    assert st1.status == CrmTlcStatus.Status.ACTIVE
    assert st1.expiration_date == date.fromisoformat(future_exp)
    assert st2.status == CrmTlcStatus.Status.EXPIRED
    assert st3.status == CrmTlcStatus.Status.NOT_FOUND

    c_active.refresh_from_db()
    assert c_active.tlc_expiration_date == date.fromisoformat(future_exp)
    assert c_active.tlc_last_checked_at is not None

    # API timeout/failure must NOT overwrite existing ACTIVE status
    with patch("apps.crm.services.requests.Session.get", side_effect=requests.Timeout("timeout")):
        err_res = sync_crm_tlc_statuses(hacks=["5900001"], force=True)
    assert len(err_res["errors"]) == 1
    st1.refresh_from_db()
    assert st1.status == CrmTlcStatus.Status.ACTIVE

    # No manual "Check TLC" buttons anywhere in Contacts tab or CRM forms
    contacts_html = client.get(reverse("crm:dashboard"), {"tab": "contacts"}).content.decode("utf-8")
    assert "Check TLC" not in contacts_html
    assert "crmCheckContactTlc" not in contacts_html
    for form_url in (
        reverse("crm:case_create"),
        reverse("crm:opportunity_create"),
        reverse("crm:contact_create"),
    ):
        form_html = client.get(form_url).content.decode("utf-8")
        assert "Check TLC" not in form_html

    # CrmContactForm edit works cleanly (regression check for removed _initial_marked bug)
    # and contact_create auto-checks TLC on save when uncached
    edit_resp = client.post(
        reverse("crm:contact_edit", kwargs={"pk": c_expired.pk}),
        {
            "hack_license": "5900002",
            "first_name": "Omar",
            "last_name": "Khan",
            "phone": "917-555-1002",
            "email": "omar@example.com",
            "lead_source": "Referral",
            "contact_owner": "ops",
            "notes": "Updated",
        },
    )
    assert edit_resp.status_code == 302
    c_expired.refresh_from_db()
    assert c_expired.email == "omar@example.com"

    auto_resp = MagicMock()
    auto_resp.status_code = 200
    auto_resp.json.return_value = [
        {
            "license_number": "5900099",
            "name": "SOLIS,MARIA",
            "expiration_date": f"{future_exp}T00:00:00.000",
        }
    ]
    with patch("apps.crm.services.requests.get", return_value=auto_resp):
        create_resp = client.post(
            reverse("crm:contact_create"),
            {
                "hack_license": "5900099",
                "first_name": "Maria",
                "last_name": "Solis",
                "phone": "917-555-9911",
            },
        )
    assert create_resp.status_code == 302
    assert CrmTlcStatus.objects.get(hack_license="5900099").status == CrmTlcStatus.Status.ACTIVE

    # CLI command --dry-run works cleanly
    out = StringIO()
    call_command("sync_crm_tlc_statuses", "--dry-run", stdout=out)
    assert "[DRY-RUN]" in out.getvalue()


@pytest.mark.django_db
def test_crm_prospects_strictly_tlc_active_and_not_driving_for_us(client, seeded_pos_mirror):
    edit_user = _make_crm_user("crm_prospects_user", "Operations", modules={"crm": ACCESS_EDIT})
    client.force_login(edit_user)
    today = eastern_today()
    future_exp = today + timedelta(days=90)
    past_exp = today - timedelta(days=5)

    # Seed Bekman's pos_drivers & pos_driver_lease_cards edge cases:
    # - 5410001 is active primary (status_id=0 in seeded_pos_mirror) -> Active Fleet, NOT Prospect
    # - 5490001 is former driver (status_id=2, NO lease card) -> Prospect if TLC Active!
    # - 5490002 is status_id=2 in pos_drivers BUT has active PosDriverLeaseCard -> Active Fleet, NOT Prospect!
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers
                (driver_id, first_name, last_name, hack_license, status_id, medallion_no)
            VALUES
                (9001, 'Former', 'ActiveTlc', '5490001', 2, ''),
                (9002, 'Card', 'Driver', '5490002', 2, '9Z99')
            ON CONFLICT (driver_id) DO NOTHING;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards
                (medallion_no, hack_license, driver_name, status_id)
            VALUES ('9Z99', '5490002', 'Card Driver', 0)
            ON CONFLICT DO NOTHING;
            """
        )
    seeded_pos_mirror.commit()

    # CRM Leads
    CrmContact.objects.create(hack_license="5910001", first_name="Lead", last_name="Active")
    CrmContact.objects.create(hack_license="5910002", first_name="Lead", last_name="Expired")
    CrmContact.objects.create(hack_license="5910003", first_name="Lead", last_name="NotFound")
    CrmContact.objects.create(hack_license="5910004", first_name="Lead", last_name="Pending")
    # Lead who IS currently driving (5410001)
    CrmContact.objects.create(hack_license="5410001", first_name="Marcus", last_name="Alvarez")

    # Verified TLC statuses
    CrmTlcStatus.objects.create(
        hack_license="5410001", status=CrmTlcStatus.Status.ACTIVE, expiration_date=future_exp
    )
    CrmTlcStatus.objects.create(
        hack_license="5490001", status=CrmTlcStatus.Status.ACTIVE, expiration_date=future_exp
    )
    CrmTlcStatus.objects.create(
        hack_license="5490002", status=CrmTlcStatus.Status.ACTIVE, expiration_date=future_exp
    )
    CrmTlcStatus.objects.create(
        hack_license="5910001", status=CrmTlcStatus.Status.ACTIVE, expiration_date=future_exp
    )
    CrmTlcStatus.objects.create(
        hack_license="5910002", status=CrmTlcStatus.Status.EXPIRED, expiration_date=past_exp
    )
    CrmTlcStatus.objects.create(
        hack_license="5910003", status=CrmTlcStatus.Status.NOT_FOUND
    )

    board = build_contacts_board(filter_mode="prospects", as_of=today)
    prospect_hacks = {r["hack_license"] for r in board["rows"]}

    assert prospect_hacks == {"5490001", "5910001"}
    assert board["kpis"]["crm_prospects_count"] == 2

    # 5490002 must be in active_fleet because of active PosDriverLeaseCard
    active_board = build_contacts_board(filter_mode="active_fleet", as_of=today)
    active_hacks = {r["hack_license"] for r in active_board["rows"]}
    assert "5410001" in active_hacks
    assert "5490002" in active_hacks
    assert "5490001" not in active_hacks

    # Contacts tab & CSV reflect strict Prospects & TLC Status
    html = client.get(
        reverse("crm:dashboard"), {"tab": "contacts", "filter": "prospects"}
    ).content.decode("utf-8")
    assert "5910001" in html
    assert "5490001" in html
    assert "5410001" not in html
    assert "5490002" not in html
    assert "5910002" not in html
    assert "5910003" not in html
    assert "5910004" not in html

    csv_resp = client.get(
        reverse("crm:export"), {"tab": "contacts", "filter": "prospects"}
    )
    assert csv_resp.status_code == 200
    csv_body = csv_resp.content.decode("utf-8")
    assert "TLC Status" in csv_body
    assert "5910001" in csv_body
    assert "5490002" not in csv_body


@pytest.mark.django_db
def test_crm_inventory_report_summary_email_rbac_schedule_and_idempotency(client):
    today = eastern_today()
    # Seed inventory & upcoming returns
    CrmCase.objects.create(
        medallion_no="1A10",
        vehicle_year=2024,
        vehicle_model="Toyota Sienna",
        driver_hack="5410001",
        contact_name="Driver One",
        marked="Inventory",
        return_date=today - timedelta(days=18),  # aged >=14d
        upcoming_status="Available",
    )
    CrmCase.objects.create(
        medallion_no="1A11",
        vehicle_year=2023,
        vehicle_model="Toyota Sienna",
        driver_hack="5410002",
        contact_name="Driver Two",
        marked="Inventory",
        return_date=today - timedelta(days=4),
        upcoming_status="Reserved",
        upcoming_hack="5550001",
    )
    CrmCase.objects.create(
        medallion_no="2B20",
        vehicle_year=2024,
        vehicle_model="Toyota RAV4",
        driver_hack="5410003",
        contact_name="Driver Three",
        marked="Unavailable",
        return_date=today - timedelta(days=6),
        upcoming_status="Available",
    )
    CrmCase.objects.create(
        medallion_no="3C30",
        vehicle_year=2024,
        vehicle_model="Toyota Sienna",
        driver_hack="5410004",
        contact_name="Upcoming Driver",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=3),
        return_reason="Switch",
        upcoming_status="Available",
    )
    CrmCase.objects.create(
        medallion_no="3C31",
        vehicle_year=2023,
        vehicle_model="Nissan NV200",
        driver_hack="5410005",
        contact_name="Later Driver",
        marked="Scheduled",
        scheduled_return_date=today + timedelta(days=12),
        return_reason="Vacation",
        upcoming_status="Reserved",
        upcoming_hack="5550002",
    )

    report = build_inventory_report_context(as_of=today)
    k = report["kpis"]
    assert k["in_inventory_count"] == 3
    assert k["stale_inventory_count"] == 1
    assert k["inv_available_count"] == 2
    assert k["inv_reserved_count"] == 1
    assert k["scheduled_returns_count"] == 2
    assert k["sched_due_7d_count"] == 1
    assert k["sched_available_count"] == 1
    assert k["sched_reserved_count"] == 1
    assert k["total_available_count"] == 3
    assert k["total_reserved_count"] == 2
    assert report["model_summary"][0]["model"] == "Toyota Sienna"
    assert report["model_summary"][0]["total"] == 2

    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.set_service_account_json(
        '{"type":"service_account","client_email":"sa@test.iam.gserviceaccount.com","private_key":"FAKE_KEY"}'
    )
    smtp.save()

    no_access = _make_crm_user("inv_no_access", "Operations", modules={"contracts": ACCESS_EDIT})
    ro_user = _make_crm_user("inv_ro", "Read-Only", modules={"crm": ACCESS_READ_ONLY})
    edit_user = _make_crm_user("inv_edit", "Operations", modules={"crm": ACCESS_EDIT})
    admin_user = _make_crm_user("inv_admin", "Admin", modules={"crm": ACCESS_EDIT})

    # Unauthorized blocked
    client.force_login(no_access)
    assert client.get(reverse("crm:inventory_report")).status_code == 403

    # READ_ONLY can preview, gets 403 on Send POST and 403 on Settings save
    client.force_login(ro_user)
    ro_resp = client.get(reverse("crm:inventory_report"))
    assert ro_resp.status_code == 200
    assert "Email Report Now" not in ro_resp.content.decode("utf-8")
    assert client.post(reverse("crm:inventory_report_send")).status_code == 403
    assert client.post(reverse("crm_settings:inventory_report_save")).status_code == 403

    # CRM EDIT cannot change Admin schedule settings, CAN send on demand
    client.force_login(edit_user)
    assert client.post(reverse("crm_settings:inventory_report_save")).status_code == 403

    sent_calls = []

    def _fake_gmail_send(message, **kwargs):
        sent_calls.append((message, kwargs))
        return 1

    with patch("apps.crm.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        send_resp = client.post(
            reverse("crm:inventory_report_send"),
            {
                "override_recipients": "exec@qmltaxi.com, manager@qmltaxi.com",
                "custom_intro": "Morning fleet check.",
            },
        )
    assert send_resp.status_code == 302
    assert len(sent_calls) == 1
    msg_sent, send_kw = sent_calls[0]
    assert send_kw["delegated_user"] == "kosta@qmltaxi.com"
    assert msg_sent.to == ["exec@qmltaxi.com", "manager@qmltaxi.com"]
    assert "Morning fleet check." in msg_sent.body
    html_alt = msg_sent.alternatives[0][0]
    assert "1A10" in html_alt
    assert "3C30" in html_alt
    assert CrmInventoryReportEmailLog.objects.filter(
        trigger_type="MANUAL", status="SENT"
    ).exists()
    assert AuditLog.objects.filter(module="crm", action="CRM_INVENTORY_EMAIL_SENT").exists()

    # Admin configures automated Weekdays 8:00 AM ET schedule
    client.force_login(admin_user)
    save_resp = client.post(
        reverse("crm_settings:inventory_report_save"),
        {
            "is_enabled": "on",
            "frequency": "WEEKDAYS",
            "send_day_of_week": "0",
            "send_hour_est": "8",
            "sender_email": "kosta@qmltaxi.com",
            "sender_name": "QML Fleet Inventory",
            "recipients": "exec@qmltaxi.com\nmanager@qmltaxi.com",
            "subject_template": "QML Inventory & Upcoming Returns — {date_label}",
            "custom_intro": "",
        },
    )
    assert save_resp.status_code == 302
    cfg = CrmInventoryReportEmailConfig.get_solo()
    assert cfg.is_enabled is True
    assert cfg.frequency == "WEEKDAYS"
    assert cfg.send_hour_est == 8
    assert cfg.get_recipient_list() == ["exec@qmltaxi.com", "manager@qmltaxi.com"]

    # Schedule evaluation in America/New_York
    # Saturday Dec 19, 2026 09:00 AM ET -> skipped (weekend)
    sat_dt = datetime(2026, 12, 19, 9, 0, tzinfo=EASTERN_TZ)
    assert run_scheduled_crm_inventory_email(now=sat_dt)["status"] == "SKIPPED"

    # Monday Dec 21, 2026 07:30 AM ET -> skipped (before 8:00 AM)
    mon_early = datetime(2026, 12, 21, 7, 30, tzinfo=EASTERN_TZ)
    assert run_scheduled_crm_inventory_email(now=mon_early)["status"] == "SKIPPED"

    # Monday Dec 21, 2026 08:05 AM ET -> SENT once, second run same day -> SKIPPED
    mon_due = datetime(2026, 12, 21, 8, 5, tzinfo=EASTERN_TZ)
    with patch("apps.crm.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        auto_res = run_scheduled_crm_inventory_email(now=mon_due)
        dup_res = run_scheduled_crm_inventory_email(now=mon_due)
    assert auto_res["status"] == "SENT"
    assert dup_res["status"] == "SKIPPED"
    assert len(sent_calls) == 2

    # Management command --dry-run works cleanly
    cmd_out = StringIO()
    call_command("send_crm_inventory_report", "--dry-run", "--force", stdout=cmd_out)
    assert "[DRY-RUN]" in cmd_out.getvalue()


@pytest.mark.django_db
def test_sync_crm_tlc_statuses_bulk_upsert_query_ceiling_and_no_cache_flood(
    django_assert_max_num_queries,
):
    from django.core.cache import cache

    today = eastern_today()
    future_exp = (today + timedelta(days=150)).isoformat()
    past_exp = (today - timedelta(days=10)).isoformat()

    hacks = [f"595{i:04d}" for i in range(60)]
    CrmContact.objects.bulk_create(
        [CrmContact(hack_license=hk, first_name=f"Driver{i}", last_name="Test") for i, hk in enumerate(hacks)]
    )
    for hk in hacks:
        cache.delete(f"fleet2:crm:tlc:{hk}")

    # Pre-seed settings so singleton lookup doesn't add create noise inside query assertion
    CrmSettings.get_solo()

    payload_rows = []
    for i, hk in enumerate(hacks):
        if i < 40:
            payload_rows.append(
                {
                    "license_number": hk,
                    "name": f"TEST,DRIVER{i}",
                    "expiration_date": f"{future_exp}T00:00:00.000",
                    "last_updated_date": "2026-12-10T00:00:00.000",
                }
            )
        elif i < 50:
            payload_rows.append(
                {
                    "license_number": hk,
                    "name": f"TEST,DRIVER{i}",
                    "expiration_date": f"{past_exp}T00:00:00.000",
                    "last_updated_date": "2026-12-10T00:00:00.000",
                }
            )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = payload_rows

    # 60 hacks bulk-upserted in <= 12 SQL queries total (zero N+1!)
    with patch("apps.crm.services.requests.Session.get", return_value=mock_resp):
        with django_assert_max_num_queries(12):
            res = sync_crm_tlc_statuses(
                hacks=hacks,
                batch_size=200,
                workers=1,
            )

    assert res["checked"] == 60
    assert res["active"] == 40
    assert res["expired"] == 10
    assert res["not_found"] == 10
    assert res["changed"] == 60

    # Zero FileBasedCache flooding from batch sync
    assert cache.get(f"fleet2:crm:tlc:{hacks[0]}") is None

    # lookup_tlc_license() hits fresh CrmTlcStatus DB cache with 0 HTTP calls!
    with patch("apps.crm.services.requests.get") as mock_single_get:
        res_active = lookup_tlc_license(hacks[0])
        res_not_found = lookup_tlc_license(hacks[55])
    assert mock_single_get.call_count == 0
    assert res_active["found"] is True
    assert res_active["active"] is True
    assert res_active["expiration_date"] == future_exp
    assert res_not_found["found"] is False
    assert res_not_found["active"] is False

    # HTTP 429 circuit breaker stops remaining batches immediately without overwriting ACTIVE rows
    rate_limit_resp = MagicMock()
    rate_limit_resp.status_code = 429
    with patch("apps.crm.services.requests.Session.get", return_value=rate_limit_resp) as mock_rl:
        rl_res = sync_crm_tlc_statuses(
            hacks=hacks,
            batch_size=20,
            max_batches_per_run=5,
            workers=1,
            force=True,
        )
    assert mock_rl.call_count == 1
    assert rl_res["checked"] == 0
    assert rl_res["remaining"] == 60
    assert any("429" in e for e in rl_res["errors"])
    assert CrmTlcStatus.objects.get(hack_license=hacks[0]).status == CrmTlcStatus.Status.ACTIVE
