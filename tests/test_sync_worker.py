import re
from datetime import date, datetime
from decimal import Decimal

import pytest

from sync_worker.sync_pos import (
    ALL_SYNC_QUERIES,
    DEFAULT_ACCIDENT_DAYS,
    DEFAULT_FARES_DAYS,
    DEFAULT_RECEIPT_DAYS,
    HEARTBEAT_JOB_NAME,
    QUERY_TIMEOUT_SECONDS,
    fetch_receipt_summaries_chunked,
    fetch_weekly_fares_chunked,
    map_accident_status,
    normalize_accident_row,
    normalize_driver_balance_row,
    normalize_driver_lease_card_row,
    normalize_driver_live_metric_row,
    normalize_driver_row,
    normalize_medallion_row,
    normalize_owner_row,
    normalize_parts_order_line_row,
    normalize_preset_row,
    normalize_receipt_summary_row,
    normalize_savings_transaction_row,
    normalize_weekly_fare_row,
    parse_accident_report_xml,
    record_sync_error,
    upsert_pos_mirror,
)

FORBIDDEN_COLUMNS = (
    "DRSSN",
    "DEBITCARDNUM",
    "DEBITCARDNUM2",
    "DRDOB",
    "FEDID",
    "DOB",
    "NYSLogin",
    "NYSPassword",
    "USERID",
    "PASS",
    "KEY",
)


def test_sql_queries_enforce_nolock_and_strict_column_allowlists():
    assert QUERY_TIMEOUT_SECONDS == 45
    assert DEFAULT_RECEIPT_DAYS == 14
    assert DEFAULT_FARES_DAYS == 35
    assert DEFAULT_ACCIDENT_DAYS == 60
    assert set(ALL_SYNC_QUERIES.keys()) == {
        "pos_owners",
        "pos_medallions",
        "pos_drivers",
        "pos_driver_presets",
        "pos_savings_transactions",
        "pos_driver_balances",
        "pos_driver_live_metrics",
        "pos_driver_lease_cards",
        "pos_receipt_headers",
        "pos_receipt_expenses_chunk",
        "pos_weekly_fares",
        "pos_weekly_fares_range",
        "pos_accidents",
        "pos_unassigned_tolls",
        "pos_parts_order_lines_bounds",
        "pos_parts_order_lines_chunk",
        "pos_parts_order_lines_incremental",
        "pos_exptypes",
        "pos_receipts",
        "pos_receipts_prior_boundary",
        "pos_receipt_details",
        "pos_receipt_balances",
        "pos_receipt_loans",
        "pos_receipt_driver_payments",
        "pos_receipt_cc_trans",
        "pos_receipt_trips",
        "pos_receipt_trip_summary",
        "pos_receipt_ezpass",
        "pos_receipt_tickets",
    }

    for table_name, query in ALL_SYNC_QUERIES.items():
        assert "WITH (NOLOCK)" in query, f"{table_name} query must use WITH (NOLOCK)"
        assert not re.search(r"SELECT\s+\*", query, re.IGNORECASE), (
            f"{table_name} query must never use SELECT *"
        )

        # Ensure forbidden PII / credential identifiers never appear as SQL tokens
        for forbidden in FORBIDDEN_COLUMNS:
            assert not re.search(rf"\b{re.escape(forbidden)}\b", query, re.IGNORECASE), (
                f"Forbidden column '{forbidden}' found in {table_name} query"
            )

        # Ensure no CUR_* GPS columns or CC_PROVIDER credentials table appear in any query
        assert not re.search(r"\bCUR_[A-Z0-9_]+\b", query, re.IGNORECASE), (
            f"Forbidden CUR_* GPS column found in {table_name} query"
        )
        assert not re.search(r"\bCC_PROVIDER\b", query, re.IGNORECASE), (
            f"Forbidden CC_PROVIDER table found in {table_name} query"
        )

    assert "WHERE DEL = 0" in ALL_SYNC_QUERIES["pos_driver_presets"]
    assert "exptype = 1101" in ALL_SYNC_QUERIES["pos_savings_transactions"]
    assert "GETDATE() - 2190" in ALL_SYNC_QUERIES["pos_savings_transactions"]
    assert "v_driver_balance" in ALL_SYNC_QUERIES["pos_driver_balances"]
    assert "v_cc_transaction" in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "SELECT DISTINCT prof_lic" in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "c.drpaymentid = 0" in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "c.trdate >= GETDATE() - 30" in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "GETDATE() - 7" not in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "1094, 1095, 1097" in ALL_SYNC_QUERIES["pos_driver_live_metrics"]
    assert "V_DRIVER_LEASE_CARD" in ALL_SYNC_QUERIES["pos_driver_lease_cards"]
    assert "DRIVER_LEASE_CARD" in ALL_SYNC_QUERIES["pos_driver_lease_cards"]
    assert "rc.lease_cardid = dlc.lease_cardid" in ALL_SYNC_QUERIES["pos_driver_lease_cards"]
    assert "dlc.active = 1" in ALL_SYNC_QUERIES["pos_driver_lease_cards"]
    assert "LEASE_CARD_STATUS = 'SE'" in ALL_SYNC_QUERIES["pos_driver_lease_cards"]
    assert "dbo.V_RECEIPT" in ALL_SYNC_QUERIES["pos_receipt_headers"]
    assert "dbo.DRIVERPAYMENT" in ALL_SYNC_QUERIES["pos_receipt_expenses_chunk"]
    assert "RECEIPTID BETWEEN ? AND ?" in ALL_SYNC_QUERIES["pos_receipt_expenses_chunk"]
    assert "EXPTYPE IN (1, 5, 67, 1093, 1101)" in ALL_SYNC_QUERIES["pos_receipt_expenses_chunk"]
    for key in ("pos_weekly_fares", "pos_weekly_fares_range"):
        assert "SET DATEFIRST 1;" in ALL_SYNC_QUERIES[key]
        assert "dbo.V_triplog" in ALL_SYNC_QUERIES[key]
        assert "amount < 100000000" in ALL_SYNC_QUERIES[key]
        assert "DRIVERLIC <> 111333" in ALL_SYNC_QUERIES[key]
        assert "Eastern Standard Time" in ALL_SYNC_QUERIES[key]

    assert "dbo.ACCIDENTS" in ALL_SYNC_QUERIES["pos_accidents"]
    assert "ACCIDENTDATE IS NOT NULL" in ALL_SYNC_QUERIES["pos_accidents"]
    assert "ORDER BY ACCIDENTID" in ALL_SYNC_QUERIES["pos_accidents"]


def test_row_normalization_trims_whitespace_and_coerces_types():
    owner = normalize_owner_row(
        (
            "701",
            "  Harbor Cab Holdings LLC   ",
            "  Arthur Pendelton  ",
            "1",
            " ACTIVE ",
            "3",
            "  billing@harborcab.example  ",
            " 917-555-1101 ",
            "   ",
            " 41-12 24th St ",
            " Long Island City ",
            " NY ",
            " 11101 ",
            " A100701 ",
            1,
            datetime(2022, 1, 15, 0, 0),
            datetime(2027, 1, 15, 0, 0),
            "  VIP fleet owner  ",
        )
    )
    assert owner[0] == 701
    assert owner[1] == "Harbor Cab Holdings LLC"
    assert owner[2] == "Arthur Pendelton"
    assert owner[4] == "ACTIVE"
    assert owner[5] == 3
    assert owner[6] == "billing@harborcab.example"
    assert owner[8] is None  # whitespace-only phone becomes None
    assert owner[14] is True  # SMS=1 coerced to True

    medallion = normalize_medallion_row(
        (
            7011, " 7X99 ", " Y701999C ", " 4T1B11HK7PU701999 ", "2024", " TOYOTA ", " SIENNA ",
            1, " 008999 ", 1, " ACTIVE ", 701, " Arthur Pendelton ", " Harbor Cab ",
            " billing@harborcab.example ", " 41-12 24th St ", " LIC ", " NY ", " 11101 ",
            " 41-12 24th St ", " LIC ", " NY ", " 11101 ", 10, "825.50", " Marcus Alvarez ",
            7001, datetime(2026, 1, 1), datetime(2026, 9, 1), datetime(2026, 8, 1),
            datetime(2026, 10, 1), datetime(2027, 1, 1), " Hereford ", " HF-1 ",
            datetime(2027, 1, 1), " NYSIF ", " WC-1 ", datetime(2027, 1, 1), "  Clean  ",
        )
    )
    assert medallion[0] == 7011
    assert medallion[1] == "7X99"
    assert medallion[7] is True
    assert medallion[24] == Decimal("825.50")

    driver = normalize_driver_row(
        (
            7001, " Marcus ", " Alvarez ", " J ", " Marc ", " 917-555-7001 ", None,
            " marcus@example.com ", " 5499999 ", datetime(2027, 5, 1), " NY9999999 ",
            " NY ", datetime(2028, 5, 1), datetime(2023, 2, 1), 1, "125.75",
            " 7X99 ", " Y701999C ", 1, " Weekly WAV ", 825, " 1000 ", "99.50",
            0, 0, "", "  Active driver  ",
        )
    )
    assert driver[0] == 7001
    assert driver[1] == "Marcus"
    assert driver[15] == Decimal("125.75")
    assert driver[24] is False

    preset = normalize_preset_row(
        (
            9001, 7001, 10, " Weekly Lease ", "825.00", None, datetime(2026, 1, 1),
            datetime(2027, 1, 1), 7, 1, " WEEKLY ", "0.00", "0.00", 0, 0, "  Standard  ",
        )
    )
    assert preset[0] == 9001
    assert preset[3] == "Weekly Lease"
    assert preset[4] == Decimal("825.00")
    assert preset[13] is False
    assert preset[14] is False

    savings_tx = normalize_savings_transaction_row(
        (
            "7001",
            datetime(2026, 3, 15, 10, 30),
            "-150.5",
            99123,
            "  Marcus   Alvarez  ",
            " 5499999 ",
        )
    )
    assert savings_tx == (
        7001,
        datetime(2026, 3, 15, 10, 30),
        Decimal("-150.50"),
        "99123",
        "Marcus Alvarez",
        "5499999",
    )

    bal_row = normalize_driver_balance_row(
        (
            datetime(2026, 12, 14, 8, 0),
            " 4v24 ",
            "  John   Doe ",
            " 5412345 ",
            "-1927.47",
            " DOV ",
        )
    )
    assert bal_row == (
        date(2026, 12, 14),
        "4V24",
        "John Doe",
        "5412345",
        Decimal("-1927.47"),
        "DOV",
    )

    metric_row = normalize_driver_live_metric_row(
        (" 5412345 ", " 4v24 ", "2100.5", "450")
    )
    assert metric_row == (
        "5412345",
        "4V24",
        Decimal("2100.50"),
        Decimal("450.00"),
    )

    lease_card_row = normalize_driver_lease_card_row(
        (
            datetime(2026, 12, 10, 9, 15),
            " 8b71 ",
            " 5920173 c ",
            "  Jane   Driver ",
            "0",
            " DMV998877 ",
        )
    )
    assert lease_card_row == (
        "8B71",
        "5920173 C",
        "Jane Driver",
        "DMV998877",
        datetime(2026, 12, 10, 9, 15),
        0,
    )


@pytest.mark.django_db
def test_upsert_pos_mirror_and_soft_delete_missing_presets(sync_writer_conn):
    owner_row = normalize_owner_row(
        (
            801, " Sync Test Owner LLC ", " Jane Officer ", 1, " ACTIVE ", 1,
            " syncowner@example.com ", " 917-555-8001 ", " 212-555-8001 ",
            " 100 Main St ", " New York ", " NY ", " 10001 ", " A801 ", 1,
            datetime(2024, 1, 1), datetime(2027, 1, 1), " Sync test ",
        )
    )
    medallion_row = normalize_medallion_row(
        (
            8011, "8S01", "Y801001C", "VIN801", "2024", "TOYOTA", "CAMRY",
            0, "EZ801", 1, "ACTIVE", 801, "Sync Test Owner LLC", "Sync Test Co",
            "syncowner@example.com", "100 Main St", "New York", "NY", "10001",
            "100 Main St", "New York", "NY", "10001", 0, Decimal("0.00"), "",
            8001, None, None, None, None, None, None, None, None, None, None, None, None,
        )
    )
    driver_row = normalize_driver_row(
        (
            8001, "Test", "Driver", "A", "TD", "917-555-8002", None,
            "td@example.com", "5480001", None, "NY8001", "NY", None, None,
            1, Decimal("0.00"), "8S01", "Y801001C", 1, "Weekly", 750, "500",
            Decimal("100.00"), 0, 0, None, None,
        )
    )
    preset_keep = normalize_preset_row(
        (
            9801, 8001, 10, "Weekly Lease", Decimal("750.00"), None,
            datetime(2026, 1, 1), datetime(2027, 1, 1), 7, 1, "WEEKLY",
            Decimal("0.00"), Decimal("0.00"), False, False, "Keep active",
        )
    )
    preset_to_delete = normalize_preset_row(
        (
            9802, 8001, 20, "EZ-Pass Replenish", Decimal("50.00"), None,
            datetime(2026, 1, 1), datetime(2027, 1, 1), 7, 1, "WEEKLY",
            Decimal("0.00"), Decimal("0.00"), False, False, "Will be soft-deleted",
        )
    )

    try:
        # First sync inserts both active presets
        counts1 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[owner_row],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_keep, preset_to_delete],
        )
        assert counts1["owners"] == 1
        assert counts1["presets"] == 2

        # Second sync omits preset 9802 (simulating DEL = 1 in POS) -> must mark 9802 deleted=TRUE
        counts2 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[owner_row],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_keep],
        )
        assert counts2["soft_deleted_presets"] >= 1

        with sync_writer_conn.cursor() as cur:
            cur.execute(
                "SELECT driver_preset_id, deleted FROM pos_mirror.pos_driver_presets "
                "WHERE driver_preset_id IN (9801, 9802) ORDER BY driver_preset_id;"
            )
            statuses = dict(cur.fetchall())
        assert statuses[9801] is False
        assert statuses[9802] is True

        # Verify record_sync_error sets status='ERROR' WITHOUT overwriting last_success_at
        with sync_writer_conn.cursor() as cur:
            cur.execute(
                "SELECT last_success_at FROM pos_mirror.pos_sync_heartbeat WHERE job_name = %s;",
                (HEARTBEAT_JOB_NAME,),
            )
            previous_success_at = cur.fetchone()[0]
        assert previous_success_at is not None

        record_sync_error(sync_writer_conn, "Simulated SQL Server query timeout")

        with sync_writer_conn.cursor() as cur:
            cur.execute(
                "SELECT last_success_at, status, error_message "
                "FROM pos_mirror.pos_sync_heartbeat WHERE job_name = %s;",
                (HEARTBEAT_JOB_NAME,),
            )
            after_success_at, status, error_message = cur.fetchone()

        assert status == "ERROR"
        assert error_message == "Simulated SQL Server query timeout"
        assert after_success_at == previous_success_at
    finally:
        # Clean up synthetic test rows from test_fleet_2_0
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id IN (9801, 9802);")
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = 8001;")
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 8011;")
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id = 801;")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_upsert_pos_mirror_skips_unchanged_rows_on_second_pass(sync_writer_conn):
    owner_row = normalize_owner_row(
        (
            811, "Idempotent Owner LLC", "Initial Officer", 1, "ACTIVE", 1,
            "idem@example.com", "917-555-8111", "212-555-8111",
            "10 Broadway", "New York", "NY", "10004", "A811", 1,
            datetime(2024, 1, 1), datetime(2027, 1, 1), "Unchanged note",
        )
    )
    medallion_row = normalize_medallion_row(
        (
            8111, "8I11", "Y811001C", "VIN811", "2024", "TOYOTA", "CAMRY",
            0, "EZ811", 1, "ACTIVE", 811, "Idempotent Owner LLC", "Idem Co",
            "idem@example.com", "10 Broadway", "New York", "NY", "10004",
            "10 Broadway", "New York", "NY", "10004", 0, Decimal("0.00"), "",
            8101, None, None, None, None, None, None, None, None, None, None, None, None,
        )
    )
    driver_row = normalize_driver_row(
        (
            8101, "Idem", "Driver", "I", "ID", "917-555-8112", None,
            "idemdriver@example.com", "5481001", None, "NY8101", "NY", None, None,
            1, Decimal("0.00"), "8I11", "Y811001C", 1, "Weekly", 750, "500",
            Decimal("100.00"), 0, 0, None, None,
        )
    )
    preset_row = normalize_preset_row(
        (
            9811, 8101, 10, "Weekly Lease", Decimal("750.00"), None,
            datetime(2026, 1, 1), datetime(2027, 1, 1), 7, 1, "WEEKLY",
            Decimal("0.00"), Decimal("0.00"), False, False, "Unchanged preset",
        )
    )
    savings_row = normalize_savings_transaction_row(
        (
            8101,
            datetime(2026, 2, 10, 9, 0),
            Decimal("100.00"),
            "RCP-8101",
            "Idem I Driver",
            "5481001",
        )
    )
    balance_row = normalize_driver_balance_row(
        (
            date(2026, 12, 14),
            "8I11",
            "Idem I Driver",
            "5481001",
            Decimal("-425.00"),
            "WKLY",
        )
    )
    metric_row = normalize_driver_live_metric_row(
        ("5481001", "8I11", Decimal("600.00"), Decimal("150.00"))
    )
    lease_card_row = normalize_driver_lease_card_row(
        (
            datetime(2026, 12, 10, 9, 0),
            "8I11",
            "5481001",
            "Idem I Driver",
            0,
            "NY8101",
        )
    )

    try:
        # Pass 1: inserts all 8 tables
        pass1 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[owner_row],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_row],
            savings_transactions=[savings_row],
            driver_balances=[balance_row],
            driver_live_metrics=[metric_row],
            driver_lease_cards=[lease_card_row],
        )
        assert pass1["owners_modified"] == 1
        assert pass1["medallions_modified"] == 1
        assert pass1["drivers_modified"] == 1
        assert pass1["presets_modified"] == 1
        assert pass1["savings_transactions_modified"] == 1
        assert pass1["driver_balances_modified"] == 1
        assert pass1["driver_live_metrics_modified"] == 1
        assert pass1["driver_lease_cards_modified"] == 1

        with sync_writer_conn.cursor() as cur:
            cur.execute("SELECT synced_at FROM pos_mirror.pos_owners WHERE owner_id = 811;")
            owner_synced_1 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_medallions WHERE taxi_id = 8111;")
            med_synced_1 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_drivers WHERE driver_id = 8101;")
            drv_synced_1 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_driver_presets WHERE driver_preset_id = 9811;")
            preset_synced_1 = cur.fetchone()[0]
            cur.execute(
                "SELECT last_success_at FROM pos_mirror.pos_sync_heartbeat WHERE job_name = %s;",
                (HEARTBEAT_JOB_NAME,),
            )
            hb_1 = cur.fetchone()[0]

        # Pass 2: identical data -> 0 rows modified, synced_at untouched, heartbeat refreshed
        pass2 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[owner_row],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_row],
            savings_transactions=[savings_row],
            driver_balances=[balance_row],
            driver_live_metrics=[metric_row],
            driver_lease_cards=[lease_card_row],
        )
        assert pass2["owners_modified"] == 0
        assert pass2["medallions_modified"] == 0
        assert pass2["drivers_modified"] == 0
        assert pass2["presets_modified"] == 0
        assert pass2["soft_deleted_presets"] == 0
        assert pass2["savings_transactions_modified"] == 0
        assert pass2["driver_balances_modified"] == 0
        assert pass2["driver_live_metrics_modified"] == 0
        assert pass2["driver_lease_cards_modified"] == 0
        assert pass2["total_modified"] == 0

        with sync_writer_conn.cursor() as cur:
            cur.execute("SELECT synced_at FROM pos_mirror.pos_owners WHERE owner_id = 811;")
            owner_synced_2 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_medallions WHERE taxi_id = 8111;")
            med_synced_2 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_drivers WHERE driver_id = 8101;")
            drv_synced_2 = cur.fetchone()[0]
            cur.execute("SELECT synced_at FROM pos_mirror.pos_driver_presets WHERE driver_preset_id = 9811;")
            preset_synced_2 = cur.fetchone()[0]
            cur.execute(
                "SELECT last_success_at, status FROM pos_mirror.pos_sync_heartbeat WHERE job_name = %s;",
                (HEARTBEAT_JOB_NAME,),
            )
            hb_2, hb_status = cur.fetchone()

        assert owner_synced_2 == owner_synced_1
        assert med_synced_2 == med_synced_1
        assert drv_synced_2 == drv_synced_1
        assert preset_synced_2 == preset_synced_1
        assert hb_status == "OK"
        assert hb_2 > hb_1

        # Pass 3: mutating one business field updates ONLY that table
        updated_owner_row = list(owner_row)
        updated_owner_row[2] = "Updated Officer"
        pass3 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[tuple(updated_owner_row)],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_row],
        )
        assert pass3["owners_modified"] == 1
        assert pass3["medallions_modified"] == 0
        assert pass3["drivers_modified"] == 0
        assert pass3["presets_modified"] == 0
        assert pass3["total_modified"] == 1

        # Pass 4: omitting previously synced lease card prunes the stale row cleanly
        pass4 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[tuple(updated_owner_row)],
            medallions=[medallion_row],
            drivers=[driver_row],
            presets=[preset_row],
            driver_lease_cards=[],
        )
        assert pass4["driver_lease_cards"] == 0
        assert pass4["driver_lease_cards_modified"] >= 1
        with sync_writer_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = '5481001';")
            assert cur.fetchone()[0] == 0
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards WHERE hack_license = '5481001';")
            cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license = '5481001';")
            cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license = '5481001';")
            cur.execute("DELETE FROM pos_mirror.pos_savings_transactions WHERE driver_id = 8101;")
            cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id = 9811;")
            cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id = 8101;")
            cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 8111;")
            cur.execute("DELETE FROM pos_mirror.pos_owners WHERE owner_id = 811;")
        sync_writer_conn.commit()


def test_fetch_receipt_summaries_chunked_skips_empty_and_merges_1000_id_chunks():
    class _FakeCursor:
        def __init__(self, headers, exp_by_chunk):
            self.headers = headers
            self.exp_by_chunk = exp_by_chunk
            self.calls = []
            self._rows = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))
            if "dbo.V_RECEIPT" in sql:
                self._rows = list(self.headers)
            elif "dbo.DRIVERPAYMENT" in sql:
                self._rows = list(self.exp_by_chunk.get(params, []))

        def fetchall(self):
            return self._rows

    # 1. Empty V_RECEIPT result skips Step B completely
    empty_cur = _FakeCursor([], {})
    assert fetch_receipt_summaries_chunked(empty_cur, receipt_days=14) == []
    assert len(empty_cur.calls) == 1
    assert empty_cur.calls[0][1] == (14,)

    # 2. Receipts spanning IDs 1001..3205 execute 3 exact 1,000-ID BETWEEN chunks
    headers = [
        (1001, date(2026, 12, 10), "2B64", "5318178", "John Driver", Decimal("500.00")),
        (2500, date(2026, 12, 11), "9F99", "5760683", "Jane Driver", Decimal("300.00")),
        (3205, date(2026, 12, 12), "7C11", "5920173", "No Expense Driver", Decimal("100.00")),
    ]
    exp_by_chunk = {
        (1001, 2000): [(1001, Decimal("2100.00"), Decimal("950.00"), Decimal("45.00"), Decimal("10.00"), Decimal("25.00"))],
        (2001, 3000): [(2500, Decimal("1400.00"), Decimal("800.00"), Decimal("30.00"), Decimal("0.00"), Decimal("0.00"))],
        (3001, 3205): [],
    }
    cur = _FakeCursor(headers, exp_by_chunk)
    merged = fetch_receipt_summaries_chunked(cur, receipt_days=14, chunk_size=1000)

    assert [c[1] for c in cur.calls] == [
        (14,),
        (1001, 2000),
        (2001, 3000),
        (3001, 3205),
    ]
    by_rid = {r[0]: r for r in merged}
    assert by_rid[1001][5:] == (
        Decimal("500.00"),
        Decimal("2100.00"),
        Decimal("950.00"),
        Decimal("45.00"),
        Decimal("10.00"),
        Decimal("25.00"),
    )
    assert by_rid[2500][6] == Decimal("1400.00")
    # Missing DRIVERPAYMENT sums default cleanly to 0.00
    assert by_rid[3205][6:] == (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )


def test_fetch_weekly_fares_single_query_and_chunked_backfill():
    class _FakeFaresCursor:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []
            self._rows = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))
            self._rows = self.responses.pop(0) if self.responses else []

        def fetchall(self):
            return self._rows

    # 1. Default <= 45 days runs single query with (35,)
    single_cur = _FakeFaresCursor(
        [[(date(2026, 12, 13), 500, 520, 40000, Decimal("1500000.00"))]]
    )
    rows = fetch_weekly_fares_chunked(single_cur, fares_days=35)
    assert len(single_cur.calls) == 1
    assert single_cur.calls[0][1] == (35,)
    assert len(rows) == 1
    assert rows[0][0] == date(2026, 12, 13)
    assert rows[0][5] == Decimal("3000.0000")

    # 2. > 45 days chunks into <= 30-day Monday-aligned windows and combines by week_end
    chunk_cur = _FakeFaresCursor(
        [
            [(date(2026, 10, 18), 490, 500, 10000, Decimal("490000.00"))],
            [(date(2026, 11, 15), 500, 510, 12000, Decimal("600000.00"))],
            [(date(2026, 12, 13), 510, 520, 15000, Decimal("765000.00"))],
            [],
        ]
    )
    backfill = fetch_weekly_fares_chunked(
        chunk_cur,
        fares_days=90,
        today_et=date(2026, 12, 14),
    )
    assert len(chunk_cur.calls) >= 3
    for _, (start_d, end_d) in chunk_cur.calls:
        assert (end_d - start_d).days <= 30
        assert start_d.weekday() == 0  # Monday-aligned
    assert [r[0] for r in backfill] == [
        date(2026, 10, 18),
        date(2026, 11, 15),
        date(2026, 12, 13),
    ]


@pytest.mark.django_db
def test_batched_upsert_pos_receipt_summaries_and_weekly_fares(sync_writer_conn):
    receipts = [
        normalize_receipt_summary_row(
            (991001, date(2026, 12, 10), "2B64", "5318178", "John Driver", 500, 2100, 950, 45, 10, 25)
        ),
        normalize_receipt_summary_row(
            (991002, date(2026, 12, 11), "9F99", "5760683", "Jane Driver", 300, 1400, 800, 30, 0, 0)
        ),
    ]
    fares = [
        normalize_weekly_fare_row((date(2026, 12, 6), 500, 520, 40000, Decimal("1500000.00"))),
        normalize_weekly_fare_row((date(2026, 12, 13), 510, 530, 41000, Decimal("1530000.00"))),
    ]

    try:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries WHERE receipt_id IN (991001, 991002);")
            cur.execute("DELETE FROM pos_mirror.pos_weekly_fares WHERE week_end IN ('2026-12-06', '2026-12-13');")
        sync_writer_conn.commit()

        # Pass 1: inserts both batches
        p1 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[],
            medallions=[],
            drivers=[],
            presets=[],
            receipt_summaries=receipts,
            weekly_fares=fares,
        )
        assert p1["receipt_summaries"] == 2
        assert p1["receipt_summaries_modified"] == 2
        assert p1["weekly_fares"] == 2
        assert p1["weekly_fares_modified"] == 2

        # Pass 2: identical rows modify 0 tuples via IS DISTINCT FROM
        p2 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[],
            medallions=[],
            drivers=[],
            presets=[],
            receipt_summaries=receipts,
            weekly_fares=fares,
        )
        assert p2["receipt_summaries_modified"] == 0
        assert p2["weekly_fares_modified"] == 0
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries WHERE receipt_id IN (991001, 991002);")
            cur.execute("DELETE FROM pos_mirror.pos_weekly_fares WHERE week_end IN ('2026-12-06', '2026-12-13');")
        sync_writer_conn.commit()


@pytest.mark.django_db
def test_auxiliary_weekly_fares_heartbeat_never_masks_stale_pos_full_sync(seeded_pos_mirror):
    from django.test import RequestFactory
    from django.utils import timezone

    from apps.balances.services import check_bekmans_sync_freshness
    from apps.core.context_processors import pos_sync_status
    from apps.notifications.services import _heartbeat_is_fresh
    from apps.pos_mirror.models import PosSyncHeartbeat
    from sync_worker.sync_pos import WEEKLY_FARES_JOB_NAME

    try:
        with seeded_pos_mirror.cursor() as cur:
            # Auxiliary pos_weekly_fares row is brand new (NOW()), while primary pos_full_sync is 25m stale
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_sync_heartbeat (
                    job_name, last_success_at, rows_synced, status, error_message
                )
                VALUES (%s, NOW(), 5, 'OK', NULL)
                ON CONFLICT (job_name) DO UPDATE SET
                    last_success_at = NOW(),
                    rows_synced = 5,
                    status = 'OK',
                    error_message = NULL;
                """,
                (WEEKLY_FARES_JOB_NAME,),
            )
            cur.execute(
                """
                UPDATE pos_mirror.pos_sync_heartbeat
                SET last_success_at = NOW() - INTERVAL '25 minutes', status = 'OK'
                WHERE job_name = %s;
                """,
                (HEARTBEAT_JOB_NAME,),
            )
        seeded_pos_mirror.commit()

        primary = PosSyncHeartbeat.get_primary()
        assert primary is not None
        assert primary.job_name == HEARTBEAT_JOB_NAME

        ctx = pos_sync_status(RequestFactory().get("/ops/"))["pos_sync"]
        assert ctx["status"] == "stale"
        assert ctx["is_fresh"] is False
        assert ctx["age_minutes"] >= 24

        bal_ok, bal_reason = check_bekmans_sync_freshness()
        assert bal_ok is False
        assert "stale" in bal_reason.lower()

        notif_ok, notif_reason = _heartbeat_is_fresh(timezone.now())
        assert notif_ok is False
        assert "stale" in notif_reason.lower()
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                UPDATE pos_mirror.pos_sync_heartbeat
                SET last_success_at = NOW(), status = 'OK'
                WHERE job_name = %s;
                """,
                (HEARTBEAT_JOB_NAME,),
            )
            cur.execute(
                "DELETE FROM pos_mirror.pos_sync_heartbeat WHERE job_name = %s;",
                (WEEKLY_FARES_JOB_NAME,),
            )
        seeded_pos_mirror.commit()


def test_accident_report_xml_parsing_and_status_set_mapping():
    # STATUS_SET mapping (0..5 + default)
    assert map_accident_status(0) == "DRAFT"
    assert map_accident_status(1) == "NO_CLAIM"
    assert map_accident_status(2) == "CLAIM"
    assert map_accident_status(3) == "SETTLED"
    assert map_accident_status(4) == "DEAD"
    assert map_accident_status(5) == "NO_CLAIM"
    assert map_accident_status(99) == "NO_CLAIM"
    assert map_accident_status(None) == "NO_CLAIM"

    # Valid REPORT XML
    sample_xml = (
        "<REPORT>"
        "<ROAD>5th Ave</ROAD>"
        "<INTERROAD>W 42nd St</INTERROAD>"
        "<COUNTY>New York</COUNTY>"
        "<POLICEYN>True</POLICEYN>"
        "<NINJURED>2</NINJURED>"
        "<HAPPEND>  Other vehicle changed lanes abruptly and struck left fender.  </HAPPEND>"
        "</REPORT>"
    )
    meta = parse_accident_report_xml(sample_xml)
    assert meta["location"] == "5th Ave & W 42nd St, New York"
    assert meta["narrative"] == "Other vehicle changed lanes abruptly and struck left fender."
    assert meta["police_report"] is True
    assert meta["injured_count"] == 2

    # Malformed XML falls back gracefully without raising
    bad = parse_accident_report_xml("<REPORT><HAPPEND>broken xml <<unclosed")
    assert bad == {"location": "", "narrative": "", "police_report": False, "injured_count": 0}
    assert parse_accident_report_xml(None) == bad

    # normalize_accident_row attaches America/New_York tzinfo & prefers isur_cl_note over atty_status
    row = normalize_accident_row(
        (
            88001,
            datetime(2026, 12, 10, 14, 30),
            " 1a32 ",
            " 5410001 ",
            "  Marcus   Alvarez ",
            2,
            " Rear End ",
            " Carrier review open ",
            " Atty fallback ",
            " Peter ",
            sample_xml,
        )
    )
    assert row[0] == 88001
    assert row[1].hour == 14
    assert row[2] == date(2026, 12, 10)
    assert row[3] == "1A32"
    assert row[4] == "5410001"
    assert row[5] == "Marcus Alvarez"
    assert row[6] == 2
    assert row[7] == "CLAIM"
    assert row[8] == "Rear End"
    assert row[9] == "Carrier review open"
    assert row[10] == "5th Ave & W 42nd St, New York"
    assert "struck left fender" in row[11]
    assert "<REPORT>" not in row[11]
    assert row[12] is True
    assert row[13] == 2
    assert row[14] == "Peter"


@pytest.mark.django_db
def test_upsert_pos_accidents_batched_idempotent_and_preserves_older_rows(sync_writer_conn):
    row_old = normalize_accident_row(
        (
            999001,
            datetime(2025, 4, 15, 9, 0),
            "1A32",
            "5410001",
            "Marcus Alvarez",
            1,
            "Sideswipe",
            "",
            "Attorney note",
            "Admin",
            "<REPORT><ROAD>Broadway</ROAD><POLICEYN>false</POLICEYN><NINJURED>0</NINJURED></REPORT>",
        )
    )
    row_new = normalize_accident_row(
        (
            999002,
            datetime(2026, 12, 10, 16, 45),
            "2B14",
            "5410002",
            "Priya Patel",
            2,
            "Rear End",
            "Claim opened",
            "",
            "Admin",
            "<REPORT><ROAD>Queens Blvd</ROAD><INTERROAD>Woodhaven Blvd</INTERROAD><POLICEYN>true</POLICEYN><NINJURED>1</NINJURED><HAPPEND>Rear-ended at red light.</HAPPEND></REPORT>",
        )
    )
    try:
        c1 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[],
            medallions=[],
            drivers=[],
            presets=[],
            accidents=[row_old, row_new],
        )
        assert c1["accidents"] == 2
        assert c1["accidents_modified"] == 2

        # Second sync with only newer rolling-window row: modifies 0 rows and preserves row_old
        c2 = upsert_pos_mirror(
            sync_writer_conn,
            owners=[],
            medallions=[],
            drivers=[],
            presets=[],
            accidents=[row_new],
        )
        assert c2["accidents"] == 1
        assert c2["accidents_modified"] == 0

        with sync_writer_conn.cursor() as cur:
            cur.execute(
                "SELECT accident_id, accident_status, location, police_report, injured_count "
                "FROM pos_mirror.pos_accidents WHERE accident_id IN (999001, 999002) ORDER BY accident_id;"
            )
            fetched = cur.fetchall()
        assert len(fetched) == 2
        assert fetched[0][0] == 999001
        assert fetched[1] == (999002, "CLAIM", "Queens Blvd & Woodhaven Blvd", True, 1)
    finally:
        with sync_writer_conn.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_accidents WHERE accident_id IN (999001, 999002);")
        sync_writer_conn.commit()


def test_medallion_inspection_dates_normalized_and_sentinel_years_dropped():
    # Valid dates map cleanly into tlc_inspection_date (42), mile_run_date (43), state_inspection_date (44)
    valid_row = normalize_medallion_row(
        (
            7701, "9Z01", "Y901C", "VIN901", "2024", "TOYOTA", "CAMRY",
            0, "EZ901", 0, "ACTIVE", 701, "Owner One", None, None, None, None, None, None,
            None, None, None, None, 0, "0.00", "", 0, None,
            datetime(2026, 7, 15, 9, 30), date(2026, 7, 20), date(2026, 8, 5),
            None, None, None, None, None, None, None, "",
            datetime(2026, 7, 15, 9, 30), date(2026, 7, 20), date(2026, 8, 5),
        )
    )
    assert valid_row[42] == date(2026, 7, 15)
    assert valid_row[43] == date(2026, 7, 20)
    assert valid_row[44] == date(2026, 8, 5)

    # Sentinel dates (< 2000 or > 2099) become None in clean calendar date columns
    sentinel_row = normalize_medallion_row(
        (
            7702, "9Z02", "Y902C", "VIN902", "2024", "TOYOTA", "CAMRY",
            0, "EZ902", 0, "ACTIVE", 701, "Owner One", None, None, None, None, None, None,
            None, None, None, None, 0, "0.00", "", 0, None,
            datetime(1900, 1, 1, 0, 0), date(2150, 1, 1), None,
            None, None, None, None, None, None, None, "",
            datetime(1900, 1, 1, 0, 0), date(2150, 1, 1), None,
        )
    )
    assert sentinel_row[42] is None
    assert sentinel_row[43] is None
    assert sentinel_row[44] is None


def test_normalize_parts_order_line_row_handles_typos_and_dates():
    # Normal line: MAKEID 11 -> TRANSIT, vendor 1 -> external, dr_payment_id None -> shop absorbed
    normal = normalize_parts_order_line_row(
        (
            50001, 1001, 444, "  FRONT BRAKE PADS  ",
            "45.00", "45.00", "2", "90.00", "7.99", "97.99", "  brake job ",
            1, " ARM AUTO ", " INV-991 ",
            datetime(2026, 11, 15, 10, 30), datetime(2026, 11, 16, 12, 0),
            1, 9001, 701, 201, None,
            "nm0gs9f73l1000001", 11, 2022, "1A22", 1,
        ),
        reference_year=2026,
    )
    assert normal[0] == 50001
    assert normal[3] == "FRONT BRAKE PADS"
    assert normal[16] == date(2026, 11, 15)  # effective_date
    assert normal[22] == "NM0GS9F73L1000001"
    assert normal[27] == "TRANSIT"
    assert normal[28] is False  # is_internal_qml
    assert normal[29] is False  # is_driver_charged
    assert normal[30] == Decimal("90.00")  # effective_subtotal
    assert normal[31] == Decimal("45.0000")  # effective_unit_price

    # Typo order date (1926) falls back to close_date; amount==0 uses total-tax;
    # qty 1240273 yields effective_unit_price=None; vendor 3 -> internal QML; dr_payment_id -> driver charged
    typo = normalize_parts_order_line_row(
        (
            50002, 1002, 445, "GENERIC BATTERY",
            "120.00", "120.00", "1240273", "0.00", "10.00", "130.00", "",
            3, "QML", "QML-1",
            datetime(1926, 5, 1, 9, 0), datetime(2026, 12, 2, 14, 0),
            0, 2671710, None, None, 88212,
            "", None, 1900, "0", 0,
        ),
        reference_year=2026,
    )
    assert typo[16] == date(2026, 12, 2)
    assert typo[24] is None  # invalid year 1900 dropped
    assert typo[27] == "STOCK"  # VINID 2671710 fallback
    assert typo[28] is True   # is_internal_qml
    assert typo[29] is True   # is_driver_charged
    assert typo[30] == Decimal("120.00")  # total - tax
    assert typo[31] is None   # qty > 50 excluded from unit price



