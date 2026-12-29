from django.core.management.base import BaseCommand

from apps.notifications.services import run_medallion_roster_check


class Command(BaseCommand):
    help = "Run automated Fleet 2.0 notification checks against Bekman's pos_mirror."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Evaluate changes without sending emails or updating baseline snapshots.",
        )

    def handle(self, *args, **options):
        dry_run: bool = options["dry_run"]
        result = run_medallion_roster_check(dry_run=dry_run)
        status = result["status"]
        message = result["message"]
        if status == "FAILED":
            self.stderr.write(f"[notifications:medallion_roster_change] {status}: {message}")
        else:
            self.stdout.write(f"[notifications:medallion_roster_change] {status}: {message}")

        # Zero-Noise Monday Parts Audit Executive Digest (independent try/except)
        try:
            from apps.parts_audit.email_services import run_scheduled_parts_audit_digest

            pa_res = run_scheduled_parts_audit_digest(dry_run=dry_run)
            pa_status = pa_res.get("status", "UNKNOWN")
            pa_msg = pa_res.get("message", "")
            if pa_status == "FAILED":
                self.stderr.write(f"[notifications:parts_audit_digest] {pa_status}: {pa_msg}")
            else:
                self.stdout.write(f"[notifications:parts_audit_digest] {pa_status}: {pa_msg}")
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(f"[notifications:parts_audit_digest] ERROR: {exc}")

        # Daily 3:00 PM ET Weekly Driver & Medallion Statements Auto-Dispatch (5-min fleet2-notifications.timer)
        try:
            from apps.statements.email_services import run_scheduled_statement_dispatch

            st_res = run_scheduled_statement_dispatch(dry_run=dry_run)
            st_status = st_res.get("status", "UNKNOWN")
            st_msg = st_res.get("message", "")
            if st_status == "FAILED":
                self.stderr.write(f"[notifications:statements_dispatch] {st_status}: {st_msg}")
            else:
                self.stdout.write(f"[notifications:statements_dispatch] {st_status}: {st_msg}")
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(f"[notifications:statements_dispatch] ERROR: {exc}")
