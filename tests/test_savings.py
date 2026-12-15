from datetime import date, datetime
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.core.models import StaffModuleAccess, User
from apps.savings.services import get_driver_savings_summary, get_hack_savings_ledger
from sync_worker.sync_pos import ensure_pos_savings_transactions_table


def _make_user(username: str, role: str, *, modules: list[str] | None = None) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )
    user.groups.add(group)
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["savings", "contracts", "driver_audit", "hack_ups", "balances", "check_ins", "driver_requests", "sms"]
        if role == "Admin" and modules is None
        else (modules or [])
    )
    for key in keys:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": level},
        )
    return user


def _seed_savings_fixture(pg_conn) -> None:
    """
    Insert isolated synthetic drivers (8801..8804), savings presets (88101..88105),
    and savings transactions in test_fleet_2_0 using sync_writer:
    - 8801 (HACK8801, Active Primary, status_id=0): deposits +300 +200, withdrawal -100 -> +$400.00; weekly preset $50.00
    - 8802 (HACK8802, Secondary, status_id=1): deposit +150, withdrawal -300 -> -$150.00 (NEGATIVE); daily preset $10.00 -> $70.00/wk
    - 8803 (HACK8803, Archived, status_id=2): deposit +100, withdrawal -400 -> -$300.00 (MOST NEGATIVE); archived preset ignored in KPI
    - 8804 (HACK8804, Active Primary, status_id=0): deposit +200 -> +$200.00; paused preset ignored in KPI
    """
    with pg_conn.cursor() as cur:
        ensure_pos_savings_transactions_table(cur)
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id BETWEEN 88101 AND 88109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 8801 AND 8809;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, middle_initial, hack_license,
                status_id, medallion_no, plate, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (8801, "Samuel", "Positive", "A", "HACK8801", 0, "1S01", "Y8801C", "WKLY"),
                (8802, "Nina", "Negative", "B", "HACK8802", 1, "2S02", "Y8802C", "DOV"),
                (8803, "Arthur", "Archived", None, "HACK8803", 2, "", "", "WKLY"),
                (8804, "=Formula", "Tester", None, "HACK8804", 0, "4S04", "Y8804C", "WKLY"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, per_type, pause, deleted, note, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # Active primary weekly savings preset ($50/wk) -> INCLUDED
                (88101, 8801, 1101, "DRIVER SAVINGS", Decimal("50.00"), "WEEKLY", False, False, "Weekly deduction"),
                # Active secondary daily savings preset ($10/day -> $70/wk) -> INCLUDED
                (88102, 8802, 1101, "DRIVER SAVINGS", Decimal("10.00"), "DAILY", False, False, "Daily savings"),
                # Archived driver savings preset -> EXCLUDED (status_id = 2)
                (88103, 8803, 1101, "DRIVER SAVINGS", Decimal("100.00"), "WEEKLY", False, False, "Archived driver"),
                # Paused savings preset -> EXCLUDED
                (88104, 8804, 1101, "DRIVER SAVINGS", Decimal("40.00"), "WEEKLY", True, False, "Paused"),
                # Deleted savings preset -> EXCLUDED
                (88105, 8804, 1101, "DRIVER SAVINGS", Decimal("30.00"), "WEEKLY", False, True, "Deleted"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_savings_transactions (
                driver_id, transaction_date, amount, receipt_id,
                driver_name, hack_license, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # HACK8801 -> +300, +200, -100 = +400.00
                (8801, datetime(2026, 1, 10, 9, 0), Decimal("300.00"), "R-1001", "Samuel A Positive", "HACK8801"),
                (8801, datetime(2026, 2, 10, 9, 0), Decimal("200.00"), "R-1002", "Samuel A Positive", " hack8801 "),
                (8801, datetime(2026, 3, 10, 9, 0), Decimal("-100.00"), "R-1003", "Samuel A Positive", "HACK8801"),
                # HACK8802 -> +150, -300 = -150.00
                (8802, datetime(2026, 1, 15, 9, 0), Decimal("150.00"), "R-2001", "Nina B Negative", "HACK8802"),
                (8802, datetime(2026, 2, 20, 9, 0), Decimal("-300.00"), "R-2002", "Nina B Negative", "HACK8802"),
                # HACK8803 -> +100, -400 = -300.00
                (8803, datetime(2026, 1, 5, 9, 0), Decimal("100.00"), "R-3001", "Arthur Archived", "HACK8803"),
                (8803, datetime(2026, 2, 5, 9, 0), Decimal("-400.00"), "R-3002", "Arthur Archived", "HACK8803"),
                # HACK8804 -> +200 = +200.00
                (8804, datetime(2026, 3, 1, 9, 0), Decimal("200.00"), "=SUM(1,2)", "=Formula Tester", "HACK8804"),
            ],
        )
    pg_conn.commit()


def _cleanup_savings_fixture(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id BETWEEN 88101 AND 88109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 8801 AND 8809;")
    pg_conn.commit()


@pytest.mark.django_db
def test_savings_balance_aggregation_kpis_and_negative_flagging(seeded_pos_mirror):
    _seed_savings_fixture(seeded_pos_mirror)
    try:
        summary = get_driver_savings_summary()

        # KPI assertions:
        # Active presets (status_id IN (0,1), not paused, not deleted): 8801 ($50/wk) + 8802 ($10/day -> $70/wk)
        assert summary["drivers_with_presets"] == 2
        assert summary["weekly_incoming"] == Decimal("120.00")

        # Positive balances: HACK8801 (+400.00) + HACK8804 (+200.00) = +600.00 across 2 drivers -> avg $300.00
        assert summary["drivers_with_savings"] == 2
        assert summary["total_balance"] == Decimal("600.00")
        assert summary["avg_savings_balance"] == Decimal("300.00")

        # Negative balances: HACK8803 (-300.00) and HACK8802 (-150.00) -> total exposure -450.00, net +150.00
        assert summary["negative_count"] == 2
        assert summary["negative_exposure"] == Decimal("-450.00")
        assert summary["net_total_balance"] == Decimal("150.00")
        assert summary["has_net_difference"] is True

        # Ordered most negative first
        neg_hacks = [r["hack_license"] for r in summary["negative_drivers"]]
        assert neg_hacks == ["HACK8803", "HACK8802"]
        assert summary["negative_drivers"][0]["status_label"] == "Archived"
        assert summary["negative_drivers"][1]["status_label"] == "Secondary"
        assert summary["negative_drivers"][1]["active_preset_amount"] == Decimal("70.00")
    finally:
        _cleanup_savings_fixture(seeded_pos_mirror)


@pytest.mark.django_db
def test_hack_savings_ledger_running_balance_date_filter_and_print_statement(
    client, seeded_pos_mirror
):
    _seed_savings_fixture(seeded_pos_mirror)
    admin = _make_user("admin_savings_ledger", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    try:
        # 1. Full chronological running balance for HACK8801 (+300 -> 300, +200 -> 500, -100 -> 400)
        full_ledger = get_hack_savings_ledger("hack8801")
        assert full_ledger["found"] is True
        assert full_ledger["hack_license"] == "HACK8801"
        assert full_ledger["driver_name"] == "Samuel A Positive"
        assert full_ledger["medallion_no"] == "1S01"
        assert full_ledger["active_preset"]["weekly_amount"] == Decimal("50.00")
        assert [tx["running_balance"] for tx in full_ledger["transactions"]] == [
            Decimal("300.00"),
            Decimal("500.00"),
            Decimal("400.00"),
        ]
        assert full_ledger["closing_balance"] == Decimal("400.00")

        # 2. Date-filtered ledger (Feb 1 - Mar 31) preserves true opening ($300) and running balances ($500, $400)
        filtered_ledger = get_hack_savings_ledger(
            "HACK8801",
            date_from=date(2026, 2, 1),
            date_to=date(2026, 3, 31),
        )
        assert filtered_ledger["opening_balance"] == Decimal("300.00")
        assert filtered_ledger["filtered_tx_count"] == 2
        assert [tx["receipt_id"] for tx in filtered_ledger["transactions"]] == ["R-1002", "R-1003"]
        assert [tx["running_balance"] for tx in filtered_ledger["transactions"]] == [
            Decimal("500.00"),
            Decimal("400.00"),
        ]
        assert filtered_ledger["closing_balance"] == Decimal("400.00")

        # 3. Dashboard defaults to Negative Savings tab when negative_count > 0
        dash_resp = client.get(reverse("savings:dashboard"))
        assert dash_resp.status_code == 200
        assert dash_resp.context["tab"] == "negative"
        dash_body = dash_resp.content.decode()
        assert "HACK8803" in dash_body
        assert "HACK8802" in dash_body
        assert "8801" not in dash_body.replace("HACK8801", "").replace("Y8801C", "")

        # 4. CSV export sanitizes Excel formula prefixes
        csv_resp = client.get(reverse("savings:export") + "?tab=summary&filter=all")
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode()
        assert "'=Formula Tester" in csv_text

        # 5. Ledger page + quick lookup redirect + Ledger CSV export
        lookup_resp = client.get(reverse("savings:ledger_lookup") + "?hack=hack8801")
        assert lookup_resp.status_code == 302
        assert lookup_resp["Location"] == reverse("savings:ledger", kwargs={"hack_license": "HACK8801"})

        ledger_resp = client.get(
            reverse("savings:ledger", kwargs={"hack_license": "HACK8801"})
            + "?date_from=2026-02-01&date_to=2026-03-31"
        )
        assert ledger_resp.status_code == 200
        ledger_body = ledger_resp.content.decode()
        assert "R-1002" in ledger_body
        assert "R-1003" in ledger_body
        assert "R-1001" not in ledger_body

        ledger_csv = client.get(
            reverse("savings:ledger_export", kwargs={"hack_license": "HACK8804"})
        )
        assert ledger_csv.status_code == 200
        assert "'=SUM(1,2)" in ledger_csv.content.decode()

        # 6. Print / Save PDF Statement returns HTTP 200 with @media print and NO raw driver_id
        print_resp = client.get(
            reverse("savings:ledger_print", kwargs={"hack_license": "HACK8801"})
            + "?date_from=2026-02-01&date_to=2026-03-31"
        )
        assert print_resp.status_code == 200
        print_body = print_resp.content.decode()
        assert "@media print" in print_body
        assert "window.print()" in print_body
        assert "Samuel A Positive" in print_body
        assert "HACK8801" in print_body
        assert "$400.00" in print_body
        assert "driver_id" not in print_body.lower()
        assert "8801" not in print_body.replace("HACK8801", "")
    finally:
        _cleanup_savings_fixture(seeded_pos_mirror)


@pytest.mark.django_db
def test_ops_dashboard_negative_savings_card_visibility(client, seeded_pos_mirror):
    _seed_savings_fixture(seeded_pos_mirror)
    ops_savings = _make_user("ops_savings_only", "Operations", modules=["savings"])
    assert client.login(username=ops_savings.username, password="StrongPass#2026!")

    try:
        # 1. With negative balances present, /ops/ renders red Negative Driver Savings card
        resp_neg = client.get("/ops/")
        assert resp_neg.status_code == 200
        cards = {c["key"]: c for c in resp_neg.context["attention_cards"]}
        assert "negative_driver_savings" in cards
        card = cards["negative_driver_savings"]
        assert card["severity"] == "red"
        assert card["count"] == 2
        assert card["url"] == reverse("savings:dashboard") + "?tab=negative"
        assert "2 drivers with negative balance" in card["details"]
        assert "-$450.00" in " ".join(card["details"])

        # 2. Clear negative balances -> /ops/ hides Negative Driver Savings card (All Clear)
        from apps.core.cache_utils import invalidate_ops_dashboard_cache

        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "DELETE FROM pos_mirror.pos_savings_transactions WHERE hack_license IN ('HACK8802', 'HACK8803');"
            )
        seeded_pos_mirror.commit()
        invalidate_ops_dashboard_cache()

        resp_clean = client.get("/ops/")
        assert resp_clean.status_code == 200
        cards_clean = {c["key"]: c for c in resp_clean.context["attention_cards"]}
        assert "negative_driver_savings" not in cards_clean
        assert 'data-dashboard-state="all-clear"' in resp_clean.content.decode()

        # Dashboard also defaults to "summary" tab when negative_count == 0
        dash_clean = client.get(reverse("savings:dashboard"))
        assert dash_clean.status_code == 200
        assert dash_clean.context["tab"] == "summary"
    finally:
        _cleanup_savings_fixture(seeded_pos_mirror)


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["Operations", "Read-Only"])
def test_savings_module_rbac_enforced_for_non_admins_and_admin_has_automatic_access(
    client, role, seeded_pos_mirror
):
    _seed_savings_fixture(seeded_pos_mirror)
    user_no_access = _make_user(f"no_sav_{role.lower().replace('-', '_')}", role, modules=[])
    admin = _make_user(f"admin_sav_{role.lower().replace('-', '_')}", "Admin")

    endpoints = [
        reverse("savings:dashboard"),
        reverse("savings:export"),
        reverse("savings:ledger_lookup") + "?hack=HACK8801",
        reverse("savings:ledger", kwargs={"hack_license": "HACK8801"}),
        reverse("savings:ledger_export", kwargs={"hack_license": "HACK8801"}),
        reverse("savings:ledger_print", kwargs={"hack_license": "HACK8801"}),
    ]

    try:
        # Non-admin without 'savings' module -> 403 on all endpoints, no sidebar link, no /ops/ card
        assert client.login(username=user_no_access.username, password="StrongPass#2026!")
        ops_resp = client.get("/ops/")
        assert ops_resp.status_code == 200
        assert reverse("savings:dashboard") not in ops_resp.content.decode()
        assert "negative_driver_savings" not in {
            c["key"] for c in ops_resp.context["attention_cards"]
        }
        for url in endpoints:
            assert client.get(url).status_code == 403

        # Grant 'savings' module -> 200/302 allowed and sidebar link visible
        StaffModuleAccess.objects.create(user=user_no_access, module_key="savings")
        ops_granted = client.get("/ops/")
        assert reverse("savings:dashboard") in ops_granted.content.decode()
        assert client.get(reverse("savings:dashboard")).status_code == 200
        assert client.get(
            reverse("savings:ledger", kwargs={"hack_license": "HACK8801"})
        ).status_code == 200
        assert client.get(
            reverse("savings:ledger_print", kwargs={"hack_license": "HACK8801"})
        ).status_code == 200

        # Admin automatically has full access without explicit StaffModuleAccess rows
        client.logout()
        assert client.login(username=admin.username, password="StrongPass#2026!")
        assert client.get(reverse("savings:dashboard")).status_code == 200
        assert client.get(
            reverse("savings:ledger_print", kwargs={"hack_license": "HACK8801"})
        ).status_code == 200
    finally:
        _cleanup_savings_fixture(seeded_pos_mirror)
