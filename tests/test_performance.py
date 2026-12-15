"""Performance, caching, query-ceiling, and pagination regression tests."""

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.core.cache_utils import (
    CACHE_NS_CSUITE,
    bump_cache_version,
    get_cache_version,
    get_versioned_cache_key,
)
from apps.core.models import StaffModuleAccess, User
from apps.core.modules import get_operations_module_keys
from apps.core.permissions import ACCESS_EDIT
from apps.core.time_utils import EASTERN_TZ
from apps.csuite.models import (
    CsuiteSettings,
    CurbSettlementDay,
    MedallionDistribution,
    MedallionOwnership,
    RecurringLineItem,
    WeeklyFinancialHistory,
)
from apps.csuite.weekly_services import build_weekly_series
from apps.insurance.models import AccidentRecord, MedallionSurcharge
from apps.tif.models import TifEnrollment


def _make_user(
    username: str,
    role: str = "Operations",
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    grant_all_ops: bool = False,
    module_levels: dict[str, str] | None = None,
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
    if grant_all_ops and not is_superuser:
        for key in sorted(get_operations_module_keys()):
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": ACCESS_EDIT},
            )
    if module_levels and not is_superuser:
        for key, lvl in module_levels.items():
            StaffModuleAccess.objects.update_or_create(
                user=user,
                module_key=key,
                defaults={"access_level": lvl},
            )
    return user


# ============================================================================
# 1. Versioned Cache Key Bumping & Isolation
# ============================================================================

def test_versioned_cache_keys_bump_in_o1():
    v1 = get_cache_version(CACHE_NS_CSUITE)
    k1 = get_versioned_cache_key(CACHE_NS_CSUITE, "snapshot:2026-12-15:auto")
    v2 = bump_cache_version(CACHE_NS_CSUITE)
    k2 = get_versioned_cache_key(CACHE_NS_CSUITE, "snapshot:2026-12-15:auto")
    assert v2 == v1 + 1
    assert k1 != k2


# ============================================================================
# 2. Query Ceilings: C-Suite Weekly Series, Summary, Insurance Accidents, /ops/
# ============================================================================

@pytest.mark.django_db
def test_query_ceilings_cold_and_warm_cache(client, seeded_pos_mirror, django_assert_max_num_queries):
    superuser = _make_user("perf_super", "Admin", is_superuser=True)

    # Seed realistic multi-week C-Suite data (10 weeks of receipts + settlements + history)
    MedallionDistribution.objects.create(medallion_no="1A32", monthly_distribution=Decimal("1200.00"))
    MedallionDistribution.objects.create(medallion_no="2B14", monthly_distribution=Decimal("1200.00"))
    RecurringLineItem.objects.create(
        sort_order=10,
        account="Medallion Lease Income",
        category="Medallion Income",
        calc_mode=RecurringLineItem.CalcMode.LINKED_LEASE_INCOME,
    )

    base_monday = date(2026, 10, 5)
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        for w in range(10):
            rec_day = base_monday + timedelta(days=w * 7 + 2)
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_receipt_summaries (
                    receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                    payment_amount, cc_card_amount, medallion_lease_amount,
                    ez_pass_amount, ticket_amount, savings_amount, synced_at
                ) VALUES (%s, %s, '1A32', '5410001', 'Marcus Alvarez',
                          -900.00, 2800.00, 950.00, 60.00, 10.00, 25.00, NOW());
                """,
                (880000 + w, rec_day),
            )
    seeded_pos_mirror.commit()

    for d_off in range(80):
        CurbSettlementDay.objects.create(
            payment_id=f"PERF-CURB-{d_off}",
            receipt_date=base_monday - timedelta(days=7) + timedelta(days=d_off),
            sub_total=Decimal("500.00"),
            processing_fees=Decimal("-17.00"),
            deductions=Decimal("-50.00"),
            total=Decimal("433.00"),
            processing_rate=Decimal("-0.034000"),
        )

    # Direct build_weekly_series() cold query ceiling (<= 6 SQL queries for all 10 live weeks!)
    from apps.csuite.services import compute_csuite_snapshot

    snap = compute_csuite_snapshot(as_of=date(2026, 12, 15))
    bump_cache_version(CACHE_NS_CSUITE)
    with django_assert_max_num_queries(6):
        series = build_weekly_series(as_of=date(2026, 12, 15), snapshot=snap)
    assert len(series["all_rows"]) == 10

    # Warm build_weekly_series() hits cache with 0 SQL queries
    with django_assert_max_num_queries(0):
        series_warm = build_weekly_series(as_of=date(2026, 12, 15), snapshot=snap)
    assert len(series_warm["all_rows"]) == 10

    client.force_login(superuser)

    # /ops/finance/csuite/?tab=summary (cold <= 35, warm <= 10)
    bump_cache_version(CACHE_NS_CSUITE)
    with django_assert_max_num_queries(35):
        r1 = client.get(reverse("csuite:dashboard"), {"tab": "summary"})
        assert r1.status_code == 200
    with django_assert_max_num_queries(10):
        r2 = client.get(reverse("csuite:dashboard"), {"tab": "summary"})
        assert r2.status_code == 200

    # /ops/finance/csuite/?tab=weekly_report (cold <= 20, warm <= 10)
    with django_assert_max_num_queries(20):
        rw1 = client.get(reverse("csuite:dashboard"), {"tab": "weekly_report"})
        assert rw1.status_code == 200
    with django_assert_max_num_queries(10):
        rw2 = client.get(reverse("csuite:dashboard"), {"tab": "weekly_report"})
        assert rw2.status_code == 200

    # /ops/insurance/?tab=accidents (read-only GET, no sync writes -> <= 30 cold, <= 12 warm)
    with django_assert_max_num_queries(30):
        ri = client.get(reverse("insurance:ops_dashboard"), {"tab": "accidents"})
        assert ri.status_code == 200
    with django_assert_max_num_queries(12):
        ri2 = client.get(reverse("insurance:ops_dashboard"), {"tab": "accidents"})
        assert ri2.status_code == 200

    # /ops/ dashboard (cold <= 60, warm <= 10!)
    with django_assert_max_num_queries(60):
        ro1 = client.get(reverse("ops_dashboard"))
        assert ro1.status_code == 200
    with django_assert_max_num_queries(10):
        ro2 = client.get(reverse("ops_dashboard"))
        assert ro2.status_code == 200


# ============================================================================
# 3. Cache Invalidation & Permission-Scoped /ops/ Finance Isolation
# ============================================================================

@pytest.mark.django_db
def test_cache_invalidation_on_writes_and_sync_mirror_downstream(client, seeded_pos_mirror):
    superuser = _make_user("perf_inv_super", "Admin", is_superuser=True)
    client.force_login(superuser)

    # 1. Warm C-Suite snapshot cache -> edit assumption via POST -> next GET reflects new value immediately
    MedallionDistribution.objects.create(medallion_no="1A32", monthly_distribution=Decimal("1000.00"))
    r_before = client.get(reverse("csuite:dashboard"), {"tab": "growth"})
    assert r_before.status_code == 200
    cfg = CsuiteSettings.get_solo()
    old_growth = cfg.target_growth_rate_pct

    post_resp = client.post(
        reverse("csuite:save_settings"),
        {
            "target_growth_rate_pct": "15.000",
            "retirement_years": str(cfg.retirement_years),
            "hybrid_cost": str(cfg.hybrid_cost),
            "wav_cost": str(cfg.wav_cost),
            "wav_weight_pct": str(cfg.wav_weight_pct),
            "future_cars_down_pct": str(cfg.future_cars_down_pct),
            "car_loan_ltv_pct": str(cfg.car_loan_ltv_pct),
            "car_loan_interest_rate_pct": str(cfg.car_loan_interest_rate_pct),
            "car_loan_term_months": str(cfg.car_loan_term_months),
            "base_lease_rate_monthly": str(cfg.base_lease_rate_monthly),
            "medallion_market_value": str(cfg.medallion_market_value),
            "exec_payroll_annual": str(cfg.exec_payroll_annual),
            "goal_margin_low_pct": str(cfg.goal_margin_low_pct),
            "goal_margin_high_pct": str(cfg.goal_margin_high_pct),
            "average_lease_weekly": str(cfg.average_lease_weekly),
            "inventory_rate": str(cfg.inventory_rate),
            "cc_per_med_6wk_avg": str(cfg.cc_per_med_6wk_avg),
            "cc_processing_rate": str(cfg.cc_processing_rate),
            "medallions_1_year_ago": str(cfg.medallions_1_year_ago),
        },
    )
    assert post_resp.status_code == 302
    assert old_growth != Decimal("15.000")
    r_after = client.get(reverse("csuite:dashboard"), {"tab": "growth"})
    assert "15.000" in r_after.content.decode("utf-8")

    # 2. Insurance surcharge creation immediately invalidates and reflects on next GET
    client.get(reverse("insurance:ops_dashboard"), {"tab": "surcharges"})
    sc_resp = client.post(
        reverse("insurance:surcharge_create"),
        {
            "medallion_no": "1A32",
            "driver_hack": "5410001",
            "driver_name": "Marcus Alvarez",
            "reason_codes": ["PROBATION"],
            "weekly_amount": "75.00",
        },
    )
    assert sc_resp.status_code == 302
    html_sc = client.get(reverse("insurance:ops_dashboard"), {"tab": "surcharges", "q": "1A32"}).content.decode("utf-8")
    assert "$75.00/wk" in html_sc

    # 3. sync_mirror_downstream syncs C-Suite medallions, TIF WAVs, and Accidents idempotently
    try:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_accidents;")
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_accidents (
                    accident_id, accident_datetime, accident_date,
                    medallion_no, driver_hack, driver_name,
                    status_set, accident_status, incident_type,
                    secondary_note, location, narrative,
                    police_report, injured_count, approved_by, synced_at
                ) VALUES (
                    77701, '2026-12-14 09:00:00-05', '2026-12-14',
                    '1A32', '5410001', 'Marcus Alvarez',
                    2, 'CLAIM', 'Rear End',
                    '', 'Queens Blvd', 'Downstream sync test',
                    TRUE, 0, 'Admin', NOW()
                );
                """
            )
        seeded_pos_mirror.commit()

        call_command("sync_mirror_downstream", "--no-emails")
        dist_count_1 = MedallionDistribution.objects.filter(is_active=True).count()
        tif_count_1 = TifEnrollment.objects.count()
        acc_count_1 = AccidentRecord.objects.filter(external_key="BEK-77701").count()
        assert dist_count_1 >= 10
        assert tif_count_1 >= 1
        assert acc_count_1 == 1

        # Second run is strictly idempotent
        call_command("sync_mirror_downstream", "--no-emails")
        assert MedallionDistribution.objects.filter(is_active=True).count() == dist_count_1
        assert TifEnrollment.objects.count() == tif_count_1
        assert AccidentRecord.objects.filter(external_key="BEK-77701").count() == 1
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute("DELETE FROM pos_mirror.pos_accidents;")
        seeded_pos_mirror.commit()


@pytest.mark.django_db
def test_ops_dashboard_cache_never_leaks_finance_cards_to_non_finance_user(client, seeded_pos_mirror):
    superuser = _make_user("perf_fin_super", "Admin", is_superuser=True)
    ops_only_admin = _make_user("perf_fin_opsadmin", "Admin", grant_all_ops=True, has_finance_access=False)

    # Seed TIF & C-Suite gaps so Finance cards DEFINITELY appear for Superuser
    TifEnrollment.objects.create(
        medallion_no="2B14",
        vehicle_model="2024 Toyota Sienna",
        status=TifEnrollment.Status.PENDING_APP,
    )

    # 1. Superuser warms /ops/ cache first -> sees Finance scorecards
    client.force_login(superuser)
    su_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "TIF Payments" in su_html
    assert "C-Suite Medallion Sync" in su_html

    # 2. Non-Finance Admin hits /ops/ immediately -> MUST NOT see Finance scorecards from cache!
    client.force_login(ops_only_admin)
    ops_html = client.get(reverse("ops_dashboard")).content.decode("utf-8")
    assert "TIF Payments" not in ops_html
    assert "C-Suite Medallion Sync" not in ops_html


# ============================================================================
# 4. Pagination Preserves Filters, Search, and Full-Dataset KPI Totals
# ============================================================================

@pytest.mark.django_db
def test_pagination_50_per_page_preserves_filters_kpis_and_show_all(client, seeded_pos_mirror):
    superuser = _make_user("perf_pg_super", "Admin", is_superuser=True)
    client.force_login(superuser)

    # Seed 60 medallions across Distributions, Surcharges, TIF Enrollments, and Per-Medallion Receipts
    for i in range(1, 61):
        med = f"{i:02d}P1"
        MedallionDistribution.objects.create(
            medallion_no=med,
            corporation=f"Corp {i}",
            monthly_distribution=Decimal("1000.00"),
            is_active=True,
            needs_setup=False,
        )
        MedallionOwnership.objects.create(
            medallion_no=med,
            owner="Billy M",
            shares=Decimal("1.0000"),
        )
        MedallionSurcharge.objects.create(
            medallion_no=med,
            driver_hack=f"5900{i:03d}",
            driver_name=f"Driver {i}",
            reason_codes=["PROBATION"],
            weekly_amount=Decimal("25.00"),
            status=MedallionSurcharge.Status.ACTIVE,
        )
        TifEnrollment.objects.create(
            medallion_no=med,
            vehicle_model="2024 Toyota Sienna",
            status=TifEnrollment.Status.ACTIVE,
            initial_hack_up_date=date(2025, 1, 15),
        )

    # 1. /ops/insurance/?tab=surcharges&filter=active -> 50 rows on page 1, 10 on page 2, KPI still 60
    r_sc_1 = client.get(reverse("insurance:ops_dashboard"), {"tab": "surcharges", "filter": "active"})
    assert r_sc_1.status_code == 200
    assert len(r_sc_1.context["surcharges_pg"]["items"]) == 50
    assert r_sc_1.context["surcharges_pg"]["total_count"] == 60
    assert r_sc_1.context["board"]["kpis"]["qml_surcharged"] == 60
    assert "filter=active" in r_sc_1.content.decode("utf-8")

    r_sc_2 = client.get(reverse("insurance:ops_dashboard"), {"tab": "surcharges", "filter": "active", "page": "2"})
    assert len(r_sc_2.context["surcharges_pg"]["items"]) == 10

    r_sc_all = client.get(reverse("insurance:ops_dashboard"), {"tab": "surcharges", "filter": "active", "show_all": "1"})
    assert len(r_sc_all.context["surcharges_pg"]["items"]) == 60

    # 2. /ops/tif/?tab=tracker -> 50 rows on page 1, 10 on page 2, Show All = 60
    r_tif_1 = client.get(reverse("tif:dashboard"), {"tab": "tracker"})
    assert r_tif_1.status_code == 200
    assert len(r_tif_1.context["tracker_rows"]) == 50
    assert r_tif_1.context["tracker_pg"]["total_count"] == 60

    r_tif_2 = client.get(reverse("tif:dashboard"), {"tab": "tracker", "page": "2"})
    assert len(r_tif_2.context["tracker_rows"]) == 10

    # 3. /ops/finance/csuite/?tab=medallion_pnl -> 50 on page 1, totals cover all 60
    with seeded_pos_mirror.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_receipt_summaries;")
        for i in range(1, 61):
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_receipt_summaries (
                    receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                    payment_amount, cc_card_amount, medallion_lease_amount,
                    ez_pass_amount, ticket_amount, savings_amount, synced_at
                ) VALUES (%s, '2026-12-09', %s, %s, 'Test',
                          -500.00, 1500.00, 900.00, 50.00, 0.00, 0.00, NOW());
                """,
                (910000 + i, f"{i:02d}P1", f"5900{i:03d}"),
            )
    seeded_pos_mirror.commit()

    r_mp_1 = client.get(reverse("csuite:dashboard"), {"tab": "medallion_pnl", "week_end": "2026-12-13"})
    assert r_mp_1.status_code == 200
    assert len(r_mp_1.context["medallion_pnl_pg"]["items"]) == 50
    assert r_mp_1.context["medallion_pnl_pg"]["total_count"] == 60
    assert r_mp_1.context["medallion_pnl"]["totals"]["cc_card_amount"] == Decimal("90000.00")

    # 4. /ops/finance/csuite/?tab=weekly_pnl -> 52 weeks per page
    start_wk = date(2025, 1, 5)
    for w in range(60):
        we = start_wk + timedelta(days=w * 7)
        WeeklyFinancialHistory.objects.create(
            week_start=we - timedelta(days=6),
            week_end=we,
            week_number=we.isocalendar()[1],
            meds_paid_out=500,
            curb_net=Decimal("1000000.00"),
            total_curb=Decimal("1200000.00"),
            actual_lease_charged=Decimal("950.0000"),
            cc_rate=Decimal("-0.034000"),
            current_medallions=545,
            cash_flow=Decimal("10000.00"),
        )
    r_wp_1 = client.get(reverse("csuite:dashboard"), {"tab": "weekly_pnl", "sub": "ledger"})
    assert r_wp_1.status_code == 200
    assert len(r_wp_1.context["weekly_pnl_pg"]["items"]) == 52
    assert r_wp_1.context["weekly_pnl_pg"]["total_count"] >= 60

    # 5. /ops/finance/csuite/?tab=medallions&filter=departed -> 50 on page 1, 10 on page 2, filter preserved
    r_med_1 = client.get(reverse("csuite:dashboard"), {"tab": "medallions", "filter": "departed"})
    assert r_med_1.status_code == 200
    assert len(r_med_1.context["medallions_pg"]["items"]) == 50
    assert r_med_1.context["medallions_pg"]["total_count"] == 60
    assert "filter=departed" in r_med_1.content.decode("utf-8")
    r_med_2 = client.get(reverse("csuite:dashboard"), {"tab": "medallions", "filter": "departed", "page": "2"})
    assert len(r_med_2.context["medallions_pg"]["items"]) == 10

