from collections import Counter
from datetime import date

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.core.cache_utils import (
    invalidate_ops_dashboard_cache,
    invalidate_tif_cache,
)
from apps.core.models import AuditLog
from apps.hack_ups.models import (
    MILESTONE_DEFINITIONS,
    RE_HACK_EXCLUDED_MILESTONES,
    HackUpVehicle,
)

STAGE_FILTER_CHOICES = (
    ("1.0", "On-Site + Not Reserved"),
    ("2.0", "On-Site + Reserved"),
    ("3.0", "Appt Passed + Not Completed"),
    ("3.5", "Appt Upcoming + Unreserved"),
    ("4.0", "Appt Upcoming + Reserved"),
    ("5.0", "Appt Today + Unreserved"),
    ("6.0", "In Pipeline"),
)

VALID_STAGE_KEYS = {code for code, _ in STAGE_FILTER_CHOICES}


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR) on text cells."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def compute_active_duplicate_reasons(
    active_vehicles: list[HackUpVehicle],
) -> dict[int, str]:
    """
    Identify active (non-leased) vehicles sharing a non-empty medallion_no or VIN.
    Returns mapping of vehicle.pk -> human-readable duplicate reason.
    """
    med_counts = Counter(
        v.medallion_no for v in active_vehicles if (v.medallion_no or "").strip()
    )
    vin_counts = Counter(v.vin for v in active_vehicles if (v.vin or "").strip())

    reasons: dict[int, str] = {}
    for v in active_vehicles:
        parts: list[str] = []
        if v.medallion_no and med_counts[v.medallion_no] > 1:
            parts.append("Duplicate Medallion")
        if v.vin and vin_counts[v.vin] > 1:
            parts.append("Duplicate VIN")
        if parts:
            reasons[v.pk] = " & ".join(parts)
    return reasons


def build_vehicle_row(
    vehicle: HackUpVehicle,
    *,
    duplicate_reason: str = "",
    as_of: date | None = None,
) -> dict:
    today = as_of or timezone.localdate()
    stage_sort, stage_label, stage_color = vehicle.get_stage_info(as_of=today)
    time_to_tlc = vehicle.get_time_to_tlc(as_of=today)
    days_to_hack_up = vehicle.get_days_to_hack_up(as_of=today)

    milestones = []
    is_rehack = vehicle.is_rehack
    for bool_field, date_field, short_label, full_label in MILESTONE_DEFINITIONS:
        checked = bool(getattr(vehicle, bool_field))
        dt = getattr(vehicle, date_field)
        milestones.append(
            {
                "field": bool_field,
                "date_field": date_field,
                "short": short_label,
                "label": full_label,
                "checked": checked,
                "date": dt,
                "date_str": dt.strftime("%Y-%m-%d") if dt else "",
                "not_applicable": is_rehack and bool_field in RE_HACK_EXCLUDED_MILESTONES,
            }
        )

    return {
        "vehicle": vehicle,
        "stage_sort": stage_sort,
        "stage_code": f"{stage_sort:.1f}",
        "stage_label": stage_label,
        "stage_color": stage_color,
        "is_duplicate": bool(duplicate_reason),
        "duplicate_reason": duplicate_reason,
        "time_to_tlc": time_to_tlc,
        "days_to_hack_up": days_to_hack_up,
        "milestones": milestones,
    }


def sort_active_rows(rows: list[dict]) -> list[dict]:
    """Sort active Hack Ups by stage_sort ASC, tlc_appt_date ASC NULLS LAST, ordered_date ASC NULLS LAST."""
    return sorted(
        rows,
        key=lambda r: (
            r["stage_sort"],
            r["vehicle"].tlc_appt_date is None,
            r["vehicle"].tlc_appt_date or date.max,
            r["vehicle"].ordered_date is None,
            r["vehicle"].ordered_date or date.max,
            r["vehicle"].pk or 0,
        ),
    )


def filter_hack_up_rows(
    rows: list[dict],
    *,
    query: str = "",
    hack_type: str = "",
    vehicle_type: str = "",
    stage: str = "",
) -> list[dict]:
    filtered = rows

    if hack_type:
        filtered = [r for r in filtered if r["vehicle"].hack_type == hack_type]
    if vehicle_type:
        filtered = [r for r in filtered if r["vehicle"].vehicle_type == vehicle_type]
    if stage and stage in VALID_STAGE_KEYS:
        filtered = [r for r in filtered if r["stage_code"] == stage]

    q = (query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in (r["vehicle"].medallion_no or "").lower()
            or q in (r["vehicle"].vin or "").lower()
            or q in (r["vehicle"].old_med or "").lower()
            or q in (r["vehicle"].notes or "").lower()
            or q in (r["vehicle"].vehicle_model or "").lower()
        ]
    return filtered


def get_hack_ups_kpis(as_of: date | None = None) -> dict:
    """
    Compute live Hack Ups KPI counts shared cleanly between /ops/hack-ups/ and /ops/.
    Consolidated into a single SQL aggregate query.
    """
    today = as_of or timezone.localdate()
    agg = HackUpVehicle.objects.aggregate(
        onsite_unreserved_count=Count("id", filter=Q(leased=False, hack_up=True, reserved=False)),
        onsite_reserved_count=Count("id", filter=Q(leased=False, hack_up=True, reserved=True)),
        overdue_appt_count=Count(
            "id",
            filter=Q(
                leased=False,
                hack_up=False,
                tlc_appt_date__isnull=False,
                tlc_appt_date__lt=today,
            ),
        ),
        active_pipeline_count=Count("id", filter=Q(leased=False)),
        leased_count=Count("id", filter=Q(leased=True)),
    )
    return {k: int(v or 0) for k, v in agg.items()}


def serialize_vehicle_snapshot(vehicle: HackUpVehicle) -> dict:
    """Serialize a HackUpVehicle for JSON-safe AuditLog snapshots."""
    data = {
        "id": vehicle.pk,
        "medallion_no": vehicle.medallion_no,
        "hack_type": vehicle.hack_type,
        "old_med": vehicle.old_med,
        "vehicle_type": vehicle.vehicle_type,
        "vin": vehicle.vin,
        "vehicle_year": vehicle.vehicle_year,
        "vehicle_model": vehicle.vehicle_model,
        "tlc_appt_date": vehicle.tlc_appt_date.isoformat() if vehicle.tlc_appt_date else None,
        "rehack_start_date": vehicle.rehack_start_date.isoformat() if vehicle.rehack_start_date else None,
        "notes": vehicle.notes,
    }
    for bool_field, date_field, _, _ in MILESTONE_DEFINITIONS:
        data[bool_field] = bool(getattr(vehicle, bool_field))
        dt = getattr(vehicle, date_field)
        data[date_field] = dt.isoformat() if dt else None
    return data


def get_hack_ups_purge_counts() -> dict[str, int]:
    """Return live counts of Hack Ups operational rows eligible for pre-transition purge."""
    return {
        "hack_up_vehicles": HackUpVehicle.objects.count(),
    }


def purge_hack_ups_data(*, actor=None) -> dict[str, int]:
    """
    Atomically purge all HackUpVehicle rows while preserving VehicleModel catalog
    and HackUpSettings singleton configuration.
    """
    with transaction.atomic():
        counts = get_hack_ups_purge_counts()
        HackUpVehicle.objects.all().delete()
        AuditLog.objects.create(
            actor=actor,
            module="hack_ups",
            record_id="purge_all",
            action="HACK_UPS_DATA_PURGED",
            diff_json={"deleted": counts},
        )
    invalidate_ops_dashboard_cache()
    invalidate_tif_cache()
    return counts
