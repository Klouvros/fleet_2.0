"""
Tests for:
1. Pre-transition Superuser Purges (Hack Ups, CRM, Insurance & Surcharges + CLI command).
2. Hereford Workers' Comp Due Update & Semi-Monthly Batch Invoice Planner + Formatted XLSX Export.
"""

from datetime import date
from decimal import Decimal
import io

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from openpyxl import load_workbook
import pytest

from apps.core.models import (
    AuditLog,
    StaffModuleAccess,
)
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmDropdownOption,
    CrmOpportunity,
    CrmSettings,
    CrmTlcStatus,
)
from apps.hack_ups.models import HackUpSettings, HackUpVehicle, VehicleModel
from apps.insurance.importers import import_hereford_statement
from apps.insurance.models import (
    AccidentRecord,
    DdcComplianceItem,
    DriverWatchListEntry,
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    NotApprovedDriver,
    SurchargeReason,
    WcPaymentBatch,
    WorkersCompDueItem,
    WorkersCompPolicy,
)
from apps.insurance.services import compute_wc_summary
from apps.insurance.wc_batches import (
    build_wc_batch_invoice_xlsx,
    generate_semi_monthly_pay_dates,
    next_semi_monthly_date,
    plan_wc_due_batches,
    rebuild_draft_wc_batches,
)

User = get_user_model()


def _make_user(username: str, *, superuser: bool = False, finance: bool = False, modules: dict | None = None):
    if superuser:
        user = User.objects.create_superuser(username, f"{username}@qml.test", "StrongPass#2026!")
        user.user_type = User.UserType.STAFF
        user.has_finance_access = True
        user.save(update_fields=["user_type", "has_finance_access"])
        return user
    group, _ = Group.objects.get_or_create(name="Operations")
    user = User.objects.create_user(
        username=username,
        email=f"{username}@qml.test",
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        has_finance_access=finance,
    )
    user.groups.add(group)
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=mod_key,
            defaults={"access_level": level},
        )
    return user


# ============================================================================
# 1. Pre-Transition Purges (UI + RBAC + CLI)
# ============================================================================

@pytest.mark.django_db
def test_hack_ups_purge_superuser_only_and_preserves_catalog(client):
    VehicleModel.objects.get_or_create(name="SIENNA")
    HackUpSettings.get_solo()
    HackUpVehicle.objects.create(medallion_no="4F28", vehicle_model="SIENNA")

    ops_user = _make_user("hu_ops_purge", modules={"hack_ups": ACCESS_EDIT})
    client.force_login(ops_user)
    assert client.post(reverse("hack_ups:purge_data"), {"confirm_phrase": "PURGE"}).status_code == 403
    assert HackUpVehicle.objects.count() == 1

    su = _make_user("hu_su_purge", superuser=True)
    client.force_login(su)
    # Wrong phrase rejected
    resp_bad = client.post(reverse("hack_ups:purge_data"), {"confirm_phrase": "NOPE"})
    assert resp_bad.status_code == 302
    assert HackUpVehicle.objects.count() == 1

    # Exact PURGE succeeds while preserving VehicleModel & HackUpSettings
    resp_ok = client.post(reverse("hack_ups:purge_data"), {"confirm_phrase": "PURGE"})
    assert resp_ok.status_code == 302
    assert HackUpVehicle.objects.count() == 0
    assert VehicleModel.objects.filter(name="SIENNA").exists()
    assert HackUpSettings.objects.filter(pk=1).exists()
    assert AuditLog.objects.filter(module="hack_ups", action="HACK_UPS_DATA_PURGED").exists()


@pytest.mark.django_db
def test_crm_purge_preserves_settings_dropdowns_and_default_tlc_cache(client):
    CrmSettings.get_solo()
    CrmDropdownOption.objects.get_or_create(category="LEASE_TYPE", label="DOV")
    CrmCase.objects.create(medallion_no="4F28", marked="Inventory")
    CrmOpportunity.objects.create(driver_hack="5551234", driver_name="Test Driver")
    CrmContact.objects.create(hack_license="5551234", first_name="Test")
    CrmTlcStatus.objects.create(hack_license="5551234", status=CrmTlcStatus.Status.ACTIVE)

    non_su = _make_user("crm_non_su", modules={"crm": ACCESS_EDIT})
    client.force_login(non_su)
    assert client.post(reverse("crm:purge_data"), {"confirm_phrase": "PURGE"}).status_code == 403

    su = _make_user("crm_su_purge", superuser=True)
    client.force_login(su)
    resp = client.post(reverse("crm:purge_data"), {"confirm_phrase": "PURGE"})
    assert resp.status_code == 302
    assert CrmCase.objects.count() == 0
    assert CrmOpportunity.objects.count() == 0
    assert CrmContact.objects.count() == 0
    assert CrmTlcStatus.objects.count() == 1  # Preserved by default
    assert CrmDropdownOption.objects.filter(category="LEASE_TYPE", label="DOV").exists()
    assert AuditLog.objects.filter(module="crm", action="CRM_DATA_PURGED").exists()

    # Optional clear_tlc_cache=1 clears TLC cache too
    resp2 = client.post(
        reverse("crm:purge_data"),
        {"confirm_phrase": "PURGE", "clear_tlc_cache": "1"},
    )
    assert resp2.status_code == 302
    assert CrmTlcStatus.objects.count() == 0


@pytest.mark.django_db
def test_insurance_purge_and_cli_command(client):
    cfg = InsuranceSettings.get_solo()
    cfg.broker_commission_pct = Decimal("9.50")
    cfg.save()

    LiabilityPolicy.objects.create(
        derived_policy="CA20260001",
        policy_number="CA20260001-01",
        medallion_no="4F28",
        annual_premium=Decimal("10000.00"),
    )
    WorkersCompPolicy.objects.create(
        policy_number="210WC15582",
        insured_name="KAITOULA LLC",
        annual_premium=Decimal("3364.00"),
    )
    MedallionInsuranceLink.objects.create(
        medallion_no="4F28",
        wc_policy_no="210WC15582",
        wc_exempt_approved=True,
        staff_notes="Keep if preserve_exemptions",
    )
    MedallionInsuranceLink.objects.create(medallion_no="7D64", wc_policy_no="214WC18075")
    MedallionSurcharge.objects.create(medallion_no="4F28", weekly_amount=Decimal("50.00"))
    SurchargeReason.objects.create(medallion_no="4F28", reason_label="Probation")
    DdcComplianceItem.objects.create(driver_name="John Doe")
    NotApprovedDriver.objects.create(driver_hack="5999001", driver_name="Declined")
    DriverWatchListEntry.objects.create(driver_hack="5999002", driver_name="Watched")
    AccidentRecord.objects.create(
        external_key="BEK-1",
        accident_datetime="2026-10-01T12:00:00Z",
        accident_date=date(2026, 10, 1),
        medallion_no="4F28",
        source=AccidentRecord.Source.BEKMANS,
    )
    AccidentRecord.objects.create(
        external_key="WB-1",
        accident_datetime="2026-10-02T12:00:00Z",
        accident_date=date(2026, 10, 2),
        medallion_no="4F28",
        source=AccidentRecord.Source.WORKBOOK,
    )

    # Non-superuser Finance user blocked with 403
    fin_user = _make_user("fin_non_su", finance=True, modules={"insurance_finance": ACCESS_EDIT})
    client.force_login(fin_user)
    assert client.post(reverse("insurance:purge_data"), {"confirm_phrase": "PURGE"}).status_code == 403

    # CLI dry-run deletes 0 rows
    out = io.StringIO()
    call_command("purge_module_data", "--modules", "insurance", stdout=out)
    assert "[DRY-RUN]" in out.getvalue()
    assert LiabilityPolicy.objects.count() == 1

    # CLI --commit without --yes raises CommandError
    with pytest.raises(CommandError):
        call_command("purge_module_data", "--modules", "insurance", "--commit")

    # Superuser UI purge with preserve_exemptions + preserve_bekmans_accidents
    su = _make_user("ins_su_purge", superuser=True)
    client.force_login(su)
    resp = client.post(
        reverse("insurance:purge_data"),
        {
            "confirm_phrase": "PURGE",
            "preserve_exemptions": "1",
            "preserve_bekmans_accidents": "1",
        },
    )
    assert resp.status_code == 302
    assert LiabilityPolicy.objects.count() == 0
    assert WorkersCompPolicy.objects.count() == 0
    assert MedallionSurcharge.objects.count() == 0
    assert SurchargeReason.objects.count() == 0
    assert DdcComplianceItem.objects.count() == 0
    assert NotApprovedDriver.objects.count() == 0
    assert DriverWatchListEntry.objects.count() == 0
    assert AccidentRecord.objects.count() == 1
    assert AccidentRecord.objects.first().source == AccidentRecord.Source.BEKMANS
    # Preserved exempted link had policy strings cleared while keeping exemption & staff_notes
    assert MedallionInsuranceLink.objects.count() == 1
    kept_link = MedallionInsuranceLink.objects.get(medallion_no="4F28")
    assert kept_link.wc_exempt_approved is True
    assert kept_link.wc_policy_no == ""
    # InsuranceSettings preserved
    cfg.refresh_from_db()
    assert cfg.broker_commission_pct == Decimal("9.50")

    # CLI --commit --yes full wipe clears everything remaining
    call_command("purge_module_data", "--modules", "insurance", "--commit", "--yes", stdout=io.StringIO())
    assert MedallionInsuranceLink.objects.count() == 0
    assert AccidentRecord.objects.count() == 0


# ============================================================================
# 2. Hereford WC Due Update, Audit Parity, Batch Planner & XLSX Export
# ============================================================================

@pytest.mark.django_db
def test_hereford_wc_due_upload_updates_policies_excludes_septu_and_batches(client):
    # Pre-existing paid-in-full WC policy NOT in the Hereford Due file (must remain active!)
    WorkersCompPolicy.objects.create(
        policy_number="200WC99999",
        insured_name="PAID IN FULL CAB CORP",
        annual_premium=Decimal("4000.00"),
        is_active=True,
    )
    # Pre-existing Elenitsa policy at prior year's $405,432 premium
    WorkersCompPolicy.objects.create(
        policy_number="203WC09583",
        insured_name="ELENITSA SERVICE INC.",
        managing_co="EXOWN",
        effective_date=date(2026, 1, 9),
        annual_premium=Decimal("405432.00"),
        payment_schedule_mode=WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY,
        fixed_payment_amount=Decimal("10000.00"),
        is_active=True,
    )
    # Medallion link using scientific-notation-vulnerable medallion 1E25
    MedallionInsuranceLink.objects.create(medallion_no="1E25", wc_policy_no="220WC21348")
    MedallionInsuranceLink.objects.create(medallion_no="4F28", wc_policy_no="210WC15582")

    # Realistic Hereford QBroker_AsOf_DueAmt CSV mirroring the attached spreadsheet
    csv_payload = "\n".join(
        [
            "BROKER,ManagCo,POLICY,EFF_Date,INSURED_NAME,PAY_PLAN,POL_ANNUAL,PAID_AMT,ASOF_DUE_AMT,PolTotalDue,CAN_DATE,CAN_REASON,CAN_PEND,LastInst_DueDt,NextInst_DueDt,ASOF_DATE",
            # Duplicate Elenitsa: prior year ($0 due) + renewal year ($545,781, $89,156.20 due)
            "QML01,EXOWN,203WC09583,01/09/26,ELENITSA SERVICE INC.,09,405432.00,-609153.27,0.00,-203721.27,,,,02/09/26,,01/31/2027",
            "QML01,EXOWN,203WC09583,01/09/27,ELENITSA SERVICE INC.,09,545781.00,-20000.00,89156.20,525781.00,,,,01/09/27,02/09/27,01/31/2027",
            # Overdue / ASAP item (eff 12/20/26, paid 0 -> due 12/5/26)
            "QML01,QUEEN,210WC15582,12/20/26,KAITOULA LLC,03,3364.00,0.00,1345.60,3364.00,,,,12/20/26,03/20/27,01/31/2027",
            # Future renewal items with matched medallion 1E25 and unmatched non-QML policy
            "QML01,QUEEN,220WC21348,01/03/27,JAG LEGACY LLC,03,2003.00,0.00,801.20,2003.00,,,,01/03/27,04/03/27,01/31/2027",
            "QML01,QUEEN,209WC14272,01/08/27,HEMLOCK CAB CORP.,03,6468.00,0.00,2587.20,6468.00,,,,01/08/27,04/08/27,01/31/2027",
            "QML01,QUEEN,221WC21952,05/21/26,MURRAY ZAINTZ,03,2091.00,-1463.70,627.30,627.30,,,,11/17/26,,01/31/2027",
            # Zero-due policy (should update WorkersCompPolicy but NOT pollute open WC due queue)
            "QML01,QUEEN,226WC26604,11/12/26,PAPOU CAB LLC,03,2097.00,-875.60,0.00,1221.40,,,,11/12/26,02/10/27,01/31/2027",
            # Non-QML SEPTU policy (must be excluded from active batches & NOT added as active QML WC policy)
            "QML01,SEPTU,223WC24711,09/20/26,BANTA TAXI 5 LLC,03,5738.00,-2295.20,1721.40,3442.80,,,,12/19/26,03/19/27,01/31/2027",
        ]
    ).encode("utf-8")

    # Configure small target cap ($2,000) to force 2 scheduled semi-monthly batches
    cfg = InsuranceSettings.get_solo()
    cfg.wc_batch_target_override = Decimal("2000.00")
    cfg.save()

    preview = import_hereford_statement(
        csv_payload,
        "QBroker_AsOf_DueAmt.csv",
        statement_type="auto",
        dry_run=True,
    )
    assert preview["statement_type"] == "wc_due"
    assert preview["zero_due_skipped_count"] == 2  # Elenitsa '26 + Papou $0
    assert preview["policies_updated_count"] >= 1
    assert preview["batch_plan"]["fixed_weekly_count"] == 1
    assert preview["batch_plan"]["excluded_count"] == 1  # SEPTU

    # Commit statement
    res = import_hereford_statement(
        csv_payload,
        "QBroker_AsOf_DueAmt.csv",
        statement_type="auto",
        dry_run=False,
    )
    assert res["dry_run"] is False

    # 1. Elenitsa updated to 2027 renewal $545,781.00 (not overwritten by 2026 $405,432)
    elenitsa = WorkersCompPolicy.objects.get(policy_number="203WC09583")
    assert elenitsa.annual_premium == Decimal("545781.00")
    assert elenitsa.effective_date == date(2027, 1, 9)
    assert elenitsa.managing_co == "EXOWN"

    # 2. Paid-in-full policy omitted from due report stays active; SEPTU is NOT added as active QML policy
    assert WorkersCompPolicy.objects.get(policy_number="200WC99999").is_active is True
    assert not WorkersCompPolicy.objects.filter(policy_number="223WC24711").exists()
    # Zero-due QML policy still synced to WorkersCompPolicy
    assert WorkersCompPolicy.objects.get(policy_number="226WC26604").annual_premium == Decimal("2097.00")

    # 3. Medallion auto-resolution & ManagCo captured cleanly
    jag = WorkersCompDueItem.objects.get(policy_number="220WC21348")
    assert jag.medallion_no == "1E25"
    assert jag.managing_co == "QUEEN"
    assert jag.medallion_match_source == WorkersCompDueItem.MedallionMatchSource.LINK_POLICY

    hemlock = WorkersCompDueItem.objects.get(policy_number="209WC14272")
    assert hemlock.medallion_no == ""  # Unmatched medallion flagged for assignment or removal

    septu = WorkersCompDueItem.objects.get(policy_number="223WC24711")
    assert septu.is_excluded is True
    assert "SEPTU" in septu.excluded_reason

    # 4. Exact formula parity on MURRAY ZAINTZ (5/21/26, -1463.70 / 2091 * -365 = 255.5 -> floor 255 - 15 = 240 -> 1/16/2027)
    murray = WorkersCompDueItem.objects.get(policy_number="221WC21952")
    assert murray.get_computed_due_date(as_of=date(2026, 12, 23)) == date(2027, 1, 16)
    # Exact formula parity on KAITOULA (12/20/26 <= 12/23/26, paid 0 -> 12/5/2026)
    kaitoula = WorkersCompDueItem.objects.get(policy_number="210WC15582")
    assert kaitoula.get_computed_due_date(as_of=date(2026, 12, 23)) == date(2026, 12, 5)
    # Exact formula parity on JAG LEGACY (1/3/27 > 12/23/26 -> 1/2/2027)
    assert jag.get_computed_due_date(as_of=date(2026, 12, 23)) == date(2027, 1, 2)

    # 5. Semi-monthly pay dates match 12/31/2026 -> 1/15/2027 -> 1/31/2027
    assert next_semi_monthly_date(date(2026, 12, 23)) == date(2026, 12, 31)
    assert generate_semi_monthly_pay_dates(date(2026, 12, 31), 3) == [
        date(2026, 12, 31),
        date(2027, 1, 15),
        date(2027, 1, 31),
    ]

    # 6. Finance UI + RBAC (READ_ONLY blocked with 403, EDIT succeeds)
    ro_fin = _make_user("wc_ro_fin", finance=True, modules={"insurance_finance": ACCESS_READ_ONLY})
    client.force_login(ro_fin)
    assert client.get(reverse("insurance:finance_dashboard") + "?tab=wc&sub=due").status_code == 200
    assert client.post(reverse("insurance:wc_batches_rebuild"), {"target_amount": "25000"}).status_code == 403
    assert client.post(reverse("insurance:wc_due_item_exclude", kwargs={"pk": hemlock.pk})).status_code == 403

    edit_fin = _make_user("wc_edit_fin", finance=True, modules={"insurance_finance": ACCESS_EDIT})
    client.force_login(edit_fin)

    # Inline assign medallion + save WC link for newly opened QML policy
    upd_resp = client.post(
        reverse("insurance:wc_due_item_update", kwargs={"pk": hemlock.pk}),
        {"medallion_no": "7L32", "save_medallion_link": "1"},
    )
    assert upd_resp.status_code == 302
    hemlock.refresh_from_db()
    assert hemlock.medallion_no == "7L32"
    assert MedallionInsuranceLink.objects.get(medallion_no="7L32").wc_policy_no == "209WC14272"

    # Manual remove ("Ignore" -> marks policy EXCLUDED permanently) & Restore
    excl_resp = client.post(
        reverse("insurance:wc_due_item_exclude", kwargs={"pk": murray.pk}),
        {"always_exclude_policy": "1"},
    )
    assert excl_resp.status_code == 302
    murray.refresh_from_db()
    assert murray.is_excluded is True
    assert (
        WorkersCompPolicy.objects.get(policy_number="221WC21952").payment_schedule_mode
        == WorkersCompPolicy.PaymentScheduleMode.EXCLUDED
    )
    rest_resp = client.post(reverse("insurance:wc_due_item_restore", kwargs={"pk": murray.pk}))
    assert rest_resp.status_code == 302
    murray.refresh_from_db()
    assert murray.is_excluded is False

    # 7. Export formatted Batch Invoice XLSX & verify @ text format on 1E25 medallion
    xlsx_resp = client.get(reverse("insurance:export_wc_batch_xlsx"))
    assert xlsx_resp.status_code == 200
    assert "spreadsheetml" in xlsx_resp["Content-Type"]
    wb = load_workbook(io.BytesIO(xlsx_resp.content), data_only=False)
    assert wb.sheetnames == [
        "Batch Invoice Schedule",
        "Fixed Weekly Schedule",
        "Deferred - Next Cycle",
        "Excluded & Non-QML",
    ]
    ws1 = wb["Batch Invoice Schedule"]
    found_1e25 = False
    for r_idx in range(2, ws1.max_row + 1):
        if ws1.cell(row=r_idx, column=3).value == "220WC21348":
            med_cell = ws1.cell(row=r_idx, column=17)
            due_cell = ws1.cell(row=r_idx, column=18)
            assert med_cell.value == "1E25"
            assert med_cell.number_format == "@"
            assert str(due_cell.value).startswith("=IF(")
            found_1e25 = True
    assert found_1e25 is True

    # 8. 1-Click Mark Batch Paid resolves items & preserves PAID batch across rebuild
    sched_batch = WcPaymentBatch.objects.filter(
        batch_type=WcPaymentBatch.BatchType.SCHEDULED,
        status=WcPaymentBatch.Status.DRAFT,
    ).first()
    assert sched_batch is not None
    paid_resp = client.post(reverse("insurance:wc_batch_mark_paid", kwargs={"pk": sched_batch.pk}))
    assert paid_resp.status_code == 302
    sched_batch.refresh_from_db()
    assert sched_batch.status == WcPaymentBatch.Status.PAID
    assert sched_batch.items.filter(is_resolved=False).count() == 0

    rebuild_draft_wc_batches()
    assert WcPaymentBatch.objects.filter(pk=sched_batch.pk, status=WcPaymentBatch.Status.PAID).exists()


@pytest.mark.django_db
def test_wc_two_batch_plus_minus_5_pct_math_and_elenitsa_exclusion():
    """
    Verify exact user math:
      - Elenitsa ($545,781) is excluded from Pool Annual even if its DB mode wasn't manually set
      - Pool Annual = ($1,199,156 - $545,781) = $653,375 -> / 24 = $27,223.96/batch (±5%: $25,863-$28,585)
      - Planner emits strictly 2 scheduled semi-monthly batches (both within ±5% of target)
        + optional ASAP batch + Deferred / Next Cycle for later-due overflow
    """
    # Seed Elenitsa ($545,781) intentionally with SEMI_MONTHLY_POOL to prove safety net excludes it
    WorkersCompPolicy.objects.create(
        policy_number="203WC09583",
        insured_name="ELENITSA SERVICE INC.",
        managing_co="EXOWN",
        annual_premium=Decimal("545781.00"),
        payment_schedule_mode=WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL,
        is_active=True,
    )
    # Seed non-Elenitsa active pool policies summing to exactly $653,375.00
    # (Total Active WC = $1,199,156.00)
    WorkersCompPolicy.objects.create(
        policy_number="200WC10000",
        insured_name="QML POOL MASTER",
        managing_co="QUEEN",
        annual_premium=Decimal("653375.00"),
        payment_schedule_mode=WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL,
        is_active=True,
    )
    cfg = InsuranceSettings.get_solo()
    cfg.wc_batch_target_override = None
    cfg.wc_annual_payment_splits = 24
    cfg.save()

    # Build 1 ASAP overdue item + 70 future pool items (~$1,100 each = $77,000 total) + Elenitsa
    as_of = date(2026, 12, 23)
    WorkersCompDueItem.objects.create(
        policy_number="203WC09583",
        managing_co="EXOWN",
        insured_name="ELENITSA SERVICE INC.",
        eff_date=date(2027, 1, 9),
        pol_annual=Decimal("545781.00"),
        paid_amt=Decimal("-20000.00"),
        asof_due_amt=Decimal("89156.20"),
        pol_total_due=Decimal("525781.00"),
    )
    WorkersCompDueItem.objects.create(
        policy_number="210WC15582",
        managing_co="QUEEN",
        insured_name="KAITOULA LLC",
        eff_date=date(2026, 12, 20),
        pol_annual=Decimal("3364.00"),
        paid_amt=Decimal("0.00"),
        asof_due_amt=Decimal("1345.60"),
        pol_total_due=Decimal("3364.00"),
    )
    for i in range(70):
        # Spread due dates Jan 1 -> Mar 11, 2027, ~$1,100 each
        due_dt = date(2027, 1, 1) + __import__("datetime").timedelta(days=i)
        WorkersCompDueItem.objects.create(
            policy_number=f"225WC{30000 + i}",
            managing_co="QUEEN",
            insured_name=f"CAB CORP {i}",
            eff_date=due_dt + __import__("datetime").timedelta(days=1),
            pol_annual=Decimal("3731.00"),
            paid_amt=Decimal("0.00"),
            asof_due_amt=Decimal("1100.00"),
            pol_total_due=Decimal("3731.00"),
        )

    res = rebuild_draft_wc_batches(as_of=as_of)
    plan = res["plan"]

    # 1. Exact target math excluding Elenitsa
    assert plan["target_info"]["total_active_annual"] == Decimal("1199156.00")
    assert plan["target_info"]["fixed_weekly_annual"] == Decimal("545781.00")
    assert plan["target_info"]["pool_annual"] == Decimal("653375.00")
    assert plan["target_cap"] == Decimal("27223.96")

    # 2. Strictly 2 scheduled semi-monthly batches + optional ASAP + Deferred next cycle
    assert len(plan["asap_items"]) == 1
    assert len(plan["scheduled_batches"]) == 2
    assert len(plan["fixed_weekly_items"]) == 1
    assert len(plan["deferred_items"]) > 0

    b1, b2 = plan["scheduled_batches"]
    assert b1["pay_date"] == date(2026, 12, 31)
    assert b2["pay_date"] == date(2027, 1, 15)
    assert b1["within_tolerance"] is True
    assert b2["within_tolerance"] is True
    assert Decimal("25862.76") <= b1["total"] <= Decimal("28585.16")
    assert Decimal("25862.76") <= b2["total"] <= Decimal("28585.16")

    # Strict due-date ordering across Batch 1 -> Batch 2 -> Deferred
    b1_max_due = max(e["effective_due_date"] for e in b1["items"])
    b2_min_due = min(e["effective_due_date"] for e in b2["items"])
    b2_max_due = max(e["effective_due_date"] for e in b2["items"])
    def_min_due = min(e["effective_due_date"] for e in plan["deferred_items"])
    assert b1_max_due <= b2_min_due
    assert b2_max_due <= def_min_due

    # 3. Verify 4-sheet XLSX keeps Deferred off Sheet 1
    wc = compute_wc_summary()
    assert len(wc["batch_board"]["scheduled_batches"]) == 2
    assert len(wc["batch_board"]["deferred_items"]) == len(plan["deferred_items"])
    wb = load_workbook(io.BytesIO(build_wc_batch_invoice_xlsx(wc["batch_board"])), data_only=False)
    assert wb.sheetnames == [
        "Batch Invoice Schedule",
        "Fixed Weekly Schedule",
        "Deferred - Next Cycle",
        "Excluded & Non-QML",
    ]
    assert wb["Deferred - Next Cycle"].max_row == 1 + len(plan["deferred_items"])
