from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.garage_check_in.importers import import_garage_check_in_workbook


class Command(BaseCommand):
    help = "Import historical Garage Check-In records from an Excel (.xlsx) workbook."

    def add_arguments(self, parser):
        parser.add_argument("xlsx_path", type=str, help="Path to the Garage Check IN .xlsx workbook")
        parser.add_argument(
            "--commit",
            action="store_true",
            help="Write imported records to the database (default is dry-run preview).",
        )

    def handle(self, *args, **options):
        xlsx_path = Path(options["xlsx_path"]).expanduser()
        if not xlsx_path.exists():
            raise CommandError(f"Workbook not found: {xlsx_path}")

        commit = bool(options["commit"])
        result = import_garage_check_in_workbook(xlsx_path, dry_run=not commit, actor=None)
        mode_label = "COMMIT" if commit else "DRY RUN"
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode_label}] Sheet='{result['sheet_name']}' | "
                f"rows={result['total_rows']} created={result['created']} "
                f"updated={result['updated']} skipped={result['skipped']} "
                f"warnings={result['warnings_total']}"
            )
        )
        for w in result["warnings"][:15]:
            self.stdout.write(self.style.WARNING(f"  - {w}"))
