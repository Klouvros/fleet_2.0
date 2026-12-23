"""Streaming Excel preloader for Hack Ups (`Hack Ups.xlsx` -> `TLC Appts Live`)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from apps.core.cache_utils import invalidate_ops_dashboard_cache, invalidate_tif_cache
from apps.core.models import AuditLog
from apps.hack_ups.models import HackUpVehicle

TARGET_SHEET_NAME = "TLC Appts Live"

BOOLEAN_MILESTONE_FIELDS = (
    "upholstery",
    "paint",
    "metro",
    "camera",
    "insured",
    "hack_up",
    "reserved",
    "leased",
)

DATE_MILESTONE_FIELDS = (
    "upholstery_date",
    "paint_date",
    "metro_date",
    "camera_date",
    "insured_date",
    "hack_up_date",
    "reserved_date",
    "leased_date",
)

ALL_SYNCED_FIELDS = (
    "medallion_no",
    "hack_type",
    "old_med",
    "notes",
    "tlc_appt_date",
    "rehack_start_date",
    "vehicle_type",
    "vin",
    "vehicle_year",
    "vehicle_model",
    "ordered",
    "ordered_date",
    "delivered_or_rehack",
    "delivered_or_rehack_date",
    *BOOLEAN_MILESTONE_FIELDS,
    *DATE_MILESTONE_FIELDS,
)


def _cell(row: tuple, idx: int):
    return row[idx] if idx < len(row) else None


def _clean_str(value, max_len: int | None = None, *, upper: bool = False) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value).strip()
    if upper:
        text = text.upper()
    if max_len is not None:
        text = text[:max_len]
    return text


def _coerce_bool(value) -> bool:
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    text = str(value).strip().upper()
    return text in ("1", "TRUE", "YES", "Y", "X", "ON", "DONE")


def _coerce_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        text = str(value).strip()
        if not text:
            return None
        d = None
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
            try:
                d = datetime.strptime(text.split(" ")[0], fmt).date()
                break
            except ValueError:
                continue
        if d is None:
            return None
    if d.year < 1990 or d.year > 2099:
        return None
    return d


def _coerce_year(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        year = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    if 1990 <= year <= 2099:
        return year
    return None


def _coerce_hack_type(raw) -> str:
    text = _clean_str(raw).lower()
    if "re" in text:
        return HackUpVehicle.HackType.RE_HACK
    return HackUpVehicle.HackType.NEW_CAR


def _coerce_vehicle_type(raw) -> str:
    text = _clean_str(raw, upper=True)
    if text in (HackUpVehicle.VehicleType.WAV, HackUpVehicle.VehicleType.HYB, HackUpVehicle.VehicleType.TBD):
        return text
    if "WAV" in text:
        return HackUpVehicle.VehicleType.WAV
    if "HYB" in text:
        return HackUpVehicle.VehicleType.HYB
    return HackUpVehicle.VehicleType.TBD


def parse_hack_ups_row(row: tuple) -> dict | None:
    """
    Parse one data row from `TLC Appts Live` (header is row 2) strictly by positional column index.
    Returns None if `MED` (col 1) is blank.
    """
    medallion_no = _clean_str(_cell(row, 1), 20, upper=True)
    if not medallion_no:
        return None

    agent = _clean_str(_cell(row, 0), 30, upper=True)
    hack_type = _coerce_hack_type(_cell(row, 2))
    old_med = _clean_str(_cell(row, 3), 60)
    notes = _clean_str(_cell(row, 4))
    tlc_appt_date = _coerce_date(_cell(row, 5))
    vehicle_type = _coerce_vehicle_type(_cell(row, 7))
    vin = _clean_str(_cell(row, 8), 32, upper=True)
    vehicle_year = _coerce_year(_cell(row, 9))
    vehicle_model = _clean_str(_cell(row, 10), 40, upper=True)
    ordered = _coerce_bool(_cell(row, 11))
    ordered_date = _coerce_date(_cell(row, 12))
    delivered_or_rehack = _coerce_bool(_cell(row, 13))
    delivered_or_rehack_date = _coerce_date(_cell(row, 14))

    bool_vals = {
        field: _coerce_bool(_cell(row, 15 + idx))
        for idx, field in enumerate(BOOLEAN_MILESTONE_FIELDS)
    }
    reserved_tlc_license = _clean_str(_cell(row, 23), 60, upper=True)
    if reserved_tlc_license and f"Reserved TLC License: {reserved_tlc_license}" not in notes:
        prefix = f"{notes}\n" if notes else ""
        notes = f"{prefix}Reserved TLC License: {reserved_tlc_license}"

    date_vals = {
        field: _coerce_date(_cell(row, 24 + idx))
        for idx, field in enumerate(DATE_MILESTONE_FIELDS)
    }

    rehack_start_date = (
        delivered_or_rehack_date
        if hack_type == HackUpVehicle.HackType.RE_HACK
        else None
    )

    payload = {
        "agent": agent,
        "medallion_no": medallion_no,
        "hack_type": hack_type,
        "old_med": old_med,
        "notes": notes,
        "tlc_appt_date": tlc_appt_date,
        "rehack_start_date": rehack_start_date,
        "vehicle_type": vehicle_type,
        "vin": vin,
        "vehicle_year": vehicle_year,
        "vehicle_model": vehicle_model,
        "ordered": ordered,
        "ordered_date": ordered_date,
        "delivered_or_rehack": delivered_or_rehack,
        "delivered_or_rehack_date": delivered_or_rehack_date,
        **bool_vals,
        **date_vals,
    }
    return payload


def import_hack_ups_workbook(
    file_or_path: str | Path,
    *,
    include_all_agents: bool = False,
    dry_run: bool = False,
    actor=None,
) -> dict:
    """
    Streamingly import `Hack Ups.xlsx` -> `TLC Appts Live` (header row 2, data row 3+).
    Defaults to AGENT == "QML"; includes other agents (e.g. SEP) when include_all_agents=True.
    Idempotently upserts HackUpVehicle rows WITHOUT triggering historical TIF notifications.
    """
    wb = load_workbook(filename=file_or_path, read_only=True, data_only=True)
    try:
        if TARGET_SHEET_NAME not in wb.sheetnames:
            raise ValueError(
                f"Expected sheet '{TARGET_SHEET_NAME}' not found. "
                f"Available sheets: {', '.join(wb.sheetnames)}"
            )
        ws = wb[TARGET_SHEET_NAME]
        parsed_rows: list[dict] = []
        total_rows_seen = 0
        skipped_blank_med = 0
        skipped_other_agents = 0
        other_agent_counts: dict[str, int] = {}

        for row in ws.iter_rows(min_row=3, values_only=True):
            total_rows_seen += 1
            parsed = parse_hack_ups_row(row)
            if parsed is None:
                skipped_blank_med += 1
                continue
            agent = parsed["agent"]
            if not include_all_agents and agent != "QML":
                skipped_other_agents += 1
                label = agent or "(BLANK)"
                other_agent_counts[label] = other_agent_counts.get(label, 0) + 1
                continue
            parsed_rows.append(parsed)
    finally:
        wb.close()

    # Build deduplication indexes across existing HackUpVehicle records
    by_med_vin: dict[tuple[str, str], HackUpVehicle] = {}
    by_med_blank_vin: dict[tuple[str, str, date | None], HackUpVehicle] = {}
    for existing in HackUpVehicle.objects.order_by("id"):
        med = (existing.medallion_no or "").strip().upper()
        vin = (existing.vin or "").strip().upper()
        if vin:
            by_med_vin[(med, vin)] = existing
        else:
            by_med_blank_vin[(med, existing.hack_type, existing.ordered_date)] = existing

    created = 0
    updated = 0
    unchanged = 0
    active_rows = 0
    completed_rows = 0
    sample_rows: list[dict] = []

    to_create: list[HackUpVehicle] = []
    to_update: list[HackUpVehicle] = []

    for item in parsed_rows:
        if not item["leased"]:
            active_rows += 1
        if item["hack_up"]:
            completed_rows += 1

        if len(sample_rows) < 10:
            sample_rows.append(
                {
                    "agent": item["agent"],
                    "medallion_no": item["medallion_no"],
                    "hack_type": item["hack_type"],
                    "vehicle_type": item["vehicle_type"],
                    "vin": item["vin"],
                    "vehicle_year": item["vehicle_year"],
                    "vehicle_model": item["vehicle_model"],
                    "tlc_appt_date": item["tlc_appt_date"],
                    "hack_up": item["hack_up"],
                    "leased": item["leased"],
                }
            )

        med = item["medallion_no"]
        vin = item["vin"]
        if vin:
            match = by_med_vin.get((med, vin))
        else:
            match = by_med_blank_vin.get((med, item["hack_type"], item["ordered_date"]))

        if match is None:
            created += 1
            obj = HackUpVehicle(
                created_by=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                updated_by=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                **{k: item[k] for k in ALL_SYNCED_FIELDS},
            )
            to_create.append(obj)
            if vin:
                by_med_vin[(med, vin)] = obj
            else:
                by_med_blank_vin[(med, item["hack_type"], item["ordered_date"])] = obj
        else:
            changed = False
            for field in ALL_SYNCED_FIELDS:
                if getattr(match, field) != item[field]:
                    setattr(match, field, item[field])
                    changed = True
            if changed:
                updated += 1
                match.updated_at = timezone.now()
                if actor and getattr(actor, "is_authenticated", False):
                    match.updated_by = actor
                if match.pk is not None and match not in to_update:
                    to_update.append(match)
            else:
                unchanged += 1

    if not dry_run:
        with transaction.atomic():
            if to_create:
                HackUpVehicle.objects.bulk_create(to_create, batch_size=200)
            if to_update:
                HackUpVehicle.objects.bulk_update(
                    to_update,
                    [*ALL_SYNCED_FIELDS, "updated_by", "updated_at"],
                    batch_size=200,
                )
            AuditLog.objects.create(
                actor=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                module="hack_ups",
                record_id="workbook_import",
                action="HACK_UPS_WORKBOOK_IMPORTED",
                diff_json={
                    "include_all_agents": include_all_agents,
                    "matched_rows": len(parsed_rows),
                    "active_rows": active_rows,
                    "completed_rows": completed_rows,
                    "created": created,
                    "updated": updated,
                    "unchanged": unchanged,
                    "skipped_blank_med": skipped_blank_med,
                    "skipped_other_agents": skipped_other_agents,
                },
            )
        invalidate_ops_dashboard_cache()
        invalidate_tif_cache()

    return {
        "sheet": TARGET_SHEET_NAME,
        "include_all_agents": include_all_agents,
        "dry_run": dry_run,
        "total_rows_seen": total_rows_seen,
        "matched_rows": len(parsed_rows),
        "active_rows": active_rows,
        "completed_rows": completed_rows,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped_blank_med": skipped_blank_med,
        "skipped_other_agents": skipped_other_agents,
        "other_agent_counts": other_agent_counts,
        "sample_rows": sample_rows,
    }
