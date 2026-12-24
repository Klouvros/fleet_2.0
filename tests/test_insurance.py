from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import io
import zipfile

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from apps.check_ins.models import CheckInRecord
from apps.core.cache_utils import invalidate_insurance_cache
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import get_operations_module_keys
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.csuite.models import (
    CsuiteSettings,
    MedallionDistribution,
    RecurringLineItem,
)
from apps.csuite.services import (
    build_medallion_reconciliation_matrix,
    compute_csuite_snapshot,
)
from apps.driver_requests.models import DriverChangeItem, DriverChangeRequest
from apps.insurance.importers import (
    extract_surcharge_reasons_and_expiration,
    import_accidents_file,
    import_hereford_statement,
    preload_insurance_workbook,
    preload_wc_workbook,
)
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
    WorkersCompDueItem,
    WorkersCompPolicy,
)
from apps.insurance.services import (
    build_accidents_analytics,
    build_ddc_board,
    build_not_approved_board,
    build_peters_watch_list,
    build_surcharge_medallion_board,
    compute_liability_summary,
    compute_wc_summary,
    get_not_approved_driver_alert,
    parse_bekmans_surcharge_note,
    reconcile_departed_driver_surcharge_reasons,
    resolve_medallion_longevity,
    sync_accidents_from_bekmans,
)


def _make_user(
    username: str,
    role: str = "Operations",
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    module_levels: dict[str, str] | None = None,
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
    if module_levels and not is_superuser:
        for key, lvl in module_levels.items():
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": lvl},
            )
    return user


def _build_minimal_xlsx(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    """Build a valid OOXML .xlsx archive in memory for streaming importer tests."""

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
        wb_sheets = []
        rels = []
        for s_idx, (name, rows) in enumerate(sheets, start=1):
            rid = f"rId{s_idx}"
            target = f"worksheets/sheet{s_idx}.xml"
            wb_sheets.append(f'<sheet name="{name}" sheetId="{s_idx}" r:id="{rid}"/>')
            rels.append(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{target}"/>'
            )
            row_xml = []
            for r_idx, row in enumerate(rows, start=1):
                cells = []
                for c_idx, val in enumerate(row):
                    if val is None:
                        continue
                    ref = f"{_col_letter(c_idx)}{r_idx}"
                    if isinstance(val, str):
                        esc = val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
                    else:
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            zf.writestr(
                f"xl/{target}",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>",
            )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{''.join(wb_sheets)}</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rels)}</Relationships>",
        )
    return buf.getvalue()


# ============================================================================
# 1. Split RBAC & Finance Gate Isolation
# ============================================================================

@pytest.mark.django_db
def test_split_rbac_finance_gate_isolation_and_zero_finance_leak_on_ops(client, seeded_pos_mirror):
    superuser = _make_user("ins_super", "Admin", is_superuser=True)
    admin_no_fin = _make_user("ins_admin_nofin", "Admin", grant_all_ops=True)
    ops_edit = _make_user(
        "ins_ops_edit",
        "Operations",
        module_levels={"insurance_ops": ACCESS_EDIT},
    )
    ops_ro = _make_user(
        "ins_ops_ro",
        "Operations",
        module_levels={"insurance_ops": ACCESS_READ_ONLY},
    )
    fin_ro = _make_user(
        "ins_fin_ro",
        "Operations",
        has_finance_access=True,
        module_levels={"insurance_finance": ACCESS_READ_ONLY},
    )
    fin_edit = _make_user(
        "ins_fin_edit",
        "Operations",
        has_finance_access=True,
        module_levels={"insurance_finance": ACCESS_EDIT},
    )

    # Seed realistic liability + WC spend so we can verify ZERO fleet-finance leak on /ops/insurance/
    # (Option A: per-medallion Annual Premium & Regular Base are visible on Ops, while fleet totals,
    # WC spend, Broker Commission %, and Net Per-Car Cost remain strictly Finance-gated.)
    LiabilityPolicy.objects.create(
        policy_number="CA00546001-01",
        medallion_no="1A32",
        insured_name="Harbor Cab Holdings",
        lease_type="DOV",
        annual_premium=Decimal("12500.00"),
    )
    LiabilityPolicy.objects.create(
        policy_number="CA00546002-01",
        medallion_no="2B14",
        insured_name="Queens Cab LLC",
        lease_type="DOV",
        annual_premium=Decimal("11400.00"),
    )
    WorkersCompPolicy.objects.create(
        policy_number="203WC09583",
        insured_name="QML Fleet WC",
        pay_plan="10PAY",
        annual_premium=Decimal("1043180.00"),
    )

    fin_url = reverse("insurance:finance_dashboard")
    upload_url = reverse("insurance:upload_statements")
    ops_url = reverse("insurance:ops_dashboard")
    create_sc_url = reverse("insurance:surcharge_create")
    export_sc_url = reverse("insurance:export_surcharges")

    # 1. Operations staff with insurance_ops=EDIT: full Surcharges access, 403 on Finance, zero finance secrets
    client.force_login(ops_edit)
    resp_ops = client.get(ops_url)
    assert resp_ops.status_code == 200
    ops_html = resp_ops.content.decode("utf-8")
    assert "12,500.00" in ops_html  # Per-medallion Annual Premium visible (Flagged Analysis parity)
    assert "23,900.00" not in ops_html  # Fleet-wide total liability spend never leaks on Ops
    assert "1,043,180" not in ops_html  # WC spend never leaks on Ops
    assert "Broker Commission" not in ops_html
    assert "9.0%" not in ops_html
    assert "Net Liability" not in ops_html

    assert client.get(reverse("insurance:surcharge_drawer", args=["1A32"])).status_code == 200
    assert client.get(export_sc_url).status_code == 200
    assert client.get(fin_url).status_code == 403
    assert client.get(upload_url).status_code == 403
    assert client.post(reverse("insurance:save_settings"), {}).status_code == 403

    resp_add = client.post(
        create_sc_url,
        {
            "medallion_no": "1A32",
            "driver_hack": "5410001",
            "driver_name": "Marcus Alvarez",
            "reason_codes": ["PROBATION"],
            "reason_detail": "Probation test",
            "weekly_amount": "50.00",
        },
    )
    assert resp_add.status_code == 302
    sc = MedallionSurcharge.objects.get(medallion_no="1A32")
    assert sc.weekly_amount == Decimal("50.00")

    # 2. Operations staff with insurance_ops=READ_ONLY: 200 view/drawer/CSV, 403 on mutations
    client.force_login(ops_ro)
    assert client.get(ops_url).status_code == 200
    assert client.get(reverse("insurance:surcharge_drawer", args=["1A32"])).status_code == 200
    assert client.get(export_sc_url).status_code == 200
    assert client.post(create_sc_url, {"medallion_no": "2B14", "weekly_amount": "25.00"}).status_code == 403
    assert client.post(reverse("insurance:surcharge_end", args=[sc.pk]), {}).status_code == 403
    assert client.get(fin_url).status_code == 403

    # 3. Non-superuser Admin WITHOUT Finance Gate -> 403 on /ops/finance/insurance/
    client.force_login(admin_no_fin)
    assert client.get(fin_url).status_code == 403
    assert client.get(upload_url).status_code == 403

    # 4. Finance READ_ONLY -> 200 on all finance tabs & CSVs, 403 on uploads & settings POST
    client.force_login(fin_ro)
    for tab in ("summary", "liability", "wc", "settings"):
        assert client.get(fin_url, {"tab": tab}).status_code == 200
    assert client.get(reverse("insurance:export_liability")).status_code == 200
    assert client.get(reverse("insurance:export_wc")).status_code == 200
    assert client.get(upload_url).status_code == 403
    assert client.post(reverse("insurance:save_settings"), {}).status_code == 403

    # 5. Finance EDIT -> 200 on upload & settings save, 403 on Superuser-only workbook preload
    client.force_login(fin_edit)
    assert client.get(upload_url).status_code == 200
    assert (
        client.post(
            reverse("insurance:save_settings"),
            {
                "base_rate_mod": "5551.00",
                "base_rate_dov": "9671.00",
                "base_rate_manager": "9671.00",
                "base_rate_wkly": "11102.00",
                "base_rate_default": "12325.00",
                "broker_commission_pct": "9.00",
            },
        ).status_code
        == 302
    )
    assert client.post(upload_url, {"action": "workbook_preview", "workbook_kind": "insurance_xlsx"}).status_code == 403

    # 6. Superuser -> full access to Finance & Ops including workbook preloader
    client.force_login(superuser)
    assert client.get(fin_url).status_code == 200
    assert client.get(ops_url).status_code == 200
    assert "Preload Insurance.xlsx" in client.get(upload_url).content.decode("utf-8")


# ============================================================================
# 2. Financial Math, WC Due Formula & Live C-Suite Links
# ============================================================================

@pytest.mark.django_db
def test_liability_wc_math_due_dates_csuite_live_link_and_medallions_matrix(seeded_pos_mirror):
    cfg = InsuranceSettings.get_solo()
    assert cfg.broker_commission_pct == Decimal("9.00")

    # Seed Liability policy matching exact $9,994.8133 gross average -> 9% comm removed = $757.94/car/mo
    LiabilityPolicy.objects.create(
        policy_number="CA10000001-2026",
        medallion_no="1A32",
        insured_name="Harbor Cab",
        lease_type="DOV",
        annual_premium=Decimal("9994.81"),
    )
    liab = compute_liability_summary(cfg)
    assert liab["active_count"] == 1
    assert liab["avg_annual_premium"] == Decimal("9994.81")
    assert liab["monthly_net_per_car"] == Decimal("757.9398")
    assert round(liab["monthly_net_per_car"], 2) == Decimal("757.94")

    # Changing commission % & base_rate_dov recalculates immediately
    cfg.broker_commission_pct = Decimal("10.00")
    cfg.base_rate_dov = Decimal("9000.00")
    cfg.save()
    liab2 = compute_liability_summary(cfg)
    assert round(liab2["monthly_net_per_car"], 2) == Decimal("749.61")
    assert liab2["rows"][0]["carrier_surcharge_annual"] == Decimal("994.81")

    # Reset commission back to 9% for C-Suite link test
    cfg.broker_commission_pct = Decimal("9.00")
    cfg.save()

    # WC Policy covering 2 medallions ($4,000 / 2 = $2,000/medallion)
    WorkersCompPolicy.objects.create(
        policy_number="203WC09583",
        insured_name="QML Fleet WC",
        pay_plan="10PAY",
        annual_premium=Decimal("4000.00"),
    )
    MedallionInsuranceLink.objects.create(medallion_no="1A32", wc_policy_no="203WC09583", liability_policy_no="CA10000001")
    MedallionInsuranceLink.objects.create(medallion_no="2B14", wc_policy_no="203WC09583")

    wc = compute_wc_summary()
    assert wc["active_count"] == 1
    assert wc["total_wc_annual"] == Decimal("4000.00")
    assert wc["policy_rows"][0]["linked_medallion_count"] == 2
    assert wc["policy_rows"][0]["price_per_medallion"] == Decimal("2000.00")
    assert wc["missing_wc_count"] >= 1

    # WC Due computed_due_date: future eff_date vs past eff_date
    today = eastern_today()
    future_item = WorkersCompDueItem.objects.create(
        policy_number="203WC09583",
        eff_date=today + timedelta(days=20),
        pol_annual=Decimal("4000.00"),
        paid_amt=Decimal("0.00"),
    )
    assert future_item.computed_due_date == today + timedelta(days=19)

    past_eff = today - timedelta(days=60)
    past_item = WorkersCompDueItem.objects.create(
        policy_number="203WC09583",
        eff_date=past_eff,
        pol_annual=Decimal("3650.00"),
        paid_amt=Decimal("-1000.00"),  # (-1000 / 3650) * -365 = +100 days - 15 = +85 days
    )
    assert past_item.computed_due_date == past_eff + timedelta(days=85)

    # Live C-Suite link test (static vs linked)
    for med in ("1A32", "2B14"):
        MedallionDistribution.objects.create(medallion_no=med, monthly_distribution=Decimal("1000.00"))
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

    cs_cfg = CsuiteSettings.get_solo()
    cs_cfg.link_live_liability_insurance = False
    cs_cfg.link_live_workers_comp = False
    cs_cfg.save()
    snap_static = compute_csuite_snapshot()
    by_acct_s = {r["account"]: r for r in snap_static["budget"]["rows"]}
    assert by_acct_s["Insurance: Liability"]["per_car"] == Decimal("-700.00")
    assert by_acct_s["Insurance: Workers Comp"]["annual"] == Decimal("-999999.00")

    cs_cfg.link_live_liability_insurance = True
    cs_cfg.link_live_workers_comp = True
    cs_cfg.save()
    snap_live = compute_csuite_snapshot()
    by_acct_l = {r["account"]: r for r in snap_live["budget"]["rows"]}
    assert by_acct_l["Insurance: Liability"]["per_car"] == Decimal("-757.94")
    assert by_acct_l["Insurance: Workers Comp"]["annual"] == Decimal("-4000.00")

    # C-Suite Fleet Medallions matrix surfaces Insurance coverage & missing policy flags
    matrix = build_medallion_reconciliation_matrix(filter_mode="all")
    by_med = {r["medallion_no"]: r for r in matrix["rows"]}
    assert by_med["1A32"]["liability_policy"] is not None
    assert by_med["1A32"]["wc_policy"] is not None
    assert by_med["1A32"]["missing_liability_policy"] is False
    assert by_med["3C47"]["missing_liability_policy"] is True
    assert by_med["3C47"]["missing_wc_policy"] is True


# ============================================================================
# 3. Bekman's Note Parser & Medallion-First Surcharges Exception Board
# ============================================================================

def test_parse_bekmans_surcharge_note_patterns_and_stacked_amounts():
    # Stacked manager + probation with typo SURCAHRGE
    res1 = parse_bekmans_surcharge_note(
        "WEEKLY LEASE $765; INCLUDES $35 MANAGER INSURANCE SURCHARGE + $50 PROBATION SURCAHRGE"
    )
    assert res1["detected"] is True
    assert res1["amounts"] == [Decimal("35.00"), Decimal("50.00")]
    assert res1["total_weekly"] == Decimal("85.00")

    # EXTRA INSURANCE phrasing
    res2 = parse_bekmans_surcharge_note("EXTRA INSURANCE FOR INEXP DRIVER $50")
    assert res2["total_weekly"] == Decimal("50.00")

    # 2 OR 3 DRIVER & PKD phrasing (real surcharges <= $300/wk)
    res3 = parse_bekmans_surcharge_note("2 OR 3 DRIVER $50 AND PKD $40 SURCHARGE")
    assert res3["total_weekly"] == Decimal("90.00")

    # Regular non-surcharge lease / deposit text -> $0
    res4 = parse_bekmans_surcharge_note("WEEKLY LEASE $765 DEPOSIT $1000")
    assert res4["detected"] is False
    assert res4["total_weekly"] == Decimal("0.00")

    # Regression: full weekly lease rate labeled "2 OR 3 DRIVERS $906" must NEVER be counted as a surcharge!
    res5 = parse_bekmans_surcharge_note("2 OR 3 DRIVERS $906")
    assert res5["detected"] is False
    assert res5["total_weekly"] == Decimal("0.00")
    assert any("906" in ign for ign in res5["ignored_snippets"])

    # Stacked real surcharge alongside lease total "2 OR 3 DRIVERS $906" -> only the $35 surcharge counts!
    res6 = parse_bekmans_surcharge_note("2 OR 3 DRIVERS $906; $35 MANAGER SURCHARGE")
    assert res6["amounts"] == [Decimal("35.00")]
    assert res6["total_weekly"] == Decimal("35.00")

    # Bidirectional lease/total grab guard & pipe boundary guard
    res7 = parse_bekmans_surcharge_note("$50 SURCHARGE TOTAL LEASE $815")
    assert res7["total_weekly"] == Decimal("50.00")
    res8 = parse_bekmans_surcharge_note("$50 SURCHARGE | WEEKLY LEASE $765")
    assert res8["total_weekly"] == Decimal("50.00")
    res9 = parse_bekmans_surcharge_note("MANAGER LEASE $765")
    assert res9["total_weekly"] == Decimal("0.00")

    # Negation / removal / superseded amounts & non-weekly units
    res10 = parse_bekmans_surcharge_note("REMOVED $50 SURCHARGE")
    assert res10["total_weekly"] == Decimal("0.00")
    res11 = parse_bekmans_surcharge_note("NO SURCHARGE - LEASE $250")
    assert res11["total_weekly"] == Decimal("0.00")
    res12 = parse_bekmans_surcharge_note("WAS $35 NOW $50 SURCHARGE")
    assert res12["total_weekly"] == Decimal("50.00")
    res13 = parse_bekmans_surcharge_note("$30/WK ($1560/YR) INSURANCE SURCHARGE")
    assert res13["total_weekly"] == Decimal("30.00")
    res14 = parse_bekmans_surcharge_note("$50 INS. SURCHARGE")
    assert res14["total_weekly"] == Decimal("50.00")
    res15 = parse_bekmans_surcharge_note("SURCHARGE $50 + $35")
    assert res15["total_weekly"] == Decimal("85.00")


@pytest.mark.django_db
def test_surcharge_board_exception_filters_and_embedded_date_extraction(client, seeded_pos_mirror):
    today = eastern_today()

    # Embedded date & reason extraction
    codes1, dt1 = extract_surcharge_reasons_and_expiration("inexp 0712/27 + PKD")
    assert "INEXPERIENCED" in codes1 and "PKD" in codes1
    assert dt1 == date(2027, 7, 12)
    codes2, dt2 = extract_surcharge_reasons_and_expiration("probation 12/12/26")
    assert "PROBATION" in codes2
    assert dt2 == date(2026, 12, 12)

    # Seed Primary vs Secondary driver notes + preset note + medallion pos_note in pos_mirror:
    # - 1A32: Primary driver (status_id=0) has NO pos_note; active preset has $60 SURCHARGE,
    #         Secondary driver (status_id=1) has $50 SURCHARGE, and pos_medallions.pos_note has $40 SURCHARGE
    #         -> ALL MUST BE IGNORED (strictly Primary driver `pos_note` only!).
    #         Carrier is $13,000 vs $9,671 DOV (+$3,329/yr) -> under_charged!
    # - 2B14: Primary driver has "$50 INSURANCE SURCHARGE" on `pos_note`, Carrier is $9,671 (base) -> should_not_be_surcharged!
    # - 3C47: Primary driver has "$35 MANAGER INSURANCE SURCHARGE" on `pos_note` -> non-carrier reason, NOT flagged should_not!
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_medallions SET pos_note = 'INCLUDES $40 INSURANCE SURCHARGE' WHERE medallion_no = '1A32';"
        )
        # Ensure 1001 (1A32), 1002 (2B14), 1003 (3C47) are Primary (status_id=0) in pos_drivers + lease cards
        cur.execute(
            "UPDATE pos_mirror.pos_drivers SET status_id = 0, pos_note = '' WHERE driver_id = 1001;"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_drivers SET status_id = 0, pos_note = 'INCLUDES $50 INSURANCE SURCHARGE' WHERE driver_id = 1002;"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_drivers SET status_id = 0, pos_note = 'INCLUDES $35 MANAGER INSURANCE SURCHARGE' WHERE driver_id = 1003;"
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, status_id
            ) VALUES
                ('1A32', '5410001', 'Marcus Alvarez', 0),
                ('2B14', '5410002', 'Priya Patel', 0),
                ('3C47', '5410003', 'David Mensah', 0)
            ON CONFLICT (medallion_no, hack_license) DO UPDATE SET status_id = EXCLUDED.status_id;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, status_id, medallion_no, lease_type_txt, pos_note
            ) VALUES (
                99101, 'Secondary', 'Driver', '5499101', 1, '1A32', 'DOV', 'INCLUDES $50 INSURANCE SURCHARGE'
            ) ON CONFLICT (driver_id) DO UPDATE SET pos_note = EXCLUDED.pos_note;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (
                medallion_no, hack_license, driver_name, status_id
            ) VALUES ('1A32', '5499101', 'Secondary Driver', 1)
            ON CONFLICT (medallion_no, hack_license) DO UPDATE SET status_id = EXCLUDED.status_id;
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type, per_type, pause, deleted, note
            ) VALUES (
                99201, 1001, 1, 'MEDALLION LEASE', 'WEEKLY', FALSE, FALSE, 'INCLUDES $60 INSURANCE SURCHARGE'
            ) ON CONFLICT (driver_preset_id) DO UPDATE SET note = EXCLUDED.note;
            """
        )
    seeded_pos_mirror.commit()

    LiabilityPolicy.objects.create(
        policy_number="CA1A320001-01",
        medallion_no="1A32",
        lease_type="DOV",
        annual_premium=Decimal("13000.00"),
    )
    LiabilityPolicy.objects.create(
        policy_number="CA2B140001-01",
        medallion_no="2B14",
        lease_type="DOV",
        annual_premium=Decimal("9671.00"),
    )
    LiabilityPolicy.objects.create(
        policy_number="CA3C470001-01",
        medallion_no="3C47",
        lease_type="DOV",
        annual_premium=Decimal("9671.00"),
    )

    try:
        invalidate_insurance_cache()
        board_all = build_surcharge_medallion_board(filter_mode="all", as_of=today)
        by_med = {r["medallion_no"]: r for r in board_all["rows"]}

        # 1A32 ignored Preset ($60), Secondary driver ($50), & medallion note ($40) -> $0 from Primary pos_note -> under_charged
        assert by_med["1A32"]["bekmans_weekly"] == Decimal("0.00")
        assert by_med["1A32"]["under_charged"] is True

        # 2B14 picked up Primary pos_note ($50) -> should_not_be_surcharged
        assert by_med["2B14"]["bekmans_weekly"] == Decimal("50.00")
        assert by_med["2B14"]["should_not_be_surcharged"] is True

        # 3C47 picked up Primary pos_note ($35 MANAGER) -> non-carrier surcharge -> NOT should_not
        assert by_med["3C47"]["bekmans_weekly"] == Decimal("35.00")
        assert by_med["3C47"]["should_not_be_surcharged"] is False

        # Filter modes return exact subsets
        assert [r["medallion_no"] for r in build_surcharge_medallion_board(filter_mode="under_charged", as_of=today)["rows"]] == ["1A32"]
        assert [r["medallion_no"] for r in build_surcharge_medallion_board(filter_mode="should_not", as_of=today)["rows"]] == ["2B14"]

        # Finance Liability uses Primary Bekman's pos_note AND computes Fleet Surcharge Recovery
        # Drivers collected: $50 (2B14) + $35 (3C47) = $85/wk = $4,420/yr
        # Carrier surcharging us: $13,000 - $9,671 = $3,329/yr
        # Net fleet recovery: $4,420 - $3,329 = +$1,091/yr (132.8% recovered)
        fin_liab = compute_liability_summary()
        fin_by_med = {r["medallion_no"]: r for r in fin_liab["rows"]}
        assert fin_by_med["1A32"]["billed_weekly"] == Decimal("0.00")
        assert fin_by_med["1A32"]["is_under_billed"] is True
        assert fin_by_med["2B14"]["billed_weekly"] == Decimal("50.00")
        assert fin_liab["total_driver_surcharge_weekly"] == Decimal("85.00")
        assert fin_liab["total_driver_surcharge_annual"] == Decimal("4420.00")
        assert fin_liab["driver_surcharged_count"] == 2
        assert fin_liab["total_carrier_surcharge_annual"] == Decimal("3329.00")
        assert fin_liab["net_surcharge_recovery_annual"] == Decimal("1091.00")
        assert fin_liab["surcharge_recovery_pct"] == 132.8

        # Finance Summary & Liability tabs render Fleet Surcharge Recovery cleanly
        fin_user = _make_user(
            "ins_fin_recovery",
            "Admin",
            has_finance_access=True,
            module_levels={"insurance_finance": ACCESS_READ_ONLY},
        )
        client.force_login(fin_user)
        fin_sum_html = client.get(reverse("insurance:finance_dashboard") + "?tab=summary").content.decode("utf-8")
        assert "Fleet Surcharge Recovery" in fin_sum_html
        assert "4,420.00" in fin_sum_html
        assert "3,329.00" in fin_sum_html
        assert "+$1,091.00" in fin_sum_html

        # UI check: Watch List renamed, compact Flagged-Analysis table headers, slide-over drawer trigger
        staff_ro = _make_user("ins_ro_notes", "Read-Only", module_levels={"insurance_ops": ACCESS_READ_ONLY})
        staff_edit = _make_user("ins_edit_notes", "Operations", module_levels={"insurance_ops": ACCESS_EDIT})
        ops_admin = _make_user("ins_admin_exempt", "Admin", module_levels={"insurance_ops": ACCESS_EDIT})

        client.force_login(staff_edit)
        dash_html = client.get(reverse("insurance:ops_dashboard")).content.decode("utf-8")
        assert "Watch List" in dash_html
        assert "Peter's Watch List" not in dash_html
        assert "+ Surcharge" not in dash_html
        assert "Annual Prem" in dash_html
        assert "Regular Base" in dash_html
        assert "Lease / Longevity" in dash_html
        assert "Reasons, Notes &amp; Flags" in dash_html

        # Slide-over drawer renders Bekman's breakdown, reasons form, staff notes, and hides Admin Exempt for non-Admin
        drawer_html = client.get(reverse("insurance:surcharge_drawer", args=["2B14"])).content.decode("utf-8")
        assert "INCLUDES $50 INSURANCE SURCHARGE" in drawer_html
        assert "Add Surcharge Reason" in drawer_html
        assert "Mark Exempt" not in drawer_html

        # Legacy tab=peters_list still routes cleanly to Watch List
        assert client.get(reverse("insurance:ops_dashboard") + "?tab=peters_list").status_code == 200
        assert client.get(reverse("insurance:ops_dashboard") + "?tab=watch_list").status_code == 200

        # Staff (EDIT) can save notes (both inline and via drawer with OOB row update), CANNOT toggle Admin Exemption (403)
        notes_url = reverse("insurance:medallion_staff_notes_save", args=["1A32"])
        exempt_url = reverse("insurance:medallion_admin_exemption_toggle", args=["1A32"])
        r_note = client.post(
            notes_url,
            {"staff_notes": "Spoke with primary driver", "from_drawer": "1"},
            HTTP_HX_REQUEST="true",
        )
        assert r_note.status_code == 200
        r_note_html = r_note.content.decode("utf-8")
        assert "Spoke with primary driver" in r_note_html
        assert 'id="surcharge-row-1A32"' in r_note_html
        assert 'hx-swap-oob="outerHTML"' in r_note_html
        assert MedallionInsuranceLink.objects.get(medallion_no="1A32").staff_notes == "Spoke with primary driver"
        assert client.post(exempt_url, {"action": "grant", "surcharge_exempt_note": "Nope"}).status_code == 403

        # Read-Only blocked from saving notes (403)
        client.force_login(staff_ro)
        assert client.post(notes_url, {"staff_notes": "Blocked"}).status_code == 403

        # Admin marks 1A32 as Admin Exempt -> clears under_charged on Ops AND Finance Liability
        client.force_login(ops_admin)
        r_ex = client.post(
            exempt_url,
            {"action": "grant", "surcharge_exempt_note": "Owner-approved waiver", "from_drawer": "1"},
            HTTP_HX_REQUEST="true",
        )
        assert r_ex.status_code == 200
        assert "Admin Exempt" in r_ex.content.decode("utf-8")
        assert "Owner-approved waiver" in r_ex.content.decode("utf-8")

        board_after = build_surcharge_medallion_board(filter_mode="all", as_of=today)
        by_med_after = {r["medallion_no"]: r for r in board_after["rows"]}
        assert by_med_after["1A32"]["surcharge_exempt"] is True
        assert by_med_after["1A32"]["under_charged"] is False
        assert board_after["kpis"]["admin_exempt_count"] == 1
        assert [r["medallion_no"] for r in build_surcharge_medallion_board(filter_mode="admin_exempt", as_of=today)["rows"]] == ["1A32"]

        fin_after = compute_liability_summary()
        fin_after_by_med = {r["medallion_no"]: r for r in fin_after["rows"]}
        assert fin_after_by_med["1A32"]["surcharge_exempt"] is True
        assert fin_after_by_med["1A32"]["is_under_billed"] is False
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id = 99201;")
            cur.execute(
                "DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license IN ('5499101', '5410001', '5410002', '5410003');"
            )
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = 99101;")
            cur.execute("UPDATE pos_mirror.pos_medallions SET pos_note = '' WHERE medallion_no = '1A32';")
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET status_id = 1, pos_note = '' WHERE driver_id IN (1001, 1002, 1003);"
            )
        seeded_pos_mirror.commit()


# ============================================================================
# 4. 1-Click Hereford Statement Uploader & Multi-Sheet Workbook Preloaders
# ============================================================================

@pytest.mark.django_db
def test_hereford_csv_statement_uploader_and_workbook_preloaders_are_idempotent(client, tmp_path):
    superuser = _make_user("ins_imp_super", "Admin", is_superuser=True)

    # 1. Hereford Liability CSV (Dry-Run -> Commit -> Deactivate Missing)
    liab_csv = (
        "Policy Number,Insured,TOTAL ANNUAL PREMIUM,Medallion,Lease Type\n"
        "CA90000001-2026,Alpha Cab,10500.00,1A32,DOV\n"
        "CA90000002-2026,Beta Cab,11500.00,2B14,WKLY\n"
    ).encode("utf-8")
    dry_l = import_hereford_statement(liab_csv, "hereford_liab.csv", dry_run=True)
    assert dry_l["statement_type"] == "liability"
    assert dry_l["parsed_count"] == 2
    assert LiabilityPolicy.objects.count() == 0

    res_l = import_hereford_statement(liab_csv, "hereford_liab.csv", dry_run=False, actor=superuser)
    assert res_l["after_total_annual"] == Decimal("22000.00")
    assert LiabilityPolicy.objects.filter(is_active=True).count() == 2

    # 2. Hereford WC Policy CSV
    wc_csv = (
        "POLICY,INSURED_NAME,PAY_PLAN,POL_ANNUAL\n"
        "203WC11111,QML WC 1,10PAY,50000.00\n"
        "203WC22222,QML WC 2,FULL,25000.00\n"
    ).encode("utf-8")
    res_wc = import_hereford_statement(wc_csv, "hereford_wc.csv", dry_run=False, actor=superuser)
    assert res_wc["statement_type"] == "wc_policy"
    assert res_wc["after_total_annual"] == Decimal("75000.00")
    assert WorkersCompPolicy.objects.count() == 2

    # 3. Hereford WC Due CSV preserves resolved history on re-upload
    resolved_old = WorkersCompDueItem.objects.create(
        policy_number="203WC99999",
        insured_name="Historical Paid Policy",
        asof_due_amt=Decimal("500.00"),
        is_resolved=True,
    )
    due_csv = (
        "POLICY,INSURED_NAME,EFF_Date,PAY_PLAN,POL_ANNUAL,PAID_AMT,ASOF_DUE_AMT,PolTotalDue,CAN_DATE,CAN_PEND\n"
        "203WC11111,QML WC 1,2026-01-01,10PAY,50000.00,-10000.00,5000.00,40000.00,2026-12-30,PENDING\n"
    ).encode("utf-8")
    res_due = import_hereford_statement(due_csv, "hereford_due.csv", dry_run=False, actor=superuser)
    assert res_due["statement_type"] == "wc_due"
    assert res_due["after_count"] == 1
    assert res_due["pending_cancellations"] == 1
    assert WorkersCompDueItem.objects.filter(pk=resolved_old.pk, is_resolved=True).exists()

    # 4. Multi-sheet Insurance.xlsx & Workers Comp Policies.xlsx preloaders + CLI commands
    ins_xlsx = _build_minimal_xlsx(
        [
            (
                "Insurance Policies",
                [
                    ["Policy Number", "Insured", "TOTAL ANNUAL PREMIUM"],
                    ["CA88888881-2026", "Gamma Cab", 12000.00],
                ],
            ),
            (
                "Fleet Medallion Insurance Polic",
                [
                    ["Medallion", "Ins Policy", "Lease Type"],
                    ["3C47", "CA88888881-2026", "DOV"],
                ],
            ),
            (
                "All Current Drivers",
                [
                    ["Medallion", "Driver Name", "Hack", "Note"],
                    ["3C47", "David Mensah", "5410003", "INCLUDES $50 PROBATION SURCHARGE"],
                ],
            ),
            (
                "SURCHARGES_QML",
                [
                    ["Medallion", "Driver", "Hack", "Weekly Amount", "Reason"],
                    ["3C47", "David Mensah", "5410003", 50.00, "probation 12/12/26"],
                ],
            ),
            (
                "Sheet37",
                [
                    ["Total Annual", 12000.00],
                    ["Net Monthly Per Car", 910.00],
                ],
            ),
        ]
    )
    ins_path = tmp_path / "Insurance.xlsx"
    ins_path.write_bytes(ins_xlsx)

    dry_ins = preload_insurance_workbook(ins_path, dry_run=True)
    assert dry_ins["counts"]["liability_policies"] == 1
    assert dry_ins["counts"]["surcharges"] == 1
    assert dry_ins["workbook_benchmark"]["monthly_net_per_car"] == Decimal("910.0000")

    preload_insurance_workbook(ins_path, dry_run=False, actor=superuser)
    preload_insurance_workbook(ins_path, dry_run=False, actor=superuser)  # Idempotent!
    assert MedallionSurcharge.objects.filter(medallion_no="3C47").count() == 1
    sc_3c47 = MedallionSurcharge.objects.get(medallion_no="3C47")
    assert sc_3c47.expiration_date == date(2026, 12, 12)
    assert "PROBATION" in sc_3c47.reason_codes

    wc_xlsx = _build_minimal_xlsx(
        [
            (
                "WC WORKSHEET",
                [
                    ["POLICY", "INSURED_NAME", "PAY_PLAN", "POL_ANNUAL", None, None, None, 60000.00],
                    ["203WC33333", "Delta WC", "10PAY", 60000.00],
                ],
            ),
            (
                "FLEET INFO",
                [
                    ["Medallion", "WC Policy"],
                    ["3C47", "203WC33333"],
                ],
            ),
        ]
    )
    wc_path = tmp_path / "Workers_Comp_Policies.xlsx"
    wc_path.write_bytes(wc_xlsx)

    preload_wc_workbook(wc_path, dry_run=False, actor=superuser)
    assert WorkersCompPolicy.objects.filter(policy_number="203WC33333").exists()
    assert MedallionInsuranceLink.objects.get(medallion_no="3C47").wc_policy_no == "203WC33333"

    # CLI dry-run commands run cleanly
    call_command("import_insurance_workbook", str(ins_path), "--dry-run")
    call_command("import_wc_workbook", str(wc_path), "--dry-run")

    # Web 2-step upload preview -> commit via Django test client
    client.force_login(superuser)
    upload_url = reverse("insurance:upload_statements")
    upload_file = SimpleUploadedFile("liab_web.csv", liab_csv, content_type="text/csv")
    prev_resp = client.post(upload_url, {"action": "statement_preview", "statement_type": "auto", "statement_file": upload_file})
    assert prev_resp.status_code == 200
    token = client.session["ins_stmt_staged_token"]
    commit_resp = client.post(
        upload_url,
        {"action": "statement_commit", "staged_token": token, "staged_ext": ".csv", "statement_type": "liability"},
    )
    assert commit_resp.status_code == 302
    assert AuditLog.objects.filter(module="insurance_finance", action="INSURANCE_LIABILITY_STATEMENT_IMPORTED").exists()


# ============================================================================
# 5. Phase 2 Ops RBAC Isolation & Read-Only Enforcement
# ============================================================================

@pytest.mark.django_db
def test_phase2_ops_rbac_isolation_and_readonly_enforcement(client, seeded_pos_mirror):
    ops_edit = _make_user(
        "ins_p2_ops_edit",
        "Operations",
        module_levels={"insurance_ops": ACCESS_EDIT},
    )
    ops_ro = _make_user(
        "ins_p2_ops_ro",
        "Operations",
        module_levels={"insurance_ops": ACCESS_READ_ONLY},
    )
    unauth = _make_user(
        "ins_p2_unauth",
        "Operations",
        module_levels={"contracts": ACCESS_EDIT},
    )

    ops_url = reverse("insurance:ops_dashboard")
    fin_url = reverse("insurance:finance_dashboard")

    # 1. insurance_ops=EDIT: full access to all 4 new tabs + mutations + CSV uploads, 403 on Finance
    client.force_login(ops_edit)
    for tab in ("ddc", "not_approved", "accidents", "peters_list"):
        assert client.get(ops_url, {"tab": tab}).status_code == 200
    assert client.get(ops_url, {"tab": "accidents", "sub": "worst_drivers"}).status_code == 200
    assert client.get(ops_url, {"tab": "accidents", "sub": "log"}).status_code == 200
    assert client.get(fin_url).status_code == 403

    # Create DDC item + log outreach + mark received
    resp_ddc = client.post(
        reverse("insurance:ddc_create"),
        {
            "medallion_no": "1A32",
            "driver_hack": "5410001",
            "driver_name": "Marcus Alvarez",
            "status": "RECEIPT_ONLY",
            "notes": "Initial receipt",
        },
    )
    assert resp_ddc.status_code == 302
    ddc_item = DdcComplianceItem.objects.get(driver_hack="5410001")
    assert client.post(
        reverse("insurance:ddc_log_outreach", args=[ddc_item.pk]),
        {"outreach_status": "MESSAGE_SENT", "note": "Texted driver"},
    ).status_code == 302
    ddc_item.refresh_from_db()
    assert ddc_item.status == DdcComplianceItem.Status.MESSAGE_SENT
    assert ddc_item.last_contacted_date == eastern_today()

    assert client.post(reverse("insurance:ddc_mark_received", args=[ddc_item.pk]), {}).status_code == 302
    ddc_item.refresh_from_db()
    assert ddc_item.status == DdcComplianceItem.Status.COMPLETED
    assert ddc_item.completed_by == ops_edit

    # Create Not Approved driver
    resp_na = client.post(
        reverse("insurance:not_approved_create"),
        {
            "driver_hack": "6139468",
            "driver_name": "Test Declined",
            "medallion_no": "1E60",
            "reason": "excessive points",
            "disposition": "ACTIVE_BLOCK",
        },
    )
    assert resp_na.status_code == 302
    na_item = NotApprovedDriver.objects.get(driver_hack="6139468")

    # Log manual Accident + upload Accidents CSV
    resp_acc = client.post(
        reverse("insurance:accident_create"),
        {
            "accident_date_input": "2026-12-01",
            "accident_time_input": "14:30",
            "medallion_no": "1A32",
            "driver_hack": "5410001",
            "driver_name": "Marcus Alvarez",
            "accident_status": "CLAIM",
            "incident_type": "Rear End",
            "driver_role": "PRIMARY",
            "lease_type": "DOV",
        },
    )
    assert resp_acc.status_code == 302
    assert AccidentRecord.objects.filter(driver_hack="5410001", incident_type="Rear End").exists()

    acc_csv = (
        "Date Time,Medallion,Driver,Driver Name,Status,Type,Role,Lease Type\n"
        "2026-12-02 09:15,2B14,5410002,Rosa Delgado,No Claim,Sideswipe,Secondary,WKLY\n"
    ).encode("utf-8")
    assert client.get(reverse("insurance:accidents_upload")).status_code == 200
    prev_acc = client.post(
        reverse("insurance:accidents_upload"),
        {"step": "preview", "accidents_file": SimpleUploadedFile("acc.csv", acc_csv, content_type="text/csv")},
    )
    assert prev_acc.status_code == 200
    acc_token = client.session["ins_acc_staged_token"]
    commit_acc = client.post(
        reverse("insurance:accidents_upload"),
        {"step": "commit", "staged_token": acc_token, "staged_ext": ".csv"},
    )
    assert commit_acc.status_code == 302
    assert AccidentRecord.objects.filter(driver_hack="5410002", incident_type="Sideswipe").exists()

    # Create Watch List entry
    resp_wl = client.post(
        reverse("insurance:watch_list_create"),
        {
            "driver_hack": "5410001",
            "driver_name": "Marcus Alvarez",
            "driver_role": "PRIMARY",
            "baseline_accidents": "0",
            "status": "WATCHING",
        },
    )
    assert resp_wl.status_code == 302
    wl_item = DriverWatchListEntry.objects.get(driver_hack="5410001")

    # 2. insurance_ops=READ_ONLY: 200 on all 4 tabs + CSV exports, 403 on every mutation & upload
    client.force_login(ops_ro)
    for tab in ("ddc", "not_approved", "accidents", "peters_list"):
        assert client.get(ops_url, {"tab": tab}).status_code == 200
    assert client.get(reverse("insurance:export_ddc")).status_code == 200
    assert client.get(reverse("insurance:export_not_approved")).status_code == 200
    assert client.get(reverse("insurance:export_accidents")).status_code == 200
    assert client.get(reverse("insurance:export_watch_list")).status_code == 200

    assert client.post(reverse("insurance:ddc_create"), {}).status_code == 403
    assert client.post(reverse("insurance:ddc_log_outreach", args=[ddc_item.pk]), {}).status_code == 403
    assert client.post(reverse("insurance:ddc_mark_received", args=[ddc_item.pk]), {}).status_code == 403
    assert client.post(reverse("insurance:not_approved_create"), {}).status_code == 403
    assert client.post(reverse("insurance:not_approved_set_disposition", args=[na_item.pk]), {}).status_code == 403
    assert client.post(reverse("insurance:accident_create"), {}).status_code == 403
    assert client.get(reverse("insurance:accidents_upload")).status_code == 403
    assert client.post(reverse("insurance:accidents_upload"), {}).status_code == 403
    assert client.post(reverse("insurance:watch_list_create"), {}).status_code == 403
    assert client.post(reverse("insurance:watch_list_reset_baseline", args=[wl_item.pk]), {}).status_code == 403

    # 3. Unauthorized user -> 403 across every Ops tab & export
    client.force_login(unauth)
    for tab in ("surcharges", "ddc", "not_approved", "accidents", "peters_list"):
        assert client.get(ops_url, {"tab": tab}).status_code == 403
    assert client.get(reverse("insurance:export_ddc")).status_code == 403
    assert client.get(reverse("insurance:export_accidents")).status_code == 403


# ============================================================================
# 6. Not Approved Driver Cross-Module Warnings, Reinstatement & /ops/ Scorecard
# ============================================================================

@pytest.mark.django_db
def test_not_approved_cross_module_warnings_reinstatement_and_ops_scorecard(client, seeded_pos_mirror):
    # 5410001 (Marcus Alvarez) is active in seeded_pos_mirror on 1A32
    na = NotApprovedDriver.objects.create(
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        medallion_no="1A32",
        reason="excessive points",
        disposition=NotApprovedDriver.Disposition.ACTIVE_BLOCK,
    )
    DdcComplianceItem.objects.create(
        medallion_no="1A32",
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        status=DdcComplianceItem.Status.RECEIPT_ONLY,
    )

    # 1. Board detects driver is still active in fleet + cross-linked on Surcharges
    board = build_not_approved_board(filter_mode="still_active")
    assert board["kpis"]["still_active_count"] == 1
    assert board["rows"][0]["driver_hack"] == "5410001"
    assert board["rows"][0]["is_still_active_in_fleet"] is True
    assert "1A32" in board["rows"][0]["live_medallions"]

    sc_board = build_surcharge_medallion_board(filter_mode="all")
    by_med = {r["medallion_no"]: r for r in sc_board["rows"]}
    assert by_med["1A32"]["has_not_approved_driver"] is True
    assert by_med["1A32"]["has_open_ddc"] is True

    # 2. Helper returns alert while ACTIVE_BLOCK
    alert = get_not_approved_driver_alert("5410001")
    assert alert is not None
    assert alert["reason"] == "excessive points"

    # 3. /ops/ scorecard visibility: ONLY users with insurance_ops see the cards
    ins_ops_user = _make_user("sc_ins_ops", "Operations", module_levels={"insurance_ops": ACCESS_READ_ONLY})
    dr_only_user = _make_user(
        "sc_dr_only",
        "Operations",
        module_levels={"driver_requests": ACCESS_EDIT, "check_ins": ACCESS_EDIT},
    )

    client.force_login(ins_ops_user)
    ops_home_ins = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "Declined Drivers Active in Fleet" in ops_home_ins
    assert "Insurance Ops Alerts" in ops_home_ins

    client.force_login(dr_only_user)
    ops_home_dr = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "Declined Drivers Active in Fleet" not in ops_home_dr
    assert "Insurance Ops Alerts" not in ops_home_dr

    # 4. Cross-module warnings STILL fire for driver_requests & check_ins staff without Insurance access
    dr_lookup = client.get(reverse("driver_requests:lookup_driver"), {"hack_license": "5410001"})
    assert dr_lookup.status_code == 200
    dr_lookup_html = dr_lookup.content.decode("utf-8")
    assert "CARRIER NOT APPROVED:" in dr_lookup_html
    assert "excessive points" in dr_lookup_html

    # DriverChangeRequest ADD row displays warning banner
    dr_req = DriverChangeRequest.objects.create(
        request_type=DriverChangeRequest.RequestType.ADD,
        medallion_no="1A32",
        submitted_by=dr_only_user,
    )
    DriverChangeItem.objects.create(
        request=dr_req,
        action=DriverChangeItem.Action.ADD,
        hack_license="5410001",
        driver_name_snapshot="Marcus Alvarez",
    )
    dr_dash = client.get(reverse("driver_requests:dashboard")).content.decode("utf-8")
    assert "CARRIER NOT APPROVED:" in dr_dash

    # Check-ins lookup & live table display "Insurance: Not Approved" badge
    ci_lookup = client.get(reverse("check_ins:lookup_hack"), {"hack_license": "5410001"})
    assert ci_lookup.status_code == 200
    assert "Insurance: Not Approved" in ci_lookup.content.decode("utf-8")

    CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        medallion_no="1A32",
        hack_license="5410001",
        visitor_name="Marcus Alvarez",
        reason_for_visit="Insurance question",
        checked_in_by=dr_only_user,
    )
    ci_dash = client.get(reverse("check_ins:dashboard")).content.decode("utf-8")
    assert "Insurance: Not Approved" in ci_dash

    # 5. Reinstating the driver clears cross-module warnings immediately
    na.disposition = NotApprovedDriver.Disposition.REINSTATED
    na.save()
    assert get_not_approved_driver_alert("5410001") is None
    assert "CARRIER NOT APPROVED:" not in client.get(
        reverse("driver_requests:lookup_driver"), {"hack_license": "5410001"}
    ).content.decode("utf-8")
    assert "Insurance: Not Approved" not in client.get(
        reverse("check_ins:lookup_hack"), {"hack_license": "5410001"}
    ).content.decode("utf-8")


# ============================================================================
# 7. Accidents Analytics Breakdowns & Peter's Watch List Math
# ============================================================================

@pytest.mark.django_db
def test_accidents_analytics_breakdowns_and_peters_watch_list_math(client, seeded_pos_mirror):
    ops_edit = _make_user("ins_wl_edit", "Operations", module_levels={"insurance_ops": ACCESS_EDIT})
    now_et = datetime(2026, 12, 10, 10, 0, tzinfo=EASTERN_TZ)

    # Seed 5 accidents across 2 drivers, 2 months, different statuses/roles/lease types/causes
    rows = [
        ("K1", datetime(2026, 11, 5, 9, 0, tzinfo=EASTERN_TZ), "1A32", "5410001", "Marcus Alvarez", "CLAIM", "Rear End", "PRIMARY", "DOV"),
        ("K2", datetime(2026, 11, 18, 14, 0, tzinfo=EASTERN_TZ), "1A32", "5410001", "Marcus Alvarez", "SETTLED", "Rear End", "PRIMARY", "DOV"),
        ("K3", datetime(2026, 12, 2, 11, 30, tzinfo=EASTERN_TZ), "1A32", "5410001", "Marcus Alvarez", "NO_CLAIM", "Sideswipe", "PRIMARY", "DOV"),
        ("K4", datetime(2026, 12, 5, 16, 15, tzinfo=EASTERN_TZ), "1A32", "5410001", "Marcus Alvarez", "CLAIM", "Rear End", "PRIMARY", "DOV"),
        ("K5", now_et, "2B14", "5410002", "Rosa Delgado", "DRAFT", "Parked Car", "SECONDARY", "WKLY"),
    ]
    for ext, dt_et, med, hk, name, st, cause, role, lt in rows:
        AccidentRecord.objects.create(
            external_key=ext,
            accident_datetime=dt_et.astimezone(dt_timezone.utc),
            accident_date=dt_et.date(),
            medallion_no=med,
            driver_hack=hk,
            driver_name=name,
            accident_status=st,
            incident_type=cause,
            driver_role=role,
            lease_type=lt,
        )

    # Watch list entry with baseline=1 -> total=4 -> new_accidents=3 (HIGH ALERT!)
    wl = DriverWatchListEntry.objects.create(
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        driver_role="PRIMARY",
        baseline_accidents=1,
        status=DriverWatchListEntry.Status.WATCHING,
    )

    analytics = build_accidents_analytics()
    assert analytics["kpis"]["total_accidents"] == 5
    assert analytics["kpis"]["open_claims"] == 2
    assert analytics["kpis"]["settled_count"] == 1
    assert analytics["kpis"]["no_claim_count"] == 1
    assert analytics["kpis"]["claim_rate_pct"] == Decimal("60.00")  # (2 + 1) / 5 * 100
    assert analytics["kpis"]["unique_drivers"] == 2
    assert analytics["kpis"]["watch_list_new_count"] == 1

    # Monthly trend groups into 2026-11 and 2026-12
    months = {m["month"]: m for m in analytics["monthly_trend"]}
    assert months["2026-11"]["total"] == 2
    assert months["2026-11"]["claim"] == 1
    assert months["2026-11"]["settled"] == 1
    assert months["2026-12"]["total"] == 3

    # Lease type, role, and cause breakdowns
    lt_map = {r["lease_type"]: r for r in analytics["by_lease_type"]}
    assert lt_map["DOV"]["count"] == 4
    assert lt_map["DOV"]["pct"] == Decimal("80.00")
    assert lt_map["WKLY"]["count"] == 1

    role_map = {r["role"]: r for r in analytics["by_driver_role"]}
    assert role_map["Primary"]["count"] == 4
    assert role_map["Secondary"]["count"] == 1

    assert analytics["by_incident_type"][0]["incident_type"] == "Rear End"
    assert analytics["by_incident_type"][0]["count"] == 3

    assert analytics["worst_drivers"][0]["driver_hack"] == "5410001"
    assert analytics["worst_drivers"][0]["total_accidents"] == 4
    assert analytics["worst_drivers"][0]["on_peters_list"] is True

    # Peter's Watch List dynamic new_accidents & baseline reset action
    wl_board = build_peters_watch_list(filter_mode="high_alert")
    assert wl_board["kpis"]["new_accidents_count"] == 1
    assert wl_board["kpis"]["high_alert_count"] == 1
    assert wl_board["rows"][0]["total_accidents"] == 4
    assert wl_board["rows"][0]["baseline_accidents"] == 1
    assert wl_board["rows"][0]["new_accidents"] == 3

    # Reset baseline via view -> baseline becomes 4, new_accidents becomes 0
    client.force_login(ops_edit)
    reset_resp = client.post(reverse("insurance:watch_list_reset_baseline", args=[wl.pk]), {})
    assert reset_resp.status_code == 302
    wl.refresh_from_db()
    assert wl.baseline_accidents == 4
    assert wl.baseline_date == eastern_today()
    wl_after = build_peters_watch_list(filter_mode="new_accidents")
    assert wl_after["kpis"]["new_accidents_count"] == 0
    assert AuditLog.objects.filter(module="insurance_ops", action="INSURANCE_WATCH_LIST_BASELINE_RESET").exists()


# ============================================================================
# 8. Streaming Insurance.xlsx Phase 2 Importer (DDC, Not Approved, Accidents, PetersList)
# ============================================================================

@pytest.mark.django_db
def test_insurance_xlsx_phase2_importer_ddc_not_approved_accidents_and_peters_list(tmp_path):
    superuser = _make_user("ins_p2_imp_super", "Admin", is_superuser=True)

    # Excel serial 46000.5 -> 2025-12-09 12:00:00 ET
    xlsx_bytes = _build_minimal_xlsx(
        [
            (
                "DDC LIST",
                [
                    ["Medallion", "Driver", "Status", "Notes", "Outreach"],
                    ["1A32", "JERRY ABDELAZIZI 6021986", "RECEIPT ONLY", "Sent receipt copy", "11/5/26, 11/26/26"],
                    ["2B14", "AHMED HASSAN 5578190", "SENT A MESSAGE", "SMS sent", "12/1/26"],
                    ["3C47", "OLD DRIVER 5100111", "DOESNT DRIVE", "Retired", None],
                ],
            ),
            (
                "Not Approved Drivers",
                [
                    ["Medallion", "Driver Name", "Hack", "Date", "Reason", "Status"],
                    ["1.0E60", "Declined One", "6139468", 46000, "loss history", "Not Approved"],
                    ["2B14", "Declined Two", "5578190", "2026-10-15", "suspended license", "Removed"],
                ],
            ),
            (
                "Accidents Raw",
                [
                    ["Date Time", "Medallion", "Driver", "Driver Name", "Status", "Type", "Role", "Lease Type"],
                    [46000.5, "1.0E60", "6021986", "Jerry Abdelazizi", "Claim", "Rear End", "Primary", "DOV"],
                    ["2026-11-15 15:45", "2B14", "5578190", "Ahmed Hassan", "No Claim", "Sideswipe", "Secondary", "WKLY"],
                ],
            ),
            (
                "PetersList",
                [
                    ["Hack", "Driver Name", "Role", "Baseline", "Note 1", "Note 2", "Note 3", "Status"],
                    ["6021986", "Jerry Abdelazizi", "Primary", 1, "Watch closely", "Called 12/1", "", "Watching"],
                    ["5578190", "Ahmed Hassan", "Secondary", 0, "Second driver", "", "", "Surcharged"],
                ],
            ),
        ]
    )
    wb_path = tmp_path / "Insurance_Phase2.xlsx"
    wb_path.write_bytes(xlsx_bytes)

    # Dry-run writes 0 rows
    dry = preload_insurance_workbook(wb_path, dry_run=True)
    assert dry["counts"]["ddc_items"] == 3
    assert dry["counts"]["not_approved_drivers"] == 2
    assert dry["counts"]["accidents"] == 2
    assert dry["counts"]["peters_watch_list"] == 2
    assert DdcComplianceItem.objects.count() == 0
    assert NotApprovedDriver.objects.count() == 0
    assert AccidentRecord.objects.count() == 0
    assert DriverWatchListEntry.objects.count() == 0

    # Commit #1 & Commit #2 (strict idempotency -> 0 duplicates)
    preload_insurance_workbook(wb_path, dry_run=False, actor=superuser)
    preload_insurance_workbook(wb_path, dry_run=False, actor=superuser)

    assert DdcComplianceItem.objects.count() == 3
    jerry_ddc = DdcComplianceItem.objects.get(driver_hack="6021986")
    assert jerry_ddc.driver_name == "JERRY ABDELAZIZI"
    assert jerry_ddc.status == DdcComplianceItem.Status.RECEIPT_ONLY
    assert jerry_ddc.first_requested_date == date(2026, 11, 5)
    assert jerry_ddc.last_contacted_date == date(2026, 11, 26)

    ahmed_ddc = DdcComplianceItem.objects.get(driver_hack="5578190")
    assert ahmed_ddc.status == DdcComplianceItem.Status.MESSAGE_SENT
    old_ddc = DdcComplianceItem.objects.get(driver_hack="5100111")
    assert old_ddc.status == DdcComplianceItem.Status.DOES_NOT_DRIVE

    # Not Approved: scientific notation "1.0E60" normalized to "1E60"
    assert NotApprovedDriver.objects.count() == 2
    d1 = NotApprovedDriver.objects.get(driver_hack="6139468")
    assert d1.medallion_no == "1E60"
    assert d1.reason == "loss history"
    assert d1.disposition == NotApprovedDriver.Disposition.ACTIVE_BLOCK
    d2 = NotApprovedDriver.objects.get(driver_hack="5578190")
    assert d2.disposition == NotApprovedDriver.Disposition.REMOVED

    # Accidents Raw: Excel float serial parsed into Eastern date/time, zero duplicates on re-import
    assert AccidentRecord.objects.count() == 2
    acc_serial = AccidentRecord.objects.get(driver_hack="6021986")
    assert acc_serial.medallion_no == "1E60"
    assert acc_serial.accident_date == date(2025, 12, 9)
    assert acc_serial.accident_datetime.astimezone(EASTERN_TZ).hour == 12
    assert acc_serial.accident_status == AccidentRecord.AccidentStatus.CLAIM

    # PetersList: Primary/Secondary role & baseline imported cleanly
    assert DriverWatchListEntry.objects.count() == 2
    wl_j = DriverWatchListEntry.objects.get(driver_hack="6021986")
    assert wl_j.driver_role == "PRIMARY"
    assert wl_j.baseline_accidents == 1
    assert wl_j.note_1 == "Watch closely"
    wl_a = DriverWatchListEntry.objects.get(driver_hack="5578190")
    assert wl_a.driver_role == "SECONDARY"
    assert wl_a.status == DriverWatchListEntry.Status.SURCHARGED

    # Incremental Accidents CSV upload deduplicates existing rows and inserts only new ones
    inc_csv = (
        "Date Time,Medallion,Driver,Driver Name,Status,Type,Role,Lease Type\n"
        "2026-11-15 15:45,2B14,5578190,Ahmed Hassan,No Claim,Sideswipe,Secondary,WKLY\n"
        "2026-12-08 08:00,1A32,6021986,Jerry Abdelazizi,Claim,Intersection,Primary,DOV\n"
    ).encode("utf-8")
    inc_res = import_accidents_file(inc_csv, "inc_acc.csv", dry_run=False, actor=superuser)
    assert inc_res["parsed_count"] == 2
    assert inc_res["new_count"] == 1
    assert inc_res["duplicate_count"] == 1
    assert AccidentRecord.objects.count() == 3


# ============================================================================
# 9. Bekman's pos_accidents -> AccidentRecord Auto-Sync (Zero Duplicates & RBAC)
# ============================================================================

@pytest.mark.django_db
def test_sync_accidents_from_bekmans_zero_duplicate_upgrade_watch_list_and_rbac(client, seeded_pos_mirror):
    ops_edit = _make_user("ins_bek_edit", "Operations", module_levels={"insurance_ops": ACCESS_EDIT})
    ops_ro = _make_user("ins_bek_ro", "Operations", module_levels={"insurance_ops": ACCESS_READ_ONLY})
    unauth = _make_user("ins_bek_unauth", "Operations", module_levels={"contracts": ACCESS_EDIT})

    # Seed MedallionInsuranceLink so lease_type auto-resolves on new Bekman's accidents
    MedallionInsuranceLink.objects.create(medallion_no="1A32", lease_type="DOV")

    # Preloaded WORKBOOK accident with existing secondary_note that MUST NOT be wiped
    wb_dt = datetime(2026, 11, 10, 10, 0, tzinfo=EASTERN_TZ)
    wb_rec = AccidentRecord.objects.create(
        external_key="XLSX-20261110T150000-1A32-5410001-NO_CLAIM",
        accident_datetime=wb_dt.astimezone(dt_timezone.utc),
        accident_date=date(2026, 11, 10),
        medallion_no="1A32",
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        accident_status=AccidentRecord.AccidentStatus.NO_CLAIM,
        incident_type="Sideswipe",
        secondary_note="Keep existing manual adjuster note",
        lease_type="DOV",
        driver_role="Primary",
        source=AccidentRecord.Source.WORKBOOK,
    )

    # Peter's Watch List entry with baseline=1 (matches the 1 preloaded workbook accident -> 0 new)
    DriverWatchListEntry.objects.create(
        driver_hack="5410001",
        driver_name="Marcus Alvarez",
        driver_role="PRIMARY",
        baseline_accidents=1,
        status=DriverWatchListEntry.Status.WATCHING,
    )
    assert build_peters_watch_list()["rows"][0]["new_accidents"] == 0

    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_accidents;")
            # Row 1: Matches preloaded WORKBOOK row on (2026-11-10, 1A32, 5410001), blank secondary_note
            # Row 2: Brand-new Bekman's accident for 5410001 on 2026-12-12
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_accidents (
                    accident_id, accident_datetime, accident_date,
                    medallion_no, driver_hack, driver_name,
                    status_set, accident_status, incident_type,
                    secondary_note, location, narrative,
                    police_report, injured_count, approved_by, synced_at
                ) VALUES
                (70001, '2026-11-10 10:15:00-05', '2026-11-10',
                 '1A32', '5410001', 'Marcus Alvarez',
                 2, 'CLAIM', 'Sideswipe',
                 '', '5th Ave & W 42nd St, New York', 'Merged into lane near Bryant Park.',
                 TRUE, 2, 'Peter', NOW()),
                (70002, '2026-12-12 16:00:00-05', '2026-12-12',
                 '1A32', '5410001', 'Marcus Alvarez',
                 2, 'CLAIM', 'Rear End',
                 'Open carrier file', 'Queens Blvd & 39th Pl, Queens', 'Hit from behind at signal.',
                 TRUE, 0, 'Peter', NOW());
                """
            )
        seeded_pos_mirror.commit()

        # First sync upgrades WORKBOOK row in-place (zero duplicates!) and inserts 70002
        res1 = sync_accidents_from_bekmans()
        assert res1["skipped"] is False
        assert res1["upgraded"] == 1
        assert res1["created"] == 1
        assert res1["updated"] == 0
        assert AccidentRecord.objects.count() == 2

        wb_rec.refresh_from_db()
        assert wb_rec.external_key == "BEK-70001"
        assert wb_rec.source == AccidentRecord.Source.BEKMANS
        assert wb_rec.accident_status == AccidentRecord.AccidentStatus.CLAIM
        assert wb_rec.secondary_note == "Keep existing manual adjuster note"  # Never wiped!
        assert wb_rec.location == "5th Ave & W 42nd St, New York"
        assert wb_rec.narrative == "Merged into lane near Bryant Park."
        assert wb_rec.police_report is True
        assert wb_rec.injured_count == 2

        new_rec = AccidentRecord.objects.get(external_key="BEK-70002")
        assert new_rec.source == AccidentRecord.Source.BEKMANS
        assert new_rec.lease_type == "DOV"
        assert new_rec.location == "Queens Blvd & 39th Pl, Queens"

        # Immediately reflected in Accidents Analytics & Peter's Watch List (new_accidents: 0 -> 1!)
        analytics = build_accidents_analytics()
        assert analytics["kpis"]["total_accidents"] == 2
        assert analytics["kpis"]["open_claims"] == 2
        wl_board = build_peters_watch_list()
        assert wl_board["rows"][0]["total_accidents"] == 2
        assert wl_board["rows"][0]["new_accidents"] == 1

        # Second sync is strictly idempotent
        res2 = sync_accidents_from_bekmans()
        assert res2["created"] == 0
        assert res2["upgraded"] == 0
        assert res2["updated"] == 0
        assert res2["unchanged"] == 2
        assert AccidentRecord.objects.count() == 2

        # Management command executes cleanly
        call_command("sync_bekmans_accidents")

        # RBAC on POST /ops/insurance/accidents/sync/
        sync_url = reverse("insurance:accidents_sync_bekmans")
        client.force_login(unauth)
        assert client.post(sync_url, {}).status_code == 403

        client.force_login(ops_ro)
        assert client.post(sync_url, {}).status_code == 403
        # READ_ONLY can still view log with Auto-synced pill, badges & narrative
        log_resp = client.get(reverse("insurance:ops_dashboard"), {"tab": "accidents", "sub": "log", "range": "all"})
        assert log_resp.status_code == 200
        log_html = log_resp.content.decode("utf-8")
        assert "Auto-synced from Bekman&#x27;s" in log_html or "Auto-synced from Bekman's" in log_html
        assert "5th Ave &amp; W 42nd St, New York" in log_html
        assert "Injured (2)" in log_html
        assert "View Incident Narrative" in log_html
        assert "Merged into lane near Bryant Park." in log_html

        client.force_login(ops_edit)
        sync_resp = client.post(sync_url, {"next_tab": "accidents", "next_sub": "log"})
        assert sync_resp.status_code == 302
        assert AuditLog.objects.filter(
            module="insurance_ops",
            action="INSURANCE_ACCIDENTS_SYNCED_FROM_BEKMANS",
            actor=ops_edit,
        ).exists()
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_accidents;")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_wc_mod_exemption_and_hard_violation_flag(client, seeded_pos_mirror):
    from apps.csuite.services import get_csuite_medallion_ops_scorecard_summary
    from apps.insurance.services import (
        compute_wc_summary,
        evaluate_wc_compliance,
        get_wc_exemption_violation_summary,
    )

    su = _make_user("wc_ex_su", "Admin", is_superuser=True, has_finance_access=True)
    fin_non_admin = _make_user(
        "wc_fin_only",
        "Operations",
        has_finance_access=True,
        module_levels={"insurance_finance": ACCESS_EDIT},
    )
    ops_admin = _make_user(
        "wc_ops_admin",
        "Admin",
        has_finance_access=False,
        module_levels={"insurance_ops": ACCESS_EDIT},
    )

    # Pure compliance evaluator edge cases
    assert evaluate_wc_compliance(
        has_wc_policy=True, lease_type="DOV", active_driver_count=2, wc_exempt_approved=False
    )["status"] == "COVERED"
    assert evaluate_wc_compliance(
        has_wc_policy=False, lease_type="MOD", active_driver_count=1, wc_exempt_approved=False
    )["status"] == "EXEMPT_ELIGIBLE"
    assert evaluate_wc_compliance(
        has_wc_policy=False, lease_type="MOD", active_driver_count=1, wc_exempt_approved=True
    )["status"] == "EXEMPT_APPROVED"
    viol_eval = evaluate_wc_compliance(
        has_wc_policy=False, lease_type="MOD", active_driver_count=2, wc_exempt_approved=True
    )
    assert viol_eval["status"] == "EXEMPTION_VIOLATION"
    assert viol_eval["is_violation"] is True
    assert "2 active drivers" in viol_eval["reason"]

    # Seed active WC policy for 2B14 only, leaving 1A32 uncovered, and configure 1A32 as MOD + 1 driver
    WorkersCompPolicy.objects.create(
        policy_number="WC9900",
        insured_name="Test WC Policy",
        annual_premium=Decimal("2400.00"),
    )
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_medallions SET wcomp_policy = 'WC9900' WHERE medallion_no = '2B14';"
            )
            cur.execute(
                "UPDATE pos_mirror.pos_medallions SET wcomp_policy = '' WHERE medallion_no = '1A32';"
            )
            cur.execute(
                "DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no = '1A32';"
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (card_dated, medallion_no, hack_license, driver_name, dr_lic, status_id, synced_at)
                VALUES (NOW(), '1A32', '5410001', 'Marcus Alvarez', 'DL1', 0, NOW())
                """
            )
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET lease_type_txt = 'MOD' WHERE medallion_no = '1A32' OR hack_license = '5410001';"
            )
        seeded_pos_mirror.commit()

        # Before approval -> EXEMPT_ELIGIBLE still counts as missing WC
        wc0 = compute_wc_summary()
        row0 = next(r for r in wc0["allocation_rows"] if r["medallion_no"] == "1A32")
        assert row0["wc_compliance_status"] == "EXEMPT_ELIGIBLE"
        assert row0["is_missing"] is True

        approve_url = reverse("insurance:wc_exemption_approve", kwargs={"medallion_no": "1A32"})
        revoke_url = reverse("insurance:wc_exemption_revoke", kwargs={"medallion_no": "1A32"})

        # Non-Admin Finance Edit and Non-Finance Admin both receive 403
        client.force_login(fin_non_admin)
        assert client.post(approve_url, {}).status_code == 403
        client.force_login(ops_admin)
        assert client.post(approve_url, {}).status_code == 403

        # Superuser + Finance Gate approves 1A32
        client.force_login(su)
        resp_app = client.post(approve_url, {"wc_exempt_notes": "Verified single MOD driver"})
        assert resp_app.status_code == 302
        lnk = MedallionInsuranceLink.objects.get(medallion_no="1A32")
        assert lnk.wc_exempt_approved is True
        assert lnk.wc_exempt_approved_by == su

        wc1 = compute_wc_summary()
        row1 = next(r for r in wc1["allocation_rows"] if r["medallion_no"] == "1A32")
        assert row1["wc_compliance_status"] == "EXEMPT_APPROVED"
        assert row1["is_missing"] is False
        assert "1A32" not in wc1["missing_wc_medallions"]

        matrix1 = build_medallion_reconciliation_matrix()
        m_row1 = next(r for r in matrix1["rows"] if r["medallion_no"] == "1A32")
        assert m_row1["wc_exempt_ok"] is True
        assert m_row1["missing_wc_policy"] is False

        # Adding a 2nd active driver triggers HARD RED EXEMPTION_VIOLATION everywhere!
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards
                    (card_dated, medallion_no, hack_license, driver_name, dr_lic, status_id, synced_at)
                VALUES (NOW(), '1A32', '5760683', 'Jane Second', 'DL2', 1, NOW())
                """
            )
        seeded_pos_mirror.commit()

        from apps.core.cache_utils import invalidate_csuite_cache, invalidate_insurance_cache, invalidate_ops_dashboard_cache
        invalidate_insurance_cache()
        invalidate_csuite_cache()
        invalidate_ops_dashboard_cache()

        wc2 = compute_wc_summary()
        assert wc2["exemption_violation_count"] == 1
        row2 = next(r for r in wc2["allocation_rows"] if r["medallion_no"] == "1A32")
        assert row2["wc_compliance_status"] == "EXEMPTION_VIOLATION"
        assert row2["is_exemption_violation"] is True
        assert row2["is_missing"] is True

        assert get_wc_exemption_violation_summary()["violation_count"] == 1
        matrix2 = build_medallion_reconciliation_matrix()
        m_row2 = next(r for r in matrix2["rows"] if r["medallion_no"] == "1A32")
        assert m_row2["wc_exemption_violation"] is True
        assert get_csuite_medallion_ops_scorecard_summary()["total_gaps"] >= 1

        # /ops/ surfaces red MOD WC Exemption Violations card
        ops_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
        assert "MOD WC Exemption Violations" in ops_html
        assert "1A32" in ops_html

        # Revoke clears exemption
        assert client.post(revoke_url, {}).status_code == 302
        lnk.refresh_from_db()
        assert lnk.wc_exempt_approved is False
        assert get_wc_exemption_violation_summary()["violation_count"] == 0
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no = '1A32';")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_surcharge_policy_display_search_and_editable_keywords(client, seeded_pos_mirror):
    from apps.insurance.services import build_surcharge_medallion_board

    ops_admin = _make_user(
        "ins_kw_ops_admin",
        "Admin",
        has_finance_access=False,
        module_levels={"insurance_ops": ACCESS_EDIT},
    )
    fin_admin = _make_user(
        "ins_kw_fin_admin",
        "Admin",
        is_superuser=True,
        has_finance_access=True,
    )

    # Create liability policy & link on 1A32
    LiabilityPolicy.objects.create(
        derived_policy="CAP-POL123",
        policy_number="CAP-POL123456",
        medallion_no="1A32",
        insured_name="Alpha Medallion Corp",
        lease_type="DOV",
        annual_premium=Decimal("10671.00"),
        is_active=True,
    )
    MedallionInsuranceLink.objects.update_or_create(
        medallion_no="1A32",
        defaults={
            "liability_policy_no": "CAP-POL123456",
            "bekmans_lease_note": "DRIVER CHARGED $45 SAFETY+FEE WEEKLY",
            "lease_type": "DOV",
        },
    )

    # Search by full liability policy number finds 1A32 cleanly & board exposes policy number
    board = build_surcharge_medallion_board(query="CAP-POL123")
    meds = [r["medallion_no"] for r in board["rows"]]
    assert "1A32" in meds
    row_1a32 = next(r for r in board["rows"] if r["medallion_no"] == "1A32")
    assert "CAP-POL123" in row_1a32["liability_policy_no"]

    # Non-Finance Admin accesses /ops/settings/insurance/ -> Finance section hidden, keywords editable!
    client.force_login(ops_admin)
    resp_settings = client.get(reverse("insurance_admin_settings"))
    assert resp_settings.status_code == 200
    settings_html = resp_settings.content.decode("utf-8")
    assert "Bekman&#x27;s Lease-Note Surcharge Keywords" in settings_html or "Bekman's Lease-Note Surcharge Keywords" in settings_html
    assert 'name="base_rate_mod"' not in settings_html

    # Non-Finance Admin gets 403 if trying to submit Finance rates section
    assert (
        client.post(
            reverse("insurance_admin_settings"),
            {"section": "finance", "base_rate_mod": "5000.00"},
        ).status_code
        == 403
    )

    # Non-Finance Admin saves custom keyword with special regex chars ('SAFETY+FEE') safely via re.escape()
    save_kw = client.post(
        reverse("insurance_admin_settings"),
        {
            "section": "keywords",
            "bekmans_surcharge_keywords": "SURCHARGE, SAFETY+FEE, EXTRA INS",
        },
        follow=True,
    )
    assert save_kw.status_code == 200
    assert "SAFETY+FEE" in InsuranceSettings.get_solo().get_bekmans_surcharge_keywords()

    # Custom keyword now parses "$45 SAFETY+FEE" cleanly
    parsed = parse_bekmans_surcharge_note("DRIVER CHARGED $45 SAFETY+FEE WEEKLY")
    assert parsed["detected"] is True
    assert parsed["total_weekly"] == Decimal("45.00")

    # Live sample note tester endpoint returns JSON cleanly
    test_resp = client.post(
        reverse("insurance_test_surcharge_note"),
        {"sample_note": "$45 SAFETY+FEE", "format": "json"},
    )
    assert test_resp.status_code == 200
    assert test_resp.json()["total_weekly"] == "45.00"

    # Superuser with Finance access sees Finance base rates section AND Surcharges Ops board renders policy #
    client.force_login(fin_admin)
    assert 'name="base_rate_mod"' in client.get(reverse("insurance_admin_settings")).content.decode("utf-8")
    ops_board_html = client.get(
        reverse("insurance:ops_dashboard"), {"tab": "surcharges", "q": "CAP-POL123"}
    ).content.decode("utf-8")
    assert "1A32" in ops_board_html
    assert "CAP-POL123" in ops_board_html


@pytest.mark.django_db
def test_longevity_base_rates_medallion_date_hire_and_sync_normalization(client, seeded_pos_mirror):
    from zoneinfo import ZoneInfo
    from sync_worker.sync_pos import normalize_medallion_row

    # 1. sync_pos.normalize_medallion_row attaches Eastern TZ to naive DATEHIRE and drops sentinel years
    raw_med = (
        8801, "9L01", "Y901L", "VIN901", "2024", "TOYOTA", "CAMRY",
        0, "EZ901", 0, "ACTIVE", 701, "Owner One", None, None, None, None, None, None,
        None, None, None, None, 0, "0.00", "", 0, None,
        None, None, None, None, None, None, None, None, None, None, "",
        None, None, None,
        datetime(2025, 3, 15, 0, 0),
    )
    norm_med = normalize_medallion_row(raw_med)
    assert norm_med[45] == datetime(2025, 3, 15, 0, 0, tzinfo=ZoneInfo("America/New_York"))

    raw_sentinel = raw_med[:-1] + (datetime(1900, 1, 1, 0, 0),)
    assert normalize_medallion_row(raw_sentinel)[45] is None

    # 2. Unit test resolve_medallion_longevity boundaries (blank -> >2yr, leap year Feb 29)
    assert resolve_medallion_longevity(None, effective_date=date(2026, 6, 1))[0] is True
    assert resolve_medallion_longevity(date(2024, 6, 2), effective_date=date(2026, 6, 1))[0] is False
    assert resolve_medallion_longevity(date(2024, 6, 1), effective_date=date(2026, 6, 1))[0] is True
    # Leap year hire 2024-02-29 -> 2-year cutoff clamps to 2026-02-28
    assert resolve_medallion_longevity(date(2024, 2, 29), effective_date=date(2026, 2, 27))[0] is False
    assert resolve_medallion_longevity(date(2024, 2, 29), effective_date=date(2026, 2, 28))[0] is True

    # 3. Configure distinct 2+ yr vs < 2 yr base rates for all lease types
    cfg = InsuranceSettings.get_solo()
    cfg.base_rate_mod = Decimal("5551.00")
    cfg.base_rate_dov = Decimal("9671.00")
    cfg.base_rate_manager = Decimal("9671.00")
    cfg.base_rate_wkly = Decimal("11102.00")
    cfg.base_rate_default = Decimal("12325.00")
    cfg.base_rate_mod_under_2yr = Decimal("6100.00")
    cfg.base_rate_dov_under_2yr = Decimal("10800.00")
    cfg.base_rate_manager_under_2yr = Decimal("10800.00")
    cfg.base_rate_wkly_under_2yr = Decimal("12200.00")
    cfg.base_rate_default_under_2yr = Decimal("13500.00")
    cfg.save()

    # Seed date_hire on 3 medallions (matching their Bekman's lease types: 1A32=DOV, 2B14=WKLY, 3C47=DOV):
    # - 1A32: hired 2025-05-01 (< 2 yrs as of effective_date 2026-06-01) -> uses DOV <2yr ($10,800)
    # - 2B14: hired 2023-01-01 (>= 2 yrs as of effective_date 2026-06-01) -> uses WKLY 2+yr ($11,102)
    # - 3C47: date_hire IS NULL (blank -> > 2 yrs!) -> uses DOV 2+yr ($9,671)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_medallions SET date_hire = '2025-05-01 00:00:00-04' WHERE medallion_no = '1A32';"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_medallions SET date_hire = '2023-01-01 00:00:00-05' WHERE medallion_no = '2B14';"
        )
        cur.execute(
            "UPDATE pos_mirror.pos_medallions SET date_hire = NULL WHERE medallion_no = '3C47';"
        )
    seeded_pos_mirror.commit()

    LiabilityPolicy.objects.create(
        policy_number="CA1A32LONG-01",
        medallion_no="1A32",
        lease_type="DOV",
        effective_date=date(2026, 6, 1),
        annual_premium=Decimal("10800.00"),  # Exact DOV <2yr base -> $0 surcharge!
    )
    LiabilityPolicy.objects.create(
        policy_number="CA2B14LONG-01",
        medallion_no="2B14",
        lease_type="WKLY",
        effective_date=date(2026, 6, 1),
        annual_premium=Decimal("12200.00"),  # WKLY 2+yr base is $11,102 -> $1,098 surcharge!
    )
    LiabilityPolicy.objects.create(
        policy_number="CA3C47LONG-01",
        medallion_no="3C47",
        lease_type="DOV",
        effective_date=date(2026, 6, 1),
        annual_premium=Decimal("9721.00"),  # Blank hire -> 2+yr DOV $9,671 -> $50 surcharge!
    )

    try:
        invalidate_insurance_cache()
        fin = compute_liability_summary(cfg)
        fin_by_med = {r["medallion_no"]: r for r in fin["rows"]}

        assert fin_by_med["1A32"]["has_longevity"] is False
        assert fin_by_med["1A32"]["regular_rate"] == Decimal("10800.00")
        assert fin_by_med["1A32"]["carrier_surcharge_annual"] == Decimal("0.00")
        assert fin_by_med["1A32"]["surcharged_no_reason"] is False

        assert fin_by_med["2B14"]["has_longevity"] is True
        assert fin_by_med["2B14"]["regular_rate"] == Decimal("11102.00")
        assert fin_by_med["2B14"]["carrier_surcharge_annual"] == Decimal("1098.00")
        assert fin_by_med["2B14"]["surcharged_no_reason"] is True

        # Blank date_hire defaults to >2 yr longevity discount, and $50 surcharge (> $0) IS flagged!
        assert fin_by_med["3C47"]["has_longevity"] is True
        assert fin_by_med["3C47"]["regular_rate"] == Decimal("9671.00")
        assert fin_by_med["3C47"]["carrier_surcharge_annual"] == Decimal("50.00")
        assert fin_by_med["3C47"]["surcharged_no_reason"] is True

        # Ops Surcharges board matches Finance carrier surcharge math exactly
        ops_board = build_surcharge_medallion_board()
        ops_by_med = {r["medallion_no"]: r for r in ops_board["rows"]}
        assert ops_by_med["1A32"]["carrier_surcharge_annual"] == Decimal("0.00")
        assert ops_by_med["2B14"]["carrier_surcharge_annual"] == Decimal("1098.00")
        assert ops_by_med["3C47"]["carrier_surcharge_annual"] == Decimal("50.00")

        # Manual regular_rate_override takes precedence over longevity rates
        pol_2b14 = LiabilityPolicy.objects.get(medallion_no="2B14")
        pol_2b14.regular_rate_override = Decimal("12200.00")
        pol_2b14.save()
        invalidate_insurance_cache()
        fin_override = compute_liability_summary(cfg)
        fin_ov_2b14 = next(r for r in fin_override["rows"] if r["medallion_no"] == "2B14")
        assert fin_ov_2b14["regular_rate"] == Decimal("12200.00")
        assert fin_ov_2b14["carrier_surcharge_annual"] == Decimal("0.00")
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_medallions SET date_hire = NULL WHERE medallion_no IN ('1A32', '2B14', '3C47');")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_scoped_surcharge_reasons_auto_clear_and_flagged_analysis(client, seeded_pos_mirror):
    ops_ro = _make_user("sr_ops_ro", "Read-Only", module_levels={"insurance_ops": ACCESS_READ_ONLY})
    ops_edit = _make_user("sr_ops_edit", "Operations", module_levels={"insurance_ops": ACCESS_EDIT})
    ops_admin = _make_user("sr_ops_admin", "Admin", module_levels={"insurance_ops": ACCESS_EDIT})
    fin_edit = _make_user(
        "sr_fin_edit",
        "Operations",
        has_finance_access=True,
        module_levels={"insurance_finance": ACCESS_EDIT},
    )
    fin_admin = _make_user(
        "sr_fin_admin",
        "Admin",
        has_finance_access=True,
        module_levels={"insurance_finance": ACCESS_EDIT, "insurance_ops": ACCESS_EDIT},
    )

    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_lease_cards (medallion_no, hack_license, driver_name, status_id)
            VALUES
                ('1A32', '5410001', 'Marcus Alvarez', 0),
                ('2B14', '5410002', 'Priya Patel', 0)
            ON CONFLICT (medallion_no, hack_license) DO UPDATE SET status_id = EXCLUDED.status_id;
            """
        )
    seeded_pos_mirror.commit()

    # 1A32: surcharged by $25/yr (> $0 -> "flag any"!), 2B14: surcharged by $500/yr
    LiabilityPolicy.objects.create(
        policy_number="CA1A32FLG-01",
        medallion_no="1A32",
        lease_type="DOV",
        annual_premium=Decimal("9696.00"),  # +$25 over $9,671
    )
    LiabilityPolicy.objects.create(
        policy_number="CA2B14FLG-01",
        medallion_no="2B14",
        lease_type="DOV",
        annual_premium=Decimal("10171.00"),  # +$500 over $9,671
    )

    try:
        invalidate_insurance_cache()

        # Both 1A32 ($25) and 2B14 ($500) start flagged in Flagged Analysis & Ops No Reason
        fin_init = compute_liability_summary()
        assert fin_init["no_reason_count"] == 2
        assert {r["medallion_no"] for r in fin_init["flagged_no_reason_rows"]} == {"1A32", "2B14"}

        # RBAC: Ops-only cannot view Finance Flagged tab; Read-Only cannot add reasons
        client.force_login(ops_edit)
        assert client.get(reverse("insurance:finance_dashboard") + "?tab=flagged").status_code == 403
        assert client.get(reverse("insurance:export_flagged_liability")).status_code == 403

        client.force_login(ops_ro)
        assert (
            client.post(
                reverse("insurance:surcharge_reason_create", args=["1A32"]),
                {"target": "DRIVER:5410001", "reason_label": "Probation"},
            ).status_code
            == 403
        )

        # Non-Finance Admin can edit editable surcharge reason options catalog
        client.force_login(ops_admin)
        resp_cat = client.post(
            reverse("insurance_admin_settings"),
            {
                "section": "keywords",
                "bekmans_surcharge_keywords": "SURCHARGE, PROBATION",
                "surcharge_reason_options": "Probation, Custom Risk, 2+ Drivers, Other",
            },
            follow=True,
        )
        assert resp_cat.status_code == 200
        assert "Custom Risk" in InsuranceSettings.get_solo().get_surcharge_reason_options()

        # Ops EDIT adds a DRIVER-scoped reason on 1A32 (Marcus Alvarez 5410001) and MEDALLION-level reason on 2B14
        client.force_login(ops_edit)
        r_add_1 = client.post(
            reverse("insurance:surcharge_reason_create", args=["1A32"]),
            {
                "target": "DRIVER:5410001",
                "reason_label": "Custom Risk",
                "reason_note": "Recent points",
            },
            HTTP_HX_REQUEST="true",
        )
        assert r_add_1.status_code == 200
        assert "Custom Risk" in r_add_1.content.decode("utf-8")
        sr_1 = SurchargeReason.objects.get(medallion_no="1A32", is_active=True)
        assert sr_1.scope == SurchargeReason.Scope.DRIVER
        assert sr_1.driver_hack == "5410001"

        # Edit existing reason inline via HTMX
        r_upd = client.post(
            reverse("insurance:surcharge_reason_update", args=[sr_1.pk]),
            {
                "target": "DRIVER:5410001",
                "reason_label": "Probation",
                "reason_note": "Updated probation note",
            },
            HTTP_HX_REQUEST="true",
        )
        assert r_upd.status_code == 200
        sr_1.refresh_from_db()
        assert sr_1.reason_label == "Probation"
        assert sr_1.reason_note == "Updated probation note"

        # Staff notes still preserved alongside reasons
        r_note = client.post(
            reverse("insurance:medallion_staff_notes_save", args=["1A32"]),
            {"staff_notes": "Keep this note"},
            HTTP_HX_REQUEST="true",
        )
        assert r_note.status_code == 200
        assert "Keep this note" in r_note.content.decode("utf-8")

        # 1A32 is now unflagged; only 2B14 remains flagged
        fin_mid = compute_liability_summary()
        assert fin_mid["no_reason_count"] == 1
        assert [r["medallion_no"] for r in fin_mid["flagged_no_reason_rows"]] == ["2B14"]

        # Finance Flagged Analysis tab & CSV export render cleanly; non-Admin Finance cannot exempt (403)
        client.force_login(fin_edit)
        resp_flag_tab = client.get(reverse("insurance:finance_dashboard") + "?tab=flagged")
        assert resp_flag_tab.status_code == 200
        assert "2B14" in resp_flag_tab.content.decode("utf-8")
        assert "1A32" not in resp_flag_tab.content.decode("utf-8")
        resp_flag_csv = client.get(reverse("insurance:export_flagged_liability"))
        assert resp_flag_csv.status_code == 200
        csv_text = resp_flag_csv.content.decode("utf-8")
        assert "2B14" in csv_text and "1A32" not in csv_text
        assert (
            client.post(
                reverse("insurance:finance_medallion_exemption_toggle", args=["2B14"]),
                {"action": "grant", "surcharge_exempt_note": "Blocked"},
            ).status_code
            == 403
        )

        # Finance Admin marks 2B14 as Admin Exempt -> Flagged Analysis drops to 0!
        client.force_login(fin_admin)
        resp_ex = client.post(
            reverse("insurance:finance_medallion_exemption_toggle", args=["2B14"]),
            {"action": "grant", "surcharge_exempt_note": "Approved waiver"},
        )
        assert resp_ex.status_code == 302
        assert compute_liability_summary()["no_reason_count"] == 0

        # Now Marcus Alvarez (5410001) MOVES from 1A32 to 2B14!
        # -> Driver-scoped reason on 1A32 MUST immediately disappear (and NOT follow him to 2B14)
        # -> 1A32 immediately becomes flagged again!
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no = '1A32' AND hack_license = '5410001';"
            )
            cur.execute(
                "UPDATE pos_mirror.pos_drivers SET medallion_no = '2B14' WHERE hack_license = '5410001';"
            )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_driver_lease_cards (medallion_no, hack_license, driver_name, status_id)
                VALUES ('2B14', '5410001', 'Marcus Alvarez', 1)
                ON CONFLICT (medallion_no, hack_license) DO UPDATE SET status_id = EXCLUDED.status_id;
                """
            )
        seeded_pos_mirror.commit()
        invalidate_insurance_cache()

        ops_after_move = build_surcharge_medallion_board(filter_mode="no_reason")
        assert [r["medallion_no"] for r in ops_after_move["rows"]] == ["1A32"]
        ops_all_after = {r["medallion_no"]: r for r in build_surcharge_medallion_board()["rows"]}
        assert ops_all_after["1A32"]["active_reasons"] == []
        assert ops_all_after["2B14"]["active_reasons"] == []  # did NOT follow driver to 2B14!

        fin_after_move = compute_liability_summary()
        assert [r["medallion_no"] for r in fin_after_move["flagged_no_reason_rows"]] == ["1A32"]

        # Background reconciliation ends the stale driver reason in DB so it never resurrects if driver returns
        rec_res = reconcile_departed_driver_surcharge_reasons()
        assert rec_res["ended_count"] == 1
        sr_1.refresh_from_db()
        assert sr_1.is_active is False
        assert sr_1.ended_reason == "Driver left or moved medallion"

        # Add a MEDALLION-level reason on 1A32 -> persists even with 0 active drivers and clears the flag!
        client.force_login(ops_edit)
        r_med_reason = client.post(
            reverse("insurance:surcharge_reason_create", args=["1A32"]),
            {"target": "MEDALLION", "reason_label": "2+ Drivers"},
            HTTP_HX_REQUEST="true",
        )
        assert r_med_reason.status_code == 200
        assert compute_liability_summary()["no_reason_count"] == 0

        # Removing the medallion-level reason re-flags 1A32
        sr_med = SurchargeReason.objects.get(medallion_no="1A32", is_active=True)
        r_rem = client.post(
            reverse("insurance:surcharge_reason_remove", args=[sr_med.pk]),
            HTTP_HX_REQUEST="true",
        )
        assert r_rem.status_code == 200
        assert [r["medallion_no"] for r in compute_liability_summary()["flagged_no_reason_rows"]] == ["1A32"]
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE medallion_no IN ('1A32', '2B14');")
            cur.execute("UPDATE pos_mirror.pos_drivers SET medallion_no = '1A32' WHERE hack_license = '5410001';")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_accidents_claims_against_us_from_isur_cl_note_separated(client, seeded_pos_mirror):
    """
    Staff labeling 'Claim' in Bekman's ISUR_CL_NOTE (`secondary_note`) is tracked separately
    as `Claims Against Us` across KPIs, Monthly Trend, Breakdowns, Worst Drivers, Watch List,
    Log filter, and CSV export without falsely matching 'No Claim' or mutating STATUS_SET.
    """
    from apps.insurance.models import AccidentRecord, DriverWatchListEntry, note_indicates_claim
    from apps.insurance.services import build_accidents_analytics, build_peters_watch_list

    # 1. Word-boundary & negation safety
    assert note_indicates_claim("Claim") is True
    assert note_indicates_claim("BI Claim #4421 against us") is True
    assert note_indicates_claim("Multiple claims pending") is True
    assert note_indicates_claim("No Claim initially, later Claim #99") is True
    assert note_indicates_claim("No Claim") is False
    assert note_indicates_claim("No claims filed") is False
    assert note_indicates_claim("Non-claim incident") is False
    assert note_indicates_claim("Not a claim") is False
    assert note_indicates_claim("Signed disclaimer") is False
    assert note_indicates_claim("") is False

    AccidentRecord.objects.all().delete()
    DriverWatchListEntry.objects.all().delete()

    # Record A: Bekman's STATUS_SET = NO_CLAIM, but staff labeled 'Claim' in ISUR_CL_NOTE
    rec_a = AccidentRecord.objects.create(
        external_key="CAU-1",
        accident_datetime=datetime(2026, 11, 10, 14, 0, tzinfo=EASTERN_TZ),
        accident_date=date(2026, 11, 10),
        medallion_no="1A32",
        driver_hack="5410001",
        driver_name="John Driver",
        accident_status=AccidentRecord.AccidentStatus.NO_CLAIM,
        incident_type="Rear End",
        secondary_note="Claim - third party attorney letter",
        lease_type="DOV",
        driver_role="Primary",
    )
    # Record B: Bekman's STATUS_SET = CLAIM, ISUR_CL_NOTE explicitly says 'No Claim'
    rec_b = AccidentRecord.objects.create(
        external_key="CAU-2",
        accident_datetime=datetime(2026, 11, 15, 16, 0, tzinfo=EASTERN_TZ),
        accident_date=date(2026, 11, 15),
        medallion_no="1A32",
        driver_hack="5410001",
        driver_name="John Driver",
        accident_status=AccidentRecord.AccidentStatus.CLAIM,
        incident_type="Sideswipe",
        secondary_note="No Claim against us",
        lease_type="DOV",
        driver_role="Primary",
    )
    assert rec_a.has_claim_note is True
    assert rec_b.has_claim_note is False

    DriverWatchListEntry.objects.create(
        driver_hack="5410001",
        driver_name="John Driver",
        baseline_accidents=0,
    )

    analytics = build_accidents_analytics()
    k = analytics["kpis"]
    assert k["total_accidents"] == 2
    assert k["open_claims"] == 1  # Strictly Bekman's STATUS_SET=CLAIM
    assert k["no_claim_count"] == 1
    assert k["claim_rate_pct"] == Decimal("50.00")
    assert k["claims_against_us_count"] == 1  # Strictly ISUR_CL_NOTE 'Claim'
    assert k["claims_against_us_rate_pct"] == Decimal("50.00")

    assert analytics["monthly_trend"][0]["claims_against_us"] == 1
    assert analytics["by_lease_type"][0]["claims_against_us"] == 1
    assert analytics["by_driver_role"][0]["claims_against_us"] == 1
    rear_end = next(r for r in analytics["by_incident_type"] if r["incident_type"] == "Rear End")
    assert rear_end["claims_against_us"] == 1
    assert rear_end["claims"] == 0
    assert analytics["worst_drivers"][0]["claims_against_us"] == 1

    wl = build_peters_watch_list()
    assert wl["rows"][0]["claims_against_us"] == 1

    # Filtered log view & CSV export
    ops_ro = _make_user("cau_ro", "ReadOnly", module_levels={"insurance_ops": "READ_ONLY"})
    client.force_login(ops_ro)
    resp_log = client.get(
        reverse("insurance:ops_dashboard"),
        {"tab": "accidents", "sub": "log", "range": "all", "claim_against_us": "yes"},
    )
    assert resp_log.status_code == 200
    html = resp_log.content.decode("utf-8")
    assert "Claims Against Us" in html
    assert "Claim Against Us" in html
    assert "Rear End" in html
    assert "Sideswipe" not in html

    resp_csv = client.get(
        reverse("insurance:export_accidents"),
        {"range": "all", "claim_against_us": "yes"},
    )
    assert resp_csv.status_code == 200
    csv_body = resp_csv.content.decode("utf-8")
    assert "Claim Against Us" in csv_body
    assert "Rear End" in csv_body
    assert "Sideswipe" not in csv_body





