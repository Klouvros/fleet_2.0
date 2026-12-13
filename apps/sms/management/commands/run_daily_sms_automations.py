from django.core.management.base import BaseCommand

from apps.sms.services import preview_daily_automations, run_daily_automations


class Command(BaseCommand):
    help = "Run automated daily JustCall SMS inspection & mile run reminders."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview matching drivers without sending SMS messages.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Run immediately regardless of daily_automation_enabled or daily_trigger_hour.",
        )

    def handle(self, *args, **options):
        if options.get("dry_run"):
            matches = preview_daily_automations()
            sendable = sum(
                1
                for m in matches
                if not m["already_sent"] and not m["is_opted_out"] and not m["missing_phone"]
            )
            self.stdout.write(
                f"[DRY-RUN] Daily SMS automations preview: matched={len(matches)}, "
                f"sendable={sendable}."
            )
            return

        res = run_daily_automations(force=bool(options.get("force")))
        if res.get("skipped"):
            self.stdout.write(
                f"[OK] Daily SMS automations SKIPPED: {res.get('reason', 'skipped')}."
            )
            return

        self.stdout.write(
            f"[OK] Daily SMS automations complete: matched={res['matched']}, "
            f"sent={res['sent']}, failed={res['failed']}, skipped={res['skipped_count']}."
        )
