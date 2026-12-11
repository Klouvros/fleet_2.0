import csv
import html
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from apps.core.models import StaffModuleAccess, User
from apps.driver_audit.services import get_driver_lease_audit
from apps.pos_mirror.models import PosDriver, PosDriverPreset
from sync_worker.seed_mock_pos import seed_mock_pos


def _make_user(
    username: str,
    role: str,
    *,
    modules: list[str] | None = None,
) -> User:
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
    for mod in modules or []:
        StaffModuleAccess.objects.get_or_create(user=user, module_key=mod)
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
                # Primary active (status_id=0) - Missing: NO expense_type_id=1 (only other presets)
                (7003, "=Evil", "NoLease", "", "", "5510003", hire_naive, 0, "3C30", "Y1003C", 1, "DOV", 1),
                # Primary active (status_id=0) - Missing: lease preset PAUSED
                (7004, "Paul", "PausedPreset", "", "", "5510004", hire_naive, 0, "4D40", "Y1004C", 2, "WKLY", 0),
                # Primary active (status_id=0) - Missing: lease preset EXPIRED
                (7005, "Elena", "ExpiredPreset", "", "", "5510005", hire_naive, 0, "5E50", "Y1005C", 3, "MANAGER", 0),
                # Primary active (status_id=0) - Missing: lease preset DELETED
                (7006, "Derek", "DeletedPreset", "", "", "5510006", hire_naive, 0, "6F60", "Y1006C", 4, "MOD", 0),
                # Secondary (status_id=1), Archived (status_id=2), Unassigned (status_id=3) -> MUST BE IGNORED
                (7007, "Sam", "Secondary", "", "", "5510007", hire_naive, 1, "7G70", "Y1007C", 1, "DOV", 0),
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
                # 7003: ONLY non-lease presets (CC PROC SUR & VEHICLE INSTALLMENT) -> still missing!
                (8003, 7003, 12, "CC PROC SUR", Decimal("25.00"), hire_naive, None, "WEEKLY", False, False, ""),
                (8004, 7003, 19, "VEHICLE INSTALLMENT", Decimal("180.00"), hire_naive, None, "WEEKLY", False, False, ""),
                # 7004: paused MEDALLION LEASE
                (8005, 7004, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, None, "WEEKLY", True, False, ""),
                # 7005: expired MEDALLION LEASE
                (8006, 7005, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, past_naive, "WEEKLY", False, False, ""),
                # 7006: deleted MEDALLION LEASE
                (8007, 7006, 1, "MEDALLION LEASE", Decimal("550.00"), hire_naive, None, "WEEKLY", False, True, ""),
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
def test_driver_lease_audit_rules_queryset_helpers_and_non_primary_exclusion(
    isolated_driver_audit_data,
):
    # Verify reusable queryset helpers handle status_id=0 and NULL/FALSE flags properly
    primary_ids = set(PosDriver.objects.primary_active().values_list("driver_id", flat=True))
    assert primary_ids == {7001, 7002, 7003, 7004, 7005, 7006}

    active_lease_preset_ids = set(
        PosDriverPreset.objects.active_medallion_leases().values_list("driver_preset_id", flat=True)
    )
    assert active_lease_preset_ids == {8001, 8002}

    # Verify centralized audit service output
    audit = get_driver_lease_audit()
    assert audit["total_primary"] == 6
    assert audit["covered_count"] == 2
    assert audit["missing_count"] == 4
    assert audit["coverage_pct"] == 33
    assert audit["lease_type_breakdown"] == {
        "DOV": 2,
        "WKLY": 2,
        "MANAGER": 1,
        "MOD": 1,
    }

    covered_by_med = {row["medallion_no"]: row for row in audit["covered_drivers"]}
    assert set(covered_by_med.keys()) == {"1A10", "2B20"}
    assert covered_by_med["1A10"]["lease_charge_display"] == "$550.00 / WEEKLY"
    assert covered_by_med["2B20"]["lease_charge_display"] == "$625.50 / WEEKLY"

    missing_by_med = {row["medallion_no"]: row for row in audit["missing_drivers"]}
    assert set(missing_by_med.keys()) == {"3C30", "4D40", "5E50", "6F60"}
    assert missing_by_med["3C30"]["issue_reason"] == "No Medallion Lease Preset"
    assert missing_by_med["3C30"]["is_driver_paused"] is True
    assert missing_by_med["4D40"]["issue_reason"] == "Lease Preset Paused"
    assert missing_by_med["5E50"]["issue_reason"] == "Lease Preset Expired"
    assert missing_by_med["6F60"]["issue_reason"] == "Lease Preset Deleted"

    # Secondary (7007), Archived (7008), and Unassigned (7009) must NOT appear anywhere
    all_names = {r["driver_name"] for r in audit["missing_drivers"] + audit["covered_drivers"]}
    assert "Sam Secondary" not in all_names
    assert "Archie Archived" not in all_names
    assert "Uma Unassigned" not in all_names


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
    assert "Missing Medallion Lease" not in ops_without_body
    client.logout()

    # 2. WITH driver_audit module -> 200 on dashboard & export, sidebar link & /ops/ panel visible
    user_with = _make_user(f"{slug}_with_audit", role, modules=["driver_audit"])
    assert client.login(username=user_with.username, password="StrongPass#2026!")

    dash_resp = client.get(dashboard_url)
    assert dash_resp.status_code == 200
    dash_body = html.unescape(dash_resp.content.decode())
    assert "Driver Lease Audit" in dash_body
    assert "No Medallion Lease Preset" in dash_body
    assert "Lease Preset Paused" in dash_body
    assert "Lease Preset Expired" in dash_body
    assert "Lease Preset Deleted" in dash_body
    assert "Driver Paused" in dash_body
    assert "0 exemptions allowed" in dash_body
    # Raw internal numeric driver_ids must never appear in table text
    for raw_id in ("7001", "7003", "7004", "7005", "7006"):
        assert raw_id not in dash_body

    # Covered tab renders with currency charge
    covered_resp = client.get(dashboard_url + "?tab=covered")
    assert covered_resp.status_code == 200
    covered_body = html.unescape(covered_resp.content.decode())
    assert "Carlos A Covered" in covered_body
    assert "$550.00 / WEEKLY" in covered_body
    assert "7001" not in covered_body

    # /ops/ scorecard shows the Driver Lease Audit alert panel
    ops_with = client.get("/ops/")
    assert ops_with.status_code == 200
    ops_with_body = html.unescape(ops_with.content.decode())
    assert "4 Primary Active Drivers Missing Medallion Lease" in ops_with_body
    assert "View Full Driver Audit" in ops_with_body
    # Does NOT show Contracts scorecard since only driver_audit was granted
    assert "Contract Coverage" not in ops_with_body

    # Export CSV works
    csv_resp = client.get(export_url)
    assert csv_resp.status_code == 200
    assert csv_resp["Content-Type"].startswith("text/csv")


@pytest.mark.django_db
def test_admin_driver_audit_access_csv_sanitization_filters_and_clean_state(
    client, isolated_driver_audit_data
):
    admin = _make_user("admin_driver_audit", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    dashboard_url = reverse("driver_audit:dashboard")
    export_url = reverse("driver_audit:export")

    # Admin accesses dashboard & sees sidebar link automatically with zero StaffModuleAccess rows
    assert StaffModuleAccess.objects.filter(user=admin).count() == 0
    resp = client.get(dashboard_url)
    assert resp.status_code == 200
    assert "Driver Lease Audit" in html.unescape(resp.content.decode())

    # CSV export sanitizes Excel formula injection, omits raw driver_id, and supports lease_type filter
    csv_resp = client.get(export_url)
    assert csv_resp.status_code == 200
    csv_text = csv_resp.content.decode("utf-8")
    rows = list(csv.reader(StringIO(csv_text)))
    assert rows[0] == [
        "Driver Name",
        "Hack License",
        "Medallion",
        "Lease Type",
        "Hire Date",
        "Issue Flag",
        "Driver Paused",
    ]
    assert len(rows) == 5  # header + 4 missing drivers
    assert any(
        r[0] == "'=Evil NoLease" and r[2] == "3C30" and r[5] == "No Medallion Lease Preset" and r[6] == "Yes"
        for r in rows[1:]
    )
    for raw_id in ("7001", "7002", "7003", "7004", "7005", "7006"):
        assert raw_id not in csv_text

    # Filtered CSV respects lease_type=WKLY
    wkly_csv = client.get(export_url + "?lease_type=WKLY")
    wkly_rows = list(csv.reader(StringIO(wkly_csv.content.decode("utf-8"))))
    assert len(wkly_rows) == 2
    assert wkly_rows[1][2] == "4D40"
    assert wkly_rows[1][5] == "Lease Preset Paused"

    # When all primary active drivers have active leases -> clean 0-missing banners on both views
    now_naive = datetime.now(dt_timezone.utc).replace(tzinfo=None, microsecond=0)
    with isolated_driver_audit_data.cursor() as cur:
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
                (8104, 7004, now_naive),
                (8105, 7005, now_naive),
                (8106, 7006, now_naive),
            ],
        )
    isolated_driver_audit_data.commit()

    clean_dash = client.get(dashboard_url)
    assert clean_dash.status_code == 200
    clean_body = html.unescape(clean_dash.content.decode())
    assert "All 6 primary active drivers currently have an active Medallion Lease charge in Bekman's." in clean_body

    clean_ops = client.get("/ops/")
    assert clean_ops.status_code == 200
    assert "Driver Lease Audit: 6 / 6 Primary Active Drivers Covered (0 Missing)" in html.unescape(
        clean_ops.content.decode()
    )
