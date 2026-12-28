"""Comprehensive tests for Phase 1 — Parts Pricing, Vehicle Fitment & Vendor Audit."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import io

import openpyxl
import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ADMIN_GROUP_NAME
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.parts_audit.importers import preload_parts_price_workbook
from apps.parts_audit.models import (
    PartsAuditException,
    PartsAuditSettings,
    PartsCatalogItem,
    PartsSkuMapping,
    PartsVendorQuote,
)
from apps.parts_audit.services import reconcile_parts_audit_exceptions
from sync_worker.sync_pos import (
    ensure_pos_parts_order_lines_table,
    normalize_parts_order_line_row,
    upsert_pos_mirror,
)


def _make_staff(
    username: str,
    *,
    is_superuser: bool = False,
    is_admin: bool = False,
    modules: dict[str, str] | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        password="test-password-123!",
        user_type=User.UserType.STAFF,
        is_staff=True,
        is_superuser=is_superuser,
        is_active=True,
    )
    if is_admin:
        grp, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        user.groups.add(grp)
    if modules:
        for mod_key, level in modules.items():
            StaffModuleAccess.objects.create(
                user=user,
                module_key=mod_key,
                access_level=level,
            )
    return user


def _build_parts_price_xlsx_bytes() -> bytes:
    """Create an in-memory workbook matching the exact verified Parts & Price.xlsx 2-row layout."""
    wb = openpyxl.Workbook()

    # Sheet 1: MECHANICAL
    ws_mech = wb.active
    ws_mech.title = "MECHANICAL"
    # Row 1 grouped header
    ws_mech.cell(1, 4, "ORIGINAL PARTS")
    ws_mech.cell(1, 10, "AFTERMARKET PARTS")
    # Row 2 column headers
    headers_mech = [
        "MODEL", "TYPE", "MECHANICAL PART",
        "ARM", "%", "EY", "%", "CHR", "%",
        "ARM", "%", "EY", "%", "CHR", "%",
        "", "MIN OE", "MIN AF",
    ]
    for idx, val in enumerate(headers_mech, start=1):
        ws_mech.cell(2, idx, val)

    # Row 3: Normal row with blank OE CHR and $0 AF ARM (must ignore blanks & zeros!)
    ws_mech.append([
        "TRANSIT", "MECH", "FRONT BRAKE PADS",
        85.00, 0, 82.50, -0.03, None, 0,
        0, 0, 48.00, 0, 52.00, 0.08,
        "", 0, 48.00,
    ])
    # Row 4: Duplicate #1
    ws_mech.append([
        "TRANSIT", "MECH", "MOUNTING ASY",
        110.00, 0, None, 0, None, 0,
        65.00, 0, 62.00, 0, None, 0,
        "", 110.00, 62.00,
    ])
    # Row 5: Duplicate #2 (must disambiguate to "MOUNTING ASY (#2)")
    ws_mech.append([
        "TRANSIT", "MECH", "MOUNTING ASY",
        140.00, 0, 135.00, 0, None, 0,
        None, 0, 95.00, 0, None, 0,
        "", 135.00, 95.00,
    ])
    # Row 6: Inverted case where OE ($70) is cheaper than AF ($90)
    ws_mech.append([
        "NV200", "MECH", "WHEEL HUB BEARING",
        70.00, 0, 75.00, 0, None, 0,
        90.00, 0, 95.00, 0, None, 0,
        "", 70.00, 90.00,
    ])

    # Sheet 2: BODY PARTS
    ws_body = wb.create_sheet("BODY PARTS")
    ws_body.cell(1, 4, "ORIGINAL PARTS")
    ws_body.cell(1, 10, "AFTERMARKET PARTS")
    headers_body = [
        "MODEL", "TYPE", "BODY PART",
        "ARM", "%", "EY", "%", "CHR", "%",
        "ARM", "%", "EY", "%", "CHR", "%",
        "", "MIN OE", "MIN AF",
    ]
    for idx, val in enumerate(headers_body, start=1):
        ws_body.cell(2, idx, val)

    ws_body.append([
        "NV200", "BODY", "BUMPER FRONT",
        310.00, 0, 295.00, 0, 305.00, 0,
        145.00, 0, 140.00, 0, 150.00, 0,
        "", 295.00, 140.00,
    ])
    ws_body.append([
        "SIENNA", "BODY", "HEADLIGHT LH",
        None, 0, 420.00, 0, None, 0,
        215.00, 0, None, 0, 210.00, 0,
        "", 0, 210.00,
    ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _insert_parts_lines(sync_writer_conn, rows: list[tuple]) -> None:
    with sync_writer_conn.cursor() as cur:
        ensure_pos_parts_order_lines_table(cur)
    sync_writer_conn.commit()
    upsert_pos_mirror(
        sync_writer_conn,
        owners=[],
        medallions=[],
        drivers=[],
        presets=[],
        parts_order_lines=rows,
    )


def _clear_parts_lines(sync_writer_conn, detail_ids: list[int]) -> None:
    if not detail_ids:
        return
    with sync_writer_conn.cursor() as cur:
        cur.execute(
            "DELETE FROM pos_mirror.pos_parts_order_lines WHERE order_detail_id = ANY(%s);",
            (detail_ids,),
        )
    sync_writer_conn.commit()


def _make_raw_line(
    detail_id: int,
    *,
    order_id: int,
    inventory_id: int,
    desc: str,
    raw_price: str = "100.00",
    qty: str = "1",
    amount: str = "100.00",
    tax: str = "0.00",
    total: str = "100.00",
    vendor_id: int = 1,
    vendor_name: str = "ARM",
    vendor_inv: str = "INV-100",
    days_ago: int = 5,
    vin_id: int | None = 5001,
    taxi_id: int | None = None,
    dr_payment_id: int | None = None,
    vin: str = "NM0GS9F73L1000001",
    make_id: int | None = 11,
    make_year: int | None = 2022,
) -> tuple:
    dt = datetime.combine(
        eastern_today() - timedelta(days=days_ago),
        datetime.min.time(),
    ).replace(hour=10)
    return normalize_parts_order_line_row(
        (
            detail_id, order_id, inventory_id, desc,
            raw_price, raw_price, qty, amount, tax, total, "",
            vendor_id, vendor_name, vendor_inv,
            dt, dt, 1, vin_id, taxi_id, None, dr_payment_id,
            vin, make_id, make_year, "0", 0,
        ),
        reference_year=eastern_today().year,
    )


@pytest.mark.django_db
def test_import_parts_price_workbook_cli_and_idempotency(tmp_path):
    xlsx_path = tmp_path / "Parts & Price.xlsx"
    xlsx_path.write_bytes(_build_parts_price_xlsx_bytes())

    # Dry-run writes nothing
    call_command("import_parts_price_workbook", str(xlsx_path), "--dry-run")
    assert PartsCatalogItem.objects.count() == 0
    assert PartsVendorQuote.objects.count() == 0

    # Live import
    call_command("import_parts_price_workbook", str(xlsx_path))
    assert PartsCatalogItem.objects.count() == 6  # 4 MECH (incl. 1 disambiguated dup) + 2 BODY

    # Duplicate disambiguation verified
    assert PartsCatalogItem.objects.filter(
        platform_code="TRANSIT", category="MECH", canonical_name="MOUNTING ASY"
    ).exists()
    assert PartsCatalogItem.objects.filter(
        platform_code="TRANSIT", category="MECH", canonical_name="MOUNTING ASY (#2)"
    ).exists()

    # Blank / $0 cells never create $0 quotes
    assert not PartsVendorQuote.objects.filter(quoted_price__lte=Decimal("0.00")).exists()

    # Verify ARM (1), E&Y (2), Cronos (4) quotes on FRONT BRAKE PADS
    pads = PartsCatalogItem.objects.get(
        platform_code="TRANSIT", category="MECH", canonical_name="FRONT BRAKE PADS"
    )
    pad_quotes = {
        (q.part_grade, q.vendor_id): q.quoted_price
        for q in pads.quotes.filter(is_current=True)
    }
    assert pad_quotes == {
        ("OE", 1): Decimal("85.00"),
        ("OE", 2): Decimal("82.50"),
        ("AF", 2): Decimal("48.00"),
        ("AF", 4): Decimal("52.00"),
    }

    # Re-run is 100% idempotent
    res2 = preload_parts_price_workbook(xlsx_path, dry_run=False)
    assert res2["counts"]["catalog_created"] == 0
    assert res2["counts"]["quotes_created"] == 0
    assert res2["counts"]["quotes_archived"] == 0
    assert PartsCatalogItem.objects.count() == 6
    assert PartsVendorQuote.objects.filter(is_current=True).count() == 23

    # Updating a quote archives old row and inserts new current row
    new_q, created, archived = PartsVendorQuote.record_quote(
        catalog_item=pads,
        vendor_id=1,
        vendor_name="ARM",
        part_grade="OE",
        quoted_price=Decimal("89.00"),
    )
    assert created is True and archived is True
    assert new_q.is_current is True
    assert (
        PartsVendorQuote.objects.filter(
            catalog_item=pads, vendor_id=1, part_grade="OE", is_current=False
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_all_six_audit_rules_idempotency_and_internal_exclusion(sync_writer_conn):
    # Setup catalog items, vendor quotes, and SKU mappings
    cat_pads = PartsCatalogItem.objects.create(
        platform_code="TRANSIT",
        category="MECH",
        canonical_name="Transit Front Pads",
        spec_rule="AF_APPROVED",
        warranty_days=90,
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_pads, vendor_id=1, vendor_name="ARM", part_grade="AF", quoted_price=Decimal("50.00")
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_pads, vendor_id=2, vendor_name="E&Y", part_grade="AF", quoted_price=Decimal("40.00")
    )
    PartsSkuMapping.objects.create(
        inventory_id=91001, catalog_item=cat_pads, expected_grade="AF", last_seen_desc="TRANSIT FRONT PADS"
    )

    # Inverted OE < AF item: OE at E&Y is $70, AF at ARM is $100
    cat_hub = PartsCatalogItem.objects.create(
        platform_code="NV200",
        category="MECH",
        canonical_name="NV200 Wheel Hub",
        spec_rule="AF_APPROVED",
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_hub, vendor_id=1, vendor_name="ARM", part_grade="AF", quoted_price=Decimal("100.00")
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_hub, vendor_id=2, vendor_name="E&Y", part_grade="OE", quoted_price=Decimal("70.00")
    )
    PartsSkuMapping.objects.create(
        inventory_id=91002, catalog_item=cat_hub, expected_grade="AF", last_seen_desc="NV200 HUB"
    )

    # OE_REQUIRED item: cheaper AF at E&Y must NOT trigger WRONG_VENDOR
    cat_catconv = PartsCatalogItem.objects.create(
        platform_code="TRANSIT",
        category="MECH",
        canonical_name="Catalytic Converter",
        spec_rule="OE_REQUIRED",
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_catconv, vendor_id=1, vendor_name="ARM", part_grade="OE", quoted_price=Decimal("500.00")
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_catconv, vendor_id=2, vendor_name="E&Y", part_grade="AF", quoted_price=Decimal("200.00")
    )
    PartsSkuMapping.objects.create(
        inventory_id=91003, catalog_item=cat_catconv, expected_grade="OE", last_seen_desc="CAT CONV"
    )

    # Generic blocked SKU
    PartsSkuMapping.objects.create(
        inventory_id=91004,
        catalog_item=None,
        is_generic_blocked=True,
        last_seen_desc="BATTERY",
    )

    # RAV4 Gen-5 catalog item (2019-2024)
    cat_rav5 = PartsCatalogItem.objects.create(
        platform_code="RAV4",
        year_min=2019,
        year_max=2024,
        category="BODY",
        canonical_name="Front Bumper",
    )
    # Also verify year-range functional uniqueness allows Gen-4 with same canonical_name!
    cat_rav4 = PartsCatalogItem.objects.create(
        platform_code="RAV4",
        year_min=2016,
        year_max=2018,
        category="BODY",
        canonical_name="Front Bumper",
    )
    assert cat_rav5.pk != cat_rav4.pk
    PartsSkuMapping.objects.create(
        inventory_id=91005, catalog_item=cat_rav5, expected_grade="OE", last_seen_desc="RAV4 BUMPER"
    )

    detail_ids = list(range(950001, 950026))
    rows = [
        # 950001: PRICE_BREACH (billed $60 vs ARM AF $50 -> +20%) & WRONG_VENDOR (E&Y $40 -> 33% cheaper)
        _make_raw_line(
            950001, order_id=8101, inventory_id=91001, desc="TRANSIT FRONT PADS",
            raw_price="60.00", qty="2", amount="120.00", total="120.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-1", days_ago=4, make_id=11,
        ),
        # 950002: Inverted WRONG_VENDOR (AF $100 at ARM vs OE $70 at E&Y -> 30% cheaper)
        _make_raw_line(
            950002, order_id=8102, inventory_id=91002, desc="NV200 HUB",
            raw_price="100.00", qty="1", amount="100.00", total="100.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-2", days_ago=4, make_id=5, vin="3N8CM0JT5LK111111",
        ),
        # 950003: OE_REQUIRED billed at $500 -> NO WRONG_VENDOR despite E&Y AF $200
        _make_raw_line(
            950003, order_id=8103, inventory_id=91003, desc="CAT CONV",
            raw_price="500.00", qty="1", amount="500.00", total="500.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-3", days_ago=4, make_id=11,
        ),
        # 950004: VIN_FITMENT_MISMATCH (mapped RAV4 2019-2024 billed to 2017 Gen-4 RAV4)
        _make_raw_line(
            950004, order_id=8104, inventory_id=91005, desc="RAV4 BUMPER",
            raw_price="220.00", qty="1", amount="220.00", total="220.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-4", days_ago=3, make_id=19, make_year=2017, vin="2T3BFREV0HW123456",
        ),
        # 950005: Unmapped VIN_FITMENT_MISMATCH (RAV19 Gen-5 token on 2017 Gen-4 RAV4)
        _make_raw_line(
            950005, order_id=8105, inventory_id=91099, desc="RAV19 FRONT GRILLE",
            raw_price="150.00", qty="1", amount="150.00", total="150.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-5", days_ago=3, make_id=19, make_year=2017, vin="2T3BFREV0HW123456",
        ),
        # 950006: Unmapped VIN_FITMENT_MISMATCH (NV BUMPER billed to TRANSIT)
        _make_raw_line(
            950006, order_id=8106, inventory_id=91098, desc="NV BUMPER COVER",
            raw_price="180.00", qty="1", amount="180.00", total="180.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-6", days_ago=3, make_id=11, make_year=2022,
        ),
        # 950007: SKU_POLLUTION_TYPO — qty > 50 on non-hardware + raw_price*qty != amount
        _make_raw_line(
            950007, order_id=8107, inventory_id=91097, desc="ALTERNATOR ASSY",
            raw_price="200.00", qty="1240273", amount="200.00", total="200.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-7", days_ago=3, make_id=11,
        ),
        # 950008: SKU_POLLUTION_TYPO — generic blocked SKU >= $250
        _make_raw_line(
            950008, order_id=8108, inventory_id=91004, desc="BATTERY",
            raw_price="300.00", qty="1", amount="300.00", total="300.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-8", days_ago=3, make_id=11,
        ),
        # 950009: STOCK_DUMP ($320 on STOCK from ARM -> flagged)
        _make_raw_line(
            950009, order_id=8109, inventory_id=91096, desc="ASSORTED PARTS",
            raw_price="320.00", qty="1", amount="320.00", total="320.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-9", days_ago=3, vin_id=2671710, make_id=20, vin="",
        ),
        # 950010: STOCK from Durable Tires (vendor_id=5, excluded -> NOT flagged!)
        _make_raw_line(
            950010, order_id=8110, inventory_id=91095, desc="BULK TIRES 215/55R17",
            raw_price="100.00", qty="8", amount="800.00", total="800.00",
            vendor_id=5, vendor_name="Durable Tires", vendor_inv="DUR-10", days_ago=3, vin_id=2671710, make_id=20, vin="",
        ),
        # 950011 & 950012: DUPLICATE_INVOICE across 2 distinct order_ids
        _make_raw_line(
            950011, order_id=8111, inventory_id=91094, desc="CONTROL ARM",
            raw_price="115.00", qty="1", amount="115.00", total="115.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv="CHR-DUP-1", days_ago=6, vin_id=5010, make_id=11,
        ),
        _make_raw_line(
            950012, order_id=8112, inventory_id=91094, desc="CONTROL ARM",
            raw_price="115.00", qty="1", amount="115.00", total="115.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv=" chr-dup-1 ", days_ago=5, vin_id=5011, make_id=11,
        ),
        # 950013 & 950014: WARRANTY_REPEAT (mapped 90d warranty item reordered 55 days later on same VIN)
        _make_raw_line(
            950013, order_id=8113, inventory_id=91001, desc="TRANSIT FRONT PADS",
            raw_price="45.00", qty="1", amount="45.00", total="45.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-W1", days_ago=60, vin_id=5020, make_id=11,
        ),
        _make_raw_line(
            950014, order_id=8114, inventory_id=91001, desc="TRANSIT FRONT PADS",
            raw_price="45.00", qty="1", amount="45.00", total="45.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-W2", days_ago=5, vin_id=5020, make_id=11,
        ),
        # 950015 & 950016: 14-day repeat on non-consumable (flagged)
        _make_raw_line(
            950015, order_id=8115, inventory_id=91093, desc="STARTER MOTOR",
            raw_price="190.00", qty="1", amount="190.00", total="190.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-R1", days_ago=10, vin_id=5021, make_id=11,
        ),
        _make_raw_line(
            950016, order_id=8116, inventory_id=91093, desc="STARTER MOTOR",
            raw_price="190.00", qty="1", amount="190.00", total="190.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-R2", days_ago=2, vin_id=5021, make_id=11,
        ),
        # 950017 & 950018: 14-day repeat on OIL (excluded consumable -> NOT flagged!)
        _make_raw_line(
            950017, order_id=8117, inventory_id=91092, desc="5W30 ENGINE OIL",
            raw_price="35.00", qty="1", amount="35.00", total="35.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-O1", days_ago=6, vin_id=5022, make_id=11,
        ),
        _make_raw_line(
            950018, order_id=8118, inventory_id=91092, desc="5W30 ENGINE OIL",
            raw_price="35.00", qty="1", amount="35.00", total="35.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-O2", days_ago=2, vin_id=5022, make_id=11,
        ),
        # 950019: Internal QML (vendor_id=3) STOCK $900 -> MUST BE IGNORED completely
        _make_raw_line(
            950019, order_id=8119, inventory_id=91096, desc="INTERNAL TRANSFER",
            raw_price="900.00", qty="1", amount="900.00", total="900.00",
            vendor_id=3, vendor_name="QML", vendor_inv="QML-INT-1", days_ago=2, vin_id=2671710, make_id=20, vin="",
        ),
        # 950020..950024: 5 prior lines at $50 for SKU 91091 + 950025 outlier at $200 (>3x median)
        _make_raw_line(950020, order_id=8120, inventory_id=91091, desc="TIE ROD END", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_inv="T1", days_ago=90, vin_id=5030),
        _make_raw_line(950021, order_id=8121, inventory_id=91091, desc="TIE ROD END", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_inv="T2", days_ago=80, vin_id=5031),
        _make_raw_line(950022, order_id=8122, inventory_id=91091, desc="TIE ROD END", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_inv="T3", days_ago=70, vin_id=5032),
        _make_raw_line(950023, order_id=8123, inventory_id=91091, desc="TIE ROD END", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_inv="T4", days_ago=60, vin_id=5033),
        _make_raw_line(950024, order_id=8124, inventory_id=91091, desc="TIE ROD END", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_inv="T5", days_ago=50, vin_id=5034),
        _make_raw_line(950025, order_id=8125, inventory_id=91091, desc="TIE ROD END", raw_price="200.00", qty="1", amount="200.00", total="200.00", vendor_inv="T6", days_ago=2, vin_id=5035),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        res = reconcile_parts_audit_exceptions(lookback_days=45)
        assert res["skipped"] is False
        assert res["created_count"] > 0

        # Rule 1 & 2 on 950001
        exc_pb = PartsAuditException.objects.get(order_detail_id=950001, rule_code="PRICE_BREACH")
        assert exc_pb.estimated_variance_usd == Decimal("20.00")
        exc_wv = PartsAuditException.objects.get(order_detail_id=950001, rule_code="WRONG_VENDOR")
        assert exc_wv.estimated_variance_usd == Decimal("40.00")

        # Inverted OE < AF Rule 2 on 950002
        exc_inv = PartsAuditException.objects.get(order_detail_id=950002, rule_code="WRONG_VENDOR")
        assert exc_inv.expected_price == Decimal("70.00")
        assert exc_inv.estimated_variance_usd == Decimal("30.00")

        # OE_REQUIRED on 950003 does NOT fire WRONG_VENDOR
        assert not PartsAuditException.objects.filter(order_detail_id=950003, rule_code="WRONG_VENDOR").exists()

        # Rule 3: VIN_FITMENT_MISMATCH (mapped Gen-5 on Gen-4, unmapped RAV19 on 2017, NV BUMPER on TRANSIT)
        assert PartsAuditException.objects.filter(order_detail_id=950004, rule_code="VIN_FITMENT_MISMATCH").exists()
        assert PartsAuditException.objects.filter(order_detail_id=950005, rule_code="VIN_FITMENT_MISMATCH").exists()
        assert PartsAuditException.objects.filter(order_detail_id=950006, rule_code="VIN_FITMENT_MISMATCH").exists()

        # Rule 4: SKU_POLLUTION_TYPO (qty>50 & price*qty!=amt, generic blocked >=$250, 3x median outlier)
        exc_typo = PartsAuditException.objects.get(order_detail_id=950007, rule_code="SKU_POLLUTION_TYPO")
        assert "Extreme qty" in exc_typo.details_text
        assert "Price × Qty" in exc_typo.details_text
        assert PartsAuditException.objects.filter(order_detail_id=950008, rule_code="SKU_POLLUTION_TYPO").exists()
        assert PartsAuditException.objects.filter(order_detail_id=950025, rule_code="SKU_POLLUTION_TYPO").exists()

        # Rule 5: STOCK_DUMP flags ARM, excludes Durable Tires (vendor 5)
        assert PartsAuditException.objects.filter(order_detail_id=950009, rule_code="STOCK_DUMP").exists()
        assert not PartsAuditException.objects.filter(order_detail_id=950010, rule_code="STOCK_DUMP").exists()

        # Rule 6a: DUPLICATE_INVOICE flags second order 950012
        assert PartsAuditException.objects.filter(order_detail_id=950012, rule_code="DUPLICATE_INVOICE").exists()
        assert not PartsAuditException.objects.filter(order_detail_id=950011, rule_code="DUPLICATE_INVOICE").exists()

        # Rule 6b: WARRANTY_REPEAT flags 60d warranty repeat & 8d starter repeat, excludes oil
        assert PartsAuditException.objects.filter(order_detail_id=950014, rule_code="WARRANTY_REPEAT").exists()
        assert PartsAuditException.objects.filter(order_detail_id=950016, rule_code="WARRANTY_REPEAT").exists()
        assert not PartsAuditException.objects.filter(order_detail_id=950018, rule_code="WARRANTY_REPEAT").exists()

        # Internal QML line 950019 produces ZERO exceptions
        assert not PartsAuditException.objects.filter(order_detail_id=950019).exists()

        # Idempotency: mark RESOLVED & IGNORED and re-run -> statuses preserved!
        exc_pb.status = PartsAuditException.Status.RESOLVED
        exc_pb.resolution_note = "Vendor credit received"
        exc_pb.save()
        exc_wv.status = PartsAuditException.Status.IGNORED
        exc_wv.save()

        res2 = reconcile_parts_audit_exceptions(lookback_days=45)
        assert res2["created_count"] == 0
        assert res2["updated_count"] == 0
        exc_pb.refresh_from_db()
        exc_wv.refresh_from_db()
        assert exc_pb.status == PartsAuditException.Status.RESOLVED
        assert exc_pb.resolution_note == "Vendor credit received"
        assert exc_wv.status == PartsAuditException.Status.IGNORED
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_buying_guide_medallion_and_vin_fitment_filter(client, sync_writer_conn):
    staff = _make_staff("pa_buyer", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT})
    client.force_login(staff)

    # Seed a 2017 Toyota RAV4 medallion with ZERO parts history (relies on VIN prefix 2T3 -> RAV4!)
    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, status_id, status, owner_id, owner_name
            )
            VALUES (99881, '7R17', 'Y717C', '2T3BFREV0HW987654', '2017', 'TOYOTA', 'RAV4', FALSE, 0, 'ACTIVE', 1, 'Test Owner')
            ON CONFLICT (taxi_id) DO UPDATE SET
                medallion_no = EXCLUDED.medallion_no,
                vin = EXCLUDED.vin,
                make_year = EXCLUDED.make_year;
            """
        )
    sync_writer_conn.commit()

    try:
        cat_rav_gen4 = PartsCatalogItem.objects.create(
            platform_code="RAV4", year_min=2016, year_max=2018, category="BODY", canonical_name="RAV4 Gen4 Bumper"
        )
        cat_rav_gen5 = PartsCatalogItem.objects.create(
            platform_code="RAV4", year_min=2019, year_max=2024, category="BODY", canonical_name="RAV4 Gen5 Bumper"
        )
        cat_univ = PartsCatalogItem.objects.create(
            platform_code="UNIVERSAL", category="CONSUMABLE", canonical_name="Universal Wiper Blade"
        )
        cat_transit = PartsCatalogItem.objects.create(
            platform_code="TRANSIT", category="MECH", canonical_name="Transit Brake Rotor"
        )
        PartsVendorQuote.record_quote(
            catalog_item=cat_rav_gen4, vendor_id=1, vendor_name="ARM", part_grade="OE", quoted_price=Decimal("180.00")
        )
        PartsVendorQuote.record_quote(
            catalog_item=cat_rav_gen4, vendor_id=2, vendor_name="E&Y", part_grade="AF", quoted_price=Decimal("210.00")
        )

        # Lookup by Medallion #
        resp = client.get(reverse("parts_audit:buying_guide"), {"vehicle": "7R17"})
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "RAV4 Gen4 Bumper" in body
        assert "Universal Wiper Blade" in body
        assert "RAV4 Gen5 Bumper" not in body
        assert "Transit Brake Rotor" not in body
        assert "OE Cheaper than AF" in body

        # Lookup by VIN last 6
        resp_vin = client.get(reverse("parts_audit:buying_guide"), {"vehicle": "987654"})
        assert resp_vin.status_code == 200
        body_vin = resp_vin.content.decode("utf-8")
        assert "RAV4 Gen4 Bumper" in body_vin
        assert "RAV4 Gen5 Bumper" not in body_vin
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 99881;")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_rbac_lockdown_and_readonly_write_guard(client):
    cat = PartsCatalogItem.objects.create(
        platform_code="TRANSIT", category="MECH", canonical_name="Test Rotor"
    )
    exc = PartsAuditException.objects.create(
        order_detail_id=777001,
        order_id=7001,
        rule_code="STOCK_DUMP",
        severity="MEDIUM",
        vendor_id=1,
        vendor_name="ARM",
        platform_code="STOCK",
        total=Decimal("300.00"),
    )

    # 1. Sandboxed crm_leads_setter -> 403 on ALL parts-audit routes
    setter = _make_staff(
        "pa_setter", modules={"crm_leads_setter": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(setter)
    for url in (
        reverse("parts_audit:dashboard"),
        reverse("parts_audit:buying_guide"),
        reverse("parts_audit:unmapped_skus"),
        reverse("parts_audit:orders_ledger"),
        reverse("parts_audit:import_workbook"),
        reverse("parts_audit_settings:settings"),
    ):
        assert client.get(url).status_code == 403

    # 2. Sandboxed garage_check_in kiosk -> 403 on ALL parts-audit routes
    kiosk = _make_staff(
        "pa_kiosk", modules={"garage_check_in": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(kiosk)
    for url in (
        reverse("parts_audit:dashboard"),
        reverse("parts_audit:buying_guide"),
        reverse("parts_audit:unmapped_skus"),
        reverse("parts_audit:orders_ledger"),
        reverse("parts_audit_settings:settings"),
    ):
        assert client.get(url).status_code == 403

    # 3. READ_ONLY parts_audit staff -> 200 on GET, 403 on ALL POST mutations
    ro_staff = _make_staff(
        "pa_readonly", modules={"parts_audit": StaffModuleAccess.AccessLevel.READ_ONLY}
    )
    client.force_login(ro_staff)
    assert client.get(reverse("parts_audit:dashboard")).status_code == 200
    assert client.get(reverse("parts_audit:buying_guide")).status_code == 200
    assert client.get(reverse("parts_audit:unmapped_skus")).status_code == 200
    assert client.get(reverse("parts_audit:orders_ledger")).status_code == 200

    assert client.post(
        reverse("parts_audit:triage_exception", args=[exc.pk]),
        {"status": "RESOLVED"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:catalog_create"),
        {"platform_code": "TRANSIT", "category": "MECH", "canonical_name": "Nope"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:quote_update", args=[cat.pk]),
        {"vendor_id": 1, "part_grade": "OE", "quoted_price": "99.00"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:sku_map"),
        {"action": "mark_generic", "inventory_id": "12345"},
    ).status_code == 403

    # 4. Non-admin EDIT staff -> 403 on settings & workbook import
    edit_staff = _make_staff(
        "pa_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(edit_staff)
    assert client.get(reverse("parts_audit_settings:settings")).status_code == 403
    assert client.post(reverse("parts_audit_settings:reconcile_now")).status_code == 403
    assert client.get(reverse("parts_audit:import_workbook")).status_code == 403

    # 5. Admin (non-superuser) -> 200 on settings, 403 on Superuser workbook import
    admin_staff = _make_staff(
        "pa_admin",
        is_admin=True,
        modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT},
    )
    client.force_login(admin_staff)
    assert client.get(reverse("parts_audit_settings:settings")).status_code == 200
    assert client.get(reverse("parts_audit:import_workbook")).status_code == 403

    # 6. Superuser -> 200 on workbook import
    su = _make_staff("pa_superuser", is_superuser=True)
    client.force_login(su)
    assert client.get(reverse("parts_audit:import_workbook")).status_code == 200


@pytest.mark.django_db
def test_orders_csv_formula_neutralization_and_sku_mapping_flow(client, sync_writer_conn):
    editor = _make_staff(
        "pa_csv_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(editor)

    detail_ids = [960001, 960002]
    rows = [
        _make_raw_line(
            960001, order_id=8201, inventory_id=92001, desc="=CMD|' /C calc'!A0",
            raw_price="125.00", qty="1", amount="125.00", total="125.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="+INV-001", days_ago=2,
        ),
        _make_raw_line(
            960002, order_id=8202, inventory_id=92002, desc="INTERNAL QML PART",
            raw_price="99.00", qty="1", amount="99.00", total="99.00",
            vendor_id=3, vendor_name="QML", vendor_inv="QML-1", days_ago=2,
        ),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)

        # CSV export defaults to External only and neutralizes formulas
        csv_resp = client.get(reverse("parts_audit:orders_export_csv"))
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode("utf-8")
        assert "'=CMD|' /C calc'!A0" in csv_text
        assert "'+INV-001" in csv_text
        assert "INTERNAL QML PART" not in csv_text

        # Map SKU via Create & Map
        map_resp = client.post(
            reverse("parts_audit:sku_map"),
            {
                "action": "create_and_map",
                "inventory_id": "92001",
                "last_seen_desc": "=CMD|' /C calc'!A0",
                "platform_code": "TRANSIT",
                "category": "MECH",
                "canonical_name": "Sanitized Part",
                "expected_grade": "AF",
            },
        )
        assert map_resp.status_code == 302
        assert PartsSkuMapping.objects.filter(
            inventory_id=92001, catalog_item__canonical_name="Sanitized Part"
        ).exists()
        assert AuditLog.objects.filter(module="parts_audit", action="CREATE_AND_MAP_SKU").exists()
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_cold_cache_query_budget_all_four_tabs(client, django_assert_max_num_queries, sync_writer_conn):
    staff = _make_staff(
        "pa_perf_staff", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(staff)

    cat = PartsCatalogItem.objects.create(
        platform_code="TRANSIT", category="MECH", canonical_name="Perf Brake Pads"
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat, vendor_id=1, vendor_name="ARM", part_grade="AF", quoted_price=Decimal("45.00")
    )
    PartsAuditException.objects.create(
        order_detail_id=970001,
        order_id=8301,
        effective_date=eastern_today(),
        rule_code="PRICE_BREACH",
        severity="HIGH",
        vendor_id=1,
        vendor_name="ARM",
        platform_code="TRANSIT",
        estimated_variance_usd=Decimal("25.00"),
        total=Decimal("100.00"),
    )
    detail_ids = [970001]
    rows = [
        _make_raw_line(
            970001, order_id=8301, inventory_id=93001, desc="PERF BRAKE PADS",
            raw_price="100.00", qty="1", amount="100.00", total="100.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="P-1", days_ago=2,
        )
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)

        # Tab 1: Exceptions (cold cache <= 10 queries)
        cache.clear()
        with django_assert_max_num_queries(10):
            resp1 = client.get(reverse("parts_audit:dashboard"))
            assert resp1.status_code == 200

        # Tab 2: Buying Guide & Price Master (cold cache <= 10 queries)
        cache.clear()
        with django_assert_max_num_queries(10):
            resp2 = client.get(reverse("parts_audit:buying_guide"))
            assert resp2.status_code == 200

        # Tab 2 with vehicle lookup (cold cache <= 10 queries)
        cache.clear()
        with django_assert_max_num_queries(10):
            resp2b = client.get(reverse("parts_audit:buying_guide"), {"vehicle": "NONEXISTENT999"})
            assert resp2b.status_code == 200

        # Tab 3: Unmapped High-Spend SKUs (cold cache <= 10 queries)
        cache.clear()
        with django_assert_max_num_queries(10):
            resp3 = client.get(reverse("parts_audit:unmapped_skus"))
            assert resp3.status_code == 200

        # Tab 4: Orders Ledger (cold cache <= 10 queries)
        cache.clear()
        with django_assert_max_num_queries(10):
            resp4 = client.get(reverse("parts_audit:orders_ledger"))
            assert resp4.status_code == 200
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)
