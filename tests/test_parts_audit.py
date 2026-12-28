"""Comprehensive tests for Phase 1 — Parts Pricing, Vehicle Fitment & Vendor Audit."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import io
from unittest.mock import patch

import openpyxl
import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.management import call_command
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ADMIN_GROUP_NAME
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.notifications.models import SmtpSettings
from apps.parts_audit.email_services import run_scheduled_parts_audit_digest
from apps.parts_audit.importers import preload_parts_price_workbook
from apps.parts_audit.models import (
    PartsAuditException,
    PartsAuditSettings,
    PartsAutoGuideItem,
    PartsCatalogItem,
    PartsSkuBaseline,
    PartsSkuMapping,
    PartsSkuSuggestion,
    PartsVendorQuote,
)
from apps.parts_audit.services import (
    auto_close_credit_memo_exceptions,
    reconcile_parts_audit_exceptions,
    refresh_parts_auto_guide,
    resolve_effective_platform,
)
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
        # Zero PartsCatalogItem rows — 100% Auto-Generated Order Guide rows!
        PartsAutoGuideItem.objects.create(
            effective_platform="RAV4", vendor_id=1, vendor_name="ARM",
            inventory_id=94901, inventory_desc="RAV4 Gen4 Front Bumper",
            observed_year_min=2016, observed_year_max=2018,
            buy_count_365d=4, spend_365d=Decimal("720.00"),
            baseline_median_price=Decimal("180.00"), last_paid_price=Decimal("180.00"),
            is_stable=True,
        )
        # Stock-routed RAV4 part with NULL observed years MUST stay visible (Guardrail #3)
        PartsAutoGuideItem.objects.create(
            effective_platform="RAV4", vendor_id=2, vendor_name="E&Y",
            inventory_id=94902, inventory_desc="RAV4 Stock-Routed Oil Filter",
            observed_year_min=None, observed_year_max=None,
            buy_count_365d=5, spend_365d=Decimal("100.00"),
            baseline_median_price=Decimal("20.00"), last_paid_price=Decimal("20.00"),
            is_stable=True,
        )
        PartsAutoGuideItem.objects.create(
            effective_platform="RAV4", vendor_id=1, vendor_name="ARM",
            inventory_id=94903, inventory_desc="RAV4 Gen5 Front Bumper",
            observed_year_min=2019, observed_year_max=2024,
            buy_count_365d=4, spend_365d=Decimal("880.00"),
            baseline_median_price=Decimal("220.00"), last_paid_price=Decimal("220.00"),
            is_stable=True,
        )
        PartsAutoGuideItem.objects.create(
            effective_platform="TRANSIT", vendor_id=1, vendor_name="ARM",
            inventory_id=94904, inventory_desc="Transit Brake Rotor",
            observed_year_min=2020, observed_year_max=2023,
            buy_count_365d=6, spend_365d=Decimal("480.00"),
            baseline_median_price=Decimal("80.00"), last_paid_price=Decimal("80.00"),
            is_stable=True,
        )

        # Lookup by Medallion #
        resp = client.get(reverse("parts_audit:buying_guide"), {"q": "7R17"})
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "RAV4 Gen4 Front Bumper" in body
        assert "RAV4 Stock-Routed Oil Filter" in body
        assert "RAV4 Gen5 Front Bumper" not in body
        assert "Transit Brake Rotor" not in body

        # Lookup by VIN last 6
        resp_vin = client.get(reverse("parts_audit:buying_guide"), {"q": "987654"})
        assert resp_vin.status_code == 200
        body_vin = resp_vin.content.decode("utf-8")
        assert "RAV4 Gen4 Front Bumper" in body_vin
        assert "RAV4 Stock-Routed Oil Filter" in body_vin
        assert "RAV4 Gen5 Front Bumper" not in body_vin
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

    guide_item = PartsAutoGuideItem.objects.create(
        effective_platform="TRANSIT", vendor_id=1, vendor_name="ARM",
        inventory_id=777002, inventory_desc="Test Rotor",
        buy_count_365d=3, spend_365d=Decimal("300.00"),
        baseline_median_price=Decimal("100.00"), last_paid_price=Decimal("100.00"),
    )

    # 1. Sandboxed crm_leads_setter -> 403 on ALL parts-audit routes (incl. legacy /unmapped/)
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

    # 2. Sandboxed garage_check_in kiosk -> 403 on ALL parts-audit routes (incl. legacy /unmapped/)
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

    # 3. READ_ONLY parts_audit staff -> 200 on GET (302 on /unmapped/), 403 on ALL POST mutations
    ro_staff = _make_staff(
        "pa_readonly", modules={"parts_audit": StaffModuleAccess.AccessLevel.READ_ONLY}
    )
    client.force_login(ro_staff)
    assert client.get(reverse("parts_audit:dashboard")).status_code == 200
    assert client.get(reverse("parts_audit:buying_guide")).status_code == 200
    unmapped_resp = client.get(reverse("parts_audit:unmapped_skus"))
    assert unmapped_resp.status_code == 302
    assert unmapped_resp["Location"] == reverse("parts_audit:buying_guide")
    assert client.get(reverse("parts_audit:orders_ledger")).status_code == 200

    assert client.post(
        reverse("parts_audit:triage_exception", args=[exc.pk]),
        {"status": "RESOLVED"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:order_guide_override", args=[guide_item.pk]),
        {"action": "set_price_cap", "price_cap": "90.00"},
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

        # Tab 1: Grouped Action Center (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            resp1 = client.get(reverse("parts_audit:dashboard"))
            assert resp1.status_code == 200

        # Tab 1: Raw Lines view (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            resp1_raw = client.get(reverse("parts_audit:dashboard"), {"view": "raw"})
            assert resp1_raw.status_code == 200

        # Tab 2: Auto-Generated Order Guide (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            resp2 = client.get(reverse("parts_audit:buying_guide"))
            assert resp2.status_code == 200

        # Tab 2 with vehicle + keyword lookup (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            resp2b = client.get(reverse("parts_audit:buying_guide"), {"q": "7R99 brake"})
            assert resp2b.status_code == 200

        # Tab 3: Orders Ledger (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            resp3 = client.get(reverse("parts_audit:orders_ledger"))
            assert resp3.status_code == 200
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_auto_price_drift_skips_price_breach_generic_and_honors_accept_new_price(client, sync_writer_conn):
    editor = _make_staff(
        "pa_drift_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(editor)

    # Mapped catalog item with quote $100 (will fire PRICE_BREACH, must NOT double-fire AUTO_PRICE_DRIFT)
    cat_mapped = PartsCatalogItem.objects.create(
        platform_code="RAV4", category="MECH", canonical_name="RAV4 Mapped Alternator"
    )
    PartsVendorQuote.record_quote(
        catalog_item=cat_mapped, vendor_id=1, vendor_name="ARM", part_grade="OE", quoted_price=Decimal("100.00")
    )
    PartsSkuMapping.objects.create(
        inventory_id=94102, catalog_item=cat_mapped, expected_grade="OE", last_seen_desc="RAV4 ALT"
    )
    # Generic blocked SKU (must NOT fire AUTO_PRICE_DRIFT)
    PartsSkuMapping.objects.create(
        inventory_id=94103, catalog_item=None, is_generic_blocked=True, last_seen_desc="GENERIC PART"
    )

    detail_ids = list(range(980001, 980016))
    rows = [
        # 4 clean historical buys (200d..20d ago, excl. last 7d) for UNMAPPED RAV4 SKU 94101 @ ~$100
        _make_raw_line(980001, order_id=9001, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="R1", days_ago=210, make_id=19),
        _make_raw_line(980002, order_id=9002, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="102.00", qty="1", amount="102.00", total="102.00", vendor_id=1, vendor_name="ARM", vendor_inv="R2", days_ago=120, make_id=19),
        _make_raw_line(980003, order_id=9003, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="98.00", qty="1", amount="98.00", total="98.00", vendor_id=1, vendor_name="ARM", vendor_inv="R3", days_ago=60, make_id=19),
        _make_raw_line(980004, order_id=9004, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="R4", days_ago=20, make_id=19),
        # Recent spike on UNMAPPED RAV4 SKU 94101 @ $125 (+25%, +$25 >= $15) -> AUTO_PRICE_DRIFT!
        _make_raw_line(980005, order_id=9005, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="125.00", qty="1", amount="125.00", total="125.00", vendor_id=1, vendor_name="ARM", vendor_inv="R5", days_ago=2, make_id=19),
        # Small spike on 94101 @ $110 (+10% but variance $10 < $15 min) -> NO AUTO_PRICE_DRIFT
        _make_raw_line(980006, order_id=9006, inventory_id=94101, desc="RAV4 WATER PUMP", raw_price="110.00", qty="1", amount="110.00", total="110.00", vendor_id=1, vendor_name="ARM", vendor_inv="R6", days_ago=1, make_id=19),

        # Mapped SKU 94102: 3 prior buys @ $100 + recent spike @ $130 -> PRICE_BREACH ONLY (no double AUTO_PRICE_DRIFT)
        _make_raw_line(980007, order_id=9007, inventory_id=94102, desc="RAV4 ALT", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="A1", days_ago=90, make_id=19),
        _make_raw_line(980008, order_id=9008, inventory_id=94102, desc="RAV4 ALT", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="A2", days_ago=60, make_id=19),
        _make_raw_line(980009, order_id=9009, inventory_id=94102, desc="RAV4 ALT", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="A3", days_ago=30, make_id=19),
        _make_raw_line(980010, order_id=9010, inventory_id=94102, desc="RAV4 ALT", raw_price="130.00", qty="1", amount="130.00", total="130.00", vendor_id=1, vendor_name="ARM", vendor_inv="A4", days_ago=2, make_id=19),

        # Generic-blocked SKU 94103: 3 prior buys @ $100 + spike @ $140 -> NO AUTO_PRICE_DRIFT
        _make_raw_line(980011, order_id=9011, inventory_id=94103, desc="GENERIC PART", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="G1", days_ago=90, make_id=19),
        _make_raw_line(980012, order_id=9012, inventory_id=94103, desc="GENERIC PART", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="G2", days_ago=60, make_id=19),
        _make_raw_line(980013, order_id=9013, inventory_id=94103, desc="GENERIC PART", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="G3", days_ago=30, make_id=19),
        _make_raw_line(980014, order_id=9014, inventory_id=94103, desc="GENERIC PART", raw_price="140.00", qty="1", amount="140.00", total="140.00", vendor_id=1, vendor_name="ARM", vendor_inv="G4", days_ago=2, make_id=19),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        reconcile_parts_audit_exceptions(lookback_days=45)

        # Unmapped RAV4 spike triggers AUTO_PRICE_DRIFT
        exc_drift = PartsAuditException.objects.get(order_detail_id=980005, rule_code="AUTO_PRICE_DRIFT")
        assert exc_drift.expected_price == Decimal("100.00")
        assert exc_drift.actual_unit_price == Decimal("125.00")
        assert exc_drift.estimated_variance_usd == Decimal("25.00")

        # Below $15 min variance does NOT fire
        assert not PartsAuditException.objects.filter(order_detail_id=980006, rule_code="AUTO_PRICE_DRIFT").exists()

        # Mapped line fires PRICE_BREACH only, zero double-counting with AUTO_PRICE_DRIFT
        assert PartsAuditException.objects.filter(order_detail_id=980010, rule_code="PRICE_BREACH").exists()
        assert not PartsAuditException.objects.filter(order_detail_id=980010, rule_code="AUTO_PRICE_DRIFT").exists()

        # Generic-blocked SKU excluded from AUTO_PRICE_DRIFT
        assert not PartsAuditException.objects.filter(order_detail_id=980014, rule_code="AUTO_PRICE_DRIFT").exists()

        # Click "Accept New Price" on grouped card
        resp = client.post(
            reverse("parts_audit:group_triage"),
            {
                "vendor_id": "1",
                "rule_code": "AUTO_PRICE_DRIFT",
                "inventory_id": "94101",
                "cost_bearer": "shop",
                "action": "accept_new_price",
            },
        )
        assert resp.status_code == 302
        exc_drift.refresh_from_db()
        assert exc_drift.status == PartsAuditException.Status.APPROVED_VARIANCE
        guide_row = PartsAutoGuideItem.objects.get(
            effective_platform="RAV4", vendor_id=1, inventory_id=94101
        )
        assert guide_row.approved_price_cap == Decimal("125.00")

        # New order at accepted $125 price must NOT re-alert on next reconciliation
        new_line = _make_raw_line(
            980015, order_id=9015, inventory_id=94101, desc="RAV4 WATER PUMP",
            raw_price="125.00", qty="1", amount="125.00", total="125.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="R7", days_ago=1, make_id=19,
        )
        _insert_parts_lines(sync_writer_conn, [new_line])
        reconcile_parts_audit_exceptions(lookback_days=45)
        assert not PartsAuditException.objects.filter(order_detail_id=980015, rule_code="AUTO_PRICE_DRIFT").exists()
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_credit_memo_auto_closer_exact_fallback_and_one_to_one(sync_writer_conn):
    today = eastern_today()
    # Dispute 1: exact invoice match
    e1 = PartsAuditException.objects.create(
        order_detail_id=981001,
        order_id=9101,
        effective_date=today - timedelta(days=10),
        rule_code="PRICE_BREACH",
        severity="HIGH",
        vendor_id=1,
        vendor_name="ARM",
        vendor_inv="INV-EXACT-1",
        inventory_id=94201,
        total=Decimal("120.00"),
        estimated_variance_usd=Decimal("30.00"),
        status=PartsAuditException.Status.CREDIT_REQUESTED,
    )
    # Dispute 2 (older) & Dispute 3 (newer): same (vendor_id=2, inventory_id=94202), separate CM invoice #
    e2_older = PartsAuditException.objects.create(
        order_detail_id=981002,
        order_id=9102,
        effective_date=today - timedelta(days=15),
        rule_code="AUTO_PRICE_DRIFT",
        severity="MEDIUM",
        vendor_id=2,
        vendor_name="E&Y",
        vendor_inv="EY-ORIG-A",
        inventory_id=94202,
        total=Decimal("100.00"),
        estimated_variance_usd=Decimal("25.00"),
        status=PartsAuditException.Status.CREDIT_REQUESTED,
    )
    e3_newer = PartsAuditException.objects.create(
        order_detail_id=981003,
        order_id=9103,
        effective_date=today - timedelta(days=5),
        rule_code="AUTO_PRICE_DRIFT",
        severity="MEDIUM",
        vendor_id=2,
        vendor_name="E&Y",
        vendor_inv="EY-ORIG-B",
        inventory_id=94202,
        total=Decimal("100.00"),
        estimated_variance_usd=Decimal("25.00"),
        status=PartsAuditException.Status.CREDIT_REQUESTED,
    )
    # Dispute 4: credit memo amount too small ($5 vs $50 variance / $200 total) -> must NOT close
    e4_tiny = PartsAuditException.objects.create(
        order_detail_id=981004,
        order_id=9104,
        effective_date=today - timedelta(days=8),
        rule_code="PRICE_BREACH",
        severity="HIGH",
        vendor_id=4,
        vendor_name="Cronos",
        vendor_inv="CHR-ORIG-4",
        inventory_id=94204,
        total=Decimal("200.00"),
        estimated_variance_usd=Decimal("50.00"),
        status=PartsAuditException.Status.CREDIT_REQUESTED,
    )

    detail_ids = [981101, 981102, 981104]
    credits = [
        # Exact invoice match for e1
        _make_raw_line(
            981101, order_id=9151, inventory_id=94299, desc="CREDIT MEMO",
            raw_price="-30.00", qty="1", amount="-30.00", total="-30.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="inv-exact-1", days_ago=3,
        ),
        # ONE fallback SKU credit (-$22 >= 80% of $25) -> closes ONLY e2_older (1-to-1!)
        _make_raw_line(
            981102, order_id=9152, inventory_id=94202, desc="CREDIT MEMO",
            raw_price="-22.00", qty="1", amount="-22.00", total="-22.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="CM-9999", days_ago=2,
        ),
        # Tiny credit (-$5 < 80% of $50) -> must NOT close e4_tiny
        _make_raw_line(
            981104, order_id=9154, inventory_id=94204, desc="TINY ADJ",
            raw_price="-5.00", qty="1", amount="-5.00", total="-5.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv="CM-TINY", days_ago=2,
        ),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, credits)
        res = auto_close_credit_memo_exceptions()
        assert res["auto_closed_count"] == 2

        e1.refresh_from_db()
        e2_older.refresh_from_db()
        e3_newer.refresh_from_db()
        e4_tiny.refresh_from_db()

        assert e1.status == PartsAuditException.Status.RESOLVED
        assert "Auto-closed: matching vendor credit memo detected in Bekman's" in e1.resolution_note
        assert e2_older.status == PartsAuditException.Status.RESOLVED
        assert "981102" in e2_older.resolution_note
        # 1-to-1 guardrail: e3_newer stays CREDIT_REQUESTED!
        assert e3_newer.status == PartsAuditException.Status.CREDIT_REQUESTED
        # Amount guardrail: e4_tiny stays CREDIT_REQUESTED!
        assert e4_tiny.status == PartsAuditException.Status.CREDIT_REQUESTED
        assert AuditLog.objects.filter(module="parts_audit", action="AUTO_CLOSE_CREDIT_MEMO").count() == 2
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_refresh_parts_auto_guide_stock_routing_polluted_and_price_cap(client, sync_writer_conn):
    """
    100% purchase-driven Order Guide with ZERO PartsCatalogItem rows:
      - Routes STOCK 'NV200 CATALYTIC CONVERTER' -> effective_platform='NV200' via shared resolver,
        and catches AUTO_PRICE_DRIFT on a subsequent STOCK spike (Guardrail #1).
      - Excludes non-part junk (SALES TAX, CORE CHARGE, LABOR).
      - Flags polluted SKUs (max > 2.5x median) and NEVER awards them Lowest Paid (Guardrail #3).
      - Set Price Cap enforces custom cap immediately even when is_stable=False and survives refreshes.
    """
    editor = _make_staff(
        "pa_guide_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(editor)
    assert PartsCatalogItem.objects.count() == 0
    assert resolve_effective_platform("STOCK", "NV200 CATALYTIC CONVERTER") == "NV200"
    assert resolve_effective_platform("STOCK", "BULK TIRE 215/55R17") == "STOCK"
    assert resolve_effective_platform("STOCK", "WIPER BLADE RAV4 / SIENNA") == "STOCK"

    detail_ids = list(range(982001, 982016))
    rows = [
        # 3 clean historical STOCK buys for NV200 Catalytic Converter @ $400 -> routed to NV200!
        _make_raw_line(982001, order_id=9201, inventory_id=94301, desc="NV200 CATALYTIC CONVERTER", raw_price="400.00", qty="1", amount="400.00", total="400.00", vendor_id=1, vendor_name="ARM", vendor_inv="NC1", days_ago=120, vin_id=2671710, make_id=20, vin=""),
        _make_raw_line(982002, order_id=9202, inventory_id=94301, desc="NV200 CATALYTIC CONVERTER", raw_price="405.00", qty="1", amount="405.00", total="405.00", vendor_id=1, vendor_name="ARM", vendor_inv="NC2", days_ago=80, vin_id=2671710, make_id=20, vin=""),
        _make_raw_line(982003, order_id=9203, inventory_id=94301, desc="NV200 CATALYTIC CONVERTER", raw_price="395.00", qty="1", amount="395.00", total="395.00", vendor_id=1, vendor_name="ARM", vendor_inv="NC3", days_ago=40, vin_id=2671710, make_id=20, vin=""),
        # Recent STOCK spike on same NV200 Catalytic Converter @ $480 (+20%, +$80) -> MUST trigger AUTO_PRICE_DRIFT!
        _make_raw_line(982004, order_id=9204, inventory_id=94301, desc="NV200 CATALYTIC CONVERTER", raw_price="480.00", qty="1", amount="480.00", total="480.00", vendor_id=1, vendor_name="ARM", vendor_inv="NC4", days_ago=2, vin_id=2671710, make_id=20, vin=""),

        # Non-part junk lines -> MUST be excluded from PartsAutoGuideItem
        _make_raw_line(982005, order_id=9205, inventory_id=94302, desc="SALES TAX", raw_price="15.00", qty="1", amount="15.00", total="15.00", vendor_id=1, vendor_name="ARM", vendor_inv="J1", days_ago=20, make_id=19),
        _make_raw_line(982006, order_id=9206, inventory_id=94303, desc="CORE CHARGE", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_id=1, vendor_name="ARM", vendor_inv="J2", days_ago=20, make_id=19),

        # Polluted SKU on RAV4 (3 buys: $10, $10, $50 -> max $50 > 2.5 * $10) vs clean competitor @ $20
        _make_raw_line(982007, order_id=9207, inventory_id=94304, desc="RAV4 WIPER BLADE", raw_price="10.00", qty="1", amount="10.00", total="10.00", vendor_id=1, vendor_name="ARM", vendor_inv="P1", days_ago=60, make_id=19, make_year=2021),
        _make_raw_line(982008, order_id=9208, inventory_id=94304, desc="RAV4 WIPER BLADE", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_id=1, vendor_name="ARM", vendor_inv="P2", days_ago=40, make_id=19, make_year=2021),
        _make_raw_line(982009, order_id=9209, inventory_id=94304, desc="RAV4 WIPER BLADE", raw_price="10.00", qty="1", amount="10.00", total="10.00", vendor_id=1, vendor_name="ARM", vendor_inv="P3", days_ago=10, make_id=19, make_year=2021),
        _make_raw_line(982010, order_id=9210, inventory_id=94304, desc="RAV4 WIPER BLADE", raw_price="20.00", qty="1", amount="20.00", total="20.00", vendor_id=2, vendor_name="E&Y", vendor_inv="P4", days_ago=30, make_id=19, make_year=2021),
        _make_raw_line(982011, order_id=9211, inventory_id=94304, desc="RAV4 WIPER BLADE", raw_price="20.00", qty="1", amount="20.00", total="20.00", vendor_id=2, vendor_name="E&Y", vendor_inv="P5", days_ago=15, make_id=19, make_year=2021),

        # Unstable 1-buy SKU (not is_stable) -> custom Set Price Cap enforces drift immediately!
        _make_raw_line(982012, order_id=9212, inventory_id=94305, desc="ESCAPE HYBRID STRUT", raw_price="90.00", qty="1", amount="90.00", total="90.00", vendor_id=4, vendor_name="Cronos", vendor_inv="E1", days_ago=20, make_id=10, make_year=2022),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        reconcile_parts_audit_exceptions(lookback_days=45)

        # Stock-routed NV200 Catalytic Converter landed in NV200 & fired AUTO_PRICE_DRIFT!
        nv_cat = PartsAutoGuideItem.objects.get(
            effective_platform="NV200", vendor_id=1, inventory_id=94301
        )
        assert nv_cat.is_stable is True
        assert nv_cat.baseline_median_price == Decimal("400.00")
        assert PartsAuditException.objects.filter(
            order_detail_id=982004, rule_code="AUTO_PRICE_DRIFT"
        ).exists()

        # Non-part junk excluded
        assert not PartsAutoGuideItem.objects.filter(inventory_id__in=[94302, 94303]).exists()

        # Polluted SKU flagged & never awarded Lowest Paid
        polluted_row = PartsAutoGuideItem.objects.get(
            effective_platform="RAV4", vendor_id=1, inventory_id=94304
        )
        assert polluted_row.is_polluted is True

        # Check Order Guide HTML for polluted warning badge
        resp = client.get(reverse("parts_audit:buying_guide"), {"platform": "RAV4", "q": "WIPER"})
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "Inconsistent Pricing — Verify" in body

        # Set custom Price Cap ($80) on 1-buy ESCAPE strut -> survives refresh & fires drift on $110 order!
        esc_item = PartsAutoGuideItem.objects.get(
            effective_platform="ESCAPE", vendor_id=4, inventory_id=94305
        )
        assert esc_item.is_stable is False
        resp_cap = client.post(
            reverse("parts_audit:order_guide_override", args=[esc_item.pk]),
            {"action": "set_price_cap", "price_cap": "80.00"},
        )
        assert resp_cap.status_code == 302
        esc_item.refresh_from_db()
        assert esc_item.approved_price_cap == Decimal("80.00")

        spike_esc = _make_raw_line(
            982013, order_id=9213, inventory_id=94305, desc="ESCAPE HYBRID STRUT",
            raw_price="110.00", qty="1", amount="110.00", total="110.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv="E2", days_ago=1, make_id=10, make_year=2022,
        )
        _insert_parts_lines(sync_writer_conn, [spike_esc])
        reconcile_parts_audit_exceptions(lookback_days=45)
        esc_item.refresh_from_db()
        assert esc_item.approved_price_cap == Decimal("80.00")  # preserved across refresh!
        assert PartsAuditException.objects.filter(
            order_detail_id=982013, rule_code="AUTO_PRICE_DRIFT"
        ).exists()
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_grouped_action_center_dispute_modal_block_generic_and_rbac(client):
    editor = _make_staff(
        "pa_grp_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    ro = _make_staff(
        "pa_grp_ro", modules={"parts_audit": StaffModuleAccess.AccessLevel.READ_ONLY}
    )
    setter = _make_staff(
        "pa_grp_setter", modules={"crm_leads_setter": StaffModuleAccess.AccessLevel.EDIT}
    )
    kiosk = _make_staff(
        "pa_grp_kiosk", modules={"garage_check_in": StaffModuleAccess.AccessLevel.EDIT}
    )

    # Create 2 open lines in same group
    e1 = PartsAuditException.objects.create(
        order_detail_id=983001, order_id=9301, effective_date=eastern_today(),
        medallion_no="1A32", inventory_id=94401, inventory_desc="KV6Z9H307D FUEL PUMP",
        vendor_inv="EY-501", quantity=Decimal("1"), total=Decimal("250.00"),
        rule_code="PRICE_BREACH", severity="HIGH", vendor_id=2, vendor_name="E&Y",
        platform_code="TRANSIT", estimated_variance_usd=Decimal("50.00"),
        expected_price=Decimal("200.00"), actual_unit_price=Decimal("250.00"),
    )
    e2 = PartsAuditException.objects.create(
        order_detail_id=983002, order_id=9302, effective_date=eastern_today(),
        medallion_no="2B14", inventory_id=94401, inventory_desc="KV6Z9H307D FUEL PUMP",
        vendor_inv="EY-502", quantity=Decimal("1"), total=Decimal("250.00"),
        rule_code="PRICE_BREACH", severity="HIGH", vendor_id=2, vendor_name="E&Y",
        platform_code="TRANSIT", estimated_variance_usd=Decimal("50.00"),
        expected_price=Decimal("200.00"), actual_unit_price=Decimal("250.00"),
    )
    e_fit = PartsAuditException.objects.create(
        order_detail_id=983003, order_id=9303, effective_date=eastern_today(),
        inventory_id=94402, inventory_desc="GENERIC SENSOR",
        vendor_inv="ARM-503", quantity=Decimal("1"), total=Decimal("180.00"),
        rule_code="VIN_FITMENT_MISMATCH", severity="HIGH", vendor_id=1, vendor_name="ARM",
        platform_code="TRANSIT", estimated_variance_usd=Decimal("180.00"),
    )

    # RBAC lockdown on new POST endpoints
    for blocked_user in (ro, setter, kiosk):
        client.force_login(blocked_user)
        assert client.post(
            reverse("parts_audit:group_triage"),
            {"vendor_id": "2", "rule_code": "PRICE_BREACH", "inventory_id": "94401", "action": "request_credit"},
        ).status_code == 403
        assert client.post(
            reverse("parts_audit:approve_high_confidence_suggestions")
        ).status_code == 403
        assert client.post(
            reverse("parts_audit_settings:send_test_digest")
        ).status_code == 403

    # EDIT user: Grouped Action Center Request Credit opens Dispute Summary Modal
    client.force_login(editor)
    resp = client.post(
        reverse("parts_audit:group_triage"),
        {
            "vendor_id": "2",
            "rule_code": "PRICE_BREACH",
            "inventory_id": "94401",
            "cost_bearer": "shop",
            "action": "request_credit",
        },
        follow=True,
    )
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "Vendor Credit Dispute Ready" in body
    assert "EY-501" in body and "EY-502" in body
    assert "$100.00" in body
    e1.refresh_from_db()
    e2.refresh_from_db()
    assert e1.status == PartsAuditException.Status.CREDIT_REQUESTED
    assert e2.status == PartsAuditException.Status.CREDIT_REQUESTED

    # Seed two platform rows for the same (vendor_id=1, inventory_id=94402) to verify Guardrail #2
    ag_p1 = PartsAutoGuideItem.objects.create(
        effective_platform="TRANSIT", vendor_id=1, vendor_name="ARM",
        inventory_id=94402, inventory_desc="GENERIC SENSOR",
        buy_count_365d=3, spend_365d=Decimal("540.00"),
        baseline_median_price=Decimal("180.00"), last_paid_price=Decimal("180.00"),
    )
    ag_p2 = PartsAutoGuideItem.objects.create(
        effective_platform="RAV4", vendor_id=1, vendor_name="ARM",
        inventory_id=94402, inventory_desc="GENERIC SENSOR",
        buy_count_365d=2, spend_365d=Decimal("360.00"),
        baseline_median_price=Decimal("180.00"), last_paid_price=Decimal("180.00"),
    )

    # EDIT user: Hide / Block Polluted SKU hides ALL platform rows for (vendor_id, inventory_id)
    resp_blk = client.post(
        reverse("parts_audit:group_triage"),
        {
            "vendor_id": "1",
            "rule_code": "VIN_FITMENT_MISMATCH",
            "inventory_id": "94402",
            "cost_bearer": "shop",
            "action": "block_generic_sku",
        },
    )
    assert resp_blk.status_code == 302
    ag_p1.refresh_from_db()
    ag_p2.refresh_from_db()
    assert ag_p1.is_hidden is True
    assert ag_p2.is_hidden is True
    assert PartsSkuMapping.objects.filter(inventory_id=94402, is_generic_blocked=True).exists()
    e_fit.refresh_from_db()
    assert e_fit.status == PartsAuditException.Status.RESOLVED


@pytest.mark.django_db
def test_order_guide_lowest_paid_highlight_and_fitment_warning(client, sync_writer_conn):
    staff = _make_staff(
        "pa_smart_buyer", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(staff)

    # Seed RAV4 medallion (0 catalog quotes!)
    with sync_writer_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, status_id, status, owner_id, owner_name
            )
            VALUES (99882, '8R21', 'Y821C', '2T3BFREV0MW112233', '2021', 'TOYOTA', 'RAV4', FALSE, 0, 'ACTIVE', 1, 'Test Owner')
            ON CONFLICT (taxi_id) DO UPDATE SET medallion_no = EXCLUDED.medallion_no, vin = EXCLUDED.vin;
            """
        )
    sync_writer_conn.commit()

    # Seed PartsAutoGuideItem rows: 2 clean vendors ($25 ARM vs $19 E&Y) + 1 hidden SKU + 1 polluted cheap SKU ($5)
    PartsAutoGuideItem.objects.create(
        effective_platform="RAV4", vendor_id=1, vendor_name="ARM",
        inventory_id=94501, inventory_desc="RAV4 HYBRID CABIN FILTER",
        observed_year_min=2019, observed_year_max=2024,
        baseline_median_price=Decimal("24.50"), last_paid_price=Decimal("25.00"),
        is_stable=True, buy_count_365d=8, spend_365d=Decimal("200.00"),
    )
    PartsAutoGuideItem.objects.create(
        effective_platform="RAV4", vendor_id=2, vendor_name="E&Y",
        inventory_id=94501, inventory_desc="RAV4 HYBRID CABIN FILTER",
        observed_year_min=2019, observed_year_max=2024,
        baseline_median_price=Decimal("19.00"), last_paid_price=Decimal("19.00"),
        is_stable=True, buy_count_365d=6, spend_365d=Decimal("114.00"),
    )
    # Polluted $5 row must NOT steal Lowest Paid pill from clean $19 E&Y row (Guardrail #3)
    PartsAutoGuideItem.objects.create(
        effective_platform="RAV4", vendor_id=4, vendor_name="Cronos",
        inventory_id=94501, inventory_desc="RAV4 HYBRID CABIN FILTER",
        observed_year_min=2019, observed_year_max=2024,
        baseline_median_price=Decimal("15.00"), last_paid_price=Decimal("5.00"),
        min_price_365d=Decimal("5.00"), max_price_365d=Decimal("60.00"),
        is_stable=False, is_polluted=True, buy_count_365d=4, spend_365d=Decimal("90.00"),
    )
    # Hidden SKU excluded by default
    PartsAutoGuideItem.objects.create(
        effective_platform="RAV4", vendor_id=1, vendor_name="ARM",
        inventory_id=94503, inventory_desc="HIDDEN JUNK BATTERY",
        baseline_median_price=Decimal("140.00"), last_paid_price=Decimal("140.00"),
        is_hidden=True, buy_count_365d=5, spend_365d=Decimal("700.00"),
    )

    try:
        resp = client.get(reverse("parts_audit:buying_guide"), {"q": "8R21"})
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "RAV4 HYBRID CABIN FILTER" in body
        assert "Lowest Paid" in body
        assert "Inconsistent Pricing — Verify" in body
        assert "HIDDEN JUNK BATTERY" not in body

        # Confirm Lowest Paid was awarded ONLY to clean $19 E&Y row (never to polluted Cronos row!)
        rows = resp.context["guide_rows"]
        lowest_vendors = [r["vendor_name"] for r in rows if r["is_lowest_paid"]]
        assert lowest_vendors == ["E&Y"]

        # Cross-platform keyword warning ("8R21 NV200 bumper" -> RAV4 vehicle + NV200 keyword)
        resp_warn = client.get(reverse("parts_audit:buying_guide"), {"q": "8R21 NV200 bumper"})
        assert resp_warn.status_code == 200
        assert "FITMENT WARNING" in resp_warn.content.decode("utf-8")
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 99882;")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_monday_digest_zero_noise_and_test_send_safety(client):
    admin_user = _make_staff("pa_digest_admin", is_admin=True)
    client.force_login(admin_user)

    smtp = SmtpSettings.get_solo()
    smtp.master_enabled = True
    smtp.from_email = "kosta@qmltaxi.com"
    smtp.set_service_account_json(
        '{"type":"service_account","client_email":"bot@example.iam.gserviceaccount.com","private_key":"FAKE"}'
    )
    smtp.save()

    cfg = PartsAuditSettings.get_solo()
    cfg.weekly_digest_enabled = True
    cfg.weekly_digest_recipients = "exec@qmltaxi.com"
    cfg.weekly_digest_hour_et = 8
    cfg.last_weekly_digest_sent_date = None
    cfg.save()

    # Monday 9:00 AM ET (2026-12-28 is a Monday!)
    monday_9am_et = datetime(2026, 12, 28, 9, 0, tzinfo=EASTERN_TZ)

    # 1. Zero-Noise Rule: 0 open exceptions -> sends 0 emails & marks last_weekly_digest_sent_date
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_silent = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_silent["status"] == "SKIPPED_ZERO_NOISE"
        assert mock_send.call_count == 0
    cfg.refresh_from_db()
    assert cfg.last_weekly_digest_sent_date == date(2026, 12, 28)

    # 2. Guardrail #5: force_test=True NEVER overwrites last_weekly_digest_sent_date
    cfg.last_weekly_digest_sent_date = date(2026, 12, 21)
    cfg.save()
    PartsAuditException.objects.create(
        order_detail_id=984001, order_id=9401, effective_date=date(2026, 12, 27),
        inventory_id=94601, inventory_desc="TRANSIT PUMP",
        rule_code="AUTO_PRICE_DRIFT", severity="HIGH", vendor_id=1, vendor_name="ARM",
        platform_code="TRANSIT", estimated_variance_usd=Decimal("75.00"),
        expected_price=Decimal("100.00"), actual_unit_price=Decimal("175.00"),
        total=Decimal("175.00"),
    )
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api", return_value=200) as mock_send:
        resp_test = client.post(reverse("parts_audit_settings:send_test_digest"))
        assert resp_test.status_code == 302
        assert mock_send.call_count == 1
    cfg.refresh_from_db()
    assert cfg.last_weekly_digest_sent_date == date(2026, 12, 21)  # untouched!

    # 3. Scheduled Monday run fires ONCE when open leaks exist, then idempotently skips same day
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api", return_value=200) as mock_send:
        res_sent = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_sent["status"] == "SENT"
        assert mock_send.call_count == 1

        res_dup = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_dup["status"] == "SKIPPED"
        assert mock_send.call_count == 1

    # 4. Guardrail #5: SmtpSettings.master_enabled=False skips cleanly without raising
    smtp.master_enabled = False
    smtp.save()
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_disabled = run_scheduled_parts_audit_digest(force_test=True, now=monday_9am_et)
        assert res_disabled["status"] == "SKIPPED"
        assert mock_send.call_count == 0

