from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.tif.importer import import_tif_workbook


class Command(BaseCommand):
    help = "Idempotently preload TIF Payments.xlsx ('Current Year' + optional '2025'/'Payments_Raw') into ops TIF tables."

    def add_arguments(self, parser):
        parser.add_argument(
            "workbook_path",
            type=str,
            help="Path to the TIF Payments.xlsx workbook.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and display summary counts without modifying the database.",
        )

    def handle(self, *args, **options):
        path = Path(options["workbook_path"]).expanduser()
        if not path.is_file():
            raise CommandError(f"Workbook file not found: {path}")

        dry_run = bool(options.get("dry_run"))
        try:
            res = import_tif_workbook(str(path), dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Failed importing workbook: {exc}") from exc

        c = res["counts"]
        prefix = "[DRY-RUN]" if dry_run else "[OK]"
        self.stdout.write(
            f"{prefix} TIF workbook: total={c['total_medallions']}, "
            f"active_or_pending={c['active_or_pending']}, owner_direct={c['owner_direct']}, "
            f"removed={c['removed']}, expired={c['expired']}, hack_ups_due={c['hack_ups_due']}, "
            f"hu_payments={c['hack_up_payments']}, ops_payments={c['operational_payments']}, "
            f"short_trips={c['short_trips_cells']}, merging_existing={c['merging_existing']}, "
            f"created_payments={res['created_payments']}."
        )
