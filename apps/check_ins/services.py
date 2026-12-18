import re
from datetime import datetime

import requests
from django.db.models import Q
from django.utils import timezone

from apps.check_ins.models import (
    REDUNDANT_REASON_RELATIONSHIPS,
    CheckInRecord,
    CheckInSlackLog,
    SlackCheckInSettings,
)
from apps.core.time_utils import EASTERN_TZ, format_est_datetime, to_eastern
from apps.pos_mirror.models import PosDriver

NY_TZ = EASTERN_TZ

QUICK_REASON_CHIPS = (
    "Accident",
    "Driver Looking to Lease",
    "Question",
    "Car Issues",
    "Return",
    "Ticket",
    "Payment",
    "Switch Car",
    "Pick up car",
)

HOW_HEARD_PRESETS = (
    "Used to Drive for QML",
    "Referral by friend",
    "Drove by Building",
    "Google / Online",
    "Advertisement",
)

RELATIONSHIP_CARD_META = (
    {
        "value": CheckInRecord.Relationship.CURRENT_QML_DRIVER,
        "short_label": "Current QML Driver",
        "group": "driver",
        "hint": "Active or returning QML driver",
    },
    {
        "value": CheckInRecord.Relationship.NEW_DRIVER,
        "short_label": "New Driver",
        "group": "prospect",
        "hint": "First-time applicant / inquiry",
    },
    {
        "value": CheckInRecord.Relationship.DRIVER_LOOKING_TO_LEASE,
        "short_label": "Driver Looking to Lease",
        "group": "prospect",
        "hint": "Seeking a taxi / WAV lease",
    },
    {
        "value": CheckInRecord.Relationship.BUY_SELL_MEDALLION,
        "short_label": "Buy/Sell Medallion",
        "group": "owner_buysell",
        "hint": "Medallion purchase or sale inquiry",
    },
    {
        "value": CheckInRecord.Relationship.CURRENT_OWNER_LEASING,
        "short_label": "Current Owner Leasing to QML",
        "group": "owner",
        "hint": "Existing medallion owner",
    },
    {
        "value": CheckInRecord.Relationship.NEW_OWNER_LEASING,
        "short_label": "New Owner Looking to Lease",
        "group": "owner",
        "hint": "Prospective medallion owner",
    },
    {
        "value": CheckInRecord.Relationship.SPEAK_TO_REP_OTHER,
        "short_label": "Speak to Specific Rep / Other",
        "group": "other",
        "hint": "General walk-in or rep request",
    },
)


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection on CSV exports."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def format_wait_minutes(minutes: int) -> str:
    mins = max(0, int(minutes))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h {rem}m"


def _driver_priority_key(driver: PosDriver) -> tuple:
    """
    Sort priority when multiple PosDriver rows share a hack license:
    0 -> Primary Active (status_id = 0)
    1 -> Secondary Active (status_id = 1)
    2 -> Inactive / Former
    Tie-break by most recent date_hire descending, then highest internal driver_id.
    """
    if driver.status_id == 0:
        rank = 0
    elif driver.status_id == 1:
        rank = 1
    else:
        rank = 2

    hire_ts = driver.date_hire.timestamp() if driver.date_hire else -1e15
    return (rank, -hire_ts, -driver.driver_id)


def lookup_driver_by_hack(hack_license: str) -> dict | None:
    """
    Read-only lookup against pos_mirror.pos_drivers by hack license.
    Prioritizes Primary Active (status_id=0) > Secondary Active (status_id=1) > Former/Inactive.
    Never exposes raw internal driver_id.
    """
    raw = (hack_license or "").strip()
    if not raw:
        return None

    compact = re.sub(r"[\s\-]+", "", raw)
    candidates_q = Q(hack_license__iexact=raw)
    if compact and compact.lower() != raw.lower():
        candidates_q |= Q(hack_license__iexact=compact)

    matches = list(PosDriver.objects.filter(candidates_q))
    if not matches:
        return None

    matches.sort(key=_driver_priority_key)
    best = matches[0]

    lease_type = (best.lease_type_txt or "").strip()
    if best.status_id == 0:
        status_label = "Active Primary"
        role_snapshot = f"Primary ({lease_type})" if lease_type else "Primary"
        is_active = True
    elif best.status_id == 1:
        status_label = "Active Secondary"
        role_snapshot = f"Secondary ({lease_type})" if lease_type else "Secondary"
        is_active = True
    else:
        status_label = "Former / Inactive Driver"
        role_snapshot = "Former QML Driver"
        is_active = False

    phone = (best.cell_phone or "").strip() or (best.home_phone or "").strip()
    full_name = (best.full_name or "").strip() or (best.nickname or "").strip()

    return {
        "found": True,
        "hack_license": (best.hack_license or raw).strip().upper(),
        "full_name": full_name,
        "phone": phone,
        "email": (best.email or "").strip(),
        "medallion_no": (best.medallion_no or "").strip().upper(),
        "lease_type": lease_type,
        "status_label": status_label,
        "role_snapshot": role_snapshot,
        "is_active": is_active,
        "hire_date": best.date_hire.date().isoformat() if best.date_hire else "",
    }


def _format_ny_timestamp(dt: datetime | None) -> str:
    target = dt or timezone.now()
    return format_est_datetime(target, include_tz=True, include_seconds=True)


def format_check_in_slack_message(check_in: CheckInRecord) -> str:
    """
    Format the operational Check-In Slack alert in America/New_York time.
    """
    mentions = check_in.assigned_to.format_slack_mentions() if check_in.assigned_to else ""
    time_str = _format_ny_timestamp(check_in.checked_in_at)
    med_value = (check_in.medallion_no or "").strip() or (
        check_in.owner_medallions_or_corp or ""
    ).strip()
    reason_text = (check_in.reason_for_visit or "").strip()

    lines = [
        f"CSR REP ASSIGNED: {mentions}",
        f"TIME: {time_str}",
        f"RELATIONSHIP TO QML: {check_in.relationship}",
        f"HACK: {(check_in.hack_license or '').strip()}",
        f"MED: {med_value}",
        f"NAME: {(check_in.visitor_name or '').strip()}",
    ]
    if not (check_in.relationship in REDUNDANT_REASON_RELATIONSHIPS and not reason_text):
        lines.append(f"REASON FOR VISIT: {reason_text}")
    return "\n".join(lines)


def _redact_url(text: str, secret_url: str) -> str:
    if not text:
        return ""
    if secret_url and secret_url in text:
        return text.replace(secret_url, "[REDACTED_WEBHOOK_URL]")
    return text


def send_check_in_assignment_slack(check_in: CheckInRecord) -> CheckInSlackLog | None:
    """
    Send Slack Incoming Webhook alert when a CheckInRecord is assigned to a rep/group.
    Never raises an exception that would block check-in saving.
    """
    if check_in.assigned_to is None:
        return None

    settings_obj = SlackCheckInSettings.get_solo()
    assignee_name = check_in.assigned_to.name
    message_text = format_check_in_slack_message(check_in)

    if not settings_obj.is_enabled:
        log = CheckInSlackLog.objects.create(
            check_in=check_in,
            assignee_name=assignee_name,
            status=CheckInSlackLog.Status.SKIPPED_DISABLED,
            payload_preview=message_text,
            error_message="Check-In Slack alerts are disabled in Admin Settings.",
        )
        check_in.last_slack_status = CheckInSlackLog.Status.SKIPPED_DISABLED
        check_in.save(update_fields=["last_slack_status"])
        return log

    if not settings_obj.has_webhook_url:
        log = CheckInSlackLog.objects.create(
            check_in=check_in,
            assignee_name=assignee_name,
            status=CheckInSlackLog.Status.FAILED,
            payload_preview=message_text,
            error_message="Slack Webhook URL not configured in Admin Settings.",
        )
        check_in.last_slack_status = CheckInSlackLog.Status.FAILED
        check_in.save(update_fields=["last_slack_status"])
        return log

    webhook_url = ""
    try:
        webhook_url = settings_obj.get_webhook_url()
        response = requests.post(
            webhook_url,
            json={"text": message_text},
            timeout=5,
        )
        if response.status_code == 200:
            log = CheckInSlackLog.objects.create(
                check_in=check_in,
                assignee_name=assignee_name,
                status=CheckInSlackLog.Status.SENT,
                payload_preview=message_text,
                error_message="",
            )
            check_in.last_slack_status = CheckInSlackLog.Status.SENT
            check_in.save(update_fields=["last_slack_status"])
            return log

        snippet = _redact_url((response.text or "").strip()[:200], webhook_url)
        err_msg = f"Slack webhook returned HTTP {response.status_code}"
        if snippet:
            err_msg = f"{err_msg}: {snippet}"
        log = CheckInSlackLog.objects.create(
            check_in=check_in,
            assignee_name=assignee_name,
            status=CheckInSlackLog.Status.FAILED,
            payload_preview=message_text,
            error_message=err_msg,
        )
        check_in.last_slack_status = CheckInSlackLog.Status.FAILED
        check_in.save(update_fields=["last_slack_status"])
        return log
    except Exception as exc:  # noqa: BLE001 — never block check-in workflow on Slack error
        safe_err = _redact_url(str(exc), webhook_url)[:300]
        log = CheckInSlackLog.objects.create(
            check_in=check_in,
            assignee_name=assignee_name,
            status=CheckInSlackLog.Status.FAILED,
            payload_preview=message_text,
            error_message=f"Slack delivery error: {safe_err}",
        )
        check_in.last_slack_status = CheckInSlackLog.Status.FAILED
        check_in.save(update_fields=["last_slack_status"])
        return log


def send_test_slack_message(actor) -> tuple[bool, str]:
    """Send a test ping to the configured Check-In Slack Incoming Webhook."""
    settings_obj = SlackCheckInSettings.get_solo()
    now_str = _format_ny_timestamp(timezone.now())
    actor_label = getattr(actor, "username", "admin")
    channel_hint = settings_obj.channel_label or "#check-in"
    preview_text = (
        f"[Fleet 2.0 Check-In] Test Slack message sent by {actor_label} "
        f"({channel_hint}) at {now_str}."
    )

    if not settings_obj.has_webhook_url:
        err_msg = "Slack Webhook URL is not configured in Admin Settings."
        CheckInSlackLog.objects.create(
            check_in=None,
            assignee_name="Test Ping",
            status=CheckInSlackLog.Status.TEST_FAILED,
            payload_preview=preview_text,
            error_message=err_msg,
        )
        return False, err_msg

    webhook_url = ""
    try:
        webhook_url = settings_obj.get_webhook_url()
        response = requests.post(
            webhook_url,
            json={"text": preview_text},
            timeout=5,
        )
        if response.status_code == 200:
            CheckInSlackLog.objects.create(
                check_in=None,
                assignee_name="Test Ping",
                status=CheckInSlackLog.Status.TEST_SENT,
                payload_preview=preview_text,
                error_message="",
            )
            return True, f"Test Slack message delivered to {channel_hint}."

        snippet = _redact_url((response.text or "").strip()[:200], webhook_url)
        err_msg = f"Slack webhook returned HTTP {response.status_code}"
        if snippet:
            err_msg = f"{err_msg}: {snippet}"
        CheckInSlackLog.objects.create(
            check_in=None,
            assignee_name="Test Ping",
            status=CheckInSlackLog.Status.TEST_FAILED,
            payload_preview=preview_text,
            error_message=err_msg,
        )
        return False, err_msg
    except Exception as exc:  # noqa: BLE001
        safe_err = _redact_url(str(exc), webhook_url)[:300]
        err_msg = f"Slack delivery error: {safe_err}"
        CheckInSlackLog.objects.create(
            check_in=None,
            assignee_name="Test Ping",
            status=CheckInSlackLog.Status.TEST_FAILED,
            payload_preview=preview_text,
            error_message=err_msg,
        )
        return False, err_msg


def get_live_queue_kpis(include_completed_today: bool = True) -> dict:
    """Compute live check-in queue KPIs for /ops/check-ins/ and /ops/ scorecard."""
    now = timezone.now()
    waiting_records = list(
        CheckInRecord.objects.filter(serviced=False).only(
            "id", "checked_in_at", "assigned_to_id"
        )
    )
    waiting_count = len(waiting_records)
    unassigned_count = sum(1 for r in waiting_records if r.assigned_to_id is None)

    max_wait_minutes = 0
    for rec in waiting_records:
        if rec.checked_in_at:
            mins = max(0, int((now - rec.checked_in_at).total_seconds()) // 60)
            if mins > max_wait_minutes:
                max_wait_minutes = mins

    completed_today_count = 0
    if include_completed_today:
        ny_now = to_eastern(now)
        start_of_today = ny_now.replace(hour=0, minute=0, second=0, microsecond=0)
        completed_today_count = CheckInRecord.objects.filter(
            serviced=True,
            serviced_at__gte=start_of_today,
        ).count()

    return {
        "waiting_count": waiting_count,
        "unassigned_count": unassigned_count,
        "max_wait_minutes": max_wait_minutes,
        "max_wait_display": format_wait_minutes(max_wait_minutes) if waiting_count else "0m",
        "completed_today_count": completed_today_count,
    }
