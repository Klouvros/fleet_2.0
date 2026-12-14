from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.csuite.curb_payments import sync_csuite_curb_payments


class Command(BaseCommand):
    help = "Sync daily Curb CC settlements (Get_Payments) and chargebacks (Get_Manual_Payments) for C-Suite Financials."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=14,
            help="Rolling days to fetch when --start/--end are not provided (default: 14).",
        )
        parser.add_argument(
            "--start",
            type=str,
            default=None,
            help="Optional start date YYYY-MM-DD.",
        )
        parser.add_argument(
            "--end",
            type=str,
            default=None,
            help="Optional end date YYYY-MM-DD.",
        )

    def handle(self, *args, **options):
        start_dt = None
        end_dt = None
        if options.get("start"):
            try:
                start_dt = date.fromisoformat(options["start"])
            except ValueError as exc:
                raise CommandError(f"Invalid --start date: {exc}") from exc
        if options.get("end"):
            try:
                end_dt = date.fromisoformat(options["end"])
            except ValueError as exc:
                raise CommandError(f"Invalid --end date: {exc}") from exc

        res = sync_csuite_curb_payments(
            days=options["days"],
            start_date=start_dt,
            end_date=end_dt,
            actor=None,
        )
        if res.get("skipped"):
            self.stdout.write(f"[SKIPPED] Curb payments sync skipped: {res.get('reason')}")
            return

        err_suffix = f" | errors={len(res['errors'])}" if res["errors"] else ""
        self.stdout.write(
            f"[OK] Curb payments sync ({res['start_date']}..{res['end_date']}): "
            f"settlements={res['settlements_synced']}, chargebacks={res['chargebacks_synced']}{err_suffix}"
        )
