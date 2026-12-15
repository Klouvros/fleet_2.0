from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.insurance.importers import preload_wc_workbook


class Command(BaseCommand):
    help = "Preload Workers Comp Policies.xlsx into Fleet 2.0 Insurance Financials."

    def add_arguments(self, parser):
        parser.add_argument("workbook_path", type=str, help="Path to Workers Comp Policies.xlsx")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview parsed counts and totals without writing to PostgreSQL.",
        )

    def handle(self, *args, **options):
        path = Path(options["workbook_path"])
        if not path.is_file():
            raise CommandError(f"Workbook not found: {path}")
        dry_run = bool(options["dry_run"])
        res = preload_wc_workbook(path, dry_run=dry_run)
        tag = "[DRY-RUN]" if dry_run else "[OK]"
        c = res["counts"]
        p = res["projected"]
        self.stdout.write(
            f"{tag} WC workbook: policies={c['wc_policies']}, "
            f"fleet_links={c['fleet_links']}, linked_meds={c['linked_medallions']}, "
            f"total_wc_annual=${p['total_wc_annual']}"
        )
