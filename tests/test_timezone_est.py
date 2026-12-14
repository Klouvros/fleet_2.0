from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.balances.models import WeeklyBalanceEntry, WeeklyBalanceSheet
from apps.balances.services import get_current_week_monday
from apps.check_ins.models import CheckInAssignee, CheckInRecord
from apps.check_ins.services import format_check_in_slack_message
from apps.core.models import StaffModuleAccess, User
from apps.core.time_utils import (
    EASTERN_TZ,
    eastern_today,
    format_est_csv_datetime,
    format_est_datetime,
    to_eastern,
)
from apps.driver_requests.models import (
    CurbFleetReconciliation,
    CurbFleetSyncRun,
    DriverChangeItem,
    DriverChangeRequest,
)
from sync_worker.sync_pos import SQL_DRIVER_BALANCES

# Known UTC timestamp: Monday Dec 14, 2026 at 01:30:00 UTC == Sunday Dec 13, 2026 at 8:30:00 PM EST
KNOWN_UTC_DT = datetime(2026, 12, 14, 1, 30, 0, tzinfo=dt_timezone.utc)
# Known summer UTC timestamp: Wednesday Jul 15, 2026 at 01:30:00 UTC == Tuesday Jul 14, 2026 at 9:30:00 PM EDT
KNOWN_SUMMER_UTC_DT = datetime(2026, 7, 15, 1, 30, 0, tzinfo=dt_timezone.utc)


def _make_admin(username: str) -> User:
    group, _ = Group.objects.get_or_create(name="Admin")
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )
    user.groups.add(group)
    StaffModuleAccess.objects.get_or_create(
        user=user,
        module_key="driver_requests",
        defaults={"access_level": StaffModuleAccess.AccessLevel.EDIT},
    )
    StaffModuleAccess.objects.get_or_create(
        user=user,
        module_key="balances",
        defaults={"access_level": StaffModuleAccess.AccessLevel.EDIT},
    )
    return user


def test_django_settings_use_eastern_timezone_and_utc_db_storage():
    assert settings.TIME_ZONE == "America/New_York"
    assert settings.USE_TZ is True
    assert "Eastern Standard Time" in SQL_DRIVER_BALANCES
    assert "GETUTCDATE()" in SQL_DRIVER_BALANCES


def test_time_utils_winter_est_summer_edt_and_naive_handling():
    assert EASTERN_TZ.key == "America/New_York"

    # Winter (EST = UTC-5)
    est_dt = to_eastern(KNOWN_UTC_DT)
    assert est_dt.year == 2026 and est_dt.month == 12 and est_dt.day == 13
    assert est_dt.hour == 20 and est_dt.minute == 30
    assert format_est_datetime(KNOWN_UTC_DT) == "Dec 13, 2026 8:30 PM EST"
    assert (
        format_est_datetime(KNOWN_UTC_DT, include_seconds=True)
        == "12/13/2026 08:30:00 PM EST"
    )
    assert format_est_csv_datetime(KNOWN_UTC_DT) == "2026-12-13 20:30:00 EST"

    # Summer (EDT = UTC-4)
    assert format_est_datetime(KNOWN_SUMMER_UTC_DT) == "Jul 14, 2026 9:30 PM EDT"
    assert format_est_csv_datetime(KNOWN_SUMMER_UTC_DT) == "2026-07-14 21:30:00 EDT"

    # Naive UTC datetime treated as UTC -> converted cleanly to Eastern
    naive_utc = datetime(2026, 12, 14, 1, 30, 0)
    assert format_est_datetime(naive_utc) == "Dec 13, 2026 8:30 PM EST"

    # Plain date passes through untouched; None returns empty string
    plain_date = date(2026, 12, 13)
    assert to_eastern(plain_date) == plain_date
    assert format_est_datetime(None) == ""
    assert format_est_csv_datetime(None) == ""


def test_evening_cutoff_after_7pm_est_does_not_roll_over_to_monday():
    # At 2026-12-14 01:30:00 UTC (Sunday 8:30 PM EST), Eastern date is Sunday 2026-12-13
    with patch("django.utils.timezone.now", return_value=KNOWN_UTC_DT):
        assert eastern_today() == date(2026, 12, 13)
        # Monday of that week MUST still be 2026-12-07, NOT 2026-12-14!
        assert get_current_week_monday() == date(2026, 12, 7)


@pytest.mark.django_db
def test_check_in_slack_message_formats_eastern_time_with_tz():
    assignee = CheckInAssignee.objects.create(
        name="Dispatch", slack_user_ids="U12345", is_active=True
    )
    rec = CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Evening Driver",
        hack_license="5318178",
        medallion_no="8B71",
        reason_for_visit="Question",
        assigned_to=assignee,
        checked_in_at=KNOWN_UTC_DT,
    )
    msg = format_check_in_slack_message(rec)
    assert "TIME: 12/13/2026 08:30:00 PM EST" in msg
    assert "12/14/2026" not in msg


@pytest.mark.django_db
def test_balances_print_and_csv_render_eastern_timestamps(client):
    admin = _make_admin("admin_tz_bal")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    sheet = WeeklyBalanceSheet.objects.create(
        week_date=date(2026, 12, 7),
        title="Week of Dec 7, 2026",
    )
    WeeklyBalanceSheet.objects.filter(pk=sheet.pk).update(pulled_at=KNOWN_UTC_DT)
    sheet.refresh_from_db()

    WeeklyBalanceEntry.objects.create(
        sheet=sheet,
        medallion_no="8B71",
        driver_name="Jane Driver",
        hack_license="5318178",
        monday_balance=Decimal("-500.00"),
        lease_type="DOV",
    )

    # Print view renders both Printed and Pulled timestamps in Eastern Time
    with patch("django.utils.timezone.now", return_value=KNOWN_UTC_DT):
        print_resp = client.get(reverse("balances:print") + "?week=2026-12-07")
    assert print_resp.status_code == 200
    print_html = print_resp.content.decode()
    assert "Dec 13, 2026 8:30 PM EST" in print_html
    assert "Dec 14, 2026" not in print_html
    assert "01:30" not in print_html

    # Balances CSV export renders Pulled At in Eastern Time
    csv_resp = client.get(reverse("balances:export") + "?week=2026-12-07")
    assert csv_resp.status_code == 200
    csv_text = csv_resp.content.decode()
    assert "2026-12-13 20:30:00 EST" in csv_text
    assert "2026-12-14 01:30" not in csv_text


@pytest.mark.django_db
def test_driver_requests_csv_and_reconciliation_header_render_eastern_time(client):
    admin = _make_admin("admin_tz_dr")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    req = DriverChangeRequest.objects.create(
        medallion_no="8B71",
        request_type=DriverChangeRequest.RequestType.ADD,
        add_timing=DriverChangeRequest.AddTiming.EARLIEST,
        submitted_by=admin,
    )
    DriverChangeRequest.objects.filter(pk=req.pk).update(created_at=KNOWN_UTC_DT)
    DriverChangeItem.objects.create(
        request=req, action=DriverChangeItem.Action.ADD, hack_license="5318178"
    )

    # Add / Remove Drivers CSV export renders Submitted At in EST (not UTC!)
    csv_resp = client.get(reverse("driver_requests:export") + "?tab=open")
    assert csv_resp.status_code == 200
    csv_text = csv_resp.content.decode()
    assert "2026-12-13 20:30:00 EST" in csv_text
    assert "2026-12-14 01:30" not in csv_text

    # Reconciliation freshness header & reconciliation CSV export render Eastern Time
    run = CurbFleetSyncRun.objects.create(
        run_scope=CurbFleetSyncRun.RunScope.FULL,
        status=CurbFleetSyncRun.Status.SUCCESS,
        total_medallions=10,
        matched_count=9,
        mismatch_count=1,
        duration_seconds=2.4,
    )
    CurbFleetSyncRun.objects.filter(pk=run.pk).update(
        started_at=KNOWN_UTC_DT, finished_at=KNOWN_UTC_DT
    )
    CurbFleetReconciliation.objects.create(
        medallion_no="8B72",
        status=CurbFleetReconciliation.Status.MISMATCH,
        mismatch_type=CurbFleetReconciliation.MismatchType.IN_CURB_ONLY,
        in_curb_only=[{"hack": "6016706", "name": "John Switch"}],
        first_mismatched_at=KNOWN_UTC_DT,
        last_checked_at=KNOWN_UTC_DT,
    )

    recon_html = client.get(
        reverse("driver_requests:dashboard") + "?tab=reconciliation"
    ).content.decode()
    assert "Dec 13, 2026 8:30 PM EST" in recon_html
    assert "Dec 14, 2026 1:30 AM" not in recon_html

    recon_csv = client.get(
        reverse("driver_requests:recon_export") + "?recon_filter=mismatches"
    ).content.decode()
    assert "2026-12-13 20:30:00 EST" in recon_csv
    assert "2026-12-14 01:30" not in recon_csv


@pytest.mark.django_db
def test_ops_base_template_bekmans_heartbeat_displays_eastern_time(client, seeded_pos_mirror):
    admin = _make_admin("admin_tz_ops")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    with seeded_pos_mirror.cursor() as cur:
        cur.execute(
            """
            UPDATE pos_mirror.pos_sync_heartbeat
            SET last_success_at = %s, status = 'OK'
            WHERE job_name = 'pos_full_sync';
            """,
            (KNOWN_UTC_DT,),
        )
    seeded_pos_mirror.commit()

    try:
        resp = client.get("/ops/")
        assert resp.status_code == 200
        assert resp.context["pos_sync"]["last_success_at_est"] == "Dec 13, 2026 8:30 PM EST"
        html = resp.content.decode()
        assert "Dec 13, 2026 8:30 PM EST" in html
        assert "Dec 14, 2026" not in html
    finally:
        with seeded_pos_mirror.cursor() as cur:
            cur.execute(
                """
                UPDATE pos_mirror.pos_sync_heartbeat
                SET last_success_at = NOW(), status = 'OK'
                WHERE job_name = 'pos_full_sync';
                """
            )
        seeded_pos_mirror.commit()
