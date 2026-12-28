"""Zero-Noise Monday Executive Digest for Parts Audit (piggybacked on fleet2-alerts.timer)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from email.utils import formataddr
import re
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import DatabaseError, connection, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime, to_eastern
from apps.notifications.models import SmtpSettings
from apps.notifications.services import send_mime_message_via_gmail_api
from apps.parts_audit.models import PartsAuditException, PartsAuditSettings
from apps.parts_audit.services import query_grouped_exceptions

ZERO = Decimal("0.00")


def parse_digest_recipients(raw: str | None) -> list[str]:
    """Parse, validate, and deduplicate comma/newline-separated email addresses."""
    if not raw:
        return []
    tokens = [t.strip() for t in re.split(r"[,;\r\n]+", str(raw)) if t.strip()]
    seen: set[str] = set()
    valid: list[str] = []
    for addr in tokens:
        try:
            validate_email(addr)
        except ValidationError:
            continue
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            valid.append(addr)
    return valid


def build_parts_audit_digest_context(*, now: datetime | None = None) -> dict[str, Any]:
    """Build prior-7-day spend, top 5 open grouped leaks, and newly detected vendor price hikes."""
    now_et = to_eastern(now or timezone.now())
    today = now_et.date()
    cutoff_7d = today - timedelta(days=7)

    shop_spend_7d = ZERO
    driver_spend_7d = ZERO
    new_open_7d_count = 0
    open_high_variance_usd = ZERO
    total_open_variance_usd = ZERO
    open_fitment_count = 0

    try:
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT
                    (
                        SELECT COALESCE(SUM(total), 0)
                        FROM pos_mirror.pos_parts_order_lines
                        WHERE is_internal_qml = FALSE AND is_driver_charged = FALSE
                          AND total > 0 AND effective_date >= %s
                    ) AS shop_7d,
                    (
                        SELECT COALESCE(SUM(total), 0)
                        FROM pos_mirror.pos_parts_order_lines
                        WHERE is_internal_qml = FALSE AND is_driver_charged = TRUE
                          AND total > 0 AND effective_date >= %s
                    ) AS driver_7d,
                    (
                        SELECT COUNT(*)
                        FROM parts_audit_partsauditexception
                        WHERE status = 'OPEN'
                          AND COALESCE(effective_date, created_at::date) >= %s
                    ) AS new_open_7d,
                    (
                        SELECT COALESCE(SUM(COALESCE(estimated_variance_usd, 0)), 0)
                        FROM parts_audit_partsauditexception
                        WHERE status = 'OPEN' AND severity = 'HIGH'
                    ) AS high_var,
                    (
                        SELECT COALESCE(SUM(COALESCE(estimated_variance_usd, 0)), 0)
                        FROM parts_audit_partsauditexception
                        WHERE status = 'OPEN'
                    ) AS all_var,
                    (
                        SELECT COUNT(*)
                        FROM parts_audit_partsauditexception
                        WHERE status = 'OPEN' AND rule_code = 'VIN_FITMENT_MISMATCH'
                    ) AS fitment_cnt
                """,
                [cutoff_7d, cutoff_7d, cutoff_7d],
            )
            row = cur.fetchone()
            shop_spend_7d = Decimal(str(row[0] or 0)).quantize(Decimal("0.01"))
            driver_spend_7d = Decimal(str(row[1] or 0)).quantize(Decimal("0.01"))
            new_open_7d_count = int(row[2] or 0)
            open_high_variance_usd = Decimal(str(row[3] or 0)).quantize(Decimal("0.01"))
            total_open_variance_usd = Decimal(str(row[4] or 0)).quantize(Decimal("0.01"))
            open_fitment_count = int(row[5] or 0)
    except DatabaseError:
        pass

    top_groups = query_grouped_exceptions(
        cost_bearer="shop",
        status_filter=PartsAuditException.Status.OPEN,
        page=1,
        per_page=5,
    )["groups"]

    recent_drifts = list(
        PartsAuditException.objects.filter(
            status=PartsAuditException.Status.OPEN,
            rule_code=PartsAuditException.RuleCode.AUTO_PRICE_DRIFT,
            effective_date__gte=cutoff_7d,
        ).order_by("-estimated_variance_usd", "-id")[:5]
    )

    public_base = getattr(settings, "PUBLIC_BASE_URL", "https://ops.qmlfleet2.com").rstrip("/")
    return {
        "as_of_date": today,
        "as_of_est": format_est_datetime(now_et),
        "window_start": cutoff_7d,
        "shop_spend_7d": shop_spend_7d,
        "driver_spend_7d": driver_spend_7d,
        "total_spend_7d": (shop_spend_7d + driver_spend_7d).quantize(Decimal("0.01")),
        "new_open_7d_count": new_open_7d_count,
        "open_high_variance_usd": open_high_variance_usd,
        "total_open_variance_usd": total_open_variance_usd,
        "open_fitment_count": open_fitment_count,
        "top_groups": top_groups,
        "recent_drifts": recent_drifts,
        "dashboard_url": f"{public_base}/ops/parts-audit/",
    }


def run_scheduled_parts_audit_digest(
    *,
    force_test: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    actor=None,
) -> dict[str, Any]:
    """
    Send the Monday morning Zero-Noise Parts Audit Executive Digest via Gmail REST API.
    - Guarded by `select_for_update(skip_locked=True)` on `PartsAuditSettings(pk=1)`.
    - `force_test=True` NEVER overwrites `last_weekly_digest_sent_date`.
    - Cleanly skips without raising if `SmtpSettings.master_enabled` is False or unconfigured.
    - Zero-Noise Rule (scheduled mode): if `new_open_7d_count == 0` and
      `open_high_variance_usd == $0`, records `last_weekly_digest_sent_date = today`
      and sends NO email.
    """
    now_dt = now or timezone.now()
    now_et = to_eastern(now_dt)
    today_et = now_et.date()

    # Check Gmail API master toggle first (clean skip, never raise)
    smtp_cfg = SmtpSettings.get_solo()
    if not smtp_cfg.master_enabled:
        return {"status": "SKIPPED", "message": "Email master switch is disabled in SmtpSettings."}
    if not smtp_cfg.is_configured:
        return {"status": "SKIPPED", "message": "Gmail API Service Account is not configured."}

    with transaction.atomic():
        PartsAuditSettings.get_solo()
        cfg = (
            PartsAuditSettings.objects.select_for_update(skip_locked=True)
            .filter(pk=1)
            .first()
        )
        if cfg is None:
            return {"status": "SKIPPED", "message": "Another worker holds the digest lock."}

        recipients = parse_digest_recipients(cfg.weekly_digest_recipients)
        if not recipients:
            return {"status": "SKIPPED", "message": "No valid weekly digest recipients configured."}

        if not force_test:
            if not cfg.weekly_digest_enabled:
                return {"status": "SKIPPED", "message": "Weekly digest is disabled."}
            if now_et.weekday() != 0:
                return {"status": "SKIPPED", "message": "Not Monday in Eastern Time."}
            if now_et.hour < int(cfg.weekly_digest_hour_et or 8):
                return {"status": "SKIPPED", "message": f"Before {cfg.weekly_digest_hour_et}:00 ET."}
            if cfg.last_weekly_digest_sent_date == today_et:
                return {"status": "SKIPPED", "message": f"Already processed for {today_et}."}

        ctx = build_parts_audit_digest_context(now=now_dt)

        # Zero-Noise Rule (scheduled runs only)
        if (
            not force_test
            and ctx["new_open_7d_count"] == 0
            and ctx["open_high_variance_usd"] <= ZERO
        ):
            if not dry_run:
                PartsAuditSettings.objects.filter(pk=1).update(
                    last_weekly_digest_sent_date=today_et
                )
            return {
                "status": "SKIPPED_ZERO_NOISE",
                "message": "Zero new open exceptions and $0 high-severity variance — no email sent.",
            }

        subject_prefix = "[TEST] " if force_test else ""
        subject = (
            f"{subject_prefix}Parts & Vendor Audit Weekly Digest — "
            f"${ctx['total_open_variance_usd']:,.2f} Open Variance ({today_et.strftime('%b %d, %Y')})"
        )
        html_body = render_to_string("parts_audit/emails/weekly_digest.html", ctx)
        text_lines = [
            f"Parts & Vendor Audit Weekly Digest ({ctx['as_of_est']})",
            f"7-Day External Spend: ${ctx['total_spend_7d']:,.2f} (Shop: ${ctx['shop_spend_7d']:,.2f} | Driver: ${ctx['driver_spend_7d']:,.2f})",
            f"New Open Exceptions (7d): {ctx['new_open_7d_count']} | Open Variance: ${ctx['total_open_variance_usd']:,.2f} | Fitment Mismatches: {ctx['open_fitment_count']}",
            "",
            "Top Open Leaks:",
        ]
        for grp in ctx["top_groups"]:
            text_lines.append(f"  - {grp['headline']}")
        if not ctx["top_groups"]:
            text_lines.append("  - None")
        text_lines.append(f"\nReview in Fleet 2.0: {ctx['dashboard_url']}")
        plain_body = "\n".join(text_lines)

        if dry_run:
            return {
                "status": "DRY_RUN",
                "message": f"Would send to {len(recipients)} recipient(s): {subject}",
                "recipients": recipients,
            }

        sender_header = formataddr(
            (smtp_cfg.from_name or "Fleet 2.0 Alerts", smtp_cfg.from_email)
        )
        email_msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_body,
            from_email=sender_header,
            to=recipients,
        )
        email_msg.attach_alternative(html_body, "text/html")

        sa_info = smtp_cfg.get_service_account_info()
        send_mime_message_via_gmail_api(
            email_msg,
            service_account_info=sa_info,
            delegated_user=smtp_cfg.from_email,
        )

        # Guardrail #5: force_test NEVER overwrites last_weekly_digest_sent_date
        if not force_test:
            PartsAuditSettings.objects.filter(pk=1).update(
                last_weekly_digest_sent_date=today_et
            )

        AuditLog.objects.create(
            actor=actor,
            module="parts_audit",
            record_id="weekly_digest",
            action="SEND_PARTS_AUDIT_TEST_DIGEST" if force_test else "SEND_PARTS_AUDIT_WEEKLY_DIGEST",
            diff_json={
                "recipients": recipients,
                "new_open_7d_count": ctx["new_open_7d_count"],
                "total_open_variance_usd": str(ctx["total_open_variance_usd"]),
                "force_test": force_test,
            },
        )

    return {
        "status": "SENT",
        "message": f"Sent digest to {len(recipients)} recipient(s).",
        "recipients": recipients,
    }
