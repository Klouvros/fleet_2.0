"""
Unified downstream mirror synchronization command.

Runs Bekman's `pos_mirror` -> `ops` downstream syncs off the HTTP GET critical path:
  1. C-Suite Medallion distributions (`sync_csuite_medallions_from_bekmans`)
  2. TIF WAV enrollments (`sync_tif_enrollments_from_bekmans`)
  3. Insurance Accidents (`sync_accidents_from_bekmans`)

Each step executes inside an independent try/except block so one failure never blocks
the others, and bumps the relevant shared cache namespaces whenever records change.
"""

from __future__ import annotations

import time

from django.core.management.base import BaseCommand

from apps.core.cache_utils import (
    invalidate_csuite_cache,
    invalidate_insurance_cache,
    invalidate_ops_dashboard_cache,
    invalidate_tif_cache,
)


class Command(BaseCommand):
    help = (
        "Run downstream Bekman's mirror syncs (C-Suite medallions, TIF WAVs, "
        "Insurance accidents) and bump shared caches on change."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-emails",
            action="store_true",
            help="Suppress TIF application alert emails during WAV sync.",
        )

    def handle(self, *args, **options):
        started = time.monotonic()
        send_emails = not bool(options.get("no_emails"))
        any_changed = False
        parts: list[str] = []
        errors: list[str] = []

        # 1. C-Suite Medallions
        try:
            from apps.csuite.services import sync_csuite_medallions_from_bekmans

            c_res = sync_csuite_medallions_from_bekmans()
            if c_res.get("skipped"):
                parts.append(f"csuite=skipped({c_res.get('reason', 'empty')})")
            else:
                c_changed = (
                    int(c_res.get("created_count", 0))
                    + int(c_res.get("reactivated_count", 0))
                    + int(c_res.get("deactivated_count", 0))
                    + int(c_res.get("updated_count", 0))
                )
                parts.append(
                    f"csuite=+{c_res.get('created_count', 0)}/~{c_res.get('updated_count', 0)}"
                    f"/-{c_res.get('deactivated_count', 0)}"
                )
                if c_changed > 0:
                    invalidate_csuite_cache()
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"csuite: {exc}")
            parts.append("csuite=ERROR")

        # 2. TIF WAV Enrollments
        try:
            from apps.tif.services import sync_tif_enrollments_from_bekmans

            t_res = sync_tif_enrollments_from_bekmans(send_emails=send_emails)
            if t_res.get("skipped"):
                parts.append(f"tif=skipped({t_res.get('reason', 'empty')})")
            else:
                t_changed = (
                    int(t_res.get("created_count", 0))
                    + int(t_res.get("rehack_count", 0))
                    + int(t_res.get("removed_count", 0))
                    + int(t_res.get("updated_count", 0))
                )
                parts.append(
                    f"tif=+{t_res.get('created_count', 0)}/~{t_res.get('updated_count', 0)}"
                    f"/-{t_res.get('removed_count', 0)}"
                )
                if t_changed > 0:
                    invalidate_tif_cache()
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tif: {exc}")
            parts.append("tif=ERROR")

        # 3. Insurance Accidents
        try:
            from apps.insurance.services import sync_accidents_from_bekmans

            a_res = sync_accidents_from_bekmans(write_audit=False)
            if a_res.get("skipped"):
                parts.append(f"accidents=skipped({a_res.get('reason', 'empty')})")
            else:
                a_changed = (
                    int(a_res.get("created", 0))
                    + int(a_res.get("upgraded", 0))
                    + int(a_res.get("updated", 0))
                )
                parts.append(
                    f"accidents=+{a_res.get('created', 0)}/^{a_res.get('upgraded', 0)}"
                    f"/~{a_res.get('updated', 0)}"
                )
                if a_changed > 0:
                    invalidate_insurance_cache()
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"accidents: {exc}")
            parts.append("accidents=ERROR")

        if any_changed:
            invalidate_ops_dashboard_cache()

        elapsed = time.monotonic() - started
        summary = f"[OK] sync_mirror_downstream completed in {elapsed:.2f}s: " + ", ".join(parts)
        if errors:
            self.stderr.write(self.style.ERROR(f"{summary} | errors={'; '.join(errors)}"))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
