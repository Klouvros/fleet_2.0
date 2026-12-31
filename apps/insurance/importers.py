import csv
from datetime import date, datetime, time as dt_time, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from django.db import transaction
from django.utils import timezone
import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from apps.core.cache_utils import invalidate_insurance_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.insurance.models import (
    AccidentRecord,
    AticImportRun,
    DdcComplianceItem,
    DriverWatchListEntry,
    HerefordImportRun,
    InsuranceSettings,
    KNOWN_INACTIVE_ATIC_STATUSES,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    NotApprovedDriver,
    WcPaymentBatch,
    WorkersCompDueItem,
    WorkersCompPolicy,
    extract_hereford_base_policy,
    infer_liability_carrier,
    normalize_derived_policy,
    normalize_hack_license,
    normalize_lease_type,
    normalize_liability_status,
    normalize_medallion_excel,
    note_indicates_claim,
)
from apps.insurance.services import (
    load_active_pos_liability_policy_maps,
    resolve_hereford_linked_medallion,
    resolve_liability_linked_medallion,
    select_atic_winning_policies,
    select_hereford_winning_policies,
)
from apps.pos_mirror.models import PosMedallion
from apps.insurance.wc_batches import (
    DEFAULT_ELENITSA_WEEKLY_AMOUNT,
    build_wc_medallion_lookup_maps,
    is_default_fixed_weekly_policy,
    plan_wc_due_batches,
    rebuild_draft_wc_batches,
    resolve_wc_medallion,
)

ZERO = Decimal("0.00")
TWELVE = Decimal("12")
TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")
EXCEL_EPOCH = date(1899, 12, 30)

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _q2(val) -> Decimal:
    return Decimal(val or ZERO).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _q4(val) -> Decimal:
    return Decimal(val or ZERO).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


def _to_decimal(raw, default: Decimal = ZERO) -> Decimal:
    if raw is None or raw == "":
        return default
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, (int, float)):
        return Decimal(str(raw))
    text = str(raw).strip()
    if not text or text.startswith("#") or text in ("-", "—", "N/A", "NONE"):
        return default
    neg = False
    if text.startswith("(") and text.endswith(")"):
        neg = True
        text = text[1:-1]
    text = text.replace("$", "").replace(",", "").replace("%", "").strip()
    if not text:
        return default
    try:
        d = Decimal(text)
        return -d if neg else d
    except (InvalidOperation, ValueError):
        return default


def _to_date(raw) -> date | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, (int, float)):
        if 20000 <= float(raw) <= 70000:
            return EXCEL_EPOCH + timedelta(days=int(float(raw)))
        return None
    text = str(raw).strip()
    if not text or text.startswith("#"):
        return None
    # Numeric string Excel serial
    try:
        num = float(text)
        if 20000 <= num <= 70000:
            return EXCEL_EPOCH + timedelta(days=int(num))
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%m-%d-%Y",
        "%Y/%m/%d",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(text[:22].strip(), fmt).date()
        except ValueError:
            continue
    date_part = text.split("T", 1)[0].split(" ", 1)[0].strip()
    if date_part and date_part != text:
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(date_part, fmt).date()
            except ValueError:
                continue
    return None


def _to_eastern_datetime(raw) -> tuple[datetime | None, date | None]:
    """
    Convert Excel float serial timestamps (e.g. 46123.5625) or date/datetime strings
    into timezone-aware UTC datetime + NY Eastern calendar date.
    """
    if raw is None or raw == "":
        return None, None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            local_dt = raw.replace(tzinfo=EASTERN_TZ)
        else:
            local_dt = raw.astimezone(EASTERN_TZ)
        return local_dt.astimezone(dt_timezone.utc), local_dt.date()
    if isinstance(raw, date):
        local_dt = datetime.combine(raw, dt_time(12, 0), tzinfo=EASTERN_TZ)
        return local_dt.astimezone(dt_timezone.utc), raw

    # Numeric Excel serial timestamp (days + fractional time)
    num_val: float | None = None
    if isinstance(raw, (int, float)):
        num_val = float(raw)
    else:
        txt_try = str(raw).strip()
        try:
            num_val = float(txt_try)
        except ValueError:
            num_val = None
    if num_val is not None and 20000 <= num_val <= 70000:
        days_int = int(num_val)
        frac = num_val - days_int
        seconds = int(round(frac * 86400))
        naive = datetime.combine(EXCEL_EPOCH, dt_time(0, 0)) + timedelta(days=days_int, seconds=seconds)
        local_dt = naive.replace(tzinfo=EASTERN_TZ)
        return local_dt.astimezone(dt_timezone.utc), local_dt.date()

    text = str(raw).strip()
    if not text or text.startswith("#"):
        return None, None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%y %H:%M",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
    ):
        try:
            naive = datetime.strptime(text[:22].strip(), fmt)
            local_dt = naive.replace(tzinfo=EASTERN_TZ)
            return local_dt.astimezone(dt_timezone.utc), local_dt.date()
        except ValueError:
            continue
    return None, None


def _extract_embedded_hack_from_name(raw_name: str | None) -> tuple[str, str]:
    """
    Split trailing 5-7 digit hack license embedded in driver name cell, e.g.:
    'JERRY ABDELAZIZI 6021986' -> ('JERRY ABDELAZIZI', '6021986').
    """
    text = " ".join(str(raw_name or "").split()).strip()
    if not text:
        return "", ""
    m = re.search(r"(?:^|\s)(\d{5,7})\s*$", text)
    if m:
        hack = m.group(1)
        clean_name = text[: m.start()].strip(" -–,/()")
        return clean_name or text, hack
    return text, ""


def _parse_ddc_status(status_text: str, extra_text: str = "") -> str:
    combined = f"{status_text or ''} {extra_text or ''}".strip().lower()
    if any(k in combined for k in ("doesnt drive", "doesn't drive", "does not drive", "not driving", "left")):
        return DdcComplianceItem.Status.DOES_NOT_DRIVE
    if any(k in combined for k in ("complete", "received", "done", "on file - ok", "submitted")):
        return DdcComplianceItem.Status.COMPLETED
    if "receipt" in combined:
        return DdcComplianceItem.Status.RECEIPT_ONLY
    if any(k in combined for k in ("no answer", "voicemail", "vm", "didn't answer")):
        return DdcComplianceItem.Status.NO_ANSWER
    if any(k in combined for k in ("sent", "message", "text", "sms", "called", "emailed")):
        return DdcComplianceItem.Status.MESSAGE_SENT
    return DdcComplianceItem.Status.PENDING


def _extract_outreach_dates(raw_text) -> tuple[str, date | None, date | None]:
    """Extract raw outreach trail plus (first_date, last_date) from multi-date cells like '11/5/26, 11/26/26'."""
    if raw_text is None or raw_text == "":
        return "", None, None
    single = _to_date(raw_text)
    if single is not None and not isinstance(raw_text, str):
        label = single.strftime("%m/%d/%y")
        return label, single, single
    text = str(raw_text).strip()
    if not text:
        return "", None, None
    found: list[date] = []
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b", text):
        try:
            mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if yy < 100:
                yy += 2000
            if 1 <= mm <= 12 and 1 <= dd <= 31 and 2020 <= yy <= 2040:
                found.append(date(yy, mm, dd))
        except ValueError:
            continue
    if not found and single is not None:
        found.append(single)
    if not found:
        return text, None, None
    found.sort()
    return text, found[0], found[-1]


def _normalize_accident_status(raw: str | None) -> str:
    low = (raw or "").strip().lower()
    if not low or "no claim" in low or "noclaim" in low:
        return AccidentRecord.AccidentStatus.NO_CLAIM
    if "settl" in low:
        return AccidentRecord.AccidentStatus.SETTLED
    if "draft" in low:
        return AccidentRecord.AccidentStatus.DRAFT
    if "dead" in low or "closed" in low:
        return AccidentRecord.AccidentStatus.DEAD
    if "claim" in low or "open" in low:
        return AccidentRecord.AccidentStatus.CLAIM
    return AccidentRecord.AccidentStatus.NO_CLAIM


def _normalize_driver_role(raw: str | None) -> str:
    low = (raw or "").strip().lower()
    if not low:
        return ""
    if "prim" in low:
        return "Primary"
    if "sec" in low:
        return "Secondary"
    return (raw or "").strip()[:24]


def _parse_ddc_rows(rows: list[list]) -> list[dict]:
    if not rows:
        return []
    h_idx, hmap = _locate_header_row(rows, ("driver", "name", "medallion", "status", "ddc"))
    c_med = _find_col(hmap, "medallion", "medallion no", "cab")
    c_name = _find_col(hmap, "driver name", "driver", "name")
    c_hack = _find_col(hmap, "hack", "prof lic", "tlc")
    c_dates = _find_col(hmap, "contact", "date", "sent", "outreach", "requested")
    c_status = _find_col(hmap, "status", "receipt", "result")
    c_extra = _find_col(hmap, "driving", "active", "doesnt drive", "note", "notes", "comments")

    parsed: list[dict] = []
    for row in rows[h_idx + 1 :]:
        raw_name = _row_val(row, c_name if c_name is not None else (2 if len(row) > 2 else 0))
        if not raw_name:
            continue
        name_clean, embedded_hack = _extract_embedded_hack_from_name(str(raw_name))
        if not name_clean or name_clean.upper() in ("DRIVER", "NAME", "DRIVER NAME", "TOTAL"):
            continue
        raw_hack = str(_row_val(row, c_hack) or "").strip() if c_hack is not None else ""
        hack = normalize_hack_license(raw_hack) or embedded_hack
        med = normalize_medallion_excel(
            str(_row_val(row, c_med if c_med is not None else 0) or "")
        )
        raw_dates = _row_val(row, c_dates if c_dates is not None else (4 if len(row) > 4 else None))
        history, first_dt, last_dt = _extract_outreach_dates(raw_dates)
        st_txt = str(_row_val(row, c_status if c_status is not None else (5 if len(row) > 5 else None)) or "").strip()
        ex_txt = str(_row_val(row, c_extra if c_extra is not None else (7 if len(row) > 7 else None)) or "").strip()
        # Also scan remaining trailing columns for DOESNT DRIVE hints
        trailing = " ".join(str(c or "") for c in row[6:]) if len(row) > 6 else ""
        status = _parse_ddc_status(st_txt, f"{ex_txt} {trailing}")
        note_parts = [p for p in (st_txt, ex_txt) if p]
        parsed.append(
            {
                "medallion_no": med,
                "driver_hack": hack,
                "driver_name": name_clean[:150],
                "status": status,
                "first_requested_date": first_dt,
                "last_contacted_date": last_dt,
                "contact_history": history,
                "notes": " | ".join(dict.fromkeys(note_parts)),
            }
        )
    return parsed


def _parse_not_approved_rows(rows: list[list]) -> list[dict]:
    if not rows:
        return []
    h_idx, hmap = _locate_header_row(rows, ("hack", "prof lic", "driver", "reason", "medallion"))
    c_med = _find_col(hmap, "medallion", "medallion no", "cab")
    c_hack = _find_col(hmap, "hack", "prof lic", "tlc", "license")
    c_name = _find_col(hmap, "driver name", "driver", "name")
    c_date = _find_col(hmap, "declined date", "date")
    c_reason = _find_col(hmap, "reason", "decline", "why")
    c_disp = _find_col(hmap, "disposition", "status", "removed", "action")
    c_notes = _find_col(hmap, "notes", "note", "comment")

    parsed_by_hack: dict[str, dict] = {}
    for row in rows[h_idx + 1 :]:
        raw_name = str(_row_val(row, c_name if c_name is not None else (1 if len(row) > 1 else 0)) or "").strip()
        clean_name, embedded_hack = _extract_embedded_hack_from_name(raw_name)
        raw_hack = _row_val(row, c_hack if c_hack is not None else (2 if len(row) > 2 else None))
        hack = normalize_hack_license(str(raw_hack or "")) or embedded_hack
        if not hack or hack in ("HACK", "PROF_LIC", "TOTAL"):
            continue
        raw_med = _row_val(row, c_med if c_med is not None else 0)
        med = normalize_medallion_excel(str(raw_med or ""))
        disp_raw = str(_row_val(row, c_disp if c_disp is not None else (5 if len(row) > 5 else None)) or "").strip().lower()
        if "not approv" in disp_raw or "unapprov" in disp_raw or "declin" in disp_raw or "block" in disp_raw:
            disp = NotApprovedDriver.Disposition.ACTIVE_BLOCK
        elif "reinstat" in disp_raw or "clear" in disp_raw or "approv" in disp_raw:
            disp = NotApprovedDriver.Disposition.REINSTATED
        elif "remov" in disp_raw:
            disp = NotApprovedDriver.Disposition.REMOVED
        else:
            disp = NotApprovedDriver.Disposition.ACTIVE_BLOCK

        parsed_by_hack[hack] = {
            "driver_hack": hack,
            "driver_name": (clean_name or hack)[:150],
            "medallion_no": med,
            "declined_date": _to_date(_row_val(row, c_date)),
            "reason": str(_row_val(row, c_reason) or "").strip()[:255],
            "disposition": disp,
            "notes": str(_row_val(row, c_notes) or "").strip(),
        }
    return list(parsed_by_hack.values())


def _parse_accident_rows(rows: list[list], *, source: str = AccidentRecord.Source.WORKBOOK) -> list[dict]:
    if not rows:
        return []
    h_idx, hmap = _locate_header_row(rows, ("accidentdate", "accident date", "date time", "datetime", "medallion", "prof lic", "accidentstatus"))
    c_dt = _find_col(hmap, "accidentdate", "accident date", "date time", "datetime", "date")
    c_med = _find_col(hmap, "medallion", "medallion no", "cab")
    c_hack = _find_col(hmap, "prof lic", "hack", "driver hack", "tlc")
    c_name = _find_col(hmap, "drname", "driver name", "driver")
    if c_hack is None and "driver" in hmap and c_name is not None and hmap["driver"] != c_name:
        c_hack = hmap["driver"]
    c_status = _find_col(hmap, "accidentstatus", "accident status", "status")
    c_note = _find_col(hmap, "note", "incident type", "type", "cause")
    c_sec = _find_col(hmap, "secondary note", "secondary_note", "details")
    c_lt = _find_col(hmap, "lease type txt", "lease_type_txt", "lease type", "lease")
    c_role = _find_col(hmap, "driver role", "driver_role", "role")

    if c_dt is None:
        raise ValueError("Accidents file must include an ACCIDENTDATE / Accident Date column.")

    parsed: list[dict] = []
    seen_keys: dict[str, int] = {}
    for row in rows[h_idx + 1 :]:
        raw_dt = _row_val(row, c_dt)
        acc_dt, acc_date = _to_eastern_datetime(raw_dt)
        if acc_dt is None or acc_date is None:
            continue
        med = normalize_medallion_excel(str(_row_val(row, c_med) or ""))
        hack = normalize_hack_license(str(_row_val(row, c_hack) or ""))
        dname = str(_row_val(row, c_name) or "").strip()[:150]
        status = _normalize_accident_status(str(_row_val(row, c_status) or ""))
        inc_type = str(_row_val(row, c_note) or "").strip()[:120]
        sec_note = str(_row_val(row, c_sec) or "").strip()[:255]
        lt = normalize_lease_type(str(_row_val(row, c_lt) or ""))
        role = _normalize_driver_role(str(_row_val(row, c_role) or ""))

        base_key = f"XLSX-{acc_dt.strftime('%Y%m%dT%H%M%S')}-{med}-{hack}-{status}"[:110]
        dup_n = seen_keys.get(base_key, 0)
        seen_keys[base_key] = dup_n + 1
        ext_key = base_key if dup_n == 0 else f"{base_key}-{dup_n}"

        parsed.append(
            {
                "external_key": ext_key[:120],
                "accident_datetime": acc_dt,
                "accident_date": acc_date,
                "medallion_no": med,
                "driver_hack": hack,
                "driver_name": dname,
                "accident_status": status,
                "incident_type": inc_type,
                "secondary_note": sec_note,
                "has_claim_note": note_indicates_claim(sec_note),
                "lease_type": lt,
                "driver_role": role,
                "source": source,
            }
        )
    return parsed


def _parse_peters_list_rows(rows: list[list]) -> list[dict]:
    if not rows:
        return []
    h_idx, hmap = _locate_header_row(rows, ("prof lic", "drname", "accidents when copied", "baseline"))
    c_hack = _find_col(hmap, "prof lic", "hack", "driver hack")
    c_name = _find_col(hmap, "drname", "driver name", "name")
    c_base = _find_col(hmap, "accidents when copied", "baseline", "copied")
    c_n1 = _find_col(hmap, "note 1", "note1", "note")
    c_n2 = _find_col(hmap, "note 2", "note2")
    c_n3 = _find_col(hmap, "note 3", "note3")
    c_role = _find_col(hmap, "driver role", "role", "primary")
    c_status = _find_col(hmap, "status")

    parsed_by_hack: dict[str, dict] = {}
    for row in rows[h_idx + 1 :]:
        raw_hack = _row_val(row, c_hack if c_hack is not None else 0)
        hack = normalize_hack_license(str(raw_hack or ""))
        if not hack or hack in ("PROF_LIC", "HACK", "TOTAL"):
            continue
        name = str(_row_val(row, c_name if c_name is not None else (1 if len(row) > 1 else None)) or "").strip()[:150]
        raw_base = _row_val(row, c_base if c_base is not None else (2 if len(row) > 2 else None))
        try:
            baseline = max(0, int(float(str(raw_base).strip()))) if raw_base not in (None, "") else 0
        except ValueError:
            baseline = 0

        # Check explicit role column OR col G (index 6) for PRIMARY / SECONDARY
        role_raw = str(_row_val(row, c_role if c_role is not None else (6 if len(row) > 6 else None)) or "").strip().upper()
        role = "PRIMARY" if "PRIM" in role_raw else ("SECONDARY" if "SEC" in role_raw else "")

        st_raw = str(_row_val(row, c_status) or "").strip().upper()
        if "REMOV" in st_raw:
            status = DriverWatchListEntry.Status.REMOVED
        elif "CLEAR" in st_raw:
            status = DriverWatchListEntry.Status.CLEARED
        elif "SURCH" in st_raw:
            status = DriverWatchListEntry.Status.SURCHARGED
        else:
            status = DriverWatchListEntry.Status.WATCHING

        parsed_by_hack[hack] = {
            "driver_hack": hack,
            "driver_name": name or hack,
            "driver_role": role,
            "baseline_accidents": baseline,
            "baseline_date": eastern_today(),
            "status": status,
            "note_1": str(_row_val(row, c_n1) or "").strip()[:255],
            "note_2": str(_row_val(row, c_n2) or "").strip()[:255],
            "note_3": str(_row_val(row, c_n3) or "").strip()[:255],
        }
    return list(parsed_by_hack.values())


def import_accidents_file(
    file_source,
    filename: str,
    *,
    dry_run: bool = True,
    actor=None,
) -> dict:
    """
    Upload fresh Bekman's Accidents CSV/XLSX exports inside /ops/insurance/?tab=accidents.
    Deduplicates idempotently via `external_key`.
    """
    rows = _read_tabular_rows(file_source, filename)
    if not rows:
        raise ValueError("Uploaded Accidents file is empty.")
    parsed = _parse_accident_rows(rows, source=AccidentRecord.Source.CSV_UPLOAD)
    if not parsed:
        raise ValueError("No valid Accident rows found in uploaded file.")

    keys = [r["external_key"] for r in parsed]
    existing_keys = set(
        AccidentRecord.objects.filter(external_key__in=keys).values_list("external_key", flat=True)
    )
    new_rows = [r for r in parsed if r["external_key"] not in existing_keys]

    if not dry_run:
        with transaction.atomic():
            if new_rows:
                AccidentRecord.objects.bulk_create(
                    [AccidentRecord(**r, created_by=actor) for r in new_rows],
                    ignore_conflicts=True,
                )
            AuditLog.objects.create(
                actor=actor,
                module="insurance_ops",
                record_id="accidents_upload",
                action="INSURANCE_ACCIDENTS_IMPORTED",
                diff_json={
                    "filename": filename,
                    "parsed": len(parsed),
                    "created": len(new_rows),
                    "duplicates_skipped": len(parsed) - len(new_rows),
                },
            )
        invalidate_insurance_cache()

    return {
        "dry_run": dry_run,
        "parsed_count": len(parsed),
        "new_count": len(new_rows),
        "duplicate_count": len(parsed) - len(new_rows),
        "sample_rows": new_rows[:10] if new_rows else parsed[:10],
    }


def _col_ref_to_idx(ref: str) -> int:
    col_letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in col_letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _norm_header(raw) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(raw or "").strip().lower()).strip()


def _find_col(header_map: dict[str, int], *candidates: str) -> int | None:
    for cand in candidates:
        norm = _norm_header(cand)
        if norm in header_map:
            return header_map[norm]
    for cand in candidates:
        norm = _norm_header(cand)
        for h, idx in header_map.items():
            if norm in h:
                return idx
    return None


def _row_val(row: list, idx: int | None):
    if idx is None or idx >= len(row):
        return None
    return row[idx]


# ============================================================================
# Streaming OOXML (.xlsx) & CSV Readers (Low-RAM safe for 2 GB Droplet)
# ============================================================================

def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    strings: list[str] = []
    with zf.open("xl/sharedStrings.xml") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag == f"{{{NS_MAIN}}}si":
                parts = [t.text or "" for t in elem.iter(f"{{{NS_MAIN}}}t")]
                strings.append("".join(parts))
                elem.clear()
    return strings


def _get_xlsx_sheet_targets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rel_root.findall(f"{{{NS_PKG_REL}}}Relationship"):
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "").lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            rels[rid] = target

    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    sheets: list[tuple[str, str]] = []
    for sh in wb_root.findall(f".//{{{NS_MAIN}}}sheet"):
        name = sh.attrib.get("name", "")
        rid = sh.attrib.get(f"{{{NS_REL}}}id", "")
        target = rels.get(rid)
        if target and target in zf.namelist():
            sheets.append((name, target))
    return sheets


def _iter_xlsx_sheet_rows(zf: zipfile.ZipFile, target: str, shared_strings: list[str]):
    with zf.open(target) as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag == f"{{{NS_MAIN}}}row":
                row_vals: dict[int, object] = {}
                max_col = -1
                for cell in elem.findall(f"{{{NS_MAIN}}}c"):
                    ref = cell.attrib.get("r", "")
                    c_idx = _col_ref_to_idx(ref) if ref else (max_col + 1)
                    c_type = cell.attrib.get("t", "")
                    val: object = None
                    if c_type == "inlineStr":
                        val = "".join(t.text or "" for t in cell.iter(f"{{{NS_MAIN}}}t"))
                    else:
                        v_elem = cell.find(f"{{{NS_MAIN}}}v")
                        if v_elem is not None and v_elem.text is not None:
                            raw_txt = v_elem.text
                            if c_type == "s":
                                try:
                                    val = shared_strings[int(raw_txt)]
                                except (ValueError, IndexError):
                                    val = raw_txt
                            elif c_type in ("str", "b", "e"):
                                val = raw_txt
                            else:
                                try:
                                    val = float(raw_txt) if ("." in raw_txt or "e" in raw_txt.lower()) else int(raw_txt)
                                except ValueError:
                                    val = raw_txt
                    row_vals[c_idx] = val
                    if c_idx > max_col:
                        max_col = c_idx
                if max_col >= 0:
                    yield [row_vals.get(i) for i in range(max_col + 1)]
                elem.clear()


def _read_tabular_rows(file_source, filename: str) -> list[list]:
    """Read either CSV or first sheet of XLSX into a list of rows."""
    lower = (filename or "").lower()
    if lower.endswith(".csv"):
        if isinstance(file_source, (str, Path)):
            raw_bytes = Path(file_source).read_bytes()
        elif isinstance(file_source, bytes):
            raw_bytes = file_source
        else:
            raw_bytes = file_source.read()
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        return [list(r) for r in csv.reader(io.StringIO(text))]

    if lower.endswith(".xlsx"):
        zf_arg = io.BytesIO(file_source) if isinstance(file_source, bytes) else file_source
        with zipfile.ZipFile(zf_arg, "r") as zf:
            shared = _load_shared_strings(zf)
            sheets = _get_xlsx_sheet_targets(zf)
            if not sheets:
                return []
            return list(_iter_xlsx_sheet_rows(zf, sheets[0][1], shared))

    raise ValueError("Unsupported file format. Please upload a .csv or .xlsx file.")


def _locate_header_row(rows: list[list], required_tokens: tuple[str, ...]) -> tuple[int, dict[str, int]]:
    """Scan first 15 rows to locate the header row matching any of required_tokens."""
    for idx, row in enumerate(rows[:15]):
        hmap: dict[str, int] = {}
        for c_idx, cell in enumerate(row):
            nh = _norm_header(cell)
            if nh and nh not in hmap:
                hmap[nh] = c_idx
        if any(any(tok in h for h in hmap) for tok in required_tokens):
            return idx, hmap
    return 0, {
        _norm_header(cell): c_idx
        for c_idx, cell in enumerate(rows[0] if rows else [])
        if _norm_header(cell)
    }


def detect_statement_type(rows: list[list]) -> str:
    """Auto-detect Hereford statement type from column headers."""
    for row in rows[:10]:
        joined = " | ".join(_norm_header(c) for c in row if c)
        if not joined:
            continue
        if any(k in joined for k in ("asof due amt", "poltotaldue", "can date", "can pend", "nextinst duedt")):
            return "wc_due"
        if "pol annual" in joined or ("pay plan" in joined and "policy" in joined):
            return "wc_policy"
        if any(
            k in joined
            for k in (
                "total annual premium",
                "total written premium",
                "annual premium",
                "policy number",
            )
        ):
            return "liability"
    raise ValueError(
        "Could not auto-detect statement type from column headers. Select the statement type manually."
    )


# ============================================================================
# Reason Code & Embedded Expiration Date Extractor (for Surcharges Preload)
# ============================================================================

_DATE_PATTERNS = (
    # MM/DD/YYYY or MM/DD/YY (including typo like 0712/27 -> 07/12/27)
    re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b"),
    re.compile(r"\b(\d{2})(\d{2})/(\d{2,4})\b"),
)


def extract_surcharge_reasons_and_expiration(text: str | None) -> tuple[list[str], date | None]:
    """Extract structured reason_codes and embedded expiration dates (e.g. 'inexp 0712/27', 'probation 12/12/26')."""
    raw = (text or "").strip()
    low = raw.lower()
    codes: list[str] = []

    rules = (
        ("INEXPERIENCED", ("inexp", "inexperienced", "new driver", "new lic")),
        ("AT_FAULT_ACCIDENT", ("accident", "acc ", "at fault", "at-fault", "claim", "loss")),
        ("PKD", ("pkd",)),
        ("BKD", ("bkd",)),
        ("NO_DDC", ("no ddc", "ddc")),
        ("EXCESSIVE_POINTS", ("point", "pts", "violation", "mvr")),
        ("PROBATION", ("probation", "prob ")),
        ("MULTI_DRIVER", ("2+", "2 or 3", "2 driver", "3 driver", "multi", "extra driver")),
        ("MANAGER", ("manager", "mgr")),
        ("NO_WC", ("no wc", "workers comp", "no comp")),
    )
    for code, keywords in rules:
        if any(kw in low for kw in keywords):
            codes.append(code)
    if not codes and raw:
        codes.append("OTHER")

    exp_date: date | None = None
    for pat in _DATE_PATTERNS:
        m = pat.search(raw)
        if not m:
            continue
        try:
            mm = int(m.group(1))
            dd = int(m.group(2))
            yy = int(m.group(3))
            if yy < 100:
                yy += 2000
            if 1 <= mm <= 12 and 1 <= dd <= 31 and 2020 <= yy <= 2040:
                exp_date = date(yy, mm, dd)
                break
        except ValueError:
            continue

    return codes, exp_date


# ============================================================================
# 1. 1-Click Hereford Statement Uploader (CSV or XLSX)
# ============================================================================

def import_hereford_statement(
    file_source,
    filename: str,
    *,
    statement_type: str = "auto",
    deactivate_missing: bool = False,
    dry_run: bool = True,
    actor=None,
) -> dict:
    """
    Parse and (when dry_run=False) commit a Hereford Liability, WC Policy, or WC Due statement.
    Returns structured preview metrics with before/after premium deltas.
    """
    rows = _read_tabular_rows(file_source, filename)
    if not rows:
        raise ValueError("Uploaded statement is empty.")

    stype = (statement_type or "auto").strip().lower()
    if stype == "auto":
        stype = detect_statement_type(rows)
    if stype not in ("liability", "wc_policy", "wc_due"):
        raise ValueError(f"Unsupported statement type: {stype}")

    if stype == "liability":
        return _import_liability_rows(
            rows,
            deactivate_missing=deactivate_missing,
            dry_run=dry_run,
            actor=actor,
            filename=filename,
        )
    if stype == "wc_policy":
        return _import_wc_policy_rows(
            rows,
            deactivate_missing=deactivate_missing,
            dry_run=dry_run,
            actor=actor,
            filename=filename,
        )
    return _import_wc_due_rows(
        rows,
        dry_run=dry_run,
        actor=actor,
        filename=filename,
    )


def _import_liability_rows(
    rows: list[list],
    *,
    deactivate_missing: bool,
    dry_run: bool,
    actor,
    filename: str,
) -> dict:
    hdr_idx, hmap = _locate_header_row(
        rows, ("policy number", "policy", "total annual premium", "total written premium")
    )
    col_pol = _find_col(hmap, "policy number", "policy #", "policy no", "policy")
    col_ins = _find_col(hmap, "insured name", "insured", "named insured")
    col_prem = _find_col(
        hmap, "total annual premium", "total written premium", "annual premium", "written premium", "premium"
    )
    col_med = _find_col(hmap, "medallion", "medallion no", "cab")
    col_lt = _find_col(hmap, "lease type", "lease")
    col_eff = _find_col(hmap, "effective date", "eff date", "effective")
    col_asof = _find_col(hmap, "statement as of", "as of", "asof date")

    if col_pol is None or col_prem is None:
        raise ValueError(
            "Liability statement must include Policy Number and Total Annual/Written Premium columns."
        )

    parsed: dict[str, dict] = {}
    for row in rows[hdr_idx + 1 :]:
        raw_pol = str(_row_val(row, col_pol) or "").strip().upper()
        if not raw_pol or raw_pol in ("TOTAL", "GRAND TOTAL", "SUBTOTAL", "POLICY NUMBER"):
            continue
        derived = normalize_derived_policy(raw_pol)
        if not derived or len(derived) < 4:
            continue
        prem = _q2(_to_decimal(_row_val(row, col_prem), ZERO))
        if prem <= ZERO:
            continue
        parsed[derived] = {
            "derived_policy": derived,
            "policy_number": raw_pol[:40],
            "insured_name": str(_row_val(row, col_ins) or "").strip()[:150],
            "annual_premium": prem,
            "medallion_no": str(_row_val(row, col_med) or "").strip().upper()[:20],
            "lease_type": normalize_lease_type(str(_row_val(row, col_lt) or "")),
            "effective_date": _to_date(_row_val(row, col_eff)),
            "statement_as_of": _to_date(_row_val(row, col_asof)) or eastern_today(),
        }

    if not parsed:
        raise ValueError("No valid Liability policy rows found in the uploaded statement.")

    cfg = InsuranceSettings.get_solo()
    all_existing = list(LiabilityPolicy.objects.all())
    existing_by_pol: dict[str, LiabilityPolicy] = {
        p.policy_number.upper(): p for p in all_existing
    }
    existing_by_derived: dict[str, LiabilityPolicy] = {}
    for p in sorted(all_existing, key=lambda x: (not x.is_active, x.pk)):
        existing_by_derived.setdefault(p.derived_policy.upper(), p)

    before_active = [p for p in all_existing if p.is_active]
    before_count = len(before_active)
    before_total = _q2(sum((Decimal(p.annual_premium or ZERO) for p in before_active), ZERO))
    before_monthly_net = (
        _q4((before_total / Decimal(before_count)) * cfg.net_factor / TWELVE)
        if before_count > 0
        else Decimal("0.0000")
    )

    created_count = 0
    updated_count = 0
    projected_active: dict[str, Decimal] = {
        p.derived_policy.upper(): Decimal(p.annual_premium or ZERO) for p in before_active
    }
    for dkey, item in parsed.items():
        if item["policy_number"] in existing_by_pol or dkey in existing_by_derived:
            updated_count += 1
        else:
            created_count += 1
        projected_active[dkey] = item["annual_premium"]

    deactivated_keys = (
        [k for k in projected_active if k not in parsed] if deactivate_missing else []
    )
    for k in deactivated_keys:
        projected_active.pop(k, None)

    after_count = len(projected_active)
    after_total = _q2(sum(projected_active.values(), ZERO))
    after_monthly_net = (
        _q4((after_total / Decimal(after_count)) * cfg.net_factor / TWELVE)
        if after_count > 0
        else Decimal("0.0000")
    )

    if not dry_run:
        with transaction.atomic():
            for dkey, item in parsed.items():
                obj = existing_by_pol.get(item["policy_number"]) or existing_by_derived.get(dkey)
                if obj is None:
                    obj = LiabilityPolicy.objects.create(
                        carrier=infer_liability_carrier(item["policy_number"]),
                        derived_policy=dkey,
                        policy_number=item["policy_number"],
                        medallion_no=item["medallion_no"],
                        insured_name=item["insured_name"],
                        lease_type=item["lease_type"],
                        effective_date=item["effective_date"],
                        annual_premium=item["annual_premium"],
                        statement_as_of=item["statement_as_of"],
                        is_active=True,
                        updated_by=actor,
                    )
                    existing_by_pol[obj.policy_number.upper()] = obj
                    existing_by_derived[dkey] = obj
                else:
                    if item["policy_number"] not in existing_by_pol:
                        obj.policy_number = item["policy_number"]
                    if item["insured_name"]:
                        obj.insured_name = item["insured_name"]
                    if item["medallion_no"]:
                        obj.medallion_no = item["medallion_no"]
                    if item["lease_type"]:
                        obj.lease_type = item["lease_type"]
                    if item["effective_date"]:
                        obj.effective_date = item["effective_date"]
                    obj.annual_premium = item["annual_premium"]
                    obj.statement_as_of = item["statement_as_of"]
                    obj.is_active = True
                    if actor is not None:
                        obj.updated_by = actor
                    obj.save()

            if deactivate_missing and deactivated_keys:
                LiabilityPolicy.objects.filter(derived_policy__in=deactivated_keys).update(
                    is_active=False
                )

            cfg.last_liability_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(update_fields=["last_liability_upload_at", "updated_by", "updated_at"])

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="liability_statement",
                action="INSURANCE_LIABILITY_STATEMENT_IMPORTED",
                diff_json={
                    "filename": filename,
                    "created": created_count,
                    "updated": updated_count,
                    "deactivated": len(deactivated_keys),
                    "before_total": str(before_total),
                    "after_total": str(after_total),
                },
            )
        invalidate_insurance_cache()

    return {
        "statement_type": "liability",
        "statement_label": "Hereford Liability Policy Statement",
        "dry_run": dry_run,
        "parsed_count": len(parsed),
        "created_count": created_count,
        "updated_count": updated_count,
        "deactivated_count": len(deactivated_keys),
        "before_count": before_count,
        "after_count": after_count,
        "before_total_annual": before_total,
        "after_total_annual": after_total,
        "delta_annual": _q2(after_total - before_total),
        "before_monthly_net_per_car": before_monthly_net,
        "after_monthly_net_per_car": after_monthly_net,
        "sample_rows": list(parsed.values())[:10],
    }


def _import_wc_policy_rows(
    rows: list[list],
    *,
    deactivate_missing: bool,
    dry_run: bool,
    actor,
    filename: str,
) -> dict:
    hdr_idx, hmap = _locate_header_row(rows, ("policy", "pol annual", "annual premium"))
    col_pol = _find_col(hmap, "policy", "policy number", "wc policy")
    col_ins = _find_col(hmap, "insured name", "insured")
    col_plan = _find_col(hmap, "pay plan", "plan")
    col_prem = _find_col(hmap, "pol annual", "annual premium", "premium", "annual")
    col_cnt = _find_col(hmap, "medallion count", "medallions", "count", "cabs")
    col_eff = _find_col(hmap, "eff date", "effective date")
    col_mgmt = _find_col(hmap, "managco", "managing co", "managing")

    if col_pol is None or col_prem is None:
        raise ValueError(
            "Workers' Comp policy statement must include POLICY and POL_ANNUAL / Annual Premium columns."
        )

    parsed: dict[str, dict] = {}
    for row in rows[hdr_idx + 1 :]:
        pol_no = str(_row_val(row, col_pol) or "").strip().upper()
        if not pol_no or pol_no in ("TOTAL", "GRAND TOTAL", "POLICY"):
            continue
        prem = _q2(_to_decimal(_row_val(row, col_prem), ZERO))
        if prem <= ZERO:
            continue
        raw_cnt = _row_val(row, col_cnt)
        med_cnt = None
        if raw_cnt not in (None, ""):
            try:
                c_int = int(float(str(raw_cnt).strip()))
                if c_int > 0:
                    med_cnt = c_int
            except ValueError:
                pass
        eff_dt = _to_date(_row_val(row, col_eff))
        prev = parsed.get(pol_no)
        # For duplicate policy rows across policy years, keep the latest EFF_Date
        if prev is not None and prev.get("effective_date") and eff_dt and eff_dt < prev["effective_date"]:
            continue
        parsed[pol_no] = {
            "policy_number": pol_no[:40],
            "insured_name": str(_row_val(row, col_ins) or "").strip()[:150],
            "pay_plan": str(_row_val(row, col_plan) or "").strip().upper()[:30],
            "effective_date": eff_dt,
            "managing_co": str(_row_val(row, col_mgmt) or "").strip().upper()[:40],
            "annual_premium": prem,
            "medallion_count_override": med_cnt,
        }

    if not parsed:
        raise ValueError("No valid Workers' Comp policy rows found in the uploaded statement.")

    cfg = InsuranceSettings.get_solo()
    existing = {p.policy_number.upper(): p for p in WorkersCompPolicy.objects.all()}
    before_active = [p for p in existing.values() if p.is_active]
    before_count = len(before_active)
    before_total = _q2(sum((Decimal(p.annual_premium) for p in before_active), ZERO))

    created_count = 0
    updated_count = 0
    projected: dict[str, Decimal] = {p.policy_number.upper(): Decimal(p.annual_premium) for p in before_active}
    for pno, item in parsed.items():
        if pno in existing:
            updated_count += 1
        else:
            created_count += 1
        projected[pno] = item["annual_premium"]

    deactivated_keys = [k for k in projected if k not in parsed] if deactivate_missing else []
    for k in deactivated_keys:
        projected.pop(k, None)

    after_count = len(projected)
    after_total = _q2(sum(projected.values(), ZERO))

    if not dry_run:
        with transaction.atomic():
            for pno, item in parsed.items():
                obj = existing.get(pno)
                if obj is None:
                    is_elenitsa = is_default_fixed_weekly_policy(pno, item["insured_name"])
                    WorkersCompPolicy.objects.create(
                        policy_number=pno,
                        insured_name=item["insured_name"],
                        pay_plan=item["pay_plan"],
                        effective_date=item["effective_date"],
                        managing_co=item["managing_co"],
                        annual_premium=item["annual_premium"],
                        medallion_count_override=item["medallion_count_override"],
                        payment_schedule_mode=(
                            WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
                            if is_elenitsa
                            else WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL
                        ),
                        fixed_payment_amount=(
                            DEFAULT_ELENITSA_WEEKLY_AMOUNT if is_elenitsa else None
                        ),
                        is_active=True,
                        updated_by=actor,
                    )
                else:
                    if item["insured_name"]:
                        obj.insured_name = item["insured_name"]
                    if item["pay_plan"]:
                        obj.pay_plan = item["pay_plan"]
                    if item["effective_date"]:
                        obj.effective_date = item["effective_date"]
                    if item["managing_co"]:
                        obj.managing_co = item["managing_co"]
                    obj.annual_premium = item["annual_premium"]
                    if item["medallion_count_override"] is not None:
                        obj.medallion_count_override = item["medallion_count_override"]
                    obj.is_active = True
                    if actor is not None:
                        obj.updated_by = actor
                    obj.save()

            if deactivate_missing and deactivated_keys:
                WorkersCompPolicy.objects.filter(policy_number__in=deactivated_keys).update(
                    is_active=False
                )

            cfg.last_wc_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(update_fields=["last_wc_upload_at", "updated_by", "updated_at"])

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="wc_policy_statement",
                action="INSURANCE_WC_STATEMENT_IMPORTED",
                diff_json={
                    "filename": filename,
                    "created": created_count,
                    "updated": updated_count,
                    "deactivated": len(deactivated_keys),
                    "before_total": str(before_total),
                    "after_total": str(after_total),
                },
            )
        invalidate_insurance_cache()

    return {
        "statement_type": "wc_policy",
        "statement_label": "Hereford Workers' Comp Policy Statement",
        "dry_run": dry_run,
        "parsed_count": len(parsed),
        "created_count": created_count,
        "updated_count": updated_count,
        "deactivated_count": len(deactivated_keys),
        "before_count": before_count,
        "after_count": after_count,
        "before_total_annual": before_total,
        "after_total_annual": after_total,
        "delta_annual": _q2(after_total - before_total),
        "sample_rows": list(parsed.values())[:10],
    }


def _import_wc_due_rows(
    rows: list[list],
    *,
    dry_run: bool,
    actor,
    filename: str,
) -> dict:
    hdr_idx, hmap = _locate_header_row(rows, ("policy", "asof due amt", "poltotaldue", "can date"))
    col_pol = _find_col(hmap, "policy", "policy number")
    col_med = _find_col(hmap, "medallion", "medallion no")
    col_broker = _find_col(hmap, "broker")
    col_mgmt = _find_col(hmap, "managco", "managing co", "managing")
    col_ins = _find_col(hmap, "insured name", "insured")
    col_eff = _find_col(hmap, "eff date", "effective date")
    col_plan = _find_col(hmap, "pay plan")
    col_ann = _find_col(hmap, "pol annual", "annual")
    col_paid = _find_col(hmap, "paid amt", "paid")
    col_asof_due = _find_col(hmap, "asof due amt", "asof due")
    col_tot_due = _find_col(hmap, "poltotaldue", "pol total due", "total due")
    col_can_dt = _find_col(hmap, "can date", "cancel date")
    col_can_rsn = _find_col(hmap, "can reason", "cancel reason")
    col_can_pend = _find_col(hmap, "can pend", "pending cancel")
    col_last_inst = _find_col(hmap, "lastinst duedt", "last inst")
    col_next_inst = _find_col(hmap, "nextinst duedt", "next inst")
    col_asof_dt = _find_col(hmap, "asof date", "as of")

    if col_pol is None:
        raise ValueError("Workers' Comp Due statement must include a POLICY column.")

    cfg = InsuranceSettings.get_solo()
    excluded_cos = cfg.get_wc_excluded_managing_cos()
    lookup_maps = build_wc_medallion_lookup_maps()

    all_rows_parsed: list[dict] = []
    latest_policy_by_num: dict[str, dict] = {}
    zero_due_skipped = 0

    for row in rows[hdr_idx + 1 :]:
        pol_no = str(_row_val(row, col_pol) or "").strip().upper()
        if not pol_no or pol_no in ("TOTAL", "GRAND TOTAL", "POLICY"):
            continue
        managing_co = str(_row_val(row, col_mgmt) or "").strip().upper()[:40]
        insured_name = str(_row_val(row, col_ins) or "").strip()[:150]
        eff_dt = _to_date(_row_val(row, col_eff))
        pay_plan = str(_row_val(row, col_plan) or "").strip().upper()[:30]
        pol_annual = _q2(_to_decimal(_row_val(row, col_ann), ZERO))
        paid_amt = _q2(_to_decimal(_row_val(row, col_paid), ZERO))
        asof_due_amt = _q2(_to_decimal(_row_val(row, col_asof_due), ZERO))
        pol_total_due = _q2(_to_decimal(_row_val(row, col_tot_due), ZERO))
        can_date = _to_date(_row_val(row, col_can_dt))
        can_reason = str(_row_val(row, col_can_rsn) or "").strip()[:120]
        can_pend = str(_row_val(row, col_can_pend) or "").strip()[:60]
        last_inst = _to_date(_row_val(row, col_last_inst))
        next_inst = _to_date(_row_val(row, col_next_inst))
        asof_dt = _to_date(_row_val(row, col_asof_dt))

        # Track latest EFF_Date per policy number for WorkersCompPolicy upsert
        if pol_annual > ZERO and (not managing_co or managing_co not in excluded_cos):
            prev_pol = latest_policy_by_num.get(pol_no)
            prev_eff = prev_pol.get("effective_date") if prev_pol else None
            if prev_pol is None or (eff_dt is not None and (prev_eff is None or eff_dt >= prev_eff)):
                latest_policy_by_num[pol_no] = {
                    "policy_number": pol_no[:40],
                    "insured_name": insured_name,
                    "pay_plan": pay_plan,
                    "effective_date": eff_dt,
                    "managing_co": managing_co,
                    "annual_premium": pol_annual,
                }

        # Skip $0.00 / credit rows from open due items (unless there is a pending cancellation flag)
        if asof_due_amt <= ZERO and not (can_date or can_pend):
            zero_due_skipped += 1
            continue

        raw_med = str(_row_val(row, col_med) or "").strip() if col_med is not None else ""
        resolved_med, match_src = resolve_wc_medallion(
            pol_no, insured_name, raw_med, lookup_maps
        )

        all_rows_parsed.append(
            {
                "policy_number": pol_no[:40],
                "medallion_no": resolved_med[:20],
                "medallion_match_source": match_src,
                "broker": str(_row_val(row, col_broker) or "").strip()[:40],
                "managing_co": managing_co,
                "insured_name": insured_name,
                "eff_date": eff_dt,
                "pay_plan": pay_plan,
                "pol_annual": pol_annual,
                "paid_amt": paid_amt,
                "asof_due_amt": asof_due_amt,
                "pol_total_due": pol_total_due,
                "can_date": can_date,
                "can_reason": can_reason,
                "can_pend": can_pend,
                "last_inst_due_dt": last_inst,
                "next_inst_due_dt": next_inst,
                "asof_date": asof_dt,
            }
        )

    # Project WorkersCompPolicy upserts (never deactivate policies omitted from a Due report)
    existing_wc_policies = {
        p.policy_number.upper(): p for p in WorkersCompPolicy.objects.all()
    }
    policies_created = 0
    policies_updated = 0
    projected_policies: dict[str, WorkersCompPolicy] = dict(existing_wc_policies)

    for pno, pdata in latest_policy_by_num.items():
        existing_obj = existing_wc_policies.get(pno)
        if existing_obj is None:
            policies_created += 1
            is_elenitsa = is_default_fixed_weekly_policy(pno, pdata["insured_name"])
            projected_policies[pno] = WorkersCompPolicy(
                policy_number=pno,
                insured_name=pdata["insured_name"],
                pay_plan=pdata["pay_plan"],
                effective_date=pdata["effective_date"],
                managing_co=pdata["managing_co"],
                annual_premium=pdata["annual_premium"],
                payment_schedule_mode=(
                    WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
                    if is_elenitsa
                    else WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL
                ),
                fixed_payment_amount=(
                    DEFAULT_ELENITSA_WEEKLY_AMOUNT if is_elenitsa else None
                ),
                is_active=True,
            )
        else:
            # Skip updating if existing policy has a newer effective_date on file
            if (
                existing_obj.effective_date
                and pdata["effective_date"]
                and pdata["effective_date"] < existing_obj.effective_date
            ):
                continue
            changed = (
                _q2(existing_obj.annual_premium) != pdata["annual_premium"]
                or (pdata["insured_name"] and existing_obj.insured_name != pdata["insured_name"])
                or (pdata["pay_plan"] and existing_obj.pay_plan != pdata["pay_plan"])
                or (pdata["effective_date"] and existing_obj.effective_date != pdata["effective_date"])
                or (pdata["managing_co"] and existing_obj.managing_co != pdata["managing_co"])
            )
            if changed:
                policies_updated += 1
            # Build projected copy for dry-run target calculation
            proj_copy = WorkersCompPolicy(
                policy_number=existing_obj.policy_number,
                insured_name=pdata["insured_name"] or existing_obj.insured_name,
                pay_plan=pdata["pay_plan"] or existing_obj.pay_plan,
                effective_date=pdata["effective_date"] or existing_obj.effective_date,
                managing_co=pdata["managing_co"] or existing_obj.managing_co,
                annual_premium=pdata["annual_premium"],
                payment_schedule_mode=existing_obj.payment_schedule_mode,
                fixed_payment_amount=existing_obj.fixed_payment_amount,
                is_active=existing_obj.is_active,
            )
            projected_policies[pno] = proj_copy

    today = eastern_today()
    preview_entries = []
    for item in all_rows_parsed:
        tmp = WorkersCompDueItem(
            policy_number=item["policy_number"],
            eff_date=item["eff_date"],
            pol_annual=item["pol_annual"],
            paid_amt=item["paid_amt"],
            next_inst_due_dt=item["next_inst_due_dt"],
            can_date=item["can_date"],
        )
        preview_entries.append(
            {
                **item,
                "pay_amount": item["asof_due_amt"],
                "effective_due_date": tmp.get_computed_due_date(as_of=today),
                "is_excluded": False,
                "excluded_reason": "",
            }
        )

    active_projected_policies = {
        k: v for k, v in projected_policies.items() if v.is_active
    }
    batch_plan = plan_wc_due_batches(
        preview_entries,
        policies_by_num=active_projected_policies,
        cfg=cfg,
        as_of=today,
    )

    before_open = WorkersCompDueItem.objects.filter(is_resolved=False).count()
    preserved_resolved = WorkersCompDueItem.objects.filter(is_resolved=True).count()
    total_asof_due = _q2(sum((r["asof_due_amt"] for r in all_rows_parsed), ZERO))
    pending_cancels = sum(1 for r in all_rows_parsed if r["can_date"] or r["can_pend"])
    unmatched_medallions = sum(
        1
        for r in (
            batch_plan["asap_items"]
            + [it for b in batch_plan["scheduled_batches"] for it in b["items"]]
        )
        if not (r.get("medallion_no") or "").strip()
    )

    if not dry_run:
        with transaction.atomic():
            # 1. Upsert WorkersCompPolicy records (latest EFF_Date, never deactivating omitted policies)
            for pno, pdata in latest_policy_by_num.items():
                obj = existing_wc_policies.get(pno)
                if obj is None:
                    is_elenitsa = is_default_fixed_weekly_policy(pno, pdata["insured_name"])
                    WorkersCompPolicy.objects.create(
                        policy_number=pno,
                        insured_name=pdata["insured_name"],
                        pay_plan=pdata["pay_plan"],
                        effective_date=pdata["effective_date"],
                        managing_co=pdata["managing_co"],
                        annual_premium=pdata["annual_premium"],
                        payment_schedule_mode=(
                            WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
                            if is_elenitsa
                            else WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL
                        ),
                        fixed_payment_amount=(
                            DEFAULT_ELENITSA_WEEKLY_AMOUNT if is_elenitsa else None
                        ),
                        is_active=True,
                        updated_by=actor,
                    )
                else:
                    if (
                        obj.effective_date
                        and pdata["effective_date"]
                        and pdata["effective_date"] < obj.effective_date
                    ):
                        continue
                    if pdata["insured_name"]:
                        obj.insured_name = pdata["insured_name"]
                    if pdata["pay_plan"]:
                        obj.pay_plan = pdata["pay_plan"]
                    if pdata["effective_date"]:
                        obj.effective_date = pdata["effective_date"]
                    if pdata["managing_co"]:
                        obj.managing_co = pdata["managing_co"]
                    obj.annual_premium = pdata["annual_premium"]
                    if actor is not None:
                        obj.updated_by = actor
                    obj.save()

            # 2. Replace only open unresolved due rows & DRAFT batches; preserve PAID/resolved history
            WorkersCompDueItem.objects.filter(is_resolved=False).delete()
            WcPaymentBatch.objects.filter(status=WcPaymentBatch.Status.DRAFT).delete()
            WorkersCompDueItem.objects.bulk_create(
                [WorkersCompDueItem(**item, is_resolved=False) for item in all_rows_parsed]
            )

            # 3. Auto-build Draft Payment Batches (ASAP + Semi-Monthly + Fixed Weekly + Excluded)
            rebuild_draft_wc_batches(actor=actor, as_of=today, write_audit=False)

            cfg.last_wc_due_upload_at = timezone.now()
            cfg.last_wc_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(
                update_fields=[
                    "last_wc_due_upload_at",
                    "last_wc_upload_at",
                    "updated_by",
                    "updated_at",
                ]
            )

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="wc_due_statement",
                action="INSURANCE_WC_DUE_IMPORTED",
                diff_json={
                    "filename": filename,
                    "before_open": before_open,
                    "after_open": len(all_rows_parsed),
                    "zero_due_skipped": zero_due_skipped,
                    "preserved_resolved": preserved_resolved,
                    "policies_created": policies_created,
                    "policies_updated": policies_updated,
                    "total_asof_due": str(total_asof_due),
                    "scheduled_batches": len(batch_plan["scheduled_batches"]),
                    "asap_count": len(batch_plan["asap_items"]),
                    "fixed_weekly_count": len(batch_plan["fixed_weekly_items"]),
                    "excluded_count": len(batch_plan["excluded_items"]),
                },
            )
        invalidate_insurance_cache()

    return {
        "statement_type": "wc_due",
        "statement_label": "Hereford Workers' Comp Due & Batch Invoice Update",
        "dry_run": dry_run,
        "parsed_count": len(all_rows_parsed),
        "zero_due_skipped_count": zero_due_skipped,
        "before_count": before_open,
        "after_count": len(all_rows_parsed),
        "preserved_resolved_count": preserved_resolved,
        "policies_created_count": policies_created,
        "policies_updated_count": policies_updated,
        "total_asof_due": total_asof_due,
        "pending_cancellations": pending_cancels,
        "unmatched_medallions_count": unmatched_medallions,
        "batch_plan": {
            "target_cap": batch_plan["target_cap"],
            "target_low": batch_plan["target_low"],
            "target_high": batch_plan["target_high"],
            "asap_count": len(batch_plan["asap_items"]),
            "asap_total": batch_plan["asap_total"],
            "scheduled_batches": [
                {
                    "name": b["name"],
                    "pay_date": b["pay_date"],
                    "count": len(b["items"]),
                    "total": b["total"],
                    "pct_of_target": b["pct_of_target"],
                    "within_tolerance": b["within_tolerance"],
                    "late_risk_count": b["late_risk_count"],
                }
                for b in batch_plan["scheduled_batches"]
            ],
            "deferred_count": len(batch_plan["deferred_items"]),
            "deferred_total": batch_plan["deferred_total"],
            "fixed_weekly_count": len(batch_plan["fixed_weekly_items"]),
            "fixed_weekly_total_asof": batch_plan["fixed_weekly_total_asof"],
            "excluded_count": len(batch_plan["excluded_items"]),
            "excluded_total_asof": batch_plan["excluded_total_asof"],
        },
        "sample_rows": all_rows_parsed[:10],
    }


# ============================================================================
# 2. Superuser Initial Full Workbook Preloaders (Insurance.xlsx & WC.xlsx)
# ============================================================================

def _find_sheet(sheet_map: dict[str, tuple[str, str]], *prefixes: str) -> tuple[str, str] | None:
    for pref in prefixes:
        p = pref.strip().lower()
        if p in sheet_map:
            return sheet_map[p]
    for pref in prefixes:
        p = pref.strip().lower()
        for key, val in sheet_map.items():
            if key.startswith(p) or p in key:
                return val
    return None


def preload_insurance_workbook(
    file_source,
    *,
    dry_run: bool = True,
    actor=None,
) -> dict:
    """
    Streaming preloader for `Insurance.xlsx`:
    - Insurance Policies -> LiabilityPolicy
    - Fleet Medallion Insurance Polic* -> MedallionInsuranceLink (liability policy + lease type)
    - Workers Comp Due -> WorkersCompDueItem
    - All Current Drivers -> MedallionInsuranceLink (bekmans_lease_note + primary driver)
    - SURCHARGES_QML / Surcharge Worksheet -> MedallionSurcharge (structured codes + exp dates)
    - Sheet37 -> optional workbook benchmark comparison
    """
    zf_arg = io.BytesIO(file_source) if isinstance(file_source, bytes) else file_source
    with zipfile.ZipFile(zf_arg, "r") as zf:
        shared = _load_shared_strings(zf)
        sheets = _get_xlsx_sheet_targets(zf)
        sheet_map = {name.strip().lower(): (name, target) for name, target in sheets}

        loaded_sheets: list[str] = []
        liab_rows: list[list] = []
        fleet_pol_rows: list[list] = []
        wc_due_rows: list[list] = []
        drivers_rows: list[list] = []
        surcharges_rows: list[list] = []
        sheet37_rows: list[list] = []
        ddc_rows: list[list] = []
        not_approved_rows: list[list] = []
        accidents_rows: list[list] = []
        peters_rows: list[list] = []

        for label, prefixes, bucket in (
            ("liability", ("insurance policies",), liab_rows),
            ("fleet_links", ("fleet medallion insurance polic", "fleet medallion insurance"), fleet_pol_rows),
            ("wc_due", ("workers comp due", "wc due"), wc_due_rows),
            ("drivers", ("all current drivers", "current drivers"), drivers_rows),
            ("surcharges", ("surcharges_qml", "surcharge worksheet"), surcharges_rows),
            ("sheet37", ("sheet37",), sheet37_rows),
            ("ddc", ("ddc list",), ddc_rows),
            ("not_approved", ("not approved drivers", "not approved"), not_approved_rows),
            ("accidents", ("accidents raw",), accidents_rows),
            ("peters_list", ("peterslist", "peter's list", "peters list"), peters_rows),
        ):
            found = _find_sheet(sheet_map, *prefixes)
            if found:
                loaded_sheets.append(found[0])
                bucket.extend(_iter_xlsx_sheet_rows(zf, found[1], shared))

    if not loaded_sheets:
        raise ValueError("No recognized Insurance.xlsx sheets found in workbook.")

    # Parse Medallion -> Liability Policy + Lease Type links
    links_parsed: dict[str, dict] = {}
    med_by_derived: dict[str, str] = {}
    if fleet_pol_rows:
        h_idx, hmap = _locate_header_row(fleet_pol_rows, ("medallion", "policy"))
        c_med = _find_col(hmap, "medallion", "medallion no")
        c_pol = _find_col(hmap, "ins policy", "policy number", "liability policy", "policy")
        c_eff = _find_col(hmap, "effective", "eff date", "policy from")
        c_lt = _find_col(hmap, "lease type", "lease")
        for row in fleet_pol_rows[h_idx + 1 :]:
            med = str(_row_val(row, c_med) or "").strip().upper()[:20]
            if not med or med in ("MEDALLION", "TOTAL"):
                continue
            pol = normalize_derived_policy(str(_row_val(row, c_pol) or ""))
            lt = normalize_lease_type(str(_row_val(row, c_lt) or ""))
            eff = _to_date(_row_val(row, c_eff))
            links_parsed[med] = {
                "medallion_no": med,
                "liability_policy_no": pol,
                "liability_effective_date": eff,
                "lease_type": lt,
                "bekmans_lease_note": "",
                "bekmans_primary_driver_name": "",
                "bekmans_primary_hack": "",
            }
            if pol:
                med_by_derived.setdefault(pol, med)

    # Enrich MedallionInsuranceLink from All Current Drivers (fallback lease notes & driver info)
    if drivers_rows:
        h_idx, hmap = _locate_header_row(drivers_rows, ("medallion", "driver", "note"))
        c_med = _find_col(hmap, "medallion", "medallion no")
        c_name = _find_col(hmap, "driver name", "drname", "name")
        c_hack = _find_col(hmap, "hack", "prof lic", "tlc")
        c_lt = _find_col(hmap, "lease type", "lease")
        c_note = _find_col(hmap, "note", "lease note", "comments")
        for row in drivers_rows[h_idx + 1 :]:
            med = str(_row_val(row, c_med) or "").strip().upper()[:20]
            if not med or med in ("MEDALLION", "TOTAL"):
                continue
            entry = links_parsed.setdefault(
                med,
                {
                    "medallion_no": med,
                    "liability_policy_no": "",
                    "liability_effective_date": None,
                    "lease_type": "",
                    "bekmans_lease_note": "",
                    "bekmans_primary_driver_name": "",
                    "bekmans_primary_hack": "",
                },
            )
            lt = normalize_lease_type(str(_row_val(row, c_lt) or ""))
            if lt and not entry["lease_type"]:
                entry["lease_type"] = lt
            note = str(_row_val(row, c_note) or "").strip()
            if note:
                entry["bekmans_lease_note"] = (
                    f"{entry['bekmans_lease_note']} | {note}" if entry["bekmans_lease_note"] else note
                )
            dname = str(_row_val(row, c_name) or "").strip()[:150]
            dhack = str(_row_val(row, c_hack) or "").strip().upper()[:40]
            if dname and not entry["bekmans_primary_driver_name"]:
                entry["bekmans_primary_driver_name"] = dname
            if dhack and not entry["bekmans_primary_hack"]:
                entry["bekmans_primary_hack"] = dhack

    # Parse Liability Policies
    liab_parsed: dict[str, dict] = {}
    if liab_rows:
        h_idx, hmap = _locate_header_row(liab_rows, ("policy", "annual premium", "written premium"))
        c_pol = _find_col(hmap, "policy number", "policy #", "policy")
        c_ins = _find_col(hmap, "insured name", "insured")
        c_prem = _find_col(
            hmap, "total annual premium", "total written premium", "annual premium", "premium"
        )
        c_med = _find_col(hmap, "medallion", "medallion no")
        c_lt = _find_col(hmap, "lease type", "lease")
        c_eff = _find_col(hmap, "effective date", "eff date")
        for row in liab_rows[h_idx + 1 :]:
            raw_pol = str(_row_val(row, c_pol) or "").strip().upper()
            if not raw_pol or raw_pol in ("TOTAL", "GRAND TOTAL", "POLICY NUMBER"):
                continue
            derived = normalize_derived_policy(raw_pol)
            if len(derived) < 4:
                continue
            prem = _q2(_to_decimal(_row_val(row, c_prem), ZERO))
            if prem <= ZERO:
                continue
            med = str(_row_val(row, c_med) or "").strip().upper()[:20] or med_by_derived.get(derived, "")
            lt = normalize_lease_type(str(_row_val(row, c_lt) or ""))
            if not lt and med and med in links_parsed:
                lt = links_parsed[med]["lease_type"]
            liab_parsed[derived] = {
                "derived_policy": derived,
                "policy_number": raw_pol[:40],
                "medallion_no": med,
                "insured_name": str(_row_val(row, c_ins) or "").strip()[:150],
                "lease_type": lt,
                "effective_date": _to_date(_row_val(row, c_eff)),
                "annual_premium": prem,
                "statement_as_of": eastern_today(),
            }

    # Parse Workers Comp Due
    wc_due_parsed: list[dict] = []
    if wc_due_rows:
        due_preview = _import_wc_due_rows(wc_due_rows, dry_run=True, actor=actor, filename="Insurance.xlsx")
        wc_due_parsed = due_preview.get("sample_rows", [])
        # Re-extract all rows cleanly
        h_idx, hmap = _locate_header_row(wc_due_rows, ("policy", "asof due amt", "poltotaldue"))
        col_pol = _find_col(hmap, "policy", "policy number")
        col_med = _find_col(hmap, "medallion", "medallion no")
        col_broker = _find_col(hmap, "broker")
        col_mgmt = _find_col(hmap, "managco", "managing co", "managing")
        col_ins = _find_col(hmap, "insured name", "insured")
        col_eff = _find_col(hmap, "eff date", "effective date")
        col_plan = _find_col(hmap, "pay plan")
        col_ann = _find_col(hmap, "pol annual", "annual")
        col_paid = _find_col(hmap, "paid amt", "paid")
        col_asof_due = _find_col(hmap, "asof due amt", "asof due")
        col_tot_due = _find_col(hmap, "poltotaldue", "pol total due", "total due")
        col_can_dt = _find_col(hmap, "can date", "cancel date")
        col_can_rsn = _find_col(hmap, "can reason", "cancel reason")
        col_can_pend = _find_col(hmap, "can pend", "pending cancel")
        col_last_inst = _find_col(hmap, "lastinst duedt", "last inst")
        col_next_inst = _find_col(hmap, "nextinst duedt", "next inst")
        col_asof_dt = _find_col(hmap, "asof date", "as of")
        wc_due_parsed = []
        if col_pol is not None:
            for row in wc_due_rows[h_idx + 1 :]:
                pol_no = str(_row_val(row, col_pol) or "").strip().upper()
                if not pol_no or pol_no in ("TOTAL", "GRAND TOTAL", "POLICY"):
                    continue
                wc_due_parsed.append(
                    {
                        "policy_number": pol_no[:40],
                        "medallion_no": normalize_medallion_excel(str(_row_val(row, col_med) or ""))[:20],
                        "broker": str(_row_val(row, col_broker) or "").strip()[:40],
                        "managing_co": str(_row_val(row, col_mgmt) or "").strip().upper()[:40],
                        "insured_name": str(_row_val(row, col_ins) or "").strip()[:150],
                        "eff_date": _to_date(_row_val(row, col_eff)),
                        "pay_plan": str(_row_val(row, col_plan) or "").strip().upper()[:30],
                        "pol_annual": _q2(_to_decimal(_row_val(row, col_ann), ZERO)),
                        "paid_amt": _q2(_to_decimal(_row_val(row, col_paid), ZERO)),
                        "asof_due_amt": _q2(_to_decimal(_row_val(row, col_asof_due), ZERO)),
                        "pol_total_due": _q2(_to_decimal(_row_val(row, col_tot_due), ZERO)),
                        "can_date": _to_date(_row_val(row, col_can_dt)),
                        "can_reason": str(_row_val(row, col_can_rsn) or "").strip()[:120],
                        "can_pend": str(_row_val(row, col_can_pend) or "").strip()[:60],
                        "last_inst_due_dt": _to_date(_row_val(row, col_last_inst)),
                        "next_inst_due_dt": _to_date(_row_val(row, col_next_inst)),
                        "asof_date": _to_date(_row_val(row, col_asof_dt)),
                    }
                )

    # Parse structured Surcharges from SURCHARGES_QML / Surcharge Worksheet
    surcharges_parsed: list[dict] = []
    if surcharges_rows:
        h_idx, hmap = _locate_header_row(surcharges_rows, ("medallion", "surcharge", "weekly", "reason"))
        c_med = _find_col(hmap, "medallion", "medallion no")
        c_drv = _find_col(hmap, "driver name", "driver")
        c_hack = _find_col(hmap, "hack", "prof lic")
        c_amt = _find_col(hmap, "weekly amount", "qml surcharge", "surcharge", "weekly", "amount")
        c_rsn = _find_col(hmap, "reason", "notes", "detail", "comment")
        c_exp = _find_col(hmap, "expiration", "exp date", "end date")
        c_nq = _find_col(hmap, "new quote", "quote")
        if c_med is not None:
            for row in surcharges_rows[h_idx + 1 :]:
                med = str(_row_val(row, c_med) or "").strip().upper()[:20]
                if not med or med in ("MEDALLION", "TOTAL", "GRAND TOTAL"):
                    continue
                wk_amt = _q2(_to_decimal(_row_val(row, c_amt), ZERO))
                raw_rsn = str(_row_val(row, c_rsn) or "").strip()[:255]
                raw_nq = _to_decimal(_row_val(row, c_nq), ZERO)
                if wk_amt <= ZERO and raw_nq <= ZERO:
                    continue
                codes, embedded_exp = extract_surcharge_reasons_and_expiration(raw_rsn)
                exp_dt = _to_date(_row_val(row, c_exp)) or embedded_exp
                surcharges_parsed.append(
                    {
                        "medallion_no": med,
                        "driver_name": str(_row_val(row, c_drv) or "").strip()[:150],
                        "driver_hack": str(_row_val(row, c_hack) or "").strip().upper()[:40],
                        "reason_codes": codes,
                        "reason_detail": raw_rsn,
                        "weekly_amount": wk_amt,
                        "is_new_quote_pending": raw_nq > ZERO,
                        "new_quote_annual": _q2(raw_nq) if raw_nq > ZERO else None,
                        "effective_date": eastern_today(),
                        "expiration_date": exp_dt,
                    }
                )

    # Phase 2 sheets parsing
    ddc_parsed = _parse_ddc_rows(ddc_rows) if ddc_rows else []
    not_approved_parsed = _parse_not_approved_rows(not_approved_rows) if not_approved_rows else []
    accidents_parsed = (
        _parse_accident_rows(accidents_rows, source=AccidentRecord.Source.WORKBOOK)
        if accidents_rows
        else []
    )
    peters_parsed = _parse_peters_list_rows(peters_rows) if peters_rows else []

    # Extract optional Sheet37 workbook benchmark values
    wb_benchmark: dict[str, Decimal | None] = {
        "total_annual_premium": None,
        "monthly_net_per_car": None,
    }
    for row in sheet37_rows:
        label = " ".join(str(c or "").strip().lower() for c in row[:2])
        nums = [_to_decimal(c, ZERO) for c in row[1:] if _to_decimal(c, ZERO) > ZERO]
        if not nums:
            continue
        if "total" in label and nums[0] > Decimal("100000"):
            wb_benchmark["total_annual_premium"] = _q2(nums[0])
        elif ("net" in label or "monthly" in label or "per car" in label or "commission" in label) and Decimal("200") <= nums[0] <= Decimal("2000"):
            wb_benchmark["monthly_net_per_car"] = _q4(nums[0])

    cfg = InsuranceSettings.get_solo()
    proj_count = len(liab_parsed)
    proj_total = _q2(sum((r["annual_premium"] for r in liab_parsed.values()), ZERO))
    proj_monthly_net = (
        _q4((proj_total / Decimal(proj_count)) * cfg.net_factor / TWELVE)
        if proj_count > 0
        else Decimal("0.0000")
    )

    if not dry_run:
        with transaction.atomic():
            for dkey, item in liab_parsed.items():
                LiabilityPolicy.objects.update_or_create(
                    policy_number=item["policy_number"],
                    defaults={
                        "carrier": infer_liability_carrier(item["policy_number"]),
                        "derived_policy": dkey,
                        "medallion_no": item["medallion_no"],
                        "insured_name": item["insured_name"],
                        "lease_type": item["lease_type"],
                        "effective_date": item["effective_date"],
                        "annual_premium": item["annual_premium"],
                        "statement_as_of": item["statement_as_of"],
                        "is_active": True,
                        "updated_by": actor,
                    },
                )

            for med, item in links_parsed.items():
                lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=med)
                if item["liability_policy_no"]:
                    lnk.liability_policy_no = item["liability_policy_no"]
                if item["liability_effective_date"]:
                    lnk.liability_effective_date = item["liability_effective_date"]
                if item["lease_type"]:
                    lnk.lease_type = item["lease_type"]
                if item["bekmans_lease_note"]:
                    lnk.bekmans_lease_note = item["bekmans_lease_note"]
                if item["bekmans_primary_driver_name"]:
                    lnk.bekmans_primary_driver_name = item["bekmans_primary_driver_name"]
                if item["bekmans_primary_hack"]:
                    lnk.bekmans_primary_hack = item["bekmans_primary_hack"]
                lnk.source = MedallionInsuranceLink.Source.WORKBOOK
                lnk.save()

            if wc_due_parsed:
                WorkersCompDueItem.objects.filter(is_resolved=False).delete()
                WorkersCompDueItem.objects.bulk_create(
                    [WorkersCompDueItem(**item, is_resolved=False) for item in wc_due_parsed]
                )

            # Idempotent surcharge preload: skip exact active duplicates
            existing_sc_keys = {
                (
                    s.medallion_no.upper(),
                    s.driver_hack.upper(),
                    _q2(s.weekly_amount),
                    (s.reason_detail or "").strip().lower(),
                )
                for s in MedallionSurcharge.objects.filter(status=MedallionSurcharge.Status.ACTIVE)
            }
            for sc in surcharges_parsed:
                key = (
                    sc["medallion_no"].upper(),
                    sc["driver_hack"].upper(),
                    _q2(sc["weekly_amount"]),
                    sc["reason_detail"].strip().lower(),
                )
                if key in existing_sc_keys:
                    continue
                MedallionSurcharge.objects.create(
                    **sc,
                    status=MedallionSurcharge.Status.ACTIVE,
                    created_by=actor,
                    updated_by=actor,
                )
                existing_sc_keys.add(key)

            cfg.last_liability_upload_at = timezone.now()
            if wc_due_parsed:
                cfg.last_wc_due_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(update_fields=["last_liability_upload_at", "last_wc_due_upload_at", "updated_by", "updated_at"])

            # Phase 2 commits (idempotent)
            for item in ddc_parsed:
                existing_ddc = None
                if item["driver_hack"]:
                    existing_ddc = DdcComplianceItem.objects.filter(
                        driver_hack=item["driver_hack"]
                    ).first()
                if existing_ddc is None:
                    existing_ddc = DdcComplianceItem.objects.filter(
                        driver_name__iexact=item["driver_name"],
                        medallion_no=item["medallion_no"],
                    ).first()
                if existing_ddc is None:
                    DdcComplianceItem.objects.create(
                        **item,
                        created_by=actor,
                        updated_by=actor,
                    )
                else:
                    for fld in ("medallion_no", "driver_hack", "driver_name", "status", "first_requested_date", "last_contacted_date", "contact_history", "notes"):
                        if item[fld]:
                            setattr(existing_ddc, fld, item[fld])
                    existing_ddc.updated_by = actor
                    existing_ddc.save()

            for item in not_approved_parsed:
                NotApprovedDriver.objects.update_or_create(
                    driver_hack=item["driver_hack"],
                    defaults={
                        "driver_name": item["driver_name"],
                        "medallion_no": item["medallion_no"],
                        "declined_date": item["declined_date"],
                        "reason": item["reason"],
                        "disposition": item["disposition"],
                        "notes": item["notes"],
                        "updated_by": actor,
                    },
                )

            if accidents_parsed:
                AccidentRecord.objects.bulk_create(
                    [AccidentRecord(**item, created_by=actor) for item in accidents_parsed],
                    ignore_conflicts=True,
                )

            for item in peters_parsed:
                DriverWatchListEntry.objects.update_or_create(
                    driver_hack=item["driver_hack"],
                    defaults={
                        "driver_name": item["driver_name"],
                        "driver_role": item["driver_role"],
                        "baseline_accidents": item["baseline_accidents"],
                        "baseline_date": item["baseline_date"],
                        "status": item["status"],
                        "note_1": item["note_1"],
                        "note_2": item["note_2"],
                        "note_3": item["note_3"],
                        "updated_by": actor,
                    },
                )

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="insurance_workbook",
                action="INSURANCE_WORKBOOK_PRELOADED",
                diff_json={
                    "loaded_sheets": loaded_sheets,
                    "liability_policies": len(liab_parsed),
                    "medallion_links": len(links_parsed),
                    "wc_due_items": len(wc_due_parsed),
                    "surcharges": len(surcharges_parsed),
                    "ddc_items": len(ddc_parsed),
                    "not_approved_drivers": len(not_approved_parsed),
                    "accidents": len(accidents_parsed),
                    "peters_watch_list": len(peters_parsed),
                    "total_annual_premium": str(proj_total),
                },
            )
        invalidate_insurance_cache()

    return {
        "workbook_type": "insurance_xlsx",
        "dry_run": dry_run,
        "loaded_sheets": loaded_sheets,
        "counts": {
            "liability_policies": len(liab_parsed),
            "medallion_links": len(links_parsed),
            "wc_due_items": len(wc_due_parsed),
            "surcharges": len(surcharges_parsed),
            "ddc_items": len(ddc_parsed),
            "not_approved_drivers": len(not_approved_parsed),
            "accidents": len(accidents_parsed),
            "peters_watch_list": len(peters_parsed),
        },
        "projected": {
            "total_annual_premium": proj_total,
            "monthly_net_per_car": proj_monthly_net,
        },
        "workbook_benchmark": wb_benchmark,
    }


def preload_wc_workbook(
    file_source,
    *,
    dry_run: bool = True,
    actor=None,
) -> dict:
    """
    Streaming preloader for `Workers Comp Policies.xlsx`:
    - WC WORKSHEET -> WorkersCompPolicy
    - FLEET INFO -> MedallionInsuranceLink.wc_policy_no
    """
    zf_arg = io.BytesIO(file_source) if isinstance(file_source, bytes) else file_source
    with zipfile.ZipFile(zf_arg, "r") as zf:
        shared = _load_shared_strings(zf)
        sheets = _get_xlsx_sheet_targets(zf)
        sheet_map = {name.strip().lower(): (name, target) for name, target in sheets}

        loaded_sheets: list[str] = []
        wc_rows: list[list] = []
        fleet_rows: list[list] = []

        wc_sheet = _find_sheet(sheet_map, "wc worksheet", "wc policies", "workers comp")
        if wc_sheet:
            loaded_sheets.append(wc_sheet[0])
            wc_rows.extend(_iter_xlsx_sheet_rows(zf, wc_sheet[1], shared))

        fleet_sheet = _find_sheet(sheet_map, "fleet info", "fleet")
        if fleet_sheet:
            loaded_sheets.append(fleet_sheet[0])
            fleet_rows.extend(_iter_xlsx_sheet_rows(zf, fleet_sheet[1], shared))

    if not loaded_sheets:
        raise ValueError("No recognized Workers Comp Policies.xlsx sheets found in workbook.")

    # Optional H1 total benchmark from row 0 of WC WORKSHEET
    wb_total_benchmark: Decimal | None = None
    if wc_rows and len(wc_rows[0]) >= 8:
        cand = _to_decimal(wc_rows[0][7], ZERO)
        if cand > Decimal("10000"):
            wb_total_benchmark = _q2(cand)

    policies_parsed: dict[str, dict] = {}
    if wc_rows:
        h_idx, hmap = _locate_header_row(wc_rows, ("policy", "pol annual", "annual premium"))
        c_pol = _find_col(hmap, "policy", "policy number")
        c_ins = _find_col(hmap, "insured name", "insured")
        c_plan = _find_col(hmap, "pay plan", "plan")
        c_prem = _find_col(hmap, "pol annual", "annual premium", "annual", "premium")
        c_cnt = _find_col(hmap, "medallion count", "medallions", "count")
        if c_pol is not None and c_prem is not None:
            for row in wc_rows[h_idx + 1 :]:
                pno = str(_row_val(row, c_pol) or "").strip().upper()
                if not pno or pno in ("TOTAL", "GRAND TOTAL", "POLICY"):
                    continue
                prem = _q2(_to_decimal(_row_val(row, c_prem), ZERO))
                if prem <= ZERO:
                    continue
                med_cnt = None
                raw_cnt = _row_val(row, c_cnt)
                if raw_cnt not in (None, ""):
                    try:
                        c_int = int(float(str(raw_cnt).strip()))
                        if c_int > 0:
                            med_cnt = c_int
                    except ValueError:
                        pass
                policies_parsed[pno] = {
                    "policy_number": pno[:40],
                    "insured_name": str(_row_val(row, c_ins) or "").strip()[:150],
                    "pay_plan": str(_row_val(row, c_plan) or "").strip().upper()[:30],
                    "annual_premium": prem,
                    "medallion_count_override": med_cnt,
                }

    fleet_links: dict[str, str] = {}
    if fleet_rows:
        h_idx, hmap = _locate_header_row(fleet_rows, ("medallion", "wc policy", "policy"))
        c_med = _find_col(hmap, "medallion", "medallion no")
        c_pol = _find_col(hmap, "wc policy", "wcomp policy", "policy number", "policy")
        if c_med is not None and c_pol is not None:
            for row in fleet_rows[h_idx + 1 :]:
                med = str(_row_val(row, c_med) or "").strip().upper()[:20]
                if not med or med in ("MEDALLION", "TOTAL"):
                    continue
                pno = str(_row_val(row, c_pol) or "").strip().upper()[:40]
                fleet_links[med] = pno

    proj_total = _q2(sum((r["annual_premium"] for r in policies_parsed.values()), ZERO))
    linked_meds_count = sum(1 for p in fleet_links.values() if p and p in policies_parsed)

    if not dry_run:
        cfg = InsuranceSettings.get_solo()
        with transaction.atomic():
            for pno, item in policies_parsed.items():
                is_elenitsa = is_default_fixed_weekly_policy(pno, item["insured_name"])
                defaults = {
                    "insured_name": item["insured_name"],
                    "pay_plan": item["pay_plan"],
                    "annual_premium": item["annual_premium"],
                    "medallion_count_override": item["medallion_count_override"],
                    "is_active": True,
                    "updated_by": actor,
                }
                obj, created = WorkersCompPolicy.objects.update_or_create(
                    policy_number=pno,
                    defaults=defaults,
                )
                if is_elenitsa and (
                    created
                    or obj.payment_schedule_mode
                    == WorkersCompPolicy.PaymentScheduleMode.SEMI_MONTHLY_POOL
                ):
                    obj.payment_schedule_mode = (
                        WorkersCompPolicy.PaymentScheduleMode.FIXED_WEEKLY
                    )
                    if not obj.fixed_payment_amount:
                        obj.fixed_payment_amount = DEFAULT_ELENITSA_WEEKLY_AMOUNT
                    obj.save(
                        update_fields=["payment_schedule_mode", "fixed_payment_amount"]
                    )

            for med, pno in fleet_links.items():
                lnk, _ = MedallionInsuranceLink.objects.get_or_create(medallion_no=med)
                lnk.wc_policy_no = pno
                lnk.save(update_fields=["wc_policy_no", "updated_at"])

            cfg.last_wc_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(update_fields=["last_wc_upload_at", "updated_by", "updated_at"])

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="wc_workbook",
                action="INSURANCE_WC_WORKBOOK_PRELOADED",
                diff_json={
                    "loaded_sheets": loaded_sheets,
                    "wc_policies": len(policies_parsed),
                    "fleet_links": len(fleet_links),
                    "linked_medallions": linked_meds_count,
                    "total_wc_annual": str(proj_total),
                },
            )
        invalidate_insurance_cache()

    return {
        "workbook_type": "wc_xlsx",
        "dry_run": dry_run,
        "loaded_sheets": loaded_sheets,
        "counts": {
            "wc_policies": len(policies_parsed),
            "fleet_links": len(fleet_links),
            "linked_medallions": linked_meds_count,
        },
        "projected": {
            "total_wc_annual": proj_total,
        },
        "workbook_benchmark": {
            "total_wc_annual": wb_total_benchmark,
        },
    }


# ============================================================================
# 4. Automated Hereford PolicyListReport Streaming Importer (Bearer API)
# ============================================================================

HEREFORD_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB hard ceiling

_HEREFORD_REQUIRED_HEADERS = {
    "classification": "Classification",
    "status": "Status",
    "effectivedate": "Effective_date",
    "annualpremium": "AnnualPremium",
    "policynumber": "PolicyNumber",
    "insuredtype": "InsuredType",
    "insuredname": "InsuredName",
}

_CSV_HTML_PREFIXES = (b"<html", b"<!doctype html", b"<head", b"<body")


def _norm_hereford_header(raw) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())


def _to_nullable_decimal(raw) -> Decimal | None:
    """Parse numeric or currency string to quantized Decimal, or None when blank/null."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return _q2(raw)
    if isinstance(raw, (int, float)):
        if math.isnan(raw) or math.isinf(raw):
            return None
        return _q2(Decimal(str(raw)))
    text = str(raw).strip()
    if not text or text.startswith("#") or text.upper() in ("-", "—", "N/A", "NA", "NONE", "NULL"):
        return None
    neg = False
    if text.startswith("(") and text.endswith(")"):
        neg = True
        text = text[1:-1]
    text = text.replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        d = Decimal(text)
        return _q2(-d if neg else d)
    except (InvalidOperation, ValueError):
        return None


_PRESERVED_PREMIUM_MARKER = "Preserved last known premium"


def _append_preserved_premium_note(
    existing_note: str | None,
    preserved_premium: Decimal,
    status: str,
    as_of: date,
) -> str:
    """Append an idempotent preserved-premium audit marker to LiabilityPolicy.notes (<= 255 chars)."""
    base = (existing_note or "").strip()
    if _PRESERVED_PREMIUM_MARKER in base:
        return base[:255]
    tag = f"{_PRESERVED_PREMIUM_MARKER} (${preserved_premium:,.2f}) on {as_of.isoformat()} ({status or 'blank'})"
    if not base:
        return tag[:255]
    combined = f"{base} | {tag}"
    return combined[:255]


def _parse_hereford_policy_list_stream(row_iter) -> tuple[dict[str, dict], int]:
    """
    Consume a streaming iterator of rows from PolicyListReport (.xlsx or .csv).
    Validates exact required headers and parses each row while handling live data quirks.
    """
    header_map: dict[str, int] | None = None
    for row in row_iter:
        if not row or all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        hmap: dict[str, int] = {}
        for idx, cell in enumerate(row):
            nh = _norm_hereford_header(cell)
            if nh and nh not in hmap:
                hmap[nh] = idx
        header_map = hmap
        break

    if not header_map:
        raise ValueError("Uploaded file contains no header row.")

    missing = [
        label
        for key, label in _HEREFORD_REQUIRED_HEADERS.items()
        if key not in header_map
    ]
    if missing:
        raise ValueError(
            f"Missing required Hereford PolicyListReport header(s): {', '.join(missing)}."
        )

    c_class = header_map["classification"]
    c_status = header_map["status"]
    c_eff = header_map["effectivedate"]
    c_prem = header_map["annualpremium"]
    c_pol = header_map["policynumber"]
    c_ins_type = header_map["insuredtype"]
    c_ins_name = header_map["insuredname"]

    parsed_by_policy: dict[str, dict] = {}
    rows_read = 0

    for row in row_iter:
        if not row or all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        row_len = len(row)
        raw_pol = row[c_pol] if c_pol < row_len else None
        policy_number = str(raw_pol or "").strip().upper()
        if not policy_number or policy_number in ("POLICYNUMBER", "POLICY NUMBER", "TOTAL", "GRAND TOTAL"):
            continue
        policy_number = policy_number[:40]
        base_policy = extract_hereford_base_policy(policy_number)
        if not base_policy:
            continue

        rows_read += 1
        classification = str((row[c_class] if c_class < row_len else "") or "").strip()[:120]
        status = str((row[c_status] if c_status < row_len else "") or "").strip()[:50]
        effective_date = _to_date(row[c_eff] if c_eff < row_len else None)
        annual_premium = _to_nullable_decimal(row[c_prem] if c_prem < row_len else None)
        insured_type = str((row[c_ins_type] if c_ins_type < row_len else "") or "").strip()[:120]
        insured_name = str((row[c_ins_name] if c_ins_name < row_len else "") or "").strip()[:150]

        parsed_by_policy[policy_number] = {
            "policy_number": policy_number,
            "base_policy": base_policy,
            "classification": classification,
            "status": status,
            "effective_date": effective_date,
            "annual_premium": annual_premium,
            "insured_type": insured_type,
            "insured_name": insured_name,
        }

    if rows_read == 0:
        raise ValueError("Uploaded PolicyListReport contains no policy rows.")

    return parsed_by_policy, rows_read


def import_hereford_policy_list_report(
    file_source,
    filename: str = "PolicyListReport.xlsx",
    *,
    source: str = "API_BEARER",
) -> dict:
    """
    Streaming, memory-safe Hereford Liability PolicyListReport importer for 2 GB RAM Droplet.
    - Parses .xlsx strictly via openpyxl(read_only=True, data_only=True) or streaming .csv.
    - Rejects > 10 MB uploads, HTML/non-ZIP spoofed files, and invalid headers with ValueError.
    - Bulk-fetches pos_mirror INSPOLICY links + existing LiabilityPolicy rows (<= 4 fetch/upsert
      queries total) and performs idempotent bulk_create/bulk_update keyed on policy_number.
    - Matches medallions STRICTLY by policy_number or base_policy (never insured_name).
    - Sets is_active=True ONLY on the latest In-Force term matched to an active pos_mirror medallion
      (protecting C-Suite Run-Rate P&L from non-fleet / Luxury Car Service / unmatched rows).
    - Suppresses per-row post_save signals/alerts; bumps insurance cache once on commit.
    """
    clean_name = Path(filename or "PolicyListReport.xlsx").name[:255]
    lower_name = clean_name.lower()
    if not (lower_name.endswith(".xlsx") or lower_name.endswith(".csv")):
        raise ValueError("Unsupported file format. Only .xlsx and .csv files are accepted.")

    if isinstance(file_source, bytes):
        if len(file_source) > HEREFORD_MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 10 MB limit.")
        raw_stream = io.BytesIO(file_source)
    else:
        size = getattr(file_source, "size", None)
        if size is not None and size > HEREFORD_MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 10 MB limit.")
        raw_stream = getattr(file_source, "file", file_source)

    raw_stream.seek(0)
    head = raw_stream.read(2048)
    raw_stream.seek(0)

    if not head:
        raise ValueError("Uploaded file is empty.")

    if lower_name.endswith(".xlsx"):
        if not head.startswith(b"PK\x03\x04"):
            head_lower = head.lower()
            if b"<html" in head_lower or b"<!doctype html" in head_lower:
                raise ValueError(
                    "Uploaded file appears to be HTML rather than a Hereford spreadsheet."
                )
            raise ValueError("Uploaded .xlsx file is not a valid Excel workbook.")
        wb = None
        try:
            wb = openpyxl.load_workbook(raw_stream, read_only=True, data_only=True)
            ws = wb.active
            if ws is None:
                raise ValueError("Uploaded .xlsx workbook contains no worksheets.")
            parsed_by_policy, rows_read = _parse_hereford_policy_list_stream(
                ws.iter_rows(values_only=True)
            )
        except ValueError:
            raise
        except (InvalidFileException, zipfile.BadZipFile, ET.ParseError, OSError, KeyError) as exc:
            raise ValueError(
                "Uploaded .xlsx file could not be parsed as a valid Excel workbook."
            ) from exc
        finally:
            if wb is not None:
                wb.close()
    else:
        csv_head_stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if csv_head_stripped.startswith(_CSV_HTML_PREFIXES) or b"<html" in head[:512].lower():
            raise ValueError(
                "Uploaded file appears to be HTML rather than a Hereford spreadsheet."
            )
        wrapper = io.TextIOWrapper(raw_stream, encoding="utf-8-sig", errors="replace", newline="")
        try:
            parsed_by_policy, rows_read = _parse_hereford_policy_list_stream(csv.reader(wrapper))
        finally:
            wrapper.detach()

    # Query 1: Fetch InsuranceSettings tier configuration (1 lightweight query; no savepoints)
    existing_cfg = InsuranceSettings.objects.filter(pk=1).first()
    cfg_for_tiers = existing_cfg or InsuranceSettings()
    rank_map = cfg_for_tiers.get_hereford_tier_rank_map()

    # Query 2: Shared active pos_mirror medallion INSPOLICY link maps (strictly policy-based)
    pos_maps = load_active_pos_liability_policy_maps()

    # Query 3: Bulk-fetch existing LiabilityPolicy rows keyed by policy_number
    existing_all = list(LiabilityPolicy.objects.all())
    existing_by_pol: dict[str, LiabilityPolicy] = {
        p.policy_number.upper(): p for p in existing_all
    }

    today = eastern_today()
    now_ts = timezone.now()

    # Resolve medallion links & preserve last known non-null premium on temporary rating locks
    touched_bases: set[str] = set()
    touched_meds: set[str] = set()
    preserved_premium_logs: list[dict] = []
    incoming_candidates: list[dict] = []

    for pno, item in parsed_by_policy.items():
        bpol = item["base_policy"]
        linked_med = resolve_hereford_linked_medallion(pno, bpol, pos_maps)
        item["linked_medallion"] = linked_med
        touched_bases.add(bpol)
        if linked_med:
            touched_meds.add(linked_med)

        existing_obj = existing_by_pol.get(pno)
        existing_prem = (
            _q2(existing_obj.annual_premium)
            if (existing_obj is not None and existing_obj.annual_premium is not None)
            else None
        )
        if item["annual_premium"] is None and existing_prem is not None:
            effective_prem = existing_prem
            item["preserved_premium"] = True
            preserved_premium_logs.append(
                {
                    "policy_number": pno,
                    "medallion_no": linked_med,
                    "status": item["status"],
                    "preserved_premium": f"{existing_prem:.2f}",
                }
            )
        else:
            effective_prem = item["annual_premium"]
            item["preserved_premium"] = False
        item["effective_annual_premium"] = effective_prem

        incoming_candidates.append(
            {
                "policy_number": pno,
                "base_policy": bpol,
                "linked_medallion": linked_med,
                "status": item["status"],
                "effective_date": item["effective_date"],
                "annual_premium": effective_prem,
            }
        )

    # Merge existing DB Hereford rows (carrier=HEREFORD & non-blank status) sharing any
    # touched base_policy or medallion so a partial upload can never clobber a higher-tier
    # active Hereford policy or double-activate a medallion, while strictly isolating ATIC/OTHER.
    touched_existing_hereford: list[LiabilityPolicy] = []
    merged_candidates: list[dict] = list(incoming_candidates)
    for existing_obj in existing_all:
        pno_upper = existing_obj.policy_number.upper()
        if pno_upper in parsed_by_policy:
            continue
        if existing_obj.carrier != LiabilityPolicy.Carrier.HEREFORD:
            continue
        if not (existing_obj.status or "").strip():
            continue
        ex_base = existing_obj.derived_policy.upper() or extract_hereford_base_policy(pno_upper)
        ex_linked_med = resolve_hereford_linked_medallion(pno_upper, ex_base, pos_maps)
        if ex_base in touched_bases or (ex_linked_med and ex_linked_med in touched_meds):
            touched_existing_hereford.append(existing_obj)
            merged_candidates.append(
                {
                    "policy_number": pno_upper,
                    "base_policy": ex_base,
                    "linked_medallion": ex_linked_med,
                    "status": existing_obj.status,
                    "effective_date": existing_obj.effective_date,
                    "annual_premium": (
                        _q2(existing_obj.annual_premium)
                        if existing_obj.annual_premium is not None
                        else None
                    ),
                }
            )

    selection = select_hereford_winning_policies(merged_candidates, rank_map=rank_map)
    winning_policies = selection["winning_policies"]
    winning_bases = selection["winning_bases"]
    winning_medallions = selection["winning_medallions"]
    medallion_collisions = selection["medallion_collisions"]

    # Track unrecognized statuses specifically present in the uploaded file
    incoming_selection_only = (
        select_hereford_winning_policies(incoming_candidates, rank_map=rank_map)
        if touched_existing_hereford
        else selection
    )
    unrecognized_statuses = incoming_selection_only["unrecognized_statuses"]

    # Compute accurate HerefordImportRun metrics strictly over deduplicated winning active policies
    winning_upload_policies = {
        pno: cand for pno, cand in winning_policies.items() if pno in parsed_by_policy
    }
    in_force_count = len(winning_upload_policies)
    total_in_force_premium = _q2(
        sum(
            (
                cand["annual_premium"]
                for cand in winning_upload_policies.values()
                if cand["annual_premium"] is not None
            ),
            ZERO,
        )
    )
    matched_medallions_count = len(
        {
            cand["linked_medallion"]
            for cand in winning_upload_policies.values()
            if cand["linked_medallion"]
        }
    )
    unmatched_in_force_count = sum(
        1
        for cand in selection["unmatched_winning_by_base"].values()
        if cand["policy_number"] in parsed_by_policy
    )

    to_create: list[LiabilityPolicy] = []
    to_update: list[LiabilityPolicy] = []
    created_count = 0
    updated_count = 0

    for pno, item in parsed_by_policy.items():
        should_be_active = pno in winning_policies
        effective_prem = item["effective_annual_premium"]
        existing_obj = existing_by_pol.get(pno)
        if existing_obj is None:
            to_create.append(
                LiabilityPolicy(
                    carrier=LiabilityPolicy.Carrier.HEREFORD,
                    policy_number=pno,
                    derived_policy=item["base_policy"],
                    medallion_no=item["linked_medallion"],
                    classification=item["classification"],
                    status=item["status"],
                    insured_type=item["insured_type"],
                    insured_name=item["insured_name"],
                    effective_date=item["effective_date"],
                    annual_premium=effective_prem,
                    statement_as_of=today,
                    is_active=should_be_active,
                    updated_at=now_ts,
                )
            )
            created_count += 1
        else:
            existing_prem = (
                _q2(existing_obj.annual_premium)
                if existing_obj.annual_premium is not None
                else None
            )
            new_notes = (
                _append_preserved_premium_note(
                    existing_obj.notes, effective_prem, item["status"], today
                )
                if (item["preserved_premium"] and effective_prem is not None)
                else existing_obj.notes
            )
            changed = (
                existing_obj.carrier != LiabilityPolicy.Carrier.HEREFORD
                or existing_obj.derived_policy != item["base_policy"]
                or existing_obj.medallion_no != item["linked_medallion"]
                or existing_obj.classification != item["classification"]
                or existing_obj.status != item["status"]
                or existing_obj.insured_type != item["insured_type"]
                or existing_obj.insured_name != item["insured_name"]
                or existing_obj.effective_date != item["effective_date"]
                or existing_prem != effective_prem
                or bool(existing_obj.is_active) != should_be_active
                or (existing_obj.notes or "") != (new_notes or "")
            )
            if changed:
                existing_obj.carrier = LiabilityPolicy.Carrier.HEREFORD
                existing_obj.derived_policy = item["base_policy"]
                existing_obj.medallion_no = item["linked_medallion"]
                existing_obj.classification = item["classification"]
                existing_obj.status = item["status"]
                existing_obj.insured_type = item["insured_type"]
                existing_obj.insured_name = item["insured_name"]
                existing_obj.effective_date = item["effective_date"]
                existing_obj.annual_premium = effective_prem
                existing_obj.statement_as_of = today
                existing_obj.is_active = should_be_active
                existing_obj.notes = new_notes
                existing_obj.updated_at = now_ts
                to_update.append(existing_obj)
                updated_count += 1

    # Sync is_active on touched existing DB Hereford rows not present in this file
    for existing_obj in touched_existing_hereford:
        pno_upper = existing_obj.policy_number.upper()
        should_be_active = pno_upper in winning_policies
        if bool(existing_obj.is_active) != should_be_active:
            existing_obj.is_active = should_be_active
            existing_obj.updated_at = now_ts
            to_update.append(existing_obj)

    # Deactivate legacy blank-status or other-carrier active rows superseded by a winning
    # Hereford policy on the exact same derived_policy or linked medallion_no.
    # Unrelated ATIC / OTHER / blank-status rows remain completely untouched.
    legacy_deactivated_list: list[str] = []
    touched_hereford_pnos = {obj.policy_number.upper() for obj in touched_existing_hereford}
    for existing_obj in existing_all:
        pno_upper = existing_obj.policy_number.upper()
        if pno_upper in parsed_by_policy or pno_upper in touched_hereford_pnos or not existing_obj.is_active:
            continue
        if existing_obj.carrier == LiabilityPolicy.Carrier.HEREFORD and (existing_obj.status or "").strip():
            continue
        ex_base = existing_obj.derived_policy.upper()
        ex_med = (existing_obj.medallion_no or "").strip().upper()
        if ex_base in winning_bases or (ex_med and ex_med in winning_medallions):
            existing_obj.is_active = False
            existing_obj.updated_at = now_ts
            to_update.append(existing_obj)
            legacy_deactivated_list.append(pno_upper)

    update_fields = [
        "carrier",
        "derived_policy",
        "medallion_no",
        "classification",
        "status",
        "insured_type",
        "insured_name",
        "effective_date",
        "annual_premium",
        "statement_as_of",
        "is_active",
        "notes",
        "updated_at",
    ]

    with transaction.atomic():
        # Queries 4 & 5: Bulk upsert (bypasses per-row post_save signal spam)
        if to_create:
            LiabilityPolicy.objects.bulk_create(to_create, batch_size=2000)
        if to_update:
            LiabilityPolicy.objects.bulk_update(to_update, fields=update_fields, batch_size=2000)

        if existing_cfg is not None:
            InsuranceSettings.objects.filter(pk=1).update(
                last_liability_upload_at=now_ts,
                updated_at=now_ts,
            )
        else:
            InsuranceSettings.objects.create(pk=1, last_liability_upload_at=now_ts)

        HerefordImportRun.objects.create(
            filename=clean_name,
            rows_read=rows_read,
            created=created_count,
            updated=updated_count,
            in_force_count=in_force_count,
            total_in_force_premium=total_in_force_premium,
            matched_medallions_count=matched_medallions_count,
            unmatched_in_force_count=unmatched_in_force_count,
            unrecognized_statuses=unrecognized_statuses,
            source=source,
        )

        AuditLog.objects.create(
            actor=None,
            module="insurance_finance",
            record_id="hereford_policy_list_api",
            action="HEREFORD_LIABILITY_API_IMPORTED",
            diff_json={
                "filename": clean_name,
                "rows_read": rows_read,
                "created": created_count,
                "updated": updated_count,
                "in_force_count": in_force_count,
                "in_force_premium": f"{total_in_force_premium:.2f}",
                "matched_medallions": matched_medallions_count,
                "unmatched_in_force": unmatched_in_force_count,
                "unrecognized_statuses": unrecognized_statuses,
                "preserved_premium_policies": preserved_premium_logs[:25],
                "medallion_collisions": medallion_collisions[:25],
                "legacy_deactivated": legacy_deactivated_list[:25],
            },
        )
        transaction.on_commit(invalidate_insurance_cache)

    return {
        "ok": True,
        "rows_read": rows_read,
        "created": created_count,
        "updated": updated_count,
        "in_force_count": in_force_count,
        "in_force_premium": f"{total_in_force_premium:.2f}",
        "matched_medallions": matched_medallions_count,
        "unmatched_in_force": unmatched_in_force_count,
        "unrecognized_statuses": unrecognized_statuses,
    }


# ============================================================================
# 5. Automated ATIC Policy_Data.xlsx Streaming Importer (Bearer API & Finance UI)
# ============================================================================

ATIC_MAX_UPLOAD_BYTES = HEREFORD_MAX_UPLOAD_BYTES


def _norm_atic_renewal_key(raw) -> str:
    """Normalize ATIC RenewalNumber / RenewNumber across ints, floats (e.g. 1.0), and strings."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, float):
        if math.isnan(raw) or math.isinf(raw):
            return ""
        if raw.is_integer():
            return str(int(raw))
        return str(raw).strip()
    text = str(raw).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    if text.isdigit():
        return str(int(text))
    return text.upper()


def _renewal_sort_value(ren_key: str) -> tuple[int, str]:
    if ren_key.isdigit():
        return (int(ren_key), ren_key)
    return (-1, ren_key)


def _collapse_ws(raw) -> str:
    return " ".join(str(raw or "").split()).strip()


def _build_atic_insured_name(
    corp_name,
    first_name,
    middle_name,
    last_name,
) -> str:
    """Use CorporationName if non-blank; otherwise join non-empty [FirstName, MiddleName, LastName]."""
    corp = _collapse_ws(corp_name)
    if corp:
        return corp[:150]
    parts = [
        _collapse_ws(part)
        for part in (first_name, middle_name, last_name)
        if _collapse_ws(part)
    ]
    return " ".join(parts)[:150]


def _build_atic_notes(
    *,
    classification: str,
    policy_line_item: str,
    under_notice_date: date | None,
    under_notice_raw: str,
    total_due_amount: Decimal | None,
) -> str:
    """Build concise, deterministic, idempotent metadata string for LiabilityPolicy.notes (<= 255 chars)."""
    parts: list[str] = []
    if classification:
        parts.append(f"Class: {classification}")
    if policy_line_item:
        parts.append(f"Line: {policy_line_item}")
    if under_notice_date is not None:
        parts.append(f"Under Notice: {under_notice_date.isoformat()}")
    elif under_notice_raw:
        parts.append(f"Under Notice: {under_notice_raw}")
    if total_due_amount is not None:
        parts.append(f"Due: ${total_due_amount:,.2f}")
    return " | ".join(parts)[:255]


def _find_sheet_name(wb, expected_norm: str) -> str | None:
    for name in wb.sheetnames:
        if _norm_hereford_header(name) == expected_norm:
            return name
    return None


def _read_stream_header_map(row_iter) -> dict[str, int]:
    for row in row_iter:
        if not row or all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        hmap: dict[str, int] = {}
        for idx, cell in enumerate(row):
            nh = _norm_hereford_header(cell)
            if nh and nh not in hmap:
                hmap[nh] = idx
        return hmap
    return {}


def _parse_atic_policy_data_workbook(
    raw_stream,
    *,
    rank_map: dict[str, int],
) -> tuple[dict[str, dict], int, list[str]]:
    """
    Stream ATIC Policy_Data.xlsx with openpyxl(read_only=True, data_only=True)
    and join PolicyInsured + BillingSummary on (normalized PolicyNumber, RenewalNumber == RenewNumber).

    CRITICAL:
      - annual_premium = Decimal(GrossPremium) + Decimal(TotalFee) (quantized to 2 decimals).
      - NEVER reads or uses GrossBilledAmount.
      - Handles MM/DD/YYYY strings, YYYY-MM-DD strings, Excel serials, and native date/datetime cells.
    """
    wb = None
    try:
        wb = openpyxl.load_workbook(raw_stream, read_only=True, data_only=True)
        pi_sheet_name = _find_sheet_name(wb, "policyinsured")
        bs_sheet_name = _find_sheet_name(wb, "billingsummary")
        if not pi_sheet_name or not bs_sheet_name:
            missing_sheets = []
            if not pi_sheet_name:
                missing_sheets.append("PolicyInsured")
            if not bs_sheet_name:
                missing_sheets.append("BillingSummary")
            raise ValueError(
                f"Missing required ATIC worksheet(s): {', '.join(missing_sheets)}."
            )

        # 1. Stream BillingSummary keyed by (normalized PolicyNumber, normalized RenewNumber)
        bs_ws = wb[bs_sheet_name]
        bs_iter = bs_ws.iter_rows(values_only=True)
        bs_hdr = _read_stream_header_map(bs_iter)
        if not bs_hdr:
            raise ValueError("ATIC BillingSummary sheet contains no header row.")

        bs_pol_idx = bs_hdr.get("policynumber")
        bs_ren_idx = bs_hdr.get("renewnumber")
        if bs_ren_idx is None:
            bs_ren_idx = bs_hdr.get("renewalnumber")
        bs_gross_idx = bs_hdr.get("grosspremium")
        bs_fee_idx = bs_hdr.get("totalfee")
        bs_due_idx = bs_hdr.get("totaldueamount")

        missing_bs = []
        if bs_pol_idx is None:
            missing_bs.append("PolicyNumber")
        if bs_gross_idx is None:
            missing_bs.append("GrossPremium")
        if bs_fee_idx is None:
            missing_bs.append("TotalFee")
        if missing_bs:
            raise ValueError(
                f"Missing required ATIC BillingSummary header(s): {', '.join(missing_bs)}."
            )

        billing_by_key: dict[tuple[str, str], dict] = {}
        for row in bs_iter:
            if not row or all(cell is None or str(cell).strip() == "" for cell in row):
                continue
            rlen = len(row)
            pno = str((row[bs_pol_idx] if bs_pol_idx < rlen else "") or "").strip().upper()
            if not pno or pno in ("POLICYNUMBER", "POLICY NUMBER", "TOTAL", "GRAND TOTAL"):
                continue
            pno = pno[:40]
            ren_key = (
                _norm_atic_renewal_key(row[bs_ren_idx] if bs_ren_idx < rlen else None)
                if bs_ren_idx is not None
                else ""
            )
            gross_prem = _to_nullable_decimal(row[bs_gross_idx] if bs_gross_idx < rlen else None)
            total_fee = _to_nullable_decimal(row[bs_fee_idx] if bs_fee_idx < rlen else None)
            total_due = (
                _to_nullable_decimal(row[bs_due_idx] if bs_due_idx < rlen else None)
                if bs_due_idx is not None
                else None
            )
            billing_by_key[(pno, ren_key)] = {
                "gross_premium": gross_prem,
                "total_fee": total_fee,
                "total_due_amount": total_due,
            }

        # 2. Stream PolicyInsured and join to BillingSummary
        pi_ws = wb[pi_sheet_name]
        pi_iter = pi_ws.iter_rows(values_only=True)
        pi_hdr = _read_stream_header_map(pi_iter)
        if not pi_hdr:
            raise ValueError("ATIC PolicyInsured sheet contains no header row.")

        c_pol = pi_hdr.get("policynumber")
        c_ren = pi_hdr.get("renewalnumber")
        if c_ren is None:
            c_ren = pi_hdr.get("renewnumber")
        c_status = pi_hdr.get("policystatus")
        if c_status is None:
            c_status = pi_hdr.get("status")
        c_eff = pi_hdr.get("policyeffectivedate")
        if c_eff is None:
            c_eff = pi_hdr.get("effectivedate")
        c_exp = pi_hdr.get("policyexpirationdate")
        if c_exp is None:
            c_exp = pi_hdr.get("expirationdate")
        c_corp = pi_hdr.get("corporationname")
        c_first = pi_hdr.get("firstname")
        c_mid = pi_hdr.get("middlename")
        c_last = pi_hdr.get("lastname")
        c_class = pi_hdr.get("classification")
        c_line = pi_hdr.get("policylineitem")
        c_un_dt = pi_hdr.get("undernoticedate")
        c_ins_type = pi_hdr.get("insuredtype")
        if c_ins_type is None:
            c_ins_type = pi_hdr.get("policytype")

        missing_pi = []
        if c_pol is None:
            missing_pi.append("PolicyNumber")
        if c_status is None:
            missing_pi.append("PolicyStatus")
        if missing_pi:
            raise ValueError(
                f"Missing required ATIC PolicyInsured header(s): {', '.join(missing_pi)}."
            )

        parsed_by_policy: dict[str, tuple[tuple[int, date, tuple[int, str]], dict]] = {}
        unrecognized_raw: dict[str, str] = {}
        rows_read = 0

        for row in pi_iter:
            if not row or all(cell is None or str(cell).strip() == "" for cell in row):
                continue
            rlen = len(row)
            pno = str((row[c_pol] if c_pol < rlen else "") or "").strip().upper()
            if not pno or pno in ("POLICYNUMBER", "POLICY NUMBER", "TOTAL", "GRAND TOTAL"):
                continue
            pno = pno[:40]
            derived_pol = normalize_derived_policy(pno)
            if not derived_pol:
                continue

            rows_read += 1
            ren_key = (
                _norm_atic_renewal_key(row[c_ren] if c_ren < rlen else None)
                if c_ren is not None
                else ""
            )
            status_val = _collapse_ws(row[c_status] if c_status < rlen else "")[:50]
            norm_status = normalize_liability_status(status_val)
            tier_rank = rank_map.get(norm_status, 0) if norm_status else 0
            if norm_status and tier_rank <= 0 and norm_status not in KNOWN_INACTIVE_ATIC_STATUSES:
                unrecognized_raw.setdefault(norm_status, status_val)

            eff_date = _to_date(row[c_eff] if (c_eff is not None and c_eff < rlen) else None)
            exp_date = _to_date(row[c_exp] if (c_exp is not None and c_exp < rlen) else None)
            insured_name = _build_atic_insured_name(
                row[c_corp] if (c_corp is not None and c_corp < rlen) else None,
                row[c_first] if (c_first is not None and c_first < rlen) else None,
                row[c_mid] if (c_mid is not None and c_mid < rlen) else None,
                row[c_last] if (c_last is not None and c_last < rlen) else None,
            )
            classification = _collapse_ws(
                row[c_class] if (c_class is not None and c_class < rlen) else ""
            )[:120]
            policy_line_item = _collapse_ws(
                row[c_line] if (c_line is not None and c_line < rlen) else ""
            )[:120]
            insured_type = _collapse_ws(
                row[c_ins_type] if (c_ins_type is not None and c_ins_type < rlen) else ""
            )[:120]
            raw_un_cell = row[c_un_dt] if (c_un_dt is not None and c_un_dt < rlen) else None
            under_notice_date = _to_date(raw_un_cell)
            under_notice_raw = (
                "" if under_notice_date is not None else _collapse_ws(raw_un_cell)[:30]
            )

            bill = billing_by_key.get((pno, ren_key))
            if bill is None and not ren_key:
                bill = billing_by_key.get((pno, ""))
            if bill is not None and bill["gross_premium"] is not None:
                annual_premium: Decimal | None = _q2(
                    bill["gross_premium"] + (bill["total_fee"] or ZERO)
                )
            else:
                annual_premium = None
            total_due_amount = bill["total_due_amount"] if bill is not None else None

            notes = _build_atic_notes(
                classification=classification,
                policy_line_item=policy_line_item,
                under_notice_date=under_notice_date,
                under_notice_raw=under_notice_raw,
                total_due_amount=total_due_amount,
            )

            term_rank = (tier_rank, eff_date or date.min, _renewal_sort_value(ren_key))
            item = {
                "policy_number": pno,
                "derived_policy": derived_pol,
                "renewal_number": ren_key,
                "status": status_val,
                "effective_date": eff_date,
                "expiration_date": exp_date,
                "insured_name": insured_name,
                "classification": classification,
                "insured_type": insured_type or policy_line_item,
                "annual_premium": annual_premium,
                "notes": notes,
            }
            prev = parsed_by_policy.get(pno)
            if prev is None or term_rank > prev[0]:
                parsed_by_policy[pno] = (term_rank, item)

        if rows_read == 0:
            raise ValueError("Uploaded ATIC PolicyInsured sheet contains no policy rows.")

        return (
            {pno: entry[1] for pno, entry in parsed_by_policy.items()},
            rows_read,
            sorted(unrecognized_raw.values(), key=lambda s: s.lower()),
        )
    except ValueError:
        raise
    except (InvalidFileException, zipfile.BadZipFile, ET.ParseError, OSError, KeyError) as exc:
        raise ValueError(
            "Uploaded .xlsx file could not be parsed as a valid ATIC Excel workbook."
        ) from exc
    finally:
        if wb is not None:
            wb.close()


def import_atic_policy_data_report(
    file_obj,
    *,
    source_filename: str = "",
    actor=None,
    dry_run: bool = False,
    source: str = "API_BEARER",
) -> dict:
    """
    Streaming, memory-safe ATIC Policy_Data.xlsx importer for 2 GB RAM Droplet.
    - Reads strictly with openpyxl(read_only=True, data_only=True).
    - Joins PolicyInsured + BillingSummary on (normalized PolicyNumber, RenewalNumber == RenewNumber).
    - Computes annual_premium = Decimal(GrossPremium) + Decimal(TotalFee) (NEVER GrossBilledAmount).
    - Preserves existing non-null annual_premium if an update arrives with None.
    - Matches medallions strictly via shared load_active_pos_liability_policy_maps()
      (PosMedallion.ins_policy + MedallionInsuranceLink; never filters by ins_company and never
      matches by insured_name). Keeps unmatched rows strictly is_active=False.
    - Protects absent active policies (e.g. C105420 / 2M34 under another broker code) and strictly
      isolates carrier='HEREFORD' / 'OTHER' rows unless superseded on the same derived_policy/medallion_no.
    - Idempotent: identical re-uploads report updated=0.
    """
    inferred_name = source_filename or getattr(file_obj, "name", "") or "Policy_Data.xlsx"
    clean_name = Path(str(inferred_name)).name[:255]
    if not clean_name.lower().endswith(".xlsx"):
        raise ValueError("Unsupported file format. ATIC Policy_Data must be an .xlsx workbook.")

    opened_local = False
    if isinstance(file_obj, (str, Path)):
        path_obj = Path(file_obj)
        if path_obj.stat().st_size > ATIC_MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 10 MB limit.")
        raw_stream = path_obj.open("rb")
        opened_local = True
    elif isinstance(file_obj, bytes):
        if len(file_obj) > ATIC_MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 10 MB limit.")
        raw_stream = io.BytesIO(file_obj)
    else:
        size = getattr(file_obj, "size", None)
        if size is not None and size > ATIC_MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 10 MB limit.")
        raw_stream = getattr(file_obj, "file", file_obj)

    try:
        raw_stream.seek(0)
        head = raw_stream.read(2048)
        raw_stream.seek(0)

        if not head:
            raise ValueError("Uploaded file is empty.")
        if not head.startswith(b"PK\x03\x04"):
            head_lower = head.lower()
            if b"<html" in head_lower or b"<!doctype html" in head_lower:
                raise ValueError(
                    "Uploaded file appears to be HTML rather than an ATIC spreadsheet."
                )
            raise ValueError("Uploaded .xlsx file is not a valid Excel workbook.")

        # Query 1: Fetch InsuranceSettings ATIC tier configuration
        existing_cfg = InsuranceSettings.objects.filter(pk=1).first()
        cfg_for_tiers = existing_cfg or InsuranceSettings()
        rank_map = cfg_for_tiers.get_atic_tier_rank_map()

        parsed_by_policy, rows_read, parse_unrecognized = _parse_atic_policy_data_workbook(
            raw_stream,
            rank_map=rank_map,
        )
    finally:
        if opened_local:
            raw_stream.close()

    # Query 2 & 3: Shared active pos_mirror + MedallionInsuranceLink policy maps (never filters ins_company)
    pos_maps = load_active_pos_liability_policy_maps()

    # Query 4: Bulk-fetch existing LiabilityPolicy rows keyed by policy_number
    existing_all = list(LiabilityPolicy.objects.all())
    existing_by_pol: dict[str, LiabilityPolicy] = {
        p.policy_number.upper(): p for p in existing_all
    }

    today = eastern_today()
    now_ts = timezone.now()

    touched_bases: set[str] = set()
    touched_meds: set[str] = set()
    preserved_premium_logs: list[dict] = []
    rate_changes: list[dict] = []
    incoming_candidates: list[dict] = []

    for pno, item in parsed_by_policy.items():
        dpol = item["derived_policy"]
        linked_med = resolve_liability_linked_medallion(pno, dpol, pos_maps)
        item["linked_medallion"] = linked_med
        touched_bases.add(dpol)
        if linked_med:
            touched_meds.add(linked_med)

        existing_obj = existing_by_pol.get(pno)
        existing_prem = (
            _q2(existing_obj.annual_premium)
            if (existing_obj is not None and existing_obj.annual_premium is not None)
            else None
        )
        if item["annual_premium"] is None and existing_prem is not None:
            effective_prem = existing_prem
            item["preserved_premium"] = True
            preserved_premium_logs.append(
                {
                    "policy_number": pno,
                    "medallion_no": linked_med,
                    "status": item["status"],
                    "preserved_premium": f"{existing_prem:.2f}",
                }
            )
        else:
            effective_prem = item["annual_premium"]
            item["preserved_premium"] = False
            if (
                existing_obj is not None
                and existing_prem is not None
                and effective_prem is not None
                and existing_prem != effective_prem
            ):
                rate_changes.append(
                    {
                        "policy_number": pno,
                        "medallion_no": linked_med,
                        "old_premium": f"{existing_prem:.2f}",
                        "new_premium": f"{effective_prem:.2f}",
                    }
                )
        item["effective_annual_premium"] = effective_prem

        incoming_candidates.append(
            {
                "policy_number": pno,
                "base_policy": dpol,
                "linked_medallion": linked_med,
                "status": item["status"],
                "effective_date": item["effective_date"],
                "annual_premium": effective_prem,
            }
        )

    # Merge ONLY existing DB carrier=ATIC non-blank-status rows sharing a touched derived_policy
    # or medallion_no. Absent active policies (e.g. C105420 / 2M34) and carrier=HEREFORD/OTHER
    # rows are never pulled into ATIC evaluation unless superseded on the exact same medallion.
    touched_existing_atic: list[LiabilityPolicy] = []
    merged_candidates: list[dict] = list(incoming_candidates)
    for existing_obj in existing_all:
        pno_upper = existing_obj.policy_number.upper()
        if pno_upper in parsed_by_policy:
            continue
        if existing_obj.carrier != LiabilityPolicy.Carrier.ATIC:
            continue
        if not (existing_obj.status or "").strip():
            continue
        ex_base = existing_obj.derived_policy.upper() or normalize_derived_policy(pno_upper)
        ex_linked_med = resolve_liability_linked_medallion(pno_upper, ex_base, pos_maps)
        if ex_base in touched_bases or (ex_linked_med and ex_linked_med in touched_meds):
            touched_existing_atic.append(existing_obj)
            merged_candidates.append(
                {
                    "policy_number": pno_upper,
                    "base_policy": ex_base,
                    "linked_medallion": ex_linked_med,
                    "status": existing_obj.status,
                    "effective_date": existing_obj.effective_date,
                    "annual_premium": (
                        _q2(existing_obj.annual_premium)
                        if existing_obj.annual_premium is not None
                        else None
                    ),
                }
            )

    selection = select_atic_winning_policies(merged_candidates, rank_map=rank_map)
    winning_policies = selection["winning_policies"]
    winning_bases = selection["winning_bases"]
    winning_medallions = selection["winning_medallions"]
    medallion_collisions = selection["medallion_collisions"]

    unrecognized_statuses = sorted(
        set(parse_unrecognized)
        | set(
            select_atic_winning_policies(incoming_candidates, rank_map=rank_map)[
                "unrecognized_statuses"
            ]
        ),
        key=lambda s: s.lower(),
    )

    winning_upload_policies = {
        pno: cand for pno, cand in winning_policies.items() if pno in parsed_by_policy
    }
    in_force_count = len(winning_upload_policies)
    total_in_force_premium = _q2(
        sum(
            (
                cand["annual_premium"]
                for cand in winning_upload_policies.values()
                if cand["annual_premium"] is not None
            ),
            ZERO,
        )
    )
    matched_medallions_count = len(
        {
            cand["linked_medallion"]
            for cand in winning_upload_policies.values()
            if cand["linked_medallion"]
        }
    )
    unmatched_in_force_count = sum(
        1
        for cand in selection["unmatched_winning_by_base"].values()
        if cand["policy_number"] in parsed_by_policy
    )

    to_create: list[LiabilityPolicy] = []
    to_update: list[LiabilityPolicy] = []
    created_count = 0
    updated_count = 0

    for pno, item in parsed_by_policy.items():
        should_be_active = pno in winning_policies
        effective_prem = item["effective_annual_premium"]
        existing_obj = existing_by_pol.get(pno)
        if existing_obj is None:
            to_create.append(
                LiabilityPolicy(
                    carrier=LiabilityPolicy.Carrier.ATIC,
                    policy_number=pno,
                    derived_policy=item["derived_policy"],
                    medallion_no=item["linked_medallion"],
                    classification=item["classification"],
                    status=item["status"],
                    insured_type=item["insured_type"],
                    insured_name=item["insured_name"],
                    effective_date=item["effective_date"],
                    expiration_date=item["expiration_date"],
                    annual_premium=effective_prem,
                    statement_as_of=today,
                    is_active=should_be_active,
                    notes=item["notes"],
                    updated_at=now_ts,
                    updated_by=actor,
                )
            )
            created_count += 1
        else:
            existing_prem = (
                _q2(existing_obj.annual_premium)
                if existing_obj.annual_premium is not None
                else None
            )
            new_notes = item["notes"]
            if item["preserved_premium"] and effective_prem is not None:
                base_note = existing_obj.notes if _PRESERVED_PREMIUM_MARKER in (existing_obj.notes or "") else new_notes
                new_notes = _append_preserved_premium_note(
                    base_note, effective_prem, item["status"], today
                )
            changed = (
                existing_obj.carrier != LiabilityPolicy.Carrier.ATIC
                or existing_obj.derived_policy != item["derived_policy"]
                or existing_obj.medallion_no != item["linked_medallion"]
                or existing_obj.classification != item["classification"]
                or existing_obj.status != item["status"]
                or existing_obj.insured_type != item["insured_type"]
                or existing_obj.insured_name != item["insured_name"]
                or existing_obj.effective_date != item["effective_date"]
                or existing_obj.expiration_date != item["expiration_date"]
                or existing_prem != effective_prem
                or bool(existing_obj.is_active) != should_be_active
                or (existing_obj.notes or "") != (new_notes or "")
            )
            if changed:
                existing_obj.carrier = LiabilityPolicy.Carrier.ATIC
                existing_obj.derived_policy = item["derived_policy"]
                existing_obj.medallion_no = item["linked_medallion"]
                existing_obj.classification = item["classification"]
                existing_obj.status = item["status"]
                existing_obj.insured_type = item["insured_type"]
                existing_obj.insured_name = item["insured_name"]
                existing_obj.effective_date = item["effective_date"]
                existing_obj.expiration_date = item["expiration_date"]
                existing_obj.annual_premium = effective_prem
                existing_obj.statement_as_of = today
                existing_obj.is_active = should_be_active
                existing_obj.notes = new_notes
                existing_obj.updated_at = now_ts
                if actor is not None:
                    existing_obj.updated_by = actor
                to_update.append(existing_obj)
                updated_count += 1

    # Sync is_active on touched existing DB ATIC rows sharing a touched derived_policy/medallion
    for existing_obj in touched_existing_atic:
        pno_upper = existing_obj.policy_number.upper()
        should_be_active = pno_upper in winning_policies
        if bool(existing_obj.is_active) != should_be_active:
            existing_obj.is_active = should_be_active
            existing_obj.updated_at = now_ts
            to_update.append(existing_obj)

    # Deactivate any legacy blank-status / duplicate / other-carrier active row superseded on
    # the exact same derived_policy or linked medallion_no by a winning active ATIC policy.
    # Absent active policies (e.g. C105420 / 2M34) and unrelated HEREFORD/OTHER rows remain untouched.
    legacy_deactivated_list: list[str] = []
    touched_atic_pnos = {obj.policy_number.upper() for obj in touched_existing_atic}
    for existing_obj in existing_all:
        pno_upper = existing_obj.policy_number.upper()
        if pno_upper in parsed_by_policy or pno_upper in touched_atic_pnos or not existing_obj.is_active:
            continue
        if existing_obj.carrier == LiabilityPolicy.Carrier.ATIC and (existing_obj.status or "").strip():
            continue
        ex_base = existing_obj.derived_policy.upper()
        ex_med = (existing_obj.medallion_no or "").strip().upper()
        if ex_base in winning_bases or (ex_med and ex_med in winning_medallions):
            existing_obj.is_active = False
            existing_obj.updated_at = now_ts
            to_update.append(existing_obj)
            legacy_deactivated_list.append(pno_upper)

    update_fields = [
        "carrier",
        "derived_policy",
        "medallion_no",
        "classification",
        "status",
        "insured_type",
        "insured_name",
        "effective_date",
        "expiration_date",
        "annual_premium",
        "statement_as_of",
        "is_active",
        "notes",
        "updated_at",
        "updated_by",
    ]

    if not dry_run:
        with transaction.atomic():
            if to_create:
                LiabilityPolicy.objects.bulk_create(to_create, batch_size=2000)
            if to_update:
                LiabilityPolicy.objects.bulk_update(to_update, fields=update_fields, batch_size=2000)

            if existing_cfg is not None:
                InsuranceSettings.objects.filter(pk=1).update(
                    last_liability_upload_at=now_ts,
                    updated_at=now_ts,
                )
            else:
                InsuranceSettings.objects.create(pk=1, last_liability_upload_at=now_ts)

            AticImportRun.objects.create(
                filename=clean_name,
                rows_read=rows_read,
                created=created_count,
                updated=updated_count,
                in_force_count=in_force_count,
                total_in_force_premium=total_in_force_premium,
                matched_medallions_count=matched_medallions_count,
                unmatched_in_force_count=unmatched_in_force_count,
                unrecognized_statuses=unrecognized_statuses,
                source=source,
            )

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="atic_policy_data_import",
                action="ATIC_LIABILITY_IMPORTED",
                diff_json={
                    "filename": clean_name,
                    "source": source,
                    "rows_read": rows_read,
                    "created": created_count,
                    "updated": updated_count,
                    "in_force_count": in_force_count,
                    "in_force_premium": f"{total_in_force_premium:.2f}",
                    "matched_medallions": matched_medallions_count,
                    "unmatched_in_force": unmatched_in_force_count,
                    "unrecognized_statuses": unrecognized_statuses,
                    "rate_changes": rate_changes[:25],
                    "preserved_premium_policies": preserved_premium_logs[:25],
                    "medallion_collisions": medallion_collisions[:25],
                    "legacy_deactivated": legacy_deactivated_list[:25],
                },
            )
            transaction.on_commit(invalidate_insurance_cache)

    return {
        "ok": True,
        "dry_run": dry_run,
        "filename": clean_name,
        "rows_read": rows_read,
        "created": created_count,
        "updated": updated_count,
        "in_force_count": in_force_count,
        "in_force_premium": f"{total_in_force_premium:.2f}",
        "matched_medallions": matched_medallions_count,
        "unmatched_in_force": unmatched_in_force_count,
        "unrecognized_statuses": unrecognized_statuses,
        "rate_changes_count": len(rate_changes),
        "preserved_premium_count": len(preserved_premium_logs),
        "legacy_deactivated_count": len(legacy_deactivated_list),
    }
