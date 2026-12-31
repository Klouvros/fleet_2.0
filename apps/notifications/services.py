import base64
import html
import logging
import time
from email.utils import formataddr

from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from apps.core.context_processors import SYNC_FRESHNESS_THRESHOLD_MINUTES
from apps.core.time_utils import format_est_datetime
from apps.notifications.models import (
    MedallionRosterSnapshot,
    NotificationDeliveryLog,
    NotificationRule,
    SmtpSettings,
)
from apps.pos_mirror.models import PosMedallion, PosOwner, PosSyncHeartbeat

logger = logging.getLogger(__name__)

def get_ops_dashboard_link() -> str:
    from apps.core.models import TenantConfig

    return f"{TenantConfig.get_cached_values()['public_base_url']}/ops/"


OPS_DASHBOARD_LINK = "https://ops.qmlfleet2.com/ops/"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503})
GMAIL_RETRY_BACKOFF_SECONDS = (1.5, 3.0)


def _format_vehicle_summary(medallion: PosMedallion) -> str:
    parts: list[str] = []
    if medallion.make_year and medallion.make_year.strip():
        parts.append(medallion.make_year.strip())
    if medallion.maker and medallion.maker.strip():
        parts.append(medallion.maker.strip().title())
    if medallion.model and medallion.model.strip():
        parts.append(medallion.model.strip().title())
    return " ".join(parts)


def _extract_google_api_error(resp) -> str:
    """Extract a concise, safe error message from a Google API HTTP error response."""
    detail = ""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("status") or "").strip()
            elif isinstance(err, str):
                desc = str(payload.get("error_description") or "").strip()
                detail = f"{err}: {desc}" if desc else err
    except Exception:  # noqa: BLE001
        detail = ""

    if not detail:
        raw_text = str(getattr(resp, "text", "") or "").strip()
        detail = raw_text[:200] if raw_text else f"HTTP {resp.status_code}"

    # Strip any accidental token/key material if present
    if "BEGIN PRIVATE KEY" in detail:
        detail = "Invalid Service Account private key."
    return detail[:400]


def create_gmail_api_session(
    service_account_info: dict | None,
    delegated_user: str,
) -> AuthorizedSession:
    """Create a reusable AuthorizedSession scoped to gmail.send for the delegated user."""
    sender = (delegated_user or "").strip()
    if not sender:
        raise ValueError("Delegated sender email (From Email) is not configured.")
    if not service_account_info or not isinstance(service_account_info, dict):
        raise ValueError("Google Service Account JSON is not configured.")
    if not service_account_info.get("client_email") or not service_account_info.get("private_key"):
        raise ValueError("Google Service Account JSON is missing required credentials.")

    creds = service_account.Credentials.from_service_account_info(
        service_account_info,
        scopes=[GMAIL_SEND_SCOPE],
        subject=sender,
    )
    return AuthorizedSession(creds)


def send_mime_message_via_gmail_api(
    message,
    *,
    service_account_info: dict | None = None,
    delegated_user: str = "",
    session: AuthorizedSession | None = None,
    timeout: int = 15,
    max_retries: int = 2,
    sleep_fn=None,
    return_message_id: bool = False,
) -> int | str:
    """
    Send a full Django EmailMessage / EmailMultiAlternatives (including multipart/related
    MIMEImage Content-ID inline attachments, From, To, Reply-To, Subject, and HTML) over
    HTTPS (port 443) via the Google Workspace Gmail REST API.
    """
    raw_mime = base64.urlsafe_b64encode(message.message().as_bytes()).decode("ascii")
    owns_session = session is None
    active_session = (
        session
        if session is not None
        else create_gmail_api_session(service_account_info, delegated_user)
    )
    sleep_impl = time.sleep if sleep_fn is None else sleep_fn
    retry_limit = max(0, min(int(max_retries), len(GMAIL_RETRY_BACKOFF_SECONDS)))
    last_exc: Exception | None = None

    try:
        for attempt in range(1 + retry_limit):
            resp = active_session.post(
                GMAIL_SEND_URL,
                json={"raw": raw_mime},
                timeout=timeout,
            )
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if 200 <= status_code < 300:
                if return_message_id:
                    try:
                        body = resp.json()
                        if isinstance(body, dict):
                            return str(body.get("id") or "").strip()
                    except Exception:  # noqa: BLE001
                        pass
                    return ""
                return 1

            detail = _extract_google_api_error(resp)
            last_exc = RuntimeError(f"Gmail API error (HTTP {status_code}): {detail}")
            if status_code in GMAIL_TRANSIENT_HTTP_STATUSES and attempt < retry_limit:
                logger.warning(
                    "Transient Gmail API HTTP %s on attempt %s/%s; retrying in %ss.",
                    status_code,
                    attempt + 1,
                    1 + retry_limit,
                    GMAIL_RETRY_BACKOFF_SECONDS[attempt],
                )
                sleep_impl(GMAIL_RETRY_BACKOFF_SECONDS[attempt])
                continue
            raise last_exc
        if last_exc is not None:
            raise last_exc
        return 0
    finally:
        if owns_session:
            close_fn = getattr(active_session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass


def send_via_gmail_api(
    subject: str,
    text_body: str,
    html_body: str,
    recipients: list[str],
    smtp_config: SmtpSettings | None = None,
    timeout: int = 15,
) -> int:
    """
    Send an email over HTTPS (port 443) via the Google Workspace Gmail REST API
    using Service Account JSON credentials with Domain-Wide Delegation.
    """
    cfg = smtp_config or SmtpSettings.get_solo()
    clean_recipients = [r.strip() for r in recipients if r and r.strip()]
    if not clean_recipients:
        raise ValueError("No valid recipient email addresses configured.")

    sender_email = (cfg.from_email or "").strip()
    if not sender_email:
        raise ValueError("Delegated sender email (From Email) is not configured.")

    info = cfg.get_service_account_info()
    if not info or not isinstance(info, dict):
        raise ValueError("Google Service Account JSON is not configured.")
    if not info.get("client_email") or not info.get("private_key"):
        raise ValueError("Google Service Account JSON is missing required credentials.")

    from_name = (cfg.from_name or "").strip()
    formatted_from = formataddr((from_name, sender_email)) if from_name else sender_email

    message = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=formatted_from,
        to=clean_recipients,
    )
    if html_body:
        message.attach_alternative(html_body, "text/html")

    return send_mime_message_via_gmail_api(
        message,
        service_account_info=info,
        delegated_user=sender_email,
        timeout=timeout,
        max_retries=0,
    )


def send_configured_email(
    subject: str,
    text_body: str,
    html_body: str,
    recipients: list[str],
    smtp_config: SmtpSettings | None = None,
    timeout: int = 15,
) -> int:
    """
    Send an outbound email exclusively via the Google Workspace Gmail REST API
    over HTTPS (port 443).
    """
    return send_via_gmail_api(
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        recipients=recipients,
        smtp_config=smtp_config,
        timeout=timeout,
    )


def _heartbeat_is_fresh(now) -> tuple[bool, str]:
    from apps.core.models import DashboardSettings

    heartbeat = PosSyncHeartbeat.get_primary()
    if not heartbeat or not heartbeat.last_success_at:
        return False, "Bekman's sync heartbeat is missing."
    if (heartbeat.status or "").strip().upper() != "OK":
        return False, f"Bekman's sync heartbeat status is '{heartbeat.status}'."
    threshold_minutes = int(
        DashboardSettings.get_cached_values().get(
            "bekmans_stale_minutes", SYNC_FRESHNESS_THRESHOLD_MINUTES
        )
        or SYNC_FRESHNESS_THRESHOLD_MINUTES
    )
    age_seconds = max(0, (now - heartbeat.last_success_at).total_seconds())
    if age_seconds > threshold_minutes * 60:
        age_minutes = int(age_seconds // 60)
        return (
            False,
            f"Bekman's sync heartbeat is stale ({age_minutes}m old; threshold {threshold_minutes}m).",
        )
    return True, ""


def _build_roster_change_email(
    *,
    added_items: list[dict],
    removed_items: list[dict],
) -> tuple[str, str, str]:
    subject_parts: list[str] = []
    if added_items:
        subject_parts.append(f"+{len(added_items)} Added")
    if removed_items:
        subject_parts.append(f"-{len(removed_items)} Removed")
    subject = f"[Fleet 2.0] Medallion Roster Update: {', '.join(subject_parts)}"

    detected_at_est = format_est_datetime(timezone.now())
    text_lines = [
        f"Fleet 2.0 detected changes to Bekman's active medallion roster ({detected_at_est}):",
        "",
    ]
    if added_items:
        text_lines.append(f"ADDED TO ACTIVE ROSTER ({len(added_items)}):")
        for item in added_items:
            vehicle_part = f"{item['plate']} {item['vehicle_summary']}".strip()
            text_lines.append(
                f"  + {item['medallion_no']} | Owner: {item['owner_name'] or '-'}"
                f"{' | ' + vehicle_part if vehicle_part else ''}"
            )
        text_lines.append("")

    if removed_items:
        text_lines.append(f"REMOVED FROM ACTIVE ROSTER ({len(removed_items)}):")
        for item in removed_items:
            vehicle_part = f"{item['plate']} {item['vehicle_summary']}".strip()
            text_lines.append(
                f"  - {item['medallion_no']} | Owner: {item['owner_name'] or '-'}"
                f"{' | ' + vehicle_part if vehicle_part else ''}"
                f" | Bekman's Status: {item['current_bekmans_status']}"
            )
        text_lines.append("")

    dashboard_link = get_ops_dashboard_link()
    text_lines.append(f"Open Fleet 2.0 Operations: {dashboard_link}")
    text_body = "\n".join(text_lines)

    html_sections: list[str] = []
    if added_items:
        added_rows = "".join(
            "<tr>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-family:monospace;font-weight:700;color:#065f46;'>{html.escape(item['medallion_no'])}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;'>{html.escape(item['owner_name'] or '-')}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;color:#475569;'>{html.escape((item['plate'] + ' ' + item['vehicle_summary']).strip() or '-')}</td>"
            "</tr>"
            for item in added_items
        )
        html_sections.append(
            f"<h3 style='margin:18px 0 8px;font-size:15px;color:#065f46;'>Added to Active Roster ({len(added_items)})</h3>"
            "<table style='width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e2e8f0;'>"
            "<thead><tr style='background:#f8fafc;text-align:left;color:#475569;'>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Medallion #</th>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Owner Name</th>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Plate / Vehicle</th>"
            "</tr></thead>"
            f"<tbody>{added_rows}</tbody></table>"
        )

    if removed_items:
        removed_rows = "".join(
            "<tr>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-family:monospace;font-weight:700;color:#991b1b;'>{html.escape(item['medallion_no'])}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;'>{html.escape(item['owner_name'] or '-')}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;color:#475569;'>{html.escape((item['plate'] + ' ' + item['vehicle_summary']).strip() or '-')}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #e2e8f0;font-weight:600;color:#991b1b;'>{html.escape(item['current_bekmans_status'])}</td>"
            "</tr>"
            for item in removed_items
        )
        html_sections.append(
            f"<h3 style='margin:18px 0 8px;font-size:15px;color:#991b1b;'>Removed from Active Roster ({len(removed_items)})</h3>"
            "<table style='width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e2e8f0;'>"
            "<thead><tr style='background:#f8fafc;text-align:left;color:#475569;'>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Medallion #</th>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Owner Name</th>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Plate / Vehicle</th>"
            "<th style='padding:8px 10px;border-bottom:1px solid #e2e8f0;'>Current Bekman's Status</th>"
            "</tr></thead>"
            f"<tbody>{removed_rows}</tbody></table>"
        )

    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;max-width:680px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 6px;font-size:18px;color:#0f172a;'>Fleet 2.0 &middot; Medallion Roster Update</h2>"
        f"<p style='margin:0 0 12px;font-size:13px;color:#475569;'>Changes were detected in Bekman's active medallion roster ({html.escape(detected_at_est)}).</p>"
        + "".join(html_sections)
        + f"<p style='margin:20px 0 0;font-size:13px;'><a href='{dashboard_link}' style='display:inline-block;padding:8px 14px;background:#0f172a;color:#ffffff;text-decoration:none;border-radius:6px;font-weight:600;'>Open Fleet 2.0 Operations &rarr;</a></p>"
        "</body></html>"
    )

    return subject, text_body, html_body


def _build_change_summary(added_nos: list[str], removed_nos: list[str]) -> str:
    parts: list[str] = []
    if added_nos:
        parts.append(f"Added ({len(added_nos)}): {', '.join(added_nos)}")
    if removed_nos:
        parts.append(f"Removed ({len(removed_nos)}): {', '.join(removed_nos)}")
    return " | ".join(parts)


def _apply_snapshot_updates(
    *,
    current_active: dict[str, dict],
    existing_snapshots: dict[str, MedallionRosterSnapshot],
    added_nos: list[str],
    removed_nos: list[str],
    now,
) -> None:
    if removed_nos:
        MedallionRosterSnapshot.objects.filter(medallion_no__in=removed_nos).delete()

    if added_nos:
        MedallionRosterSnapshot.objects.bulk_create(
            [
                MedallionRosterSnapshot(
                    medallion_no=med_no,
                    owner_name=current_active[med_no]["owner_name"],
                    plate=current_active[med_no]["plate"],
                    vehicle_summary=current_active[med_no]["vehicle_summary"],
                    status=current_active[med_no]["status"],
                )
                for med_no in added_nos
            ]
        )

    to_update: list[MedallionRosterSnapshot] = []
    for med_no, snap in existing_snapshots.items():
        if med_no not in current_active:
            continue
        cur = current_active[med_no]
        if (
            snap.owner_name != cur["owner_name"]
            or snap.plate != cur["plate"]
            or snap.vehicle_summary != cur["vehicle_summary"]
            or snap.status != cur["status"]
        ):
            snap.owner_name = cur["owner_name"]
            snap.plate = cur["plate"]
            snap.vehicle_summary = cur["vehicle_summary"]
            snap.status = cur["status"]
            snap.last_seen_at = now
            to_update.append(snap)

    if to_update:
        MedallionRosterSnapshot.objects.bulk_update(
            to_update,
            ["owner_name", "plate", "vehicle_summary", "status", "last_seen_at"],
        )


def run_medallion_roster_check(*, dry_run: bool = False) -> dict:
    """
    Compare current active Bekman's medallions against MedallionRosterSnapshot
    and send a consolidated email alert on additions/removals.
    """
    now = timezone.now()
    smtp_config = SmtpSettings.get_solo()
    rule, _ = NotificationRule.objects.get_or_create(
        rule_key=NotificationRule.RULE_MEDALLION_ROSTER_CHANGE,
        defaults={
            "name": "Medallion Added or Removed",
            "description": (
                "Sends an email whenever an active medallion is added to or "
                "removed from Bekman's active roster."
            ),
            "is_enabled": True,
            "recipients": "kosta@qmltaxi.com",
        },
    )

    # Guard 0: Verify Bekman's sync heartbeat is fresh and healthy
    is_fresh, stale_reason = _heartbeat_is_fresh(now)
    if not is_fresh:
        logger.warning("Skipping medallion roster check: %s", stale_reason)
        return {
            "status": "SKIPPED_STALE_SYNC",
            "message": f"Skipped: {stale_reason}",
            "added": [],
            "removed": [],
        }

    # Fetch current active medallions keyed by normalized medallion_no
    owner_names_by_id = dict(
        PosOwner.objects.values_list("owner_id", "owner_name")
    )
    current_active: dict[str, dict] = {}
    for med in PosMedallion.objects.active().order_by("medallion_no", "-taxi_id"):
        med_no = (med.medallion_no or "").strip().upper()
        if not med_no or med_no in current_active:
            continue
        owner_name = (
            (owner_names_by_id.get(med.owner_id) or "").strip()
            or (med.company_name or "").strip()
            or (med.owner_name or "").strip()
        )
        current_active[med_no] = {
            "medallion_no": med_no,
            "owner_name": owner_name,
            "plate": (med.plate or "").strip(),
            "vehicle_summary": _format_vehicle_summary(med),
            "status": (med.status or "").strip() or f"Status {med.status_id}",
        }

    existing_snapshots: dict[str, MedallionRosterSnapshot] = {
        snap.medallion_no: snap for snap in MedallionRosterSnapshot.objects.all()
    }

    # Safety Guard 1: Never treat an empty mirror as mass removals when baseline exists
    if len(current_active) == 0 and len(existing_snapshots) > 0:
        msg = (
            "Aborted: Bekman's active medallion mirror returned 0 rows while "
            f"{len(existing_snapshots)} baseline rows exist. Snapshot preserved."
        )
        logger.warning(msg)
        return {
            "status": "ABORTED_EMPTY_MIRROR",
            "message": msg,
            "added": [],
            "removed": [],
        }

    # Safety Guard 2: Cold-start baseline seed (silent, no email)
    if len(existing_snapshots) == 0 and len(current_active) > 0:
        summary = (
            f"Seeded baseline with {len(current_active)} active medallions. No email sent."
        )
        if dry_run:
            return {
                "status": "DRY_RUN",
                "message": f"[DRY-RUN] Would seed baseline with {len(current_active)} active medallions.",
                "added": [],
                "removed": [],
            }

        with transaction.atomic():
            MedallionRosterSnapshot.objects.bulk_create(
                [
                    MedallionRosterSnapshot(
                        medallion_no=item["medallion_no"],
                        owner_name=item["owner_name"],
                        plate=item["plate"],
                        vehicle_summary=item["vehicle_summary"],
                        status=item["status"],
                    )
                    for item in current_active.values()
                ]
            )
            rule.last_checked_at = now
            rule.save(update_fields=["last_checked_at", "updated_at"])
            NotificationDeliveryLog.objects.create(
                rule=rule,
                rule_key=rule.rule_key,
                status=NotificationDeliveryLog.Status.BASELINE_SEEDED,
                summary=summary,
            )
        return {
            "status": NotificationDeliveryLog.Status.BASELINE_SEEDED,
            "message": summary,
            "added": [],
            "removed": [],
        }

    added_nos = sorted(set(current_active.keys()) - set(existing_snapshots.keys()))
    removed_nos = sorted(set(existing_snapshots.keys()) - set(current_active.keys()))

    # No roster changes -> silently refresh metadata & last_checked_at
    if not added_nos and not removed_nos:
        if not dry_run:
            with transaction.atomic():
                _apply_snapshot_updates(
                    current_active=current_active,
                    existing_snapshots=existing_snapshots,
                    added_nos=[],
                    removed_nos=[],
                    now=now,
                )
                rule.last_checked_at = now
                rule.save(update_fields=["last_checked_at", "updated_at"])
        return {
            "status": "NO_CHANGES",
            "message": f"No roster changes ({len(current_active)} active medallions tracked).",
            "added": [],
            "removed": [],
        }

    # Enrich removed medallions with their latest non-active status in pos_medallions,
    # preferring the row matching the previously active car's plate when duplicate TAXIIDs exist.
    latest_removed_status: dict[str, str] = {}
    if removed_nos:
        removed_by_med: dict[str, list[PosMedallion]] = {}
        for med in PosMedallion.objects.filter(medallion_no__in=removed_nos).order_by(
            "medallion_no", "-taxi_id"
        ):
            med_key = (med.medallion_no or "").strip().upper()
            removed_by_med.setdefault(med_key, []).append(med)

        for med_no in removed_nos:
            candidates = removed_by_med.get(med_no, [])
            if not candidates:
                continue
            snap_plate = (existing_snapshots[med_no].plate or "").strip().upper()
            chosen = next(
                (m for m in candidates if snap_plate and (m.plate or "").strip().upper() == snap_plate),
                candidates[0],
            )
            latest_removed_status[med_no] = (
                (chosen.status or "").strip() or f"Status {chosen.status_id}"
            )

    added_items = [current_active[med_no] for med_no in added_nos]
    removed_items = []
    for med_no in removed_nos:
        snap = existing_snapshots[med_no]
        removed_items.append(
            {
                "medallion_no": med_no,
                "owner_name": snap.owner_name,
                "plate": snap.plate,
                "vehicle_summary": snap.vehicle_summary,
                "current_bekmans_status": latest_removed_status.get(
                    med_no, "Removed from Bekman's"
                ),
            }
        )

    subject, text_body, html_body = _build_roster_change_email(
        added_items=added_items,
        removed_items=removed_items,
    )
    summary = _build_change_summary(added_nos, removed_nos)
    recipients = rule.get_recipient_list()
    recipients_csv = ", ".join(recipients)

    if dry_run:
        NotificationDeliveryLog.objects.create(
            rule=rule,
            rule_key=rule.rule_key,
            status=NotificationDeliveryLog.Status.DRY_RUN,
            recipients=recipients_csv,
            subject=subject,
            summary=summary,
        )
        return {
            "status": NotificationDeliveryLog.Status.DRY_RUN,
            "message": f"[DRY-RUN] {summary}",
            "added": added_nos,
            "removed": removed_nos,
        }

    if not smtp_config.master_enabled or not rule.is_enabled:
        disabled_reason = (
            "Master email notifications switch is OFF."
            if not smtp_config.master_enabled
            else "Rule is turned OFF."
        )
        with transaction.atomic():
            _apply_snapshot_updates(
                current_active=current_active,
                existing_snapshots=existing_snapshots,
                added_nos=added_nos,
                removed_nos=removed_nos,
                now=now,
            )
            rule.last_checked_at = now
            rule.save(update_fields=["last_checked_at", "updated_at"])
            NotificationDeliveryLog.objects.create(
                rule=rule,
                rule_key=rule.rule_key,
                status=NotificationDeliveryLog.Status.SKIPPED_DISABLED,
                recipients=recipients_csv,
                subject=subject,
                summary=f"{summary} ({disabled_reason})",
            )
        return {
            "status": NotificationDeliveryLog.Status.SKIPPED_DISABLED,
            "message": f"Skipped (disabled): {summary}",
            "added": added_nos,
            "removed": removed_nos,
        }

    if not recipients or not smtp_config.is_configured:
        if not recipients:
            err_msg = "No valid recipient email addresses configured for this rule."
        elif not (smtp_config.from_email or "").strip():
            err_msg = (
                "Delegated sender email (From Email) is not configured in "
                "Settings -> Email Settings."
            )
        else:
            err_msg = (
                "Google Service Account JSON is not configured in "
                "Settings -> Email Settings."
            )
        rule.last_checked_at = now
        rule.save(update_fields=["last_checked_at", "updated_at"])
        NotificationDeliveryLog.objects.create(
            rule=rule,
            rule_key=rule.rule_key,
            status=NotificationDeliveryLog.Status.FAILED,
            recipients=recipients_csv,
            subject=subject,
            summary=summary,
            error_message=err_msg,
        )
        return {
            "status": NotificationDeliveryLog.Status.FAILED,
            "message": f"Failed: {err_msg}",
            "added": added_nos,
            "removed": removed_nos,
        }

    try:
        send_configured_email(
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            recipients=recipients,
            smtp_config=smtp_config,
        )
    except Exception as exc:  # noqa: BLE001
        err_text = str(exc)[:1000]
        logger.exception("Failed sending medallion roster alert email")
        rule.last_checked_at = now
        rule.save(update_fields=["last_checked_at", "updated_at"])
        NotificationDeliveryLog.objects.create(
            rule=rule,
            rule_key=rule.rule_key,
            status=NotificationDeliveryLog.Status.FAILED,
            recipients=recipients_csv,
            subject=subject,
            summary=summary,
            error_message=err_text,
        )
        return {
            "status": NotificationDeliveryLog.Status.FAILED,
            "message": f"Email send failed: {err_text}",
            "added": added_nos,
            "removed": removed_nos,
        }

    with transaction.atomic():
        _apply_snapshot_updates(
            current_active=current_active,
            existing_snapshots=existing_snapshots,
            added_nos=added_nos,
            removed_nos=removed_nos,
            now=now,
        )
        rule.last_checked_at = now
        rule.last_sent_at = now
        rule.save(update_fields=["last_checked_at", "last_sent_at", "updated_at"])
        NotificationDeliveryLog.objects.create(
            rule=rule,
            rule_key=rule.rule_key,
            status=NotificationDeliveryLog.Status.SENT,
            recipients=recipients_csv,
            subject=subject,
            summary=summary,
        )

    return {
        "status": NotificationDeliveryLog.Status.SENT,
        "message": f"Sent alert to {recipients_csv}: {summary}",
        "added": added_nos,
        "removed": removed_nos,
    }
