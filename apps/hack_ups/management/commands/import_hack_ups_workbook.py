from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.hack_ups.importers import import_hack_ups_workbook


class Command(BaseCommand):
    help = "Streamingly preload Hack Ups from Hack Ups.xlsx (sheet 'TLC Appts Live')."

    def add_arguments(self, parser):
        parser.add_argument("path", type=str, help="Path to Hack Ups.xlsx workbook.")
        parser.add_argument(
            "--include-sep",
            action="store_true",
            help="Include non-QML agents (such as SEP rows) in addition to QML.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview row counts without committing database changes.",
        )

    def handle(self, *args, **options):
        wb_path = Path(options["path"])
        if not wb_path.is_file():
            raise CommandError(f"Workbook not found: {wb_path}")

        res = import_hack_ups_workbook(
            wb_path,
            include_all_agents=bool(options["include_sep"]),
            dry_run=bool(options["dry_run"]),
        )
        mode = "DRY-RUN" if res["dry_run"] else "COMMITTED"
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode}] {res['sheet']}: matched={res['matched_rows']} "
                f"(active={res['active_rows']}, completed={res['completed_rows']}), "
                f"created={res['created']}, updated={res['updated']}, unchanged={res['unchanged']}, "
                f"skipped_blank={res['skipped_blank_med']}, skipped_other_agents={res['skipped_other_agents']}."
            )
        )
