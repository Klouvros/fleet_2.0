import csv
import html
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.core.models import StaffModuleAccess, User
from apps.driver_audit.services import get_driver_lease_audit
from apps.pos_mirror.models import PosDriver, PosDriverPreset
from sync_worker.seed_mock_pos import seed_mock_pos


def _make_user(
    username: str,
    role: str,
    *,
    modules: list[str] | None = None,
    is_superuser: bool = False,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
    )
    user.groups.add(group)
    level = (
        StaffModuleAccess.AccessLevel.EDIT
        if role in ("Admin", "Operations")
        else StaffModuleAccess.AccessLevel.READ_ONLY
    )
    keys = (
        ["driver_audit", "contracts", "savings", "hack_ups", "balances", "check_ins", "driver_requests", "sms"]
        if role == "Admin" and modules is None and not is_superuser
        else (modules or [])
    )
    for mod in keys:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=mod,
            defaults={"access_level": level},
        )
    return user


@pytest.fixture
def isolated_driver_audit_data(seeded_pos_mirror):
    """
    Replace pos_drivers & pos_driver_presets with deterministic test records via sync_writer,
    then restore cleanly after the test.
    """
    now_naive = datetime.now(dt_timezone.utc).replace(tzinfo=None, microsecond=0)
    future_naive = now_naive + timedelta(days=90)
    past_naive = now_naive - timedelta(days=10)
    hire_naive = now_naive - timedelta(days=365)

    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_driver_presets;")
        cur.execute("DELETE FROM pos_mirror.pos_drivers;")

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, middle_initial, nickname,
                hack_license, date_hire, status_id, medallion_no, plate,
                lease_type_id, lease_type_txt, pause, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # Primary active (status_id=0) - Covered (date_to IS NULL, pause/deleted NULL)
                (7001, "Carlos", "Covered", "A", "", "5510001", hire_naive, 0, "1A10", "Y1001C", 1, "DOV", 0),
                # Primary active (status_id=0) - Covered (date_to in future)
                (7002, "Diana", "FutureLease", "", "", "5510002", hire_naive, 0, "2B20", "Y1002C", 2, "WKLY", 0),
                # Primary active (status_id=0) - Covered EVEN THOUGH pos_drivers.pause = 1
                (7010, "Marcus", "DriverPausedOnly", "", "", "5510010", hire_naive, 0, "2C25", "Y1010C", 1, "DOV", 1),
                # Primary active (status_id=0) - Missing: NO expense_type_id=1 (only other unpaused presets)
                (7003, "=Evil", "NoLease", "", "", "5510003", hire_naive, 0, "3C30", "Y1003C", 1, "DOV", 0),
                # Primary active (status_id=0) - Missing + Paused: MEDALLION LEASE preset PAUSED (red)
                (7004, "Paul", "PausedPreset", "", "", "5510004", hire_naive, 0, "4D40", "Y1004C", 2, "WKLY", 0),
                # Primary active (status_id=0) - Missing: lease preset EXPIRED (red)
                (7005, "Elena", "ExpiredPreset", "", "", "5510005", hire_naive, 0, "5E50", "Y1005C", 3, "MANAGER", 0),
                # Primary active (status_id=0) - Missing: lease preset DELETED (red)
                (7006, "Derek", "DeletedPreset", "", "", "5510006", hire_naive, 0, "6F60", "Y1006C", 4, "MOD", 0),
                # Secondary (status_id=1) - Active for paused presets check, NOT counted in primary active leases
                (7007, "Sam", "Secondary", "", "", "5510007", hire_naive, 1, "7G70", "Y1007C", 1, "DOV", 0),
                # Archived (status_id=2) & Unassigned (status_id=3) -> MUST BE IGNORED
                (7008, "Archie", "Archived", "", "", "5510008", hire_naive, 2, "8H80", "Y1008C", 2, "WKLY", 0),
                (7009, "Uma", "Unassigned", "", "", "5510009", hire_naive, 3, "", "", 1, "DOV", 0),
            ],
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, date_from, date_to, per_type, pause, deleted, note, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # 7001: active MEDALLION LEASE with NULL pause & NULL deleted & NULL date_to
                (8001, 7001, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, None, "WEEKLY", None, None, ""),
                # 7002: active MEDALLION LEASE with future date_to
                (8002, 7002, 1, "MEDALLION LEASE", Decimal("625.50"), hire_naive, future_naive, "WEEKLY", False, False, ""),
                # 7010: active UNPAUSED MEDALLION LEASE even though driver.pause == 1 -> MUST BE COVERED
                (8010, 7010, 1, "MEDALLION LEASE", Decimal("590.00"), hire_naive, None, "WEEKLY", False, False, ""),
                # 7003: ONLY non-lease presets (CC PROC SUR & VEHICLE INSTALLMENT) -> Missing!
                (8003, 7003, 12, "CC PROC SUR", Decimal("25.00"), hire_naive, None, "WEEKLY", False, False, ""),
                (8004, 7003, 19, "VEHICLE INSTALLMENT", Decimal("180.00"), hire_naive, None, "WEEKLY", False, False, ""),
                # 7004: paused MEDALLION LEASE (preset pause = True) -> Red (Missing + Paused)
                (8005, 7004, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, None, "WEEKLY", True, False, "Shop repair hold"),
                # 7005: expired MEDALLION LEASE -> Missing
                (8006, 7005, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, past_naive, "WEEKLY", False, False, ""),
                # 7006: deleted MEDALLION LEASE -> Missing
                (8007, 7006, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, None, "WEEKLY", False, True, ""),
                # 7008 (Archived): paused preset MUST BE IGNORED
                (8008, 7008, 19, "INSTALLMENTS", Decimal("100.00"), hire_naive, None, "WEEKLY", True, False, "Archived driver"),
            ],
        )
    seeded_pos_mirror.commit()
    try:
        yield seeded_pos_mirror
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_driver_presets;")
            cur.execute("DELETE FROM pos_mirror.pos_drivers;")
        seeded_pos_mirror.commit()
        seed_mock_pos(seeded_pos_mirror)


@pytest.mark.django_db
def test_driver_lease_audit_splits_missing_and_paused_presets_and_ignores_driver_pause(
    isolated_driver_audit_data,
):
    primary_ids = set(PosDriver.objects.primary_active().values_list("driver_id", flat=True))
    assert primary_ids == {7001, 7002, 7010, 7003, 7004, 7005, 7006}

    active_lease_preset_ids = set(
        PosDriverPreset.objects.active_medallion_leases().values_list("driver_preset_id", flat=True)
    )
    assert active_lease_preset_ids == {8001, 8002, 8010}

    audit = get_driver_lease_audit()
    assert audit["total_primary"] == 7
    assert audit["covered_count"] == 3
    # 7003 (none), 7004 (paused lease), 7005 (expired), 7006 (deleted) all lack an active unpaused lease
    assert audit["missing_count"] == 4
    assert audit["paused_presets_count"] == 1
    assert audit["paused_drivers_count"] == 1
    # Deduplicated combined flagged list has 4 distinct items (7004 is NOT double-counted)
    assert audit["flagged_count"] == 4
    assert audit["coverage_pct"] == 43
    assert audit["lease_type_breakdown"] == {
        "DOV": 3,
        "WKLY": 2,
        "MANAGER": 1,
        "MOD": 1,
    }

    covered_by_med = {row["medallion_no"]: row for row in audit["covered_drivers"]}
    assert set(covered_by_med.keys()) == {"1A10", "2B20", "2C25"}
    assert covered_by_med["2C25"]["driver_name"] == "Marcus DriverPausedOnly"
    assert covered_by_med["1A10"]["lease_charge_display"] == "$550.00 / WEEKLY"

    missing_by_med = {row["medallion_no"]: row for row in audit["missing_drivers"]}
    assert set(missing_by_med.keys()) == {"3C30", "4D40", "5E50", "6F60"}
    assert missing_by_med["3C30"]["issue_reason"] == "No Medallion Lease Preset"
    assert missing_by_med["4D40"]["issue_reason"] == "Medallion Lease Preset Paused"
    assert missing_by_med["5E50"]["issue_reason"] == "Lease Preset Expired"
    assert missing_by_med["6F60"]["issue_reason"] == "Lease Preset Deleted"

    assert len(audit["paused_presets"]) == 1
    paused_row = audit["paused_presets"][0]
    assert paused_row["medallion_no"] == "4D40"
    assert paused_row["flag_category"] == "paused"
    assert paused_row["is_medallion_lease"] is True
    assert paused_row["issue_reason"] == "Lease Preset Paused"
    assert paused_row["severity"] == "red"
    assert paused_row["preset_type"] == "MEDALLION LEASE"
    assert paused_row["lease_charge_display"] == "$550.00 / WEEKLY"
    assert paused_row["preset_note"] == "Shop repair hold"

    # Archived (7008) & Unassigned (7009) must NOT appear anywhere
    all_names = {r["driver_name"] for r in audit["flagged_items"] + audit["covered_drivers"]}
    assert "Archie Archived" not in all_names
    assert "Uma Unassigned" not in all_names


@pytest.mark.django_db
def test_all_paused_preset_types_including_negative_discounts_multi_presets_deleted_and_ops_amber_card(
    client, isolated_driver_audit_data
):
    now_naive = datetime.now(dt_timezone.utc).replace(tzinfo=None, microsecond=0)

    # Resolve all missing leases (7003, 7004 unpaused, 7005, 7006) so missing_count == 0,
    # while adding:
    # - 7001 (covered primary): 2 paused non-lease presets -> INSTALLMENT (+$85) & negative DISCOUNT (-$25)
    # - 7002 (covered primary): 1 deleted+paused preset -> MUST BE IGNORED
    # - 7007 (active secondary): 1 paused SAVINGS ACCOUNT preset (+$50) -> MUST BE FLAGGED w/ Secondary label
    with isolated_driver_audit_data.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_driver_presets SET pause = FALSE WHERE driver_preset_id = 8005;"
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, date_from, date_to, per_type, pause, deleted, note, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NULL, 'WEEKLY', %s, %s, %s, NOW());
            """,
            [
                (8203, 7003, 1, "MEDALLION LEASE", Decimal("550.00"), now_naive, False, False, ""),
                (8205, 7005, 1, "MEDALLION LEASE", Decimal("550.00"), now_naive, False, False, ""),
                (8206, 7006, 1, "MEDALLION LEASE", Decimal("550.00"), now_naive, False, False, ""),
                # Driver 7001: 2 paused presets (positive installment + negative discount)
                (8301, 7001, 19, "INSTALLMENTS", Decimal("85.00"), now_naive, True, False, "12/10/26-INSTALLMENT PLAN"),
                (8302, 7001, 45, "DISCOUNT", Decimal("-25.00"), now_naive, True, False, "58-21 c"),
                # Driver 7002: deleted + paused preset -> MUST BE IGNORED
                (8303, 7002, 45, "DISCOUNT", Decimal("-15.00"), now_naive, True, True, "Deleted discount"),
                # Driver 7007 (Secondary, status_id=1): paused SAVINGS ACCOUNT preset -> FLAGGED
                (8304, 7007, 1101, "SAVINGS ACCOUNT", Decimal("50.00"), now_naive, True, False, "SAVINGS ACCOUNT"),
            ],
        )
    isolated_driver_audit_data.commit()

    audit = get_driver_lease_audit()

    # All 7 primary active drivers (including 7001!) are 100% covered for Medallion Lease
    assert audit["total_primary"] == 7
    assert audit["covered_count"] == 7
    assert audit["missing_count"] == 0
    assert audit["coverage_pct"] == 100
    assert any(r["medallion_no"] == "1A10" for r in audit["covered_drivers"])

    # 3 paused presets across 2 active drivers (7001 has 2, 7007 has 1; deleted 8303 ignored)
    assert audit["paused_presets_count"] == 3
    assert audit["paused_drivers_count"] == 2
    assert audit["flagged_count"] == 3

    paused_for_7001 = [r for r in audit["paused_presets"] if r["medallion_no"] == "1A10"]
    assert len(paused_for_7001) == 2
    by_type_7001 = {r["preset_type"]: r for r in paused_for_7001}
    assert by_type_7001["INSTALLMENTS"]["lease_charge_display"] == "$85.00 / WEEKLY"
    assert by_type_7001["INSTALLMENTS"]["preset_note"] == "12/10/26-INSTALLMENT PLAN"
    assert by_type_7001["INSTALLMENTS"]["severity"] == "amber"
    assert by_type_7001["DISCOUNT"]["lease_charge_display"] == "-$25.00 / WEEKLY"
    assert by_type_7001["DISCOUNT"]["preset_note"] == "58-21 c"
    assert by_type_7001["DISCOUNT"]["severity"] == "amber"

    paused_secondary = [r for r in audit["paused_presets"] if r["medallion_no"] == "7G70"]
    assert len(paused_secondary) == 1
    assert paused_secondary[0]["driver_status_label"] == "Secondary"
    assert paused_secondary[0]["preset_type"] == "SAVINGS ACCOUNT"
    assert paused_secondary[0]["lease_charge_display"] == "$50.00 / WEEKLY"

    # Deleted preset note must not appear anywhere
    assert all(r["preset_note"] != "Deleted discount" for r in audit["paused_presets"])

    # Verify /ops/ scorecard shows AMBER card when missing_count == 0 and paused_presets_count > 0
    admin = _make_user("admin_all_paused", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    ops_resp = client.get("/ops/")
    assert ops_resp.status_code == 200
    cards = {c["key"]: c for c in ops_resp.context["attention_cards"]}
    assert "driver_lease_audit" in cards
    card = cards["driver_lease_audit"]
    assert card["severity"] == "amber"
    assert card["count"] == 3
    assert card["details"] == ["3 Paused Presets (2 drivers)"]
    ops_body = html.unescape(ops_resp.content.decode())
    assert "3 Paused Presets (2 drivers)" in ops_body
    assert "border-l-amber-500" in ops_body

    # Verify dashboard UI shows Preset Type, negative discount, Secondary badge, and search by note
    dash_body = html.unescape(client.get(reverse("driver_audit:dashboard")).content.decode())
    assert "Paused Presets (All Types)" in dash_body
    assert "INSTALLMENTS" in dash_body
    assert "DISCOUNT" in dash_body
    assert "-$25.00 / WEEKLY" in dash_body
    assert "12/10/26-INSTALLMENT PLAN" in dash_body
    assert "58-21 c" in dash_body
    assert "Secondary" in dash_body

    note_search = client.get(reverse("driver_audit:dashboard") + "?q=58-21")
    assert len(note_search.context["flagged_rows"]) == 1
    assert note_search.context["flagged_rows"][0]["preset_type"] == "DISCOUNT"


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["Operations", "Read-Only"])
def test_driver_audit_module_rbac_for_non_admin_roles(
    client, role, isolated_driver_audit_data
):
    slug = role.lower().replace("-", "_")
    dashboard_url = reverse("driver_audit:dashboard")
    export_url = reverse("driver_audit:export")

    # 1. WITHOUT driver_audit module -> 403 on dashboard & export, no sidebar link, no /ops/ panel
    user_without = _make_user(f"{slug}_no_audit", role, modules=["contracts"])
    assert client.login(username=user_without.username, password="StrongPass#2026!")

    assert client.get(dashboard_url).status_code == 403
    assert client.get(export_url).status_code == 403

    ops_without = client.get("/ops/")
    assert ops_without.status_code == 200
    ops_without_body = html.unescape(ops_without.content.decode())
    assert "Driver Lease Audit" not in ops_without_body
    assert "Paused Preset" not in ops_without_body
    client.logout()

    # 2. WITH driver_audit module -> 200 on dashboard & export, sidebar link & /ops/ panel visible
    user_with = _make_user(f"{slug}_with_audit", role, modules=["driver_audit"])
    assert client.login(username=user_with.username, password="StrongPass#2026!")

    dash_resp = client.get(dashboard_url)
    assert dash_resp.status_code == 200
    dash_body = html.unescape(dash_resp.content.decode())
    assert "Driver Lease Audit" in dash_body
    assert "Flagged Leases & Presets" in dash_body
    assert "Paused Presets (All Types)" in dash_body
    assert "No Medallion Lease Preset" in dash_body
    assert "Lease Preset Paused" in dash_body
    assert "Lease Preset Expired" in dash_body
    assert "Lease Preset Deleted" in dash_body
    assert "Shop repair hold" in dash_body
    assert "Marcus DriverPausedOnly" not in dash_body
    for raw_id in ("7001", "7003", "7004", "7005", "7006", "7010"):
        assert raw_id not in dash_body

    # ?tab=missing works cleanly as an alias for ?tab=flagged
    alias_resp = client.get(dashboard_url + "?tab=missing")
    assert alias_resp.status_code == 200
    assert alias_resp.context["tab"] == "flagged"

    # Actively Billed (?tab=covered) includes driver 7010 (driver.pause = 1 with unpaused lease)
    covered_resp = client.get(dashboard_url + "?tab=covered")
    assert covered_resp.status_code == 200
    covered_body = html.unescape(covered_resp.content.decode())
    assert "Carlos A Covered" in covered_body
    assert "Marcus DriverPausedOnly" in covered_body
    assert "$550.00 / WEEKLY" in covered_body
    assert "7010" not in covered_body

    # /ops/ exception dashboard shows Driver Lease Audit red card
    ops_with = client.get("/ops/")
    assert ops_with.status_code == 200
    ops_cards = {c["key"]: c for c in ops_with.context["attention_cards"]}
    assert set(ops_cards.keys()) == {"driver_lease_audit"}
    assert ops_cards["driver_lease_audit"]["count"] == 4
    assert ops_cards["driver_lease_audit"]["severity"] == "red"
    assert ops_cards["driver_lease_audit"]["details"] == [
        "4 Missing Medallion Lease",
        "1 Paused Preset (1 driver)",
    ]
    assert ops_cards["driver_lease_audit"]["url"] == "/ops/driver-audit/?tab=flagged"

    csv_resp = client.get(export_url)
    assert csv_resp.status_code == 200
    assert csv_resp["Content-Type"].startswith("text/csv")


@pytest.mark.django_db
def test_admin_driver_audit_issue_filters_csv_export_and_clean_state(
    client, isolated_driver_audit_data
):
    admin = _make_user("admin_driver_audit", "Admin", is_superuser=True)
    assert client.login(username=admin.username, password="StrongPass#2026!")

    dashboard_url = reverse("driver_audit:dashboard")
    export_url = reverse("driver_audit:export")

    assert StaffModuleAccess.objects.filter(user=admin).count() == 0
    assert client.get(dashboard_url).status_code == 200

    # ?tab=flagged&issue=paused filters strictly to paused preset row (7004)
    paused_ui = client.get(dashboard_url + "?tab=flagged&issue=paused")
    assert paused_ui.status_code == 200
    assert [r["medallion_no"] for r in paused_ui.context["flagged_rows"]] == ["4D40"]

    # ?tab=flagged&issue=missing includes all 4 primary drivers without an active lease (incl. 4D40)
    missing_ui = client.get(dashboard_url + "?tab=flagged&issue=missing")
    assert missing_ui.status_code == 200
    assert [r["medallion_no"] for r in missing_ui.context["flagged_rows"]] == [
        "3C30",
        "4D40",
        "5E50",
        "6F60",
    ]

    # Full CSV export: includes Preset Type, Preset Charge, Preset Note, formula sanitization, no raw driver_id
    csv_resp = client.get(export_url)
    assert csv_resp.status_code == 200
    csv_text = csv_resp.content.decode("utf-8")
    rows = list(csv.reader(StringIO(csv_text)))
    assert rows[0] == [
        "Issue Category",
        "Issue Flag",
        "Driver Name",
        "Driver Status",
        "Hack License",
        "Medallion",
        "Lease Type",
        "Preset Type",
        "Preset Charge",
        "Hire Date",
        "Preset Note",
    ]
    assert len(rows) == 5  # header + 4 deduplicated flagged items
    assert any(
        r[0] == "Missing Lease"
        and r[1] == "No Medallion Lease Preset"
        and r[2] == "'=Evil NoLease"
        and r[5] == "3C30"
        and r[8] == "None"
        for r in rows[1:]
    )
    assert any(
        r[0] == "Paused Preset"
        and r[1] == "Lease Preset Paused"
        and r[2] == "Paul PausedPreset"
        and r[5] == "4D40"
        and r[7] == "MEDALLION LEASE"
        and r[8] == "$550.00 / WEEKLY"
        and r[10] == "Shop repair hold"
        for r in rows[1:]
    )
    for raw_id in ("7001", "7002", "7003", "7004", "7005", "7006", "7010"):
        assert raw_id not in csv_text

    # Resolve all missing leases & unpause 7004 -> clean state, /ops/ card disappears completely
    now_naive = datetime.now(dt_timezone.utc).replace(tzinfo=None, microsecond=0)
    with isolated_driver_audit_data.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_driver_presets SET pause = FALSE WHERE driver_preset_id = 8005;"
        )
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, date_from, date_to, per_type, pause, deleted, note, synced_at
            )
            VALUES (%s, %s, 1, 'MEDALLION LEASE', 550.00, %s, NULL, 'WEEKLY', FALSE, FALSE, '', NOW());
            """,
            [
                (8103, 7003, now_naive),
                (8105, 7005, now_naive),
                (8106, 7006, now_naive),
            ],
        )
    isolated_driver_audit_data.commit()

    clean_dash = client.get(dashboard_url)
    assert clean_dash.status_code == 200
    clean_body = html.unescape(clean_dash.content.decode())
    assert "0 paused presets in Bekman's" in clean_body

    clean_ops = client.get("/ops/")
    assert clean_ops.status_code == 200
    assert "driver_lease_audit" not in {
        c["key"] for c in clean_ops.context["attention_cards"]
    }
