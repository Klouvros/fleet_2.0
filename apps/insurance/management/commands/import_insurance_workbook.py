from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.insurance.importers import preload_insurance_workbook


class Command(BaseCommand):
    help = "Preload Insurance.xlsx into Fleet 2.0 Insurance Financials & Surcharges."

    def add_arguments(self, parser):
        parser.add_argument("workbook_path", type=str, help="Path to Insurance.xlsx")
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
        res = preload_insurance_workbook(path, dry_run=dry_run)
        tag = "[DRY-RUN]" if dry_run else "[OK]"
        c = res["counts"]
        p = res["projected"]
        self.stdout.write(
            f"{tag} Insurance workbook: policies={c['liability_policies']}, "
            f"links={c['medallion_links']}, wc_due={c['wc_due_items']}, "
            f"surcharges={c['surcharges']}, ddc={c['ddc_items']}, "
            f"not_approved={c['not_approved_drivers']}, accidents={c['accidents']}, "
            f"peters_list={c['peters_watch_list']}, total_annual=${p['total_annual_premium']}, "
            f"net_per_car_mo=${p['monthly_net_per_car']}"
        )
