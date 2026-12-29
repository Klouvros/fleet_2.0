"""Tests for Parts Price Lookup & Reliable Vendor Price Drift (`apps/parts_audit/`)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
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
    PartsCatalogItem,
    PartsSkuBaseline,
    PartsSkuMapping,
    PartsVendorQuote,
)
from apps.parts_audit.services import (
    auto_close_credit_memo_exceptions,
    query_sku_price_movement_timeline,
    reconcile_parts_audit_exceptions,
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
    """Create an in-memory workbook matching the verified Parts & Price.xlsx 2-row layout."""
    wb = openpyxl.Workbook()

    ws_mech = wb.active
    ws_mech.title = "MECHANICAL"
    ws_mech.cell(1, 4, "ORIGINAL PARTS")
    ws_mech.cell(1, 10, "AFTERMARKET PARTS")
    headers_mech = [
        "MODEL", "TYPE", "MECHANICAL PART",
        "ARM", "%", "EY", "%", "CHR", "%",
        "ARM", "%", "EY", "%", "CHR", "%",
        "", "MIN OE", "MIN AF",
    ]
    for idx, val in enumerate(headers_mech, start=1):
        ws_mech.cell(2, idx, val)

    ws_mech.append([
        "TRANSIT", "MECH", "FRONT BRAKE PADS",
        85.00, 0, 82.50, -0.03, None, 0,
        0, 0, 48.00, 0, 52.00, 0.08,
        "", 0, 48.00,
    ])
    ws_mech.append([
        "TRANSIT", "MECH", "MOUNTING ASY",
        110.00, 0, None, 0, None, 0,
        65.00, 0, 62.00, 0, None, 0,
        "", 110.00, 62.00,
    ])
    ws_mech.append([
        "TRANSIT", "MECH", "MOUNTING ASY",
        140.00, 0, 135.00, 0, None, 0,
        None, 0, 95.00, 0, None, 0,
        "", 135.00, 95.00,
    ])
    ws_mech.append([
        "NV200", "MECH", "WHEEL HUB BEARING",
        70.00, 0, 75.00, 0, None, 0,
        90.00, 0, 95.00, 0, None, 0,
        "", 70.00, 90.00,
    ])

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

    call_command("import_parts_price_workbook", str(xlsx_path), "--dry-run")
    assert PartsCatalogItem.objects.count() == 0

    call_command("import_parts_price_workbook", str(xlsx_path))
    assert PartsCatalogItem.objects.count() == 6
    assert PartsCatalogItem.objects.filter(
        platform_code="TRANSIT", category="MECH", canonical_name="MOUNTING ASY (#2)"
    ).exists()
    assert not PartsVendorQuote.objects.filter(quoted_price__lte=Decimal("0.00")).exists()

    res2 = preload_parts_price_workbook(xlsx_path, dry_run=False)
    assert res2["counts"]["catalog_created"] == 0
    assert res2["counts"]["quotes_created"] == 0
    assert PartsVendorQuote.objects.filter(is_current=True).count() == 23


@pytest.mark.django_db
def test_non_drift_rules_retired_and_stale_open_rows_auto_cleared(sync_writer_conn):
    """
    Confirm all 7 non-drift rules (PRICE_BREACH, WRONG_VENDOR, VIN_FITMENT_MISMATCH,
    SKU_POLLUTION_TYPO, STOCK_DUMP, DUPLICATE_INVOICE, WARRANTY_REPEAT) produce ZERO
    new exceptions, and any pre-existing OPEN non-drift row is auto-cleared.
    """
    # Seed a stale pre-existing OPEN STOCK_DUMP exception
    stale = PartsAuditException.objects.create(
        order_detail_id=951099,
        order_id=8199,
        effective_date=eastern_today() - timedelta(days=3),
        rule_code="STOCK_DUMP",
        severity="HIGH",
        vendor_id=1,
        vendor_name="ARM",
        platform_code="STOCK",
        total=Decimal("400.00"),
        estimated_variance_usd=Decimal("400.00"),
        status=PartsAuditException.Status.OPEN,
    )

    detail_ids = list(range(951001, 951008))
    rows = [
        # Would previously have tripped STOCK_DUMP ($500 on STOCK from ARM)
        _make_raw_line(
            951001, order_id=8101, inventory_id=91101, desc="ASSORTED PARTS",
            raw_price="500.00", qty="1", amount="500.00", total="500.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-SD-1", days_ago=3,
            vin_id=2671710, make_id=20, vin="",
        ),
        # Would previously have tripped VIN_FITMENT_MISMATCH (NV BUMPER on TRANSIT)
        _make_raw_line(
            951002, order_id=8102, inventory_id=91102, desc="NV BUMPER COVER",
            raw_price="180.00", qty="1", amount="180.00", total="180.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="EY-FIT-1", days_ago=3,
            make_id=11, make_year=2022,
        ),
        # Would previously have tripped SKU_POLLUTION_TYPO (qty > 50 & price*qty != amount)
        _make_raw_line(
            951003, order_id=8103, inventory_id=91103, desc="ALTERNATOR ASSY",
            raw_price="200.00", qty="1240273", amount="200.00", total="200.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="ARM-TYPO-1", days_ago=3, make_id=11,
        ),
        # Would previously have tripped DUPLICATE_INVOICE & WARRANTY_REPEAT
        _make_raw_line(
            951004, order_id=8104, inventory_id=91104, desc="STARTER MOTOR",
            raw_price="190.00", qty="1", amount="190.00", total="190.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv="CHR-DUP-1", days_ago=6, vin_id=5021, make_id=11,
        ),
        _make_raw_line(
            951005, order_id=8105, inventory_id=91104, desc="STARTER MOTOR",
            raw_price="190.00", qty="1", amount="190.00", total="190.00",
            vendor_id=4, vendor_name="Cronos", vendor_inv="CHR-DUP-1", days_ago=2, vin_id=5021, make_id=11,
        ),
        # Internal QML line -> always excluded
        _make_raw_line(
            951006, order_id=8106, inventory_id=91105, desc="INTERNAL PART",
            raw_price="900.00", qty="1", amount="900.00", total="900.00",
            vendor_id=3, vendor_name="QML", vendor_inv="QML-1", days_ago=2, make_id=20,
        ),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        res = reconcile_parts_audit_exceptions()
        assert res["skipped"] is False
        assert res["created_count"] == 0

        # Zero non-drift exceptions created, and stale STOCK_DUMP auto-cleared!
        assert not PartsAuditException.objects.filter(
            status=PartsAuditException.Status.OPEN
        ).exclude(rule_code=PartsAuditException.RuleCode.AUTO_PRICE_DRIFT).exists()
        stale.refresh_from_db()
        assert stale.status == PartsAuditException.Status.RESOLVED
        assert "non-drift audit rules retired" in stale.resolution_note
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_reliable_price_drift_four_gates_anti_junk_reversion_and_accept(client, sync_writer_conn):
    """
    Verify reliable `(vendor_id, inventory_id)` AUTO_PRICE_DRIFT engine:
      - Sustained hike ($315 -> $375, +19%) across TRANSIT + STOCK does NOT fragment baseline.
      - Ignores arithmetic typos (`raw_price * qty != subtotal`), `qty > 50`, `> 2.2x` bundle
        outliers (and keeps `last_paid_price` clean!), volatile `IQR >= 0.20`, `< $5` unit diff,
        `< $15` total overpay, and spikes that reverted on the latest clean invoice.
      - Reverted open drift auto-clears on next reconciliation.
      - `Accept` sets `approved_unit_price`, displays `Steady` in Price Lookup, and stops re-alerting.
    """
    editor = _make_staff(
        "pa_drift_v4_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(editor)

    # Confirm default threshold is 8.00%
    cfg = PartsAuditSettings.get_solo()
    assert cfg.auto_drift_pct == Decimal("8.00")
    assert cfg.drift_window_days == 90
    assert cfg.auto_drift_min_unit_diff_usd == Decimal("5.00")
    assert cfg.drift_max_multiplier == Decimal("2.20")

    detail_ids = list(range(980101, 980135))
    rows = [
        # --- SKU 94101 (ARM): Sustained hike $315 -> $375 across TRANSIT + STOCK (unfragmented!) ---
        # Prior 365d window (days 100..250 ago): 4 buys @ $315 (2 on TRANSIT, 2 on STOCK)
        _make_raw_line(980101, order_id=9101, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=1, vendor_name="ARM", vendor_inv="A1", days_ago=250, make_id=11, make_year=2021),
        _make_raw_line(980102, order_id=9102, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=1, vendor_name="ARM", vendor_inv="A2", days_ago=200, make_id=20, vin_id=2671710, vin=""),
        _make_raw_line(980103, order_id=9103, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=1, vendor_name="ARM", vendor_inv="A3", days_ago=150, make_id=11, make_year=2022),
        _make_raw_line(980104, order_id=9104, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=1, vendor_name="ARM", vendor_inv="A4", days_ago=110, make_id=20, vin_id=2671710, vin=""),
        # Recent 90d window: 2 clean buys @ $375 (+19.0%, +$60/ea, $120 total) + 1 typo + 1 extreme 3x bundle!
        _make_raw_line(980105, order_id=9105, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="375.00", qty="1", amount="375.00", total="375.00", vendor_id=1, vendor_name="ARM", vendor_inv="A5", days_ago=25, make_id=11, make_year=2022),
        _make_raw_line(980106, order_id=9106, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="375.00", qty="1", amount="375.00", total="375.00", vendor_id=1, vendor_name="ARM", vendor_inv="A6", days_ago=5, make_id=11, make_year=2022),
        # Arithmetic typo (raw_price 375 * qty 2 != amount 999) -> MUST be ignored!
        _make_raw_line(980107, order_id=9107, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="375.00", qty="2", amount="999.00", total="999.00", vendor_id=1, vendor_name="ARM", vendor_inv="A-TYPO", days_ago=2, make_id=11),
        # Extreme > 2.2x bundle ($950 > 2.2 * $315 = $693) -> MUST NOT pollute last_paid_price or alert!
        _make_raw_line(980108, order_id=9108, inventory_id=94101, desc="TRANSIT ALTERNATOR", raw_price="950.00", qty="1", amount="950.00", total="950.00", vendor_id=1, vendor_name="ARM", vendor_inv="A-OUTLIER", days_ago=1, make_id=11),

        # --- SKU 94102 (E&Y): Volatile prior history (IQR >= 0.20: $50, $80, $110) -> NO drift! ---
        _make_raw_line(980110, order_id=9110, inventory_id=94102, desc="RAV4 MISC BRACKET", raw_price="50.00", qty="1", amount="50.00", total="50.00", vendor_id=2, vendor_name="E&Y", vendor_inv="V1", days_ago=200, make_id=19),
        _make_raw_line(980111, order_id=9111, inventory_id=94102, desc="RAV4 MISC BRACKET", raw_price="80.00", qty="1", amount="80.00", total="80.00", vendor_id=2, vendor_name="E&Y", vendor_inv="V2", days_ago=160, make_id=19),
        _make_raw_line(980112, order_id=9112, inventory_id=94102, desc="RAV4 MISC BRACKET", raw_price="110.00", qty="1", amount="110.00", total="110.00", vendor_id=2, vendor_name="E&Y", vendor_inv="V3", days_ago=120, make_id=19),
        _make_raw_line(980113, order_id=9113, inventory_id=94102, desc="RAV4 MISC BRACKET", raw_price="120.00", qty="1", amount="120.00", total="120.00", vendor_id=2, vendor_name="E&Y", vendor_inv="V4", days_ago=10, make_id=19),

        # --- SKU 94103 (ARM): Reverted spike ($100 prior -> $130 20d ago, back to $100 3d ago) -> NO drift! ---
        _make_raw_line(980115, order_id=9115, inventory_id=94103, desc="ESCAPE BRAKE ROTOR", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="RV1", days_ago=200, make_id=10),
        _make_raw_line(980116, order_id=9116, inventory_id=94103, desc="ESCAPE BRAKE ROTOR", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="RV2", days_ago=160, make_id=10),
        _make_raw_line(980117, order_id=9117, inventory_id=94103, desc="ESCAPE BRAKE ROTOR", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="RV3", days_ago=120, make_id=10),
        _make_raw_line(980118, order_id=9118, inventory_id=94103, desc="ESCAPE BRAKE ROTOR", raw_price="130.00", qty="2", amount="260.00", total="260.00", vendor_id=1, vendor_name="ARM", vendor_inv="RV4", days_ago=20, make_id=10),
        _make_raw_line(980119, order_id=9119, inventory_id=94103, desc="ESCAPE BRAKE ROTOR", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=1, vendor_name="ARM", vendor_inv="RV5", days_ago=3, make_id=10),

        # --- SKU 94104 (Cronos): Small unit diff ($10 -> $12, +20% but +$2 < $5 min unit diff) -> NO drift! ---
        _make_raw_line(980120, order_id=9120, inventory_id=94104, desc="NV200 DRAIN PLUG", raw_price="10.00", qty="1", amount="10.00", total="10.00", vendor_id=4, vendor_name="Cronos", vendor_inv="DP1", days_ago=200, make_id=5),
        _make_raw_line(980121, order_id=9121, inventory_id=94104, desc="NV200 DRAIN PLUG", raw_price="10.00", qty="1", amount="10.00", total="10.00", vendor_id=4, vendor_name="Cronos", vendor_inv="DP2", days_ago=160, make_id=5),
        _make_raw_line(980122, order_id=9122, inventory_id=94104, desc="NV200 DRAIN PLUG", raw_price="10.00", qty="1", amount="10.00", total="10.00", vendor_id=4, vendor_name="Cronos", vendor_inv="DP3", days_ago=120, make_id=5),
        _make_raw_line(980123, order_id=9123, inventory_id=94104, desc="NV200 DRAIN PLUG", raw_price="12.00", qty="10", amount="120.00", total="120.00", vendor_id=4, vendor_name="Cronos", vendor_inv="DP4", days_ago=5, make_id=5),

        # --- SKU 94105 (E&Y): Sustained hike $100 -> $120 that will later REVERT and auto-clear! ---
        _make_raw_line(980125, order_id=9125, inventory_id=94105, desc="SIENNA SWAY LINK", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=2, vendor_name="E&Y", vendor_inv="SL1", days_ago=200, make_id=9),
        _make_raw_line(980126, order_id=9126, inventory_id=94105, desc="SIENNA SWAY LINK", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=2, vendor_name="E&Y", vendor_inv="SL2", days_ago=160, make_id=9),
        _make_raw_line(980127, order_id=9127, inventory_id=94105, desc="SIENNA SWAY LINK", raw_price="100.00", qty="1", amount="100.00", total="100.00", vendor_id=2, vendor_name="E&Y", vendor_inv="SL3", days_ago=120, make_id=9),
        _make_raw_line(980128, order_id=9128, inventory_id=94105, desc="SIENNA SWAY LINK", raw_price="120.00", qty="1", amount="120.00", total="120.00", vendor_id=2, vendor_name="E&Y", vendor_inv="SL4", days_ago=10, make_id=9),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        res = reconcile_parts_audit_exceptions()
        assert res["skipped"] is False

        # SKU 94101: clean baseline $315, clean last_paid $375 (NOT $950 outlier!), 2 open drift lines
        base_alt = PartsSkuBaseline.objects.get(vendor_id=1, inventory_id=94101)
        assert base_alt.is_stable is True
        assert base_alt.clean_median_price == Decimal("315.00")
        assert base_alt.recent_median_price == Decimal("375.00")
        assert base_alt.last_paid_price == Decimal("375.00")  # Guardrail #4: $950 outlier excluded!
        assert base_alt.primary_platform == "TRANSIT"
        assert set(base_alt.observed_platforms.split(",")) == {"TRANSIT"}  # STOCK "TRANSIT ALTERNATOR" resolved to TRANSIT!
        assert PartsAuditException.objects.filter(
            vendor_id=1, inventory_id=94101, rule_code="AUTO_PRICE_DRIFT", status="OPEN"
        ).count() == 2
        assert not PartsAuditException.objects.filter(order_detail_id__in=[980107, 980108]).exists()

        # Volatile, reverted, and < $5 unit diff SKUs produced ZERO drift exceptions
        assert not PartsAuditException.objects.filter(inventory_id__in=[94102, 94103, 94104]).exists()

        # SKU 94105 initially fires drift -> then a newer clean invoice reverts to $100 -> auto-clears!
        assert PartsAuditException.objects.filter(
            order_detail_id=980128, rule_code="AUTO_PRICE_DRIFT", status="OPEN"
        ).exists()
        revert_line = _make_raw_line(
            980129, order_id=9129, inventory_id=94105, desc="SIENNA SWAY LINK",
            raw_price="100.00", qty="1", amount="100.00", total="100.00",
            vendor_id=2, vendor_name="E&Y", vendor_inv="SL5", days_ago=1, make_id=9,
        )
        _insert_parts_lines(sync_writer_conn, [revert_line])
        reconcile_parts_audit_exceptions()
        exc_sl = PartsAuditException.objects.get(order_detail_id=980128, rule_code="AUTO_PRICE_DRIFT")
        assert exc_sl.status == PartsAuditException.Status.RESOLVED
        assert "reverted to baseline" in exc_sl.resolution_note

        # Accept New Price on SKU 94101 -> updates approved_unit_price to $375, shows Steady in Price Lookup!
        resp_acc = client.post(
            reverse("parts_audit:group_triage"),
            {
                "vendor_id": "1",
                "rule_code": "AUTO_PRICE_DRIFT",
                "inventory_id": "94101",
                "cost_bearer": "all",
                "action": "accept_new_price",
            },
        )
        assert resp_acc.status_code == 302
        base_alt.refresh_from_db()
        assert base_alt.approved_unit_price == Decimal("375.00")
        assert PartsAuditException.objects.filter(
            vendor_id=1, inventory_id=94101, status=PartsAuditException.Status.APPROVED_VARIANCE
        ).count() == 2

        # Price Lookup compares Current Price ($375) vs approved_unit_price ($375) -> displays Steady!
        resp_lookup = client.get(reverse("parts_audit:dashboard"), {"q": "TRANSIT ALTERNATOR"})
        assert resp_lookup.status_code == 200
        rows_ctx = resp_lookup.context["lookup_rows"]
        assert len(rows_ctx) == 1
        assert rows_ctx[0]["movement_state"] == "steady"
        assert "Steady" in resp_lookup.content.decode("utf-8")

        # Subsequent buy at accepted $375 does NOT re-alert
        next_buy = _make_raw_line(
            980130, order_id=9130, inventory_id=94101, desc="TRANSIT ALTERNATOR",
            raw_price="375.00", qty="1", amount="375.00", total="375.00",
            vendor_id=1, vendor_name="ARM", vendor_inv="A7", days_ago=0, make_id=11,
        )
        _insert_parts_lines(sync_writer_conn, [next_buy])
        reconcile_parts_audit_exceptions()
        assert not PartsAuditException.objects.filter(order_detail_id=980130).exists()
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_collapsed_price_movement_timeline_and_query_budget(
    client, django_assert_max_num_queries, sync_writer_conn
):
    """
    Verify GET /ops/parts-audit/sku/<vid>/<inv>/history/:
      - Collapses consecutive identical-price purchases into distinct price steps (newest first).
      - Excludes arithmetic typos and > 2.2x extreme outliers.
      - Runs in <= 4 SQL queries total for non-superuser staff.
    """
    staff = _make_staff(
        "pa_timeline_staff", modules={"parts_audit": StaffModuleAccess.AccessLevel.READ_ONLY}
    )
    client.force_login(staff)

    detail_ids = list(range(985001, 985016))
    rows = [
        # Tier 1 (oldest): 4 buys @ $315.00
        _make_raw_line(985001, order_id=9501, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-1", days_ago=240),
        _make_raw_line(985002, order_id=9502, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-2", days_ago=210),
        _make_raw_line(985003, order_id=9503, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-3", days_ago=180),
        _make_raw_line(985004, order_id=9504, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="315.00", qty="1", amount="315.00", total="315.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-4", days_ago=150),
        # Tier 2: 2 buys @ $350.00 (+$35 / +11.1%)
        _make_raw_line(985005, order_id=9505, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="350.00", qty="1", amount="350.00", total="350.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-5", days_ago=80),
        _make_raw_line(985006, order_id=9506, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="350.00", qty="1", amount="350.00", total="350.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-6", days_ago=60),
        # Tier 3 (latest): 3 buys @ $375.00 (+$25 / +7.1%)
        _make_raw_line(985007, order_id=9507, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="375.00", qty="1", amount="375.00", total="375.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-7", days_ago=20),
        _make_raw_line(985008, order_id=9508, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="375.00", qty="1", amount="375.00", total="375.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-8", days_ago=10),
        _make_raw_line(985009, order_id=9509, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="375.00", qty="1", amount="375.00", total="375.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-9", days_ago=3),
        # Noise that MUST be filtered out: arithmetic typo + > 2.2x extreme outlier ($900)
        _make_raw_line(985010, order_id=9510, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="375.00", qty="2", amount="1200.00", total="1200.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-TYPO", days_ago=2),
        _make_raw_line(985011, order_id=9511, inventory_id=94701, desc="TRANSIT FUEL PUMP", raw_price="900.00", qty="1", amount="900.00", total="900.00", vendor_id=2, vendor_name="E&Y", vendor_inv="FP-OUT", days_ago=1),
    ]

    try:
        _insert_parts_lines(sync_writer_conn, rows)
        reconcile_parts_audit_exceptions()

        tl = query_sku_price_movement_timeline(2, 94701)
        steps = tl["steps"]
        assert len(steps) == 3
        # Newest tier first: $375.00 (3 buys, latest FP-9, +$25.00 / +7.1%)
        assert steps[0]["unit_price"] == Decimal("375.00")
        assert steps[0]["buy_count"] == 3
        assert steps[0]["change_usd"] == Decimal("25.00")
        assert steps[0]["latest_inv_label"] == "FP-9"
        # Middle tier: $350.00 (2 buys, +$35.00)
        assert steps[1]["unit_price"] == Decimal("350.00")
        assert steps[1]["buy_count"] == 2
        assert steps[1]["change_usd"] == Decimal("35.00")
        # Oldest tier: $315.00 (4 buys, initial)
        assert steps[2]["unit_price"] == Decimal("315.00")
        assert steps[2]["buy_count"] == 4
        assert steps[2]["direction"] == "initial"

        # Timeline CTE itself runs in strictly 1 SQL query cold-cache; HTTP GET <= 5 cold / <= 4 warm
        cache.clear()
        with django_assert_max_num_queries(1):
            tl_fresh = query_sku_price_movement_timeline(2, 94701)
            assert len(tl_fresh["steps"]) == 3

        url = reverse("parts_audit:sku_history", args=[2, 94701])
        with django_assert_max_num_queries(4):
            resp = client.get(url)
            assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "$375.00" in body
        assert "FP-9" in body
        assert "FP-TYPO" not in body
        assert "$900.00" not in body
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_price_lookup_medallion_vin_fitment_and_clean_two_tab_nav(client, sync_writer_conn):
    staff = _make_staff("pa_buyer_v4", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT})
    client.force_login(staff)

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
        PartsSkuBaseline.objects.create(
            vendor_id=1, vendor_name="ARM", inventory_id=94901,
            inventory_desc="RAV4 Gen4 Front Bumper",
            primary_platform="RAV4", observed_platforms="RAV4",
            observed_year_min=2016, observed_year_max=2018,
            clean_median_price=Decimal("180.00"), last_paid_price=Decimal("180.00"),
            buy_count=4, buy_count_12m=4, spend_12m=Decimal("720.00"), is_stable=True,
        )
        # Stock-routed NULL-year RAV4 part MUST stay visible
        PartsSkuBaseline.objects.create(
            vendor_id=2, vendor_name="E&Y", inventory_id=94902,
            inventory_desc="RAV4 Stock-Routed Oil Filter",
            primary_platform="RAV4", observed_platforms="RAV4,STOCK",
            observed_year_min=None, observed_year_max=None,
            clean_median_price=Decimal("20.00"), last_paid_price=Decimal("20.00"),
            buy_count=5, buy_count_12m=5, spend_12m=Decimal("100.00"), is_stable=True,
        )
        # Gen5 RAV4 excluded for 2017 medallion
        PartsSkuBaseline.objects.create(
            vendor_id=1, vendor_name="ARM", inventory_id=94903,
            inventory_desc="RAV4 Gen5 Front Bumper",
            primary_platform="RAV4", observed_platforms="RAV4",
            observed_year_min=2019, observed_year_max=2024,
            clean_median_price=Decimal("220.00"), last_paid_price=Decimal("220.00"),
            buy_count=4, buy_count_12m=4, spend_12m=Decimal("880.00"), is_stable=True,
        )
        # Different platform excluded
        PartsSkuBaseline.objects.create(
            vendor_id=1, vendor_name="ARM", inventory_id=94904,
            inventory_desc="Transit Brake Rotor",
            primary_platform="TRANSIT", observed_platforms="TRANSIT",
            observed_year_min=2020, observed_year_max=2023,
            clean_median_price=Decimal("80.00"), last_paid_price=Decimal("80.00"),
            buy_count=6, buy_count_12m=6, spend_12m=Decimal("480.00"), is_stable=True,
        )

        # Default landing tab /ops/parts-audit/ is Price Lookup with 2-tab nav (no Orders Ledger!)
        resp = client.get(reverse("parts_audit:dashboard"), {"q": "7R17"})
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "Price Lookup" in body
        assert "Price Drift" in body
        assert "Orders Ledger" not in body
        assert "RAV4 Gen4 Front Bumper" in body
        assert "RAV4 Stock-Routed Oil Filter" in body
        assert "RAV4 Gen5 Front Bumper" not in body
        assert "Transit Brake Rotor" not in body

        # VIN last-6 lookup
        resp_vin = client.get(reverse("parts_audit:dashboard"), {"q": "987654"})
        assert resp_vin.status_code == 200
        assert "RAV4 Gen4 Front Bumper" in resp_vin.content.decode("utf-8")

        # Cross-platform keyword triggers Fitment Warning
        resp_warn = client.get(reverse("parts_audit:dashboard"), {"q": "7R17 NV200 bumper"})
        assert resp_warn.status_code == 200
        assert "Fitment Warning" in resp_warn.content.decode("utf-8")

        # Set Price Cap via baseline_override_view
        b_item = PartsSkuBaseline.objects.get(inventory_id=94901)
        resp_cap = client.post(
            reverse("parts_audit:baseline_override", args=[b_item.pk]),
            {"action": "set_price_cap", "price_cap": "185.00"},
        )
        assert resp_cap.status_code == 302
        b_item.refresh_from_db()
        assert b_item.approved_unit_price == Decimal("185.00")
        assert AuditLog.objects.filter(module="parts_audit", action="SET_SKU_PRICE_CAP").exists()
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 99881;")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_price_drift_tab_dispute_modal_and_credit_memo_auto_closer(client, sync_writer_conn):
    editor = _make_staff(
        "pa_drift_tab_editor", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(editor)

    today = eastern_today()
    e1 = PartsAuditException.objects.create(
        order_detail_id=983101, order_id=9301, effective_date=today - timedelta(days=10),
        medallion_no="1A32", inventory_id=94401, inventory_desc="KV6Z9H307D FUEL PUMP",
        vendor_inv="EY-501", quantity=Decimal("1"), total=Decimal("250.00"),
        rule_code="AUTO_PRICE_DRIFT", severity="HIGH", vendor_id=2, vendor_name="E&Y",
        platform_code="TRANSIT", is_driver_charged=True,
        estimated_variance_usd=Decimal("50.00"),
        expected_price=Decimal("200.00"), actual_unit_price=Decimal("250.00"),
    )
    e2 = PartsAuditException.objects.create(
        order_detail_id=983102, order_id=9302, effective_date=today - timedelta(days=4),
        medallion_no="2B14", inventory_id=94401, inventory_desc="KV6Z9H307D FUEL PUMP",
        vendor_inv="EY-502", quantity=Decimal("1"), total=Decimal("250.00"),
        rule_code="AUTO_PRICE_DRIFT", severity="HIGH", vendor_id=2, vendor_name="E&Y",
        platform_code="TRANSIT", is_driver_charged=False,
        estimated_variance_usd=Decimal("50.00"),
        expected_price=Decimal("200.00"), actual_unit_price=Decimal("250.00"),
    )

    # Price Drift tab defaults to All Costs (both lines included, $100 overpay, 0 non-drift pills)
    resp_drift = client.get(reverse("parts_audit:drift"))
    assert resp_drift.status_code == 200
    body = resp_drift.content.decode("utf-8")
    assert "KV6Z9H307D FUEL PUMP" in body
    assert "$100.00" in body
    assert "Stock Dump" not in body
    assert "Raw Lines" not in body

    # Request Credit marks group CREDIT_REQUESTED & opens Dispute Summary Modal
    resp_cr = client.post(
        reverse("parts_audit:group_triage"),
        {
            "vendor_id": "2",
            "rule_code": "AUTO_PRICE_DRIFT",
            "inventory_id": "94401",
            "cost_bearer": "all",
            "action": "request_credit",
        },
        follow=True,
    )
    assert resp_cr.status_code == 200
    cr_body = resp_cr.content.decode("utf-8")
    assert "Vendor Credit Dispute Summary Ready" in cr_body
    assert "EY-501" in cr_body and "EY-502" in cr_body
    e1.refresh_from_db()
    e2.refresh_from_db()
    assert e1.status == PartsAuditException.Status.CREDIT_REQUESTED
    assert e2.status == PartsAuditException.Status.CREDIT_REQUESTED

    # 1-to-1 Bekman's negative credit memo auto-closes ONLY ONE matching exception (e1)
    detail_ids = [983199]
    credit_row = _make_raw_line(
        983199, order_id=9399, inventory_id=94401, desc="CREDIT MEMO",
        raw_price="-45.00", qty="1", amount="-45.00", total="-45.00",
        vendor_id=2, vendor_name="E&Y", vendor_inv="CM-777", days_ago=1,
    )
    try:
        _insert_parts_lines(sync_writer_conn, [credit_row])
        cm_res = auto_close_credit_memo_exceptions()
        assert cm_res["auto_closed_count"] == 1
        e1.refresh_from_db()
        e2.refresh_from_db()
        assert e1.status == PartsAuditException.Status.RESOLVED
        assert e2.status == PartsAuditException.Status.CREDIT_REQUESTED
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_rbac_lockdown_redirects_and_readonly_write_guard(client):
    base = PartsSkuBaseline.objects.create(
        vendor_id=1, vendor_name="ARM", inventory_id=777002,
        inventory_desc="Test Rotor", primary_platform="TRANSIT",
        observed_platforms="TRANSIT", clean_median_price=Decimal("100.00"),
        last_paid_price=Decimal("100.00"), buy_count_12m=3, spend_12m=Decimal("300.00"),
    )
    exc = PartsAuditException.objects.create(
        order_detail_id=777001, order_id=7001, rule_code="AUTO_PRICE_DRIFT",
        severity="MEDIUM", vendor_id=1, vendor_name="ARM", inventory_id=777002,
        platform_code="TRANSIT", total=Decimal("130.00"), estimated_variance_usd=Decimal("30.00"),
    )

    # 1. Sandboxed crm_leads_setter & garage_check_in kiosk -> 403 on ALL routes
    setter = _make_staff("pa_setter_v4", modules={"crm_leads_setter": StaffModuleAccess.AccessLevel.EDIT})
    kiosk = _make_staff("pa_kiosk_v4", modules={"garage_check_in": StaffModuleAccess.AccessLevel.EDIT})
    all_get_urls = (
        reverse("parts_audit:dashboard"),
        reverse("parts_audit:drift"),
        reverse("parts_audit:sku_history", args=[1, 777002]),
        reverse("parts_audit:orders_ledger"),
        reverse("parts_audit:buying_guide"),
        reverse("parts_audit:exceptions_redirect"),
        reverse("parts_audit:unmapped_skus"),
        reverse("parts_audit:import_workbook"),
        reverse("parts_audit_settings:settings"),
    )
    for blocked in (setter, kiosk):
        client.force_login(blocked)
        for url in all_get_urls:
            assert client.get(url).status_code == 403

    # 2. READ_ONLY parts_audit staff -> 200 on 2 tabs + timeline, 302 on retired routes, 403 on all POSTs
    ro = _make_staff("pa_ro_v4", modules={"parts_audit": StaffModuleAccess.AccessLevel.READ_ONLY})
    client.force_login(ro)
    assert client.get(reverse("parts_audit:dashboard")).status_code == 200
    assert client.get(reverse("parts_audit:drift")).status_code == 200
    assert client.get(reverse("parts_audit:sku_history", args=[1, 777002])).status_code == 200

    for redir_url, target_name in (
        (reverse("parts_audit:orders_ledger"), "parts_audit:dashboard"),
        (reverse("parts_audit:buying_guide"), "parts_audit:dashboard"),
        (reverse("parts_audit:unmapped_skus"), "parts_audit:dashboard"),
        (reverse("parts_audit:exceptions_redirect"), "parts_audit:drift"),
    ):
        r = client.get(redir_url)
        assert r.status_code == 302
        assert r["Location"] == reverse(target_name)

    assert client.post(
        reverse("parts_audit:baseline_override", args=[base.pk]),
        {"action": "set_price_cap", "price_cap": "90.00"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:group_triage"),
        {"vendor_id": "1", "rule_code": "AUTO_PRICE_DRIFT", "inventory_id": "777002", "action": "accept_new_price"},
    ).status_code == 403
    assert client.post(
        reverse("parts_audit:triage_exception", args=[exc.pk]),
        {"status": "RESOLVED"},
    ).status_code == 403

    # 3. Non-admin EDIT staff -> 403 on settings/reconcile/test-digest/workbook import
    editor = _make_staff("pa_edit_v4", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT})
    client.force_login(editor)
    assert client.get(reverse("parts_audit_settings:settings")).status_code == 403
    assert client.post(reverse("parts_audit_settings:reconcile_now")).status_code == 403
    assert client.post(reverse("parts_audit_settings:send_test_digest")).status_code == 403
    assert client.get(reverse("parts_audit:import_workbook")).status_code == 403

    # 4. Admin -> 200 on settings, 403 on Superuser workbook import
    admin_u = _make_staff("pa_admin_v4", is_admin=True, modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT})
    client.force_login(admin_u)
    assert client.get(reverse("parts_audit_settings:settings")).status_code == 200
    assert client.get(reverse("parts_audit:import_workbook")).status_code == 403


@pytest.mark.django_db
def test_cold_cache_query_budget_two_tabs_and_timeline(
    client, django_assert_max_num_queries, sync_writer_conn
):
    staff = _make_staff(
        "pa_perf_v4_staff", modules={"parts_audit": StaffModuleAccess.AccessLevel.EDIT}
    )
    client.force_login(staff)

    PartsSkuBaseline.objects.create(
        vendor_id=1, vendor_name="ARM", inventory_id=93001,
        inventory_desc="PERF BRAKE PADS", primary_platform="TRANSIT",
        observed_platforms="TRANSIT", clean_median_price=Decimal("80.00"),
        recent_median_price=Decimal("100.00"), last_paid_price=Decimal("100.00"),
        buy_count=4, buy_count_12m=5, spend_12m=Decimal("420.00"), is_stable=True,
    )
    PartsAuditException.objects.create(
        order_detail_id=970001, order_id=8301, effective_date=eastern_today(),
        inventory_id=93001, inventory_desc="PERF BRAKE PADS",
        rule_code="AUTO_PRICE_DRIFT", severity="HIGH",
        vendor_id=1, vendor_name="ARM", platform_code="TRANSIT",
        estimated_variance_usd=Decimal("20.00"), expected_price=Decimal("80.00"),
        actual_unit_price=Decimal("100.00"), total=Decimal("100.00"),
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

        # Tab 1: Price Lookup (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            assert client.get(reverse("parts_audit:dashboard")).status_code == 200

        # Tab 1 with Medallion + keyword lookup (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            assert client.get(reverse("parts_audit:dashboard"), {"q": "7R99 brake"}).status_code == 200

        # Tab 2: Price Drift (cold cache <= 9 queries)
        cache.clear()
        with django_assert_max_num_queries(9):
            assert client.get(reverse("parts_audit:drift")).status_code == 200

        # HTMX Collapsed Price Movement Timeline (1 business SQL cold = 5 total; 0 business warm = 4 total)
        cache.clear()
        with django_assert_max_num_queries(5):
            assert client.get(reverse("parts_audit:sku_history", args=[1, 93001])).status_code == 200
        with django_assert_max_num_queries(4):
            assert client.get(reverse("parts_audit:sku_history", args=[1, 93001])).status_code == 200
    finally:
        _clear_parts_lines(sync_writer_conn, detail_ids)


@pytest.mark.django_db
def test_monday_digest_drift_only_zero_noise_and_test_send_safety(client):
    admin_user = _make_staff("pa_digest_v4_admin", is_admin=True)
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

    monday_9am_et = datetime(2026, 12, 28, 9, 0, tzinfo=EASTERN_TZ)

    # 1. Zero-Noise: 0 active AUTO_PRICE_DRIFT hikes -> 0 emails sent
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_silent = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_silent["status"] == "SKIPPED_ZERO_NOISE"
        assert mock_send.call_count == 0
    cfg.refresh_from_db()
    assert cfg.last_weekly_digest_sent_date == date(2026, 12, 28)

    # 2. force_test=True NEVER overwrites last_weekly_digest_sent_date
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
    assert cfg.last_weekly_digest_sent_date == date(2026, 12, 21)

    # 3. Scheduled Monday run fires ONCE when active hikes exist, then idempotently skips
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api", return_value=200) as mock_send:
        res_sent = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_sent["status"] == "SENT"
        assert mock_send.call_count == 1

        res_dup = run_scheduled_parts_audit_digest(now=monday_9am_et)
        assert res_dup["status"] == "SKIPPED"
        assert mock_send.call_count == 1

    # 4. master_enabled=False skips cleanly without raising
    smtp.master_enabled = False
    smtp.save()
    with patch("apps.parts_audit.email_services.send_mime_message_via_gmail_api") as mock_send:
        res_disabled = run_scheduled_parts_audit_digest(force_test=True, now=monday_9am_et)
        assert res_disabled["status"] == "SKIPPED"
        assert mock_send.call_count == 0
