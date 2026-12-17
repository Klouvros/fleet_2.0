"""Backfill lock metadata and frozen executive/growth values on existing WeeklyFinancialHistory rows."""

from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations


def _q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def forwards_backfill_weekly_locks(apps, schema_editor):
    CsuiteSettings = apps.get_model("csuite", "CsuiteSettings")
    WeeklyFinancialHistory = apps.get_model("csuite", "WeeklyFinancialHistory")

    cfg = CsuiteSettings.objects.filter(pk=1).first()
    exec_payroll_annual = (
        Decimal(cfg.exec_payroll_annual)
        if cfg is not None and cfg.exec_payroll_annual is not None
        else Decimal("738400.00")
    )
    default_meds_1yr = (
        int(cfg.medallions_1_year_ago)
        if cfg is not None and cfg.medallions_1_year_ago
        else 550
    )
    target_growth_pct = (
        Decimal(cfg.target_growth_rate_pct)
        if cfg is not None and cfg.target_growth_rate_pct is not None
        else Decimal("10.000")
    )
    exec_payroll_wk = _q2(exec_payroll_annual / Decimal("52"))

    rows = list(WeeklyFinancialHistory.objects.all().order_by("week_end"))
    by_week_end = {}

    for row in rows:
        cur_meds = int(row.current_medallions or row.meds_paid_out or 0)
        by_week_end[row.week_end] = cur_meds

        changed_fields = []

        if row.exec_distributions is None:
            subtotal_no_exec = _q2(
                Decimal(row.curb_net or 0)
                + Decimal(row.other_income or 0)
                + Decimal(row.reimbursements or 0)
                + Decimal(row.ez_pass or 0)
                + Decimal(row.tickets or 0)
                + Decimal(row.medallion_expenses or 0)
                + Decimal(row.overhead or 0)
                + Decimal(row.loans or 0)
                + Decimal(row.self_insurance or 0)
                + Decimal(row.insider_lease_payments or 0)
            )
            inferred = _q2(Decimal(row.cash_flow or 0) - subtotal_no_exec)
            row.exec_distributions = (
                inferred if abs(inferred) > Decimal("1.00") else Decimal("0.00")
            )
            changed_fields.append("exec_distributions")

        if row.exec_payroll_weekly is None:
            row.exec_payroll_weekly = exec_payroll_wk
            changed_fields.append("exec_payroll_weekly")

        if not row.is_locked:
            row.is_locked = True
            changed_fields.append("is_locked")

        if not row.report_snapshot_json:
            target_1yr = row.week_end - timedelta(days=364)
            meds_1yr = None
            for offset in (0, -1, 1, -2, 2, -3, 3, -4, 4):
                cand = by_week_end.get(target_1yr + timedelta(days=offset))
                if cand is not None:
                    meds_1yr = cand
                    break
            if meds_1yr is None:
                meds_1yr = default_meds_1yr
            cars_target = int(
                round(float(Decimal(cur_meds) * (Decimal("1") + (target_growth_pct / Decimal("100")))))
            )
            row.report_snapshot_json = {
                "growth_panel": {
                    "medallions_1_year_ago": int(meds_1yr),
                    "current_medallions": int(cur_meds),
                    "target_growth_pct": str(target_growth_pct),
                    "cars_target": cars_target,
                }
            }
            changed_fields.append("report_snapshot_json")

        if changed_fields:
            row.save(update_fields=changed_fields)


def backwards_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("csuite", "0009_weekly_snapshot_locking"),
    ]

    operations = [
        migrations.RunPython(forwards_backfill_weekly_locks, backwards_noop),
    ]
