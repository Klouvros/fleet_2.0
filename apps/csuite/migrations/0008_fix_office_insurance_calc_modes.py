"""Data migration separating Office/Overhead insurance from live Fleet/Driver links."""

from decimal import Decimal

from django.db import migrations


OFFICE_INSURANCE_KEYWORDS = (
    "office",
    "staff",
    "admin",
    "building",
    "general liability",
    "commercial",
    "garage",
)


def _is_office_insurance(account: str, category: str, description: str) -> bool:
    if (category or "").strip().lower() == "overhead":
        return True
    haystack = f"{account or ''} {description or ''}".strip().lower()
    return any(kw in haystack for kw in OFFICE_INSURANCE_KEYWORDS)


def _is_fleet_liability(account: str, category: str, description: str) -> bool:
    if _is_office_insurance(account, category, description):
        return False
    acct_lower = (account or "").strip().lower()
    return acct_lower == "insurance: liability" or (
        "insurance" in acct_lower and "liability" in acct_lower
    )


def _is_fleet_workers_comp(account: str, category: str, description: str) -> bool:
    if _is_office_insurance(account, category, description):
        return False
    acct_lower = (account or "").strip().lower()
    return acct_lower in (
        "insurance: workers comp",
        "insurance: workers' comp",
        "workers comp",
    ) or ("workers comp" in acct_lower and "insurance" in acct_lower)


def forwards_fix_office_insurance(apps, schema_editor):
    RecurringLineItem = apps.get_model("csuite", "RecurringLineItem")
    zero = Decimal("0.00")

    for item in RecurringLineItem.objects.all():
        if _is_office_insurance(item.account, item.category, item.description):
            if item.calc_mode in ("LINKED_LIABILITY_INSURANCE", "LINKED_WORKERS_COMP"):
                item.calc_mode = (
                    "FIXED_ANNUAL"
                    if Decimal(item.monthly_amount or zero) == zero
                    and Decimal(item.annual_amount or zero) != zero
                    else "FIXED_MONTHLY"
                )
                item.per_car_amount = Decimal("0.0000")
                item.save(update_fields=["calc_mode", "per_car_amount", "updated_at"])
        elif _is_fleet_liability(item.account, item.category, item.description):
            if item.calc_mode in ("FIXED_MONTHLY", "PER_CURRENT_CAR", "PER_RUNNING_CAR"):
                item.calc_mode = "LINKED_LIABILITY_INSURANCE"
                item.save(update_fields=["calc_mode", "updated_at"])
        elif _is_fleet_workers_comp(item.account, item.category, item.description):
            if item.calc_mode in ("FIXED_MONTHLY", "FIXED_ANNUAL"):
                item.calc_mode = "LINKED_WORKERS_COMP"
                item.save(update_fields=["calc_mode", "updated_at"])


def backwards_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("csuite", "0007_alter_recurringlineitem_calc_mode"),
    ]

    operations = [
        migrations.RunPython(forwards_fix_office_insurance, backwards_noop),
    ]
