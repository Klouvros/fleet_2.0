from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.csuite.importer import import_csuite_workbook


class Command(BaseCommand):
    help = "Stream-import QML - CSUITE FINANCIALS.xlsx into C-Suite Financials (skips heavy Payments XML)."

    def add_arguments(self, parser):
        parser.add_argument("workbook_path", type=str, help="Path to the .xlsx workbook.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview parsed row counts and projected KPIs without modifying the database.",
        )

    def handle(self, *args, **options):
        path = Path(options["workbook_path"]).expanduser()
        if not path.is_file():
            raise CommandError(f"Workbook file not found: {path}")

        dry_run = bool(options.get("dry_run"))
        res = import_csuite_workbook(path, dry_run=dry_run, actor=None)
        counts = res["counts"]
        proj = res["projected_summary"]
        prefix = "[DRY-RUN]" if dry_run else "[OK]"

        self.stdout.write(
            f"{prefix} C-Suite workbook import: "
            f"med_loans={counts['medallion_loans']} (overrides={counts['medallion_loans_manual_override']}), "
            f"veh_loans={counts['vehicle_loans']}, sba_loans={counts['sba_loans']}, "
            f"distributions={counts['distributions']}, ownerships={counts['ownerships']}, "
            f"recurring_lines={counts['recurring_lines']} | "
            f"gross=${proj['gross_income_yearly']:,.2f}, "
            f"net_profit=${proj['current_net_profit']:,.2f}, "
            f"total_debt=${proj['total_debt_balance']:,.2f} | "
            f"skipped_sheets={len(res['skipped_sheets'])}"
        )
