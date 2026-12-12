from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.balances.services import create_weekly_balance_sheet, get_enriched_sheet_data
from apps.core.models import AuditLog, StaffModuleAccess, User
from sync_worker.sync_pos import (
    ensure_pos_balance_tables,
    ensure_pos_savings_transactions_table,
)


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
    for key in modules or []:
        StaffModuleAccess.objects.get_or_create(user=user, module_key=key)
    return user


def _seed_balances_mirror(pg_conn) -> None:
    """
    Seed isolated pos_mirror rows for Driver Balances testing:
    - HACK9001 (1B01 -> moved to 4V24 live): balance -1927.47, CC 2500.00 (CC IS COVERING!), inst 400.00, savings 350.00
    - HACK9002 (2B02): balance -850.00, CC 200.00 (NOT covered), inst 125.00, savings -50.00
    - HACK9003 (3B03): balance -320.00, CC 0.00 (NOT covered), inst 0.00, savings 0.00
    """
    with pg_conn.cursor() as cur:
        ensure_pos_savings_transactions_table(cur)
        ensure_pos_balance_tables(cur)
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics;")
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions WHERE driver_id BETWEEN 9001 AND 9009;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9001 AND 9009;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 9001 switched medallions from 1B01 -> 4V24 since Monday!
                (9001, "Victor", "Covered", "HACK9001", datetime(2022, 3, 15, 0, 0), 0, "4V24", "DOV"),
                (9002, "=Formula", "Unpaid", "HACK9002", datetime(2024, 6, 1, 0, 0), 0, "2B02", "WKLY"),
                (9003, "Clara", "Cleared", "HACK9003", datetime(2023, 1, 10, 0, 0), 0, "3B03", "MANAGER"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_balances (
                balance_date, medallion_no, driver_name, hack_license,
                balance, lease_type, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (date(2026, 12, 14), "2B02", "=Formula Unpaid", "HACK9002", Decimal("-850.00"), "WKLY"),
                (date(2026, 12, 14), "1B01", "Victor Covered", "HACK9001", Decimal("-1927.47"), "DOV"),
                (date(2026, 12, 14), "3B03", "Clara Cleared", "HACK9003", Decimal("-320.00"), "MANAGER"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_live_metrics (
                hack_license, medallion_no, cc_unsettled_7d, installments_remaining, synced_at
            )
            VALUES (%s, %s, %s, %s, NOW());
            """,
            [
                ("HACK9001", "4V24", Decimal("2500.00"), Decimal("400.00")),
                ("HACK9002", "2B02", Decimal("200.00"), Decimal("125.00")),
                ("HACK9003", "3B03", Decimal("0.00"), Decimal("0.00")),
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
                (9001, datetime(2026, 11, 1, 9, 0), Decimal("350.00"), "S-9001", "Victor Covered", "HACK9001"),
                (9002, datetime(2026, 11, 1, 9, 0), Decimal("-50.00"), "S-9002", "=Formula Unpaid", "HACK9002"),
            ],
        )
    pg_conn.commit()


def _cleanup_balances_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances;")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics;")
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions WHERE driver_id BETWEEN 9001 AND 9009;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9001 AND 9009;")
    pg_conn.commit()


@pytest.mark.django_db
def test_create_weekly_balance_sheet_snapshot_order_idempotency_and_command(seeded_pos_mirror):
    _seed_balances_mirror(seeded_pos_mirror)
    try:
        monday = date(2026, 12, 14)

        # 1. Dry-run management command checks freshness & reports 3 rows without writing
        dry_out = StringIO()
        call_command("create_weekly_balances", "--date", "2026-12-14", "--dry-run", stdout=dry_out)
        assert "Would create new WeeklyBalanceSheet with 3 rows." in dry_out.getvalue()
        assert WeeklyBalanceSheet.objects.count() == 0

        # 2. Live management command creates sheet sorted most-negative first
        live_out = StringIO()
        call_command("create_weekly_balances", "--date", "2026-12-14", stdout=live_out)
        assert "[OK]" in live_out.getvalue()
        sheet = WeeklyBalanceSheet.objects.get(week_date=monday)
        assert sheet.title == "Week of Dec 14, 2026"
        assert sheet.is_auto_created is True

        entries = list(sheet.entries.all())
        assert [e.hack_license for e in entries] == ["HACK9001", "HACK9002", "HACK9003"]
        assert [e.monday_balance for e in entries] == [
            Decimal("-1927.47"),
            Decimal("-850.00"),
            Decimal("-320.00"),
        ]

        # Staff adds a note & marks entry PAID_FULL
        first_entry = entries[0]
        first_entry.payment_status = WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        first_entry.amount_paid_note = "PAID FULL"
        first_entry.notes = "Paid via Zelle Monday afternoon"
        first_entry.save()

        # 3. Repeating create_weekly_balance_sheet for same date is idempotent and preserves staff edits
        same_sheet, created, _ = create_weekly_balance_sheet(week_date=monday)
        assert created is False
        assert same_sheet.pk == sheet.pk
        first_entry.refresh_from_db()
        assert first_entry.payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        assert first_entry.notes == "Paid via Zelle Monday afternoon"

        # 4. Stale heartbeat aborts create_weekly_balances cleanly for a new date
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                "UPDATE pos_mirror.pos_sync_heartbeat SET last_success_at = NOW() - INTERVAL '30 minutes';"
            )
        seeded_pos_mirror.commit()
        err_out = StringIO()
        call_command("create_weekly_balances", "--date", "2026-12-21", stderr=err_out)
        assert "[ABORTED]" in err_out.getvalue()
        assert not WeeklyBalanceSheet.objects.filter(week_date=date(2026, 12, 21)).exists()
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("UPDATE pos_mirror.pos_sync_heartbeat SET last_success_at = NOW(), status = 'OK';")
        seeded_pos_mirror.commit()
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_enriched_sheet_data_joins_live_metrics_savings_medallion_change_and_prev_notes(
    seeded_pos_mirror,
):
    _seed_balances_mirror(seeded_pos_mirror)
    try:
        # Prior week sheet with a note on HACK9002
        prev_sheet = WeeklyBalanceSheet.objects.create(week_date=date(2026, 12, 7))
        WeeklyBalanceEntry.objects.create(
            sheet=prev_sheet,
            medallion_no="2B02",
            driver_name="=Formula Unpaid",
            hack_license="HACK9002",
            monday_balance=Decimal("-600.00"),
            lease_type="WKLY",
            notes="Promised $300 by Friday",
        )

        # Current week sheet from live mirror
        sheet, created, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        assert created is True

        # Simulate HACK9003 paying off in Bekman's mid-week (disappears from live PosDriverBalance)
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license = 'HACK9003';")
        seeded_pos_mirror.commit()

        data = get_enriched_sheet_data(sheet)
        rows_by_hack = {r["hack_license"]: r for r in data["rows"]}

        # HACK9001: CC 2500 > 1927.47 -> cc_is_covering=True; medallion changed 1B01 -> 4V24
        r1 = rows_by_hack["HACK9001"]
        assert r1["cc_unsettled_7d"] == Decimal("2500.00")
        assert r1["installments_remaining"] == Decimal("400.00")
        assert r1["savings_balance"] == Decimal("350.00")
        assert r1["cc_is_covering"] is True
        assert r1["current_medallion"] == "4V24"
        assert r1["medallion_changed"] is True
        assert r1["driver_since"].date() == date(2022, 3, 15)
        assert r1["cleared_in_bekmans"] is False

        # HACK9002: CC 200 < 850 -> cc_is_covering=False; carries previous_week_note
        r2 = rows_by_hack["HACK9002"]
        assert r2["cc_is_covering"] is False
        assert r2["savings_balance"] == Decimal("-50.00")
        assert r2["previous_week_note"] == "Promised $300 by Friday"

        # HACK9003: cleared in live Bekman's
        r3 = rows_by_hack["HACK9003"]
        assert r3["cleared_in_bekmans"] is True

        # KPIs
        kpis = data["kpis"]
        assert kpis["total_drivers"] == 3
        assert kpis["unpaid_count"] == 3
        assert kpis["paid_full_count"] == 0
        assert kpis["cc_covering_count"] == 1
        assert kpis["unpaid_not_covered_count"] == 2
        assert kpis["total_monday_balance"] == Decimal("-3097.47")
        assert kpis["open_balance_total"] == Decimal("-3097.47")
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_htmx_entry_update_oob_kpis_audit_log_and_rbac(client, seeded_pos_mirror):
    _seed_balances_mirror(seeded_pos_mirror)
    no_access = _make_user("ops_no_bal", "Operations", modules=[])
    ro_user = _make_user("ro_bal", "Read-Only", modules=["balances"])
    ops_user = _make_user("ops_bal", "Operations", modules=["balances", "savings"])
    admin = _make_user("admin_bal", "Admin")

    try:
        sheet, _, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        entry1 = sheet.entries.get(hack_license="HACK9001")
        entry2 = sheet.entries.get(hack_license="HACK9002")

        # 1. Non-admin without balances module -> 403 everywhere, no sidebar link
        assert client.login(username=no_access.username, password="StrongPass#2026!")
        assert reverse("balances:dashboard") not in client.get("/ops/").content.decode()
        assert client.get(reverse("balances:dashboard")).status_code == 403
        assert client.get(reverse("balances:export")).status_code == 403
        assert client.post(reverse("balances:create_sheet"), {}).status_code == 403
        assert client.post(
            reverse("balances:update_entry", kwargs={"pk": entry1.pk}), {}
        ).status_code == 403
        assert client.post(
            reverse("balances:delete_sheet", kwargs={"pk": sheet.pk})
        ).status_code == 403

        # 2. Read-Only WITH balances -> 200 on dashboard & CSV (formula sanitized), 403 on mutations
        client.logout()
        assert client.login(username=ro_user.username, password="StrongPass#2026!")
        assert client.get(reverse("balances:dashboard")).status_code == 200
        csv_resp = client.get(reverse("balances:export") + "?week=2026-12-14")
        assert csv_resp.status_code == 200
        assert "'=Formula Unpaid" in csv_resp.content.decode()
        assert client.post(reverse("balances:create_sheet"), {"week_date": "2026-12-21"}).status_code == 403
        assert client.post(
            reverse("balances:update_entry", kwargs={"pk": entry1.pk}),
            {"quick_action": "toggle_paid_full"},
        ).status_code == 403
        assert client.post(
            reverse("balances:delete_sheet", kwargs={"pk": sheet.pk})
        ).status_code == 403

        # 3. Operations WITH balances + savings -> HTMX quick PAID_FULL + partial update + OOB KPIs, 403 on delete
        client.logout()
        assert client.login(username=ops_user.username, password="StrongPass#2026!")
        dash_body = client.get(reverse("balances:dashboard")).content.decode()
        assert reverse("savings:ledger", kwargs={"hack_license": "HACK9001"}) in dash_body
        assert "CC IS COVERING" in dash_body
        assert "Now: 4V24" in dash_body

        # Quick Paid Full toggle via HTMX
        resp_paid = client.post(
            reverse("balances:update_entry", kwargs={"pk": entry1.pk}),
            {"quick_action": "toggle_paid_full"},
            HTTP_HX_REQUEST="true",
        )
        assert resp_paid.status_code == 200
        entry1.refresh_from_db()
        assert entry1.payment_status == WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        assert entry1.amount_paid_note == "PAID FULL"
        assert entry1.updated_by == ops_user
        paid_html = resp_paid.content.decode()
        assert f'id="balance-row-{entry1.pk}"' in paid_html
        assert "bg-amber-50/80" in paid_html
        assert 'id="balances-kpi-strip"' in paid_html
        assert 'hx-swap-oob="true"' in paid_html

        # Inline partial payment + notes via HTMX
        resp_partial = client.post(
            reverse("balances:update_entry", kwargs={"pk": entry2.pk}),
            {
                "payment_status": "PARTIAL",
                "amount_paid_note": "PAID $300",
                "notes": "Paying remaining $550 Wednesday",
            },
            HTTP_HX_REQUEST="true",
        )
        assert resp_partial.status_code == 200
        entry2.refresh_from_db()
        assert entry2.payment_status == WeeklyBalanceEntry.PaymentStatus.PARTIAL
        assert entry2.amount_paid_note == "PAID $300"
        assert entry2.notes == "Paying remaining $550 Wednesday"

        assert AuditLog.objects.filter(
            module="balances", action="BALANCE_ENTRY_UPDATED", actor=ops_user
        ).count() == 2

        # Operations cannot delete a weekly sheet
        assert client.post(
            reverse("balances:delete_sheet", kwargs={"pk": sheet.pk})
        ).status_code == 403

        # 4. Admin can delete a weekly sheet cleanly with AuditLog
        client.logout()
        assert client.login(username=admin.username, password="StrongPass#2026!")
        assert client.post(
            reverse("balances:delete_sheet", kwargs={"pk": sheet.pk})
        ).status_code == 302
        assert not WeeklyBalanceSheet.objects.filter(pk=sheet.pk).exists()
        assert AuditLog.objects.filter(
            module="balances",
            record_id=str(sheet.pk),
            action="WEEKLY_BALANCE_SHEET_DELETED",
        ).exists()
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_ops_scorecard_driver_balances_card_visibility_and_severity(client, seeded_pos_mirror):
    _seed_balances_mirror(seeded_pos_mirror)
    ops_bal = _make_user("ops_bal_scorecard", "Operations", modules=["balances"])
    assert client.login(username=ops_bal.username, password="StrongPass#2026!")

    try:
        # 1. No weekly sheet yet -> card hidden (All Clear)
        resp_none = client.get("/ops/")
        assert resp_none.status_code == 200
        assert "driver_balances" not in {
            c["key"] for c in resp_none.context["attention_cards"]
        }
        assert 'data-dashboard-state="all-clear"' in resp_none.content.decode()

        # 2. Create weekly sheet with unpaid drivers NOT covered by CC -> RED card
        sheet, _, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        resp_red = client.get("/ops/")
        cards_red = {c["key"]: c for c in resp_red.context["attention_cards"]}
        assert cards_red["driver_balances"]["severity"] == "red"
        assert cards_red["driver_balances"]["count"] == 3
        assert cards_red["driver_balances"]["url"] == reverse("balances:dashboard")
        assert "2 not covered by 7d CC" in cards_red["driver_balances"]["details"]

        # 3. Mark the 2 non-covered drivers PAID_FULL, leaving only HACK9001 (covered by CC) -> AMBER card
        sheet.entries.filter(hack_license__in=["HACK9002", "HACK9003"]).update(
            payment_status=WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        )
        resp_amber = client.get("/ops/")
        cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
        assert cards_amber["driver_balances"]["severity"] == "amber"
        assert cards_amber["driver_balances"]["count"] == 1

        # 4. Mark all entries PAID_FULL -> card disappears completely (All Clear)
        sheet.entries.update(payment_status=WeeklyBalanceEntry.PaymentStatus.PAID_FULL)
        resp_clear = client.get("/ops/")
        assert "driver_balances" not in {
            c["key"] for c in resp_clear.context["attention_cards"]
        }
        assert 'data-dashboard-state="all-clear"' in resp_clear.content.decode()
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)
