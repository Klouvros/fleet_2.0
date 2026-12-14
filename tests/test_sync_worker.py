import re
from datetime import date, datetime
from decimal import Decimal

import pytest

from sync_worker.sync_pos import (
    ALL_SYNC_QUERIES,
    HEARTBEAT_JOB_NAME,
    normalize_driver_balance_row,
    normalize_driver_lease_card_row,
    normalize_driver_live_metric_row,
    normalize_driver_row,
    normalize_medallion_row,
    normalize_owner_row,
    normalize_preset_row,
    normalize_savings_transaction_row,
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
    assert set(ALL_SYNC_QUERIES.keys()) == {
        "pos_owners",
        "pos_medallions",
        "pos_drivers",
        "pos_driver_presets",
        "pos_savings_transactions",
        "pos_driver_balances",
        "pos_driver_live_metrics",
        "pos_driver_lease_cards",
        "pos_receipt_summaries",
        "pos_weekly_fares",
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

        # Ensure no CUR_* GPS columns appear in any query
        assert not re.search(r"\bCUR_[A-Z0-9_]+\b", query, re.IGNORECASE), (
            f"Forbidden CUR_* GPS column found in {table_name} query"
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
    assert "dbo.V_RECEIPT" in ALL_SYNC_QUERIES["pos_receipt_summaries"]
    assert "dbo.DRIVERPAYMENT" in ALL_SYNC_QUERIES["pos_receipt_summaries"]
    assert "dbo.V_triplog" in ALL_SYNC_QUERIES["pos_weekly_fares"]
    assert "DRIVERLIC <> 111333" in ALL_SYNC_QUERIES["pos_weekly_fares"]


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
