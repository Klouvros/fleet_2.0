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
