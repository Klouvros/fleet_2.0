from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.crm.services import sync_crm_tlc_statuses


class Command(BaseCommand):
    help = (
        "Batch-verify CRM Contacts, PosDrivers, and Opportunities hack licenses "
        "against NYC Open Data TLC Active Drivers (jb3k-j3gp)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-verify all directory hack licenses regardless of last checked timestamp.",
        )
        parser.add_argument(
            "--stale-hours",
            type=int,
            default=24,
            help="Re-check records older than this many hours (default: 24).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="Hack licenses per Socrata $where request (default: 200, max: 250).",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=4,
            help="Concurrent HTTP batch workers (default: 4, max: 6).",
        )
        parser.add_argument(
            "--max-batches",
            type=int,
            default=50,
            help="Maximum batches per run (0 = unlimited, default: 50).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report pending/stale counts without querying NYC Open Data.",
        )

    def handle(self, *args, **options):
        def _on_progress(batch_idx, total_batches, checked, active, expired, not_found, wave_s):
            self.stdout.write(
                f"  [batch {batch_idx}/{total_batches}] checked={checked} "
                f"(active={active} expired={expired} not_found={not_found}) {wave_s:.2f}s"
            )
            self.stdout.flush()

        res = sync_crm_tlc_statuses(
            stale_hours=int(options.get("stale_hours") or 24),
            batch_size=int(options.get("batch_size") or 200),
            max_batches_per_run=int(options.get("max_batches") or 0),
            workers=int(options.get("workers") or 4),
            force=bool(options.get("force")),
            dry_run=bool(options.get("dry_run")),
            progress_callback=None if options.get("dry_run") else _on_progress,
        )
        if res.get("skipped"):
            self.stdout.write(f"[SKIPPED] {res.get('reason', 'Skipped')}")
            return
        if options.get("dry_run"):
            self.stdout.write(
                f"[DRY-RUN] total={res['total_hacks']} stale={res['stale_count']} "
                f"batches={res['batches_planned']}"
            )
            return

        msg = (
            f"checked={res['checked']} active={res['active']} expired={res['expired']} "
            f"not_found={res['not_found']} changed={res['changed']} remaining={res['remaining']}"
        )
        if res.get("errors"):
            self.stderr.write(f"[WARN] sync_crm_tlc_statuses: {msg}")
            for err in res["errors"]:
                self.stderr.write(f"  - {err}")
        else:
            self.stdout.write(self.style.SUCCESS(f"[OK] sync_crm_tlc_statuses: {msg}"))
