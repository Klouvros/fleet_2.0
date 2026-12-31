import base64
import json
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, timedelta

from email.utils import formataddr

from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives, get_connection
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from apps.contracts.models import (
    ContractAlertLog,
    ContractAlertSettings,
    OwnerContract,
    OwnerContractExemption,
)
from apps.pos_mirror.models import PosMedallion, PosOwner

SMTP_MAX_ATTEMPTS = 3
SMTP_RETRY_DELAY_SECONDS = 1.0


def determine_milestone(days_to_cutoff: int) -> str | None:
    if days_to_cutoff < 0:
        return ContractAlertLog.Milestone.OVERDUE
    if days_to_cutoff <= 7:
        return ContractAlertLog.Milestone.M7
    if days_to_cutoff <= 14:
        return ContractAlertLog.Milestone.M14
    if days_to_cutoff <= 30:
        return ContractAlertLog.Milestone.M30
    if days_to_cutoff <= 60:
        return ContractAlertLog.Milestone.M60
    if days_to_cutoff <= 90:
        return ContractAlertLog.Milestone.M90
    return None


class Command(BaseCommand):
    help = "Roll forward expired auto-renewing contracts and send scheduled email/SMS alerts."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print planned alerts without sending email/SMS or writing SENT log rows.",
        )
        parser.add_argument(
            "--as-of",
            type=str,
            default=None,
            help="Optional ISO date (YYYY-MM-DD) to evaluate alerts against (defaults to today).",
        )

    def handle(self, *args, **options):
        dry_run: bool = options["dry_run"]
        as_of_raw: str | None = options["as_of"]

        if as_of_raw:
            try:
                today = date.fromisoformat(as_of_raw)
            except ValueError as exc:
                raise CommandError(f"Invalid --as-of date '{as_of_raw}'. Use YYYY-MM-DD.") from exc
        else:
            today = timezone.localdate()

        alert_cfg = ContractAlertSettings.get_solo()
        ops_emails = alert_cfg.get_ops_email_list()
        mgmt_emails = alert_cfg.get_mgmt_email_list()
        mgmt_sms_numbers = (
            alert_cfg.get_mgmt_sms_list() if alert_cfg.sms_alerts_enabled else []
        )

        # Step 1: Roll forward expired auto-renewing contracts or expire non-auto-renewing ones
        rolled_over_count = 0
        expired_count = 0
        for contract in OwnerContract.objects.filter(
            status=OwnerContract.Status.EXECUTED,
            expiration_date__lt=today,
        ):
            outcome = contract.advance_auto_renewal_if_due(as_of=today)
            if outcome == "CONTRACT_AUTO_RENEWED":
                rolled_over_count += 1
                self.stdout.write(
                    f"[AUTO-RENEWED] Owner #{contract.pos_owner_id} ({contract.counterparty_name}) "
                    f"-> new expiration {contract.expiration_date.isoformat()}, "
                    f"cutoff {contract.notice_cutoff_date.isoformat()}"
                )
            elif outcome == "CONTRACT_EXPIRED":
                expired_count += 1
                self.stdout.write(
                    f"[EXPIRED] Owner #{contract.pos_owner_id} ({contract.counterparty_name}) "
                    f"expired on {contract.expiration_date.isoformat()}"
                )

        # Roll up live active medallions per owner_id in Python (no cross-schema FK)
        medallions_by_owner: dict[int, list[str]] = defaultdict(list)
        for row in (
            PosMedallion.objects.active()
            .values("owner_id", "medallion_no")
            .order_by("medallion_no", "taxi_id")
        ):
            medallions_by_owner[row["owner_id"]].append(row["medallion_no"])

        contracts = (
            OwnerContract.objects.filter(status=OwnerContract.Status.EXECUTED)
            .select_related("current_doc")
            .order_by("notice_cutoff_date", "counterparty_name")
        )

        planned_count = 0
        sent_count = 0
        failed_count = 0

        for contract in contracts:
            # Informational window: auto-renewing contracts past notice cutoff but not yet expired
            if contract.auto_renew and contract.notice_cutoff_date < today <= contract.expiration_date:
                self.stdout.write(
                    f"[INFO] Owner #{contract.pos_owner_id} ({contract.counterparty_name}) "
                    f"Auto-Renewing on {contract.expiration_date.isoformat()}."
                )
                continue

            days_left = (contract.notice_cutoff_date - today).days
            milestone = determine_milestone(days_left)
            if not milestone:
                continue

            doc_id = contract.current_doc_id or 0
            cycle_exp = contract.expiration_date
            medallion_list = medallions_by_owner.get(contract.pos_owner_id, [])
            actions = self._build_actions_for_contract(
                contract=contract,
                medallion_list=medallion_list,
                milestone=milestone,
                days_left=days_left,
                ops_emails=ops_emails,
                mgmt_emails=mgmt_emails,
                mgmt_sms_numbers=mgmt_sms_numbers,
            )

            for action in actions:
                already_sent = ContractAlertLog.objects.filter(
                    contract=contract,
                    cycle_expiration_date=cycle_exp,
                    milestone=milestone,
                    channel=action["channel"],
                    recipient=action["recipient"],
                    delivery_status=ContractAlertLog.DeliveryStatus.SENT,
                ).exists()
                if already_sent:
                    continue

                planned_count += 1

                if dry_run:
                    cc_info = f" (cc={','.join(action['cc'])})" if action.get("cc") else ""
                    meds_label = ",".join(medallion_list) or "none"
                    self.stdout.write(
                        f"[DRY-RUN] Owner #{contract.pos_owner_id} ({contract.counterparty_name}; "
                        f"medallions={meds_label}; cycle={cycle_exp.isoformat()}) | {milestone} | "
                        f"{action['channel'].upper()} -> {action['recipient']}{cc_info} | "
                        f"{action['subject']}"
                    )
                    continue

                if action["channel"] == ContractAlertLog.Channel.EMAIL:
                    ok, err = self._send_email_with_retry(
                        subject=action["subject"],
                        body=action["body"],
                        recipient=action["recipient"],
                        cc=action.get("cc") or [],
                    )
                else:
                    ok, err = self._send_justcall_sms(
                        to_number=action["recipient"],
                        body=action["body"],
                    )

                ContractAlertLog.objects.create(
                    contract=contract,
                    document_id=doc_id,
                    cycle_expiration_date=cycle_exp,
                    milestone=milestone,
                    channel=action["channel"],
                    recipient=action["recipient"],
                    delivery_status=(
                        ContractAlertLog.DeliveryStatus.SENT
                        if ok
                        else ContractAlertLog.DeliveryStatus.FAILED
                    ),
                    error_message=err,
                )
                if ok:
                    sent_count += 1
                    self.stdout.write(
                        f"[SENT] Owner #{contract.pos_owner_id} ({contract.counterparty_name}) | "
                        f"{milestone} | {action['channel'].upper()} -> {action['recipient']}"
                    )
                else:
                    failed_count += 1
                    self.stderr.write(
                        f"[FAILED] Owner #{contract.pos_owner_id} ({contract.counterparty_name}) | "
                        f"{milestone} | {action['channel'].upper()} -> {action['recipient']}: {err}"
                    )

        # Monday heartbeat summary email to management
        if today.weekday() == 0 and alert_cfg.monday_heartbeat_enabled:
            self._handle_monday_heartbeat(
                today=today,
                mgmt_emails=mgmt_emails,
                dry_run=dry_run,
                planned_count=planned_count,
                urgent_window_days=alert_cfg.urgent_window_days,
                review_window_days=alert_cfg.review_window_days,
            )

        mode = "DRY-RUN" if dry_run else "LIVE"
        self.stdout.write(
            self.style.SUCCESS(
                f"Contract alerts ({mode}, as_of={today.isoformat()}): "
                f"auto_renewed={rolled_over_count}, expired={expired_count}, "
                f"planned={planned_count}, sent={sent_count}, failed={failed_count}."
            )
        )

    def _build_actions_for_contract(
        self,
        *,
        contract: OwnerContract,
        medallion_list: list[str],
        milestone: str,
        days_left: int,
        ops_emails: list[str],
        mgmt_emails: list[str],
        mgmt_sms_numbers: list[str],
    ) -> list[dict]:
        actions: list[dict] = []
        meds_display = ", ".join(medallion_list) if medallion_list else "None synced"

        if milestone == ContractAlertLog.Milestone.M90:
            subject = (
                f"[Fleet Ops Review - 90D] {contract.counterparty_name} "
                f"(Owner #{contract.pos_owner_id}) cutoff {contract.notice_cutoff_date.isoformat()}"
            )
            body = (
                f"Internal 90-day owner contract review notice:\n"
                f"Owner: {contract.counterparty_name} (Bekman's Owner #{contract.pos_owner_id})\n"
                f"Officer: {contract.officer_name or 'N/A'}\n"
                f"Medallions ({len(medallion_list)}): {meds_display}\n"
                f"Status: {contract.status}\n"
                f"Expiration Date: {contract.expiration_date.isoformat()}\n"
                f"Notice Cutoff Date: {contract.notice_cutoff_date.isoformat()} ({days_left}d remaining)\n"
            )
            for recipient in ops_emails:
                actions.append(
                    {
                        "channel": ContractAlertLog.Channel.EMAIL,
                        "recipient": recipient,
                        "cc": [],
                        "subject": subject,
                        "body": body,
                    }
                )
            return actions

        if milestone in (
            ContractAlertLog.Milestone.M60,
            ContractAlertLog.Milestone.M30,
        ):
            # External counterparty email ONLY when status == EXECUTED and auto_email_enabled == True
            if (
                contract.status == OwnerContract.Status.EXECUTED
                and contract.auto_email_enabled
                and contract.counterparty_email
            ):
                subject = (
                    f"[{milestone} Notice] {contract.counterparty_name} "
                    f"(Owner #{contract.pos_owner_id}) Management Agreement Renewal Notice"
                )
                body = (
                    f"Hello {contract.officer_name or contract.counterparty_name},\n\n"
                    f"This is an automated renewal notice for {contract.counterparty_name} "
                    f"(Owner #{contract.pos_owner_id}).\n"
                    f"Covered Medallions ({len(medallion_list)}): {meds_display}\n"
                    f"Current expiration date: {contract.expiration_date.isoformat()}\n"
                    f"Notice cutoff date: {contract.notice_cutoff_date.isoformat()} ({days_left} days remaining)\n\n"
                    f"Please reply to our operations team if you have any questions or renewal changes.\n"
                )
                actions.append(
                    {
                        "channel": ContractAlertLog.Channel.EMAIL,
                        "recipient": contract.counterparty_email,
                        "cc": ops_emails,
                        "subject": subject,
                        "body": body,
                    }
                )
            return actions

        # 14D, 7D, OVERDUE -> Management escalation email + optional JustCall SMS
        subject = (
            f"[ESCALATION - {milestone}] {contract.counterparty_name} "
            f"(Owner #{contract.pos_owner_id}) cutoff {contract.notice_cutoff_date.isoformat()}"
        )
        body = (
            f"URGENT OWNER CONTRACT ESCALATION ({milestone}):\n"
            f"Owner: {contract.counterparty_name} (Bekman's Owner #{contract.pos_owner_id})\n"
            f"Officer: {contract.officer_name or 'N/A'}\n"
            f"Medallions ({len(medallion_list)}): {meds_display}\n"
            f"Status: {contract.status}\n"
            f"Notice Cutoff Date: {contract.notice_cutoff_date.isoformat()} ({days_left}d)\n"
            f"Expiration Date: {contract.expiration_date.isoformat()}\n"
        )
        for recipient in mgmt_emails:
            actions.append(
                {
                    "channel": ContractAlertLog.Channel.EMAIL,
                    "recipient": recipient,
                    "cc": [],
                    "subject": subject,
                    "body": body,
                }
            )

        if self._justcall_configured():
            sms_text = (
                f"Fleet 2.0 {milestone} Alert: {contract.counterparty_name} "
                f"(Owner #{contract.pos_owner_id}, meds: {meds_display}) "
                f"cutoff {contract.notice_cutoff_date.isoformat()} ({days_left}d)."
            )
            for number in mgmt_sms_numbers:
                actions.append(
                    {
                        "channel": ContractAlertLog.Channel.SMS,
                        "recipient": number,
                        "cc": [],
                        "subject": subject,
                        "body": sms_text,
                    }
                )

        return actions

    def _justcall_configured(self) -> bool:
        try:
            from apps.sms.models import JustCallSettings

            jc = JustCallSettings.get_solo()
            if jc.is_enabled and jc.is_configured:
                return True
        except Exception:  # noqa: BLE001
            pass
        return bool(
            getattr(settings, "JUSTCALL_API_KEY", "")
            and getattr(settings, "JUSTCALL_API_SECRET", "")
            and getattr(settings, "JUSTCALL_FROM_NUMBER", "")
        )

    def _send_email_with_retry(
        self,
        *,
        subject: str,
        body: str,
        recipient: str,
        cc: list[str],
    ) -> tuple[bool, str]:
        from apps.core.models import TenantConfig
        from apps.notifications.models import SmtpSettings
        from apps.notifications.services import send_mime_message_via_gmail_api

        smtp_cfg = SmtpSettings.get_solo()
        if smtp_cfg.has_service_account_json:
            # Gmail REST API (HTTPS 443) is configured -> never fall back to DO-blocked SMTP on error
            try:
                info = smtp_cfg.get_service_account_info()
                if not info or not isinstance(info, dict):
                    return False, "Google Service Account JSON is invalid."
                tenant_vals = TenantConfig.get_cached_values()
                sender_email = (smtp_cfg.from_email or "").strip() or tenant_vals["default_system_email"]
                sender_name = (smtp_cfg.from_name or "").strip() or "Fleet 2.0 Alerts"
                msg = EmailMultiAlternatives(
                    subject=subject,
                    body=body,
                    from_email=formataddr((sender_name, sender_email)),
                    to=[recipient],
                    cc=cc,
                )
                send_mime_message_via_gmail_api(
                    msg,
                    service_account_info=info,
                    delegated_user=sender_email,
                    timeout=15,
                    max_retries=2,
                )
                return True, ""
            except Exception as exc:  # noqa: BLE001
                return False, f"Gmail API error: {exc}"

        # Unconfigured Gmail Service Account -> local dev / pytest mail.outbox fallback
        last_error = ""
        for attempt in range(1, SMTP_MAX_ATTEMPTS + 1):
            try:
                connection = get_connection(fail_silently=False)
                msg = EmailMessage(
                    subject=subject,
                    body=body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[recipient],
                    cc=cc,
                    connection=connection,
                )
                msg.send(fail_silently=False)
                return True, ""
            except Exception as exc:  # noqa: BLE001
                last_error = f"Attempt {attempt}/{SMTP_MAX_ATTEMPTS}: {exc}"
                if attempt < SMTP_MAX_ATTEMPTS:
                    time.sleep(SMTP_RETRY_DELAY_SECONDS)
        return False, last_error

    def _send_justcall_sms(self, *, to_number: str, body: str) -> tuple[bool, str]:
        try:
            from apps.sms.models import JustCallSettings
            from apps.sms.services import call_justcall_api

            jc = JustCallSettings.get_solo()
            if jc.is_enabled and jc.is_configured:
                res = call_justcall_api(to_number, body, settings_obj=jc)
                if res.get("success"):
                    return True, ""
                return False, str(res.get("error") or "JustCall v2.1 SMS send failed.")
        except Exception as exc:  # noqa: BLE001
            return False, f"Centralized SMS error: {exc}"

        # Legacy .env fallback only when centralized JustCallSettings is unconfigured
        api_key = getattr(settings, "JUSTCALL_API_KEY", "")
        api_secret = getattr(settings, "JUSTCALL_API_SECRET", "")
        from_number = getattr(settings, "JUSTCALL_FROM_NUMBER", "")
        if not (api_key and api_secret and from_number):
            return False, "JustCall credentials not configured."

        payload = json.dumps(
            {
                "from": from_number,
                "to": to_number,
                "body": body,
            }
        ).encode("utf-8")
        auth_token = base64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            "https://api.justcall.io/v1/texts/new",
            data=payload,
            headers={
                "Authorization": f"Basic {auth_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if 200 <= resp.status < 300:
                    return True, ""
                return False, f"JustCall HTTP {resp.status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, str(exc)

    def _handle_monday_heartbeat(
        self,
        *,
        today: date,
        mgmt_emails: list[str],
        dry_run: bool,
        planned_count: int,
        urgent_window_days: int = 14,
        review_window_days: int = 60,
    ) -> None:
        urgent_limit = today + timedelta(days=urgent_window_days)
        review_limit = today + timedelta(days=review_window_days)
        all_contracts = OwnerContract.objects.all()
        covered_owner_ids = set(
            all_contracts.filter(
                status__in=[OwnerContract.Status.EXECUTED, OwnerContract.Status.EXPIRED]
            ).values_list("pos_owner_id", flat=True)
        )
        exempt_owner_ids = set(
            OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
        )
        executed_contracts = all_contracts.filter(status=OwnerContract.Status.EXECUTED)
        auto_renewing_q = Q(
            auto_renew=True,
            notice_cutoff_date__lt=today,
            expiration_date__gte=today,
        )

        total_tracked = all_contracts.count()
        urgent_count = (
            executed_contracts.filter(notice_cutoff_date__lte=urgent_limit)
            .exclude(auto_renewing_q)
            .count()
        )
        review_count = executed_contracts.filter(
            notice_cutoff_date__gt=urgent_limit,
            notice_cutoff_date__lte=review_limit,
        ).count()
        missing_count = (
            PosOwner.objects.with_active_medallions()
            .exclude(owner_id__in=covered_owner_ids)
            .exclude(owner_id__in=exempt_owner_ids)
            .count()
        )

        subject = f"[Monday Heartbeat] Fleet 2.0 Medallion Owner Contracts Summary ({today.isoformat()})"
        body = (
            f"Weekly Medallion Owner Contracts Heartbeat Summary ({today.isoformat()}):\n"
            f"- Total Tracked Contracts: {total_tracked}\n"
            f"- Missing Active Bekman's Owners: {missing_count}\n"
            f"- Exempt Active Bekman's Owners: {len(exempt_owner_ids)}\n"
            f"- Urgent (<=14d / Overdue): {urgent_count}\n"
            f"- Review Window (15-60d): {review_count}\n"
            f"- Alerts Evaluated Today: {planned_count}\n"
        )

        if dry_run:
            recipients_label = ",".join(mgmt_emails) or "(none configured)"
            self.stdout.write(
                f"[DRY-RUN] MONDAY HEARTBEAT -> {recipients_label} | {subject}"
            )
            return

        for recipient in mgmt_emails:
            ok, err = self._send_email_with_retry(
                subject=subject,
                body=body,
                recipient=recipient,
                cc=[],
            )
            if ok:
                self.stdout.write(f"[SENT] MONDAY HEARTBEAT -> {recipient}")
            else:
                self.stderr.write(f"[FAILED] MONDAY HEARTBEAT -> {recipient}: {err}")
