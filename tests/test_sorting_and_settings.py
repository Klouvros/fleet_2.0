from datetime import date, timedelta

import pytest
from django.contrib.auth.models import Group
from django.template import Context, Template
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.core.models import (
    AuditLog,
    DashboardSettings,
    OpsModuleSettings,
    StaffModuleAccess,
    User,
)
from apps.core.modules import get_valid_module_keys
from apps.core.sorting import apply_table_sort
from apps.driver_requests.models import DriverChangeRequest


def _make_staff_user(
    username: str,
    role: str,
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    modules: list[str] | None = None,
) -> User:
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        has_finance_access=has_finance_access,
    )
    user.groups.add(group)
    keys = modules if modules is not None else get_valid_module_keys()
    for key in keys:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=key,
            defaults={"access_level": StaffModuleAccess.AccessLevel.EDIT},
        )
    return user


@pytest.mark.django_db
def test_apply_table_sort_queryset_list_nulls_last_and_sort_th():
    rf = RequestFactory()
    u = _make_staff_user("sort_u", "Operations")

    r1 = DriverChangeRequest.objects.create(
        medallion_no="2B14",
        request_type="ADD",
        notes="Beta",
    )
    r2 = DriverChangeRequest.objects.create(
        medallion_no="1A32",
        request_type="REMOVE",
        notes="",
    )
    r3 = DriverChangeRequest.objects.create(
        medallion_no="3C99",
        request_type="ADD",
        notes="Alpha",
    )

    qs = DriverChangeRequest.objects.all().order_by("id")

    # No sort param preserves original ordering untouched
    unchanged_qs, st0 = apply_table_sort(
        qs, rf.get("/"), {"medallion": "medallion_no", "notes": "notes"}
    )
    assert st0["sort"] == ""
    assert list(unchanged_qs.values_list("id", flat=True)) == [r1.id, r2.id, r3.id]

    # Asc & Desc on QuerySet
    asc_qs, st_asc = apply_table_sort(
        qs,
        rf.get("/?sort=medallion&dir=asc"),
        {"medallion": "medallion_no"},
    )
    assert st_asc["sort"] == "medallion"
    assert st_asc["dir"] == "asc"
    assert list(asc_qs.values_list("medallion_no", flat=True)) == ["1A32", "2B14", "3C99"]

    desc_qs, _ = apply_table_sort(
        qs,
        rf.get("/?sort=medallion&dir=desc"),
        {"medallion": "medallion_no"},
    )
    assert list(desc_qs.values_list("medallion_no", flat=True)) == ["3C99", "2B14", "1A32"]

    # List sort places None / empty values LAST in both asc and desc
    rows = [
        {"name": "Charlie", "val": None},
        {"name": "Alpha", "val": 10},
        {"name": "Bravo", "val": 30},
        {"name": "Delta", "val": ""},
    ]
    sorted_asc, _ = apply_table_sort(
        rows, rf.get("/?sort=val&dir=asc"), {"val": "val"}
    )
    assert [r["name"] for r in sorted_asc] == ["Alpha", "Bravo", "Charlie", "Delta"]

    sorted_desc, _ = apply_table_sort(
        rows, rf.get("/?sort=val&dir=desc"), {"val": "val"}
    )
    assert [r["name"] for r in sorted_desc] == ["Bravo", "Alpha", "Charlie", "Delta"]

    # {% sort_th %} preserves active query params, resets page to 1, and toggles dir
    req = rf.get("/?tab=cases&q=foo&page=3&sort=medallion&dir=asc")
    tpl = Template("{% load fleet_tables %}{% sort_th 'Medallion' 'medallion' %}")
    rendered = tpl.render(Context({"request": req, "sort_state": st_asc}))
    assert "tab=cases" in rendered
    assert "q=foo" in rendered
    assert "page=3" not in rendered
    assert "sort=medallion" in rendered
    assert "dir=desc" in rendered
    assert "↑" in rendered


@pytest.mark.django_db
def test_column_sorting_http_200_across_all_11_modules(client, seeded_pos_mirror):
    su = _make_staff_user(
        "sort_su",
        "Admin",
        is_superuser=True,
        has_finance_access=True,
    )
    sheet = WeeklyBalanceSheet.objects.create(week_date=date(2026, 12, 7))
    WeeklyBalanceEntry.objects.create(
        sheet=sheet,
        medallion_no="1A32",
        hack_license="5318178",
        driver_name="John Doe",
        monday_balance="-100.00",
    )
    client.force_login(su)

    module_urls = [
        (reverse("crm:dashboard"), {"tab": "cases", "sort": "medallion", "dir": "asc"}),
        (reverse("insurance:ops_dashboard"), {"tab": "surcharges", "sort": "medallion", "dir": "desc"}),
        (reverse("insurance:finance_dashboard"), {"tab": "liability", "sort": "medallion", "dir": "asc"}),
        (reverse("csuite:dashboard"), {"tab": "medallions", "sort": "medallion", "dir": "asc"}),
        (reverse("tif:dashboard"), {"tab": "tracker", "sort": "medallion", "dir": "desc"}),
        (reverse("hack_ups:dashboard"), {"tab": "active", "sort": "medallion", "dir": "asc"}),
        (reverse("balances:dashboard"), {"sort": "monday_balance", "dir": "asc"}),
        (reverse("check_ins:dashboard"), {"tab": "history", "sort": "checked_in", "dir": "asc"}),
        (reverse("contracts_dashboard"), {"tab": "tracked", "sort": "owner", "dir": "desc"}),
        (reverse("driver_audit:dashboard"), {"tab": "flagged", "sort": "driver", "dir": "asc"}),
        (reverse("driver_requests:dashboard"), {"tab": "open", "sort": "submitted", "dir": "desc"}),
        (reverse("savings:dashboard"), {"tab": "summary", "sort": "balance", "dir": "desc"}),
        (reverse("sms:dashboard"), {"tab": "logs", "sort": "time", "dir": "desc"}),
    ]
    for url, params in module_urls:
        resp = client.get(url, params)
        assert resp.status_code == 200, f"Failed sorting GET on {url} with {params}"


@pytest.mark.django_db
def test_unified_admin_settings_hub_dashboard_and_operations_settings(
    client, seeded_pos_mirror
):
    admin = _make_staff_user("hub_admin", "Admin", is_superuser=True, has_finance_access=True)
    ops = _make_staff_user("hub_ops", "Operations")

    # Non-Admin blocked from Settings Hub & new Settings views
    client.force_login(ops)
    for url_name in ("settings_hub", "dashboard_settings", "operations_settings"):
        assert client.get(reverse(url_name)).status_code == 403

    # Admin accesses Unified Settings Hub (/ops/settings/)
    client.force_login(admin)
    hub_resp = client.get(reverse("settings_hub"))
    assert hub_resp.status_code == 200
    hub_html = hub_resp.content.decode("utf-8")
    for label in (
        "Users &amp; Permissions",
        "Dashboard &amp; Alerts",
        "Operations Defaults",
        "Insurance",
        "Hack Ups",
        "Vehicle Models",
        "CRM",
        "TIF Payments",
        "Curb API",
        "JustCall SMS",
        "Check-In &amp; Slack",
    ):
        assert label in hub_html

    # Update DashboardSettings stale threshold to 30m + announcement banner -> 20m old heartbeat becomes fresh!
    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            "UPDATE pos_mirror.pos_sync_heartbeat SET last_success_at = %s WHERE job_name = 'pos_full_sync';",
            (timezone.now() - timedelta(minutes=20),),
        )
    seeded_pos_mirror.commit()

    # Default 15m -> stale
    ops_stale = client.get(reverse("ops_dashboard"))
    assert 'data-sync-status="stale"' in ops_stale.content.decode("utf-8")

    # Change stale threshold to 30m + set notice banner
    dash_post = client.post(
        reverse("dashboard_settings"),
        {
            "bekmans_stale_minutes": "30",
            "show_finance_scorecards": "on",
            "show_operations_scorecards": "on",
            "announcement_banner": "Scheduled maintenance tonight at 11 PM EST",
        },
        follow=True,
    )
    assert dash_post.status_code == 200
    assert DashboardSettings.get_solo().bekmans_stale_minutes == 30
    assert AuditLog.objects.filter(
        module="core", action="DASHBOARD_SETTINGS_UPDATED", actor=admin
    ).exists()

    ops_fresh = client.get(reverse("ops_dashboard"))
    ops_fresh_html = ops_fresh.content.decode("utf-8")
    assert 'data-sync-status="fresh"' in ops_fresh_html
    assert "Scheduled maintenance tonight at 11 PM EST" in ops_fresh_html

    # Operations Defaults settings save cleanly
    ops_cfg_resp = client.post(
        reverse("operations_settings"),
        {
            "default_page_size": "100",
            "auto_sync_downstream_on_bekmans": "on",
        },
        follow=True,
    )
    assert ops_cfg_resp.status_code == 200
    ops_cfg = OpsModuleSettings.get_solo()
    assert ops_cfg.default_page_size == 100
    assert ops_cfg.auto_sync_downstream_on_bekmans is True
    assert ops_cfg.require_audit_notes_on_override is False
    assert AuditLog.objects.filter(
        module="core", action="OPS_MODULE_SETTINGS_UPDATED", actor=admin
    ).exists()
