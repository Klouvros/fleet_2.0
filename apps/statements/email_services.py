"""Driver Statement Gmail REST API (drive@qmltaxi.com) delivery & 3:00 PM ET batch dispatcher."""

from __future__ import annotations

import contextlib
import logging
import os
from datetime import datetime, timedelta
from typing import Any

from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.core.cache_utils import invalidate_statements_cache
from apps.core.models import AuditLog
from apps.core.time_utils import to_eastern
from apps.notifications.services import (
    create_gmail_api_session,
    send_mime_message_via_gmail_api,
)
from apps.sms.email_services import resolve_driver_email_gmail_credentials
from apps.sms.models import DriverEmailSettings
from apps.statements.models import StatementDelivery, StatementRecord, StatementSettings
from apps.statements.pdf_builder import render_statement_pdf, statement_pdf_filename
from apps.statements.services import (
    _clean_valid_email,
    build_statement_payload,
    detect_statement_anomalies,
    list_statement_participants,
)

logger = logging.getLogger(__name__)

DISPATCH_LOCK_PATH = "/tmp/fleet2_statement_dispatch.lock"
STALE_SENDING_MINUTES = 15


@contextlib.contextmanager
def _nonblocking_process_lock(lock_path: str = DISPATCH_LOCK_PATH):
    """
    Acquire a non-blocking POSIX flock around scheduled statement dispatch so
    overlapping timer ticks exit cleanly. Falls back to no-op on Windows dev.
    """
    try:
        import fcntl
    except ImportError:
        yield True
        return

    fd = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            try:
                os.close(fd)
            except Exception:  # noqa: BLE001
                pass


def build_statement_email_message(
    *,
    payload: dict[str, Any],
    role: str,
    to_email: str,
    pdf_bytes: bytes,
    driver_email_cfg: DriverEmailSettings,
    subject_prefix: str = "",
) -> EmailMultiAlternatives:
    """Build mobile-readable HTML summary + plain text + PDF attachment EmailMultiAlternatives."""
    norm_role = (role or payload.get("role") or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    med_no = payload.get("medallion_no") or ""
    stmt_num = payload.get("statement_number") or ""
    date_disp = payload.get("receipt_date_display") or ""
    driver_name = payload.get("driver", {}).get("name") or "Driver"

    from apps.core.models import TenantConfig

    tenant_vals = TenantConfig.get_cached_values()
    company_name = payload.get("company_name") or tenant_vals["company_name"]
    support_line = payload.get("support_contact") or tenant_vals["support_contact"]

    if norm_role == StatementDelivery.RecipientRole.SECONDARY:
        base_subject = f"Weekly Driver Earnings Statement #{stmt_num} ({med_no} · {date_disp})"
        template_name = "statements/emails/secondary_statement_email.html"
        plain_body = (
            f"Hello {driver_name},\n\n"
            f"Your weekly driver credit card earnings statement (#{stmt_num}) for Medallion {med_no} "
            f"({payload.get('period_label', date_disp)}) is attached as a PDF.\n\n"
            f"Your CC Earnings: {payload['summary']['cc_earnings_total_display']}\n"
            f"Taxes & Surcharges: {payload['summary']['taxes_bridge_display']}\n"
            f"Net Driver CC Earnings: {payload['summary']['net_driver_cc_earnings_display']}\n"
            f"Informational Cash: {payload['summary']['cash_total_display']} ({payload['summary']['cash_note']})\n\n"
            f"Questions? {support_line}\n"
            f"{company_name}\n"
        )
    else:
        base_subject = f"Weekly Medallion Statement #{stmt_num} — {med_no} ({date_disp})"
        template_name = "statements/emails/primary_statement_email.html"
        savings_line = ""
        sav = payload.get("savings_summary")
        if sav:
            savings_line = f"Savings Balance (as of {sav['as_of_date_display']}): {sav['as_of_balance_display']}\n"
        plain_body = (
            f"Hello {driver_name},\n\n"
            f"Your weekly medallion settlement statement (#{stmt_num}) for Medallion {med_no} "
            f"({payload.get('period_label', date_disp)}) is attached as a PDF.\n\n"
            f"{payload['hero']['label']}: {payload['hero']['amount_display']}\n"
            f"Total CC Earnings: {payload['bridge']['cc_earnings_total_display']}\n"
            f"{payload['bridge']['total_charges_label']}: {payload['bridge']['total_charges_display']}\n"
            f"Ending Balance: {payload['bridge']['ending_balance_display']}\n"
            f"{savings_line}\n"
            f"Questions? {support_line}\n"
            f"{company_name}\n"
        )

    subject = f"{subject_prefix}{base_subject}"[:255]
    html_body = render_to_string(
        template_name,
        {
            "payload": payload,
            "is_shadow": "[SHADOW]" in subject_prefix,
            "subject": subject,
        },
    )

    msg = EmailMultiAlternatives(
        subject=subject,
        body=plain_body,
        from_email=driver_email_cfg.from_header,
        to=[to_email],
        reply_to=[driver_email_cfg.reply_to] if driver_email_cfg.reply_to else None,
    )
    msg.attach_alternative(html_body, "text/html")
    filename = statement_pdf_filename(payload, norm_role)
    msg.attach(filename, pdf_bytes, "application/pdf")
    return msg


def _send_built_message(
    msg: EmailMultiAlternatives,
    *,
    driver_email_cfg: DriverEmailSettings,
    gmail_session=None,
) -> str:
    """Send MIME email via DriverEmailSettings (drive@qmltaxi.com) Gmail REST API and return message ID."""
    if gmail_session is not None:
        result = send_mime_message_via_gmail_api(
            msg,
            session=gmail_session,
            timeout=20,
            return_message_id=True,
        )
        return str(result or "")
    sa_info, sender_email, _src = resolve_driver_email_gmail_credentials(driver_email_cfg)
    result = send_mime_message_via_gmail_api(
        msg,
        service_account_info=sa_info,
        delegated_user=sender_email,
        timeout=20,
        return_message_id=True,
    )
    return str(result or "")


def send_test_statement_email(
    *,
    receipt_id: int,
    driver_id: int,
    role: str,
    to_email: str,
    actor=None,
) -> dict[str, Any]:
    """Compile PDF and send a `[TEST]` statement email to `to_email` via drive@qmltaxi.com."""
    cleaned = _clean_valid_email(to_email)
    if not cleaned:
        return {"success": False, "error": "Invalid destination email address."}

    payload = build_statement_payload(receipt_id, driver_id=driver_id, role=role)
    if payload is None:
        return {"success": False, "error": f"Receipt #{receipt_id} not found in mirror."}

    pdf_bytes = render_statement_pdf(payload, role=role)
    driver_email_cfg = DriverEmailSettings.get_solo()
    msg = build_statement_email_message(
        payload=payload,
        role=role,
        to_email=cleaned,
        pdf_bytes=pdf_bytes,
        driver_email_cfg=driver_email_cfg,
        subject_prefix="[TEST] ",
    )
    try:
        gmail_id = _send_built_message(msg, driver_email_cfg=driver_email_cfg)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"{exc.__class__.__name__}: {str(exc)[:300]}"}

    if actor is not None:
        AuditLog.objects.create(
            actor=actor,
            module="statements",
            record_id=str(receipt_id),
            action="STATEMENT_TEST_EMAIL_SENT",
            diff_json={
                "receipt_id": receipt_id,
                "driver_id": driver_id,
                "role": role,
                "to_email": cleaned,
                "gmail_message_id": gmail_id,
            },
        )
    return {"success": True, "gmail_message_id": gmail_id, "error": ""}


def send_or_resend_statement_delivery(
    *,
    statement: StatementRecord,
    driver_id: int,
    role: str,
    actor=None,
) -> dict[str, Any]:
    """
    Manually send or resend a Primary/Secondary statement delivery via drive@qmltaxi.com.
    Honors StatementSettings.shadow_mode_enabled and records AuditLog + StatementDelivery.
    """
    norm_role = (role or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    cfg = StatementSettings.get_solo()
    driver_email_cfg = DriverEmailSettings.get_solo()

    participants = list_statement_participants(statement.receipt_id)
    participant = next(
        (
            p
            for p in participants
            if int(p["driver_id"]) == int(driver_id) and p["recipient_role"] == norm_role
        ),
        None,
    )
    driver_name = participant["driver_name"] if participant else statement.primary_driver_name
    driver_hack = participant["driver_hack"] if participant else statement.primary_driver_hack
    real_email = participant["email"] if participant else ""

    is_shadow = bool(cfg.shadow_mode_enabled)
    if is_shadow:
        target_email = _clean_valid_email(cfg.shadow_recipient_email)
        subject_prefix = "[SHADOW][NO-EMAIL] " if not real_email else "[SHADOW] "
    else:
        target_email = real_email
        subject_prefix = ""

    delivery, _ = StatementDelivery.objects.get_or_create(
        statement=statement,
        driver_id=int(driver_id),
        recipient_role=norm_role,
        defaults={
            "driver_name": driver_name,
            "driver_hack": driver_hack,
            "recipient_email": target_email,
            "status": StatementDelivery.Status.QUEUED,
            "is_shadow": is_shadow,
        },
    )

    if not target_email:
        delivery.status = StatementDelivery.Status.SKIPPED_NO_EMAIL
        delivery.recipient_email = ""
        delivery.last_error = "Driver has no valid email address on file in Bekman's."
        delivery.save(update_fields=["status", "recipient_email", "last_error", "updated_at"])
        invalidate_statements_cache()
        return {"success": False, "error": delivery.last_error, "delivery": delivery}

    was_previously_sent = delivery.status == StatementDelivery.Status.SENT
    payload = build_statement_payload(statement.receipt_id, driver_id=int(driver_id), role=norm_role)
    if payload is None:
        return {"success": False, "error": "Receipt data unavailable in mirror.", "delivery": delivery}

    try:
        pdf_bytes = render_statement_pdf(payload, role=norm_role)
        msg = build_statement_email_message(
            payload=payload,
            role=norm_role,
            to_email=target_email,
            pdf_bytes=pdf_bytes,
            driver_email_cfg=driver_email_cfg,
            subject_prefix=subject_prefix,
        )
        gmail_id = _send_built_message(msg, driver_email_cfg=driver_email_cfg)
    except Exception as exc:  # noqa: BLE001
        err_msg = f"{exc.__class__.__name__}: {str(exc)[:400]}"
        delivery.status = StatementDelivery.Status.FAILED
        delivery.attempt_count = int(delivery.attempt_count or 0) + 1
        delivery.last_error = err_msg
        delivery.recipient_email = target_email
        delivery.is_shadow = is_shadow
        delivery.save(
            update_fields=[
                "status",
                "attempt_count",
                "last_error",
                "recipient_email",
                "is_shadow",
                "updated_at",
            ]
        )
        invalidate_statements_cache()
        return {"success": False, "error": err_msg, "delivery": delivery}

    now = timezone.now()
    delivery.driver_name = driver_name
    delivery.driver_hack = driver_hack
    delivery.recipient_email = target_email
    delivery.status = StatementDelivery.Status.SENT
    delivery.is_shadow = is_shadow
    delivery.gmail_message_id = gmail_id[:128]
    delivery.sent_at = now
    delivery.sent_by = actor
    delivery.attempt_count = int(delivery.attempt_count or 0) + 1
    if was_previously_sent:
        delivery.resend_count = int(delivery.resend_count or 0) + 1
    delivery.last_error = ""
    delivery.save()

    anomalies = detect_statement_anomalies([statement])
    anomaly = anomalies.get(statement.receipt_id, {})

    AuditLog.objects.create(
        actor=actor,
        module="statements",
        record_id=str(statement.receipt_id),
        action="STATEMENT_RESENT" if was_previously_sent else "STATEMENT_SENT_MANUAL",
        diff_json={
            "receipt_id": statement.receipt_id,
            "driver_id": int(driver_id),
            "role": norm_role,
            "recipient_email": target_email,
            "is_shadow": is_shadow,
            "gmail_message_id": gmail_id,
            "resend_count": delivery.resend_count,
            "safety_warnings": anomaly.get("reasons", []),
        },
    )
    invalidate_statements_cache()
    return {"success": True, "error": "", "delivery": delivery, "gmail_message_id": gmail_id}


def _recover_stale_sending_deliveries(now: datetime) -> int:
    """
    Mark stale SENDING rows (> 15 min old) as FAILED rather than auto-retrying,
    guaranteeing zero duplicate emails after a worker crash.
    """
    cutoff = now - timedelta(minutes=STALE_SENDING_MINUTES)
    return StatementDelivery.objects.filter(
        status=StatementDelivery.Status.SENDING,
        updated_at__lt=cutoff,
    ).update(
        status=StatementDelivery.Status.FAILED,
        last_error="Worker interrupted mid-send (>15m stale); verify in Gmail Sent before manual resend.",
        updated_at=now,
    )


def _enqueue_eligible_statement_deliveries(cfg: StatementSettings) -> dict[str, Any]:
    """
    Queue StatementDelivery rows for all MATCHED statements on or after
    `cfg.auto_send_cutoff_date` that do not yet have a delivery record.
    Excludes BOTH Primary and Secondary deliveries for any receipt flagged with
    `Future Meter Clock` or `No Medallion`. Never blocks on `email_date is None`.
    UniqueConstraint(statement, driver_id, recipient_role) guarantees zero duplicates.
    """
    if cfg.auto_send_cutoff_date is None:
        return {"queued": 0, "skipped_no_email": 0, "held_safety": 0, "held_safety_details": []}

    eligible_statements = list(
        StatementRecord.objects.filter(
            reconciliation_status=StatementRecord.ReconciliationStatus.MATCHED,
            receipt_date__gte=cfg.auto_send_cutoff_date,
        )
        .prefetch_related("deliveries")
        .order_by("receipt_date", "receipt_id")
    )
    if not eligible_statements:
        return {"queued": 0, "skipped_no_email": 0, "held_safety": 0, "held_safety_details": []}

    anomalies_by_rid = detect_statement_anomalies(eligible_statements)
    shadow_email = _clean_valid_email(cfg.shadow_recipient_email)
    queued_count = 0
    skipped_no_email_count = 0
    held_safety_count = 0
    held_safety_details: list[dict[str, Any]] = []
    to_create: list[StatementDelivery] = []

    for stmt in eligible_statements:
        anomaly = anomalies_by_rid.get(stmt.receipt_id) or {}
        if anomaly.get("has_anomaly"):
            held_safety_count += 1
            held_safety_details.append(
                {
                    "receipt_id": stmt.receipt_id,
                    "reasons": anomaly.get("reasons", []),
                }
            )
            logger.warning(
                "Statement auto-dispatch safety hold (Primary & Secondary skipped) for receipt #%s (%s): %s",
                stmt.receipt_id,
                stmt.medallion_no or "NO_MEDALLION",
                anomaly.get("summary", ""),
            )
            continue

        existing_keys = {
            (int(d.driver_id), d.recipient_role)
            for d in stmt.deliveries.all()
        }
        participants = list_statement_participants(stmt.receipt_id)
        for p in participants:
            role = p["recipient_role"]
            if role == StatementDelivery.RecipientRole.SECONDARY and not cfg.send_secondary_statements:
                continue
            key = (int(p["driver_id"]), role)
            if key in existing_keys:
                continue

            real_email = p["email"]
            if cfg.shadow_mode_enabled:
                if not shadow_email:
                    continue
                status = StatementDelivery.Status.QUEUED
                target_email = shadow_email
                is_shadow = True
                note = "MISSING_DRIVER_EMAIL" if not real_email else ""
                queued_count += 1
            else:
                is_shadow = False
                if real_email:
                    status = StatementDelivery.Status.QUEUED
                    target_email = real_email
                    note = ""
                    queued_count += 1
                else:
                    status = StatementDelivery.Status.SKIPPED_NO_EMAIL
                    target_email = ""
                    note = "Missing or invalid driver email in Bekman's."
                    skipped_no_email_count += 1

            to_create.append(
                StatementDelivery(
                    statement=stmt,
                    driver_id=int(p["driver_id"]),
                    driver_name=p["driver_name"][:150],
                    driver_hack=p["driver_hack"][:40],
                    recipient_role=role,
                    recipient_email=target_email,
                    status=status,
                    is_shadow=is_shadow,
                    last_error=note,
                )
            )
            existing_keys.add(key)

    if to_create:
        StatementDelivery.objects.bulk_create(to_create, ignore_conflicts=True)

    return {
        "queued": queued_count,
        "skipped_no_email": skipped_no_email_count,
        "held_safety": held_safety_count,
        "held_safety_details": held_safety_details,
    }


def run_scheduled_statement_dispatch(
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    actor=None,
) -> dict[str, Any]:
    """
    Daily 3:00 PM ET statement auto-dispatcher hooked into `check_notifications`
    (5-minute `fleet2-notifications.timer`).
    - Protected by POSIX `flock` + `select_for_update(skip_locked=True)`.
    - Hard-gated on `auto_send_enabled=True`, `auto_send_cutoff_date` not null,
      and Eastern Time hour >= `auto_send_hour_et` (default 15).
    - NEVER sends `MISMATCH_HELD` statements or receipts `< auto_send_cutoff_date`.
    """
    now_dt = now or timezone.now()
    now_et = to_eastern(now_dt)

    with _nonblocking_process_lock() as acquired:
        if not acquired:
            return {"status": "SKIPPED", "message": "Another dispatch worker holds flock."}

        cfg = StatementSettings.get_solo()
        if not cfg.auto_send_enabled:
            return {"status": "SKIPPED", "message": "Auto-send is disabled in Statement Settings."}
        if cfg.auto_send_cutoff_date is None:
            return {
                "status": "SKIPPED",
                "message": "Auto-send cutoff date is not set (hard historical guard).",
            }
        if now_et.hour < int(cfg.auto_send_hour_et):
            return {
                "status": "SKIPPED",
                "message": f"Before {cfg.auto_send_hour_et}:00 ET (currently {now_et.strftime('%H:%M')} ET).",
            }

        driver_email_cfg = DriverEmailSettings.get_solo()
        if not driver_email_cfg.is_enabled:
            return {"status": "SKIPPED", "message": "Driver Email Settings is disabled."}

        stale_recovered = 0 if dry_run else _recover_stale_sending_deliveries(now_dt)

        if dry_run:
            eligible_stmts = list(
                StatementRecord.objects.filter(
                    reconciliation_status=StatementRecord.ReconciliationStatus.MATCHED,
                    receipt_date__gte=cfg.auto_send_cutoff_date,
                )
            )
            dry_anomalies = detect_statement_anomalies(eligible_stmts)
            held_safety_cnt = sum(1 for a in dry_anomalies.values() if a.get("has_anomaly"))
            queued_cnt = StatementDelivery.objects.filter(
                status=StatementDelivery.Status.QUEUED,
                statement__reconciliation_status=StatementRecord.ReconciliationStatus.MATCHED,
                statement__receipt_date__gte=cfg.auto_send_cutoff_date,
            ).count()
            return {
                "status": "DRY_RUN",
                "message": (
                    f"[DRY-RUN] Cutoff {cfg.auto_send_cutoff_date}, eligible matched={len(eligible_stmts)}, "
                    f"safety_held={held_safety_cnt}, already queued={queued_cnt}, shadow={cfg.shadow_mode_enabled}."
                ),
                "held_safety": held_safety_cnt,
            }

        enq_stats = _enqueue_eligible_statement_deliveries(cfg)
        batch_limit = max(1, min(int(cfg.batch_size_per_tick or 40), 200))

        # Atomically claim up to `batch_size_per_tick` QUEUED rows using skip_locked
        claimed_ids: list[int] = []
        with transaction.atomic():
            claimed_rows = list(
                StatementDelivery.objects.select_for_update(skip_locked=True)
                .select_related("statement")
                .filter(
                    status=StatementDelivery.Status.QUEUED,
                    statement__reconciliation_status=StatementRecord.ReconciliationStatus.MATCHED,
                    statement__receipt_date__gte=cfg.auto_send_cutoff_date,
                )
                .order_by("statement__receipt_date", "id")[:batch_limit]
            )
            for row in claimed_rows:
                row.status = StatementDelivery.Status.SENDING
                row.attempt_count = int(row.attempt_count or 0) + 1
                row.save(update_fields=["status", "attempt_count", "updated_at"])
                claimed_ids.append(row.pk)

        if not claimed_ids:
            if enq_stats["queued"] or enq_stats["skipped_no_email"] or stale_recovered:
                invalidate_statements_cache()
            return {
                "status": "NO_WORK",
                "message": (
                    f"No queued statements to send (enqueued={enq_stats['queued']}, "
                    f"held_safety={enq_stats['held_safety']}, "
                    f"skipped_no_email={enq_stats['skipped_no_email']}, stale_recovered={stale_recovered})."
                ),
                "sent": 0,
                "failed": 0,
                "queued": enq_stats["queued"],
                "held_safety": enq_stats["held_safety"],
                "held_safety_details": enq_stats["held_safety_details"],
                "skipped_no_email": enq_stats["skipped_no_email"],
            }

        # Re-verify safety anomalies on all claimed deliveries (Primary & Secondary) BEFORE creating Gmail session
        deliveries = list(
            StatementDelivery.objects.select_related("statement")
            .filter(pk__in=claimed_ids)
            .order_by("id")
        )
        transmit_anomalies = detect_statement_anomalies([d.statement for d in deliveries])
        transmit_held_safety = 0
        held_safety_details = list(enq_stats["held_safety_details"])
        sendable_deliveries: list[StatementDelivery] = []

        for deliv in deliveries:
            stmt = deliv.statement
            if stmt.reconciliation_status != StatementRecord.ReconciliationStatus.MATCHED:
                deliv.status = StatementDelivery.Status.HELD_MISMATCH
                deliv.last_error = "Held due to statement reconciliation mismatch."
                deliv.save(update_fields=["status", "last_error", "updated_at"])
                continue
            anom = transmit_anomalies.get(stmt.receipt_id) or {}
            if anom.get("has_anomaly"):
                transmit_held_safety += 1
                held_safety_details.append(
                    {
                        "receipt_id": stmt.receipt_id,
                        "role": deliv.recipient_role,
                        "driver_id": int(deliv.driver_id),
                        "reasons": anom.get("reasons", []),
                    }
                )
                logger.warning(
                    "Statement auto-dispatch transmit safety hold (%s driver %s, receipt #%s): %s",
                    deliv.recipient_role,
                    deliv.driver_id,
                    stmt.receipt_id,
                    anom.get("summary", ""),
                )
                deliv.status = StatementDelivery.Status.HELD_MISMATCH
                deliv.last_error = f"Auto-dispatch safety hold: {anom.get('summary', '')}"
                deliv.save(update_fields=["status", "last_error", "updated_at"])
                continue
            sendable_deliveries.append(deliv)

        total_held_safety = enq_stats["held_safety"] + transmit_held_safety

        if not sendable_deliveries:
            invalidate_statements_cache()
            return {
                "status": "NO_WORK",
                "message": (
                    f"No sendable statements after safety holds (held_safety={total_held_safety}, "
                    f"skipped_no_email={enq_stats['skipped_no_email']})."
                ),
                "sent": 0,
                "failed": 0,
                "queued": enq_stats["queued"],
                "held_safety": total_held_safety,
                "held_safety_details": held_safety_details,
                "skipped_no_email": enq_stats["skipped_no_email"],
            }

        # Reuse one Gmail API AuthorizedSession across the batch (HTTPS 443)
        gmail_session = None
        try:
            sa_info, sender_email, _src = resolve_driver_email_gmail_credentials(driver_email_cfg)
            gmail_session = create_gmail_api_session(sa_info, sender_email)
        except Exception as exc:  # noqa: BLE001
            err_text = f"Gmail API credentials error: {str(exc)[:300]}"
            StatementDelivery.objects.filter(pk__in=[d.pk for d in sendable_deliveries]).update(
                status=StatementDelivery.Status.FAILED,
                last_error=err_text,
                updated_at=timezone.now(),
            )
            invalidate_statements_cache()
            return {"status": "FAILED", "message": err_text, "sent": 0, "failed": len(sendable_deliveries)}

        sent_count = 0
        failed_count = 0
        shadow_email = _clean_valid_email(cfg.shadow_recipient_email)

        try:
            for deliv in sendable_deliveries:
                stmt = deliv.statement

                if cfg.shadow_mode_enabled:
                    target_email = shadow_email
                    is_shadow = True
                    prefix = "[SHADOW][NO-EMAIL] " if deliv.last_error == "MISSING_DRIVER_EMAIL" else "[SHADOW] "
                else:
                    target_email = _clean_valid_email(deliv.recipient_email)
                    is_shadow = False
                    prefix = ""

                if not target_email:
                    deliv.status = StatementDelivery.Status.SKIPPED_NO_EMAIL
                    deliv.last_error = "Missing or invalid email address."
                    deliv.save(update_fields=["status", "last_error", "updated_at"])
                    continue

                try:
                    payload = build_statement_payload(
                        stmt.receipt_id,
                        driver_id=int(deliv.driver_id),
                        role=deliv.recipient_role,
                    )
                    if payload is None:
                        raise RuntimeError(f"Receipt #{stmt.receipt_id} missing from pos_mirror.")
                    pdf_bytes = render_statement_pdf(payload, role=deliv.recipient_role)
                    msg = build_statement_email_message(
                        payload=payload,
                        role=deliv.recipient_role,
                        to_email=target_email,
                        pdf_bytes=pdf_bytes,
                        driver_email_cfg=driver_email_cfg,
                        subject_prefix=prefix,
                    )
                    gmail_id = _send_built_message(
                        msg,
                        driver_email_cfg=driver_email_cfg,
                        gmail_session=gmail_session,
                    )
                    deliv.status = StatementDelivery.Status.SENT
                    deliv.recipient_email = target_email
                    deliv.is_shadow = is_shadow
                    deliv.gmail_message_id = gmail_id[:128]
                    deliv.sent_at = timezone.now()
                    deliv.sent_by = actor
                    deliv.last_error = ""
                    deliv.save(
                        update_fields=[
                            "status",
                            "recipient_email",
                            "is_shadow",
                            "gmail_message_id",
                            "sent_at",
                            "sent_by",
                            "last_error",
                            "updated_at",
                        ]
                    )
                    sent_count += 1
                except Exception as exc:  # noqa: BLE001
                    deliv.status = StatementDelivery.Status.FAILED
                    deliv.last_error = f"{exc.__class__.__name__}: {str(exc)[:400]}"
                    deliv.save(update_fields=["status", "last_error", "updated_at"])
                    failed_count += 1
        finally:
            close_fn = getattr(gmail_session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass

        AuditLog.objects.create(
            actor=actor,
            module="statements",
            record_id="auto_dispatch",
            action="STATEMENT_AUTO_DISPATCH_BATCH",
            diff_json={
                "sent": sent_count,
                "failed": failed_count,
                "queued": enq_stats["queued"],
                "held_safety": total_held_safety,
                "held_safety_details": held_safety_details[:50],
                "skipped_no_email": enq_stats["skipped_no_email"],
                "stale_recovered": stale_recovered,
                "shadow_mode": cfg.shadow_mode_enabled,
                "cutoff_date": cfg.auto_send_cutoff_date.isoformat(),
            },
        )
        invalidate_statements_cache()

        return {
            "status": "SENT" if sent_count > 0 and failed_count == 0 else ("PARTIAL" if sent_count > 0 else "FAILED"),
            "message": (
                f"Dispatched batch: sent={sent_count}, failed={failed_count}, "
                f"newly_queued={enq_stats['queued']}, held_safety={total_held_safety}, "
                f"skipped_no_email={enq_stats['skipped_no_email']}, shadow={cfg.shadow_mode_enabled}."
            ),
            "sent": sent_count,
            "failed": failed_count,
            "queued": enq_stats["queued"],
            "held_safety": total_held_safety,
            "held_safety_details": held_safety_details,
            "skipped_no_email": enq_stats["skipped_no_email"],
            "stale_recovered": stale_recovered,
        }
