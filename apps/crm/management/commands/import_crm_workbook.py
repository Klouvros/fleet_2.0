"""CLI preloader for `QML CRM.xlsx` (streaming, idempotent, low-RAM)."""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.crm.importers import import_crm_workbook


class Command(BaseCommand):
    help = "Stream-import QML CRM.xlsx (Opportunities, Cases, Insurance, Contacts) idempotently."

    def add_arguments(self, parser):
        parser.add_argument("xlsx_path", type=str, help="Path to QML CRM.xlsx workbook.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview import counts without committing to PostgreSQL.",
        )

    def handle(self, *args, **options):
        path = Path(options["xlsx_path"]).expanduser()
        if not path.is_file():
            raise CommandError(f"Workbook file not found: {path}")

        dry_run = bool(options.get("dry_run"))
        res = import_crm_workbook(str(path), dry_run=dry_run)
        mode_tag = "[DRY-RUN]" if dry_run else "[OK]"
        self.stdout.write(
            f"{mode_tag} CRM Workbook Import: "
            f"opps=+{res['opportunities_created']}/~{res['opportunities_updated']} | "
            f"cases=+{res['cases_created']}/~{res['cases_updated']} | "
            f"ins_backfill=opps:{res['insurance_opps_backfilled']},cases:{res['insurance_cases_backfilled']} | "
            f"contacts=+{res['contacts_imported']} (skipped={res['contacts_skipped_redundant']}) | "
            f"skipped_sheets={len(res['sheets_skipped'])}"
        )
