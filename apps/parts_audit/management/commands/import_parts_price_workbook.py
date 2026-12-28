from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.parts_audit.importers import preload_parts_price_workbook


class Command(BaseCommand):
    help = "Preload Parts & Price.xlsx (MECHANICAL and BODY PARTS) into Fleet 2.0 Parts Audit."

    def add_arguments(self, parser):
        parser.add_argument("workbook_path", type=str, help="Path to Parts & Price.xlsx")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview parsed catalog items and vendor quotes without writing to PostgreSQL.",
        )

    def handle(self, *args, **options):
        path = Path(options["workbook_path"])
        if not path.is_file():
            raise CommandError(f"Workbook not found: {path}")
        dry_run = bool(options["dry_run"])
        res = preload_parts_price_workbook(path, dry_run=dry_run)
        tag = "[DRY-RUN]" if dry_run else "[OK]"
        c = res["counts"]
        self.stdout.write(
            f"{tag} Parts & Price workbook: sheets={c['sheets_parsed']}, "
            f"rows={c['rows_scanned']} (skipped={c['rows_skipped']}, dup_renamed={c['duplicates_disambiguated']}), "
            f"catalog=+{c['catalog_created']}/existing={c['catalog_existing']}, "
            f"quotes=+{c['quotes_created']}/archived={c['quotes_archived']}/unchanged={c['quotes_unchanged']}, "
            f"ignored_blank_or_zero={c['blank_or_zero_cells_ignored']}"
        )
