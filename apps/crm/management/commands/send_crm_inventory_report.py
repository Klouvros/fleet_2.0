from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.crm.email_services import run_scheduled_crm_inventory_email


class Command(BaseCommand):
    help = (
        "Evaluate CrmInventoryReportEmailConfig schedule and send the concise CRM "
        "Inventory & Upcoming Returns summary email via Gmail API."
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
            help="Bypass schedule day/hour, enabled toggle, and daily idempotency checks.",
        )

    def handle(self, *args, **options):
        res = run_scheduled_crm_inventory_email(
            dry_run=bool(options.get("dry_run")),
            force=bool(options.get("force")),
        )
        status = res.get("status", "SKIPPED")
        if status == "SENT":
            self.stdout.write(
                self.style.SUCCESS(
                    f"[OK] Sent {res['report_date']} ({res['summary_snapshot']}) "
                    f"from {res['sender_email']} to {', '.join(res['recipients'])}."
                )
            )
        elif status == "DRY_RUN":
            self.stdout.write(f"[DRY-RUN] {res.get('reason', '')}")
        elif status == "FAILED":
            self.stderr.write(f"[FAILED] {res.get('reason', 'Unknown error')}")
        else:
            self.stdout.write(f"[SKIPPED] {res.get('reason', 'Skipped')}")
