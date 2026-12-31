"""
Unified downstream mirror synchronization & cache pre-warming command.

Runs Bekman's `pos_mirror` -> `ops` downstream syncs off the HTTP GET critical path:
  1. C-Suite Medallion distributions (`sync_csuite_medallions_from_bekmans`)
  2. TIF WAV enrollments (`sync_tif_enrollments_from_bekmans`)
  3. Insurance Accidents (`sync_accidents_from_bekmans`)

Smart cache invalidation:
  - Only bumps affected cache namespaces when a downstream sync actually changed rows
    OR when `PosSyncHeartbeat.get_primary().last_success_at` advanced since the previous run
    (so live mirror updates to `pos_receipt_summaries`, `pos_medallions`, `pos_drivers`, etc.
    refresh derived caches cleanly without wiping caches on idle no-op runs).

Pre-warming (enabled by default; disable with `--no-warm`):
  - Warms hot C-Suite, Insurance, and TIF snapshots in the shared cross-worker cache so
    staff page clicks stay warm (<80 ms) instead of hitting cold 1.6s–1.9s recomputes.
"""

from __future__ import annotations

import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import DatabaseError

logger = logging.getLogger("fleet2.downstream")

from apps.core.cache_utils import (
    invalidate_crm_cache,
    invalidate_csuite_cache,
    invalidate_insurance_cache,
    invalidate_ops_dashboard_cache,
    invalidate_parts_audit_cache,
    invalidate_statements_cache,
    invalidate_tif_cache,
    invalidate_tolls_cache,
)

LAST_HEARTBEAT_CACHE_KEY = "fleet2:downstream:last_heartbeat_at"


def _read_current_heartbeat_iso() -> str:
    """Return ISO string of PosSyncHeartbeat.get_primary().last_success_at, or '' if unavailable."""
    try:
        from apps.pos_mirror.models import PosSyncHeartbeat

        hb = PosSyncHeartbeat.get_primary()
        if hb and hb.last_success_at:
            return hb.last_success_at.isoformat()
    except DatabaseError:
        pass
    except Exception:  # noqa: BLE001
        pass
    return ""


class Command(BaseCommand):
    help = (
        "Run downstream Bekman's mirror syncs (C-Suite medallions, TIF WAVs, "
        "Insurance accidents), bump shared caches on change or heartbeat advance, "
        "and pre-warm hot snapshots."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-emails",
            action="store_true",
            help="Suppress TIF application alert emails during WAV sync.",
        )
        parser.add_argument(
            "--warm",
            dest="warm",
            action="store_true",
            default=True,
            help="Pre-warm hot C-Suite, Insurance, and TIF caches after sync (default: enabled).",
        )
        parser.add_argument(
            "--no-warm",
            dest="warm",
            action="store_false",
            help="Skip cache pre-warming step.",
        )
        parser.add_argument(
            "--flush-caches",
            action="store_true",
            default=False,
            help="Unconditionally bump all shared versioned cache namespaces before pre-warming (use on code deploys).",
        )
        parser.add_argument(
            "--no-tlc-sync",
            action="store_true",
            default=False,
            help="Skip automated NYC Open Data TLC background check for CRM Contacts/Drivers.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="Run even when Operations Settings 'auto_sync_downstream_on_bekmans' is disabled.",
        )

    def _warm_hot_caches(self) -> tuple[int, int, list[str]]:
        """Pre-warm all hot shared caches in independent try/except blocks."""
        warmed = 0
        total = 0
        warm_errors: list[str] = []
        snap = None

        # 1. C-Suite master snapshot
        total += 1
        try:
            from apps.csuite.services import compute_csuite_snapshot

            snap = compute_csuite_snapshot()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_csuite_snapshot: {exc}")

        # 2. C-Suite weekly P&L series
        total += 1
        try:
            from apps.csuite.weekly_services import build_weekly_series

            build_weekly_series(snapshot=snap)
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_weekly_series: {exc}")

        # 3. C-Suite Fleet Medallions reconciliation matrix
        total += 1
        try:
            from apps.csuite.services import build_medallion_reconciliation_matrix

            build_medallion_reconciliation_matrix(snapshot=snap)
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_medallion_matrix: {exc}")

        # 4. Insurance Surcharges medallion board
        total += 1
        try:
            from apps.insurance.services import build_surcharge_medallion_board

            build_surcharge_medallion_board()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_surcharge_board: {exc}")

        # 5. Insurance Peter's Watch List
        total += 1
        try:
            from apps.insurance.services import build_peters_watch_list

            build_peters_watch_list()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_peters_list: {exc}")

        # 6. Insurance Financials summaries (Liability + WC)
        total += 1
        try:
            from apps.insurance.services import compute_liability_summary, compute_wc_summary

            compute_liability_summary()
            compute_wc_summary()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_insurance_finance: {exc}")

        # 7. TIF annual forecast
        total += 1
        try:
            from apps.tif.services import compute_tif_forecast

            compute_tif_forecast()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_tif_forecast: {exc}")

        # 8. Tolls scorecard summary
        total += 1
        try:
            from apps.tolls.services import get_tolls_ops_scorecard_summary

            get_tolls_ops_scorecard_summary()
            warmed += 1
        except Exception as exc:  # noqa: BLE001
            warm_errors.append(f"warm_tolls_scorecard: {exc}")

        return warmed, total, warm_errors

    def handle(self, *args, **options):
        started = time.monotonic()
        send_emails = not bool(options.get("no_emails"))
        should_warm = bool(options.get("warm", True))
        flush_caches = bool(options.get("flush_caches"))
        force_run = bool(options.get("force"))
        any_changed = False
        parts: list[str] = []
        errors: list[str] = []

        if not force_run and not flush_caches:
            from apps.core.models import OpsModuleSettings

            ops_vals = OpsModuleSettings.get_cached_values()
            if not ops_vals.get("auto_sync_downstream_on_bekmans", True):
                msg = (
                    "[SKIP] sync_mirror_downstream paused because "
                    "OpsModuleSettings.auto_sync_downstream_on_bekmans is OFF "
                    "(pass --force to override)."
                )
                logger.warning(msg)
                self.stdout.write(self.style.WARNING(msg))
                return

        # 0. Lock newly completed C-Suite weeks BEFORE updating medallion distributions
        try:
            from apps.csuite.weekly_services import lock_completed_csuite_weeks

            lock_res = lock_completed_csuite_weeks(require_curb=True)
            locked_cnt = len(lock_res.get("locked_weeks") or [])
            if locked_cnt > 0:
                parts.append(f"csuite_locked={locked_cnt}")
                invalidate_csuite_cache()
                any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"csuite_lock: {exc}")
            parts.append("csuite_lock=ERROR")

        # 0b. Automated C-Suite Weekly Executive & Driver Health Email (idempotent per week_end)
        if send_emails:
            try:
                from apps.csuite.email_services import run_scheduled_csuite_weekly_email

                email_res = run_scheduled_csuite_weekly_email()
                if email_res.get("status") == "SENT":
                    parts.append(f"csuite_email=sent(W{email_res.get('week_number')})")
                elif email_res.get("status") == "FAILED":
                    errors.append(f"csuite_email: {email_res.get('reason', 'failed')}")
                    parts.append("csuite_email=FAILED")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"csuite_email: {exc}")
                parts.append("csuite_email=ERROR")

            # 0c. Automated CRM Inventory & Upcoming Returns Summary Email (idempotent per Eastern date)
            try:
                from apps.crm.email_services import run_scheduled_crm_inventory_email

                crm_email_res = run_scheduled_crm_inventory_email()
                if crm_email_res.get("status") == "SENT":
                    parts.append(f"crm_inv_email=sent({crm_email_res.get('report_date')})")
                elif crm_email_res.get("status") == "FAILED":
                    errors.append(f"crm_inv_email: {crm_email_res.get('reason', 'failed')}")
                    parts.append("crm_inv_email=FAILED")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"crm_inv_email: {exc}")
                parts.append("crm_inv_email=ERROR")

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

        # 3. Insurance Accidents + Departed-Driver Surcharge Reasons cleanup
        try:
            from apps.insurance.services import (
                reconcile_departed_driver_surcharge_reasons,
                sync_accidents_from_bekmans,
            )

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

            sr_res = reconcile_departed_driver_surcharge_reasons()
            if not sr_res.get("skipped") and int(sr_res.get("ended_count", 0)) > 0:
                parts.append(f"surcharge_reasons=-{sr_res['ended_count']}")
                invalidate_insurance_cache()
                any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"accidents: {exc}")
            parts.append("accidents=ERROR")

        # 3b. Unassigned E-ZPass Tolls
        try:
            from apps.tolls.services import sync_unassigned_tolls_from_mirror

            toll_res = sync_unassigned_tolls_from_mirror()
            if toll_res.get("skipped"):
                parts.append(f"tolls=skipped({toll_res.get('reason', 'empty')})")
            else:
                toll_changed = (
                    int(toll_res.get("created_count", 0))
                    + int(toll_res.get("auto_resolved_count", 0))
                    + int(toll_res.get("reopened_count", 0))
                )
                parts.append(
                    f"tolls=+{toll_res.get('created_count', 0)}/auto={toll_res.get('auto_resolved_count', 0)}"
                )
                if toll_changed > 0:
                    invalidate_tolls_cache()
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tolls: {exc}")
            parts.append("tolls=ERROR")

        # 3c. Automated CRM TLC Status Refresh (24h stale check, bounded per run, skipped in pytest)
        if not options.get("no_tlc_sync") and not getattr(settings, "IS_TESTING", False):
            try:
                from apps.crm.services import sync_crm_tlc_statuses

                tlc_res = sync_crm_tlc_statuses(
                    batch_size=200,
                    max_batches_per_run=5,
                    workers=4,
                )
                if not tlc_res.get("skipped") and int(tlc_res.get("checked", 0)) > 0:
                    parts.append(
                        f"crm_tlc=checked:{tlc_res['checked']}(chg:{tlc_res['changed']})"
                    )
                    if int(tlc_res.get("changed", 0)) > 0:
                        invalidate_crm_cache()
                        any_changed = True
                if tlc_res.get("errors"):
                    errors.extend(f"crm_tlc: {e}" for e in tlc_res["errors"])
            except Exception as exc:  # noqa: BLE001
                errors.append(f"crm_tlc: {exc}")
                parts.append("crm_tlc=ERROR")

        # 3d. Closed-Loop CRM Auto-Win Reconciliation against Bekman's pos_mirror (<= 4 SQL reads)
        try:
            from apps.crm.lead_services import reconcile_crm_leads_against_pos_mirror

            win_res = reconcile_crm_leads_against_pos_mirror(lookback_days=45)
            auto_won_cnt = int(win_res.get("auto_won", 0))
            if auto_won_cnt > 0:
                parts.append(
                    f"crm_auto_won=+{auto_won_cnt}(opps:{win_res.get('opportunities_closed', 0)})"
                )
                any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"crm_auto_won: {exc}")
            parts.append("crm_auto_won=ERROR")

        # 3e. Parts Price Lookup Baselines, Reliable Price Drift & Credit-Memo Auto-Closer
        try:
            from apps.parts_audit.services import reconcile_parts_audit_exceptions

            pa_res = reconcile_parts_audit_exceptions()
            if pa_res.get("skipped"):
                parts.append(f"parts_audit=skipped({pa_res.get('reason', 'unavailable')[:40]})")
            else:
                pa_created = int(pa_res.get("created_count", 0))
                pa_updated = int(pa_res.get("updated_count", 0))
                pa_cleared = int(pa_res.get("cleared_count", 0))
                pa_closed = int(pa_res.get("credit_memos_closed", 0))
                pa_base = int(pa_res.get("baselines_refreshed", 0))
                parts.append(
                    f"parts_audit=+{pa_created}/~{pa_updated}/-{pa_cleared}/cm={pa_closed}/skus={pa_base}"
                )
                if pa_created > 0 or pa_updated > 0 or pa_cleared > 0 or pa_closed > 0:
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"parts_audit: {exc}")
            parts.append("parts_audit=ERROR")

        # 3f. Weekly Driver & Medallion Statements Reconciliation
        try:
            from apps.statements.services import reconcile_statements

            st_res = reconcile_statements(send_mismatch_alerts=send_emails)
            if st_res.get("skipped"):
                parts.append(f"statements=skipped({st_res.get('reason', 'unavailable')[:40]})")
            else:
                st_created = int(st_res.get("created", 0))
                st_updated = int(st_res.get("updated", 0))
                st_held = int(st_res.get("held", 0))
                parts.append(
                    f"statements=+{st_created}/~{st_updated}/held={st_held}"
                )
                if st_created > 0 or st_updated > 0:
                    any_changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"statements: {exc}")
            parts.append("statements=ERROR")

        # 4. Heartbeat-advance detection: bump caches if Bekman's sync advanced since last run
        current_hb_iso = _read_current_heartbeat_iso()
        prev_hb_iso = cache.get(LAST_HEARTBEAT_CACHE_KEY) or ""
        heartbeat_advanced = bool(current_hb_iso and prev_hb_iso and current_hb_iso != prev_hb_iso)
        if current_hb_iso and current_hb_iso != prev_hb_iso:
            try:
                cache.set(LAST_HEARTBEAT_CACHE_KEY, current_hb_iso, timeout=None)
            except Exception:  # noqa: BLE001
                pass

        if flush_caches or heartbeat_advanced:
            invalidate_csuite_cache()
            invalidate_insurance_cache()
            invalidate_tif_cache()
            invalidate_tolls_cache()
            invalidate_crm_cache()
            invalidate_parts_audit_cache()
            invalidate_statements_cache()
            invalidate_ops_dashboard_cache()
            if flush_caches:
                parts.append("caches=flushed")
            else:
                parts.append("heartbeat=advanced(caches_bumped)")
        elif any_changed:
            invalidate_ops_dashboard_cache()
            parts.append("caches=bumped")
        else:
            parts.append("caches=kept")

        # 5. Pre-warm hot snapshots so staff clicks stay fast
        if should_warm:
            warmed, total, warm_errors = self._warm_hot_caches()
            errors.extend(warm_errors)
            parts.append(f"warmed={warmed}/{total}")
        else:
            parts.append("warmed=skipped")

        elapsed = time.monotonic() - started
        status_tag = "[WARN]" if errors else "[OK]"
        summary = f"{status_tag} sync_mirror_downstream ({elapsed:.2f}s): " + " | ".join(parts)
        if errors:
            self.stderr.write(summary)
            for err in errors:
                self.stderr.write(f"  - {err}")
        else:
            self.stdout.write(summary)
