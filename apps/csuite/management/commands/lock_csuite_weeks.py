from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.csuite.weekly_services import lock_completed_csuite_weeks, lock_week


class Command(BaseCommand):
    help = (
        "Lock completed C-Suite weeks into immutable WeeklyFinancialHistory & "
        "WeeklyMedallionPnlSnapshot records."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--week-end",
            type=str,
            default=None,
            help="Optional specific week_end date (YYYY-MM-DD) to lock.",
        )
        parser.add_argument(
            "--force-refresh",
            action="store_true",
            help="Re-compute and overwrite an already-locked week (requires --week-end).",
        )
        parser.add_argument(
            "--allow-missing-curb",
            action="store_true",
            help="Lock even if Curb settlement days are missing in the +2d window.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview eligible completed weeks without writing to Postgres.",
        )

    def handle(self, *args, **options):
        raw_we = (options.get("week_end") or "").strip()
        force_refresh = bool(options.get("force_refresh"))
        require_curb = not bool(options.get("allow_missing_curb"))
        dry_run = bool(options.get("dry_run"))

        if force_refresh and not raw_we:
            raise CommandError("--force-refresh requires --week-end YYYY-MM-DD.")

        if raw_we:
            try:
                we = date.fromisoformat(raw_we)
            except ValueError as exc:
                raise CommandError(f"Invalid --week-end date: {exc}") from exc

            if dry_run:
                self.stdout.write(
                    f"[DRY-RUN] Would {'re-lock' if force_refresh else 'lock'} week ending {we.isoformat()}."
                )
                return

            res = lock_week(
                we,
                actor=None,
                force_refresh=force_refresh,
                require_curb=require_curb,
            )
            if res.get("locked"):
                self.stdout.write(
                    self.style.SUCCESS(
                        f"[OK] Locked Week {res['week_number']} ({we.isoformat()}): "
                        f"meds={res['meds_paid_out']}, cash_flow=${res['cash_flow']:.2f}"
                    )
                )
            else:
                self.stdout.write(f"[SKIPPED] {we.isoformat()}: {res.get('reason')}")
            return

        res = lock_completed_csuite_weeks(require_curb=require_curb, dry_run=dry_run)
        if dry_run:
            cands = res.get("candidate_weeks") or []
            skipped = res.get("skipped_weeks") or []
            self.stdout.write(
                f"[DRY-RUN] Eligible completed weeks to lock: {len(cands)} "
                f"({', '.join(d.isoformat() for d in cands) or 'none'}); "
                f"skipped: {len(skipped)}"
            )
            return

        locked = res.get("locked_weeks") or []
        skipped = res.get("skipped_weeks") or []
        self.stdout.write(
            self.style.SUCCESS(
                f"[OK] Locked {len(locked)} completed week(s); skipped {len(skipped)}."
            )
        )
        for item in locked:
            self.stdout.write(
                f"  - Week {item['week_number']} ({item['week_end'].isoformat()}): "
                f"meds={item['meds_paid_out']}, cash_flow=${item['cash_flow']:.2f}"
            )
        for item in skipped:
            self.stdout.write(
                f"  - Skipped {item['week_end'].isoformat()}: {item['reason']}"
            )
