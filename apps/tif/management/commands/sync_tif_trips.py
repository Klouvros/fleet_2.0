from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from apps.core.time_utils import eastern_today
from apps.tif.services import (
    parse_quarter_code,
    quarter_date_bounds,
    safe_sync_tif_enrollments_from_bekmans,
    sync_tif_trips,
)


class Command(BaseCommand):
    help = "Sync per-medallion Curb GET_TRIPS_LOG11 daily trip counts for TIF WAV enrollments and roll up quarter statuses."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=3,
            help="Number of trailing Eastern calendar days to sync (default: 3).",
        )
        parser.add_argument(
            "--quarter",
            type=str,
            default="",
            help="Full-quarter backfill code (e.g. 2026Q4). Overrides --days.",
        )
        parser.add_argument(
            "--medallion",
            type=str,
            default="",
            help="Optional single medallion number to sync.",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=4,
            help="Concurrent Curb API worker threads (default: 4).",
        )

    def handle(self, *args, **options):
        safe_sync_tif_enrollments_from_bekmans()
        today_ny = eastern_today()
        quarter_code = (options.get("quarter") or "").strip()
        if quarter_code:
            try:
                yr, q = parse_quarter_code(quarter_code)
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
            date_from, q_end = quarter_date_bounds(yr, q)
            date_to = min(q_end, today_ny)
            if date_to < date_from:
                self.stdout.write(
                    f"[SKIPPED] Quarter {quarter_code} starts in the future ({date_from.isoformat()})."
                )
                return
            scope_label = f"quarter={yr}Q{q}"
        else:
            days = max(1, int(options.get("days") or 3))
            date_from = today_ny - timedelta(days=days - 1)
            date_to = today_ny
            scope_label = f"days={days}"

        med = (options.get("medallion") or "").strip().upper()
        meds = [med] if med else None
        workers = max(1, int(options.get("workers") or 4))

        res = sync_tif_trips(
            date_from=date_from,
            date_to=date_to,
            medallions=meds,
            max_workers=workers,
        )
        if res.get("skipped"):
            self.stdout.write(f"[SKIPPED] {res.get('reason')}")
            return

        rollup = res.get("rollup") or {}
        self.stdout.write(
            f"[OK] TIF trips sync ({scope_label}, {date_from.isoformat()}..{date_to.isoformat()}): "
            f"medallions={res['medallions_checked']}, days_upserted={res['days_upserted']}, "
            f"quarters_updated={rollup.get('quarters_updated', 0)}, "
            f"short={rollup.get('marked_short', 0)}, missing={rollup.get('marked_missing', 0)}, "
            f"errors={len(res['errors'])}."
        )
