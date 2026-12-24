import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.balances.services import (
    create_weekly_balance_sheet,
    get_current_week_monday,
    get_enriched_sheet_data,
)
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
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["balances", "savings", "contracts", "driver_audit", "hack_ups", "check_ins", "driver_requests", "sms"]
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
        assert r1["open_cc"] == Decimal("2500.00")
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
        assert client.get(reverse("balances:print")).status_code == 403
        assert client.post(reverse("balances:start_week"), {}).status_code == 403
        assert client.post(reverse("balances:create_sheet"), {}).status_code == 403
        assert client.post(
            reverse("balances:update_entry", kwargs={"pk": entry1.pk}), {}
        ).status_code == 403
        assert client.post(
            reverse("balances:delete_sheet", kwargs={"pk": sheet.pk})
        ).status_code == 403

        # 2. Read-Only WITH balances -> 200 on dashboard, print & CSV (formula sanitized), 403 on mutations
        client.logout()
        assert client.login(username=ro_user.username, password="StrongPass#2026!")
        assert client.get(reverse("balances:dashboard")).status_code == 200
        assert client.get(reverse("balances:print") + "?week=2026-12-14").status_code == 200
        csv_resp = client.get(reverse("balances:export") + "?week=2026-12-14")
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode()
        assert "'=Formula Unpaid" in csv_text
        assert "Open CC" in csv_text
        assert "7d CC" not in csv_text
        assert client.post(reverse("balances:start_week"), {}).status_code == 403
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
        assert "bg-yellow-200" in paid_html
        assert 'id="balances-kpi-strip"' in paid_html
        assert 'hx-swap-oob="true"' in paid_html

        # Inline partial payment + notes via HTMX -> full-row blue highlight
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
        assert "bg-blue-100" in resp_partial.content.decode()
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
        assert "2 not covered by Open CC" in cards_red["driver_balances"]["details"]

        # 3. Mark the 2 non-covered drivers PAID_FULL, leaving only HACK9001 (covered by CC) -> AMBER card
        from apps.core.cache_utils import invalidate_ops_dashboard_cache

        sheet.entries.filter(hack_license__in=["HACK9002", "HACK9003"]).update(
            payment_status=WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        )
        invalidate_ops_dashboard_cache()
        resp_amber = client.get("/ops/")
        cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
        assert cards_amber["driver_balances"]["severity"] == "amber"
        assert cards_amber["driver_balances"]["count"] == 1
        assert "All unpaid drivers covered by Open CC" in cards_amber["driver_balances"]["details"]

        # 4. Mark all entries PAID_FULL -> card disappears completely (All Clear)
        sheet.entries.update(payment_status=WeeklyBalanceEntry.PaymentStatus.PAID_FULL)
        invalidate_ops_dashboard_cache()
        resp_clear = client.get("/ops/")
        assert "driver_balances" not in {
            c["key"] for c in resp_clear.context["attention_cards"]
        }
        assert 'data-dashboard-state="all-clear"' in resp_clear.content.decode()
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_start_current_week_sheet_one_click_no_date_picker_and_monday_normalization(
    client, seeded_pos_mirror
):
    _seed_balances_mirror(seeded_pos_mirror)
    ops_user = _make_user("ops_bal_startweek", "Operations", modules=["balances"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # 1. Passing a Wednesday normalizes cleanly to that week's Monday
        wednesday_sheet, created, _ = create_weekly_balance_sheet(
            week_date=date(2026, 12, 16)
        )
        assert created is True
        assert wednesday_sheet.week_date == date(2026, 12, 14)
        wednesday_sheet.delete()

        current_monday = get_current_week_monday()
        assert current_monday.weekday() == 0

        # 2. Before current week exists: 1-click Start button visible, NO date picker
        resp_before = client.get(reverse("balances:dashboard"))
        assert resp_before.status_code == 200
        body_before = resp_before.content.decode()
        assert "Start New Weekly Sheet" in body_before
        assert reverse("balances:start_week") in body_before
        assert 'type="date"' not in body_before
        assert "Current Week Active" not in body_before

        # 3. 1-click POST creates current week's Monday sheet
        resp_start = client.post(reverse("balances:start_week"))
        assert resp_start.status_code == 302
        sheet = WeeklyBalanceSheet.objects.get(week_date=current_monday)
        assert sheet.entries.count() == 3

        # Mark an entry edited so we can prove repeat POST is idempotent
        entry = sheet.entries.get(hack_license="HACK9001")
        entry.notes = "Keep this note"
        entry.save()

        # 4. Repeat POST is idempotent (no duplicate sheet, edits preserved)
        resp_repeat = client.post(reverse("balances:start_week"))
        assert resp_repeat.status_code == 302
        assert WeeklyBalanceSheet.objects.filter(week_date=current_monday).count() == 1
        entry.refresh_from_db()
        assert entry.notes == "Keep this note"

        # 5. Once current week exists: Start button hidden, green "Current Week Active" badge shown
        resp_after = client.get(reverse("balances:dashboard"))
        assert resp_after.status_code == 200
        body_after = resp_after.content.decode()
        assert "Current Week Active" in body_after
        assert "Start New Weekly Sheet" not in body_after
        assert 'type="date"' not in body_after
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_min_owed_filter_dashboard_kpis_htmx_csv_and_print(client, seeded_pos_mirror):
    _seed_balances_mirror(seeded_pos_mirror)
    # Add a 4th small-balance driver (-95.00) to test min_owed=150 filtering
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (9004, 'Small', 'Owed', 'HACK9004', '2024-01-01', 0, '4B04', 'WKLY', NOW());
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_balances (
                balance_date, medallion_no, driver_name, hack_license,
                balance, lease_type, synced_at
            )
            VALUES ('2026-12-14', '4B04', 'Small Owed', 'HACK9004', -95.00, 'WKLY', NOW());
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_live_metrics (
                hack_license, medallion_no, cc_unsettled_7d, installments_remaining, synced_at
            )
            VALUES ('HACK9004', '4B04', 0.00, 0.00, NOW());
            """
        )
    seeded_pos_mirror.commit()

    ops_user = _make_user("ops_bal_minowed", "Operations", modules=["balances"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        sheet, _, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        assert sheet.entries.count() == 4

        # Both positive (150) and negative (-150) inputs normalize identically
        for param_val in ("150", "-150"):
            resp = client.get(
                reverse("balances:dashboard") + f"?week=2026-12-14&min_owed={param_val}"
            )
            assert resp.status_code == 200
            html = resp.content.decode()
            assert "HACK9001" in html
            assert "HACK9002" in html
            assert "HACK9003" in html
            assert "HACK9004" not in html
            assert "Showing 3 of 4 drivers" in html
            assert resp.context["kpis"]["total_drivers"] == 3
            assert resp.context["kpis"]["total_unfiltered"] == 4
            assert resp.context["kpis"]["is_min_owed_active"] is True

        # HTMX row update preserves min_owed scope in OOB KPI strip
        entry1 = sheet.entries.get(hack_license="HACK9001")
        resp_htmx = client.post(
            reverse("balances:update_entry", kwargs={"pk": entry1.pk}),
            {"quick_action": "toggle_paid_full", "min_owed": "150"},
            HTTP_HX_REQUEST="true",
        )
        assert resp_htmx.status_code == 200
        htmx_html = resp_htmx.content.decode()
        assert "Showing 3 of 4 drivers" in htmx_html
        assert 'hx-swap-oob="true"' in htmx_html

        # CSV export respects min_owed
        csv_resp = client.get(
            reverse("balances:export") + "?week=2026-12-14&min_owed=150"
        )
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode()
        assert "HACK9001" in csv_text
        assert "HACK9002" in csv_text
        assert "HACK9003" in csv_text
        assert "HACK9004" not in csv_text

        # Print view respects min_owed (including negative input)
        print_resp = client.get(
            reverse("balances:print") + "?week=2026-12-14&min_owed=-150"
        )
        assert print_resp.status_code == 200
        print_html = print_resp.content.decode()
        assert "HACK9001" in print_html
        assert "HACK9002" in print_html
        assert "HACK9003" in print_html
        assert "HACK9004" not in print_html
        assert "Showing 3 of 4 drivers" in print_html
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_full_row_color_highlighting_and_colored_landscape_print_view(
    client, seeded_pos_mirror
):
    _seed_balances_mirror(seeded_pos_mirror)
    # Add 4th driver who is UNPAID + CC covering so all 4 states appear simultaneously:
    # HACK9001 -> PAID_FULL (bg-yellow-200 / #FEF08A)
    # HACK9002 -> PARTIAL (bg-blue-100 / #DBEAFE)
    # HACK9003 -> UNPAID + CC NOT covering (bg-red-100 / #FEE2E2)
    # HACK9004 -> UNPAID + CC covering (bg-green-100 / #DCFCE7)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, hack_license, date_hire,
                status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (9004, 'Green', 'Covered', 'HACK9004', '2024-02-01', 0, '4B04', 'DOV', NOW());
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_balances (
                balance_date, medallion_no, driver_name, hack_license,
                balance, lease_type, synced_at
            )
            VALUES ('2026-12-14', '4B04', 'Green Covered', 'HACK9004', -400.00, 'DOV', NOW());
            """
        )
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_driver_live_metrics (
                hack_license, medallion_no, cc_unsettled_7d, installments_remaining, synced_at
            )
            VALUES ('HACK9004', '4B04', 900.00, 0.00, NOW());
            """
        )
    seeded_pos_mirror.commit()

    ops_user = _make_user("ops_bal_colors", "Operations", modules=["balances"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        sheet, _, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        e1 = sheet.entries.get(hack_license="HACK9001")
        e2 = sheet.entries.get(hack_license="HACK9002")
        e3 = sheet.entries.get(hack_license="HACK9003")
        e4 = sheet.entries.get(hack_license="HACK9004")

        e1.payment_status = WeeklyBalanceEntry.PaymentStatus.PAID_FULL
        e1.amount_paid_note = "PAID FULL"
        e1.save()

        e2.payment_status = WeeklyBalanceEntry.PaymentStatus.PARTIAL
        e2.amount_paid_note = "PAID $200"
        e2.save()

        # 1. Dashboard renders exact full-row highlight class on each <tr> and Row Legend
        dash_resp = client.get(reverse("balances:dashboard") + "?week=2026-12-14")
        assert dash_resp.status_code == 200
        dash_html = dash_resp.content.decode()
        assert "Open CC" in dash_html
        assert "7d CC" not in dash_html
        assert "Row Legend:" in dash_html
        assert "Print List" in dash_html

        expected_row_classes = {
            e1.pk: "bg-yellow-200",
            e2.pk: "bg-blue-100",
            e3.pk: "bg-red-100",
            e4.pk: "bg-green-100",
        }
        for pk, css_class in expected_row_classes.items():
            tr_match = re.search(rf'<tr[^>]*id="balance-row-{pk}"[^>]*>', dash_html)
            assert tr_match is not None, f"Row {pk} not found"
            assert css_class in tr_match.group(0), (
                f"Expected {css_class} on row {pk}, got: {tr_match.group(0)}"
            )

        # 2. Standalone Colored Landscape Print View
        print_resp = client.get(reverse("balances:print") + "?week=2026-12-14")
        assert print_resp.status_code == 200
        print_html = print_resp.content.decode()

        assert "size: landscape" in print_html
        assert "print-color-adjust: exact" in print_html
        assert "Open CC" in print_html
        assert "7d CC" not in print_html
        for hex_color in ("#FEF08A", "#DBEAFE", "#DCFCE7", "#FEE2E2"):
            assert hex_color in print_html

        # Zero form controls anywhere on print page, and zero buttons inside the table
        assert "<input" not in print_html
        assert "<select" not in print_html
        table_match = re.search(r"<table[\s\S]*?</table>", print_html)
        assert table_match is not None
        assert "<button" not in table_match.group(0)
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_balances_not_covered_kpi_and_oob_active_state(client, seeded_pos_mirror):
    _seed_balances_mirror(seeded_pos_mirror)
    ops_user = _make_user("ops_bal_notcov", "Operations", modules=["balances"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        sheet, _, _ = create_weekly_balance_sheet(week_date=date(2026, 12, 14))
        enriched = get_enriched_sheet_data(sheet)
        # HACK9001, HACK9002, HACK9003 have cc_is_covering=False (seeded balance -500/-200/-300 vs 7d cc)
        expected_not_cov = sum(1 for r in enriched["rows"] if not r["cc_is_covering"])
        assert enriched["kpis"]["not_covered_count"] == expected_not_cov

        entry = sheet.entries.get(hack_license="HACK9001")
        resp = client.post(
            reverse("balances:update_entry", kwargs={"pk": entry.pk}),
            {"payment_status": "PAID_FULL", "amount_paid_note": "PAID FULL"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_CURRENT_URL="http://testserver/balances/?week=2026-12-14&status=not_covered",
        )
        assert resp.status_code == 200
        body = resp.content.decode()
        assert 'id="balances-kpi-strip"' in body
        assert "status=not_covered" in body
        assert "ring-2 ring-slate-900" in body
    finally:
        _cleanup_balances_mirror(seeded_pos_mirror)


def _seed_at_risk_mirror(pg_conn) -> None:
    """
    Seed isolated pos_mirror rows for At-Risk Next Week tests (driver_ids 9101..9105, taxi_ids 9101..9105):
    - 9A01 (HACK9101, DOV, phone 9175551101): live balance -400, lease 900 + inst 100 (amt_left 250) + savings 50 = 1000 wkly (ex savings), open CC 200 -> HIGH RISK (carryover not covered)
    - 9A02 (HACK9102, WKLY, phone 9175551102): live balance 0, lease 900, open CC 0 -> HIGH RISK ($0 CC midweek)
    - 9A03 (HACK9103, DOV, phone 9175551103): live balance 0, lease 1100 - discount 100 = 1000 wkly, open CC 400 -> WATCH (70% pace on Thu, short 600)
    - 9A04 (HACK9104, MOD, phone 9175551104): live balance 0, lease 900, open CC 1050 -> ON TRACK (+150)
    - 9A05 (HACK9105, WKLY, NO phone): live balance 0, no active presets -> NO PRESET
    """
    with pg_conn.cursor() as cur:
        ensure_pos_savings_transactions_table(cur)
        ensure_pos_balance_tables(cur)
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license LIKE 'HACK910%';")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license LIKE 'HACK910%';")
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id BETWEEN 91001 AND 91099;")
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions WHERE driver_id BETWEEN 9101 AND 9109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9101 AND 9109;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9101 AND 9109;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, status_id, status, owner_id, owner_name, synced_at
            )
            VALUES (%s, %s, 0, 'ACTIVE', 1, 'QML Test Owner', NOW());
            """,
            [
                (9101, "9A01"),
                (9102, "9A02"),
                (9103, "9A03"),
                (9104, "9A04"),
                (9105, "9A05"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, cell_phone, hack_license, date_hire,
                status_id, balance, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s, %s, NOW());
            """,
            [
                (9101, "=High", "Carryover", "9175551101", "HACK9101", datetime(2023, 1, 1), Decimal("-400.00"), "9A01", "DOV"),
                (9102, "Zero", "Card", "9175551102", "HACK9102", datetime(2023, 2, 1), Decimal("0.00"), "9A02", "WKLY"),
                (9103, "Watch", "Driver", "9175551103", "HACK9103", datetime(2023, 3, 1), Decimal("0.00"), "9A03", "DOV"),
                (9104, "Covered", "Mod", "9175551104", "HACK9104", datetime(2023, 4, 1), Decimal("0.00"), "9A04", "MOD"),
                (9105, "NoPreset", "NoPhone", "", "HACK9105", datetime(2023, 5, 1), Decimal("0.00"), "9A05", "WKLY"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_balances (
                balance_date, medallion_no, driver_name, hack_license, balance, lease_type, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                (date(2026, 12, 14), "9A01", "=High Carryover", "HACK9101", Decimal("-400.00"), "DOV"),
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
                ("HACK9101", "9A01", Decimal("200.00"), Decimal("250.00")),
                ("HACK9102", "9A02", Decimal("0.00"), Decimal("0.00")),
                ("HACK9103", "9A03", Decimal("400.00"), Decimal("0.00")),
                ("HACK9104", "9A04", Decimal("1050.00"), Decimal("0.00")),
                ("HACK9105", "9A05", Decimal("0.00"), Decimal("0.00")),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, per_type, total_amount, amount_left, pause, deleted, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 9101: Lease 900 + Installment 100 (left 250) + Savings 50 + Paused 200 (ignored)
                (91001, 9101, 1, "MEDALLION LEASE", Decimal("900.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
                (91002, 9101, 1094, "INSTALLMENT", Decimal("100.00"), "WEEKLY", Decimal("500.00"), Decimal("250.00"), False, False),
                (91003, 9101, 1101, "SAVINGS", Decimal("50.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
                (91004, 9101, 50, "PAUSED FEE", Decimal("200.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), True, False),
                # 9102: Lease 900
                (91005, 9102, 1, "MEDALLION LEASE", Decimal("900.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
                # 9103: Lease 1100 + negative discount -100 = 1000 weekly
                (91006, 9103, 1, "MEDALLION LEASE", Decimal("1100.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
                (91007, 9103, 99, "DISCOUNT", Decimal("-100.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
                # 9104: Lease 900
                (91008, 9104, 1, "MEDALLION LEASE", Decimal("900.00"), "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, False),
            ],
        )
    pg_conn.commit()


def _cleanup_at_risk_mirror(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_balances WHERE hack_license LIKE 'HACK910%';")
        cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics WHERE hack_license LIKE 'HACK910%';")
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets WHERE driver_preset_id BETWEEN 91001 AND 91099;")
        cur.execute("DELETE FROM pos_mirror.pos_savings_transactions WHERE driver_id BETWEEN 9101 AND 9109;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9101 AND 9109;")
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id BETWEEN 9101 AND 9109;")
    pg_conn.commit()


@pytest.mark.django_db
def test_at_risk_next_week_math_presets_pace_and_tiers(seeded_pos_mirror):
    from apps.balances.models import BalanceRiskSettings
    from apps.balances.services import get_at_risk_medallions_data

    _seed_at_risk_mirror(seeded_pos_mirror)
    try:
        # Thursday Dec 17, 2026 -> Day 4 of 7 (57% elapsed)
        thu = date(2026, 12, 17)
        data = get_at_risk_medallions_data(as_of=thu)
        assert data["days_elapsed"] == 4
        assert data["weekday_label"] == "Thu"

        by_med = {r["medallion_no"]: r for r in data["all_rows"]}

        # 9A01: live_balance -400, weekly 1000 (900 lease + 100 inst, savings 50 excluded, paused 200 excluded), open CC 200
        r1 = by_med["9A01"]
        assert r1["expected_weekly"] == Decimal("1000.00")
        assert r1["projected_net"] == Decimal("-1200.00")
        assert r1["shortfall"] == Decimal("1200.00")
        assert r1["risk_tier"] == "high"
        assert r1["is_flagged"] is True

        # 9A02: $0 Open CC on Thu (Day 4/7) -> high risk
        r2 = by_med["9A02"]
        assert r2["expected_weekly"] == Decimal("900.00")
        assert r2["shortfall"] == Decimal("900.00")
        assert r2["pace_pct"] == 0
        assert r2["risk_tier"] == "high"

        # 9A03: lease 1100 - discount 100 = 1000 weekly; Thu expected = 571.43; open CC 400 -> 70% pace -> watch
        r3 = by_med["9A03"]
        assert r3["expected_weekly"] == Decimal("1000.00")
        assert r3["shortfall"] == Decimal("600.00")
        assert r3["pace_pct"] == 70
        assert r3["risk_tier"] == "watch"
        assert r3["is_flagged"] is True

        # 9A04: open CC 1050 > 900 -> on_track (+150)
        r4 = by_med["9A04"]
        assert r4["projected_net"] == Decimal("150.00")
        assert r4["shortfall"] == Decimal("0.00")
        assert r4["risk_tier"] == "on_track"
        assert r4["is_flagged"] is False

        # 9A05: no active presets -> no_preset
        r5 = by_med["9A05"]
        assert r5["has_active_lease_preset"] is False
        assert r5["risk_tier"] == "no_preset"
        assert r5["has_phone"] is False

        # Enabling include_savings_presets adds $50 savings to 9A01 expected weekly
        cfg = BalanceRiskSettings.get_solo()
        cfg.include_savings_presets = True
        cfg.save()
        data_with_sav = get_at_risk_medallions_data(as_of=thu)
        by_med_sav = {r["medallion_no"]: r for r in data_with_sav["all_rows"]}
        assert by_med_sav["9A01"]["expected_weekly"] == Decimal("1050.00")
        assert by_med_sav["9A01"]["shortfall"] == Decimal("1250.00")

        # Excluding DOV lease type marks DOV rows as excluded / not flagged
        cfg.excluded_lease_types = "DOV"
        cfg.save()
        data_excl = get_at_risk_medallions_data(as_of=thu)
        by_med_excl = {r["medallion_no"]: r for r in data_excl["all_rows"]}
        assert by_med_excl["9A01"]["is_excluded_lease"] is True
        assert by_med_excl["9A01"]["is_flagged"] is False
    finally:
        _cleanup_at_risk_mirror(seeded_pos_mirror)


@pytest.mark.django_db
def test_at_risk_tab_dashboard_csv_settings_and_sms_dispatch_rbac(client, seeded_pos_mirror):
    from apps.balances.models import BalanceRiskSettings
    from apps.sms.models import JustCallSettings, SmsBatchJob, SmsMessageLog

    _seed_at_risk_mirror(seeded_pos_mirror)

    jc = JustCallSettings.get_solo()
    jc.is_enabled = True
    jc.from_number = "+17185550000"
    jc.set_api_key("test_api_key")
    jc.set_api_secret("test_api_secret")
    jc.save()

    no_access = _make_user("ops_no_ar", "Operations", modules=[])
    ro_user = _make_user("ro_ar", "Read-Only", modules=["balances"])
    ops_bal_only = _make_user("ops_bal_only_ar", "Operations", modules=["balances"])
    ops_bal_sms = _make_user("ops_bal_sms_ar", "Operations", modules=["balances", "sms"])
    admin = _make_user("admin_ar", "Admin")

    try:
        ar_url = reverse("balances:dashboard") + "?tab=at_risk"
        export_url = reverse("balances:at_risk_export")
        sms_url = reverse("balances:at_risk_send_sms")
        settings_url = reverse("balances:at_risk_settings")

        # 1. No access -> 403 everywhere
        assert client.login(username=no_access.username, password="StrongPass#2026!")
        assert client.get(ar_url).status_code == 403
        assert client.get(export_url).status_code == 403
        assert client.post(sms_url, {"medallions_csv": "9A01", "message_template": "Hi"}).status_code == 403
        assert client.post(settings_url, {}).status_code == 403

        # 2. Read-Only -> 200 on tab + CSV (sanitized), 403 on SMS & settings POST, no SMS button rendered
        client.logout()
        assert client.login(username=ro_user.username, password="StrongPass#2026!")
        ro_resp = client.get(ar_url + "&tier=all")
        assert ro_resp.status_code == 200
        ro_html = ro_resp.content.decode()
        assert "At-Risk Next Week" in ro_html
        assert "9A01" in ro_html
        assert "at-risk-sms-modal" not in ro_html
        csv_resp = client.get(export_url + "?tier=all")
        assert csv_resp.status_code == 200
        assert "'=High Carryover" in csv_resp.content.decode()
        assert client.post(sms_url, {"medallions_csv": "9A01", "message_template": "Hi"}).status_code == 403
        assert client.post(settings_url, {}).status_code == 403

        # 3. Operations with balances EDIT ONLY (no sms EDIT) -> 403 on SMS POST & settings POST
        client.logout()
        assert client.login(username=ops_bal_only.username, password="StrongPass#2026!")
        bal_only_html = client.get(ar_url).content.decode()
        assert "at-risk-sms-modal" not in bal_only_html
        assert client.post(sms_url, {"medallions_csv": "9A01", "message_template": "Hi"}).status_code == 403
        assert client.post(settings_url, {}).status_code == 403

        # 4. Operations with balances EDIT + sms EDIT -> can view modal & queue SMS batch cleanly
        client.logout()
        assert client.login(username=ops_bal_sms.username, password="StrongPass#2026!")
        bal_sms_html = client.get(ar_url + "&tier=all").content.decode()
        assert "at-risk-sms-modal" in bal_sms_html
        assert "Open in SMS Composer" in bal_sms_html

        resp_sms = client.post(
            sms_url,
            {
                "medallions_csv": "9A01,9A05",
                "message_template": "Hi {NAME}, med {MEDALLION} open CC {OPEN_CC}, due {WEEKLY_CHARGES}, short {SHORTFALL}.",
                "return_qs": "tab=at_risk&tier=all",
            },
        )
        assert resp_sms.status_code == 302
        job = SmsBatchJob.objects.filter(source=SmsBatchJob.Source.BATCH).order_by("-id").first()
        assert job is not None
        assert job.total_count == 1  # 9A05 skipped cleanly (missing phone)
        rec = job.recipients.get()
        assert rec.medallion_no == "9A01"
        assert rec.phone == "+19175551101"
        assert "$200.00" in rec.rendered_body
        assert "$1,000.00" in rec.rendered_body
        assert "$1,200.00" in rec.rendered_body
        assert AuditLog.objects.filter(
            module="balances",
            action="AT_RISK_SMS_QUEUED",
            actor=ops_bal_sms,
        ).exists()

        # Simulate SENT SmsMessageLog this week -> badge appears on At-Risk tab
        SmsMessageLog.objects.create(
            source=SmsMessageLog.Source.BATCH,
            label=job.label,
            batch_job=job,
            medallion_no="9A01",
            hack_license="HACK9101",
            driver_name="=High Carryover",
            phone="+19175551101",
            status=SmsMessageLog.Status.SENT,
            message_body=rec.rendered_body,
            sent_by=ops_bal_sms,
        )
        after_sent_html = client.get(ar_url + "&tier=all").content.decode()
        assert "Sent " in after_sent_html

        # Operations still cannot update Admin risk settings
        assert client.post(settings_url, {"min_shortfall_threshold": "200"}).status_code == 403

        # 5. Admin can update risk settings with AuditLog
        client.logout()
        assert client.login(username=admin.username, password="StrongPass#2026!")
        resp_cfg = client.post(
            settings_url,
            {
                "min_shortfall_threshold": "225",
                "high_risk_pace_pct": "55",
                "watch_pace_pct": "80",
                "include_savings_presets": "1",
                "excluded_lease_types": ["MOD"],
                "default_sms_template": "Med {MEDALLION} short {SHORTFALL}.",
            },
        )
        assert resp_cfg.status_code == 302
        cfg = BalanceRiskSettings.get_solo()
        assert cfg.min_shortfall_threshold == Decimal("225.00")
        assert cfg.high_risk_pace_pct == 55
        assert cfg.watch_pace_pct == 80
        assert cfg.include_savings_presets is True
        assert cfg.excluded_lease_types == "MOD"
        assert cfg.default_sms_template == "Med {MEDALLION} short {SHORTFALL}."
        assert AuditLog.objects.filter(
            module="balances",
            action="BALANCE_RISK_SETTINGS_UPDATED",
            actor=admin,
        ).exists()
    finally:
        _cleanup_at_risk_mirror(seeded_pos_mirror)
