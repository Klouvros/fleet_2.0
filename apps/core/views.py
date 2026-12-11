from collections import Counter
from datetime import timedelta

from django.db import DatabaseError, connection
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.contracts.permissions import user_can_write_contracts
from apps.contracts.services import get_bekmans_roster_audit
from apps.core.permissions import staff_required
from apps.pos_mirror.models import PosMedallion, PosOwner


@require_GET
def healthz(request):
    """Unauthenticated liveness/readiness check verifying PostgreSQL connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "error"}, status=503)
    return JsonResponse({"status": "ok"}, status=200)


@staff_required
@require_GET
def ops_dashboard(request):
    today = timezone.localdate()
    window_60 = today + timedelta(days=60)

    medallion_counts_by_owner = Counter(
        PosMedallion.objects.active().values_list("owner_id", flat=True)
    )
    active_medallions_count = sum(medallion_counts_by_owner.values())

    active_owners = list(PosOwner.objects.with_active_medallions())
    active_owners_count = len(active_owners)

    exempt_owner_ids = set(
        OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
    )
    exempt_active_owners_count = sum(
        1 for o in active_owners if o.owner_id in exempt_owner_ids
    )
    active_non_exempt_owners = [
        o for o in active_owners if o.owner_id not in exempt_owner_ids
    ]
    active_non_exempt_ids = {o.owner_id for o in active_non_exempt_owners}

    executed_contracts_qs = OwnerContract.objects.filter(
        status=OwnerContract.Status.EXECUTED
    )
    expired_contracts_qs = OwnerContract.objects.filter(
        status=OwnerContract.Status.EXPIRED
    )

    executed_owner_ids = set(
        executed_contracts_qs.values_list("pos_owner_id", flat=True)
    )
    covered_owner_ids = executed_owner_ids | set(
        expired_contracts_qs.values_list("pos_owner_id", flat=True)
    )

    # 1. Contract Coverage (active non-exempt owners covered by an EXECUTED contract)
    coverage_covered = len(active_non_exempt_ids & executed_owner_ids)
    coverage_total = len(active_non_exempt_ids)
    coverage_pct = round((coverage_covered / coverage_total) * 100) if coverage_total else 0

    # 2. Missing Contracts (active non-exempt owners without EXECUTED or EXPIRED, sorted by active meds DESC)
    missing_owners_all = [
        {
            "owner": owner,
            "active_medallion_count": medallion_counts_by_owner.get(owner.owner_id, 0),
        }
        for owner in active_non_exempt_owners
        if owner.owner_id not in covered_owner_ids
    ]
    missing_owners_all.sort(
        key=lambda row: (
            -row["active_medallion_count"],
            (row["owner"].owner_name or "").lower(),
        )
    )
    missing_contracts_count = len(missing_owners_all)
    missing_owners_top = missing_owners_all[:8]

    # 3. Expired / Past Notice Cutoff (EXPIRED + EXECUTED non-auto-renewing past cutoff)
    expired_or_past_cutoff_count = (
        expired_contracts_qs.count()
        + executed_contracts_qs.filter(
            auto_renew=False,
            notice_cutoff_date__lt=today,
        ).count()
    )

    # 4. Coming Due (Next 60 Days): EXECUTED contracts with notice_cutoff_date or expiration_date in [today, today+60]
    coming_due_60d_count = executed_contracts_qs.filter(
        Q(notice_cutoff_date__gte=today, notice_cutoff_date__lte=window_60)
        | Q(expiration_date__gte=today, expiration_date__lte=window_60)
    ).count()

    # Left Action Card: EXPIRED first, then EXECUTED with cutoff or expiration <= today + 60 days
    attention_contracts_all = list(
        OwnerContract.objects.filter(
            Q(status=OwnerContract.Status.EXPIRED)
            | Q(
                status=OwnerContract.Status.EXECUTED,
                notice_cutoff_date__lte=window_60,
            )
            | Q(
                status=OwnerContract.Status.EXECUTED,
                expiration_date__lte=window_60,
            )
        )
    )
    attention_contracts_all.sort(
        key=lambda c: (
            0 if c.status == OwnerContract.Status.EXPIRED else 1,
            c.notice_cutoff_date,
            c.expiration_date,
            (c.counterparty_name or "").lower(),
        )
    )
    attention_contracts_total = len(attention_contracts_all)
    attention_top_slice = attention_contracts_all[:8]

    attention_owner_ids = {c.pos_owner_id for c in attention_top_slice}
    pos_owners_by_id = {
        o.owner_id: o
        for o in PosOwner.objects.filter(owner_id__in=attention_owner_ids)
    }

    attention_contracts_top = []
    for contract in attention_top_slice:
        pos_owner = pos_owners_by_id.get(contract.pos_owner_id)
        days_left = (contract.notice_cutoff_date - today).days

        if contract.status == OwnerContract.Status.EXPIRED:
            badge_label = "Expired"
            badge_tone = "red"
        elif contract.is_in_auto_renew_window:
            badge_label = "Auto-Renewing"
            badge_tone = "blue"
        elif days_left < 0:
            badge_label = f"Past Cutoff ({abs(days_left)}d)"
            badge_tone = "red"
        elif days_left == 0:
            badge_label = "Due Today"
            badge_tone = "red"
        else:
            badge_label = f"Due in {days_left}d"
            badge_tone = "red" if days_left <= 14 else "amber"

        attention_contracts_top.append(
            {
                "contract": contract,
                "active_medallion_count": medallion_counts_by_owner.get(
                    contract.pos_owner_id, 0
                ),
                "badge_label": badge_label,
                "badge_tone": badge_tone,
                "pos_owner_inactive": bool(pos_owner and not pos_owner.is_active),
            }
        )

    scorecard = {
        "coverage_covered": coverage_covered,
        "coverage_total": coverage_total,
        "coverage_pct": coverage_pct,
        "missing_contracts_count": missing_contracts_count,
        "expired_or_past_cutoff_count": expired_or_past_cutoff_count,
        "coming_due_60d_count": coming_due_60d_count,
        "active_medallions_count": active_medallions_count,
        "active_owners_count": active_owners_count,
        "exempt_active_owners_count": exempt_active_owners_count,
    }

    roster_audit = get_bekmans_roster_audit()

    context = {
        "scorecard": scorecard,
        "roster_audit": roster_audit,
        "roster_health": roster_audit["counts"],
        "attention_contracts_top": attention_contracts_top,
        "attention_contracts_total": attention_contracts_total,
        "missing_owners_top": missing_owners_top,
        "missing_contracts_count": missing_contracts_count,
        "can_write": user_can_write_contracts(request.user),
        "active_medallions_count": active_medallions_count,
        "active_owners_count": active_owners_count,
    }
    return render(request, "ops/dashboard.html", context)
