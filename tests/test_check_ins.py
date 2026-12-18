from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from apps.check_ins.models import (
    REDUNDANT_REASON_RELATIONSHIPS,
    CheckInAssignee,
    CheckInRecord,
    CheckInSlackLog,
    SlackCheckInSettings,
)
from apps.check_ins.services import (
    format_check_in_slack_message,
    lookup_driver_by_hack,
)
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import MODULE_BY_KEY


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
        ["check_ins", "contracts", "driver_audit", "savings", "hack_ups", "balances", "driver_requests", "sms"]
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


def _seed_lookup_drivers(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9501 AND 9509;")
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, cell_phone, home_phone, email,
                hack_license, date_hire, status_id, medallion_no, lease_type_txt, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW());
            """,
            [
                # Same hack 6010662 has Inactive (status_id=2), Secondary (status_id=1), and Primary (status_id=0)
                (
                    9501, "Muhammad", "Niang", "917-555-0001", None, "old@example.com",
                    "6010662", datetime(2020, 1, 1), 2, "1Z99", "OLD",
                ),
                (
                    9502, "Muhammad", "Niang", "917-555-0002", None, "sec@example.com",
                    "6010662", datetime(2023, 5, 1), 1, "2Z88", "SECOND",
                ),
                (
                    9503, "Muhammad", "Niang", "917-555-6010", None, "mniang@example.com",
                    "6010662", datetime(2024, 2, 10), 0, "6L37", "DOV",
                ),
                # Secondary-only active driver
                (
                    9504, "Sofia", "Second", None, "718-555-2222", "sofia@example.com",
                    "6020002", datetime(2024, 6, 1), 1, "3K11", "WKLY",
                ),
                # Former/Inactive-only driver
                (
                    9505, "Carlos", "Former", "646-555-3333", None, "carlos@example.com",
                    "6030003", datetime(2021, 3, 15), 2, "9P99", "DOV",
                ),
            ],
        )
    pg_conn.commit()


def _cleanup_lookup_drivers(pg_conn) -> None:
    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM pos_mirror.pos_drivers WHERE driver_id BETWEEN 9501 AND 9509;")
    pg_conn.commit()


@pytest.mark.django_db
def test_seeded_defaults_and_webhook_encryption_round_trip(client):
    # 1. Verify data migration seeded singleton settings, 2 groups, and 9 reps
    cfg = SlackCheckInSettings.get_solo()
    assert cfg.pk == 1
    assert cfg.is_enabled is True
    assert cfg.has_webhook_url is False

    accidents = CheckInAssignee.objects.get(name="Accidents")
    assert accidents.is_group is True
    assert accidents.format_slack_mentions() == "<@U03KDV6S4P3> <@U047LB8UR7B> <@U0445DBRCSW>"

    cs_group = CheckInAssignee.objects.get(name="Customer Service")
    assert cs_group.is_group is True
    assert cs_group.format_slack_mentions() == "Customer Service"

    renu = CheckInAssignee.objects.get(name="Renu")
    assert renu.is_group is False
    assert renu.format_slack_mentions() == "<@U018BCQPBB4>"

    assert CheckInAssignee.objects.filter(is_group=False).count() >= 9

    # 2. Admin saves webhook URL -> Fernet encrypted in DB, NEVER rendered in HTML
    admin = _make_user("admin_ci_cfg", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    secret_url = "https://hooks.slack.com/services/T00000000/B00000000/SUPERSECRETTOKEN123"
    resp_save = client.post(
        reverse("check_ins_settings:slack_settings"),
        {
            "is_enabled": "on",
            "channel_label": "#check-in-alerts",
            "webhook_url": secret_url,
        },
    )
    assert resp_save.status_code == 302

    cfg.refresh_from_db()
    assert cfg.has_webhook_url is True
    assert secret_url not in cfg.encrypted_webhook_url
    assert "SUPERSECRETTOKEN123" not in cfg.encrypted_webhook_url
    assert cfg.get_webhook_url() == secret_url

    # GET page must NEVER leak plaintext webhook URL into HTML
    get_html = client.get(reverse("check_ins_settings:slack_settings")).content.decode()
    assert "Webhook Saved" in get_html
    assert secret_url not in get_html
    assert "SUPERSECRETTOKEN123" not in get_html

    # 3. Leaving webhook_url blank preserves the saved encrypted URL
    resp_keep = client.post(
        reverse("check_ins_settings:slack_settings"),
        {
            "is_enabled": "on",
            "channel_label": "#check-in-updated",
            "webhook_url": "",
        },
    )
    assert resp_keep.status_code == 302
    cfg.refresh_from_db()
    assert cfg.channel_label == "#check-in-updated"
    assert cfg.get_webhook_url() == secret_url

    # 4. Send Test Slack Message logs TEST_SENT via mocked requests.post
    mock_ok = MagicMock(status_code=200, text="ok")
    with patch("apps.check_ins.services.requests.post", return_value=mock_ok) as mock_post:
        resp_test = client.post(reverse("check_ins_settings:slack_test"))
        assert resp_test.status_code == 302
        assert mock_post.call_count == 1
        assert mock_post.call_args.args[0] == secret_url
    assert CheckInSlackLog.objects.filter(status=CheckInSlackLog.Status.TEST_SENT).exists()


@pytest.mark.django_db
def test_lookup_driver_by_hack_prioritizes_primary_over_secondary_and_omits_driver_id(
    client, seeded_pos_mirror
):
    _seed_lookup_drivers(seeded_pos_mirror)
    ops_user = _make_user("ops_ci_lookup", "Operations", modules=["check_ins"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    try:
        # 1. Hack 6010662 has inactive, secondary, and primary -> MUST return Primary (status_id=0)
        res_primary = lookup_driver_by_hack(" 6010662 ")
        assert res_primary is not None
        assert res_primary["found"] is True
        assert res_primary["full_name"] == "Muhammad Niang"
        assert res_primary["phone"] == "917-555-6010"
        assert res_primary["medallion_no"] == "6L37"
        assert res_primary["lease_type"] == "DOV"
        assert res_primary["status_label"] == "Active Primary"
        assert res_primary["is_active"] is True
        assert "driver_id" not in res_primary

        # 2. Secondary-only driver
        res_sec = lookup_driver_by_hack("6020002")
        assert res_sec is not None
        assert res_sec["status_label"] == "Active Secondary"
        assert res_sec["phone"] == "718-555-2222"
        assert res_sec["is_active"] is True
        assert "driver_id" not in res_sec

        # 3. Former / inactive driver
        res_old = lookup_driver_by_hack("6030003")
        assert res_old is not None
        assert res_old["status_label"] == "Former / Inactive Driver"
        assert res_old["is_active"] is False
        assert "driver_id" not in res_old

        # 4. HTMX and JSON endpoints never expose raw driver_id
        json_resp = client.get(reverse("check_ins:lookup_hack") + "?hack=6010662&format=json")
        assert json_resp.status_code == 200
        payload = json_resp.json()
        assert payload["found"] is True
        assert payload["medallion_no"] == "6L37"
        assert "driver_id" not in payload

        htmx_resp = client.get(reverse("check_ins:lookup_hack") + "?hack=6010662")
        assert htmx_resp.status_code == 200
        htmx_html = htmx_resp.content.decode()
        assert "Active Primary" in htmx_html
        assert "Med 6L37" in htmx_html
        assert "9503" not in htmx_html
    finally:
        _cleanup_lookup_drivers(seeded_pos_mirror)


@pytest.mark.django_db
def test_slack_firing_rules_formatting_error_handling_and_disabled_toggle(client):
    ops_user = _make_user("ops_ci_slack", "Operations", modules=["check_ins"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    webhook_url = "https://hooks.slack.com/services/T111/B222/SECRET_CHECKIN_HOOK"
    cfg = SlackCheckInSettings.get_solo()
    cfg.is_enabled = True
    cfg.set_webhook_url(webhook_url)
    cfg.save()

    accidents = CheckInAssignee.objects.get(name="Accidents")
    renu = CheckInAssignee.objects.get(name="Renu")
    peter = CheckInAssignee.objects.get(name="Peter")

    mock_ok = MagicMock(status_code=200, text="ok")

    # 1. Creating WITH assigned_to (Accidents group) fires Slack ONCE with exact multi-user mentions & layout
    with patch("apps.check_ins.services.requests.post", return_value=mock_ok) as mock_post:
        resp = client.post(
            reverse("check_ins:new"),
            {
                "relationship": CheckInRecord.Relationship.CURRENT_QML_DRIVER,
                "hack_license": "6010662",
                "medallion_no": "6L37",
                "visitor_name": "MUHAMMAD NIANG",
                "reason_for_visit": "Accident",
                "assigned_to": accidents.pk,
            },
        )
        assert resp.status_code == 302
        assert mock_post.call_count == 1
        sent_text = mock_post.call_args.kwargs["json"]["text"]

    assert "CSR REP ASSIGNED: <@U03KDV6S4P3> <@U047LB8UR7B> <@U0445DBRCSW>" in sent_text
    assert "TIME: " in sent_text
    assert "RELATIONSHIP TO QML: Current QML Driver" in sent_text
    assert "HACK: 6010662" in sent_text
    assert "MED: 6L37" in sent_text
    assert "NAME: MUHAMMAD NIANG" in sent_text
    assert "REASON FOR VISIT: Accident" in sent_text

    rec1 = CheckInRecord.objects.get(hack_license="6010662")
    assert rec1.last_slack_status == CheckInSlackLog.Status.SENT
    assert AuditLog.objects.filter(module="check_ins", action="CHECK_IN_CREATED", record_id=str(rec1.pk)).exists()

    # 2. Creating UNASSIGNED fires 0 Slack calls; assigning Renu fires 1; same rep fires 0;
    #    reassigning Peter fires 1; marking completed fires 0.
    with patch("apps.check_ins.services.requests.post", return_value=mock_ok) as mock_post:
        resp_unassigned = client.post(
            reverse("check_ins:new"),
            {
                "relationship": CheckInRecord.Relationship.DRIVER_LOOKING_TO_LEASE,
                "visitor_name": "Walk-In Driver",
                "phone": "917-555-1212",
                "reason_for_visit": "Driver Looking to Lease",
                "assigned_to": "",
            },
        )
        assert resp_unassigned.status_code == 302
        assert mock_post.call_count == 0

        rec2 = CheckInRecord.objects.get(visitor_name="Walk-In Driver")
        assert rec2.assigned_to is None

        # Assign to Renu -> 1 Slack call with <@U018BCQPBB4>
        resp_assign = client.post(
            reverse("check_ins:assign", kwargs={"pk": rec2.pk}),
            {"assigned_to": renu.pk},
            HTTP_HX_REQUEST="true",
        )
        assert resp_assign.status_code == 200
        assert mock_post.call_count == 1
        assert "CSR REP ASSIGNED: <@U018BCQPBB4>" in mock_post.call_args.kwargs["json"]["text"]

        # Re-submitting same rep (Renu) -> 0 additional Slack calls
        client.post(
            reverse("check_ins:assign", kwargs={"pk": rec2.pk}),
            {"assigned_to": renu.pk},
            HTTP_HX_REQUEST="true",
        )
        assert mock_post.call_count == 1

        # Reassigning to Peter -> 1 additional Slack call with <@U0445DBRCSW>
        client.post(
            reverse("check_ins:assign", kwargs={"pk": rec2.pk}),
            {"assigned_to": peter.pk},
            HTTP_HX_REQUEST="true",
        )
        assert mock_post.call_count == 2
        assert "CSR REP ASSIGNED: <@U0445DBRCSW>" in mock_post.call_args.kwargs["json"]["text"]

        # Marking completed -> 0 additional Slack calls
        resp_done = client.post(
            reverse("check_ins:complete", kwargs={"pk": rec2.pk}),
            HTTP_HX_REQUEST="true",
        )
        assert resp_done.status_code == 200
        assert mock_post.call_count == 2

    rec2.refresh_from_db()
    assert rec2.serviced is True
    assert rec2.serviced_by == ops_user
    assert rec2.serviced_at is not None

    # 3. Slack HTTP 500 and RequestException NEVER fail check-in save and log FAILED without leaking webhook URL
    mock_500 = MagicMock(status_code=500, text="internal_error")
    with patch("apps.check_ins.services.requests.post", return_value=mock_500):
        resp_500 = client.post(
            reverse("check_ins:new"),
            {
                "relationship": CheckInRecord.Relationship.CURRENT_QML_DRIVER,
                "visitor_name": "HTTP 500 Visitor",
                "reason_for_visit": "Question",
                "assigned_to": renu.pk,
            },
        )
        assert resp_500.status_code == 302
    rec_500 = CheckInRecord.objects.get(visitor_name="HTTP 500 Visitor")
    assert rec_500.last_slack_status == CheckInSlackLog.Status.FAILED
    log_500 = rec_500.slack_logs.first()
    assert log_500.status == CheckInSlackLog.Status.FAILED
    assert webhook_url not in log_500.error_message

    with patch(
        "apps.check_ins.services.requests.post",
        side_effect=requests.ConnectionError(f"Failed connecting to {webhook_url}"),
    ):
        resp_exc = client.post(
            reverse("check_ins:new"),
            {
                "relationship": CheckInRecord.Relationship.CURRENT_QML_DRIVER,
                "visitor_name": "Timeout Visitor",
                "reason_for_visit": "Car Issues",
                "assigned_to": peter.pk,
            },
        )
        assert resp_exc.status_code == 302
    rec_exc = CheckInRecord.objects.get(visitor_name="Timeout Visitor")
    assert rec_exc.last_slack_status == CheckInSlackLog.Status.FAILED
    log_exc = rec_exc.slack_logs.first()
    assert log_exc.status == CheckInSlackLog.Status.FAILED
    assert webhook_url not in log_exc.error_message
    assert "SECRET_CHECKIN_HOOK" not in log_exc.error_message

    # 4. When is_enabled=False -> logs SKIPPED_DISABLED and makes 0 HTTP calls
    cfg.is_enabled = False
    cfg.save()
    with patch("apps.check_ins.services.requests.post") as mock_post_disabled:
        resp_dis = client.post(
            reverse("check_ins:new"),
            {
                "relationship": CheckInRecord.Relationship.BUY_SELL_MEDALLION,
                "visitor_name": "Owner Disabled Slack",
                "owner_medallions_or_corp": "9A11 / Alpha Cab",
                "buy_or_sell": "Sell",
                "has_medallion_loan": "yes",
                "loan_payoff_estimate": "$120,000",
                "reason_for_visit": "Selling medallion",
                "assigned_to": renu.pk,
            },
        )
        assert resp_dis.status_code == 302
        assert mock_post_disabled.call_count == 0

    rec_dis = CheckInRecord.objects.get(visitor_name="Owner Disabled Slack")
    assert rec_dis.last_slack_status == CheckInSlackLog.Status.SKIPPED_DISABLED
    assert "MED: 9A11 / Alpha Cab" in format_check_in_slack_message(rec_dis)
    assert rec_dis.slack_logs.filter(status=CheckInSlackLog.Status.SKIPPED_DISABLED).exists()


@pytest.mark.django_db
def test_check_ins_rbac_history_and_csv_export(client):
    no_access = _make_user("ops_no_ci", "Operations", modules=[])
    ro_user = _make_user("ro_ci", "Read-Only", modules=["check_ins"])
    ops_user = _make_user("ops_ci_rbac", "Operations", modules=["check_ins"])
    admin = _make_user("admin_ci_rbac", "Admin")

    renu = CheckInAssignee.objects.get(name="Renu")
    rec_waiting = CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Waiting Visitor",
        hack_license="5511223",
        reason_for_visit="Ticket",
    )
    CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.BUY_SELL_MEDALLION,
        visitor_name="=Formula Owner",
        phone="212-555-9999",
        owner_medallions_or_corp="8B88",
        buy_or_sell="Buy",
        has_medallion_loan=False,
        serviced=True,
        serviced_at=timezone.now(),
        serviced_by=ops_user,
    )

    # 1. Staff without check_ins module -> 403 everywhere, no sidebar link
    assert client.login(username=no_access.username, password="StrongPass#2026!")
    assert reverse("check_ins:dashboard") not in client.get("/ops/").content.decode()
    assert client.get(reverse("check_ins:dashboard")).status_code == 403
    assert client.get(reverse("check_ins:new")).status_code == 403
    assert client.get(reverse("check_ins:live_table")).status_code == 403
    assert client.get(reverse("check_ins:lookup_hack") + "?hack=5511223").status_code == 403
    assert client.get(reverse("check_ins:export")).status_code == 403
    assert client.get(reverse("check_ins_settings:slack_settings")).status_code == 403

    # 2. Read-Only WITH check_ins -> 200 on read views & CSV, 403 on create/assign/complete & Slack settings
    client.logout()
    assert client.login(username=ro_user.username, password="StrongPass#2026!")
    dash_resp = client.get(reverse("check_ins:dashboard"))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode()
    assert "Medallion Owners" not in dash_html
    assert "?tab=owners" not in dash_html

    # Visiting legacy ?tab=owners directly does not error and falls back cleanly to live tab
    owners_fallback = client.get(reverse("check_ins:dashboard") + "?tab=owners")
    assert owners_fallback.status_code == 200
    assert owners_fallback.context["active_tab"] == "live"

    assert client.get(reverse("check_ins:dashboard") + "?tab=history").status_code == 200
    assert client.get(reverse("check_ins:live_table")).status_code == 200

    csv_resp = client.get(reverse("check_ins:export") + "?scope=history")
    assert csv_resp.status_code == 200
    assert "'=Formula Owner" in csv_resp.content.decode()

    assert client.get(reverse("check_ins:new")).status_code == 403
    assert client.post(
        reverse("check_ins:new"),
        {"relationship": CheckInRecord.Relationship.CURRENT_QML_DRIVER, "visitor_name": "Blocked"},
    ).status_code == 403
    assert client.post(
        reverse("check_ins:assign", kwargs={"pk": rec_waiting.pk}),
        {"assigned_to": renu.pk},
    ).status_code == 403
    assert client.post(
        reverse("check_ins:complete", kwargs={"pk": rec_waiting.pk}),
    ).status_code == 403
    assert client.get(reverse("check_ins_settings:slack_settings")).status_code == 403

    # 3. Operations WITH check_ins -> 403 on Admin Settings /ops/settings/slack/
    client.logout()
    assert client.login(username=ops_user.username, password="StrongPass#2026!")
    assert client.get(reverse("check_ins_settings:slack_settings")).status_code == 403
    assert client.post(reverse("check_ins_settings:slack_test")).status_code == 403
    assert client.post(reverse("check_ins_settings:assignee_create"), {"name": "Nope"}).status_code == 403

    # 4. Admin can manage assignees cleanly
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    assert client.get(reverse("check_ins_settings:slack_settings")).status_code == 200
    resp_add = client.post(
        reverse("check_ins_settings:assignee_create"),
        {
            "name": "Dispatch Desk",
            "is_group": "on",
            "slack_user_ids": "U111111, U222222",
            "member_labels": "Alex, Sam",
            "sort_order": "5",
            "is_active": "on",
        },
    )
    assert resp_add.status_code == 302
    created_grp = CheckInAssignee.objects.get(name="Dispatch Desk")
    assert created_grp.format_slack_mentions() == "<@U111111> <@U222222>"


@pytest.mark.django_db
def test_ops_scorecard_check_in_card_visibility_and_severity(client):
    ops_ci = _make_user("ops_ci_scorecard", "Operations", modules=["check_ins"])
    assert client.login(username=ops_ci.username, password="StrongPass#2026!")
    renu = CheckInAssignee.objects.get(name="Renu")

    # 1. No waiting visitors -> card hidden (All Clear)
    resp_none = client.get("/ops/")
    assert resp_none.status_code == 200
    assert "check_in" not in {
        c["key"] for c in resp_none.context["attention_cards"]
    }
    assert 'data-dashboard-state="all-clear"' in resp_none.content.decode()

    # 2. Assigned visitor waiting < 20m -> AMBER card with title "Office Check-In"
    rec = CheckInRecord.objects.create(
        checked_in_at=timezone.now() - timedelta(minutes=5),
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Lobby Driver",
        assigned_to=renu,
        serviced=False,
    )
    resp_amber = client.get("/ops/")
    cards_amber = {c["key"]: c for c in resp_amber.context["attention_cards"]}
    assert cards_amber["check_in"]["title"] == "Office Check-In"
    assert cards_amber["check_in"]["severity"] == "amber"
    assert cards_amber["check_in"]["count"] == 1
    assert cards_amber["check_in"]["url"] == reverse("check_ins:dashboard") + "?tab=live"

    # 3. Visitor unassigned -> RED card
    rec.assigned_to = None
    rec.save(update_fields=["assigned_to"])
    resp_red_unassigned = client.get("/ops/")
    cards_red = {c["key"]: c for c in resp_red_unassigned.context["attention_cards"]}
    assert cards_red["check_in"]["severity"] == "red"
    assert any("1 unassigned" in d for d in cards_red["check_in"]["details"])

    # 4. Assigned visitor waiting >= 20m -> RED card
    rec.assigned_to = renu
    rec.checked_in_at = timezone.now() - timedelta(minutes=25)
    rec.save(update_fields=["assigned_to", "checked_in_at"])
    resp_red_wait = client.get("/ops/")
    cards_wait = {c["key"]: c for c in resp_red_wait.context["attention_cards"]}
    assert cards_wait["check_in"]["severity"] == "red"

    # 5. Mark completed -> card disappears completely (All Clear)
    rec.serviced = True
    rec.serviced_at = timezone.now()
    rec.save(update_fields=["serviced", "serviced_at"])
    resp_clear = client.get("/ops/")
    assert "check_in" not in {
        c["key"] for c in resp_clear.context["attention_cards"]
    }
    assert 'data-dashboard-state="all-clear"' in resp_clear.content.decode()


@pytest.mark.django_db
def test_admin_only_delete_on_historical_check_in_preserves_slack_logs_and_blocks_live(client):
    admin = _make_user("admin_ci_del", "Admin")
    ops_user = _make_user("ops_ci_del", "Operations", modules=["check_ins"])
    ro_user = _make_user("ro_ci_del", "Read-Only", modules=["check_ins"])

    live_rec = CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Still Waiting",
        hack_license="7700111",
        medallion_no="7A11",
        serviced=False,
    )
    hist_rec = CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Completed Visitor",
        hack_license="7700222",
        medallion_no="7A22",
        serviced=True,
        serviced_at=timezone.now(),
        serviced_by=ops_user,
    )
    slack_log = CheckInSlackLog.objects.create(
        check_in=hist_rec,
        assignee_name="Renu",
        status=CheckInSlackLog.Status.SENT,
        payload_preview="Test preview",
    )

    delete_hist_url = reverse("check_ins:delete_record", kwargs={"pk": hist_rec.pk})
    delete_live_url = reverse("check_ins:delete_record", kwargs={"pk": live_rec.pk})

    # 1. Operations & Read-Only get 403 on delete and do NOT see Delete button on ?tab=history
    for user in (ops_user, ro_user):
        client.logout()
        assert client.login(username=user.username, password="StrongPass#2026!")
        hist_html = client.get(reverse("check_ins:dashboard") + "?tab=history").content.decode()
        assert delete_hist_url not in hist_html
        assert client.post(delete_hist_url).status_code == 403

    # 2. Admin sees Delete button on ?tab=history
    client.logout()
    assert client.login(username=admin.username, password="StrongPass#2026!")
    admin_hist_html = client.get(reverse("check_ins:dashboard") + "?tab=history").content.decode()
    assert delete_hist_url in admin_hist_html

    # 3. Attempting to delete an active unserviced record is rejected cleanly (400)
    resp_live = client.post(delete_live_url)
    assert resp_live.status_code == 400
    assert CheckInRecord.objects.filter(pk=live_rec.pk).exists()

    # 4. Deleting a completed historical record succeeds, preserves CheckInSlackLog, writes AuditLog
    hist_pk = hist_rec.pk
    resp_del = client.post(delete_hist_url, {"return_qs": "tab=history&q=Completed"})
    assert resp_del.status_code == 302
    assert resp_del["Location"].endswith("?tab=history&q=Completed")
    assert not CheckInRecord.objects.filter(pk=hist_pk).exists()

    slack_log.refresh_from_db()
    assert slack_log.check_in is None

    audit = AuditLog.objects.get(
        module="check_ins",
        record_id=str(hist_pk),
        action="CHECK_IN_DELETED",
    )
    assert audit.actor == admin
    assert audit.diff_json["visitor_name"] == "Completed Visitor"
    assert audit.diff_json["hack_license"] == "7700222"
    assert audit.diff_json["medallion_no"] == "7A22"
    assert audit.diff_json["relationship"] == CheckInRecord.Relationship.CURRENT_QML_DRIVER
    assert audit.diff_json["checked_in_at"]


@pytest.mark.django_db
def test_redundant_reason_relationships_clear_form_omit_slack_line_and_auto_lookup(client):
    ops_user = _make_user("ops_ci_reason", "Operations", modules=["check_ins"])
    assert client.login(username=ops_user.username, password="StrongPass#2026!")

    # 1. New Check-In form has auto-trigger input lookup with spinner and NO manual Lookup button
    new_html = client.get(reverse("check_ins:new")).content.decode()
    assert 'hx-trigger="input changed delay:350ms"' in new_html
    assert 'id="hack-lookup-spinner"' in new_html
    assert ">Lookup<" not in new_html

    renu = CheckInAssignee.objects.get(name="Renu")
    cfg = SlackCheckInSettings.get_solo()
    cfg.is_enabled = False
    cfg.save()

    # 2. All 4 REDUNDANT_REASON_RELATIONSHIPS strip stale reason_for_visit & omit REASON FOR VISIT line in Slack
    assert len(REDUNDANT_REASON_RELATIONSHIPS) == 4
    for idx, rel in enumerate(sorted(REDUNDANT_REASON_RELATIONSHIPS)):
        resp = client.post(
            reverse("check_ins:new"),
            {
                "relationship": rel,
                "visitor_name": f"Redundant Visitor {idx}",
                "owner_medallions_or_corp": f"9R0{idx}",
                "reason_for_visit": "Stale reason text that must be cleared",
                "assigned_to": renu.pk,
            },
        )
        assert resp.status_code == 302
        rec = CheckInRecord.objects.get(visitor_name=f"Redundant Visitor {idx}")
        assert rec.reason_for_visit == ""
        slack_msg = format_check_in_slack_message(rec)
        assert "REASON FOR VISIT:" not in slack_msg
        assert f"RELATIONSHIP TO QML: {rel}" in slack_msg

    # 3. Non-redundant relationships preserve reason_for_visit & include REASON FOR VISIT line in Slack
    for rel, reason in (
        (CheckInRecord.Relationship.CURRENT_QML_DRIVER, "Switch Car"),
        (CheckInRecord.Relationship.SPEAK_TO_REP_OTHER, "Speak with Renu"),
    ):
        resp = client.post(
            reverse("check_ins:new"),
            {
                "relationship": rel,
                "visitor_name": f"Keep Reason {reason}",
                "reason_for_visit": reason,
                "assigned_to": renu.pk,
            },
        )
        assert resp.status_code == 302
        rec = CheckInRecord.objects.get(visitor_name=f"Keep Reason {reason}")
        assert rec.reason_for_visit == reason
        slack_msg = format_check_in_slack_message(rec)
        assert f"REASON FOR VISIT: {reason}" in slack_msg


@pytest.mark.django_db
def test_no_front_desk_wording_in_check_in_ui_and_registry(client):
    admin = _make_user("admin_ci_copy", "Admin")
    assert client.login(username=admin.username, password="StrongPass#2026!")

    CheckInRecord.objects.create(
        relationship=CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        visitor_name="Copy Check Visitor",
        serviced=False,
    )

    mod = MODULE_BY_KEY["check_ins"]
    assert "front desk" not in mod["label"].lower()
    assert "front-desk" not in mod["label"].lower()
    assert "front desk" not in mod["description"].lower()
    assert "front-desk" not in mod["description"].lower()

    for url in (
        "/ops/",
        reverse("check_ins:dashboard"),
        reverse("check_ins:new"),
        reverse("check_ins_settings:slack_settings"),
    ):
        body = client.get(url).content.decode().lower()
        assert "front desk" not in body, f"Found 'front desk' in {url}"
        assert "front-desk" not in body, f"Found 'front-desk' in {url}"
