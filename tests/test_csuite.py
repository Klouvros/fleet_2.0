import io
import zipfile
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from apps.core.cache_utils import CACHE_NS_CSUITE, get_cache_version
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import get_operations_module_keys
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.csuite.curb_payments import (
    fetch_curb_manual_payments,
    fetch_curb_payments,
    parse_curb_manual_payments_xml,
    parse_curb_payments_xml,
    sync_csuite_curb_payments,
)
from apps.csuite.finance_math import (
    datedif_months,
    edate,
    excel_fv,
    excel_pmt,
    excel_pv,
)
from apps.csuite.email_services import (
    run_scheduled_csuite_weekly_email,
    send_csuite_weekly_report_email,
)
from apps.csuite.forms import RecurringLineItemForm
from apps.csuite.importer import import_csuite_workbook
from apps.csuite.models import (
    BeneficialOwnerGroup,
    CsuiteReportEmailConfig,
    CsuiteReportEmailLog,
    CsuiteSettings,
    CurbChargeback,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    PartnerGroup,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
    WeeklyFinancialHistory,
)
from apps.csuite.services import (
    compute_csuite_snapshot,
    compute_distribution_over_reg,
    compute_medallion_lease_breakdown,
    compute_medallion_loan_snapshot,
    compute_profit_flow_breakdown,
    compute_sba_loan_snapshot,
    compute_vehicle_loan_snapshot,
)
from apps.csuite.weekly_services import (
    build_driver_health_context,
    build_weekly_report_context,
    build_weekly_series,
    compute_per_medallion_weekly_pnl,
    lock_week,
)
from apps.notifications.models import SmtpSettings
from apps.driver_requests.models import CurbApiSettings


def _make_user(
    username: str,
    role: str = "Operations",
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    csuite_level: str | None = None,
    grant_all_ops: bool = False,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        has_finance_access=has_finance_access,
    )
    user.groups.add(group)
    if grant_all_ops and not is_superuser:
        for key in sorted(get_operations_module_keys()):
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": ACCESS_EDIT},
            )
    if csuite_level in (ACCESS_READ_ONLY, ACCESS_EDIT) and not is_superuser:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="csuite",
            defaults={"access_level": csuite_level},
        )
    return user


def _build_minimal_xlsx(sheets: list[tuple[str, list[list[tuple[object, str | None]]]]]) -> bytes:
    """
    Build a valid OOXML .xlsx archive in memory.
    Each sheet is `(name, rows)` where each row is a list of `(value, formula_or_none)` tuples.
    """

    def _col_letter(idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )

        wb_sheets_xml = []
        rels_xml = []
        for s_idx, (sheet_name, rows) in enumerate(sheets, start=1):
            rid = f"rId{s_idx}"
            target = f"worksheets/sheet{s_idx}.xml"
            wb_sheets_xml.append(
                f'<sheet name="{sheet_name}" sheetId="{s_idx}" r:id="{rid}"/>'
            )
            rels_xml.append(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{target}"/>'
            )

            row_xml_parts = []
            for r_idx, row in enumerate(rows, start=1):
                cell_xml_parts = []
                for c_idx, (val, formula) in enumerate(row):
                    if val is None and formula is None:
                        continue
                    ref = f"{_col_letter(c_idx)}{r_idx}"
                    f_tag = f"<f>{formula}</f>" if formula is not None else ""
                    if isinstance(val, str):
                        escaped = (
                            val.replace("&", "&amp;")
                            .replace("<", "&lt;")
                            .replace(">", "&gt;")
                        )
                        if formula is not None:
                            cell_xml_parts.append(
                                f'<c r="{ref}" t="str">{f_tag}<v>{escaped}</v></c>'
                            )
                        else:
                            cell_xml_parts.append(
                                f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>'
                            )
                    elif val is not None:
                        cell_xml_parts.append(f'<c r="{ref}">{f_tag}<v>{val}</v></c>')
                    else:
                        cell_xml_parts.append(f'<c r="{ref}">{f_tag}</c>')
                row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_xml_parts)}</row>')

            zf.writestr(
                f"xl/{target}",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(row_xml_parts)}</sheetData>"
                "</worksheet>",
            )

        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{''.join(wb_sheets_xml)}</sheets>"
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rels_xml)}"
            "</Relationships>",
        )
    return buf.getvalue()


@pytest.mark.django_db
def test_excel_finance_math_and_loan_snapshots_match_within_five_cents(seeded_pos_mirror):
    # Pure Excel date & financial function checks
    assert edate(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert edate(date(2021, 11, 15), 60) == date(2026, 11, 15)
    assert datedif_months(date(2026, 1, 10), date(2026, 11, 15)) == 10
    assert datedif_months(date(2026, 12, 1), date(2026, 11, 15)) == 0

    as_of = date(2026, 6, 15)

    # 1. MedallionLoan (2B64)
    med_loan = MedallionLoan.objects.create(
        medallion_no="2B64",
        company="2B64 Taxi Corp",
        lender="Alma Bank",
        loan_number="ALM-2B64",
        initial_note=Decimal("200000.00"),
        term_length=60,
        origination_date=date(2023, 6, 15),
        monthly_payment=Decimal("-1024.21"),
        note_a_interest_rate=Decimal("0.04000"),
        note_b_balloon=Decimal("-15000.00"),
        accrued_interest=Decimal("0.00"),
        principal_transfer=Decimal("0.00"),
    )
    snap_med = compute_medallion_loan_snapshot(med_loan, as_of=as_of)
    assert snap_med["maturity_date"] == date(2028, 6, 15)
    assert snap_med["payments_left"] == 25  # datedif_months(2026-06-15, 2028-06-15) + 1 = 24 + 1
    expected_fv = excel_fv(0.04 / 12, 61, -1024.21, 200000.00)
    expected_pv = excel_pv(0.04 / 12, 25, -1024.21, expected_fv)
    assert abs(snap_med["note_a_balloon"] - expected_fv) <= Decimal("0.05")
    assert abs(snap_med["current_balance"] - expected_pv) <= Decimal("0.05")
    assert snap_med["upcoming_interest"] < Decimal("0.00")
    assert snap_med["upcoming_principal"] < Decimal("0.00")
    assert abs((snap_med["upcoming_interest"] + snap_med["upcoming_principal"]) - Decimal("-1024.21")) <= Decimal("0.02")

    # 2. VehicleLoan (3P97)
    veh_loan = VehicleLoan.objects.create(
        vin="5TDYRKEC3P9700001",
        medallion_override="3P97",
        vehicle_year=2025,
        make="Toyota",
        model="Sienna",
        lender="Alma Bank",
        purchase_price=Decimal("64000.00"),
        loan_amount=Decimal("44800.00"),
        down_payment=Decimal("19200.00"),
        term_length=36,
        origination_date=date(2025, 6, 15),
        interest_rate=Decimal("0.08750"),
    )
    assert veh_loan.is_wav is True
    snap_veh = compute_vehicle_loan_snapshot(veh_loan, as_of=as_of)
    expected_pmt = excel_pmt(0.0875 / 12, 36, 44800.00, 0.0)
    expected_veh_bal = excel_pv(0.0875 / 12, 25, expected_pmt, 0.0)
    assert abs(snap_veh["monthly_payment"] - expected_pmt) <= Decimal("0.05")
    assert abs(snap_veh["current_balance"] - expected_veh_bal) <= Decimal("0.05")
    assert snap_veh["medallion_no"] == "3P97"

    # 3. SbaLoan (SBA1)
    sba_loan = SbaLoan.objects.create(
        company="QML SBA",
        lender="SBA",
        loan_number="SBA1",
        note_a=Decimal("500000.00"),
        term_length=300,
        origination_date=date(2021, 6, 15),
        monthly_payment=Decimal("-2570.65"),
        interest_rate=Decimal("0.03750"),
        balloon=Decimal("0.00"),
    )
    snap_sba = compute_sba_loan_snapshot(sba_loan, as_of=as_of)
    assert snap_sba["payments_left"] == 241
    expected_sba_bal = excel_pv(0.0375 / 12, 241, -2570.65, 0.0)
    assert abs(snap_sba["current_balance"] - expected_sba_bal) <= Decimal("0.05")


@pytest.mark.django_db
def test_distribution_over_reg_cap_table_and_base_lease_identity():
    base = Decimal("600.00")

    # 1. Truth-table verification for compute_medallion_lease_breakdown (Option A)
    cases = [
        # (dist, loan, exclude, exp_cash, exp_loan_base, exp_loan_over, exp_base_cash, exp_excess_cash, exp_over_reg, exp_op_cost)
        (Decimal("1000.00"), Decimal("0.00"), False, Decimal("1000.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00"), Decimal("-400.00"), Decimal("400.00"), Decimal("-600.00")),
        (Decimal("600.00"), Decimal("0.00"), False, Decimal("600.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00")),
        (Decimal("0.00"), Decimal("0.00"), False, Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00")),
        (Decimal("450.00"), Decimal("0.00"), False, Decimal("450.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-450.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-450.00")),
        (Decimal("1400.00"), Decimal("-1000.00"), False, Decimal("1400.00"), Decimal("-600.00"), Decimal("-400.00"), Decimal("0.00"), Decimal("-400.00"), Decimal("400.00"), Decimal("-600.00")),
        (Decimal("1000.00"), Decimal("-1000.00"), False, Decimal("1000.00"), Decimal("-600.00"), Decimal("-400.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00")),
        (Decimal("600.00"), Decimal("-1200.00"), False, Decimal("1200.00"), Decimal("-600.00"), Decimal("-600.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00")),
        (Decimal("1000.00"), Decimal("-300.00"), False, Decimal("1000.00"), Decimal("-300.00"), Decimal("0.00"), Decimal("-300.00"), Decimal("-400.00"), Decimal("400.00"), Decimal("-600.00")),
        (Decimal("600.00"), Decimal("-300.00"), False, Decimal("600.00"), Decimal("-300.00"), Decimal("0.00"), Decimal("-300.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-600.00")),
        (Decimal("900.00"), Decimal("0.00"), True, Decimal("900.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-900.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-900.00")),
        (Decimal("1400.00"), Decimal("-1000.00"), True, Decimal("1400.00"), Decimal("-1000.00"), Decimal("0.00"), Decimal("-400.00"), Decimal("0.00"), Decimal("0.00"), Decimal("-1400.00")),
    ]
    for dist_v, loan_v, excl, exp_cash, exp_lb, exp_lob, exp_bc, exp_ec, exp_or, exp_op in cases:
        bd = compute_medallion_lease_breakdown(
            monthly_distribution=dist_v,
            loan_payment=loan_v,
            base_lease_rate=base,
            exclude_from_excess=excl,
        )
        assert bd["cash_outflow_monthly"] == exp_cash
        assert bd["loan_base_portion_monthly"] == exp_lb
        assert bd["loan_over_base_monthly"] == exp_lob
        assert bd["base_lease_cash_monthly"] == exp_bc
        assert bd["excess_lease_cash_monthly"] == exp_ec
        assert bd["over_reg"] == exp_or
        assert bd["operating_lease_cost_monthly"] == exp_op
        # Cash identity: loan + base_lease_cash + excess_lease_cash == -cash_outflow
        assert bd["loan_payment_monthly"] + bd["base_lease_cash_monthly"] + bd["excess_lease_cash_monthly"] == -bd["cash_outflow_monthly"]
        # Operating Net Profit identity: -cash_outflow - excess_lease_cash - loan_over_base == operating_lease_cost
        assert -bd["cash_outflow_monthly"] - bd["excess_lease_cash_monthly"] - bd["loan_over_base_monthly"] == bd["operating_lease_cost_monthly"]
        assert compute_distribution_over_reg(
            monthly_distribution=dist_v,
            loan_payment=loan_v,
            base_lease_rate=base,
            exclude_from_excess=excl,
        ) == exp_or

    # 2. Seed 5 medallions:
    # - 1A11: Exec, dist=$1,400, loan=-$1,000 -> over_reg=$400, loan>base=-$400, base_cash=$0, op=-$600
    # - 2B22: Exec, dist=$1,000, loan=$0, lender_override="MOD" -> over_reg=$400, base_cash=-$600, op=-$600
    # - 3C33: 100% Public (auto-excluded), dist=$900, loan=$0 -> over_reg=$0, base_cash=-$900, op=-$900
    # - 4D44: Mixed 50/50 Public+Exec (NOT auto-excluded), dist=$1,000, loan=$0 -> over_reg=$400, base_cash=-$600, op=-$600
    # - 5E55: Exec, dist=$0 (auto-synced), loan=$0 -> over_reg=$0, base_cash=$0, op=$0
    MedallionLoan.objects.create(
        medallion_no="1A11",
        lender="Alma Bank",
        initial_note=Decimal("180000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-1000.00"),
        note_a_interest_rate=Decimal("0.04000"),
    )
    MedallionDistribution.objects.create(medallion_no="1A11", monthly_distribution=Decimal("1400.00"))
    MedallionDistribution.objects.create(medallion_no="2B22", monthly_distribution=Decimal("1000.00"), lender_override="MOD")
    MedallionDistribution.objects.create(medallion_no="3C33", monthly_distribution=Decimal("900.00"))
    MedallionDistribution.objects.create(medallion_no="4D44", monthly_distribution=Decimal("1000.00"))
    MedallionDistribution.objects.create(medallion_no="5E55", monthly_distribution=Decimal("0.00"))

    MedallionOwnership.objects.create(medallion_no="1A11", owner="Billy M", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="2B22", owner="Tony G", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="3C33", owner="Public", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="4D44", owner="Public", shares=Decimal("0.5000"))
    MedallionOwnership.objects.create(medallion_no="4D44", owner="Billy M", shares=Decimal("0.5000"))
    MedallionOwnership.objects.create(medallion_no="5E55", owner="Billy M", shares=Decimal("1.0000"))

    snap = compute_csuite_snapshot(as_of=date(2026, 6, 1))
    d = snap["distributions"]
    l = snap["loans"]
    o = snap["ownership"]
    by_med = {r["medallion_no"]: r for r in d["rows"]}

    assert by_med["3C33"]["is_all_public"] is True
    assert by_med["3C33"]["is_excluded"] is True
    assert by_med["3C33"]["over_reg"] == Decimal("0.00")
    assert by_med["3C33"]["base_lease_cash_monthly"] == Decimal("-900.00")

    assert by_med["4D44"]["is_all_public"] is False
    assert by_med["4D44"]["is_excluded"] is False
    assert by_med["4D44"]["over_reg"] == Decimal("400.00")

    assert by_med["5E55"]["over_reg"] == Decimal("0.00")
    assert by_med["5E55"]["base_lease_cash_monthly"] == Decimal("0.00")

    # Over Reg: 1A11 (400) + 2B22 (400) + 4D44 (400) = 1200
    assert d["total_over_reg_monthly"] == Decimal("1200.00")
    assert d["excess_lease_monthly"] == Decimal("-1200.00")
    # Base Lease / 3rd Party: 2B22 (-600) + 3C33 (-900) + 4D44 (-600) = -2100
    assert d["base_lease_third_party_monthly"] == Decimal("-2100.00")
    assert d["total_active_loan_over_base_monthly"] == Decimal("-400.00")
    assert d["total_operating_lease_cost_monthly"] == Decimal("-2700.00")  # -600*3 (1A11,2B22,4D44) - 900 (3C33)
    # Cash accounting identity: excess_lease + base_lease_3rd_party + total_active_med_loans == -total_cash_outflow
    assert (
        d["excess_lease_monthly"]
        + d["base_lease_third_party_monthly"]
        + d["total_active_loan_monthly"]
        == -d["total_cash_outflow_monthly"]
    )
    assert l["total_medallion_monthly"] == Decimal("-1000.00")
    assert o["exec_medallions"] == Decimal("3.50")
    assert o["public_monthly"] == Decimal("1400.00")


@pytest.mark.django_db
def test_run_rate_pnl_all_calc_modes_and_live_tif_toggle():
    cfg = CsuiteSettings.get_solo()
    cfg.link_live_tif_forecast = False
    cfg.save()

    # 10 active medallions
    for idx in range(1, 11):
        med = f"{idx}A01"
        MedallionDistribution.objects.create(medallion_no=med, monthly_distribution=Decimal("1000.00"))
        MedallionOwnership.objects.create(medallion_no=med, owner="Billy M", shares=Decimal("1.0000"))

    MedallionLoan.objects.create(
        medallion_no="1A01",
        lender="Alma Bank",
        initial_note=Decimal("100000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-1000.00"),
        note_a_interest_rate=Decimal("0.04000"),
    )
    VehicleLoan.objects.create(
        vin="5TDYRKEC000000010",
        lender="Alma Bank",
        loan_amount=Decimal("40000.00"),
        term_length=36,
        origination_date=date(2025, 1, 1),
        interest_rate=Decimal("0.08750"),
    )
    SbaLoan.objects.create(
        loan_number="SBA-TEST",
        note_a=Decimal("100000.00"),
        term_length=300,
        origination_date=date(2021, 1, 1),
        monthly_payment=Decimal("-500.00"),
        interest_rate=Decimal("0.03000"),
    )

    RecurringLineItem.objects.create(
        sort_order=10, account="Lease Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.LINKED_LEASE_INCOME,
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="TIF Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.LINKED_TIF, annual_amount=Decimal("2862625.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="Parts", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.PER_CURRENT_CAR, per_car_amount=Decimal("-100.0000"),
    )
    RecurringLineItem.objects.create(
        sort_order=40, account="Parts Rebates", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.PCT_OF_ACCOUNT,
        reference_account="Parts", percent_factor=Decimal("-0.16700"),
    )
    RecurringLineItem.objects.create(
        sort_order=50, account="Alma Bank", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER, linked_lender="Alma Bank",
    )
    RecurringLineItem.objects.create(
        sort_order=60, account="Vehicle Loans", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS,
    )
    RecurringLineItem.objects.create(
        sort_order=70, account="SBA Loan", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_SBA_LOAN,
    )
    RecurringLineItem.objects.create(
        sort_order=80, account="Excess Lease", category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=90, account="Base Lease", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_BASE_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=100, account="CC Processing", category="Curb",
        calc_mode=RecurringLineItem.CalcMode.LINKED_CC_PROCESSING,
    )
    RecurringLineItem.objects.create(
        sort_order=110, account="Future Cars", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_FUTURE_CARS,
    )
    RecurringLineItem.objects.create(
        sort_order=120, account="Payroll", category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-10000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=130, account="Executive Distributions", category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-5000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=140, account="Executive Salary", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-738400.00"),
    )

    # 1. Static TIF baseline ($2,862,625)
    snap_static = compute_csuite_snapshot(as_of=date(2026, 6, 1))
    by_acct = {r["account"]: r for r in snap_static["budget"]["rows"]}
    assert by_acct["TIF Income"]["annual"] == Decimal("2862625.00")
    assert by_acct["Parts"]["monthly"] == Decimal("-1000.00")
    assert by_acct["Parts Rebates"]["monthly"] == Decimal("167.00")
    assert by_acct["Alma Bank"]["monthly"] == Decimal("-1000.00")
    assert by_acct["SBA Loan"]["monthly"] == Decimal("-500.00")
    assert by_acct["Payroll"]["annual"] == Decimal("-520000.00")
    assert by_acct["Executive Salary"]["annual"] == Decimal("-738400.00")

    # Verify Net Profit formula: excess_cf - exec_dist - excess_lease - add_backs - medallion_loan_over_base
    assert snap_static["budget"]["medallion_loan_base_lease_annual"] == Decimal("-7200.00")
    assert snap_static["budget"]["medallion_loan_over_base_annual"] == Decimal("-4800.00")
    expected_np = (
        snap_static["summary"]["excess_cash_flow_yearly"]
        - snap_static["budget"]["exec_distributions_annual"]
        - snap_static["budget"]["excess_lease_annual"]
        - snap_static["budget"]["add_backs_annual"]
        - snap_static["budget"]["medallion_loan_over_base_annual"]
    )
    assert snap_static["summary"]["current_net_profit"] == expected_np

    # 2. Toggle link_live_tif_forecast=True -> pulls live apps/tif/ forecast
    cfg.link_live_tif_forecast = True
    cfg.save()
    with patch(
        "apps.csuite.services.compute_tif_forecast",
        return_value={"total_tif_income_estimate": Decimal("3150000.00")},
    ):
        snap_live = compute_csuite_snapshot(as_of=date(2026, 6, 1))
    by_acct_live = {r["account"]: r for r in snap_live["budget"]["rows"]}
    assert by_acct_live["TIF Income"]["annual"] == Decimal("3150000.00")


@pytest.mark.django_db
def test_streaming_xlsx_importer_skips_payments_preserves_overrides_and_is_idempotent(tmp_path):
    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "Medallion_Loans",
                [
                    [
                        ("Medallion", None), ("Company", None), ("Lender", None),
                        ("Loan Number", None), ("Initial Note", None), ("Term Length", None),
                        ("Origination Date", None), ("Monthly Payment", None),
                        ("Note A Interest Rate", None), ("Current Balance", None),
                    ],
                    # Formula-backed balance -> manual_balance_override must be None
                    [
                        ("2B64", None), ("2B64 Corp", None), ("Alma Bank", None),
                        ("ALM-1", None), (200000, None), (60, None),
                        ("2024-01-01", None), (-1024.21, None),
                        (0.04, None), (185000, "PV(I2/12,30,H2,0)"),
                    ],
                    # Hardcoded Field Point balance (NO formula) -> manual_balance_override preserved
                    [
                        ("9F99", None), ("9F99 Corp", None), ("Field Point", None),
                        ("FP-1", None), (150000, None), (0, None),
                        ("2022-01-01", None), (-900.00, None),
                        (0.05, None), (112345.67, None),
                    ],
                ],
            ),
            (
                "Vehicle Loans",
                [
                    [
                        ("VIN", None), ("Medallion", None), ("Year", None), ("Make", None),
                        ("Model", None), ("Purchase Price", None), ("Loan Amount", None),
                        ("Lender", None), ("Term Length", None), ("Origination Date", None),
                        ("Interest Rate", None),
                    ],
                    [
                        ("5TDYRKEC000003P97", None), ("3P97", None), (2025, None),
                        ("Toyota", None), ("Sienna", None), (64000, None), (44800, None),
                        ("Alma Bank", None), (36, None), ("2025-01-01", None), (0.0875, None),
                    ],
                ],
            ),
            (
                "SBA Loans",
                [
                    [
                        ("Company", None), ("Lender", None), ("Loan Number", None),
                        ("Note A", None), ("Term Length", None), ("Origination Date", None),
                        ("Monthly Payment", None), ("Interest Rate", None),
                    ],
                    [
                        ("QML SBA", None), ("SBA", None), ("SBA-100", None),
                        (500000, None), (300, None), ("2021-01-01", None),
                        (-2500, None), (0.0375, None),
                    ],
                ],
            ),
            (
                "Distributions",
                [
                    [("Medallion", None), ("Corporation", None), ("Monthly Distribution", None), ("Lender", None)],
                    [("2B64", None), ("2B64 Corp", None), (1400, None), ("Alma Bank", "VLOOKUP(A2,Medallion_Loans!A:C,3,0)")],
                    [("9F99", None), ("9F99 Corp", None), (1100, None), ("MOD", None)],
                ],
            ),
            (
                "Ownership",
                [
                    [("Medallion", None), ("Corporation", None), ("Owner", None), ("Shares", None)],
                    [("2B64", None), ("2B64 Corp", None), ("Billy M", None), (0.5, None)],
                    [("2B64", None), ("2B64 Corp", None), ("Tony G", None), (0.5, None)],
                    [("9F99", None), ("9F99 Corp", None), ("Public", None), (1.0, None)],
                ],
            ),
            (
                "Recurring_Expenses",
                [
                    [("Account", None), ("Description", None), ("Type", None), ("Occurrence", None), ("Per Car", None), ("Monthly", None), ("Annual", None)],
                    [("Lease Income", None), ("Weekly Lease", None), ("Medallion Income", None), ("Monthly", None), (4177.46, None), (8354.93, None), (100259.19, None)],
                    [("TIF Income", None), ("TLC TIF", None), ("Medallion Income", None), ("Annual", None), (0, None), (238552.08, None), (2862625, None)],
                    [("Alma Bank", None), ("Med Loans", None), ("Loans", None), ("Monthly", None), (0, None), (-1024.21, "SUMIF(Medallion_Loans!C:C,A4,Medallion_Loans!H:H)"), (-12290.52, None)],
                    [("Payroll", None), ("Staff Payroll", None), ("Overhead", None), ("Weekly", None), (0, None), (-257833.33, None), (-3094000, "-59500*52")],
                    [("Cash Flow", None), ("Total", None), ("Total", None), ("Annual", None), (0, None), (0, None), (0, "SUM(G2:G5)")],
                ],
            ),
            (
                "SUMMARY",
                [
                    [("Gross Income", None), (2962884.19, None)],
                    [("Total Debt", None), (800000.00, None)],
                ],
            ),
            # Massive raw Payments sheet that MUST be skipped completely
            (
                "Payments",
                [
                    [("Row", None), ("Amount", None)],
                    [(1, None), (999999, None)],
                ],
            ),
        ]
    )

    wb_file = tmp_path / "qml_csuite_test.xlsx"
    wb_file.write_bytes(xlsx_bytes)

    # 1. Dry-run preview leaves DB completely untouched and skips Payments
    dry = import_csuite_workbook(wb_file, dry_run=True)
    assert "Payments" in dry["skipped_sheets"]
    assert "Payments" not in dry["loaded_sheets"]
    assert dry["counts"]["medallion_loans"] == 2
    assert dry["counts"]["medallion_loans_manual_override"] == 1
    assert dry["counts"]["recurring_lines"] == 4  # Skips total row "Cash Flow"
    assert dry["workbook_summary"]["gross_income_yearly"] == Decimal("2962884.19")
    assert MedallionLoan.objects.count() == 0
    assert RecurringLineItem.objects.count() == 0

    # 2. Commit persists exact records and preserves manual_balance_override on Field Point loan
    res1 = import_csuite_workbook(wb_file, dry_run=False)
    assert res1["counts"]["medallion_loans"] == 2
    assert MedallionLoan.objects.count() == 2
    alma = MedallionLoan.objects.get(medallion_no="2B64")
    fp = MedallionLoan.objects.get(medallion_no="9F99")
    assert alma.manual_balance_override is None
    assert fp.manual_balance_override == Decimal("112345.67")
    assert VehicleLoan.objects.get(vin="5TDYRKEC000003P97").is_wav is True
    assert MedallionDistribution.objects.get(medallion_no="9F99").lender_override == "MOD"
    assert MedallionDistribution.objects.get(medallion_no="2B64").lender_override == ""
    assert RecurringLineItem.objects.get(account="Payroll").calc_mode == RecurringLineItem.CalcMode.FIXED_WEEKLY
    assert RecurringLineItem.objects.get(account="Payroll").weekly_amount == Decimal("-59500.00")

    # 3. Re-import is idempotent (identical counts) + CLI command dry-run works
    import_csuite_workbook(wb_file, dry_run=False)
    assert MedallionLoan.objects.count() == 2
    assert MedallionOwnership.objects.count() == 3
    assert RecurringLineItem.objects.count() == 4
    call_command("import_csuite_workbook", str(wb_file), "--dry-run")


@pytest.mark.django_db
def test_csuite_finance_gate_readonly_edit_and_superuser_import_rbac(client, seeded_pos_mirror):
    superuser = _make_user("cs_super", "Admin", is_superuser=True)
    admin_no_fin = _make_user("cs_admin_nofin", "Admin", grant_all_ops=True)
    fin_ro = _make_user(
        "cs_fin_ro",
        "Operations",
        has_finance_access=True,
        csuite_level=ACCESS_READ_ONLY,
    )
    fin_edit = _make_user(
        "cs_fin_edit",
        "Operations",
        has_finance_access=True,
        csuite_level=ACCESS_EDIT,
    )

    dash_url = reverse("csuite:dashboard")
    import_url = reverse("csuite:import_workbook")

    # 1. Non-superuser Admin WITHOUT Finance Gate -> 403 on /ops/finance/csuite/ & hidden in sidebar
    client.force_login(admin_no_fin)
    assert client.get(dash_url).status_code == 403
    assert client.get(import_url).status_code == 403
    ops_html = client.get(reverse("ops_dashboard")).content.decode()
    assert dash_url not in ops_html

    # 2. Finance user with csuite=READ_ONLY -> 200 on all 5 tabs & 3 CSVs, Read-Only banner, 403 on all mutations
    client.force_login(fin_ro)
    for tab in ("summary", "budget", "loans", "ownership", "growth"):
        r = client.get(dash_url, {"tab": tab})
        assert r.status_code == 200
        html = r.content.decode()
        assert 'data-readonly-banner="true"' in html
        assert "Import Workbook" not in html

    assert client.get(reverse("csuite:export_budget")).status_code == 200
    assert client.get(reverse("csuite:export_loans"), {"sub": "medallion"}).status_code == 200
    assert client.get(reverse("csuite:export_ownership"), {"sub": "cap_table"}).status_code == 200

    assert client.post(reverse("csuite:save_settings"), {}).status_code == 403
    assert client.post(reverse("csuite:toggle_live_tif"), {}).status_code == 403
    assert client.get(reverse("csuite:budget_create")).status_code == 403
    assert client.get(reverse("csuite:medallion_loan_create")).status_code == 403
    assert client.get(import_url).status_code == 403

    # 3. Finance user with csuite=EDIT -> can create/edit budget & loans & assumptions, but 403 on Superuser import
    client.force_login(fin_edit)
    resp_edit_dash = client.get(dash_url)
    assert resp_edit_dash.status_code == 200
    assert 'data-readonly-banner="true"' not in resp_edit_dash.content.decode()

    resp_line = client.post(
        reverse("csuite:budget_create"),
        {
            "sort_order": "10",
            "account": "Office Rent",
            "description": "HQ Rent",
            "category": "Overhead",
            "occurrence": "Monthly",
            "calc_mode": RecurringLineItem.CalcMode.FIXED_MONTHLY,
            "per_car_amount": "0.0000",
            "monthly_amount": "-15000.00",
            "annual_amount": "-180000.00",
            "weekly_amount": "0.00",
            "percent_factor": "0.00000",
            "is_active": "on",
        },
    )
    assert resp_line.status_code == 302
    assert RecurringLineItem.objects.filter(account="Office Rent").exists()
    assert client.post(reverse("csuite:toggle_live_tif"), {"next_tab": "budget"}).status_code == 302
    assert CsuiteSettings.get_solo().link_live_tif_forecast is True

    # Still blocked from Superuser-only workbook importer
    assert client.get(import_url).status_code == 403
    assert client.post(import_url, {"step": "preview"}).status_code == 403

    # 4. Superuser has full access including 2-step workbook preview & commit
    client.force_login(superuser)
    assert client.get(import_url).status_code == 200
    assert 'data-finance-nav="true"' in client.get(dash_url).content.decode()
    assert dash_url in client.get(reverse("ops_dashboard")).content.decode()

    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "Distributions",
                [
                    [("Medallion", None), ("Corporation", None), ("Monthly Distribution", None)],
                    [("5Z55", None), ("5Z55 Corp", None), (1200, None)],
                ],
            )
        ]
    )
    upload = SimpleUploadedFile(
        "csuite_test.xlsx",
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    preview_resp = client.post(import_url, {"step": "preview", "workbook": upload})
    assert preview_resp.status_code == 200
    staged_token = client.session["csuite_import_staged_token"]
    commit_resp = client.post(import_url, {"step": "commit", "staged_token": staged_token})
    assert commit_resp.status_code == 302
    assert MedallionDistribution.objects.filter(medallion_no="5Z55").exists()
    assert AuditLog.objects.filter(module="csuite", action="CSUITE_WORKBOOK_IMPORTED", actor=superuser).exists()


@pytest.mark.django_db
def test_reconciliation_regressions_weekly_formulas_running_cars_summary_and_variances(tmp_path):
    """
    Regression test for exact QML - CSUITE FINANCIALS.xlsx reconciliation:
    - Executive Distributions (-18000*2*52 -> -36000/wk -> -1,872,000/yr) & Payroll (-59500*52/12 -> -59500/wk -> -3,094,000/yr)
    - Claims Paid out To Drivers (-C5*0.15 negative factor on running-car Claim Service)
    - Growth Financials $G$2 -> PER_RUNNING_CAR vs $A$2 -> PER_CURRENT_CAR
    - Growth Financials!F2 inventory_rate preferred over single-week Weekly!AB and #DIV/0! rows skipped
    - SUMMARY populates all 5 executive metrics (incl. Current Income + summed 3-facility Total Debt) + line_variances
    """
    # Seed 100 distributions so inventory = int(100 * 0.01) = 1, cars_running = 99
    dist_rows = [[("Medallion", None), ("Corporation", None), ("Monthly Distribution", None), ("Lender", None)]]
    for i in range(1, 101):
        dist_rows.append([(f"{i:02d}A1", None), ("Corp", None), (1000, None), ("", None)])

    xlsx_bytes = _build_minimal_xlsx(
        [
            ("Distributions", dist_rows),
            (
                "Growth Financials",
                [
                    [
                        ("Current Cars", None), ("1 Year Ago", None), ("Target Growth Rate", None),
                        ("Inventory Rate", None), ("Average Lease", None),
                        ("Hybrid Cost", None), ("WAV Cost", None), ("CarLoan Interest Rate", None),
                    ],
                    [
                        (100, None), (98, None), (0.1, None),
                        (0.01, None), (964.0306702, None),
                        (64000, None), (64000, None), (0.0875, None),
                    ],
                ],
            ),
            (
                "WeeklyInfo2",
                [
                    [("Header", None)],
                    [(None, None)],
                    [("Week Ending:", None), (46369.0, None)],
                    [(None, None)],
                    [("CC/Medallion AVG:", None), (2800.0, None), ("CC Processing Rate:", None), (-0.03398982764, None)],
                ],
            ),
            (
                "Weekly",
                [
                    [
                        ("Week", None), ("End Date", None), ("Med Paid Out", None),
                        ("Average Lease", None), ("CC/Med AVG", None), ("CC RATE", None), ("Inventory Rate", None),
                    ],
                    # Completed Week 50 matching WeeklyInfo2!B3
                    [(50, None), (46369.0, None), (99, None), (964.0306702, None), (2765.063865, None), (-0.03398982764, None), (0.05, None)],
                    # Incomplete future Week 51 with Med Paid Out = 0 and #DIV/0!
                    [(51, None), (46376.0, None), (0, None), ("#DIV/0!", None), ("#DIV/0!", None), ("#DIV/0!", None), (0.09, None)],
                ],
            ),
            (
                "Recurring_Expenses",
                [
                    [("Account", None), ("Per_Car", None), ("Monthly", None), ("Annual", None), ("Description", None), ("Occurance", None), ("Type", None)],
                    [("Exterior Advertising", None), (95.0, None), (9500.0, "B2*'Growth Financials'!$A$2"), (114000.0, None), ("Ext Adv", None), ("Monthly", None), ("Medallion Income", None)],
                    [("Claim Service", None), (100.0, None), (9900.0, "B3*'Growth Financials'!$G$2"), (118800.0, "C3*12"), ("Claims", None), ("Monthly", None), ("Medallion Income", None)],
                    [("Claims Paid out To Drivers", None), (0.0, None), (-1485.0, "-C3*0.15"), (-17820.0, None), ("Claims Paid", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Executive Distributions", None), (0.0, None), (-156000.0, "D5/12"), (-1872000.0, "-18000*2*52"), ("Exec Dist", None), ("Weekly", None), ("Executive Distributions", None)],
                    [("Payroll", None), (0.0, None), (-257833.3333, "-59500*52/12"), (-3094000.0, "C6*12"), ("Payroll", None), ("Weekly", None), ("Overhead", None)],
                    [("Intentionally Mismatched Line", None), (-10.0, None), (-1000.0, "B7*'Growth Financials'!$A$2"), (-9000.0, None), ("Test Variance", None), ("Monthly", None), ("Overhead", None)],
                ],
            ),
            (
                "SUMMARY",
                [
                    [("QML", None), ("Amount", None)],
                    [("Current Vehicle Loan Balance", None), (100000.00, None)],
                    [("Current Medallion Loan Balance", None), (200000.00, None)],
                    [("Gross Income - Yearly", None), (232800.00, None)],
                    [("Expenses - Yearly", None), (-4985020.00, None)],
                    [("Excess Cash Flow - Yearly", None), (-4752220.00, None)],
                    [("Current SBA Loan Balance", None), (50000.00, None)],
                    [("Current Income", None), (-2141820.00, None)],
                ],
            ),
        ]
    )

    wb_file = tmp_path / "qml_reconcile_regression.xlsx"
    wb_file.write_bytes(xlsx_bytes)

    preview = import_csuite_workbook(wb_file, dry_run=True)

    # All 5 SUMMARY benchmark values populated (incl. Current Income & 3-facility summed Total Debt)
    wb_sum = preview["workbook_summary"]
    assert wb_sum["gross_income_yearly"] == Decimal("232800.00")
    assert wb_sum["total_expenses_yearly"] == Decimal("-4985020.00")
    assert wb_sum["excess_cash_flow_yearly"] == Decimal("-4752220.00")
    assert wb_sum["current_net_profit"] == Decimal("-2141820.00")
    assert wb_sum["total_debt_balance"] == Decimal("350000.00")
    assert len(preview["summary_comparison"]) == 5

    # Commit and verify exact classification & math
    import_csuite_workbook(wb_file, dry_run=False)
    cfg = CsuiteSettings.get_solo()
    # Growth Financials!F2 (0.01) preserved, NOT overwritten by Weekly!AB (0.05 or 0.09)
    assert cfg.inventory_rate == Decimal("0.0100000000")
    assert cfg.cc_per_med_6wk_avg == Decimal("2765.06386500")
    assert cfg.cc_processing_rate == Decimal("-0.0339898276")

    exec_dist = RecurringLineItem.objects.get(account="Executive Distributions")
    assert exec_dist.calc_mode == RecurringLineItem.CalcMode.FIXED_WEEKLY
    assert exec_dist.weekly_amount == Decimal("-36000.00")

    payroll = RecurringLineItem.objects.get(account="Payroll")
    assert payroll.calc_mode == RecurringLineItem.CalcMode.FIXED_WEEKLY
    assert payroll.weekly_amount == Decimal("-59500.00")

    claim_svc = RecurringLineItem.objects.get(account="Claim Service")
    assert claim_svc.calc_mode == RecurringLineItem.CalcMode.PER_RUNNING_CAR

    ext_adv = RecurringLineItem.objects.get(account="Exterior Advertising")
    assert ext_adv.calc_mode == RecurringLineItem.CalcMode.PER_CURRENT_CAR

    claims_paid = RecurringLineItem.objects.get(account="Claims Paid out To Drivers")
    assert claims_paid.calc_mode == RecurringLineItem.CalcMode.PCT_OF_ACCOUNT
    assert claims_paid.percent_factor == Decimal("-0.15000")

    snap = compute_csuite_snapshot()
    by_acct = {r["account"]: r for r in snap["budget"]["rows"]}
    assert by_acct["Exterior Advertising"]["annual"] == Decimal("114000.00")  # 95 * 100 * 12
    assert by_acct["Claim Service"]["annual"] == Decimal("118800.00")  # 100 * 99 * 12
    assert by_acct["Claims Paid out To Drivers"]["annual"] == Decimal("-17820.00")  # -15% * 118800
    assert by_acct["Executive Distributions"]["annual"] == Decimal("-1872000.00")
    assert by_acct["Payroll"]["annual"] == Decimal("-3094000.00")
    # Intentional variance line (-10 * 100 * 12 = -12,000 vs workbook cached -9,000 -> diff = -3,000) is flagged
    assert len(preview["line_variances"]) == 1
    assert preview["line_variances"][0]["account"] == "Intentionally Mismatched Line"
    assert preview["line_variances"][0]["diff"] == Decimal("-3000.00")


# ============================================================================
# Phase 2 Tests: Curb SOAP Payments, Live Weekly Engine, Medallion P&L & RBAC
# ============================================================================

SAMPLE_GET_PAYMENTS_XML = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Get_PaymentsResponse xmlns="https://www.taxitronic.org/VTS_SERVICE/">
      <Get_PaymentsResult>
        <Payments>
          <Payment>
            <PaymentId>CURB-UUID-20261207-001</PaymentId>
            <PaymentDate>2026-12-07T08:15:00</PaymentDate>
            <SubTotal>550983.75</SubTotal>
            <ProcessingFees>-18775.46</ProcessingFees>
            <Deductions>-114023.75</Deductions>
            <ServiceFee>-105.00</ServiceFee>
            <DisbursementFee>-0.25</DisbursementFee>
            <ManualPayments>0.00</ManualPayments>
            <Total>413674.54</Total>
            <Status>Paid</Status>
          </Payment>
        </Payments>
      </Get_PaymentsResult>
    </Get_PaymentsResponse>
  </soap:Body>
</soap:Envelope>"""

SAMPLE_GET_MANUAL_PAYMENTS_XML = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Get_Manual_PaymentsResponse xmlns="https://www.taxitronic.org/VTS_SERVICE/">
      <Get_Manual_PaymentsResult>
        <ManualPayments>
          <ManualPayment>
            <ManualPaymentId>MP-9001</ManualPaymentId>
            <Category>Chargeback</Category>
            <StatusName>Settled</StatusName>
            <Date>2026-12-07</Date>
            <OriginalTransDate>2026-11-28</OriginalTransDate>
            <Amount>-42.50</Amount>
            <CabNumber>2b64</CabNumber>
            <DriverId>5318178</DriverId>
            <TripNumber>T-88812</TripNumber>
            <CaseNumber>CB-4401</CaseNumber>
            <Note>Passenger dispute</Note>
          </ManualPayment>
        </ManualPayments>
      </Get_Manual_PaymentsResult>
    </Get_Manual_PaymentsResponse>
  </soap:Body>
</soap:Envelope>"""


def test_curb_payments_xml_parser_exact_deductions_vector():
    ok, rows, err = parse_curb_payments_xml(SAMPLE_GET_PAYMENTS_XML)
    assert ok is True
    assert err == ""
    assert len(rows) == 1
    r = rows[0]
    assert r["payment_id"] == "CURB-UUID-20261207-001"
    assert r["receipt_date"] == date(2026, 12, 7)
    assert r["sub_total"] == Decimal("550983.75")
    assert r["processing_fees"] == Decimal("-18775.46")
    # Exact reconciliation: 413674.54 - (550983.75 - 18775.46 - 105.00 - 0.25 + 0.00) = -118428.50
    assert r["deductions"] == Decimal("-118428.50")
    assert r["raw_api_deductions"] == Decimal("-114023.75")
    assert r["total"] == Decimal("413674.54")

    ok_m, mrows, err_m = parse_curb_manual_payments_xml(SAMPLE_GET_MANUAL_PAYMENTS_XML)
    assert ok_m is True
    assert err_m == ""
    assert len(mrows) == 1
    assert mrows[0]["manual_payment_id"] == "MP-9001"
    assert mrows[0]["medallion_no"] == "2B64"
    assert mrows[0]["amount"] == Decimal("-42.50")


@pytest.mark.django_db
def test_sync_csuite_curb_payments_deduplicates_xlsx_row_and_syncs_chargebacks(monkeypatch):
    # Preload workbook row for 2026-12-07
    CurbSettlementDay.objects.create(
        payment_id="XLSX-2026-12-07",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("550000.00"),
        processing_fees=Decimal("-18000.00"),
        deductions=Decimal("-118000.00"),
        total=Decimal("414000.00"),
        source=CurbSettlementDay.Source.WORKBOOK,
    )

    curb_cfg = CurbApiSettings.get_solo()
    curb_cfg.is_enabled = True
    curb_cfg.endpoint_url = "https://api.taxitronic.org/VTS_SERVICE/Taxi_Service.asmx"
    curb_cfg.user_id = "qml_user"
    curb_cfg.merchant = "QML"
    curb_cfg.set_password("secret-pw")
    curb_cfg.save()

    class _FakeResp:
        def __init__(self, text):
            self.text = text
            self.status_code = 200

        def raise_for_status(self):
            return None

    captured_payloads: dict[str, str] = {}

    def _fake_post(url, data, headers, timeout):
        action = headers.get("SOAPAction", "")
        body = data.decode("utf-8") if isinstance(data, bytes) else str(data)
        if "Get_Manual_Payments" in action:
            captured_payloads["Get_Manual_Payments"] = body
            return _FakeResp(SAMPLE_GET_MANUAL_PAYMENTS_XML)
        captured_payloads["Get_Payments"] = body
        return _FakeResp(SAMPLE_GET_PAYMENTS_XML)

    monkeypatch.setattr("apps.csuite.curb_payments.requests.post", _fake_post)

    # Verify fetch_curb_payments & fetch_curb_manual_payments send <startDate>/<endDate> (not <FromDate>/<ToDate>)
    p_res = fetch_curb_payments(date(2026, 12, 1), date(2026, 12, 7), settings_obj=curb_cfg)
    assert p_res["ok"] is True
    m_res = fetch_curb_manual_payments(date(2026, 12, 1), date(2026, 12, 7), settings_obj=curb_cfg)
    assert m_res["ok"] is True
    for method_name in ("Get_Payments", "Get_Manual_Payments"):
        xml_body = captured_payloads[method_name]
        assert f"<{method_name} " in xml_body
        assert "<startDate>12/01/2026</startDate>" in xml_body
        assert "<endDate>12/07/2026</endDate>" in xml_body
        assert "<FromDate>" not in xml_body
        assert "<ToDate>" not in xml_body

    res = sync_csuite_curb_payments(
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 7),
    )
    assert res["skipped"] is False
    assert res["errors"] == []
    assert res["settlements_synced"] == 1
    assert res["chargebacks_synced"] == 1

    # No double-counting: XLSX-2026-12-07 was replaced cleanly by CURB-UUID-20261207-001
    day_rows = list(CurbSettlementDay.objects.filter(receipt_date=date(2026, 12, 7)))
    assert len(day_rows) == 1
    assert day_rows[0].payment_id == "CURB-UUID-20261207-001"
    assert day_rows[0].source == CurbSettlementDay.Source.CURB_API
    assert day_rows[0].deductions == Decimal("-118428.50")

    cb = CurbChargeback.objects.get(manual_payment_id="MP-9001")
    assert cb.medallion_no == "2B64"
    assert cb.amount == Decimal("-42.50")
    assert AuditLog.objects.filter(module="csuite", action="CSUITE_CURB_PAYMENTS_SYNCED").exists()


@pytest.mark.django_db
def test_weekly_pnl_live_offsets_driver_health_and_per_medallion_pnl(seeded_pos_mirror):
    """
    Verify live Phase 2 Weekly P&L (+2d settlement, +1d govt fees, 0d cc rate),
    Driver Health waterfall, Per-Medallion Weekly P&L math, and live baseline wiring.
    Week under test: Mon 2026-12-07 .. Sun 2026-12-13 (Week 50).
    """
    # Seed 3 active distributions + 1 vehicle loan + ownership
    MedallionDistribution.objects.create(medallion_no="2B64", monthly_distribution=Decimal("1300.00"), lender_override="Alma Bank")
    MedallionDistribution.objects.create(medallion_no="9F99", monthly_distribution=Decimal("1300.00"), lender_override="Field Point")
    MedallionDistribution.objects.create(medallion_no="7C11", monthly_distribution=Decimal("1000.00"), lender_override="PenFed")
    MedallionOwnership.objects.create(medallion_no="2B64", owner="Billy M", shares=Decimal("1.0000"))
    VehicleLoan.objects.create(
        vin="5TDYRKEC000003P97",
        medallion_override="2B64",
        make="Toyota",
        model="Sienna",
        loan_amount=Decimal("40000.00"),
        term_length=36,
        origination_date=date(2026, 1, 1),
        maturity_date=date(2029, 1, 1),
        interest_rate=Decimal("0.08750"),
        manual_payment_override=Decimal("-1300.00"),  # weekly = -1300 * 12 / 52 = -300.00
    )

    # Seed pos_mirror.pos_receipt_summaries & pos_weekly_fares via sync_writer_conn
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute("DELETE FROM pos_mirror.pos_weekly_fares;")
        # 2B64 profitable cab on 2026-12-09 (Week 50); V_RECEIPT.PAYMENT is natively negative for driver payouts
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES
            (90001, '2026-12-09', '2B64', '5318178', 'John Driver',
             -1200.00, 3000.00, 950.00, 80.00, 20.00, 50.00, NOW()),
            (90002, '2026-12-10', '9F99', '5760683', 'Jane Driver',
             -900.00, 1000.00, 400.00, 100.00, 50.00, 0.00, NOW());
            """
        )
        # Prior week (2026-12-06) fares from V_triplog -> avg_total_fares = 2900.00
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_weekly_fares (
                week_end, medallions_running, drivers, trips, total_amount, avg_total_fares, synced_at
            ) VALUES ('2026-12-06', 2, 2, 100, 5800.00, 2900.0000, NOW());
            """
        )
    seeded_pos_mirror.commit()

    # Curb Settlement Days testing exact prior-week-anchored offset windows for W50 (Dec 7..13):
    # prev_start = Nov 30, prev_end = Dec 6
    # - 2026-11-30 (inside 0d [Nov 30..Dec 6] ONLY -> sets CC rate = -0.04)
    CurbSettlementDay.objects.create(
        payment_id="CURB-D0",
        receipt_date=date(2026, 11, 30),
        sub_total=Decimal("2500.00"),
        processing_fees=Decimal("-100.00"),
        deductions=Decimal("-50.00"),
        total=Decimal("2350.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - 2026-12-07 (inside +1d govt fees [Dec 1..Dec 7] AND +2d settlement [Dec 2..Dec 8]!)
    CurbSettlementDay.objects.create(
        payment_id="CURB-D1",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("3000.00"),
        processing_fees=Decimal("-120.00"),
        deductions=Decimal("-400.00"),
        total=Decimal("2480.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - 2026-12-08 (inside +2d settlement [Dec 2..Dec 8] ONLY, NOT +1d govt fees!)
    CurbSettlementDay.objects.create(
        payment_id="CURB-D2",
        receipt_date=date(2026, 12, 8),
        sub_total=Decimal("2000.00"),
        processing_fees=Decimal("-80.00"),
        deductions=Decimal("-999.00"),
        total=Decimal("1920.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - 2026-12-10 (W51's settlement — MUST NOT be included in W50!)
    CurbSettlementDay.objects.create(
        payment_id="CURB-W51-NOISE",
        receipt_date=date(2026, 12, 10),
        sub_total=Decimal("99999.00"),
        processing_fees=Decimal("-3333.00"),
        deductions=Decimal("-9999.00"),
        total=Decimal("88888.00"),
        processing_rate=Decimal("-0.033333"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    series = build_weekly_series(as_of=date(2026, 12, 16))
    assert len(series["all_rows"]) == 1
    wk = series["all_rows"][0]
    assert wk["source"] == "LIVE"
    assert wk["week_end"] == date(2026, 12, 13)
    assert wk["meds_paid_out"] == 2
    # +2d from prior week (Dec 2..Dec 8) includes 12/07 + 12/08, excludes 11/30 & 12/10
    assert wk["curb_net"] == Decimal("4400.00")  # 2480 + 1920
    assert wk["total_curb"] == Decimal("5000.00")  # 3000 + 2000
    assert wk["cc_per_med"] == Decimal("2500.0000")  # 5000 / 2
    # +1d from prior week (Dec 1..Dec 7) includes 12/07 (-400), excludes 11/30 & 12/08
    assert wk["govt_fees_per_med"] == Decimal("-200.0000")  # -400 / 2
    # 0d from prior week (Nov 30..Dec 6) includes 11/30 (-0.04)
    assert wk["cc_rate"] == Decimal("-0.0400000000")
    assert wk["reimbursements"] == Decimal("-2100.00")  # -1200 + -900 (native negative)
    assert wk["ez_pass"] == Decimal("-180.00")  # -(80 + 100)
    assert wk["tickets"] == Decimal("-70.00")  # -(20 + 50)
    # Actual lease = (4400 - 2100 - 180 - 70 - (-200)) / 2 = 2250 / 2 = 1125.00
    assert wk["actual_lease_charged"] == Decimal("1125.0000")

    # Live baselines picked up automatically by compute_csuite_snapshot
    snap = compute_csuite_snapshot(as_of=date(2026, 12, 16))
    assert snap["baselines"]["mode"] == "LIVE"
    assert snap["baselines"]["label"] == f"Live Week {wk['week_number']} Baselines"
    assert snap["baselines"]["average_lease_weekly"] == Decimal("1125.0000")

    # Weekly Report & Driver Health contexts build cleanly
    wr = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=date(2026, 12, 16), snapshot=snap)
    assert wr["has_data"] is True
    assert wr["week"]["meds_paid_out"] == 2

    dh = build_driver_health_context(week_end=date(2026, 12, 13), as_of=date(2026, 12, 16), snapshot=snap)
    assert dh["has_data"] is True
    assert dh["metrics"]["credit_cards"] == Decimal("2500.00")
    assert dh["metrics"]["govt_fees"] == Decimal("-200.00")
    assert dh["metrics"]["lease_cost"] == Decimal("-1125.00")
    assert dh["metrics"]["driver_net"] == (
        dh["metrics"]["total_fares"]
        + dh["metrics"]["lease_cost"]
        + dh["metrics"]["govt_fees"]
        + dh["metrics"]["ez_pass"]
        + dh["metrics"]["tickets"]
    )

    # Per-Medallion Weekly P&L exact math: cc + pmt - ez - tix - sav + cc_proc + car + med_lease
    mp = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), as_of=date(2026, 12, 16), snapshot=snap)
    by_med = {r["medallion_no"]: r for r in mp["rows"]}
    assert set(by_med.keys()) == {"2B64", "9F99"}
    # 2B64: 3000 + (-1200) - 80 - 20 - 50 - 120 - 300 - 300 = 930.00
    r_2b64 = by_med["2B64"]
    assert r_2b64["cc_processing"] == Decimal("-120.00")
    assert r_2b64["car_payment"] == Decimal("-300.00")
    assert r_2b64["medallion_lease"] == Decimal("-300.00")
    assert r_2b64["grand_total"] == Decimal("930.00")
    assert r_2b64["owners"] == "Billy M"

    # 9F99: 1000 + (-900) - 100 - 50 - 0 - 40 - 0 - 300 = -390.00 (negative)
    assert by_med["9F99"]["grand_total"] == Decimal("-390.00")

    # Quick filters: negative & no_receipts
    mp_neg = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), filter_mode="negative", as_of=date(2026, 12, 16), snapshot=snap)
    assert [r["medallion_no"] for r in mp_neg["rows"]] == ["9F99"]

    mp_none = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), filter_mode="no_receipts", as_of=date(2026, 12, 16), snapshot=snap)
    assert [r["medallion_no"] for r in mp_none["rows"]] == ["7C11"]


@pytest.mark.django_db
def test_workbook_phase2_preload_preserves_curb_api_rows(tmp_path):
    # Pre-existing CURB_API record for 2026-12-07 MUST NOT be overwritten by workbook XLSX row
    CurbSettlementDay.objects.create(
        payment_id="CURB-LIVE-API-1207",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("550983.75"),
        processing_fees=Decimal("-18775.46"),
        deductions=Decimal("-118428.50"),
        total=Decimal("413674.54"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "Credit Cards Incoming",
                [
                    [("Receipt Date", None), ("Sub Total", None), ("Processing Fees", None), ("Deductions", None), ("Service Fee", None), ("Disbursement Fee", None), ("Total", None), ("Chargebacks", None), ("Rate", None)],
                    [(46363.0, None), (100000.0, None), (-3300.0, None), (-20000.0, None), (-50.0, None), (-0.25, None), (76649.75, None), (0.0, None), (-0.033, None)],
                    [(46364.0, None), (120000.0, None), (-4000.0, None), (-21000.0, None), (-40.0, None), (-0.25, None), (94959.75, None), (-10.0, None), (-0.033333, None)],
                ],
            ),
            (
                "Weekly",
                [
                    [("Week", None), ("Start Date", None), ("End Date", None), ("Curb", None), ("Total Curb", None), ("Med Paid Out", None), ("Actual Lease Charged", None), ("CC RATE", None), ("Current Medallions", None), ("Cash Flow", None)],
                    [(50, None), (46363.0, None), (46369.0, None), (1220861.61, None), (1527246.94, None), (537, None), (952.83, None), (-0.03399, None), (545, None), (11954.74, None)],
                    [(51, None), (46370.0, None), (46376.0, None), (0, None), (0, None), (0, None), ("#DIV/0!", None), ("#DIV/0!", None), (545, None), (0, None)],
                ],
            ),
            (
                "Payments",
                [
                    [("Row", None), ("Amount", None)],
                    [(1, None), (999999, None)],
                ],
            ),
        ]
    )
    wb_file = tmp_path / "qml_phase2_preload.xlsx"
    wb_file.write_bytes(xlsx_bytes)

    res = import_csuite_workbook(wb_file, dry_run=False)
    assert "Payments" in res["skipped_sheets"]
    assert res["counts"]["curb_settlements"] == 2
    assert res["counts"]["weekly_history"] == 1  # Week 51 (Med Paid Out = 0) skipped

    # 2026-12-07 kept CURB_API row untouched; 2026-12-08 added WORKBOOK row
    assert CurbSettlementDay.objects.get(receipt_date=date(2026, 12, 7)).payment_id == "CURB-LIVE-API-1207"
    assert CurbSettlementDay.objects.get(receipt_date=date(2026, 12, 8)).payment_id == "XLSX-2026-12-08"
    assert WeeklyFinancialHistory.objects.filter(week_end=date(2026, 12, 13)).exists()


@pytest.mark.django_db
def test_csuite_phase2_tabs_print_exports_and_curb_sync_rbac(client, seeded_pos_mirror, monkeypatch):
    admin_no_fin = _make_user("cs2_admin_nofin", "Admin", grant_all_ops=True)
    fin_ro = _make_user("cs2_fin_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    fin_edit = _make_user("cs2_fin_edit", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT)

    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 12, 7),
        week_end=date(2026, 12, 13),
        week_number=50,
        curb_net=Decimal("1220861.61"),
        total_curb=Decimal("1527246.94"),
        meds_paid_out=537,
        actual_lease_charged=Decimal("952.8300"),
        cc_rate=Decimal("-0.033990"),
        current_medallions=545,
        cash_flow=Decimal("11954.74"),
        avg_total_fares=Decimal("2985.8300"),
        govt_fees_per_med=Decimal("-466.6200"),
    )

    dash_url = reverse("csuite:dashboard")
    sync_url = reverse("csuite:sync_curb_payments")
    print_url = reverse("csuite:weekly_report_print")
    phase2_tabs = ("weekly_report", "weekly_pnl", "driver_health", "medallion_pnl")
    phase2_exports = (
        reverse("csuite:export_weekly_pnl"),
        reverse("csuite:export_curb_settlements"),
        reverse("csuite:export_medallion_pnl"),
    )

    # 1. Non-superuser Admin without Finance Gate -> 403 everywhere
    client.force_login(admin_no_fin)
    for tab in phase2_tabs:
        assert client.get(dash_url, {"tab": tab}).status_code == 403
    assert client.get(print_url).status_code == 403
    for exp_url in phase2_exports:
        assert client.get(exp_url).status_code == 403
    assert client.post(sync_url, {"days": "14"}).status_code == 403

    # 2. Finance READ_ONLY -> 200 on all 4 tabs, Print Brief, and 3 CSVs; 403 on Sync Curb POST
    client.force_login(fin_ro)
    for tab in phase2_tabs:
        r = client.get(dash_url, {"tab": tab})
        assert r.status_code == 200
        html = r.content.decode()
        assert 'data-readonly-banner="true"' in html
        assert "Sync Curb Payments" not in html
    assert client.get(print_url).status_code == 200
    for exp_url in phase2_exports:
        assert client.get(exp_url).status_code == 200
    assert client.post(sync_url, {"days": "14"}).status_code == 403

    # 3. Finance EDIT -> can trigger Sync Curb Payments POST
    monkeypatch.setattr(
        "apps.csuite.views.sync_csuite_curb_payments",
        lambda days=14, actor=None: {
            "skipped": False,
            "start_date": "2026-12-01",
            "end_date": "2026-12-14",
            "settlements_synced": 5,
            "chargebacks_synced": 1,
            "errors": [],
        },
    )
    client.force_login(fin_edit)
    resp_sync = client.post(sync_url, {"days": "14", "next_tab": "weekly_pnl", "sub": "settlements"})
    assert resp_sync.status_code == 302
    assert "tab=weekly_pnl" in resp_sync["Location"]


@pytest.mark.django_db
def test_exact_545_car_workbook_parity_and_preview_immunity_to_partial_live_receipts(
    tmp_path, seeded_pos_mirror
):
    """
    Regression test asserting exact QML - CSUITE FINANCIALS.xlsx parity for:
    - current_cars=545, inventory_cars=5, cars_running=540
    - Medallion Lease Income = $27,320,629.19
    - Inventory of Cars = -$250,647.97
    - Claim Service ($648,000), Parts (-$1,490,400), Claims Paid out To Drivers (-$97,200),
      Parking Tickets Consulting (-$74,520), Towing (-$51,840), Garage Parts (-$32,400),
      Driver Referral Fees (-$22,680)
    - Credit Card Processing Fees = -$2,639,071.96
    - Future Cars = -$2,422,960.00 (retirement_years=8 inferred from Cars Retiring formula even if DB had 7)
    - Dry-run preview stays 100% immune to partial mid-week pos_receipt_summaries in pos_mirror.
    """
    # Pre-pollute CsuiteSettings with stale retirement_years=7 and live baselines ON
    cfg = CsuiteSettings.get_solo()
    cfg.retirement_years = Decimal("7.00")
    cfg.use_live_weekly_baselines = True
    cfg.save()

    # Pre-seed a partial live receipt week in pos_mirror (only 2 cabs out of 545!)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES
            (998001, '2026-12-11', '001A', '5318178', 'Partial Cab 1', 100.00, 1500.00, 900.00, 10.00, 0.00, 0.00, NOW()),
            (998002, '2026-12-12', '002A', '5760683', 'Partial Cab 2', 100.00, 1500.00, 900.00, 10.00, 0.00, 0.00, NOW());
            """
        )
    seeded_pos_mirror.commit()

    # Build 545-medallion synthetic workbook with exact Week 50 Growth Financials & Recurring_Expenses
    dist_rows = [[("Medallion", None), ("Corporation", None), ("Monthly Distribution", None), ("Lender", None)]]
    for i in range(1, 546):
        dist_rows.append([(f"{i:03d}A", None), ("Corp", None), (600, None), ("", None)])

    xlsx_bytes = _build_minimal_xlsx(
        [
            ("Distributions", dist_rows),
            (
                "Growth Financials",
                [
                    [
                        ("Current Cars", None),
                        ("1 Year Ago", None),
                        ("Target Growth Rate", None),
                        ("Inventory Rate", None),
                        ("Average Lease", None),
                        ("Hybrid Cost", None),
                        ("WAV Cost", None),
                        ("Cars Retiring", None),
                        ("CarLoan Interest Rate", None),
                    ],
                    [
                        (545, None),
                        (550, None),
                        (0.1, None),
                        (0.009833203358051237, None),
                        (964.0306702312155, None),
                        (64000, None),
                        (64000, None),
                        (68.125, "GrowthFinancials[Current Cars]/8"),
                        (0.0875, None),
                    ],
                ],
            ),
            (
                "WeeklyInfo2",
                [
                    [("Header", None)],
                    [(None, None)],
                    [("Week Ending:", None), (46369.0, None)],
                    [(None, None)],
                    [("CC/Medallion AVG:", None), (2844.03527, None), ("CC Processing Rate:", None), (-0.03398982764447547, None)],
                ],
            ),
            (
                "Weekly",
                [
                    [
                        ("Week", None),
                        ("Start Date", None),
                        ("End Date", None),
                        ("Med Paid Out", None),
                        ("Actual Lease Charged", None),
                        ("Average Lease", None),
                        ("CC/Med AVG", None),
                        ("CC RATE", None),
                        ("Current Medallions", None),
                        ("Total Curb", None),
                    ],
                    [
                        (50, None),
                        (46363.0, None),
                        (46369.0, None),
                        (537, None),
                        (952.8299, None),
                        (964.0306702312155, None),
                        (2765.063864709585, None),
                        (-0.03398982764447547, None),
                        (545, None),
                        (1527246.94, None),
                    ],
                ],
            ),
            (
                "Recurring_Expenses",
                [
                    [("Account", None), ("Per_Car", None), ("Monthly", None), ("Annual", None), ("Description", None), ("Occurance", None), ("Type", None)],
                    [("Medallion Lease Income", None), (4177.4662, None), (2276719.10, None), (27320629.19, None), ("Lease", None), ("Monthly", None), ("Medallion Income", None)],
                    [("TIF & Hack Ups", None), (0.0, None), (238552.08, None), (2862625.00, None), ("TIF", None), ("Annual", None), ("Medallion Income", None)],
                    [("Claim Service", None), (100.0, None), (54000.00, "B4*'Growth Financials'!$G$2"), (648000.00, None), ("Claims", None), ("Monthly", None), ("Medallion Income", None)],
                    [("Claims Paid out To Drivers", None), (0.0, None), (-8100.00, "-C4*0.15"), (-97200.00, None), ("Claims Out", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Inventory of Cars", None), (-4177.4662, None), (-20887.33, None), (-250647.97, None), ("Inv", None), ("Monthly", None), ("Inventory", None)],
                    [("Parts", None), (-230.0, None), (-124200.00, "B7*'Growth Financials'!$G$2"), (-1490400.00, None), ("Parts", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Parking Tickets Consulting", None), (-11.5, None), (-6210.00, "B8*'Growth Financials'!$G$2"), (-74520.00, None), ("Tickets", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Towing", None), (-8.0, None), (-4320.00, "B9*'Growth Financials'!$G$2"), (-51840.00, None), ("Towing", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Garage Parts", None), (-5.0, None), (-2700.00, "B10*'Growth Financials'!$G$2"), (-32400.00, None), ("Garage", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Driver Referral Fees", None), (-3.5, None), (-1890.00, "B11*'Growth Financials'!$G$2"), (-22680.00, None), ("Referral", None), ("Monthly", None), ("Medallion Expense", None)],
                    [("Credit Card Processing Fees", None), (-407.2642, None), (-219922.66, None), (-2639071.96, None), ("CC Fees", None), ("Monthly", None), ("Curb", None)],
                    [("Executive Distributions", None), (0.0, None), (-156000.00, "D13/12"), (-1872000.00, "-18000*2*52"), ("Exec Dist", None), ("Weekly", None), ("Executive Distributions", None)],
                    [("Future Cars", None), (0.0, None), (-201913.33, "D14/12"), (-2422960.00, None), ("Capex", None), ("Annual", None), ("Medallion Expense", None)],
                ],
            ),
        ]
    )

    wb_file = tmp_path / "qml_exact_545.xlsx"
    wb_file.write_bytes(xlsx_bytes)

    # 1. Dry-run preview must have ZERO line variances > $1.00 even with partial live receipts present
    preview = import_csuite_workbook(wb_file, dry_run=True)
    assert preview["line_variances"] == []

    # 2. Commit and verify exact growth counts and every single dollar figure
    import_csuite_workbook(wb_file, dry_run=False)
    cfg_after = CsuiteSettings.get_solo()
    assert cfg_after.retirement_years == Decimal("8.00")
    assert cfg_after.use_live_weekly_baselines is False
    assert cfg_after.link_live_tif_forecast is False

    snap = compute_csuite_snapshot()
    assert snap["growth"]["current_cars"] == 545
    assert snap["growth"]["inventory_cars"] == 5
    assert snap["growth"]["cars_running"] == 540

    by_acct = {r["account"]: r for r in snap["budget"]["rows"]}
    assert by_acct["Medallion Lease Income"]["annual"] == Decimal("27320629.19")
    assert by_acct["Inventory of Cars"]["annual"] == Decimal("-250647.97")
    assert by_acct["TIF & Hack Ups"]["annual"] == Decimal("2862625.00")
    assert by_acct["Claim Service"]["annual"] == Decimal("648000.00")
    assert by_acct["Claims Paid out To Drivers"]["annual"] == Decimal("-97200.00")
    assert by_acct["Parts"]["annual"] == Decimal("-1490400.00")
    assert by_acct["Parking Tickets Consulting"]["annual"] == Decimal("-74520.00")
    assert by_acct["Towing"]["annual"] == Decimal("-51840.00")
    assert by_acct["Garage Parts"]["annual"] == Decimal("-32400.00")
    assert by_acct["Driver Referral Fees"]["annual"] == Decimal("-22680.00")
    assert by_acct["Credit Card Processing Fees"]["annual"] == Decimal("-2639071.96")
    assert by_acct["Executive Distributions"]["annual"] == Decimal("-1872000.00")
    assert by_acct["Future Cars"]["annual"] == Decimal("-2422960.00")


@pytest.mark.django_db
def test_week50_end_to_end_reconciliation_curb_offsets_self_insurance_driver_health_and_in_progress(
    seeded_pos_mirror,
):
    """
    End-to-end Week 50 (2026-12-07..2026-12-13) reconciliation against QML - CSUITE FINANCIALS.xlsx:
    - Curb Net == $1,220,861.61 using Dec 2..Dec 8 (NOT Dec 9..Dec 15)
    - Reimbursements == -$711,075.49 (native negative V_RECEIPT.PAYMENT)
    - Self Insurance Claims == -$3,846.15 (-$200,000 / 52)
    - Cash Flow == $11,954.74 (within $0.05)
    - Govt Fees / Med == -$466.62 using Dec 1..Dec 7
    - Driver Health: Cash = avg_net_cash (~$150.91), Total Fares (~$2,994.95), Driver Net (~$1,484.19)
    - Historical current_medallions preserved on past weeks & W51 (Dec 14..Dec 20) tagged IN PROGRESS.
    """
    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.save()

    # Seed RecurringLineItem categories matching Week 50 exact weekly run-rate figures (annual = weekly * 52)
    RecurringLineItem.objects.create(
        account="Other Income Bundle",
        category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("4413126.40"),  # /52 = 84,867.82
    )
    RecurringLineItem.objects.create(
        account="Medallion Expense Bundle",
        category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-13367347.39"),  # /52 = -257,064.37
    )
    RecurringLineItem.objects.create(
        account="Overhead Bundle",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-5318058.88"),  # /52 = -102,270.36
    )
    RecurringLineItem.objects.create(
        account="Loans Bundle",
        category="Loans",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-6085477.72"),  # /52 = -117,028.42
    )
    RecurringLineItem.objects.create(
        account="Self Insurance Claims",
        category="Self Insurance Claims",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-200000.00"),  # /52 = -3,846.15
    )
    RecurringLineItem.objects.create(
        account="Excess Medallion Lease",
        category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-907900.44"),  # /52 = -17,459.62
    )
    RecurringLineItem.objects.create(
        account="Executive Distributions",
        category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-36000.00"),  # /52 = -36,000.00
    )
    RecurringLineItem.objects.create(
        account="Credit Card Processing Fees",
        category="Curb",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-2647510.17"),  # /52 = -50,913.66 -> actual_lease = 952.83
    )

    # Historical Week 49 (current_medallions=544) & Week 50 (current_medallions=545) archive records
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 11, 30),
        week_end=date(2026, 12, 6),
        week_number=49,
        curb_net=Decimal("1000000.00"),
        total_curb=Decimal("1200000.00"),
        meds_paid_out=539,
        actual_lease_charged=Decimal("925.7090"),
        cc_rate=Decimal("-0.034037"),
        current_medallions=544,
        cash_flow=Decimal("-5000.00"),
    )
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 12, 7),
        week_end=date(2026, 12, 13),
        week_number=50,
        curb_net=Decimal("1220861.61"),
        total_curb=Decimal("1527246.94"),
        meds_paid_out=537,
        actual_lease_charged=Decimal("952.8299"),
        cc_rate=Decimal("-0.033990"),
        current_medallions=545,
        cash_flow=Decimal("11954.74"),
        is_locked=False,
    )

    # Seed 537 distinct medallions in pos_receipt_summaries for Week 50 (Dec 7..13)
    # totaling payment_amount = -711075.49, ez_pass = 41668.12, tickets = 7362.14
    # PLUS 1 receipt in W51 (Dec 14) to verify IN PROGRESS handling on as_of=2026-12-14.
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute("DELETE FROM pos_mirror.pos_weekly_fares;")
        # 1 lead medallion carrying exact totals + 536 sibling medallions (zero amounts) -> 537 paid out
        rows_to_insert = [
            (
                500001,
                date(2026, 12, 7),
                "M001",
                "500001",
                "Lead Driver",
                Decimal("-711075.49"),
                Decimal("1527246.94"),
                Decimal("512631.69"),
                Decimal("41668.12"),
                Decimal("7362.14"),
                Decimal("0.00"),
            )
        ]
        for idx in range(2, 538):
            rows_to_insert.append(
                (
                    500000 + idx,
                    date(2026, 12, 9),
                    f"M{idx:03d}",
                    f"500{idx:03d}",
                    f"Driver {idx}",
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                )
            )
        # W51 in-progress receipt on Monday Dec 14
        rows_to_insert.append(
            (
                510001,
                date(2026, 12, 14),
                "M001",
                "500001",
                "Lead Driver",
                Decimal("-1253.02"),
                Decimal("2800.00"),
                Decimal("950.00"),
                Decimal("40.00"),
                Decimal("0.00"),
                Decimal("25.00"),
            )
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            rows_to_insert,
        )
        # Prior week (2026-12-06) fares from V_triplog -> avg_total_fares = 2985.8324
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_weekly_fares (
                week_end, medallions_running, drivers, trips, total_amount, avg_total_fares, synced_at
            ) VALUES ('2026-12-06', 537, 537, 50000, 1603391.99, 2985.8324, NOW());
            """
        )
    seeded_pos_mirror.commit()

    # Seed CurbSettlementDay across Nov 30..Dec 11:
    # - Nov 30 (in 0d window [Nov 30..Dec 6] ONLY -> sets cc_rate = -0.033990)
    CurbSettlementDay.objects.create(
        payment_id="W50-NOV30",
        receipt_date=date(2026, 11, 30),
        sub_total=Decimal("100000.00"),
        processing_fees=Decimal("-3399.00"),
        deductions=Decimal("-10000.00"),
        total=Decimal("86601.00"),
        processing_rate=Decimal("-0.033990"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - Dec 1 (in +1d govt fees [Dec 1..Dec 7] ONLY, NOT +2d settlement [Dec 2..Dec 8]!)
    CurbSettlementDay.objects.create(
        payment_id="W50-DEC01",
        receipt_date=date(2026, 12, 1),
        sub_total=Decimal("200000.00"),
        processing_fees=Decimal("-6798.00"),
        deductions=Decimal("-50577.50"),  # Dec 1 (-50577.50) + Dec 7 (-200000.00) = -250577.50 -> /537 = -466.6248
        total=Decimal("142624.50"),
        processing_rate=Decimal("-0.033990"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - Dec 7 (in BOTH +1d [Dec 1..Dec 7] AND +2d [Dec 2..Dec 8])
    CurbSettlementDay.objects.create(
        payment_id="W50-DEC07",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("1000000.00"),
        processing_fees=Decimal("-33990.00"),
        deductions=Decimal("-200000.00"),
        total=Decimal("766010.00"),
        processing_rate=Decimal("-0.033990"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - Dec 8 (in +2d [Dec 2..Dec 8] ONLY -> completes Dec 2..8 Curb Net = 766010 + 454851.61 = 1,220,861.61
    #   and Total Curb = 1,000,000 + 527,246.94 = 1,527,246.94!)
    CurbSettlementDay.objects.create(
        payment_id="W50-DEC08",
        receipt_date=date(2026, 12, 8),
        sub_total=Decimal("527246.94"),
        processing_fees=Decimal("-17921.12"),
        deductions=Decimal("-54474.21"),
        total=Decimal("454851.61"),
        processing_rate=Decimal("-0.033990"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    # - Dec 10 (W51 settlement — MUST NOT leak into W50!)
    CurbSettlementDay.objects.create(
        payment_id="W51-DEC10",
        receipt_date=date(2026, 12, 10),
        sub_total=Decimal("600000.00"),
        processing_fees=Decimal("-20400.00"),
        deductions=Decimal("-80554.75"),
        total=Decimal("499045.25"),
        processing_rate=Decimal("-0.034000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    as_of_mon = date(2026, 12, 14)
    series = build_weekly_series(as_of=as_of_mon)
    by_end = {r["week_end"]: r for r in series["all_rows"]}

    # W51 (Dec 14..20) is clearly marked IN PROGRESS and NOT picked as default completed week
    w51 = by_end[date(2026, 12, 20)]
    assert w51["is_in_progress"] is True
    assert series["latest"]["week_end"] == date(2026, 12, 13)

    # W50 exact reconciliation
    w50 = by_end[date(2026, 12, 13)]
    assert w50["source"] == "LIVE"
    assert w50["is_in_progress"] is False
    assert w50["current_medallions"] == 545
    assert by_end[date(2026, 12, 6)]["current_medallions"] == 544
    assert w50["curb_net"] == Decimal("1220861.61")
    assert w50["total_curb"] == Decimal("1527246.94")
    assert w50["reimbursements"] == Decimal("-711075.49")
    assert w50["self_insurance"] == Decimal("-3846.15")
    assert abs(w50["cash_flow"] - Decimal("11954.74")) <= Decimal("0.05")
    assert abs(w50["govt_fees_per_med"] - Decimal("-466.6248")) <= Decimal("0.01")
    assert abs(w50["cc_rate"] - Decimal("-0.033990")) <= Decimal("0.000001")

    # Weekly Report & Driver Health default to completed W50 (skipping W51 IN PROGRESS)
    wr = build_weekly_report_context(as_of=as_of_mon)
    assert wr["week"]["week_end"] == date(2026, 12, 13)

    dh = build_driver_health_context(as_of=as_of_mon)
    assert dh["week"]["week_end"] == date(2026, 12, 13)
    assert abs(dh["metrics"]["credit_cards"] - Decimal("2844.04")) <= Decimal("0.02")
    assert abs(dh["metrics"]["cash"] - Decimal("150.91")) <= Decimal("0.10")
    assert abs(dh["metrics"]["total_fares"] - Decimal("2994.95")) <= Decimal("0.10")
    assert abs(dh["metrics"]["govt_fees"] - Decimal("-466.62")) <= Decimal("0.02")
    assert abs(dh["metrics"]["driver_net"] - Decimal("1484.19")) <= Decimal("0.10")

    # Per-Medallion P&L on W51 uses native negative payment_amount (-1253.02) and subtracts savings (25.00)
    # W51 prior week (Dec 7..13) avg rate = (-0.033990 + -0.033990 + -0.034000) / 3 = -0.0339933333
    # -> cc_proc = 2800 * -0.0339933333 = -95.18 -> grand_total = 2800 - 1253.02 - 40 - 25 - 95.18 = 1386.80
    mp_w51 = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 20), as_of=as_of_mon)
    row_m001 = next(r for r in mp_w51["rows"] if r["medallion_no"] == "M001")
    assert row_m001["payment_amount"] == Decimal("-1253.02")
    assert row_m001["cc_processing"] == Decimal("-95.18")
    assert row_m001["grand_total"] == Decimal("1386.80")


# ============================================================================
# Part 2 & 3 Tests: Loan Autofill APIs, Bekman's Medallion Sync & Tie-In
# ============================================================================

@pytest.mark.django_db
def test_loan_autofill_apis_and_server_side_form_normalization(client, seeded_pos_mirror):
    fin_edit = _make_user(
        "cs_autofill_edit",
        "Operations",
        has_finance_access=True,
        csuite_level=ACCESS_EDIT,
    )
    client.force_login(fin_edit)

    # Seed a distribution for active medallion 2B14 (2023 TOYOTA SIENNA, VIN 5TDKRKEC8PS100102 in seeded_pos_mirror)
    MedallionDistribution.objects.create(
        medallion_no="2B14",
        corporation="2B14 Transit LLC",
        monthly_distribution=Decimal("1250.00"),
    )

    # 1. Bekman's lookup API by VIN & by Medallion
    resp_vin = client.get(reverse("csuite:lookup_asset_api"), {"vin": "5tdkrkec8ps100102"})
    assert resp_vin.status_code == 200
    vin_data = resp_vin.json()
    assert vin_data["found"] is True
    assert vin_data["medallion_no"] == "2B14"
    assert vin_data["is_wav"] is True
    assert vin_data["vehicle_year"] == 2023
    assert "SIENNA" in vin_data["model"].upper()

    resp_med = client.get(reverse("csuite:lookup_asset_api"), {"medallion": "2b14"})
    assert resp_med.status_code == 200
    med_data = resp_med.json()
    assert med_data["found"] is True
    assert med_data["company"] == "2B14 Transit LLC"
    assert med_data["monthly_distribution"] == "1250.00"

    # 2. Exact Vehicle Loan preview math: $32,168 price / $55 fee / 70% LTV / 36 mo / 10.5%
    resp_vprev = client.get(
        reverse("csuite:loan_preview_api"),
        {
            "loan_type": "vehicle",
            "purchase_price": "32168.00",
            "fee_collected": "55.00",
            "term_length": "36",
            "origination_date": "2024-06-15",
            "interest_rate": "10.50",
            "as_of": "2026-06-15",
        },
    )
    assert resp_vprev.status_code == 200
    vp = resp_vprev.json()
    assert vp["loan_amount"] == "22572.60"
    assert vp["down_payment"] == "9595.40"
    assert vp["monthly_payment"] == "-733.66"
    assert vp["maturity_date"] == "2027-06-15"
    assert vp["payments_left"] == 13

    # 3. Exact Medallion Loan preview math (2B64) with positive monthly_payment auto-normalized
    resp_mprev = client.get(
        reverse("csuite:loan_preview_api"),
        {
            "loan_type": "medallion",
            "initial_note": "200000.00",
            "term_length": "60",
            "origination_date": "2023-06-15",
            "monthly_payment": "1024.21",
            "note_a_interest_rate": "4.00",
            "note_b_balloon": "-15000.00",
            "as_of": "2026-06-15",
        },
    )
    assert resp_mprev.status_code == 200
    mp = resp_mprev.json()
    assert mp["maturity_date"] == "2028-06-15"
    assert mp["monthly_payment"] == "-1024.21"
    assert mp["payments_left"] == 25
    expected_fv = excel_fv(0.04 / 12, 61, -1024.21, 200000.00)
    expected_pv = excel_pv(0.04 / 12, 25, -1024.21, expected_fv)
    assert abs(Decimal(mp["note_a_balloon"]) - expected_fv) <= Decimal("0.05")
    assert abs(Decimal(mp["current_balance"]) - expected_pv) <= Decimal("0.05")

    # 4. POST VehicleLoan omitting loan_amount, down_payment, maturity_date -> server autofills accurately
    resp_vpost = client.post(
        reverse("csuite:vehicle_loan_create"),
        {
            "vin": "5TDKRKEC8PS100102",
            "vehicle_year": "2023",
            "make": "Toyota",
            "model": "Sienna",
            "purchase_price": "32168.00",
            "fee_collected": "55.00",
            "lender": "Alma Bank",
            "loan_number": "VL-AUTO-1",
            "term_length": "36",
            "origination_date": "2024-06-15",
            "interest_rate": "10.50",
            "is_active": "on",
        },
    )
    assert resp_vpost.status_code == 302
    vl = VehicleLoan.objects.get(loan_number="VL-AUTO-1")
    assert vl.loan_amount == Decimal("22572.60")
    assert vl.down_payment == Decimal("9595.40")
    assert vl.interest_rate == Decimal("0.10500")
    assert vl.maturity_date == date(2027, 6, 15)
    assert vl.is_wav is True

    # 5. POST MedallionLoan with positive monthly_payment & percentage rate -> server normalizes & computes maturity
    resp_mpost = client.post(
        reverse("csuite:medallion_loan_create"),
        {
            "medallion_no": "2B14",
            "lender": "Alma Bank",
            "loan_number": "ML-AUTO-1",
            "initial_note": "200000.00",
            "term_length": "60",
            "origination_date": "2023-06-15",
            "monthly_payment": "1024.21",
            "note_a_interest_rate": "4.00",
            "is_active": "on",
        },
    )
    assert resp_mpost.status_code == 302
    ml = MedallionLoan.objects.get(loan_number="ML-AUTO-1")
    assert ml.monthly_payment == Decimal("-1024.21")
    assert ml.note_a_interest_rate == Decimal("0.04000")
    assert ml.maturity_date == date(2028, 6, 15)
    assert ml.company == "2B14 Transit LLC"


@pytest.mark.django_db
def test_bekmans_medallion_sync_needs_setup_departed_preservation_and_empty_guard(sync_writer_conn):
    from apps.csuite.forms import MedallionDistributionForm
    from apps.csuite.services import (
        build_medallion_reconciliation_matrix,
        sync_csuite_medallions_from_bekmans,
    )

    # 1. Empty-mirror safety guard: 0 ACTIVE PosMedallions -> skipped=True, existing rows untouched
    with sync_writer_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions;")
    sync_writer_conn.commit()

    preloaded_zero = MedallionDistribution.objects.create(
        medallion_no="1P01",
        corporation="Preloaded Zero Corp",
        monthly_distribution=Decimal("0.00"),
        is_active=True,
        needs_setup=False,
    )
    res_empty = sync_csuite_medallions_from_bekmans()
    assert res_empty["skipped"] is True
    preloaded_zero.refresh_from_db()
    assert preloaded_zero.is_active is True

    # 2. Seed 2 ACTIVE Bekman's medallions (1P01 preloaded $0 + 2N02 brand new) and 1 departed (9D09)
    MedallionDistribution.objects.create(
        medallion_no="9D09",
        corporation="Departed LLC",
        monthly_distribution=Decimal("900.00"),
        is_active=True,
        needs_setup=False,
    )
    MedallionLoan.objects.create(
        medallion_no="9D09",
        lender="Alma Bank",
        initial_note=Decimal("100000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-800.00"),
        note_a_interest_rate=Decimal("0.04000"),
        is_active=True,
    )
    MedallionOwnership.objects.create(medallion_no="1P01", owner="Billy M", shares=Decimal("1.0000"))

    with sync_writer_conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, vin, plate, make_year, maker, model, status_id, status,
                owner_id, owner_name, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 'ACTIVE', %s, %s, NOW());
            """,
            [
                (88101, "1P01", "VIN1P010000000001", "T101", "2024", "TOYOTA", "CAMRY", 501, "Preloaded Zero Corp"),
                (88102, "2N02", "VIN2N020000000002", "T102", "2025", "TOYOTA", "SIENNA", 502, "New WAV Corp"),
            ],
        )
    sync_writer_conn.commit()

    try:
        res = sync_csuite_medallions_from_bekmans()
        assert res["skipped"] is False
        assert res["created_count"] == 1
        assert res["deactivated_count"] == 1

        # Preloaded $0 distribution (needs_setup=False) stays active & NOT flagged
        preloaded_zero.refresh_from_db()
        assert preloaded_zero.is_active is True
        assert preloaded_zero.needs_setup is False

        # Brand new medallion auto-added with needs_setup=True
        new_dist = MedallionDistribution.objects.get(medallion_no="2N02")
        assert new_dist.is_active is True
        assert new_dist.needs_setup is True
        assert new_dist.corporation == "New WAV Corp"

        # Departed medallion marked inactive (NOT deleted!)
        dep_dist = MedallionDistribution.objects.get(medallion_no="9D09")
        assert dep_dist.is_active is False

        # Verify reconciliation matrix flags
        matrix = build_medallion_reconciliation_matrix(filter_mode="gaps")
        by_med = {r["medallion_no"]: r for r in matrix["rows"]}
        assert "1P01" not in by_med  # Preloaded $0 + 100% ownership + non-WAV -> 0 gaps!
        assert by_med["2N02"]["dist_needs_setup"] is True
        assert by_med["2N02"]["missing_ownership"] is True
        assert by_med["2N02"]["tif_missing_wav"] is True
        assert by_med["9D09"]["departed_open_records"] is True

        # Editing 2N02 distribution via form clears needs_setup automatically
        form = MedallionDistributionForm(
            data={
                "medallion_no": "2N02",
                "corporation": "New WAV Corp",
                "monthly_distribution": "1100.00",
                "is_active": "on",
            },
            instance=new_dist,
        )
        assert form.is_valid(), form.errors
        form.save()
        new_dist.refresh_from_db()
        assert new_dist.needs_setup is False
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id IN (88101, 88102);")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_fleet_medallions_tab_csv_sync_action_and_ops_scorecard_finance_gate(
    client, seeded_pos_mirror
):
    from apps.pos_mirror.models import PosMedallion
    from apps.tif.models import TifEnrollment
    from apps.tif.services import sync_tif_enrollments_from_bekmans

    admin_no_fin = _make_user("cs_med_admin_nofin", "Admin", grant_all_ops=True)
    fin_ro = _make_user(
        "cs_med_fin_ro",
        "Operations",
        has_finance_access=True,
        csuite_level=ACCESS_READ_ONLY,
    )
    fin_edit = _make_user(
        "cs_med_fin_edit",
        "Operations",
        has_finance_access=True,
        csuite_level=ACCESS_EDIT,
    )

    dash_url = reverse("csuite:dashboard")
    sync_url = reverse("csuite:sync_medallions")
    csv_url = reverse("csuite:export_medallions")
    lookup_url = reverse("csuite:lookup_asset_api")
    preview_url = reverse("csuite:loan_preview_api")

    # 1. Non-superuser Admin WITHOUT Finance Gate -> 403 everywhere and NO C-Suite card on /ops/
    client.force_login(admin_no_fin)
    assert client.get(dash_url, {"tab": "medallions"}).status_code == 403
    assert client.get(lookup_url, {"medallion": "2B14"}).status_code == 403
    assert client.get(preview_url, {"loan_type": "vehicle"}).status_code == 403
    assert client.get(csv_url).status_code == 403
    assert client.post(sync_url).status_code == 403
    ops_nofin_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "C-Suite Medallion Sync" not in ops_nofin_html

    # 2. Finance READ_ONLY -> 200 on tab, APIs, CSV; 403 on POST sync; sees C-Suite scorecard card when gaps exist
    client.force_login(fin_ro)
    resp_ro_tab = client.get(dash_url, {"tab": "medallions"})
    assert resp_ro_tab.status_code == 200
    assert "Sync Fleet Medallions" not in resp_ro_tab.content.decode("utf-8")
    assert client.get(lookup_url, {"medallion": "2B14"}).status_code == 200
    assert client.get(preview_url, {"loan_type": "vehicle"}).status_code == 200
    resp_csv = client.get(csv_url)
    assert resp_csv.status_code == 200
    assert "text/csv" in resp_csv["Content-Type"]
    assert client.post(sync_url).status_code == 403

    ops_ro_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "C-Suite Medallion Sync" in ops_ro_html

    # 3. Finance EDIT -> POST sync runs both C-Suite & TIF sync cleanly
    client.force_login(fin_edit)
    resp_sync = client.post(sync_url, {"next_tab": "medallions"})
    assert resp_sync.status_code == 302
    assert TifEnrollment.objects.filter(medallion_no="2B14").exists()

    # 4. Resolve all gaps for seeded active medallions -> C-Suite Medallion Sync card hides cleanly on /ops/
    sync_tif_enrollments_from_bekmans(send_emails=False)
    MedallionDistribution.objects.all().update(needs_setup=False)
    for pm in PosMedallion.objects.filter(status__iexact="ACTIVE"):
        med = pm.medallion_no.strip().upper()
        if not MedallionOwnership.objects.filter(medallion_no=med).exists():
            MedallionOwnership.objects.create(medallion_no=med, owner="Billy M", shares=Decimal("1.0000"))

    ops_clean_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "C-Suite Medallion Sync" not in ops_clean_html


@pytest.mark.django_db
def test_office_liability_and_wc_remain_manual_and_separate_from_fleet_insurance():
    """Office/Overhead Liability & Workers' Comp stay manual even when Fleet/Driver live insurance links are ON."""
    from apps.csuite.importer import _classify_recurring_line
    from apps.insurance.models import LiabilityPolicy, WorkersCompPolicy

    MedallionDistribution.objects.create(medallion_no="1A32", monthly_distribution=Decimal("1000.00"))
    LiabilityPolicy.objects.create(
        policy_number="CA10000001-2026",
        medallion_no="1A32",
        insured_name="Harbor Cab",
        lease_type="DOV",
        annual_premium=Decimal("9994.81"),
        is_active=True,
    )
    WorkersCompPolicy.objects.create(
        policy_number="203WC09583",
        insured_name="QML Fleet WC",
        pay_plan="10PAY",
        annual_premium=Decimal("4000.00"),
        is_active=True,
    )

    RecurringLineItem.objects.create(
        sort_order=10,
        account="Insurance: Liability",
        category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE,
        per_car_amount=Decimal("-700.0000"),
    )
    RecurringLineItem.objects.create(
        sort_order=20,
        account="Insurance: Workers Comp",
        category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_WORKERS_COMP,
        annual_amount=Decimal("-999999.00"),
    )
    # Office/Overhead lines in manual FIXED_MONTHLY mode
    RecurringLineItem.objects.create(
        sort_order=30,
        account="Insurance: Liability - Office",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_MONTHLY,
        monthly_amount=Decimal("-450.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=40,
        account="Insurance: Workers Comp - Office",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_MONTHLY,
        monthly_amount=Decimal("-320.00"),
    )
    # Defensive edge case: unmigrated Office row mistakenly tagged LINKED_* still evaluates manually
    RecurringLineItem.objects.create(
        sort_order=50,
        account="Liability Insurance (Office Building)",
        category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE,
        monthly_amount=Decimal("-250.00"),
    )

    cfg = CsuiteSettings.get_solo()
    cfg.link_live_liability_insurance = True
    cfg.link_live_workers_comp = True
    cfg.save()

    snap = compute_csuite_snapshot()
    by_acct = {r["account"]: r for r in snap["budget"]["rows"]}

    # Fleet/Driver lines pull live Insurance Financials totals
    assert by_acct["Insurance: Liability"]["per_car"] == Decimal("-757.94")
    assert by_acct["Insurance: Workers Comp"]["annual"] == Decimal("-4000.00")

    # Office/Overhead lines stay strictly manual
    assert by_acct["Insurance: Liability - Office"]["monthly"] == Decimal("-450.00")
    assert by_acct["Insurance: Liability - Office"]["annual"] == Decimal("-5400.00")
    assert by_acct["Insurance: Workers Comp - Office"]["monthly"] == Decimal("-320.00")
    assert by_acct["Insurance: Workers Comp - Office"]["annual"] == Decimal("-3840.00")
    assert by_acct["Liability Insurance (Office Building)"]["annual"] == Decimal("-3000.00")

    # Workbook importer classification preserves manual mode for Office/Overhead lines
    office_liab = _classify_recurring_line(
        account="Insurance: Liability - Office",
        category="Overhead",
        occurrence="Monthly",
        per_car_meta=None,
        monthly_meta={"value": -450, "formula": ""},
        annual_meta={"value": -5400, "formula": ""},
        known_lenders=set(),
    )
    office_wc = _classify_recurring_line(
        account="Workers Comp - Office",
        category="Overhead",
        occurrence="Annual",
        per_car_meta=None,
        monthly_meta={"value": -320, "formula": "=-3840/12"},
        annual_meta={"value": -3840, "formula": ""},
        known_lenders=set(),
    )
    fleet_liab = _classify_recurring_line(
        account="Insurance: Liability",
        category="Medallion Expense",
        occurrence="Monthly",
        per_car_meta={"value": -750, "formula": ""},
        monthly_meta={"value": -750, "formula": ""},
        annual_meta={"value": -9000, "formula": ""},
        known_lenders=set(),
    )
    fleet_wc = _classify_recurring_line(
        account="Insurance: Workers Comp",
        category="Medallion Expense",
        occurrence="Annual",
        per_car_meta=None,
        monthly_meta={"value": -333.33, "formula": ""},
        annual_meta={"value": -4000, "formula": ""},
        known_lenders=set(),
    )

    assert office_liab["calc_mode"] == RecurringLineItem.CalcMode.FIXED_MONTHLY
    assert office_wc["calc_mode"] == RecurringLineItem.CalcMode.FIXED_ANNUAL
    assert fleet_liab["calc_mode"] == RecurringLineItem.CalcMode.LINKED_LIABILITY_INSURANCE
    assert fleet_wc["calc_mode"] == RecurringLineItem.CalcMode.LINKED_WORKERS_COMP


@pytest.mark.django_db
def test_locked_older_weeks_stay_immutable_while_current_week_updates_live(
    client, seeded_pos_mirror, monkeypatch
):
    """
    Locking completed Week 50 (2026-12-07..2026-12-13) freezes Weekly P&L, Weekly Report,
    Print Brief, Driver Health, Per-Medallion Weekly P&L (all filters), and CSV exports to $0.00
    drift even after mutating Run-Rate P&L, Loans, Distributions, Ownership, Settings, and
    PosReceiptSummary, while current Week 51 (2026-12-14..2026-12-20) updates live.
    """
    from apps.csuite.models import WeeklyMedallionPnlSnapshot
    from apps.csuite.weekly_services import lock_completed_csuite_weeks

    as_of_wed = date(2026, 12, 16)
    monkeypatch.setattr("apps.csuite.weekly_services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.views.eastern_today", lambda: as_of_wed)

    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.target_growth_rate_pct = Decimal("10.000")
    cfg.medallions_1_year_ago = 10
    cfg.save()

    MedallionDistribution.objects.create(
        medallion_no="2B64", monthly_distribution=Decimal("1300.00"), lender_override="Alma Bank"
    )
    MedallionDistribution.objects.create(
        medallion_no="9F99", monthly_distribution=Decimal("1300.00"), lender_override="Field Point"
    )
    MedallionDistribution.objects.create(
        medallion_no="7C11", monthly_distribution=Decimal("1000.00"), lender_override="PenFed"
    )
    MedallionOwnership.objects.create(medallion_no="2B64", owner="Billy M", shares=Decimal("1.0000"))

    med_loan = MedallionLoan.objects.create(
        medallion_no="2B64",
        lender="Alma Bank",
        initial_note=Decimal("200000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-1000.00"),
        note_a_interest_rate=Decimal("0.04000"),
    )
    veh_loan = VehicleLoan.objects.create(
        vin="5TDYRKEC000003P97",
        medallion_override="2B64",
        lender="Alma Bank",
        loan_amount=Decimal("40000.00"),
        term_length=36,
        origination_date=date(2026, 1, 1),
        maturity_date=date(2029, 1, 1),
        interest_rate=Decimal("0.08750"),
        manual_payment_override=Decimal("-1300.00"),
    )
    sba_loan = SbaLoan.objects.create(
        loan_number="SBA-LOCK-1",
        note_a=Decimal("100000.00"),
        term_length=300,
        origination_date=date(2021, 1, 1),
        monthly_payment=Decimal("-500.00"),
        interest_rate=Decimal("0.03000"),
    )

    overhead_item = RecurringLineItem.objects.create(
        sort_order=10,
        account="Payroll",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-10000.00"),
    )
    med_exp_item = RecurringLineItem.objects.create(
        sort_order=20,
        account="Parts",
        category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-2000.00"),
    )
    self_ins_item = RecurringLineItem.objects.create(
        sort_order=30,
        account="Self Insurance Claims",
        category="Self Insurance Claims",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-52000.00"),
    )
    exec_dist_item = RecurringLineItem.objects.create(
        sort_order=40,
        account="Executive Distributions",
        category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-1500.00"),
    )
    add_back_item = RecurringLineItem.objects.create(
        sort_order=45,
        account="Executive Salary",
        category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-520000.00"),
    )
    curb_item = RecurringLineItem.objects.create(
        sort_order=50,
        account="CC Processing",
        category="Curb",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-160.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=60,
        account="Alma Bank",
        category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER,
        linked_lender="Alma Bank",
    )
    RecurringLineItem.objects.create(
        sort_order=70,
        account="Vehicle Loans",
        category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS,
    )
    RecurringLineItem.objects.create(
        sort_order=80,
        account="SBA Loan",
        category="Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_SBA_LOAN,
    )

    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute("DELETE FROM pos_mirror.pos_weekly_fares;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES
            -- Week 50 (completed: Dec 7..13)
            (95001, '2026-12-09', '2B64', '5318178', 'John Driver', -1200.00, 3000.00, 950.00, 80.00, 20.00, 50.00, NOW()),
            (95002, '2026-12-10', '9F99', '5760683', 'Jane Driver', -900.00, 1000.00, 400.00, 100.00, 50.00, 0.00, NOW()),
            -- Week 51 (current in-progress: Dec 14..20)
            (95101, '2026-12-15', '2B64', '5318178', 'John Driver', -1100.00, 2800.00, 900.00, 60.00, 10.00, 25.00, NOW()),
            (95102, '2026-12-16', '9F99', '5760683', 'Jane Driver', -800.00, 1200.00, 500.00, 40.00, 0.00, 0.00, NOW());
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_weekly_fares (
                week_end, medallions_running, drivers, trips, total_amount, avg_total_fares, synced_at
            ) VALUES
            ('2026-12-06', 2, 2, 100, 5800.00, 2900.0000, NOW()),
            ('2026-12-13', 2, 2, 110, 6000.00, 3000.0000, NOW());
            """
        )
    seeded_pos_mirror.commit()

    # Curb settlements for W50 (+2d = Dec 2..8, +1d = Dec 1..7, 0d = Nov 30..Dec 6)
    # and W51 (+2d = Dec 9..15, +1d = Dec 8..14, 0d = Dec 7..13)
    CurbSettlementDay.objects.create(
        payment_id="LK-NOV30",
        receipt_date=date(2026, 11, 30),
        sub_total=Decimal("2500.00"),
        processing_fees=Decimal("-100.00"),
        deductions=Decimal("-50.00"),
        total=Decimal("2350.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    CurbSettlementDay.objects.create(
        payment_id="LK-DEC07",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("3000.00"),
        processing_fees=Decimal("-120.00"),
        deductions=Decimal("-400.00"),
        total=Decimal("2480.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    CurbSettlementDay.objects.create(
        payment_id="LK-DEC08",
        receipt_date=date(2026, 12, 8),
        sub_total=Decimal("2000.00"),
        processing_fees=Decimal("-80.00"),
        deductions=Decimal("-100.00"),
        total=Decimal("1920.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )
    CurbSettlementDay.objects.create(
        payment_id="LK-DEC14",
        receipt_date=date(2026, 12, 14),
        sub_total=Decimal("4000.00"),
        processing_fees=Decimal("-160.00"),
        deductions=Decimal("-300.00"),
        total=Decimal("3540.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    lock_res = lock_completed_csuite_weeks(as_of=as_of_wed)
    assert len(lock_res["locked_weeks"]) == 1
    assert lock_res["locked_weeks"][0]["week_end"] == date(2026, 12, 13)

    w50_hist = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 13))
    assert w50_hist.source == WeeklyFinancialHistory.Source.SNAPSHOT
    assert w50_hist.is_locked is True
    assert WeeklyMedallionPnlSnapshot.objects.filter(week_end=date(2026, 12, 13)).exists()
    assert not WeeklyFinancialHistory.objects.filter(week_end=date(2026, 12, 20)).exists()

    # Baseline W50 & W51 outputs before mutations
    series_before = build_weekly_series(as_of=as_of_wed)
    by_end_before = {r["week_end"]: r for r in series_before["all_rows"]}
    w50_before = by_end_before[date(2026, 12, 13)]
    w51_before = by_end_before[date(2026, 12, 20)]
    assert w50_before["source"] == "LOCKED"
    assert w50_before["is_locked"] is True
    assert w51_before["source"] == "LIVE"
    assert w51_before["is_in_progress"] is True

    wr50_before = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    dh50_before = build_driver_health_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    mp50_all_before = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), as_of=as_of_wed)
    mp50_neg_before = compute_per_medallion_weekly_pnl(
        week_end=date(2026, 12, 13), filter_mode="negative", as_of=as_of_wed
    )
    mp50_none_before = compute_per_medallion_weekly_pnl(
        week_end=date(2026, 12, 13), filter_mode="no_receipts", as_of=as_of_wed
    )

    fin_ro = _make_user(
        "cs_lock_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY
    )
    client.force_login(fin_ro)
    print_before = client.get(
        reverse("csuite:weekly_report_print"), {"week_end": "2026-12-13"}
    ).content.decode("utf-8")
    csv_wk_before = client.get(reverse("csuite:export_weekly_pnl")).content.decode("utf-8")
    csv_mp_before = client.get(
        reverse("csuite:export_medallion_pnl"), {"week_end": "2026-12-13"}
    ).content.decode("utf-8")

    # Mutate ALL live variables + even alter W50 PosReceiptSummary rows
    overhead_item.weekly_amount = Decimal("-25000.00")
    overhead_item.save()
    med_exp_item.weekly_amount = Decimal("-9000.00")
    med_exp_item.save()
    self_ins_item.annual_amount = Decimal("-260000.00")
    self_ins_item.save()
    exec_dist_item.weekly_amount = Decimal("-8000.00")
    exec_dist_item.save()
    curb_item.weekly_amount = Decimal("-500.00")
    curb_item.save()

    med_loan.monthly_payment = Decimal("-4000.00")
    med_loan.save()
    veh_loan.manual_payment_override = Decimal("-2600.00")
    veh_loan.save()
    sba_loan.monthly_payment = Decimal("-2000.00")
    sba_loan.save()

    MedallionDistribution.objects.filter(medallion_no="2B64").update(monthly_distribution=Decimal("2600.00"))
    MedallionOwnership.objects.filter(medallion_no="2B64").update(owner="Changed Owner")

    add_back_item.annual_amount = Decimal("-1040000.00")
    add_back_item.save()
    cfg.target_growth_rate_pct = Decimal("25.000")
    cfg.medallions_1_year_ago = 99
    cfg.save()

    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_receipt_summaries SET cc_card_amount = 9999.00, payment_amount = -5000.00 WHERE receipt_id = 95001;"
        )
    seeded_pos_mirror.commit()

    # Re-evaluate everything after mutations
    series_after = build_weekly_series(as_of=as_of_wed)
    by_end_after = {r["week_end"]: r for r in series_after["all_rows"]}
    w50_after = by_end_after[date(2026, 12, 13)]
    w51_after = by_end_after[date(2026, 12, 20)]

    # Locked Week 50 must have $0.00 drift across every single P&L & KPI field
    for k in (
        "curb_net",
        "total_curb",
        "other_income",
        "reimbursements",
        "ez_pass",
        "tickets",
        "medallion_expenses",
        "overhead",
        "loans",
        "self_insurance",
        "insider_lease_payments",
        "exec_distributions",
        "cash_flow",
        "exec_payroll_weekly",
        "net_profit",
        "actual_lease_charged",
        "cc_per_med",
        "avg_driver_net_income",
        "avg_net_cash",
        "net_cash_flow_ytd",
        "medallions_1_year_ago",
    ):
        assert w50_after[k] == w50_before[k], f"W50 {k} drifted after mutation!"

    # Current Week 51 MUST update live with the new variables
    assert w51_after["overhead"] == Decimal("-25000.00")
    assert w51_after["cash_flow"] != w51_before["cash_flow"]
    assert w51_after["net_profit"] != w51_before["net_profit"]
    assert w51_after["actual_lease_charged"] != w51_before["actual_lease_charged"]

    # Weekly Report for locked W50 (loans breakdown, growth panel, forward projections) stays identical
    wr50_after = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    assert wr50_after["loan_rows"] == wr50_before["loan_rows"]
    assert wr50_after["other_rows"] == wr50_before["other_rows"]
    assert wr50_after["net_profit_rows"] == wr50_before["net_profit_rows"]
    assert wr50_after["growth_panel"] == wr50_before["growth_panel"]
    assert wr50_after["forward"] == wr50_before["forward"]

    # Driver Health for locked W50 stays identical
    dh50_after = build_driver_health_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    assert dh50_after["metrics"] == dh50_before["metrics"]
    assert dh50_after["waterfall"] == dh50_before["waterfall"]

    # Per-Medallion Weekly P&L for locked W50 stays identical across all filter modes
    mp50_all_after = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), as_of=as_of_wed)
    mp50_neg_after = compute_per_medallion_weekly_pnl(
        week_end=date(2026, 12, 13), filter_mode="negative", as_of=as_of_wed
    )
    mp50_none_after = compute_per_medallion_weekly_pnl(
        week_end=date(2026, 12, 13), filter_mode="no_receipts", as_of=as_of_wed
    )
    assert mp50_all_after["rows"] == mp50_all_before["rows"]
    assert mp50_all_after["totals"] == mp50_all_before["totals"]
    assert mp50_neg_after["rows"] == mp50_neg_before["rows"]
    assert mp50_none_after["rows"] == mp50_none_before["rows"]

    # Print brief & CSV exports for W50 stay identical (strip printed_at timestamp line)
    print_after = client.get(
        reverse("csuite:weekly_report_print"), {"week_end": "2026-12-13"}
    ).content.decode("utf-8")
    assert print_after.split("Printed:")[0] == print_before.split("Printed:")[0]

    csv_mp_after = client.get(
        reverse("csuite:export_medallion_pnl"), {"week_end": "2026-12-13"}
    ).content.decode("utf-8")
    assert csv_mp_after == csv_mp_before

    csv_wk_after = client.get(reverse("csuite:export_weekly_pnl")).content.decode("utf-8")
    w50_line_before = next(ln for ln in csv_wk_before.splitlines() if "2026-12-13" in ln)
    w50_line_after = next(ln for ln in csv_wk_after.splitlines() if "2026-12-13" in ln)
    assert w50_line_after == w50_line_before


@pytest.mark.django_db
def test_pre_mutation_auto_lock_and_workbook_reimport_preserves_snapshots(
    client, seeded_pos_mirror, tmp_path, monkeypatch
):
    """
    1. Editing a Run-Rate P&L line after a week ends automatically locks that completed week
       with the PRE-EDIT overhead value before applying the new edit.
    2. Re-importing an .xlsx workbook replaces only WORKBOOK rows and preserves SNAPSHOT rows
       plus their WeeklyMedallionPnlSnapshot children.
    """
    from apps.csuite.models import WeeklyMedallionPnlSnapshot

    as_of_wed = date(2026, 12, 16)
    monkeypatch.setattr("apps.csuite.weekly_services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.services.eastern_today", lambda: as_of_wed)

    fin_edit = _make_user(
        "cs_premut_edit", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT
    )
    client.force_login(fin_edit)

    MedallionDistribution.objects.create(medallion_no="2B64", monthly_distribution=Decimal("1000.00"))
    overhead = RecurringLineItem.objects.create(
        sort_order=10,
        account="Office Overhead",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-5000.00"),
    )

    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES
            (96001, '2026-12-09', '2B64', '5318178', 'John Driver', -1000.00, 2500.00, 900.00, 50.00, 0.00, 0.00, NOW());
            """
        )
    seeded_pos_mirror.commit()

    CurbSettlementDay.objects.create(
        payment_id="PREMUT-DEC07",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("2500.00"),
        processing_fees=Decimal("-100.00"),
        deductions=Decimal("-100.00"),
        total=Decimal("2300.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    # POST an edit to Office Overhead -> -12000/wk: W50 must lock FIRST at -5000/wk
    resp = client.post(
        reverse("csuite:budget_edit", args=[overhead.pk]),
        {
            "sort_order": "10",
            "account": "Office Overhead",
            "description": "Updated",
            "category": "Overhead",
            "occurrence": "Weekly",
            "calc_mode": RecurringLineItem.CalcMode.FIXED_WEEKLY,
            "per_car_amount": "0.0000",
            "monthly_amount": "0.00",
            "annual_amount": "0.00",
            "weekly_amount": "-12000.00",
            "percent_factor": "0.00000",
            "is_active": "on",
        },
    )
    assert resp.status_code == 302
    overhead.refresh_from_db()
    assert overhead.weekly_amount == Decimal("-12000.00")

    w50_snap = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 13))
    assert w50_snap.source == WeeklyFinancialHistory.Source.SNAPSHOT
    assert w50_snap.is_locked is True
    assert w50_snap.overhead == Decimal("-5000.00")
    assert WeeklyMedallionPnlSnapshot.objects.filter(week_end=date(2026, 12, 13)).exists()

    # Now re-import workbook containing an older W49 + conflicting W50 row:
    # W49 WORKBOOK row is imported, while W50 SNAPSHOT row & medallion snapshot stay untouched!
    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "Weekly",
                [
                    [
                        ("Week", None), ("Start Date", None), ("End Date", None),
                        ("Curb", None), ("Total Curb", None), ("Med Paid Out", None),
                        ("Actual Lease Charged", None), ("CC RATE", None),
                        ("Current Medallions", None), ("Overhead", None), ("Cash Flow", None),
                    ],
                    [(49, None), (46356.0, None), (46362.0, None), (900000.0, None), (1100000.0, None), (535, None), (900.0, None), (-0.034, None), (544, None), (-4000.0, None), (5000.0, None)],
                    [(50, None), (46363.0, None), (46369.0, None), (999999.0, None), (999999.0, None), (999, None), (999.0, None), (-0.01, None), (999, None), (-99999.0, None), (-99999.0, None)],
                ],
            ),
        ]
    )
    wb_file = tmp_path / "reimport_preserve_snapshots.xlsx"
    wb_file.write_bytes(xlsx_bytes)

    import_csuite_workbook(wb_file, dry_run=False)

    w49_wb = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 6))
    assert w49_wb.source == WeeklyFinancialHistory.Source.WORKBOOK
    assert w49_wb.is_locked is True

    w50_after_import = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 13))
    assert w50_after_import.source == WeeklyFinancialHistory.Source.SNAPSHOT
    assert w50_after_import.overhead == Decimal("-5000.00")
    assert w50_after_import.meds_paid_out == 1
    assert WeeklyMedallionPnlSnapshot.objects.filter(week_end=date(2026, 12, 13)).exists()


@pytest.mark.django_db
def test_week_lock_and_relock_rbac_and_curb_completeness_guard(
    client, seeded_pos_mirror, monkeypatch
):
    """
    Verify Curb completeness guard skips auto-locking when +2d Curb settlements are missing,
    cannot lock current in-progress week, and RBAC enforces READ_ONLY vs EDIT vs Superuser re-lock.
    """
    from apps.csuite.weekly_services import lock_completed_csuite_weeks

    as_of_wed = date(2026, 12, 16)
    monkeypatch.setattr("apps.csuite.weekly_services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.services.eastern_today", lambda: as_of_wed)

    MedallionDistribution.objects.create(medallion_no="2B64", monthly_distribution=Decimal("1000.00"))
    overhead = RecurringLineItem.objects.create(
        sort_order=10,
        account="Payroll",
        category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY,
        weekly_amount=Decimal("-1000.00"),
    )

    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount, synced_at
            ) VALUES
            (97001, '2026-12-09', '2B64', '5318178', 'John Driver', -500.00, 1500.00, 800.00, 0.00, 0.00, 0.00, NOW()),
            (97002, '2026-12-15', '2B64', '5318178', 'John Driver', -400.00, 1400.00, 800.00, 0.00, 0.00, 0.00, NOW());
            """
        )
    seeded_pos_mirror.commit()

    # 1. With 0 Curb settlement days in W50 +2d window (Dec 2..8), auto-lock skips W50
    res_no_curb = lock_completed_csuite_weeks(as_of=as_of_wed, require_curb=True)
    assert res_no_curb["locked_weeks"] == []
    assert len(res_no_curb["skipped_weeks"]) == 1
    assert not WeeklyFinancialHistory.objects.filter(week_end=date(2026, 12, 13)).exists()

    # Add Curb settlement on Dec 7 -> now eligible
    CurbSettlementDay.objects.create(
        payment_id="RBAC-DEC07",
        receipt_date=date(2026, 12, 7),
        sub_total=Decimal("1500.00"),
        processing_fees=Decimal("-60.00"),
        deductions=Decimal("-50.00"),
        total=Decimal("1390.00"),
        processing_rate=Decimal("-0.040000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    fin_ro = _make_user(
        "cs_lk_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY
    )
    fin_edit = _make_user(
        "cs_lk_edit", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT
    )
    superuser = _make_user("cs_lk_super", "Admin", is_superuser=True)

    w50_lock_url = reverse("csuite:lock_week", args=["2026-12-13"])
    w50_relock_url = reverse("csuite:relock_week", args=["2026-12-13"])
    w51_lock_url = reverse("csuite:lock_week", args=["2026-12-20"])

    # 2. READ_ONLY -> 403 on both lock and relock
    client.force_login(fin_ro)
    assert client.post(w50_lock_url, {"next_tab": "weekly_report"}).status_code == 403
    assert client.post(w50_relock_url, {"next_tab": "weekly_report"}).status_code == 403

    # 3. EDIT non-superuser -> can lock completed W50, cannot lock current W51, gets 403 on relock
    client.force_login(fin_edit)
    assert client.post(w51_lock_url, {"next_tab": "weekly_report"}).status_code == 302
    assert not WeeklyFinancialHistory.objects.filter(week_end=date(2026, 12, 20)).exists()

    assert client.post(w50_lock_url, {"next_tab": "weekly_report"}).status_code == 302
    w50 = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 13))
    assert w50.is_locked is True
    assert w50.overhead == Decimal("-1000.00")
    assert client.post(w50_relock_url, {"next_tab": "weekly_report"}).status_code == 403

    # 4. Superuser can re-lock from live after updating overhead
    overhead.weekly_amount = Decimal("-2500.00")
    overhead.save()
    client.force_login(superuser)
    assert client.post(w50_relock_url, {"next_tab": "weekly_report"}).status_code == 302
    w50.refresh_from_db()
    assert w50.overhead == Decimal("-2500.00")
    assert AuditLog.objects.filter(
        module="csuite", action="CSUITE_WEEK_RELOCKED", record_id="week_2026-12-13"
    ).exists()


@pytest.mark.django_db
def test_legacy_workbook_archive_report_does_not_leak_live_loans_or_forward_projections(client):
    """
    Archived WORKBOOK rows without `loan_breakdown` or `forward` in `report_snapshot_json`
    must never pull today's live loans, settings, or forward-looking run-rate projections.
    """
    WeeklyFinancialHistory.objects.create(
        week_start=date(2025, 11, 24),
        week_end=date(2025, 11, 30),
        week_number=48,
        curb_net=Decimal("1000000.00"),
        total_curb=Decimal("1200000.00"),
        medallion_expenses=Decimal("-50000.00"),
        overhead=Decimal("-40000.00"),
        loans=Decimal("-85000.00"),
        self_insurance=Decimal("-3000.00"),
        insider_lease_payments=Decimal("-12000.00"),
        exec_distributions=Decimal("-36000.00"),
        exec_payroll_weekly=Decimal("14200.00"),
        cash_flow=Decimal("774000.00"),
        meds_paid_out=530,
        actual_lease_charged=Decimal("940.0000"),
        cc_rate=Decimal("-0.034000"),
        current_medallions=540,
        source=WeeklyFinancialHistory.Source.WORKBOOK,
        is_locked=True,
        report_snapshot_json={
            "growth_panel": {
                "medallions_1_year_ago": 520,
                "current_medallions": 540,
                "target_growth_pct": "10.000",
                "cars_target": 594,
            }
        },
    )

    wr_before = build_weekly_report_context(week_end=date(2025, 11, 30))
    assert wr_before["loans_breakdown_archived"] is True
    assert wr_before["has_forward"] is False
    assert wr_before["forward"] is None
    assert len(wr_before["loan_rows"]) == 1
    assert wr_before["loan_rows"][0]["label"] == "Total Loans"
    assert wr_before["loan_rows"][0]["total"] == Decimal("-85000.00")

    # Mutate live SBA loan, recurring lines, and CsuiteSettings
    SbaLoan.objects.create(
        loan_number="SBA-NEW-LEAK-CHECK",
        note_a=Decimal("500000.00"),
        term_length=300,
        origination_date=date(2021, 1, 1),
        monthly_payment=Decimal("-9999.00"),
        interest_rate=Decimal("0.04000"),
    )
    cfg = CsuiteSettings.get_solo()
    cfg.target_growth_rate_pct = Decimal("50.000")
    cfg.medallions_1_year_ago = 100
    cfg.save()
    RecurringLineItem.objects.create(
        account="Executive Salary Live Leak Check",
        category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-999999.00"),
    )

    wr_after = build_weekly_report_context(week_end=date(2025, 11, 30))
    assert wr_after["loan_rows"] == wr_before["loan_rows"]
    assert wr_after["net_profit_rows"] == wr_before["net_profit_rows"]
    assert wr_after["growth_panel"] == wr_before["growth_panel"]
    assert wr_after["has_forward"] is False

    fin_ro = _make_user(
        "cs_arch_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY
    )
    client.force_login(fin_ro)
    resp = client.get(reverse("csuite:dashboard"), {"tab": "weekly_report", "week_end": "2025-11-30"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "per-lender breakdown not captured" in html
    assert "Forward-looking run-rate projections were not captured" in html
    print_resp = client.get(reverse("csuite:weekly_report_print"), {"week_end": "2025-11-30"})
    assert print_resp.status_code == 200


@pytest.mark.django_db
def test_add_backs_math_parity_weekly_report_balance_and_discrepancy_fixes(
    client, seeded_pos_mirror, monkeypatch
):
    as_of_wed = date(2026, 12, 16)
    monkeypatch.setattr("apps.csuite.weekly_services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.views.eastern_today", lambda: as_of_wed)

    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.save()

    for med in ("2B64", "9F99", "7C11", "4D22"):
        MedallionDistribution.objects.create(medallion_no=med, monthly_distribution=Decimal("1200.00"))
        MedallionOwnership.objects.create(medallion_no=med, owner="Billy M", shares=Decimal("1.0000"))

    # Positive entry in Add Backs form auto-normalizes to negative cash outflow (Option A)
    form = RecurringLineItemForm(
        data={
            "sort_order": 135,
            "account": "Exec Salary - Kosta",
            "category": "Add Backs",
            "occurrence": "Annual",
            "calc_mode": RecurringLineItem.CalcMode.FIXED_ANNUAL,
            "per_car_amount": "0.0000",
            "monthly_amount": "0.00",
            "annual_amount": "520000.00",
            "weekly_amount": "0.00",
            "percent_factor": "0.00000",
            "is_active": True,
        }
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["annual_amount"] == Decimal("-520000.00")
    form.save()

    # Second Add-Backs item with variant casing/hyphenation and even positive DB value is normalized by engine
    RecurringLineItem.objects.create(
        sort_order=136,
        account="Owner Auto Add-Back",
        category="add-backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("26000.00"),  # positively stored -> engine must treat as -26,000 outflow
    )

    RecurringLineItem.objects.create(
        sort_order=10, account="Other Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("520000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Parts", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-260000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="Office Payroll", category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-156000.00"),
    )
    # Uneven loan amounts /52 to verify penny reconciliation across Loan breakdown & Total Loans
    RecurringLineItem.objects.create(
        sort_order=40, account="Alma Bank", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-100000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=41, account="Vehicle Loans", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-50000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=50, account="Self Insurance", category="Self Insurance Claims",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-52000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=60, account="Excess Lease", category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-104000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=70, account="Executive Distributions", category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-156000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=80, account="CC Processing", category="Curb",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-10400.00"),
    )

    # 1. Verify Run-Rate P&L exact math
    snap = compute_csuite_snapshot(as_of=as_of_wed)
    assert snap["budget"]["add_backs_annual"] == Decimal("-546000.00")
    assert snap["budget"]["add_backs_profit_add"] == Decimal("546000.00")
    assert snap["budget"]["add_backs_count"] == 2
    # Positive DB add-back must NEVER inflate gross income
    assert snap["summary"]["gross_income_yearly"] == Decimal("520000.00")
    assert (
        snap["summary"]["gross_income_yearly"] + snap["summary"]["total_expenses_yearly"]
        == snap["summary"]["excess_cash_flow_yearly"]
    )
    expected_np = (
        snap["summary"]["excess_cash_flow_yearly"]
        - snap["budget"]["exec_distributions_annual"]
        - snap["budget"]["excess_lease_annual"]
        - snap["budget"]["add_backs_annual"]
        - snap["budget"]["medallion_loan_over_base_annual"]
    )
    assert snap["summary"]["current_net_profit"] == expected_np

    # Seed two consecutive weeks (W49 & W50) with identical fleet & paid counts + fractional cents
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute("DELETE FROM pos_mirror.pos_weekly_fares;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount
            ) VALUES
                (96001, '2026-12-03', '2B64', 'H1', 'D1', -1000.00, 2500.00, 900.00, 30.11, 10.22, 0.00),
                (96002, '2026-12-04', '9F99', 'H2', 'D2', -1000.00, 2500.00, 900.00, 30.11, 10.22, 0.00),
                (96003, '2026-12-10', '2B64', 'H1', 'D1', -1100.33, 2600.00, 900.00, 41.22, 10.33, 0.00),
                (96004, '2026-12-11', '9F99', 'H2', 'D2', -1100.33, 2600.00, 900.00, 41.23, 10.34, 0.00);
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_weekly_fares (week_end, total_amount, medallions_running, avg_total_fares)
            VALUES
                ('2026-11-29', 5600.00, 2, 2800.00),
                ('2026-12-06', 5800.00, 2, 2900.00);
            """
        )
    seeded_pos_mirror.commit()

    for d_str, ded_amt in (
        ("2026-12-01", "-291.34"),
        ("2026-12-08", "-291.34"),
    ):
        CurbSettlementDay.objects.create(
            payment_id=f"P-{d_str}",
            receipt_date=date.fromisoformat(d_str),
            sub_total=Decimal("5200.00"),
            processing_fees=Decimal("-176.80"),
            deductions=Decimal(ded_amt),
            service_fee=Decimal("-1.25"),
            disbursement_fee=Decimal("-0.75"),
            total=Decimal("4731.86"),
            processing_rate=Decimal("-0.034000"),
            source=CurbSettlementDay.Source.CURB_API,
        )

    # 2. Verify Weekly Report exact balancing identities (LIVE week W50)
    wr = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed, snapshot=snap)
    w = wr["week"]
    assert w["add_backs_weekly"] == Decimal("-10500.00")
    assert w["add_backs_profit_add"] == Decimal("10500.00")

    # Income + Expenses == Gross Income
    assert w["total_medallion_income"] + w["total_operating_expenses"] == w["gross_income"]
    # Operating Debt Service + Owner Medallion Loans == Total Loans == week["loans"]
    assert wr["has_loan_split"] is True
    op_lines_sum = sum((r["total"] for r in wr["operating_loan_rows"][:-1]), Decimal("0.00"))
    med_lines_sum = sum((r["total"] for r in wr["medallion_loan_rows"][:-1]), Decimal("0.00"))
    assert op_lines_sum == wr["operating_loan_rows"][-1]["total"] == w["operating_loans"]
    assert med_lines_sum == wr["medallion_loan_rows"][-1]["total"] == w["medallion_loans"]
    loan_lines_sum = sum((r["total"] for r in wr["loan_rows"][:-1]), Decimal("0.00"))
    total_loans_row = wr["loan_rows"][-1]["total"]
    assert loan_lines_sum == total_loans_row == w["loans"]
    assert w["operating_loans"] + w["medallion_loans"] == w["loans"]
    # Gross Income + Total Loans + Total Other == Free Cash Flow
    other_lines_sum = sum((r["total"] for r in wr["other_rows"][:-2]), Decimal("0.00"))
    assert other_lines_sum == wr["other_rows"][-2]["total"] == w["total_other"]
    assert w["gross_income"] + total_loans_row + w["total_other"] == w["cash_flow"]
    # Net Profit reconciliation lines sum == Total Net Profit
    np_adj_sum = sum((r["total"] for r in wr["net_profit_rows"][:-1]), Decimal("0.00"))
    assert np_adj_sum == w["net_profit"] == wr["net_profit_rows"][-1]["total"]
    # Itemized Add-Backs appear in Net Profit Reconciliation
    np_labels = [r["label"] for r in wr["net_profit_rows"]]
    assert "Add-Back: Exec Salary - Kosta" in np_labels
    assert "Add-Back: Owner Auto Add-Back" in np_labels

    # 3. Comparative Inventory Rate uses identical denominator (inv_gap / current_medallions -> 0.00% diff)
    assert wr["comparative"]["inv_avg6_pct"] == Decimal("50.00")
    assert wr["comparative"]["inv_this_week_pct"] == Decimal("50.00")
    assert wr["comparative"]["inv_diff_pct"] == Decimal("0.00")

    # 4. Driver Health fractional-cent KPI (no Django |add integer truncation)
    dh = build_driver_health_context(week_end=date(2026, 12, 13), as_of=as_of_wed, snapshot=snap)
    m = dh["metrics"]
    expected_gtt = m["govt_fees"] + m["ez_pass"] + m["tickets"]
    assert m["govt_fees_tolls_tickets"] == expected_gtt
    assert m["govt_fees_tolls_tickets"] != Decimal(int(m["govt_fees"]) + int(m["ez_pass"]) + int(m["tickets"]))

    # 5. Lock W50 -> frozen Loan & Add-Back breakdown stays exact to $0.00
    lock_res = lock_week(date(2026, 12, 13), as_of=as_of_wed)
    assert lock_res["locked"] is True
    wr_locked = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    assert sum((r["total"] for r in wr_locked["loan_rows"][:-1]), Decimal("0.00")) == wr_locked["week"]["loans"]
    assert sum((r["total"] for r in wr_locked["net_profit_rows"][:-1]), Decimal("0.00")) == wr_locked["week"]["net_profit"]

    # 6. UI views: Driver Health exact fractional total, Weekly P&L exact EZ/Tix + Svc/Disb + sorting
    fin_ro = _make_user("cs_math_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    client.force_login(fin_ro)
    dh_resp = client.get(reverse("csuite:dashboard"), {"tab": "driver_health", "week_end": "2026-12-13"})
    assert dh_resp.status_code == 200
    assert f"${m['govt_fees_tolls_tickets']:,.2f}" in dh_resp.content.decode("utf-8")

    for sort_key in ("source", "ez_tix", "meds", "lease_per_med", "ytd_cf"):
        s_resp = client.get(
            reverse("csuite:dashboard"),
            {"tab": "weekly_pnl", "sort": sort_key, "dir": "desc"},
        )
        assert s_resp.status_code == 200

    sett_resp = client.get(reverse("csuite:dashboard"), {"tab": "weekly_pnl", "sub": "settlements"})
    assert sett_resp.status_code == 200
    assert "$-2.00" in sett_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_printable_driver_health_and_combined_packet_rbac(client, seeded_pos_mirror):
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 12, 7),
        week_end=date(2026, 12, 13),
        week_number=50,
        curb_net=Decimal("50000.00"),
        total_curb=Decimal("60000.00"),
        reimbursements=Decimal("-20000.00"),
        ez_pass=Decimal("-500.00"),
        tickets=Decimal("-100.00"),
        medallion_expenses=Decimal("-5000.00"),
        overhead=Decimal("-4000.00"),
        loans=Decimal("-3000.00"),
        self_insurance=Decimal("-500.00"),
        insider_lease_payments=Decimal("-1000.00"),
        exec_distributions=Decimal("-2000.00"),
        add_backs_weekly=Decimal("-1500.00"),
        cash_flow=Decimal("12400.00"),
        meds_paid_out=20,
        actual_lease_charged=Decimal("950.0000"),
        cc_rate=Decimal("-0.034000"),
        current_medallions=20,
        avg_total_fares=Decimal("2800.0000"),
        govt_fees_per_med=Decimal("-400.0000"),
        source=WeeklyFinancialHistory.Source.SNAPSHOT,
        is_locked=True,
        report_snapshot_json={
            "loan_breakdown": [{"label": "Alma Bank", "weekly_payment": "-3000.00"}],
            "add_backs_breakdown": [{"account": "Executive Salary", "weekly_amount": "-1500.00"}],
        },
    )

    ops_user = _make_user("ops_no_fin_print", "Operations", has_finance_access=False)
    fin_ro = _make_user("fin_ro_print", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)

    client.force_login(ops_user)
    assert client.get(reverse("csuite:driver_health_print")).status_code == 403
    assert client.get(reverse("csuite:weekly_packet_print")).status_code == 403

    client.force_login(fin_ro)
    dh_print = client.get(reverse("csuite:driver_health_print"), {"week_end": "2026-12-13"})
    assert dh_print.status_code == 200
    dh_html = dh_print.content.decode("utf-8")
    assert "Driver Financial Health Report" in dh_html
    assert "Average Driver Net Take-Home" in dh_html

    pkt_print = client.get(reverse("csuite:weekly_packet_print"), {"week_end": "2026-12-13"})
    assert pkt_print.status_code == 200
    pkt_html = pkt_print.content.decode("utf-8")
    assert "Executive Weekly Financial Brief" in pkt_html
    assert "Driver Financial Health Report" in pkt_html
    assert "Add-Back: Executive Salary" in pkt_html


@pytest.mark.django_db
def test_csuite_report_email_config_manual_send_and_scheduled_automation(
    client, seeded_pos_mirror
):
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 12, 7),
        week_end=date(2026, 12, 13),
        week_number=50,
        curb_net=Decimal("50000.00"),
        total_curb=Decimal("60000.00"),
        reimbursements=Decimal("-20000.00"),
        ez_pass=Decimal("-500.00"),
        tickets=Decimal("-100.00"),
        medallion_expenses=Decimal("-5000.00"),
        overhead=Decimal("-4000.00"),
        loans=Decimal("-3000.00"),
        self_insurance=Decimal("-500.00"),
        insider_lease_payments=Decimal("-1000.00"),
        exec_distributions=Decimal("-2000.00"),
        add_backs_weekly=Decimal("-1500.00"),
        cash_flow=Decimal("12400.00"),
        meds_paid_out=20,
        actual_lease_charged=Decimal("950.0000"),
        cc_rate=Decimal("-0.034000"),
        current_medallions=20,
        avg_total_fares=Decimal("2800.0000"),
        govt_fees_per_med=Decimal("-400.0000"),
        source=WeeklyFinancialHistory.Source.SNAPSHOT,
        is_locked=True,
        report_snapshot_json={
            "loan_breakdown": [{"label": "Alma Bank", "weekly_payment": "-3000.00"}],
            "add_backs_breakdown": [{"account": "Executive Salary", "weekly_amount": "-1500.00"}],
        },
    )

    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.set_service_account_json(
        '{"type":"service_account","client_email":"sa@test.iam.gserviceaccount.com","private_key":"FAKE_KEY"}'
    )
    smtp.save()

    fin_ro = _make_user("fin_ro_email", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    fin_edit = _make_user("fin_edit_email", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT)

    # 1. READ_ONLY blocked from saving settings or sending email
    client.force_login(fin_ro)
    assert client.post(reverse("csuite:save_report_email_settings"), {}).status_code == 403
    assert client.post(reverse("csuite:send_report_email_now"), {}).status_code == 403
    ro_dash = client.get(reverse("csuite:dashboard"), {"tab": "weekly_report", "week_end": "2026-12-13"})
    assert "Save Email Schedule" not in ro_dash.content.decode("utf-8")

    # 2. EDIT user configures editable sender, recipients & Tuesday 8 AM EST schedule
    client.force_login(fin_edit)
    save_resp = client.post(
        reverse("csuite:save_report_email_settings"),
        {
            "week_end": "2026-12-13",
            "is_enabled": "on",
            "sender_email": "finance@qmltaxi.com",
            "sender_name": "QML Finance Desk",
            "recipients": "exec1@qmltaxi.com, exec2@qmltaxi.com",
            "include_weekly_report": "on",
            "include_driver_health": "on",
            "send_day_of_week": "1",
            "send_hour_est": "8",
            "require_locked_week": "on",
            "subject_template": "QML Wk {week_number} ({week_range})",
            "custom_intro": "Weekly numbers attached below.",
        },
    )
    assert save_resp.status_code == 302
    cfg = CsuiteReportEmailConfig.get_solo()
    assert cfg.is_enabled is True
    assert cfg.sender_email == "finance@qmltaxi.com"
    assert cfg.get_recipient_list() == ["exec1@qmltaxi.com", "exec2@qmltaxi.com"]

    # 3. Manual send passes editable delegated_user & combined HTML payload
    sent_calls = []

    def _fake_gmail_send(message, **kwargs):
        sent_calls.append({"message": message, **kwargs})
        return 1

    with patch("apps.csuite.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        send_resp = client.post(
            reverse("csuite:send_report_email_now"),
            {
                "week_end": "2026-12-13",
                "next_tab": "weekly_report",
                "include_weekly_report": "1",
                "include_driver_health": "1",
                "sender_email": "finance@qmltaxi.com",
            },
        )
    assert send_resp.status_code == 302
    assert len(sent_calls) == 1
    assert sent_calls[0]["delegated_user"] == "finance@qmltaxi.com"
    msg = sent_calls[0]["message"]
    assert msg.to == ["exec1@qmltaxi.com", "exec2@qmltaxi.com"]
    html_alt = msg.alternatives[0][0]
    assert "Executive Weekly Financial Brief" in html_alt
    assert "Driver Financial Health Report" in html_alt
    assert "Add-Back: Executive Salary" in html_alt
    assert CsuiteReportEmailLog.objects.filter(
        week_end=date(2026, 12, 13), trigger_type="MANUAL", status="SENT"
    ).exists()
    assert AuditLog.objects.filter(module="csuite", action="CSUITE_WEEKLY_EMAIL_SENT").exists()

    # 4. Scheduled automation: respects EST window, sends once, then idempotently skips
    ny = ZoneInfo("America/New_York")
    # Tuesday Dec 15, 2026 07:30 AM EST -> before 08:00 AM window -> SKIPPED
    early_dt = datetime(2026, 12, 15, 7, 30, tzinfo=ny)
    with patch("apps.csuite.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        early_res = run_scheduled_csuite_weekly_email(now=early_dt)
    assert early_res["status"] == "SKIPPED"
    assert len(sent_calls) == 1

    # Tuesday Dec 15, 2026 08:05 AM EST -> inside window -> SENT once
    due_dt = datetime(2026, 12, 15, 8, 5, tzinfo=ny)
    with patch("apps.csuite.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        auto_res = run_scheduled_csuite_weekly_email(now=due_dt)
    assert auto_res["status"] == "SENT"
    assert auto_res["week_end"] == date(2026, 12, 13)
    assert len(sent_calls) == 2

    # Second run same week -> SKIPPED (idempotent)
    with patch("apps.csuite.email_services.send_mime_message_via_gmail_api", side_effect=_fake_gmail_send):
        dup_res = run_scheduled_csuite_weekly_email(now=due_dt)
    assert dup_res["status"] == "SKIPPED"
    assert len(sent_calls) == 2

    # Dry-run management command
    out = io.StringIO()
    call_command("send_csuite_weekly_reports", "--dry-run", "--force", "--week-end", "2026-12-13", stdout=out)
    assert "[DRY-RUN]" in out.getvalue()


@pytest.mark.django_db
def test_csuite_add_backs_no_double_count_no_repeated_rows_and_filtered_budget_totals(
    client, seeded_pos_mirror, monkeypatch
):
    """
    Regression test for:
    1) Moving LINKED_EXCESS_LEASE, Executive Distributions, and Executive Payroll into 'Add Backs'
       must NEVER double-count Excess Medallion Lease in Run-Rate P&L or Weekly Cash Flow.
    2) Weekly Report 'Other & Free Cash Flow' and 'Net Profit Reconciliation' must suppress $0.00
       legacy Insider Lease Payments / Executive Distributions rows and itemize Add-Backs cleanly.
    3) Legacy archived/locked weeks with non-zero legacy fields still display & reconcile to $0.00.
    4) Run-Rate P&L (?tab=budget) footer totals dynamically reflect filtered rows.
    5) Weekly P&L CSV export includes 'Add-Backs' column so rows sum cleanly to Cash Flow.
    """
    as_of_wed = date(2026, 12, 16)
    monkeypatch.setattr("apps.csuite.weekly_services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.services.eastern_today", lambda: as_of_wed)
    monkeypatch.setattr("apps.csuite.views.eastern_today", lambda: as_of_wed)

    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.base_lease_rate_monthly = Decimal("600.00")
    cfg.save()

    # 2 medallions with $1,000/mo distribution each -> over_reg = $400/med = $800/mo = -$9,600/yr
    for med in ("2B64", "9F99"):
        MedallionDistribution.objects.create(medallion_no=med, monthly_distribution=Decimal("1000.00"))
        MedallionOwnership.objects.create(medallion_no=med, owner="Billy M", shares=Decimal("1.0000"))

    RecurringLineItem.objects.create(
        sort_order=10, account="Other Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("20000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Parts", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-3000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="Office Payroll", category="Overhead",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-2000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=40, account="Alma Bank", category="Loans",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-1000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=50, account="Self Insurance", category="Self Insurance Claims",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-5000.00"),
    )
    # All three moved into "Add Backs" — including LINKED_EXCESS_LEASE!
    RecurringLineItem.objects.create(
        sort_order=60, account="Excess Medallion Lease", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=70, account="Executive Distributions", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-36000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=80, account="Executive Payroll", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_WEEKLY, weekly_amount=Decimal("-14000.00"),
    )

    snap = compute_csuite_snapshot(as_of=as_of_wed)

    # Disjoint bucket partitioning: Excess Lease & Exec Dist buckets MUST be $0.00
    assert snap["budget"]["excess_lease_annual"] == Decimal("0.00")
    assert snap["budget"]["exec_distributions_annual"] == Decimal("0.00")
    assert snap["budget"]["add_backs_count"] == 3
    buckets = {r["account"]: r["bucket"] for r in snap["budget"]["rows"]}
    assert buckets["Excess Medallion Lease"] == "add_backs"
    assert buckets["Executive Distributions"] == "add_backs"
    assert buckets["Executive Payroll"] == "add_backs"

    # Expected annual excess lease = -$9,600.00 (-800/mo * 12)
    # Total Add Backs = -9,600 + (-36,000*52) + (-14,000*52) = -9,600 - 1,872,000 - 728,000 = -2,609,600.00
    assert snap["budget"]["add_backs_annual"] == Decimal("-2609600.00")
    assert snap["budget"]["add_backs_profit_add"] == Decimal("2609600.00")
    # Net profit must equal sum of NON-add-back rows minus non-operating medallion loans over base
    non_ab_sum = sum(
        (r["annual"] for r in snap["budget"]["rows"] if r["bucket"] != "add_backs"),
        Decimal("0.00"),
    )
    assert snap["summary"]["current_net_profit"] == non_ab_sum - snap["budget"]["medallion_loan_over_base_annual"]

    # Seed receipts + Curb settlements for W50 (ending 2026-12-13)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount
            ) VALUES
                (97001, '2026-12-10', '2B64', 'H1', 'D1', -1000.00, 2500.00, 900.00, 0.00, 0.00, 0.00),
                (97002, '2026-12-11', '9F99', 'H2', 'D2', -1000.00, 2500.00, 900.00, 0.00, 0.00, 0.00);
            """
        )
    seeded_pos_mirror.commit()

    CurbSettlementDay.objects.create(
        payment_id="P-2026-12-08",
        receipt_date=date(2026, 12, 8),
        sub_total=Decimal("80000.00"),
        processing_fees=Decimal("-2000.00"),
        deductions=Decimal("-500.00"),
        total=Decimal("77500.00"),
        processing_rate=Decimal("-0.025000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    wr = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed, snapshot=snap)
    w = wr["week"]
    assert w["insider_lease_payments"] == Decimal("0.00")
    assert w["exec_distributions"] == Decimal("0.00")
    # Weekly add_backs = -2,609,600 / 52 = -50,184.62
    assert w["add_backs_weekly"] == Decimal("-50184.62")
    # Total Other = -5000 + (-50184.62) = -55184.62 (NOT double-counted!)
    assert w["total_other"] == Decimal("-55184.62")
    assert w["gross_income"] + w["loans"] + w["total_other"] == w["cash_flow"]

    other_labels = [r["label"] for r in wr["other_rows"]]
    assert "Insider Lease Payments" not in other_labels
    assert other_labels == [
        "Self Insurance Claims",
        "Excess Medallion Lease",
        "Executive Distributions",
        "Executive Payroll",
        "Total Other",
        "Free Cash Flow",
    ]
    assert sum((r["total"] for r in wr["other_rows"][:-2]), Decimal("0.00")) == w["total_other"]

    np_labels = [r["label"] for r in wr["net_profit_rows"]]
    assert "Insider Lease Payments" not in np_labels
    assert "Executive Distributions" not in np_labels
    assert np_labels == [
        "Free Cash Flow",
        "Owner Medallion Loans (Net of Base Lease)",
        "Add-Back: Excess Medallion Lease",
        "Add-Back: Executive Distributions",
        "Add-Back: Executive Payroll",
        "Total Net Profit",
    ]
    assert sum((r["total"] for r in wr["net_profit_rows"][:-1]), Decimal("0.00")) == w["net_profit"]

    # Lock W50 and verify identical clean output from frozen snapshot
    lock_res = lock_week(date(2026, 12, 13), as_of=as_of_wed)
    assert lock_res["locked"] is True
    wr_locked = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed)
    assert [r["label"] for r in wr_locked["other_rows"]] == other_labels
    assert [r["label"] for r in wr_locked["net_profit_rows"]] == np_labels
    assert sum((r["total"] for r in wr_locked["other_rows"][:-2]), Decimal("0.00")) == wr_locked["week"]["total_other"]
    assert sum((r["total"] for r in wr_locked["net_profit_rows"][:-1]), Decimal("0.00")) == wr_locked["week"]["net_profit"]

    # Legacy archived week (non-zero insider lease / exec dist / exec payroll) still displays and balances
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 11, 30),
        week_end=date(2026, 12, 6),
        week_number=49,
        curb_net=Decimal("60000.00"),
        total_curb=Decimal("62000.00"),
        other_income=Decimal("1000.00"),
        reimbursements=Decimal("-15000.00"),
        ez_pass=Decimal("-500.00"),
        tickets=Decimal("-200.00"),
        medallion_expenses=Decimal("-4000.00"),
        overhead=Decimal("-3000.00"),
        loans=Decimal("-2000.00"),
        self_insurance=Decimal("-1000.00"),
        insider_lease_payments=Decimal("-3000.00"),
        exec_distributions=Decimal("-5000.00"),
        exec_payroll_weekly=Decimal("4000.00"),
        add_backs_weekly=None,
        cash_flow=Decimal("27300.00"),
        meds_paid_out=20,
        actual_lease_charged=Decimal("900.0000"),
        source=WeeklyFinancialHistory.Source.WORKBOOK,
        is_locked=True,
    )
    wr_legacy = build_weekly_report_context(week_end=date(2026, 12, 6), as_of=as_of_wed)
    assert "Insider Lease Payments" in [r["label"] for r in wr_legacy["other_rows"]]
    assert "Executive Distributions" in [r["label"] for r in wr_legacy["other_rows"]]
    assert "Executive Payroll (Legacy)" in [r["label"] for r in wr_legacy["net_profit_rows"]]
    assert sum((r["total"] for r in wr_legacy["other_rows"][:-2]), Decimal("0.00")) == wr_legacy["week"]["total_other"]
    assert sum((r["total"] for r in wr_legacy["net_profit_rows"][:-1]), Decimal("0.00")) == wr_legacy["week"]["net_profit"]

    # Budget tab filtered footer totals & Weekly P&L CSV export Add-Backs column
    fin_ro = _make_user("cs_nobug_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    client.force_login(fin_ro)

    unfiltered_resp = client.get(reverse("csuite:dashboard"), {"tab": "budget"})
    assert unfiltered_resp.status_code == 200
    assert unfiltered_resp.context["is_budget_filtered"] is False
    assert unfiltered_resp.context["budget_filtered_annual"] == snap["budget"]["excess_cash_flow_yearly"]
    assert "Excess Free Cash Flow (All Active Lines):" in unfiltered_resp.content.decode("utf-8")

    cat_resp = client.get(reverse("csuite:dashboard"), {"tab": "budget", "category": "Add Backs"})
    assert cat_resp.status_code == 200
    assert cat_resp.context["is_budget_filtered"] is True
    assert cat_resp.context["budget_filtered_annual"] == Decimal("-2609600.00")
    cat_html = cat_resp.content.decode("utf-8")
    assert "Filtered Total (3 lines" in cat_html
    assert "$-2,609,600.00" in cat_html

    q_resp = client.get(reverse("csuite:dashboard"), {"tab": "budget", "q": "Executive Payroll"})
    assert q_resp.status_code == 200
    assert q_resp.context["is_budget_filtered"] is True
    assert q_resp.context["budget_filtered_annual"] == Decimal("-728000.00")
    assert "Filtered Total (1 line):" in q_resp.content.decode("utf-8")

    csv_resp = client.get(reverse("csuite:export_weekly_pnl"))
    assert csv_resp.status_code == 200
    csv_lines = [line.split(",") for line in csv_resp.content.decode("utf-8").strip().splitlines()]
    headers = csv_lines[0]
    assert "Add-Backs" in headers
    ab_idx = headers.index("Add-Backs")
    cf_idx = headers.index("Cash Flow")
    w50_row = next(r for r in csv_lines[1:] if r[2] == "2026-12-13")
    assert w50_row[ab_idx] == "-50184.62"
    sum_cols = sum((Decimal(w50_row[i]) for i in range(4, cf_idx)), Decimal("0.00"))
    assert sum_cols == Decimal(w50_row[cf_idx])

    # Per-Car Annual Economics excludes Add-Backs from Running Costs / Car and renders all 6 cards
    g = snap["growth"]
    assert abs(
        (g["gross_income_per_car"] + g["running_costs_per_car"] + g["overhead_per_car"])
        - g["net_income_per_car"]
    ) <= Decimal("0.02")
    assert abs(
        (g["net_income_per_car"] + g["add_backs_per_car"]) - g["fcf_per_car"]
    ) <= Decimal("0.02")

    growth_resp = client.get(reverse("csuite:dashboard"), {"tab": "growth"})
    assert growth_resp.status_code == 200
    growth_html = growth_resp.content.decode("utf-8")
    for label in (
        "Gross Income / Car",
        "Running Costs / Car",
        "Overhead / Car",
        "Net Income / Car",
        "Add-Backs / Car",
        "Excess FCF / Car",
    ):
        assert label in growth_html

    # sync_mirror_downstream --flush-caches bumps CACHE_NS_CSUITE unconditionally
    ver_before = get_cache_version(CACHE_NS_CSUITE)
    cmd_out = io.StringIO()
    call_command(
        "sync_mirror_downstream",
        "--flush-caches",
        "--no-warm",
        "--no-emails",
        stdout=cmd_out,
    )
    assert "caches=flushed" in cmd_out.getvalue()
    assert get_cache_version(CACHE_NS_CSUITE) > ver_before


@pytest.mark.django_db
def test_operating_debt_service_vs_personal_medallion_loans_economic_separation(client, seeded_pos_mirror, tmp_path):
    """
    Verify Option B economic differentiation in C-Suite Financials:
    1. Vehicle + SBA loans = Operating Debt Service (100% deducted in FCF & Net Profit).
    2. Medallion loans = Owner Personal Debt serviced from distributions:
       - Active medallion w/ loan > $600/mo (-$1,000): Net Profit charges -$600/mo base lease.
       - Active medallion w/ loan < $600/mo (-$300): Net Profit still charges -$600/mo base lease.
       - Multiple loans on same active medallion count as 1 medallion ($600/mo base, not $1,200/mo).
       - Departed medallion w/ open personal loan: 100% added back to Net Profit.
    3. Zero false loan_pnl_variance regardless of category (Operating Debt Service / Loans / Medallion Expense).
    4. Importer classifies workbook Loans into Operating Debt Service vs Owner Medallion Loans.
    5. Summary, Loans, Weekly Report, Weekly P&L, Print, Email & CSV render split sections accurately.
    """
    cfg = CsuiteSettings.get_solo()
    cfg.base_lease_rate_monthly = Decimal("600.00")
    cfg.use_live_weekly_baselines = False
    cfg.link_live_tif_forecast = False
    cfg.save()

    # 3 active medallions:
    # - 1A01: dist=$1,400, 2 personal medallion loans totaling -$1,000/mo (-$700 + -$300)
    # - 2B02: dist=$1,000, 1 personal medallion loan of -$300/mo (< $600 base)
    # - 3C03: dist=$600, Public (no loan)
    # Plus departed 9Z99: NOT in active distributions, 1 open personal medallion loan of -$500/mo
    MedallionDistribution.objects.create(medallion_no="1A01", monthly_distribution=Decimal("1400.00"))
    MedallionDistribution.objects.create(medallion_no="2B02", monthly_distribution=Decimal("1000.00"))
    MedallionDistribution.objects.create(medallion_no="3C03", monthly_distribution=Decimal("600.00"))

    MedallionOwnership.objects.create(medallion_no="1A01", owner="Billy M", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="2B02", owner="Tony G", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="3C03", owner="Public", shares=Decimal("1.0000"))

    # Multiple loans on 1A01
    MedallionLoan.objects.create(
        medallion_no="1A01", lender="Alma Bank", loan_number="M1",
        initial_note=Decimal("120000.00"), term_length=60, origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-700.00"), note_a_interest_rate=Decimal("0.04000"),
    )
    MedallionLoan.objects.create(
        medallion_no="1A01", lender="Alma Bank", loan_number="M2",
        initial_note=Decimal("50000.00"), term_length=60, origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-300.00"), note_a_interest_rate=Decimal("0.04000"),
    )
    # Loan < $600 base on 2B02
    MedallionLoan.objects.create(
        medallion_no="2B02", lender="Field Point", loan_number="M3",
        initial_note=Decimal("40000.00"), term_length=60, origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-300.00"), note_a_interest_rate=Decimal("0.04000"),
    )
    # Departed medallion loan on 9Z99
    MedallionLoan.objects.create(
        medallion_no="9Z99", lender="Field Point", loan_number="M4",
        initial_note=Decimal("80000.00"), term_length=60, origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-500.00"), note_a_interest_rate=Decimal("0.04000"),
    )

    # Operating loans: Vehicle ($1,000/mo via manual_payment_override) + SBA ($500/mo)
    VehicleLoan.objects.create(
        vin="5TDYRKEC000001A01", lender="Toyota Financial", loan_number="V1",
        purchase_price=Decimal("50000.00"), loan_amount=Decimal("35000.00"),
        term_length=36, origination_date=date(2025, 1, 1), interest_rate=Decimal("0.08750"),
        manual_payment_override=Decimal("-1000.00"),
    )
    SbaLoan.objects.create(
        company="QML SBA", lender="SBA", loan_number="SBA-OP-1",
        note_a=Decimal("100000.00"), term_length=300, origination_date=date(2021, 1, 1),
        monthly_payment=Decimal("-500.00"), interest_rate=Decimal("0.03000"),
    )

    # Run-Rate P&L lines
    RecurringLineItem.objects.create(
        sort_order=10, account="Gross Lease", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_MONTHLY, monthly_amount=Decimal("10000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Vehicle Loans", category="Operating Debt Service",
        calc_mode=RecurringLineItem.CalcMode.LINKED_VEHICLE_LOANS,
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="SBA Loan", category="Operating Debt Service",
        calc_mode=RecurringLineItem.CalcMode.LINKED_SBA_LOAN,
    )
    RecurringLineItem.objects.create(
        sort_order=40, account="Alma Bank", category="Owner Medallion Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER, linked_lender="Alma Bank",
    )
    RecurringLineItem.objects.create(
        sort_order=50, account="Field Point", category="Owner Medallion Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER, linked_lender="Field Point",
    )
    RecurringLineItem.objects.create(
        sort_order=60, account="Excess Lease", category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=70, account="Base Lease", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_BASE_LEASE,
    )

    as_of_wed = date(2026, 12, 16)
    snap = compute_csuite_snapshot(as_of=as_of_wed)

    # 1. Balance sheet debt split
    loans = snap["loans"]
    assert loans["operating_debt_count"] == 2
    assert loans["operating_debt_monthly"] == Decimal("-1500.00")
    assert loans["operating_debt_balance"] == loans["total_vehicle_balance"] + loans["total_sba_balance"]
    assert loans["total_medallion_monthly"] == Decimal("-1800.00")
    assert loans["total_debt_monthly"] == Decimal("-3300.00")

    # 2. Zero false variance alert & Base-Lease-anchored per-medallion split
    b = snap["budget"]
    d = snap["distributions"]
    assert b["has_loan_pnl_variance"] is False
    assert b["operating_loans_annual"] == Decimal("-18000.00")
    assert b["medallion_loans_annual"] == Decimal("-21600.00")
    # Loan Base Lease portions: 1A01 (-$600/mo) + 2B02 (-$300/mo) = -$900/mo = -$10,800/yr
    # Departed 9Z99 (-$500/mo) contributes $0 to Base Lease and 100% (-$6,000/yr) to Over Base
    assert b["loaned_active_medallion_count"] == 2
    assert b["medallion_loan_base_lease_annual"] == Decimal("-10800.00")
    # Over base = -21,600 - (-10,800) = -$10,800 (-$400*12 from 1A01 + -$500*12 from departed 9Z99)
    assert b["medallion_loan_over_base_annual"] == Decimal("-10800.00")
    assert b["medallion_loan_over_base_profit_add"] == Decimal("10800.00")

    # 3. Verify exact economic Net Profit (Base-Lease anchored):
    # - 1A01 (dist $1,400, loan -$1,000): loan_base=-$600, loan>base=-$400, base_cash=$0, excess=-$400
    # - 2B02 (dist $1,000, loan -$300): loan_base=-$300, loan>base=$0, base_cash=-$300, excess=-$400
    # - 3C03 (dist $600, Public auto-excl): loan_base=$0, base_cash=-$600, excess=$0
    # - 9Z99 (departed, loan -$500): loan_base=$0, loan>base=-$500, base_cash=$0 (no leak!), excess=$0
    assert d["base_lease_third_party_monthly"] == Decimal("-900.00")   # -$10,800/yr
    assert d["excess_lease_monthly"] == Decimal("-800.00")             # -$9,600/yr
    assert d["departed_loan_monthly"] == Decimal("-500.00")
    # FCF = 120,000 - 18,000 (Op Loans) - 21,600 (Med Loans) - 9,600 (Excess) - 10,800 (Base Lease) = $60,000
    # Net Profit = 120,000 - 18,000 (Op Loans) - 3 * 600 * 12 (3 active medallions @ Base Lease) = $80,400
    assert snap["summary"]["excess_cash_flow_yearly"] == Decimal("60000.00")
    assert snap["summary"]["current_net_profit"] == Decimal("80400.00")

    # Growth tab per-car identity still exact
    g = snap["growth"]
    assert abs((g["gross_income_per_car"] + g["running_costs_per_car"] + g["overhead_per_car"]) - g["net_income_per_car"]) <= Decimal("0.02")
    assert abs((g["net_income_per_car"] + g["add_backs_per_car"]) - g["fcf_per_car"]) <= Decimal("0.02")

    # Moving Vehicle Loans to Medallion Expense still keeps zero variance warning
    veh_line = RecurringLineItem.objects.get(account="Vehicle Loans")
    veh_line.category = "Medallion Expense"
    veh_line.save()
    snap_moved = compute_csuite_snapshot(as_of=as_of_wed)
    assert snap_moved["budget"]["has_loan_pnl_variance"] is False
    veh_line.category = "Operating Debt Service"
    veh_line.save()

    # 4. Seed W50 receipts & Curb for Weekly Report / Print / Email / CSV verification
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount
            ) VALUES
                (98001, '2026-12-10', '1A01', 'H1', 'D1', -1000.00, 2500.00, 900.00, 0.00, 0.00, 0.00),
                (98002, '2026-12-11', '2B02', 'H2', 'D2', -1000.00, 2500.00, 900.00, 0.00, 0.00, 0.00);
            """
        )
    seeded_pos_mirror.commit()
    CurbSettlementDay.objects.create(
        payment_id="P-OP-DEBT",
        receipt_date=date(2026, 12, 8),
        sub_total=Decimal("60000.00"),
        processing_fees=Decimal("-1500.00"),
        deductions=Decimal("-500.00"),
        total=Decimal("58000.00"),
        processing_rate=Decimal("-0.025000"),
        source=CurbSettlementDay.Source.CURB_API,
    )

    wr = build_weekly_report_context(week_end=date(2026, 12, 13), as_of=as_of_wed, snapshot=snap)
    assert wr["has_loan_split"] is True
    assert [r["label"] for r in wr["operating_loan_rows"]] == [
        "Vehicle Loans",
        "SBA Loan",
        "Total Operating Debt Service",
    ]
    assert [r["label"] for r in wr["medallion_loan_rows"]] == [
        "Alma Bank",
        "Field Point",
        "Total Owner Medallion Loans",
    ]
    assert sum((r["total"] for r in wr["net_profit_rows"][:-1]), Decimal("0.00")) == wr["week"]["net_profit"]
    assert "Owner Medallion Loans (Net of Base Lease)" in [r["label"] for r in wr["net_profit_rows"]]

    # Lock W50 and verify persisted split fields on WeeklyFinancialHistory
    lock_res = lock_week(date(2026, 12, 13), as_of=as_of_wed)
    assert lock_res["locked"] is True
    hist = WeeklyFinancialHistory.objects.get(week_end=date(2026, 12, 13))
    assert hist.operating_loans == wr["week"]["operating_loans"]
    assert hist.medallion_loans == wr["week"]["medallion_loans"]
    assert hist.medallion_loan_over_base_weekly == wr["week"]["medallion_loan_over_base_weekly"]
    assert hist.operating_loans + hist.medallion_loans == hist.loans

    # UI views & CSV export
    fin_ro = _make_user("cs_split_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    client.force_login(fin_ro)

    sum_html = client.get(reverse("csuite:dashboard"), {"tab": "summary"}).content.decode("utf-8")
    assert "Operating Company Debt (Vehicle &amp; SBA)" in sum_html
    assert "Owner Personal Medallion Debt (Serviced via Distributions)" in sum_html

    loans_html = client.get(reverse("csuite:dashboard"), {"tab": "loans", "sub": "medallion"}).content.decode("utf-8")
    assert "Owner Personal" in loans_html
    assert "Operating" in loans_html

    wr_html = client.get(reverse("csuite:dashboard"), {"tab": "weekly_report", "week_end": "2026-12-13"}).content.decode("utf-8")
    assert "Operating Debt Service" in wr_html
    assert "Owner Personal Medallion Loans" in wr_html

    print_html = client.get(reverse("csuite:weekly_report_print"), {"week_end": "2026-12-13"}).content.decode("utf-8")
    assert "Operating Debt Service" in print_html
    assert "Owner Personal Medallion Loans" in print_html

    pkt_html = client.get(reverse("csuite:weekly_packet_print"), {"week_end": "2026-12-13"}).content.decode("utf-8")
    assert "Operating Debt Service" in pkt_html
    assert "Owner Personal Medallion Loans" in pkt_html

    csv_resp = client.get(reverse("csuite:export_weekly_pnl"))
    csv_lines = [line.split(",") for line in csv_resp.content.decode("utf-8").strip().splitlines()]
    headers = csv_lines[0]
    assert "Operating Debt Service" in headers
    assert "Owner Medallion Loans" in headers
    cf_idx = headers.index("Cash Flow")
    w50_row = next(r for r in csv_lines[1:] if r[2] == "2026-12-13")
    assert sum((Decimal(w50_row[i]) for i in range(4, cf_idx)), Decimal("0.00")) == Decimal(w50_row[cf_idx])

    # 5. Workbook importer auto-splits Type='Loans' into Operating Debt Service vs Owner Medallion Loans
    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "Medallion_Loans",
                [
                    [("Medallion", None), ("Lender", None), ("Initial Note", None), ("Term Length", None), ("Monthly Payment", None)],
                    [("1A01", None), ("Alma Bank", None), (100000, None), (60, None), (-1000, None)],
                ],
            ),
            (
                "Recurring_Expenses",
                [
                    [("Account", None), ("Type", None), ("Occurrence", None), ("Monthly", None), ("Annual", None)],
                    [("Vehicle Loans", None), ("Loans", None), ("Monthly", None), (-500, None), (-6000, None)],
                    [("SBA Loan", None), ("Loans", None), ("Monthly", None), (-400, None), (-4800, None)],
                    [("Alma Bank", None), ("Loans", None), ("Monthly", None), (-1000, None), (-12000, None)],
                ],
            ),
        ]
    )
    wb_path = tmp_path / "split_loans.xlsx"
    wb_path.write_bytes(xlsx_bytes)
    import_csuite_workbook(wb_path, dry_run=False)
    assert RecurringLineItem.objects.get(account="Vehicle Loans").category == "Operating Debt Service"
    assert RecurringLineItem.objects.get(account="SBA Loan").category == "Operating Debt Service"
    assert RecurringLineItem.objects.get(account="Alma Bank").category == "Owner Medallion Loans"


@pytest.mark.django_db
def test_distribution_exclude_toggle_rbac_public_auto_and_per_medallion_cash_outflow(
    client, seeded_pos_mirror
):
    """
    Verify:
    1. Public ownership auto-excludes medallions > $600/mo from Excess Lease.
    2. Manual exclude_from_excess toggle route is RBAC-gated (READ_ONLY -> 403, EDIT -> 302 + AuditLog + cache bump).
    3. Toggling exclude_from_excess flips Excess Lease -> Base/3rd-Party Lease and updates Net Profit.
    4. Distribution filters, CSV export columns, and Per-Medallion Weekly P&L actual cash outflow max(D, |L|).
    """
    cfg = CsuiteSettings.get_solo()
    cfg.base_lease_rate_monthly = Decimal("600.00")
    cfg.use_live_weekly_baselines = False
    cfg.link_live_tif_forecast = False
    cfg.save()

    d_exec = MedallionDistribution.objects.create(
        medallion_no="1E01", corporation="Exec Corp", monthly_distribution=Decimal("1000.00")
    )
    d_loan = MedallionDistribution.objects.create(
        medallion_no="2L02", corporation="Loan Corp", monthly_distribution=Decimal("600.00")
    )
    MedallionDistribution.objects.create(
        medallion_no="3P03", corporation="Public Corp", monthly_distribution=Decimal("900.00")
    )

    MedallionOwnership.objects.create(medallion_no="1E01", owner="Billy M", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="2L02", owner="Billy M", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="3P03", owner="Public", shares=Decimal("1.0000"))

    MedallionLoan.objects.create(
        medallion_no="2L02",
        lender="Alma Bank",
        loan_number="L-2L02",
        initial_note=Decimal("120000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-1200.00"),
        note_a_interest_rate=Decimal("0.04000"),
    )

    RecurringLineItem.objects.create(
        sort_order=10, account="Lease Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_MONTHLY, monthly_amount=Decimal("10000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Alma Bank", category="Owner Medallion Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER, linked_lender="Alma Bank",
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="Excess Lease", category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=40, account="Base Lease", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_BASE_LEASE,
    )

    as_of_wed = date(2026, 12, 16)
    snap_before = compute_csuite_snapshot(as_of=as_of_wed)
    assert snap_before["distributions"]["excess_lease_monthly"] == Decimal("-400.00")
    assert snap_before["distributions"]["base_lease_third_party_monthly"] == Decimal("-1500.00")
    assert snap_before["budget"]["medallion_loan_over_base_annual"] == Decimal("-7200.00")
    # Net profit = 120000 - (600 [1E01] + 600 [2L02] + 900 [3P03])*12 = 120000 - 25200 = 94800
    assert snap_before["summary"]["current_net_profit"] == Decimal("94800.00")

    fin_ro = _make_user("cs_dist_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    fin_edit = _make_user("cs_dist_edit", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT)

    toggle_url = reverse("csuite:distribution_toggle_exclude", args=[d_exec.pk])

    # READ_ONLY blocked with 403
    client.force_login(fin_ro)
    ro_resp = client.post(toggle_url)
    assert ro_resp.status_code == 403
    d_exec.refresh_from_db()
    assert d_exec.exclude_from_excess is False

    # READ_ONLY cannot see toggle buttons in UI
    dist_html_ro = client.get(
        reverse("csuite:dashboard"), {"tab": "ownership", "sub": "distributions"}
    ).content.decode("utf-8")
    assert "Public (Auto)" in dist_html_ro
    assert toggle_url not in dist_html_ro

    # EDIT can toggle exclude_from_excess with AuditLog + cache version bump
    client.force_login(fin_edit)
    ver_before = get_cache_version(CACHE_NS_CSUITE)
    edit_resp = client.post(toggle_url, {"dist_filter": "excess"})
    assert edit_resp.status_code == 302
    assert "dist_filter=excess" in edit_resp.url
    d_exec.refresh_from_db()
    assert d_exec.exclude_from_excess is True
    assert get_cache_version(CACHE_NS_CSUITE) > ver_before
    assert AuditLog.objects.filter(
        module="csuite",
        action="CSUITE_DISTRIBUTION_TOGGLE_EXCLUDE",
        record_id=str(d_exec.pk),
    ).exists()

    snap_after = compute_csuite_snapshot(as_of=as_of_wed)
    assert snap_after["distributions"]["excess_lease_monthly"] == Decimal("0.00")
    assert snap_after["distributions"]["base_lease_third_party_monthly"] == Decimal("-1900.00")
    # Net profit drops by $400/mo ($4,800/yr) because 1E01 is now treated as 3rd-party cost
    assert snap_after["summary"]["current_net_profit"] == Decimal("90000.00")

    # Filter pills & CSV export
    excl_html = client.get(
        reverse("csuite:dashboard"), {"tab": "ownership", "sub": "distributions", "dist_filter": "excluded"}
    ).content.decode("utf-8")
    assert "1E01" in excl_html
    assert "3P03" in excl_html
    assert "2L02" not in excl_html

    csv_resp = client.get(reverse("csuite:export_ownership"), {"sub": "distributions"})
    csv_text = csv_resp.content.decode("utf-8")
    assert "Base / 3rd-Party Lease,Loan > Base,Excess Lease (Over Reg),Operating Lease Cost,Exclusion" in csv_text
    assert "Excluded (Manual)" in csv_text
    assert "Public (Auto)" in csv_text

    # Per-Medallion Weekly P&L uses actual cash outflow max(D, |L|) = $1,200/mo for 2L02
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_receipt_summaries (
                receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                payment_amount, cc_card_amount, medallion_lease_amount,
                ez_pass_amount, ticket_amount, savings_amount
            ) VALUES
                (99001, '2026-12-10', '2L02', 'H2', 'D2', -1000.00, 2500.00, 900.00, 0.00, 0.00, 0.00);
            """
        )
    seeded_pos_mirror.commit()
    mp = compute_per_medallion_weekly_pnl(week_end=date(2026, 12, 13), as_of=as_of_wed, snapshot=snap_after)
    row_2l02 = next(r for r in mp["rows"] if r["medallion_no"] == "2L02")
    # -1200 * 12 / 52 = -276.92 (instead of -600 * 12 / 52 = -138.46)
    assert row_2l02["medallion_lease"] == Decimal("-276.92")


@pytest.mark.django_db
def test_profit_flow_reconciliation_partner_skew_add_backs_and_base_lease_memo(seeded_pos_mirror):
    """
    Verify 100.00% reconciliation of Current Net Profit across all 5 channels,
    auto-inference for Messados / Messados Family / Georgiton / Georgiton Family / Public,
    zero double-counting when LINKED_EXCESS_LEASE is moved to Add Backs,
    50/50 split attribution, Base Lease memo isolation, and partner skew math.
    """
    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.base_lease_rate_monthly = Decimal("600.00")
    cfg.save()

    # 1M01: Messados (100%), dist=$1,400, loan=-$1,000 -> excess=$400/mo ($4,800/yr), loan>base=$400/mo ($4,800/yr), base_memo=$7,200/yr
    MedallionLoan.objects.create(
        medallion_no="1M01",
        lender="Alma Bank",
        initial_note=Decimal("150000.00"),
        term_length=60,
        origination_date=date(2024, 1, 1),
        monthly_payment=Decimal("-1000.00"),
        note_a_interest_rate=Decimal("0.04000"),
    )
    MedallionDistribution.objects.create(medallion_no="1M01", monthly_distribution=Decimal("1400.00"))
    MedallionOwnership.objects.create(
        medallion_no="1M01", owner="Billy M", beneficial_owner="Messados", shares=Decimal("1.0000")
    )

    # 2M02: Messados Family (100%), dist=$1,000, loan=$0 -> excess=$400/mo ($4,800/yr), base_memo=$7,200/yr
    MedallionDistribution.objects.create(medallion_no="2M02", monthly_distribution=Decimal("1000.00"))
    MedallionOwnership.objects.create(
        medallion_no="2M02", owner="Messados Trust", beneficial_owner="Messados Family", shares=Decimal("1.0000")
    )

    # 3G03: Georgiton Family (100%), dist=$1,000, loan=$0 -> excess=$400/mo ($4,800/yr), base_memo=$7,200/yr
    MedallionDistribution.objects.create(medallion_no="3G03", monthly_distribution=Decimal("1000.00"))
    MedallionOwnership.objects.create(
        medallion_no="3G03", owner="Tony G", beneficial_owner="Georgiton Family", shares=Decimal("1.0000")
    )

    # 4P04: Mixed 50% Public / 50% Georgiton, dist=$1,000, loan=$0 -> excess=$400/mo ($4,800/yr: $2,400 Public, $2,400 Georgiton), base_memo=$7,200 ($3,600 each)
    MedallionDistribution.objects.create(medallion_no="4P04", monthly_distribution=Decimal("1000.00"))
    MedallionOwnership.objects.create(
        medallion_no="4P04", owner="Public", beneficial_owner="Public", shares=Decimal("0.5000")
    )
    MedallionOwnership.objects.create(
        medallion_no="4P04", owner="Georgiton LLC", beneficial_owner="Georgiton", shares=Decimal("0.5000")
    )

    # Run-Rate P&L lines:
    # Gross Income: $200,000/yr
    # Base Lease: -$21,600/yr (2M02 -$600, 3G03 -$600, 4P04 -$600 -> -$1,800/mo * 12)
    # Alma Bank Medallion Loan: -$12,000/yr (base -$7,200, loan>base -$4,800)
    # Excess Medallion Lease moved into "Add Backs" (must NOT double-count!): -$19,200/yr
    # Executive Distributions (50/50 Shared): -$40,000/yr -> $20,000 Messados, $20,000 Georgiton
    # Add-Back: Messados Exec Salary: -$30,000/yr -> Messados / Messados
    # Add-Back: Georgiton Exec Salary: -$10,000/yr -> Georgiton / Georgiton
    RecurringLineItem.objects.create(
        sort_order=10, account="Lease Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("200000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Base Lease", category="Medallion Expense",
        calc_mode=RecurringLineItem.CalcMode.LINKED_BASE_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=30, account="Alma Bank", category="Owner Medallion Loans",
        calc_mode=RecurringLineItem.CalcMode.LINKED_MEDALLION_LOAN_LENDER, linked_lender="Alma Bank",
    )
    RecurringLineItem.objects.create(
        sort_order=40, account="Excess Medallion Lease", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    RecurringLineItem.objects.create(
        sort_order=50, account="Executive Distributions", category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-40000.00"),
        partner_group=PartnerGroup.SHARED_50_50,
    )
    RecurringLineItem.objects.create(
        sort_order=60, account="Messados Salary", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-30000.00"),
        partner_group=PartnerGroup.MESSADOS, beneficial_owner="Messados",
    )
    RecurringLineItem.objects.create(
        sort_order=70, account="Georgiton Salary", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-10000.00"),
        partner_group=PartnerGroup.GEORGITON, beneficial_owner="Georgiton",
    )

    snap = compute_csuite_snapshot(as_of=date(2026, 12, 16))
    pf = compute_profit_flow_breakdown(snapshot=snap, period="annual")

    # Exact reconciliation to Current Net Profit
    assert pf["is_reconciled"] is True
    assert pf["reconciliation_diff_annual"] == Decimal("0.00")
    assert pf["current_net_profit_annual"] == snap["summary"]["current_net_profit"]
    # Net Profit = 200,000 - 21,600 (base cash) - 7,200 (loan base) = 171,200
    assert pf["current_net_profit_annual"] == Decimal("171200.00")

    # Channel totals (LINKED_EXCESS_LEASE in Add Backs is counted ONCE in Excess Lease, NOT Add-Backs)
    by_ch = {c["key"]: c for c in pf["channels"]}
    assert by_ch["excess_lease"]["amount_annual"] == Decimal("19200.00")
    assert by_ch["loan_over_base"]["amount_annual"] == Decimal("4800.00")
    assert by_ch["exec_dist"]["amount_annual"] == Decimal("40000.00")
    assert by_ch["add_backs"]["amount_annual"] == Decimal("40000.00")
    assert by_ch["retained"]["amount_annual"] == Decimal("67200.00")
    assert pf["total_distributed_annual"] == Decimal("104000.00")

    # Partner Group Totals:
    # Messados = Excess(4,800 + 4,800) + Loan>Base(4,800) + ExecDist(20,000) + AddBacks(30,000) = 64,400
    # Georgiton = Excess(4,800 + 2,400) + Loan>Base(0) + ExecDist(20,000) + AddBacks(10,000) = 37,200
    # Public = Excess(2,400) = 2,400
    assert pf["messados"]["total_annual"] == Decimal("64400.00")
    assert pf["georgiton"]["total_annual"] == Decimal("37200.00")
    assert pf["public"]["total_annual"] == Decimal("2400.00")
    assert pf["unassigned"]["total_annual"] == Decimal("0.00")

    # 50/50 Skew & Equalization:
    # Partner allocated = 101,600 -> 50/50 target = 50,800 each
    # Messados ahead by 27,200 (+13,600 vs 50/50); Georgiton -13,600 vs 50/50
    assert pf["partner_allocated_annual"] == Decimal("101600.00")
    assert pf["target_50_50_annual"] == Decimal("50800.00")
    assert pf["gap_m_minus_g_annual"] == Decimal("27200.00")
    assert pf["equalization_transfer_annual"] == Decimal("13600.00")
    assert pf["leading_group"] == "Messados"
    assert pf["messados"]["pct_of_partner_split"] == Decimal("63.39")
    assert pf["georgiton"]["pct_of_partner_split"] == Decimal("36.61")

    # Base Lease Memo is strictly separate (Messados 2 meds = $14,400; Georgiton 1.5 meds = $10,800; Public 0.5 med = $3,600)
    assert pf["messados"]["base_lease_memo_annual"] == Decimal("14400.00")
    assert pf["georgiton"]["base_lease_memo_annual"] == Decimal("10800.00")
    assert pf["public"]["base_lease_memo_annual"] == Decimal("3600.00")
    assert pf["total_base_lease_memo_annual"] == Decimal("28800.00")

    # Monthly cadence scales cleanly
    pf_mo = compute_profit_flow_breakdown(snapshot=snap, period="monthly")
    assert pf_mo["messados"]["total_display"] == Decimal("5366.67")
    assert pf_mo["georgiton"]["total_display"] == Decimal("3100.00")
    assert pf_mo["sankey"]["has_flow"] is True


@pytest.mark.django_db
def test_profit_flow_views_inline_mapping_rbac_csv_and_print_exclusion(client, seeded_pos_mirror):
    """
    Verify:
    - Finance Gate & READ_ONLY 403 enforcement on inline mapping POSTs
    - Inline Beneficial Owner mapping + Run-Rate P&L line tagging update calculations & AuditLog
    - CSV export works for both READ_ONLY and EDIT Finance users
    - Executive Printable Report does NOT contain Profit Flow / Messados / Georgiton data
    """
    cfg = CsuiteSettings.get_solo()
    cfg.use_live_weekly_baselines = False
    cfg.save()

    MedallionDistribution.objects.create(medallion_no="1X01", monthly_distribution=Decimal("1000.00"))
    MedallionOwnership.objects.create(
        medallion_no="1X01", owner="Custom Holding LLC", beneficial_owner="Custom Holding LLC", shares=Decimal("1.0000")
    )
    RecurringLineItem.objects.create(
        sort_order=10, account="Lease Income", category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("100000.00"),
    )
    RecurringLineItem.objects.create(
        sort_order=20, account="Excess Lease", category="Excess Medallion Lease over Base",
        calc_mode=RecurringLineItem.CalcMode.LINKED_EXCESS_LEASE,
    )
    ab_line = RecurringLineItem.objects.create(
        sort_order=30, account="Owner Auto Perk", category="Add Backs",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL, annual_amount=Decimal("-12000.00"),
    )

    fin_ro = _make_user("pf_ro", "Operations", has_finance_access=True, csuite_level=ACCESS_READ_ONLY)
    fin_edit = _make_user("pf_edit", "Operations", has_finance_access=True, csuite_level=ACCESS_EDIT)

    owner_post_url = reverse("csuite:save_owner_partner_group")
    line_post_url = reverse("csuite:save_budget_line_partner_group")

    # READ_ONLY can view tab & CSV, cannot POST mappings
    client.force_login(fin_ro)
    ro_page = client.get(reverse("csuite:dashboard"), {"tab": "profit_flow"})
    assert ro_page.status_code == 200
    ro_html = ro_page.content.decode("utf-8")
    assert "Custom Holding LLC" in ro_html
    assert "Owner Auto Perk" in ro_html
    assert "Edit access required" in ro_html

    assert client.post(
        owner_post_url, {"display_name": "Custom Holding LLC", "partner_group": PartnerGroup.MESSADOS}
    ).status_code == 403
    assert client.post(
        line_post_url, {"line_id": ab_line.pk, "partner_group": PartnerGroup.GEORGITON}
    ).status_code == 403
    assert client.get(reverse("csuite:export_profit_flow")).status_code == 200

    # EDIT can map Beneficial Owner and tag Add-Back line
    client.force_login(fin_edit)
    r1 = client.post(
        owner_post_url,
        {"display_name": "Custom Holding LLC", "partner_group": PartnerGroup.MESSADOS, "period": "monthly"},
    )
    assert r1.status_code == 302
    assert "period=monthly" in r1.url
    assert BeneficialOwnerGroup.objects.filter(
        normalized_name="custom holding llc", partner_group=PartnerGroup.MESSADOS
    ).exists()

    r2 = client.post(
        line_post_url,
        {
            "line_id": ab_line.pk,
            "partner_group": PartnerGroup.GEORGITON,
            "beneficial_owner": "Georgiton Family",
        },
    )
    assert r2.status_code == 302
    ab_line.refresh_from_db()
    assert ab_line.partner_group == PartnerGroup.GEORGITON
    assert ab_line.beneficial_owner == "Georgiton Family"

    assert AuditLog.objects.filter(module="csuite", action="CSUITE_OWNER_PARTNER_GROUP_UPDATED").exists()
    assert AuditLog.objects.filter(module="csuite", action="CSUITE_BUDGET_LINE_PARTNER_GROUP_UPDATED").exists()

    # Re-check Profit Flow after tagging
    pf_after = compute_profit_flow_breakdown(period="annual")
    assert pf_after["has_unmapped"] is False
    assert pf_after["messados"]["total_annual"] == Decimal("4800.00")
    assert pf_after["georgiton"]["total_annual"] == Decimal("12000.00")
    assert pf_after["leading_group"] == "Georgiton"

    # Drill-down works cleanly
    drill = client.get(
        reverse("csuite:dashboard"), {"tab": "profit_flow", "bo": "custom holding llc"}
    )
    assert drill.status_code == 200
    assert "Audit Trail Drill-Down" in drill.content.decode("utf-8")
    assert "1X01" in drill.content.decode("utf-8")

    # Summary tab displays compact 50/50 scorecard
    sum_resp = client.get(reverse("csuite:dashboard"), {"tab": "summary"})
    assert sum_resp.status_code == 200
    assert "Messados vs. Georgiton" in sum_resp.content.decode("utf-8")

    # CSV export includes Partner Group & Beneficial Owner rows + Base Lease (Memo)
    csv_text = client.get(reverse("csuite:export_profit_flow"), {"period": "annual"}).content.decode("utf-8")
    assert "Base Lease (Memo)" in csv_text
    assert "Custom Holding LLC" in csv_text
    assert "Georgiton Family" in csv_text

    # Executive Printable Report MUST NOT include Profit Flow / Messados / Georgiton content
    WeeklyFinancialHistory.objects.create(
        week_start=date(2026, 12, 7),
        week_end=date(2026, 12, 13),
        week_number=50,
        curb_net=Decimal("50000.00"),
        cash_flow=Decimal("10000.00"),
        meds_paid_out=1,
        current_medallions=1,
        source=WeeklyFinancialHistory.Source.SNAPSHOT,
        is_locked=True,
    )
    print_html = client.get(
        reverse("csuite:weekly_report_print"), {"week_end": "2026-12-13"}
    ).content.decode("utf-8")
    assert "Messados" not in print_html
    assert "Georgiton" not in print_html
    assert "Profit Flow" not in print_html


@pytest.mark.django_db
def test_profit_flow_attributions_preserved_across_workbook_reimport(seeded_pos_mirror):
    """Workbook re-imports must preserve BeneficialOwnerGroup and RecurringLineItem partner tags."""
    BeneficialOwnerGroup.objects.create(
        display_name="Billy M",
        partner_group=PartnerGroup.MESSADOS,
    )
    RecurringLineItem.objects.create(
        sort_order=10,
        account="Executive Distributions",
        category="Executive Distributions",
        calc_mode=RecurringLineItem.CalcMode.FIXED_ANNUAL,
        annual_amount=Decimal("-100000.00"),
        partner_group=PartnerGroup.SHARED_50_50,
        beneficial_owner="50/50 Partners",
    )

    wb_bytes = _build_minimal_xlsx(
        [
            (
                "Distributions",
                [
                    [("Medallion", None), ("Corporation", None), ("Monthly Distribution", None)],
                    [("1A11", None), ("1A11 Corp", None), (1000.0, None)],
                ],
            ),
            (
                "Ownership",
                [
                    [("Medallion", None), ("Owner", None), ("Shares", None), ("Beneficial Owner", None)],
                    [("1A11", None), ("Billy M", None), (1.0, None), ("Messados Family", None)],
                ],
            ),
            (
                "Recurring_Expenses",
                [
                    [("Account", None), ("Per Car", None), ("Monthly", None), ("Annual", None), ("Category", None), ("Occurrence", None)],
                    [("Executive Distributions", None), (0.0, None), (-10000.0, None), (-120000.0, None), ("Executive Distributions", None), ("Monthly", None)],
                ],
            ),
        ]
    )

    import_csuite_workbook(io.BytesIO(wb_bytes), dry_run=False)

    assert BeneficialOwnerGroup.objects.filter(
        normalized_name="billy m", partner_group=PartnerGroup.MESSADOS
    ).exists()
    reloaded = RecurringLineItem.objects.get(account="Executive Distributions")
    assert reloaded.partner_group == PartnerGroup.SHARED_50_50
    assert reloaded.beneficial_owner == "50/50 Partners"







