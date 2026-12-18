"""Streaming Excel preloader for Garage Check-In (`Garage Check IN` sheet)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from apps.core.cache_utils import invalidate_ops_dashboard_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, to_eastern
from apps.garage_check_in.models import (
    GarageCheckInRecord,
    GarageCheckInSettings,
    GarageMechanic,
)

TARGET_SHEET_NAME = "Garage Check IN"
_SCI_MEDALLION_RE = re.compile(r"^\s*([1-9])(?:\.0+)?[eE]\+?(\d{1,2})\s*$")
_FLOAT_SCI_RE = re.compile(r"^([1-9])e\+(\d+)$")

MECHANIC_CANONICAL_ALIASES = {
    "timy": "Timmy",
    "timmy": "Timmy",
    "abdoul": "Abdoul",
    "carlos": "Carlos",
    "dan": "Dan",
    "duban": "Duban",
    "hugo": "Hugo",
    "jose": "Jose",
    "marcelo": "Marcelo",
    "patricio": "Patricio",
}


def recover_excel_medallion(raw: Any) -> str:
    """
    Recover medallion codes corrupted by Excel scientific notation (e.g. `6.00E+64` -> `6E64`).
    """
    if raw is None:
        return ""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        fval = float(raw)
        if fval > 0:
            sci = f"{fval:.0e}"
            m = _FLOAT_SCI_RE.match(sci)
            if m and fval == float(f"{m.group(1)}e+{m.group(2)}"):
                return f"{m.group(1)}E{int(m.group(2)):02d}"
        if isinstance(raw, float) and raw.is_integer():
            return str(int(raw)).strip().upper()
        return str(raw).strip().upper()

    text = str(raw).strip()
    if not text:
        return ""
    m = _SCI_MEDALLION_RE.match(text)
    if m:
        return f"{m.group(1)}E{int(m.group(2)):02d}"
    return re.sub(r"\s+", "", text).upper()


def _clean_repair_id(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, float):
        if raw.is_integer():
            return str(int(raw))
        return f"{raw:g}"
    return str(raw).strip()[:40]


def _clean_text(raw: Any, max_len: int | None = None, *, upper: bool = False) -> str:
    if raw is None:
        return ""
    if isinstance(raw, float) and raw.is_integer():
        text = str(int(raw))
    else:
        text = str(raw).strip()
    if text.lower() in ("nan", "nat", "none", "null"):
        return ""
    if upper:
        text = text.upper()
    if max_len is not None:
        text = text[:max_len]
    return text


def _clean_phone(raw: Any) -> str:
    text = _clean_text(raw, max_len=40)
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def _coerce_decimal(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, Decimal):
        return raw.quantize(Decimal("0.01"))
    text = str(raw).strip().replace("$", "").replace(",", "")
    if not text or text.lower() in ("nan", "none"):
        return None
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _coerce_bool(raw: Any) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(int(raw))
    text = str(raw).strip().upper()
    if not text or text in ("NAN", "NONE"):
        return None
    if text in ("TRUE", "T", "YES", "Y", "1"):
        return True
    if text in ("FALSE", "F", "NO", "N", "0"):
        return False
    return None


def _coerce_eastern_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    dt: datetime | None = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, date):
        dt = datetime(raw.year, raw.month, raw.day)
    else:
        text = str(raw).strip()
        if not text or text.lower() in ("nan", "nat", "none"):
            return None
        for fmt in (
            "%m/%d/%Y %H:%M:%S",
            "%m/%d/%Y %H:%M",
            "%m/%d/%y %H:%M:%S",
            "%m/%d/%y %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%m/%d/%Y",
            "%Y-%m-%d",
        ):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=EASTERN_TZ)
    return to_eastern(dt)


def _coerce_date(raw: Any) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        d = raw.date()
    elif isinstance(raw, date):
        d = raw
    else:
        dt = _coerce_eastern_datetime(raw)
        d = dt.date() if dt else None
    if d is None or d.year < 2000 or d.year > 2099:
        return None
    return d


def _normalize_reason(raw: Any) -> str:
    cleaned = _clean_text(raw, upper=True)
    if cleaned in ("BODY WORK", "BODYWORK"):
        return GarageCheckInRecord.Reason.BODY_WORK
    if cleaned == "RETURN":
        return GarageCheckInRecord.Reason.RETURN
    return GarageCheckInRecord.Reason.REPAIR


def _normalize_mechanic_name(raw: Any) -> str:
    cleaned = _clean_text(raw)
    if not cleaned:
        return ""
    alias = MECHANIC_CANONICAL_ALIASES.get(cleaned.lower())
    if alias:
        return alias
    return cleaned.title()


def _cell(row: tuple, idx: int | None):
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def _build_column_index(header_row: tuple) -> dict[str, int]:
    """Map normalized header names (preserving first occurrence) to column indices."""
    col_map: dict[str, int] = {}
    for idx, val in enumerate(header_row):
        label = str(val or "").strip().lower()
        if label and label not in col_map:
            col_map[label] = idx
    return col_map


def import_garage_check_in_workbook(
    file_source: str | Path | Any,
    *,
    dry_run: bool = True,
    actor=None,
) -> dict:
    """
    Stream and import historical rows from the `Garage Check IN` worksheet.
    Idempotent on `external_repair_id` (falling back to `(checked_in_at, medallion_no, reason)`).
    """
    wb = load_workbook(file_source, data_only=True, read_only=True)
    try:
        sheet_name = TARGET_SHEET_NAME if TARGET_SHEET_NAME in wb.sheetnames else wb.sheetnames[0]
        ws = wb[sheet_name]
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_row = next(rows_iter)
        except StopIteration:
            return {
                "sheet_name": sheet_name,
                "dry_run": dry_run,
                "total_rows": 0,
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "warnings": ["Worksheet is empty."],
                "sample_rows": [],
            }

        col = _build_column_index(header_row)
        idx_repair = col.get("repair id", 0)
        idx_date = col.get("date", 1)
        idx_med = col.get("medallion", 2)
        idx_inst = col.get("installments", 3)
        idx_reason = col.get("reason for visit?", 4)
        idx_issue = col.get("what's the issue?", 5)
        idx_mech = col.get("mechanic assigned", 6)
        idx_lease = col.get("lease type", 7)
        idx_tlc = col.get("tlc inspection", 8)
        idx_mile = col.get("mile run", 9)
        idx_state = col.get("state inspection", 10)
        idx_year = col.get("year", 11)
        idx_model = col.get("model", 12)
        idx_agent = col.get("agent", 13)
        idx_co = col.get("check out", 14)
        idx_co_time = col.get("check out time", 15)
        idx_phone = col.get("cell phone", 18)
        idx_acc = col.get("accident?", 20)

        cfg = GarageCheckInSettings.get_solo()
        inst_threshold = Decimal(cfg.high_installments_threshold or Decimal("1200.00"))
        bal_threshold = Decimal(cfg.high_balance_threshold or Decimal("1200.00"))

        existing_by_repair_id: dict[str, GarageCheckInRecord] = {
            r.external_repair_id: r
            for r in GarageCheckInRecord.objects.exclude(external_repair_id="")
        }
        mechanics_by_lower: dict[str, GarageMechanic] = {
            m.name.strip().lower(): m for m in GarageMechanic.objects.all()
        }

        parsed_rows: list[dict] = []
        warnings: list[str] = []
        skipped = 0

        for row_num, row in enumerate(rows_iter, start=2):
            if not any(v is not None and str(v).strip() != "" for v in row):
                continue

            medallion_no = recover_excel_medallion(_cell(row, idx_med))
            if not medallion_no:
                skipped += 1
                warnings.append(f"Row {row_num}: skipped (missing medallion).")
                continue

            checked_in_at = _coerce_eastern_datetime(_cell(row, idx_date))
            if checked_in_at is None:
                skipped += 1
                warnings.append(f"Row {row_num} ({medallion_no}): skipped (invalid check-in date).")
                continue

            repair_id = _clean_repair_id(_cell(row, idx_repair))
            reason = _normalize_reason(_cell(row, idx_reason))
            issue_description = _clean_text(_cell(row, idx_issue))
            mechanic_name = _normalize_mechanic_name(_cell(row, idx_mech))
            lease_type = _clean_text(_cell(row, idx_lease), max_len=30, upper=True)
            installments = _coerce_decimal(_cell(row, idx_inst))
            tlc_dt = _coerce_eastern_datetime(_cell(row, idx_tlc))
            if tlc_dt and (tlc_dt.year < 2000 or tlc_dt.year > 2099):
                tlc_dt = None
            mile_date = _coerce_date(_cell(row, idx_mile))
            state_date = _coerce_date(_cell(row, idx_state))
            vehicle_year = _clean_text(_cell(row, idx_year), max_len=10)
            vehicle_model = _clean_text(_cell(row, idx_model), max_len=40)
            agent = _clean_text(_cell(row, idx_agent), max_len=30)
            cell_phone = _clean_phone(_cell(row, idx_phone))
            checked_out_flag = bool(_coerce_bool(_cell(row, idx_co)))
            checked_out_at = _coerce_eastern_datetime(_cell(row, idx_co_time))
            is_accident = (
                _coerce_bool(_cell(row, idx_acc))
                if reason == GarageCheckInRecord.Reason.BODY_WORK
                else None
            )

            if checked_out_flag:
                if (
                    checked_out_at is None
                    or checked_out_at.year < 2000
                    or checked_out_at < checked_in_at
                ):
                    warnings.append(
                        f"Row {row_num} ({medallion_no}, {repair_id or 'no-id'}): repaired invalid checkout timestamp -> set to check-in time."
                    )
                    checked_out_at = checked_in_at
            else:
                checked_out_at = None

            check_in_date = to_eastern(checked_in_at).date()
            tlc_date_cmp = to_eastern(tlc_dt).date() if tlc_dt else None
            flag_expired_tlc = bool(tlc_date_cmp and tlc_date_cmp < check_in_date)
            flag_expired_mile_run = bool(mile_date and mile_date < check_in_date)
            flag_expired_state = bool(
                cfg.flag_expired_state_inspection and state_date and state_date < check_in_date
            )
            flag_high_installments = bool(
                inst_threshold > Decimal("0.00")
                and installments is not None
                and installments >= inst_threshold
            )

            parsed_rows.append(
                {
                    "row_num": row_num,
                    "external_repair_id": repair_id,
                    "checked_in_at": checked_in_at,
                    "medallion_no": medallion_no,
                    "reason": reason,
                    "issue_description": issue_description,
                    "is_accident": is_accident,
                    "mechanic_name": mechanic_name,
                    "lease_type_snapshot": lease_type,
                    "installments_snapshot": installments,
                    "tlc_inspection_snapshot": tlc_dt,
                    "mile_run_snapshot": mile_date,
                    "state_inspection_snapshot": state_date,
                    "vehicle_year_snapshot": vehicle_year,
                    "vehicle_model_snapshot": vehicle_model,
                    "agent_snapshot": agent,
                    "cell_phone_snapshot": cell_phone,
                    "checked_out": checked_out_flag,
                    "checked_out_at": checked_out_at,
                    "flag_expired_tlc": flag_expired_tlc,
                    "flag_expired_mile_run": flag_expired_mile_run,
                    "flag_expired_state": flag_expired_state,
                    "flag_high_installments": flag_high_installments,
                    "installments_threshold_snapshot": inst_threshold,
                    "balance_threshold_snapshot": bal_threshold,
                }
            )
    finally:
        wb.close()

    created = 0
    updated = 0
    sample_rows = []
    seen_dry_ids: set[str] = set()

    if dry_run:
        for item in parsed_rows:
            rid = item["external_repair_id"]
            exists = bool(
                (rid and (rid in existing_by_repair_id or rid in seen_dry_ids))
                or (
                    not rid
                    and GarageCheckInRecord.objects.filter(
                        checked_in_at=item["checked_in_at"],
                        medallion_no=item["medallion_no"],
                        reason=item["reason"],
                        issue_description=item["issue_description"],
                    ).exists()
                )
            )
            if rid:
                seen_dry_ids.add(rid)
            if exists:
                updated += 1
            else:
                created += 1
            if len(sample_rows) < 12:
                sample_rows.append(
                    {
                        "row_num": item["row_num"],
                        "external_repair_id": rid,
                        "medallion_no": item["medallion_no"],
                        "reason": item["reason"],
                        "mechanic_name": item["mechanic_name"],
                        "lease_type": item["lease_type_snapshot"],
                        "checked_out": item["checked_out"],
                        "action": "Update" if exists else "Create",
                    }
                )
    else:
        with transaction.atomic():
            for item in parsed_rows:
                mech_obj = None
                mname = item["mechanic_name"]
                if mname:
                    mech_obj = mechanics_by_lower.get(mname.lower())
                    if mech_obj is None:
                        mech_obj, _ = GarageMechanic.objects.get_or_create(
                            name=mname,
                            defaults={"is_active": True, "sort_order": 50},
                        )
                        mechanics_by_lower[mname.lower()] = mech_obj

                rid = item["external_repair_id"]
                rec = existing_by_repair_id.get(rid) if rid else None
                if rec is None and not rid:
                    rec = GarageCheckInRecord.objects.filter(
                        checked_in_at=item["checked_in_at"],
                        medallion_no=item["medallion_no"],
                        reason=item["reason"],
                        issue_description=item["issue_description"],
                    ).first()

                is_new = rec is None
                if rec is None:
                    rec = GarageCheckInRecord()

                rec.external_repair_id = rid
                rec.checked_in_at = item["checked_in_at"]
                rec.medallion_no = item["medallion_no"]
                rec.reason = item["reason"]
                rec.issue_description = item["issue_description"]
                rec.is_accident = item["is_accident"]
                rec.mechanic = mech_obj
                rec.checked_out = item["checked_out"]
                rec.checked_out_at = item["checked_out_at"]
                rec.lease_type_snapshot = item["lease_type_snapshot"]
                rec.installments_snapshot = item["installments_snapshot"]
                rec.tlc_inspection_snapshot = item["tlc_inspection_snapshot"]
                rec.mile_run_snapshot = item["mile_run_snapshot"]
                rec.state_inspection_snapshot = item["state_inspection_snapshot"]
                rec.vehicle_year_snapshot = item["vehicle_year_snapshot"]
                rec.vehicle_model_snapshot = item["vehicle_model_snapshot"]
                rec.agent_snapshot = item["agent_snapshot"]
                rec.cell_phone_snapshot = item["cell_phone_snapshot"]
                rec.flag_expired_tlc = item["flag_expired_tlc"]
                rec.flag_expired_mile_run = item["flag_expired_mile_run"]
                rec.flag_expired_state = item["flag_expired_state"]
                rec.flag_high_installments = item["flag_high_installments"]
                rec.installments_threshold_snapshot = item["installments_threshold_snapshot"]
                rec.balance_threshold_snapshot = item["balance_threshold_snapshot"]
                if is_new and actor is not None:
                    rec.checked_in_by = actor
                rec.save()

                if rid:
                    existing_by_repair_id[rid] = rec
                if is_new:
                    created += 1
                else:
                    updated += 1
                if len(sample_rows) < 12:
                    sample_rows.append(
                        {
                            "row_num": item["row_num"],
                            "external_repair_id": rid,
                            "medallion_no": item["medallion_no"],
                            "reason": item["reason"],
                            "mechanic_name": mname,
                            "lease_type": item["lease_type_snapshot"],
                            "checked_out": item["checked_out"],
                            "action": "Created" if is_new else "Updated",
                        }
                    )

            AuditLog.objects.create(
                actor=actor,
                module="garage_check_in",
                record_id="workbook_import",
                action="GARAGE_WORKBOOK_IMPORTED",
                diff_json={
                    "sheet_name": sheet_name,
                    "created": created,
                    "updated": updated,
                    "skipped": skipped,
                    "warnings_count": len(warnings),
                },
            )
        invalidate_ops_dashboard_cache()

    return {
        "sheet_name": sheet_name,
        "dry_run": dry_run,
        "total_rows": len(parsed_rows),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "warnings": warnings[:50],
        "warnings_total": len(warnings),
        "sample_rows": sample_rows,
    }
