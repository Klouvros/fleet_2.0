from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.crm.calendar_services import send_due_appointment_reminders
from apps.crm.email_services import (
    run_scheduled_crm_scoreboard_email,
    run_scheduled_daily_walkin_email,
)
from apps.crm.lead_services import run_overnight_winback_replenisher


class Command(BaseCommand):
    help = (
        "10-minute CRM worker tick (fleet2-crm-reminders.timer): "
        "1) Queue 1-segment GSM-7 2-hour show-rate reminder SMS; "
        "2) Run once-daily overnight Win-Back replenisher (03:00–03:59 ET); "
        "3) Send once-daily 8:30 AM ET Sales Floor Walk-In sheet; "
        "4) Send scheduled Executive Scoreboard & Bonus digest."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview due reminders, replenisher, and digests without mutating DB or sending.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        prefix = "[DRY-RUN] " if dry_run else ""

        # 1. 2-hour show-rate reminder SMS
        res = send_due_appointment_reminders(dry_run=dry_run)
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Appointment reminders: candidates={res['candidates']}, "
                f"queued={res['queued']}, skipped_suppressed={res['skipped_suppressed']}"
            )
        )

        # 2. Overnight Win-Back Replenisher (03:00–03:59 ET, once/day, <= 4 Socrata calls)
        try:
            wb_res = run_overnight_winback_replenisher(dry_run=dry_run)
            wb_status = wb_res.get("status", "SKIPPED")
            if wb_status == "ERROR":
                self.stderr.write(f"{prefix}Overnight win-back: ERROR ({wb_res.get('reason', '')})")
            else:
                self.stdout.write(
                    f"{prefix}Overnight win-back: status={wb_status}, "
                    f"created={wb_res.get('created', 0)}, reason={wb_res.get('reason', '-')}"
                )
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(f"{prefix}Overnight win-back ERROR: {exc}")

        # 3. 8:30 AM ET Daily Walk-In Email (Sales Floor, zero-noise on 0 appointments)
        try:
            wi_res = run_scheduled_daily_walkin_email(dry_run=dry_run)
            wi_status = wi_res.get("status", "SKIPPED")
            if wi_status == "FAILED":
                self.stderr.write(f"{prefix}Daily walk-in email: FAILED ({wi_res.get('reason', '')})")
            else:
                self.stdout.write(
                    f"{prefix}Daily walk-in email: status={wi_status}, "
                    f"appts={wi_res.get('appointments_count', '-')}, reason={wi_res.get('reason', '-')}"
                )
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(f"{prefix}Daily walk-in email ERROR: {exc}")

        # 4. Executive Scoreboard & Anti-Gaming Email
        try:
            sb_res = run_scheduled_crm_scoreboard_email(dry_run=dry_run)
            sb_status = sb_res.get("status", "SKIPPED")
            if sb_status == "FAILED":
                self.stderr.write(f"{prefix}Scoreboard email: FAILED ({sb_res.get('reason', '')})")
            else:
                self.stdout.write(
                    f"{prefix}Scoreboard email: status={sb_status}, "
                    f"summary={sb_res.get('summary_snapshot', sb_res.get('reason', '-'))}"
                )
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(f"{prefix}Scoreboard email ERROR: {exc}")
