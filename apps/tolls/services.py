"""Service layer for syncing, matching, summarizing, and reconciling unassigned tolls."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import DatabaseError, transaction
from django.db.models import Count, Max, Min, Q, Sum
from django.utils import timezone

from apps.core.cache_utils import (
    CACHE_NS_OPS_DASHBOARD,
    CACHE_NS_TOLLS,
    cached_call,
    invalidate_tolls_cache,
)
from apps.core.time_utils import eastern_today
from apps.pos_mirror.models import PosMedallion, PosSyncHeartbeat, PosUnassignedToll
from apps.tolls.models import TollReconciliation, TollSettings

ZERO = Decimal("0.00")

OPEN_TOLL_STATUSES = (
    TollReconciliation.Status.UNRESOLVED,
    TollReconciliation.Status.IN_REVIEW,
)
RESOLVED_TOLL_STATUSES = (
    TollReconciliation.Status.RESOLVED_BEKMANS,
    TollReconciliation.Status.COMPANY_EXPENSE,
    TollReconciliation.Status.DISPUTED,
)


def _normalize_tag_variants(raw_tag: str) -> tuple[str, ...]:
    cleaned = (raw_tag or "").strip().upper()
    if not cleaned:
        return ()
    stripped = cleaned.lstrip("0")
    if stripped and stripped != cleaned:
        return (cleaned, stripped)
    return (cleaned,)


def _build_medallion_lookup_maps() -> tuple[dict[str, str], set[str]]:
    """
    Build normalized lookup structures from `pos_mirror.pos_medallions` in 1 query:
    - `by_tag`: maps exact / zero-trimmed `ezpass_num` -> `medallion_no`
    - `known_medallions`: uppercase medallion numbers (prefers ACTIVE medallions first)
    """
    by_tag: dict[str, str] = {}
    known_medallions: set[str] = set()
    try:
        rows = list(
            PosMedallion.objects.values_list("medallion_no", "ezpass_num", "status", "status_id")
        )
    except DatabaseError:
        return by_tag, known_medallions

    # Sort inactive first so ACTIVE overwrites on duplicate tag mappings
    rows.sort(
        key=lambda r: 1
        if (r[3] == 0 or (r[2] or "").strip().upper() == "ACTIVE")
        else 0
    )
    for med_raw, ez_raw, _, _ in rows:
        med = (med_raw or "").strip().upper()
        if not med:
            continue
        known_medallions.add(med)
        for variant in _normalize_tag_variants(ez_raw or ""):
            by_tag[variant] = med
    return by_tag, known_medallions


def _resolve_suggested_medallion(
    tag: str,
    tag_note: str,
    by_tag: dict[str, str],
    known_medallions: set[str],
) -> str:
    note_upper = (tag_note or "").strip().upper()
    if note_upper and note_upper in known_medallions:
        return note_upper
    for variant in _normalize_tag_variants(tag):
        if variant in by_tag:
            return by_tag[variant]
    return ""


def sync_unassigned_tolls_from_mirror() -> dict:
    """
    Sync `pos_mirror.pos_unassigned_tolls` -> `ops.toll_reconciliations` within
    `TollSettings.lookback_days`.
    - Creates newly seen unassigned tolls as `UNRESOLVED`.
    - Updates `tag_note`, `suggested_medallion`, and `last_seen_in_mirror_at` on existing rows.
    - Re-opens `RESOLVED_BEKMANS` rows if Bekman's reverts `assigndate` back to NULL.
    - Auto-resolves open rows (`UNRESOLVED` / `IN_REVIEW`) within the lookback window to
      `RESOLVED_BEKMANS` once they disappear from the mirror after a valid POS sync.
    """
    cfg = TollSettings.get_solo()
    lookback_days = max(1, int(cfg.lookback_days or 30))
    cutoff_date = eastern_today() - timedelta(days=lookback_days)
    now = timezone.now()

    try:
        mirror_rows = list(
            PosUnassignedToll.objects.filter(
                post_date__gte=cutoff_date,
                toll_amount__gt=ZERO,
            ).order_by("-tran_datetime", "tag")
        )
        hb = PosSyncHeartbeat.get_primary()
    except DatabaseError:
        return {
            "skipped": True,
            "reason": "table_missing",
            "lookback_days": lookback_days,
            "created_count": 0,
            "updated_count": 0,
            "auto_resolved_count": 0,
            "reopened_count": 0,
        }

    # Empty-mirror guard: skip auto-resolving if Bekman's has never synced or has zero mirror rows
    # when heartbeat is absent (prevents wiping open queues in fresh/uninitialized environments).
    has_live_mirror = bool(mirror_rows) or bool(hb and hb.last_success_at)
    if not has_live_mirror and not TollReconciliation.objects.exists():
        return {
            "skipped": True,
            "reason": "mirror_empty",
            "lookback_days": lookback_days,
            "created_count": 0,
            "updated_count": 0,
            "auto_resolved_count": 0,
            "reopened_count": 0,
        }

    by_tag, known_medallions = _build_medallion_lookup_maps()
    mirror_by_key = {m.toll_key: m for m in mirror_rows}

    existing_in_mirror = {
        rec.toll_key: rec
        for rec in TollReconciliation.objects.filter(toll_key__in=mirror_by_key.keys())
    }

    to_create: list[TollReconciliation] = []
    to_update: list[TollReconciliation] = []
    reopened_count = 0

    for key, m in mirror_by_key.items():
        suggested = _resolve_suggested_medallion(m.tag, m.tag_note, by_tag, known_medallions)
        existing = existing_in_mirror.get(key)
        if existing is None:
            to_create.append(
                TollReconciliation(
                    toll_key=key,
                    tag=m.tag,
                    tag_note=m.tag_note,
                    toll_amount=m.toll_amount,
                    tran_datetime=m.tran_datetime,
                    post_date=m.post_date,
                    suggested_medallion=suggested,
                    still_unassigned_in_bekmans=True,
                    status=TollReconciliation.Status.UNRESOLVED,
                    last_seen_in_mirror_at=now,
                )
            )
            continue

        changed = False
        if existing.tag_note != (m.tag_note or "").strip():
            existing.tag_note = (m.tag_note or "").strip()
            changed = True
        if existing.suggested_medallion != suggested:
            existing.suggested_medallion = suggested
            changed = True
        if Decimal(existing.toll_amount) != Decimal(m.toll_amount):
            existing.toll_amount = m.toll_amount
            changed = True
        if not existing.still_unassigned_in_bekmans:
            existing.still_unassigned_in_bekmans = True
            changed = True
            if existing.status == TollReconciliation.Status.RESOLVED_BEKMANS:
                existing.status = TollReconciliation.Status.UNRESOLVED
                existing.resolved_at = None
                existing.resolved_by = None
                reopened_count += 1
        existing.last_seen_in_mirror_at = now
        if changed or existing.last_seen_in_mirror_at:
            to_update.append(existing)

    # Auto-resolve positive rows within the lookback window that are no longer unassigned in Bekman's
    auto_resolve_qs = (
        TollReconciliation.objects.filter(
            post_date__gte=cutoff_date,
            toll_amount__gt=ZERO,
            still_unassigned_in_bekmans=True,
        )
        .exclude(toll_key__in=mirror_by_key.keys())
    )
    auto_resolved_count = 0
    if has_live_mirror:
        auto_to_update: list[TollReconciliation] = []
        for rec in auto_resolve_qs:
            rec.still_unassigned_in_bekmans = False
            if rec.status in OPEN_TOLL_STATUSES:
                rec.status = TollReconciliation.Status.RESOLVED_BEKMANS
                rec.resolved_at = now
                auto_resolved_count += 1
            auto_to_update.append(rec)
    else:
        auto_to_update = []

    purged_nonpositive_count = 0
    with transaction.atomic():
        purged_nonpositive_count, _ = TollReconciliation.objects.filter(
            toll_amount__lte=ZERO
        ).delete()
        if to_create:
            TollReconciliation.objects.bulk_create(to_create, batch_size=500)
        if to_update:
            TollReconciliation.objects.bulk_update(
                to_update,
                [
                    "tag_note",
                    "suggested_medallion",
                    "toll_amount",
                    "still_unassigned_in_bekmans",
                    "status",
                    "resolved_at",
                    "resolved_by",
                    "last_seen_in_mirror_at",
                    "updated_at",
                ],
                batch_size=500,
            )
        if auto_to_update:
            TollReconciliation.objects.bulk_update(
                auto_to_update,
                ["still_unassigned_in_bekmans", "status", "resolved_at", "updated_at"],
                batch_size=500,
            )

    meaningful_changes = (
        len(to_create) + reopened_count + auto_resolved_count + purged_nonpositive_count
    )
    if meaningful_changes > 0 or to_update:
        invalidate_tolls_cache()

    return {
        "skipped": False,
        "lookback_days": lookback_days,
        "cutoff_date": cutoff_date,
        "mirror_count": len(mirror_rows),
        "created_count": len(to_create),
        "updated_count": len(to_update),
        "auto_resolved_count": auto_resolved_count,
        "reopened_count": reopened_count,
        "purged_nonpositive_count": purged_nonpositive_count,
    }


def _compute_tolls_kpi_uncached(lookback_days: int) -> dict:
    cutoff_date = eastern_today() - timedelta(days=max(1, int(lookback_days or 30)))
    base_qs = TollReconciliation.objects.filter(
        post_date__gte=cutoff_date,
        toll_amount__gt=ZERO,
    )

    agg = base_qs.aggregate(
        unresolved_count=Count("id", filter=Q(status=TollReconciliation.Status.UNRESOLVED)),
        unresolved_total=Sum("toll_amount", filter=Q(status=TollReconciliation.Status.UNRESOLVED)),
        in_review_count=Count("id", filter=Q(status=TollReconciliation.Status.IN_REVIEW)),
        in_review_total=Sum("toll_amount", filter=Q(status=TollReconciliation.Status.IN_REVIEW)),
        open_count=Count("id", filter=Q(status__in=OPEN_TOLL_STATUSES)),
        open_total=Sum("toll_amount", filter=Q(status__in=OPEN_TOLL_STATUSES)),
        open_medallion_count=Count(
            "id",
            filter=Q(status__in=OPEN_TOLL_STATUSES) & ~Q(suggested_medallion=""),
        ),
        open_other_count=Count(
            "id",
            filter=Q(status__in=OPEN_TOLL_STATUSES, suggested_medallion=""),
        ),
        resolved_bekmans_count=Count(
            "id", filter=Q(status=TollReconciliation.Status.RESOLVED_BEKMANS)
        ),
        company_expense_count=Count(
            "id", filter=Q(status=TollReconciliation.Status.COMPANY_EXPENSE)
        ),
        disputed_count=Count("id", filter=Q(status=TollReconciliation.Status.DISPUTED)),
        unique_open_tags=Count(
            "tag", filter=Q(status__in=OPEN_TOLL_STATUSES), distinct=True
        ),
        oldest_open_dt=Min("tran_datetime", filter=Q(status__in=OPEN_TOLL_STATUSES)),
    )
    resolved_total_count = (
        int(agg["resolved_bekmans_count"] or 0)
        + int(agg["company_expense_count"] or 0)
        + int(agg["disputed_count"] or 0)
    )
    return {
        "lookback_days": int(lookback_days),
        "cutoff_date": cutoff_date,
        "unresolved_count": int(agg["unresolved_count"] or 0),
        "unresolved_total": Decimal(agg["unresolved_total"] or ZERO),
        "in_review_count": int(agg["in_review_count"] or 0),
        "in_review_total": Decimal(agg["in_review_total"] or ZERO),
        "open_count": int(agg["open_count"] or 0),
        "open_total": Decimal(agg["open_total"] or ZERO),
        "open_medallion_count": int(agg["open_medallion_count"] or 0),
        "open_other_count": int(agg["open_other_count"] or 0),
        "resolved_bekmans_count": int(agg["resolved_bekmans_count"] or 0),
        "company_expense_count": int(agg["company_expense_count"] or 0),
        "disputed_count": int(agg["disputed_count"] or 0),
        "resolved_total_count": resolved_total_count,
        "unique_open_tags": int(agg["unique_open_tags"] or 0),
        "oldest_open_dt": agg["oldest_open_dt"],
    }


def get_toll_lookback_days() -> int:
    """Read `TollSettings.lookback_days` without write-on-read savepoints during GET requests."""
    days = TollSettings.objects.filter(pk=1).values_list("lookback_days", flat=True).first()
    return max(1, int(days or 30))


def get_tolls_kpi_summary(lookback_days: int | None = None) -> dict:
    days = int(lookback_days if lookback_days is not None else get_toll_lookback_days())
    return cached_call(
        CACHE_NS_TOLLS,
        f"kpi:{days}",
        lambda: _compute_tolls_kpi_uncached(days),
        timeout=300,
    )


def get_tolls_ops_scorecard_summary() -> dict:
    """Cached summary for Finance-gated /ops/ scorecard card."""
    def _build() -> dict:
        kpi = get_tolls_kpi_summary(get_toll_lookback_days())
        return {
            "unresolved_count": kpi["unresolved_count"],
            "in_review_count": kpi["in_review_count"],
            "open_count": kpi["open_count"],
            "open_total": str(kpi["open_total"]),
            "unique_open_tags": kpi["unique_open_tags"],
            "lookback_days": kpi["lookback_days"],
        }

    return cached_call(CACHE_NS_OPS_DASHBOARD, "tolls_scorecard", _build, timeout=300)


def build_tag_summary_rows(lookback_days: int) -> list[dict]:
    """Return grouped open tolls by (tag, tag_note, suggested_medallion) for the By Tag tab."""
    cutoff_date = eastern_today() - timedelta(days=max(1, int(lookback_days or 30)))

    def _build() -> list[dict]:
        rows = list(
            TollReconciliation.objects.filter(
                post_date__gte=cutoff_date,
                toll_amount__gt=ZERO,
                status__in=OPEN_TOLL_STATUSES,
            )
            .values("tag", "tag_note", "suggested_medallion")
            .annotate(
                toll_count=Count("id"),
                total_amount=Sum("toll_amount"),
                oldest_tran=Min("tran_datetime"),
                newest_tran=Max("tran_datetime"),
                unresolved_count=Count("id", filter=Q(status=TollReconciliation.Status.UNRESOLVED)),
                in_review_count=Count("id", filter=Q(status=TollReconciliation.Status.IN_REVIEW)),
            )
            .order_by("-total_amount", "-toll_count", "tag")
        )
        for row in rows:
            row["total_amount"] = Decimal(row["total_amount"] or ZERO)
            row["is_medallion_tag"] = bool(row["suggested_medallion"])
        return rows

    return cached_call(CACHE_NS_TOLLS, f"by_tag:{int(lookback_days)}", _build, timeout=300)
