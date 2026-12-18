from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.csuite.email_services import run_scheduled_csuite_weekly_email


class Command(BaseCommand):
    help = (
        "Evaluate CsuiteReportEmailConfig schedule and send the weekly Executive & "
        "Driver Health report email via Gmail API."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview scheduled delivery without sending email.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Bypass schedule day/hour, enabled toggle, lock gate, and idempotency checks.",
        )
        parser.add_argument(
            "--week-end",
            type=str,
            default=None,
            help="Optional specific week_end date (YYYY-MM-DD) to send.",
        )

    def handle(self, *args, **options):
        raw_we = (options.get("week_end") or "").strip()
        we: date | None = None
        if raw_we:
            try:
                we = date.fromisoformat(raw_we)
            except ValueError as exc:
                raise CommandError(f"Invalid --week-end date: {exc}") from exc

        res = run_scheduled_csuite_weekly_email(
            dry_run=bool(options.get("dry_run")),
            force=bool(options.get("force")),
            week_end=we,
        )
        status = res.get("status", "SKIPPED")
        if status == "SENT":
            self.stdout.write(
                self.style.SUCCESS(
                    f"[OK] Sent Week {res['week_number']} ({res['week_end']}) "
                    f"[{res['included_reports']}] from {res['sender_email']} "
                    f"to {', '.join(res['recipients'])}."
                )
            )
        elif status == "DRY_RUN":
            self.stdout.write(f"[DRY-RUN] {res.get('reason', '')}")
        elif status == "FAILED":
            self.stderr.write(f"[FAILED] {res.get('reason', 'Unknown error')}")
        else:
            self.stdout.write(f"[SKIPPED] {res.get('reason', 'Skipped')}")
