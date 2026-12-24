"""Tests for Bekman's unassigned toll sync, reconciliation, Finance Gate RBAC, and query bounds."""

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import ADMIN_GROUP_NAME
from apps.core.permissions import ACCESS_EDIT, ACCESS_READ_ONLY
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.tolls.models import TollReconciliation, TollSettings
from apps.tolls.services import sync_unassigned_tolls_from_mirror
from sync_worker.sync_pos import (
    DEFAULT_TOLL_DAYS,
    normalize_unassigned_toll_rows,
    upsert_pos_mirror,
)


def _make_user(
    username: str,
    *,
    is_superuser: bool = False,
    is_admin: bool = False,
    has_finance_access: bool = False,
    tolls_level: str | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=is_superuser,
        is_superuser=is_superuser,
        has_finance_access=has_finance_access,
    )
    if is_admin:
        grp, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        user.groups.add(grp)
    if tolls_level and not is_superuser:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key="tolls",
            defaults={"access_level": tolls_level},
        )
    return user


def _seed_pos_unassigned_tolls(sync_writer_conn, rows: list[tuple]) -> None:
    """Seed pos_mirror.pos_unassigned_tolls via upsert_pos_mirror full-replace path."""
    upsert_pos_mirror(
        sync_writer_conn,
        owners=[],
        medallions=[],
        drivers=[],
        presets=[],
        unassigned_tolls=rows,
    )


def test_sync_pos_unassigned_toll_normalization_eastern_tz_and_tiebreaker():
    assert DEFAULT_TOLL_DAYS == 90

    dt_naive = datetime(2026, 12, 11, 11, 19, 0)  # 11:19 AM EST
    dt_dup = datetime(2026, 12, 11, 11, 19, 0)    # identical same-minute crossing on same tag
    raw_rows = [
        ("00815339086", "1K12", Decimal("7.46"), dt_naive, date(2026, 12, 11)),
        ("00815339086", "1K12", Decimal("7.46"), dt_dup, date(2026, 12, 11)),
        ("00813351010", "JAVIER", Decimal("14.79"), datetime(2026, 11, 28, 8, 29, 0), date(2026, 11, 28)),
        ("", "IGNORED", Decimal("5.00"), dt_naive, date(2026, 12, 11)),
    ]
    norm = normalize_unassigned_toll_rows(raw_rows)
    assert len(norm) == 3

    keys = {r[0] for r in norm}
    assert len(keys) == 3  # Tie-breaker produces distinct SHA-256 keys for identical crossings

    javier_row = next(r for r in norm if r[1] == "00813351010")
    assert javier_row[2] == "JAVIER"
    assert javier_row[3] == Decimal("14.79")
    assert javier_row[4].astimezone(EASTERN_TZ).hour == 8
    assert javier_row[4].astimezone(EASTERN_TZ).minute == 29
    assert javier_row[4].tzinfo == dt_timezone.utc


@pytest.mark.django_db
def test_sync_unassigned_tolls_lookback_matching_and_auto_reconcile(seeded_pos_mirror):
    today = eastern_today()
    # Clean any synthetic medallion 991 left from prior runs; reuse seeded 2B14 & 1A32 (ezpass_num=00812340101)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_medallions WHERE taxi_id = 991;")
    seeded_pos_mirror.commit()

    d_recent_med = datetime(today.year, today.month, today.day, 10, 41, 0) - timedelta(days=5)
    d_recent_drv = datetime(today.year, today.month, today.day, 8, 29, 0) - timedelta(days=10)
    d_recent_tag = datetime(today.year, today.month, today.day, 9, 15, 0) - timedelta(days=3)
    d_older_40d = datetime(today.year, today.month, today.day, 14, 0, 0) - timedelta(days=40)

    initial_rows = normalize_unassigned_toll_rows(
        [
            # Matched via tag_note == medallion_no ('2B14')
            ("00815339014", "2B14", Decimal("7.46"), d_recent_med, d_recent_med.date()),
            # Driver note only -> no medallion match
            ("00813351010", "JAVIER", Decimal("14.79"), d_recent_drv, d_recent_drv.date()),
            # Matched via seeded PosMedallion.ezpass_num ('00812340101' -> '1A32') even though note says 'OLD NOTE'
            ("00812340101", "OLD NOTE", Decimal("16.79"), d_recent_tag, d_recent_tag.date()),
            # 40 days old -> excluded under default 30d window
            ("00811722191", "OSWALDO", Decimal("7.46"), d_older_40d, d_older_40d.date()),
        ]
    )
    try:
        _seed_pos_unassigned_tolls(seeded_pos_mirror, initial_rows)

        res1 = sync_unassigned_tolls_from_mirror()
        assert res1["skipped"] is False
        assert res1["lookback_days"] == 30
        assert res1["created_count"] == 3

        t_med = TollReconciliation.objects.get(tag="00815339014")
        t_drv = TollReconciliation.objects.get(tag="00813351010")
        t_tag_match = TollReconciliation.objects.get(tag="00812340101")
        assert t_med.suggested_medallion == "2B14"
        assert t_drv.suggested_medallion == ""
        assert t_tag_match.suggested_medallion == "1A32"
        assert not TollReconciliation.objects.filter(tag="00811722191").exists()

        # Admin updates lookback_days to 60 -> 40-day row is picked up cleanly
        cfg = TollSettings.get_solo()
        cfg.lookback_days = 60
        cfg.save()
        res_60 = sync_unassigned_tolls_from_mirror()
        assert res_60["created_count"] == 1
        assert TollReconciliation.objects.filter(tag="00811722191").exists()

        # Manually mark JAVIER row as COMPANY_EXPENSE, then simulate 2B14 being assigned in Bekman's
        t_drv.status = TollReconciliation.Status.COMPANY_EXPENSE
        t_drv.save()

        second_rows = [r for r in initial_rows if r[1] != "00815339014"]  # 00815339014 was assigned in Bekman's!
        _seed_pos_unassigned_tolls(seeded_pos_mirror, second_rows)

        res2 = sync_unassigned_tolls_from_mirror()
        assert res2["auto_resolved_count"] == 1

        t_med.refresh_from_db()
        t_drv.refresh_from_db()
        assert t_med.status == TollReconciliation.Status.RESOLVED_BEKMANS
        assert t_med.still_unassigned_in_bekmans is False
        # Manual Company Expense stays preserved while remaining in Bekman's unassigned mirror
        assert t_drv.status == TollReconciliation.Status.COMPANY_EXPENSE
        assert t_drv.still_unassigned_in_bekmans is True

        # If 00815339014 reappears as unassigned in Bekman's, sync re-opens it to UNRESOLVED
        _seed_pos_unassigned_tolls(seeded_pos_mirror, initial_rows)
        res3 = sync_unassigned_tolls_from_mirror()
        assert res3["reopened_count"] == 1
        t_med.refresh_from_db()
        assert t_med.status == TollReconciliation.Status.UNRESOLVED
        assert t_med.still_unassigned_in_bekmans is True
    finally:
        _seed_pos_unassigned_tolls(seeded_pos_mirror, [])


@pytest.mark.django_db
def test_tolls_finance_gate_rbac_workflows_settings_and_query_ceiling(client, seeded_pos_mirror):
    today = eastern_today()
    dt1 = datetime(today.year, today.month, today.day, 11, 19, 0) - timedelta(days=2)
    dt2 = datetime(today.year, today.month, today.day, 10, 10, 0) - timedelta(days=1)
    _seed_pos_unassigned_tolls(
        seeded_pos_mirror,
        normalize_unassigned_toll_rows(
            [
                ("00815339086", "1K12", Decimal("7.46"), dt1, dt1.date()),
                ("00811722191", "OSWALDO", Decimal("14.79"), dt2, dt2.date()),
            ]
        ),
    )
    sync_unassigned_tolls_from_mirror()
    rec_1 = TollReconciliation.objects.get(tag="00815339086")

    admin_no_fin = _make_user("toll_admin_nofin", is_admin=True, has_finance_access=False, tolls_level=ACCESS_EDIT)
    fin_ro = _make_user("toll_fin_ro", has_finance_access=True, tolls_level=ACCESS_READ_ONLY)
    fin_edit_ops = _make_user("toll_fin_edit_ops", is_admin=False, has_finance_access=True, tolls_level=ACCESS_EDIT)
    fin_admin = _make_user("toll_fin_admin", is_admin=True, has_finance_access=True, tolls_level=ACCESS_EDIT)

    dash_url = reverse("tolls:dashboard")
    sync_url = reverse("tolls:sync_now")
    csv_url = reverse("tolls:export_csv")
    settings_url = reverse("tolls_settings:toll_settings")

    # 1. Non-Finance Admin -> blocked everywhere (Finance Gate) and zero /ops/ scorecard leak
    client.force_login(admin_no_fin)
    assert client.get(dash_url).status_code == 403
    assert client.get(csv_url).status_code == 403
    assert client.get(settings_url).status_code == 403
    assert client.post(sync_url).status_code == 403
    ops_nofin = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "Unassigned Tolls" not in ops_nofin
    settings_nofin = client.get(reverse("settings_hub")).content.decode("utf-8")
    assert "Toll Transactions" not in settings_nofin

    # 2. Finance READ_ONLY -> 200 GET, 403 POST, hidden write UI, sees /ops/ scorecard
    client.force_login(fin_ro)
    resp_ro = client.get(dash_url)
    assert resp_ro.status_code == 200
    html_ro = resp_ro.content.decode("utf-8")
    assert "00815339086" in html_ro
    assert "Sync Mirror Now" not in html_ro
    assert "Bulk Apply Selected" not in html_ro
    assert "Reconcile" not in html_ro
    assert client.get(dash_url, {"tab": "by_tag"}).status_code == 200
    assert "Quick Tag Action" not in client.get(dash_url, {"tab": "by_tag"}).content.decode("utf-8")
    assert client.get(dash_url, {"tab": "resolved"}).status_code == 200
    assert client.post(sync_url).status_code == 403
    assert client.get(settings_url).status_code == 403
    ops_ro = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "Unassigned Tolls" in ops_ro

    # 3. Query count ceiling check on warm/cold dashboard
    with CaptureQueriesContext(connection) as qctx:
        assert client.get(dash_url).status_code == 200
    assert len(qctx) <= 15

    # 4. Finance EDIT (non-admin) -> can sync & export Eastern CSV (no manual reconcile/notes/save UI), not Admin settings
    client.force_login(fin_edit_ops)
    resp_edit = client.get(dash_url)
    assert resp_edit.status_code == 200
    html_edit = resp_edit.content.decode("utf-8")
    assert "Sync Mirror Now" in html_edit
    assert "Reconcile" not in html_edit
    assert "resolution_notes" not in html_edit
    assert "Bulk Apply Selected" not in html_edit
    assert client.get(settings_url).status_code == 403

    # Sync from mirror auto-clears toll once removed from Bekman's unassigned view
    _seed_pos_unassigned_tolls(
        seeded_pos_mirror,
        normalize_unassigned_toll_rows(
            [
                ("00811722191", "OSWALDO", Decimal("14.79"), dt2, dt2.date()),
            ]
        ),
    )
    r_sync = client.post(sync_url, {"next_tab": "unresolved"})
    assert r_sync.status_code == 302
    rec_1.refresh_from_db()
    assert rec_1.status == TollReconciliation.Status.RESOLVED_BEKMANS
    assert rec_1.still_unassigned_in_bekmans is False
    assert AuditLog.objects.filter(module="tolls", action="TOLLS_SYNCED_FROM_MIRROR").exists()

    csv_resp = client.get(csv_url, {"tab": "resolved"})
    assert csv_resp.status_code == 200
    csv_text = csv_resp.content.decode("utf-8")
    assert "00815339086" in csv_text
    assert "Resolution Notes" not in csv_text
    assert "EST" in csv_text or "EDT" in csv_text

    # 5. Finance Admin -> can edit lookback_days via /ops/settings/tolls/
    client.force_login(fin_admin)
    assert client.get(settings_url).status_code == 200
    assert "Toll Transactions" in client.get(reverse("settings_hub")).content.decode("utf-8")
    r_set = client.post(settings_url, {"lookback_days": 45})
    assert r_set.status_code == 302
    assert TollSettings.get_solo().lookback_days == 45
    assert AuditLog.objects.filter(module="tolls", action="TOLL_SETTINGS_UPDATED").exists()


@pytest.mark.django_db
def test_negative_and_zero_tolls_excluded_everywhere(client, seeded_pos_mirror):
    """
    Negative (credits/reversals) and $0.00 tolls must be excluded from sync_pos normalization,
    SQL_UNASSIGNED_TOLLS, sync_unassigned_tolls_from_mirror (purging stale <=0 rows instead of
    marking them RESOLVED_BEKMANS), KPIs, /ops/ scorecard, dashboard tabs, and CSV exports.
    """
    from apps.tolls.services import (
        build_tag_summary_rows,
        get_tolls_kpi_summary,
        get_tolls_ops_scorecard_summary,
    )
    from sync_worker.sync_pos import SQL_UNASSIGNED_TOLLS

    assert "ISNULL(tr.TOLL, 0) > 0" in SQL_UNASSIGNED_TOLLS

    today = eastern_today()
    d_now = datetime(today.year, today.month, today.day, 10, 0, 0) - timedelta(days=2)

    # 1. normalize_unassigned_toll_rows drops negative and $0.00 amounts
    norm = normalize_unassigned_toll_rows(
        [
            ("00815339086", "2B14", Decimal("-7.46"), d_now, d_now.date()),
            ("00815339086", "2B14", Decimal("0.00"), d_now, d_now.date()),
            ("00815339086", "2B14", Decimal("7.46"), d_now, d_now.date()),
        ]
    )
    assert len(norm) == 1
    assert norm[0][3] == Decimal("7.46")

    # 2. Pre-existing negative & zero rows in ops.toll_reconciliations are purged (never RESOLVED_BEKMANS)
    TollReconciliation.objects.all().delete()
    TollReconciliation.objects.create(
        toll_key="stale-neg-1",
        tag="00815339086",
        tag_note="2B14",
        toll_amount=Decimal("-6.94"),
        tran_datetime=d_now.replace(tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc),
        post_date=d_now.date(),
        still_unassigned_in_bekmans=True,
        status=TollReconciliation.Status.UNRESOLVED,
    )
    TollReconciliation.objects.create(
        toll_key="stale-zero-1",
        tag="00815339086",
        tag_note="2B14",
        toll_amount=Decimal("0.00"),
        tran_datetime=d_now.replace(tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc),
        post_date=d_now.date(),
        still_unassigned_in_bekmans=True,
        status=TollReconciliation.Status.UNRESOLVED,
    )

    try:
        # Even if pos_mirror still has a negative row (before Office pulls sync_pos.py),
        # Django sync ignores it and purges stale <= 0 rows.
        _seed_pos_unassigned_tolls(
            seeded_pos_mirror,
            [
                (
                    "mirror-neg-1",
                    "00815339086",
                    "2B14",
                    Decimal("-12.50"),
                    d_now.replace(tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc),
                    d_now.date(),
                ),
                (
                    "mirror-zero-1",
                    "00815339086",
                    "2B14",
                    Decimal("0.00"),
                    d_now.replace(tzinfo=EASTERN_TZ).astimezone(dt_timezone.utc),
                    d_now.date(),
                ),
            ],
        )

        res = sync_unassigned_tolls_from_mirror()
        assert res["skipped"] is False
        assert res["created_count"] == 0
        assert res["auto_resolved_count"] == 0
        assert res["purged_nonpositive_count"] == 2
        assert TollReconciliation.objects.count() == 0

        kpi = get_tolls_kpi_summary(30)
        assert kpi["open_count"] == 0
        assert kpi["open_total"] == Decimal("0.00")
        assert kpi["resolved_total_count"] == 0
        assert build_tag_summary_rows(30) == []

        scorecard = get_tolls_ops_scorecard_summary()
        assert scorecard["open_count"] == 0

        fin_user = _make_user(
            "tolls_neg_fin",
            has_finance_access=True,
            tolls_level=ACCESS_READ_ONLY,
        )
        client.force_login(fin_user)
        ops_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
        assert "Unassigned Tolls" not in ops_html
        dash_html = client.get(reverse("tolls:dashboard")).content.decode("utf-8")
        assert "-12.50" not in dash_html
        assert "-6.94" not in dash_html
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_unassigned_tolls;")
        seeded_pos_mirror.commit()

