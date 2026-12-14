import io
import zipfile
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import get_operations_module_keys
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.csuite.finance_math import (
    datedif_months,
    edate,
    excel_fv,
    excel_pmt,
    excel_pv,
)
from apps.csuite.importer import import_csuite_workbook
from apps.csuite.models import (
    CsuiteSettings,
    MedallionDistribution,
    MedallionLoan,
    MedallionOwnership,
    RecurringLineItem,
    SbaLoan,
    VehicleLoan,
)
from apps.csuite.services import (
    compute_csuite_snapshot,
    compute_distribution_over_reg,
    compute_medallion_loan_snapshot,
    compute_sba_loan_snapshot,
    compute_vehicle_loan_snapshot,
)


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

    # Branch 1: no lender & monthly_distribution > base -> dist - base
    assert compute_distribution_over_reg(
        monthly_distribution=Decimal("1000.00"),
        lender="",
        loan_payment=Decimal("0.00"),
        base_lease_rate=base,
    ) == Decimal("400.00")

    # Branch 2: lender present (MOD) & loan_payment == 0 -> dist - base
    assert compute_distribution_over_reg(
        monthly_distribution=Decimal("900.00"),
        lender="MOD",
        loan_payment=Decimal("0.00"),
        base_lease_rate=base,
    ) == Decimal("300.00")

    # Branch 3: lender & loan_payment < 0 -> dist + loan_payment
    assert compute_distribution_over_reg(
        monthly_distribution=Decimal("1500.00"),
        lender="Alma Bank",
        loan_payment=Decimal("-1024.21"),
        base_lease_rate=base,
    ) == Decimal("475.79")

    # Seed 3 medallions to verify exact Excess Lease & Base Lease accounting identity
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
    MedallionDistribution.objects.create(medallion_no="3C33", monthly_distribution=Decimal("600.00"))

    MedallionOwnership.objects.create(medallion_no="1A11", owner="Billy M", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="2B22", owner="Tony G", shares=Decimal("1.0000"))
    MedallionOwnership.objects.create(medallion_no="3C33", owner="Public", shares=Decimal("1.0000"))

    snap = compute_csuite_snapshot(as_of=date(2026, 6, 1))
    d = snap["distributions"]
    l = snap["loans"]
    o = snap["ownership"]

    # Over Reg: 1A11 = 1400 + (-1000) = 400; 2B22 = 1000 - 600 = 400; 3C33 = 600 - 600 = 0 -> Total 800
    assert d["total_over_reg_monthly"] == Decimal("800.00")
    assert d["excess_lease_monthly"] == Decimal("-800.00")
    # Accounting identity: excess_lease + base_lease_3rd_party + total_med_loans == -total_dist
    assert (
        d["excess_lease_monthly"]
        + d["base_lease_third_party_monthly"]
        + l["total_medallion_monthly"]
        == -d["total_monthly"]
    )
    assert o["exec_medallions"] == Decimal("2.00")
    assert o["public_monthly"] == Decimal("600.00")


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

    # 1. Static TIF baseline ($2,862,625)
    snap_static = compute_csuite_snapshot(as_of=date(2026, 6, 1))
    by_acct = {r["account"]: r for r in snap_static["budget"]["rows"]}
    assert by_acct["TIF Income"]["annual"] == Decimal("2862625.00")
    assert by_acct["Parts"]["monthly"] == Decimal("-1000.00")
    assert by_acct["Parts Rebates"]["monthly"] == Decimal("167.00")
    assert by_acct["Alma Bank"]["monthly"] == Decimal("-1000.00")
    assert by_acct["SBA Loan"]["monthly"] == Decimal("-500.00")
    assert by_acct["Payroll"]["annual"] == Decimal("-520000.00")

    # Verify Net Profit formula: excess_cf - exec_dist - excess_lease + exec_payroll
    expected_np = (
        snap_static["summary"]["excess_cash_flow_yearly"]
        - snap_static["budget"]["exec_distributions_annual"]
        - snap_static["budget"]["excess_lease_annual"]
        + cfg.exec_payroll_annual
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
