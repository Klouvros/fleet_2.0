"""Management command to sync pos_mirror.pos_accidents into ops.insurance_accidentrecord."""

from django.core.management.base import BaseCommand

from apps.insurance.services import sync_accidents_from_bekmans


class Command(BaseCommand):
    help = "Idempotently sync Bekman's pos_mirror.pos_accidents into Insurance AccidentRecord rows."

    def handle(self, *args, **options):
        res = sync_accidents_from_bekmans(write_audit=True)
        if res.get("skipped"):
            self.stdout.write(
                self.style.WARNING(
                    f"[SKIPPED] Bekman's accidents sync skipped ({res.get('reason', 'empty mirror')})."
                )
            )
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"[OK] Synced {res['pos_total']} Bekman's accidents: "
                f"created={res['created']}, upgraded={res['upgraded']}, "
                f"updated={res['updated']}, unchanged={res['unchanged']}."
            )
        )
