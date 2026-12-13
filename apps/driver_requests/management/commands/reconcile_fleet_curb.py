from django.core.management.base import BaseCommand

from apps.driver_requests.models import CurbFleetSyncRun
from apps.driver_requests.services import reconcile_fleet_curb


class Command(BaseCommand):
    help = (
        "Run fleet-wide Curb vs. Bekman's Rate Card driver reconciliation "
        "against Taxitronic Read_CabDrivers."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--workers",
            type=int,
            default=6,
            help="Number of concurrent Curb SOAP workers (default: 6).",
        )
        parser.add_argument(
            "--mismatches-only",
            action="store_true",
            help="Re-check only medallions currently in MISMATCH or CURB_ERROR status.",
        )
        parser.add_argument(
            "--medallion",
            type=str,
            default="",
            help="Optional single medallion number to check (e.g. 8B71).",
        )

    def handle(self, *args, **options):
        workers = max(1, int(options.get("workers") or 6))
        medallion = (options.get("medallion") or "").strip().upper()
        mismatches_only = bool(options.get("mismatches_only"))

        if medallion:
            res = reconcile_fleet_curb(
                medallions=[medallion],
                run_scope=CurbFleetSyncRun.RunScope.SINGLE,
                max_workers=1,
            )
        elif mismatches_only:
            res = reconcile_fleet_curb(
                run_scope=CurbFleetSyncRun.RunScope.MISMATCHES,
                max_workers=workers,
            )
        else:
            res = reconcile_fleet_curb(
                run_scope=CurbFleetSyncRun.RunScope.FULL,
                max_workers=workers,
            )

        if res.get("skipped"):
            self.stdout.write(
                f"[OK] Curb fleet reconciliation SKIPPED: scope={res['scope']}, "
                f"reason={res.get('reason', 'skipped')}, "
                f"checked=0, matched=0, mismatches=0, errors=0, "
                f"duration_seconds={res.get('duration_seconds', 0.0):.2f}."
            )
            return

        self.stdout.write(
            f"[OK] Curb fleet reconciliation complete: scope={res['scope']}, "
            f"checked={res['checked']}, matched={res['matched']}, "
            f"mismatches={res['mismatches']}, errors={res['errors']}, "
            f"duration_seconds={res['duration_seconds']:.2f}."
        )
