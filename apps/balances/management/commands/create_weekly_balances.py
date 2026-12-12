from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.utils import timezone

from apps.balances.models import WeeklyBalanceSheet
from apps.balances.services import (
    check_bekmans_sync_freshness,
    create_weekly_balance_sheet,
    get_current_week_monday,
)
from apps.pos_mirror.models import PosDriverBalance


class Command(BaseCommand):
    help = (
        "Snapshot active negative-balance Bekman's drivers into a WeeklyBalanceSheet "
        "(designed for Monday 8:00 AM automated runs)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Check sync freshness and print snapshot count without writing to PostgreSQL.",
        )
        parser.add_argument(
            "--date",
            type=str,
            default="",
            help="Target week_date in YYYY-MM-DD format (defaults to local today).",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        raw_date = (options["date"] or "").strip()

        if raw_date:
            try:
                parsed = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError as exc:
                raise CommandError(
                    f"Invalid --date '{raw_date}'. Use YYYY-MM-DD format."
                ) from exc
            target_date = get_current_week_monday(parsed)
        else:
            target_date = get_current_week_monday()

        # Guard 1: Verify Bekman's sync heartbeat is fresh and healthy
        is_fresh, reason = check_bekmans_sync_freshness()
        if not is_fresh:
            self.stderr.write(
                self.style.ERROR(
                    f"[ABORTED] Refusing to create weekly balance sheet for {target_date}: {reason}"
                )
            )
            return

        # Guard 2: Verify pos_driver_balances mirror is readable and non-empty
        try:
            mirror_count = PosDriverBalance.objects.count()
        except DatabaseError as exc:
            self.stderr.write(
                self.style.ERROR(
                    f"[ABORTED] pos_mirror.pos_driver_balances is unavailable: {exc}"
                )
            )
            return

        if mirror_count == 0:
            self.stderr.write(
                self.style.WARNING(
                    f"[ABORTED] pos_mirror.pos_driver_balances returned 0 rows for {target_date}. "
                    "Verify Bekman's sync before creating a weekly sheet."
                )
            )
            return

        if dry_run:
            exists = WeeklyBalanceSheet.objects.filter(week_date=target_date).exists()
            status_note = (
                "Sheet ALREADY EXISTS (would skip without overwriting)."
                if exists
                else f"Would create new WeeklyBalanceSheet with {mirror_count} rows."
            )
            self.stdout.write(f"[DRY-RUN] {target_date.isoformat()}: {status_note}")
            return

        sheet, created, message = create_weekly_balance_sheet(
            week_date=target_date,
            actor=None,
            is_auto=True,
        )
        if created:
            self.stdout.write(self.style.SUCCESS(f"[OK] {message}"))
        else:
            self.stdout.write(self.style.WARNING(f"[SKIPPED] {message}"))
