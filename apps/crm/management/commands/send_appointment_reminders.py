from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.crm.calendar_services import send_due_appointment_reminders


class Command(BaseCommand):
    help = (
        "Queue 1-segment GSM-7 2-hour show-rate reminder SMS via apps/sms/ for "
        "BOOKED/CONFIRMED QML leasing appointments 1.5h–2.5h ahead."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report due appointments without modifying reminder timestamps or queueing SMS.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        res = send_due_appointment_reminders(dry_run=dry_run)
        prefix = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Appointment reminders: candidates={res['candidates']}, "
                f"queued={res['queued']}, skipped_suppressed={res['skipped_suppressed']}"
            )
        )
