"""
Streaming `QML CRM.xlsx` Workbook Preloader (Superuser-Only + CLI).

Explicitly skips massive/redundant legacy AppSheet tabs (`TLC_License_Check` 180k rows,
`Medallions`, `Medallions_Drivers`, `MedHistory`, `Pivot Table 3`, `Notes`, `Campaigns`,
`README`) and streams `Opportunities`, `Cases`, `Insurance`, and `Contacts` via
`openpyxl.load_workbook(..., read_only=True, data_only=True)` with low RAM overhead.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re

import openpyxl
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.core.cache_utils import invalidate_crm_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.crm.models import (
    CrmCase,
    CrmContact,
    CrmOpportunity,
    normalize_crm_hack,
    normalize_crm_medallion,
)
from apps.pos_mirror.models import PosDriver

SKIPPED_SHEETS_LOWER = frozenset(
    {
        "tlc_license_check",
        "medallions",
        "medallions_drivers",
        "medhistory",
        "pivot table 3",
        "notes",
        "campaigns",
        "readme",
    }
)

# Canonical normalization alias maps matching seeded CrmDropdownOption labels
STAGE_ALIASES = {
    "wait list": "Wait List",
    "waitlist": "Wait List",
    "waiting list": "Wait List",
    "open": "Open / Quoted",
    "open / quoted": "Open / Quoted",
    "open/quoted": "Open / Quoted",
    "quoted": "Open / Quoted",
    "in progress": "Open / Quoted",
    "prospect": "Open / Quoted",
    "closed won": "Closed Won",
    "won": "Closed Won",
    "closed-won": "Closed Won",
    "closed lost": "Closed Lost",
    "lost": "Closed Lost",
    "closed-lost": "Closed Lost",
}

SOURCE_ALIASES = {
    "worked at qml": "Worked at QML",
    "qml": "Worked at QML",
    "returning driver": "Worked at QML",
    "referral": "Referral",
    "referred": "Referral",
    "drove by building": "Drove By Building",
    "walk in": "Drove By Building",
    "walk-in": "Drove By Building",
    "drive by": "Drove By Building",
    "clubhouse": "Clubhouse",
    "facebook": "Facebook",
    "fb": "Facebook",
    "google": "Google",
    "text blast": "Text Blast",
    "sms": "Text Blast",
    "text": "Text Blast",
    "flyer": "Flyer",
    "other": "Other",
}

LEASE_TYPE_ALIASES = {
    "dov": "DOV",
    "d.o.v": "DOV",
    "d.o.v.": "DOV",
    "weekly": "Weekly",
    "wkly": "Weekly",
    "mod": "MOD",
    "manager": "Manager",
    "mgr": "Manager",
    "weekly-dov": "Weekly-DOV",
    "weekly/dov": "Weekly-DOV",
    "weekly dov": "Weekly-DOV",
}

VEHICLE_MODEL_ALIASES = {
    "sienna": "Toyota Sienna",
    "toyota sienna": "Toyota Sienna",
    "rav4": "Toyota RAV4",
    "rav 4": "Toyota RAV4",
    "toyota rav4": "Toyota RAV4",
    "toyota rav 4": "Toyota RAV4",
    "nv200": "Nissan NV200",
    "nv 200": "Nissan NV200",
    "nissan nv200": "Nissan NV200",
    "transit": "Ford Transit Connect",
    "transit connect": "Ford Transit Connect",
    "ford transit": "Ford Transit Connect",
    "ford transit connect": "Ford Transit Connect",
    "escape": "Ford Escape",
    "ford escape": "Ford Escape",
    "hybrid": "Hybrid",
    "hyb": "Hybrid",
    "any": "Any",
}

RETURN_REASON_ALIASES = {
    "switch": "Switch",
    "switching": "Switch",
    "vacation": "Vacation",
    "new": "New",
    "new car": "New",
    "repossession": "Repossession",
    "repo": "Repossession",
    "emergency": "Emergency",
    "we pick up": "We Pick Up",
    "pick up": "We Pick Up",
    "pickup": "We Pick Up",
    "price": "Price",
    "other": "Other",
}

CASE_MARKED_ALIASES = {
    "scheduled": "Scheduled",
    "inventory": "Inventory",
    "in inventory": "Inventory",
    "unavailable": "Unavailable",
    "medallion returned": "Medallion Returned",
    "medallion returned to owner": "Medallion Returned to Owner",
    "returned to owner": "Medallion Returned to Owner",
    "new": "New",
}

CASE_UPCOMING_ALIASES = {
    "available": "Available",
    "avail": "Available",
    "reserved": "Reserved",
    "leased": "Leased",
}

LOST_REASON_ALIASES = {
    "price": "Price",
    "too expensive": "Price",
    "chose uber / lyft": "Chose Uber / Lyft",
    "uber": "Chose Uber / Lyft",
    "lyft": "Chose Uber / Lyft",
    "uber/lyft": "Chose Uber / Lyft",
    "no vehicle available": "No Vehicle Available",
    "no car": "No Vehicle Available",
    "not approved by insurance": "Not Approved by Insurance",
    "not approved": "Not Approved by Insurance",
    "insurance": "Not Approved by Insurance",
    "no response": "No Response",
    "ghosted": "No Response",
    "other": "Other",
}


def _norm_header(val) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(val or "").strip().lower()).strip()


def _clean_str(val, max_len: int = 255) -> str:
    if val is None:
        return ""
    text = str(val).strip()
    if text.lower() in ("none", "nan", "null", "#n/a", "#ref!", "#value!"):
        return ""
    return text[:max_len]


def _normalize_alias(raw, aliases: dict[str, str], default: str = "", max_len: int = 80) -> str:
    text = _clean_str(raw, max_len=max_len)
    if not text:
        return default
    key = re.sub(r"\s+", " ", text).strip().lower()
    return aliases.get(key, text)


def _parse_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val or "").strip().lower()
    return text in ("1", "true", "yes", "y", "validated", "checked", "done", "ok", "x")


def _parse_decimal(val) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"))
    text = str(val).strip().replace("$", "").replace(",", "")
    if not text or text.lower() in ("none", "nan", "-", "n/a"):
        return None
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _parse_int(val, *, max_val: int = 32767) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        iv = int(round(val))
        return iv if 0 <= iv <= max_val else None
    text = str(val).strip().replace(",", "")
    m = re.search(r"-?\d+", text)
    if not m:
        return None
    iv = int(m.group(0))
    return iv if 0 <= iv <= max_val else None


def _parse_date(val) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    text = str(val).strip()
    if not text or text.lower() in ("none", "nan", "n/a", "-"):
        return None
    for fmt in (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%Y-%m-%d %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
    ):
        try:
            return datetime.strptime(text[:22].strip(), fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_datetime(val) -> datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        if timezone.is_naive(val):
            return val.replace(tzinfo=EASTERN_TZ)
        return val
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, 12, 0, tzinfo=EASTERN_TZ)
    text = str(val).strip()
    if not text or text.lower() in ("none", "nan", "n/a", "-"):
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
    ):
        try:
            dt = datetime.strptime(text[:22].strip(), fmt)
            return dt.replace(tzinfo=EASTERN_TZ)
        except ValueError:
            continue
    d = _parse_date(text)
    if d:
        return datetime(d.year, d.month, d.day, 12, 0, tzinfo=EASTERN_TZ)
    return None


def _col_map(header_row: tuple) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, val in enumerate(header_row):
        norm = _norm_header(val)
        if norm and norm not in mapping:
            mapping[norm] = idx
    return mapping


def _get_cell(row: tuple, cmap: dict[str, int], *candidates: str):
    for cand in candidates:
        idx = cmap.get(cand)
        if idx is not None and idx < len(row):
            val = row[idx]
            if val is not None and str(val).strip() != "":
                return val
    return None


def _hash_ext_id(prefix: str, *parts: str) -> str:
    joined = "|".join(str(p or "").strip().upper() for p in parts)
    return f"{prefix}-{hashlib.sha256(joined.encode('utf-8')).hexdigest()[:20]}"


def import_crm_workbook(
    file_path: str,
    *,
    dry_run: bool = False,
    actor=None,
) -> dict:
    """
    Stream `QML CRM.xlsx` with openpyxl `read_only=True, data_only=True`, skipping
    massive/redundant legacy sheets and upserting Opportunities, Cases, Insurance
    validations, and filtered Contacts idempotently.
    """
    summary: dict = {
        "dry_run": dry_run,
        "sheets_found": [],
        "sheets_skipped": [],
        "sheets_processed": [],
        "opportunities_created": 0,
        "opportunities_updated": 0,
        "cases_created": 0,
        "cases_updated": 0,
        "insurance_rows_scanned": 0,
        "insurance_opps_backfilled": 0,
        "insurance_cases_backfilled": 0,
        "contacts_scanned": 0,
        "contacts_imported": 0,
        "contacts_skipped_redundant": 0,
        "errors": [],
    }

    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    try:
        summary["sheets_found"] = list(wb.sheetnames)
        sheet_lookup = {name.strip().lower(): name for name in wb.sheetnames}

        for name in wb.sheetnames:
            if name.strip().lower() in SKIPPED_SHEETS_LOWER:
                summary["sheets_skipped"].append(name)

        with transaction.atomic():
            # ----------------------------------------------------------------
            # 1. Opportunities
            # ----------------------------------------------------------------
            opp_sheet_name = sheet_lookup.get("opportunities")
            if opp_sheet_name:
                summary["sheets_processed"].append(opp_sheet_name)
                ws = wb[opp_sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if header:
                    cmap = _col_map(header)
                    existing_by_ext = {
                        o.external_id: o
                        for o in CrmOpportunity.objects.exclude(external_id="")
                    }
                    to_create: list[CrmOpportunity] = []
                    to_update: list[CrmOpportunity] = []
                    seen_ext: set[str] = set()
                    update_fields = [
                        "driver_hack",
                        "driver_name",
                        "email",
                        "phone",
                        "created_datetime",
                        "source",
                        "model_looking_for",
                        "lease_looking_for",
                        "quoted_amount",
                        "stage",
                        "lost_reason",
                        "note",
                        "follow_up_date",
                        "follow_up_notes",
                        "owner",
                        "validated",
                        "close_date",
                        "medallion_no",
                        "lease_type",
                        "vehicle_model",
                        "vehicle_year",
                        "lease_amount",
                        "deposit",
                        "deposit_weekly",
                        "deposit_weeks",
                        "deposit_notes",
                        "discount_amount",
                        "discount_term",
                        "discount_notes",
                        "starting_days_free",
                        "starting_discount",
                    ]

                    for row_idx, row in enumerate(rows_iter, start=2):
                        if not row or not any(c is not None and str(c).strip() != "" for c in row):
                            continue
                        raw_ext = _clean_str(
                            _get_cell(row, cmap, "opportunity id", "id", "row id", "key"),
                            max_len=64,
                        )
                        hack = normalize_crm_hack(
                            _get_cell(row, cmap, "hack", "driver hack", "hack license", "tlc", "tlc license", "license")
                        )
                        name = _clean_str(
                            _get_cell(row, cmap, "driver name", "name", "contact", "contact name", "driver"),
                            max_len=150,
                        )
                        med = normalize_crm_medallion(
                            _get_cell(row, cmap, "medallion", "medallion no", "med")
                        )
                        created_dt = _parse_datetime(
                            _get_cell(row, cmap, "date", "created", "created date", "created datetime", "timestamp", "date created")
                        ) or timezone.now()
                        stage = _normalize_alias(
                            _get_cell(row, cmap, "stage", "status"),
                            STAGE_ALIASES,
                            default="Open / Quoted",
                            max_len=60,
                        )
                        if not raw_ext:
                            raw_ext = _hash_ext_id(
                                "OPP",
                                hack,
                                name,
                                med,
                                created_dt.date().isoformat(),
                                stage,
                            )
                        if raw_ext in seen_ext:
                            raw_ext = _hash_ext_id("OPP", raw_ext, str(row_idx))
                        seen_ext.add(raw_ext)

                        fields_dict = {
                            "driver_hack": hack,
                            "driver_name": name,
                            "email": _clean_str(_get_cell(row, cmap, "email", "driver email"), max_len=150),
                            "phone": _clean_str(_get_cell(row, cmap, "phone", "cell", "cell phone", "phone number"), max_len=40),
                            "created_datetime": created_dt,
                            "source": _normalize_alias(
                                _get_cell(row, cmap, "opportunity source", "source", "lead source"),
                                SOURCE_ALIASES,
                                max_len=80,
                            ),
                            "model_looking_for": _normalize_alias(
                                _get_cell(row, cmap, "model looking for", "vehicle looking for", "car looking for"),
                                VEHICLE_MODEL_ALIASES,
                                max_len=80,
                            ),
                            "lease_looking_for": _normalize_alias(
                                _get_cell(row, cmap, "lease looking for", "desired lease"),
                                LEASE_TYPE_ALIASES,
                                max_len=80,
                            ),
                            "quoted_amount": _parse_decimal(
                                _get_cell(row, cmap, "quoted amount", "quote", "quoted")
                            ),
                            "stage": stage,
                            "lost_reason": _normalize_alias(
                                _get_cell(row, cmap, "lost reason", "reason lost"),
                                LOST_REASON_ALIASES,
                                max_len=160,
                            ),
                            "note": _clean_str(_get_cell(row, cmap, "note", "notes", "comments"), max_len=4000),
                            "follow_up_date": _parse_date(
                                _get_cell(row, cmap, "follow up date", "followup date", "follow up")
                            ),
                            "follow_up_notes": _clean_str(
                                _get_cell(row, cmap, "follow up notes", "followup notes"), max_len=4000
                            ),
                            "owner": _clean_str(
                                _get_cell(row, cmap, "owner", "opportunity owner", "rep", "assigned to"),
                                max_len=120,
                            ),
                            "validated": _parse_bool(_get_cell(row, cmap, "validated", "validate")),
                            "close_date": _parse_date(_get_cell(row, cmap, "close date", "closed date")),
                            "medallion_no": med,
                            "lease_type": _normalize_alias(
                                _get_cell(row, cmap, "lease type", "deal lease type"),
                                LEASE_TYPE_ALIASES,
                                max_len=60,
                            ),
                            "vehicle_model": _normalize_alias(
                                _get_cell(row, cmap, "vehicle model", "model", "car model"),
                                VEHICLE_MODEL_ALIASES,
                                max_len=80,
                            ),
                            "vehicle_year": _parse_int(
                                _get_cell(row, cmap, "vehicle year", "year", "car year")
                            ),
                            "lease_amount": _parse_decimal(
                                _get_cell(row, cmap, "lease amount", "weekly lease", "amount")
                            ),
                            "deposit": _parse_decimal(_get_cell(row, cmap, "deposit", "security deposit")),
                            "deposit_weekly": _parse_decimal(
                                _get_cell(row, cmap, "deposit weekly", "weekly deposit")
                            ),
                            "deposit_weeks": _parse_int(_get_cell(row, cmap, "deposit weeks")),
                            "deposit_notes": _clean_str(
                                _get_cell(row, cmap, "deposit notes", "deposit note"), max_len=255
                            ),
                            "discount_amount": _parse_decimal(
                                _get_cell(row, cmap, "discount amount", "discount")
                            ),
                            "discount_term": _clean_str(
                                _get_cell(row, cmap, "discount term"), max_len=80
                            ),
                            "discount_notes": _clean_str(
                                _get_cell(row, cmap, "discount notes", "discount note"), max_len=255
                            ),
                            "starting_days_free": _parse_int(
                                _get_cell(row, cmap, "starting days free", "days free", "free days")
                            ),
                            "starting_discount": _parse_decimal(
                                _get_cell(row, cmap, "starting discount")
                            ),
                        }

                        existing = existing_by_ext.get(raw_ext)
                        if existing is not None:
                            for k, v in fields_dict.items():
                                setattr(existing, k, v)
                            to_update.append(existing)
                        else:
                            ins_val = _parse_bool(
                                _get_cell(row, cmap, "insurance validated", "insurance validate")
                            )
                            obj = CrmOpportunity(
                                external_id=raw_ext,
                                insurance_validated=ins_val,
                                **fields_dict,
                            )
                            to_create.append(obj)

                    if to_create:
                        CrmOpportunity.objects.bulk_create(to_create, batch_size=500)
                        summary["opportunities_created"] = len(to_create)
                    if to_update:
                        CrmOpportunity.objects.bulk_update(
                            to_update, update_fields, batch_size=500
                        )
                        summary["opportunities_updated"] = len(to_update)

            # ----------------------------------------------------------------
            # 2. Cases (Returns & Inventory)
            # ----------------------------------------------------------------
            case_sheet_name = sheet_lookup.get("cases")
            if case_sheet_name:
                summary["sheets_processed"].append(case_sheet_name)
                ws = wb[case_sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if header:
                    cmap = _col_map(header)
                    existing_by_ext = {
                        c.external_id: c
                        for c in CrmCase.objects.exclude(external_id="")
                    }
                    to_create_c: list[CrmCase] = []
                    to_update_c: list[CrmCase] = []
                    seen_ext_c: set[str] = set()
                    case_update_fields = [
                        "date_added",
                        "medallion_no",
                        "driver_hack",
                        "contact_name",
                        "scheduled_return_date",
                        "return_reason",
                        "note",
                        "vehicle_year",
                        "vehicle_model",
                        "marked",
                        "return_datetime",
                        "return_date",
                        "validated",
                        "upcoming_status",
                        "lease_date",
                        "upcoming_hack",
                        "owner",
                    ]

                    for row_idx, row in enumerate(rows_iter, start=2):
                        if not row or not any(c is not None and str(c).strip() != "" for c in row):
                            continue
                        med = normalize_crm_medallion(
                            _get_cell(row, cmap, "medallion", "medallion no", "med")
                        )
                        if not med:
                            continue
                        raw_ext = _clean_str(
                            _get_cell(row, cmap, "case id", "id", "row id", "key"),
                            max_len=64,
                        )
                        date_added = (
                            _parse_date(_get_cell(row, cmap, "date added", "date", "created", "created date"))
                            or eastern_today()
                        )
                        hack = normalize_crm_hack(
                            _get_cell(row, cmap, "hack", "driver hack", "hack license", "tlc")
                        )
                        ret_dt_val = _parse_datetime(
                            _get_cell(row, cmap, "return datetime", "return time", "returned at")
                        )
                        ret_date = _parse_date(
                            _get_cell(row, cmap, "return date", "returned date", "actual return date")
                        ) or (ret_dt_val.date() if ret_dt_val else None)

                        if not raw_ext:
                            raw_ext = _hash_ext_id(
                                "CASE",
                                med,
                                date_added.isoformat(),
                                hack,
                                ret_date.isoformat() if ret_date else "",
                            )
                        if raw_ext in seen_ext_c:
                            raw_ext = _hash_ext_id("CASE", raw_ext, str(row_idx))
                        seen_ext_c.add(raw_ext)

                        marked = _normalize_alias(
                            _get_cell(row, cmap, "marked", "status", "case status"),
                            CASE_MARKED_ALIASES,
                            default="Inventory" if ret_date else "Scheduled",
                            max_len=60,
                        )
                        upcoming = _normalize_alias(
                            _get_cell(row, cmap, "upcoming", "upcoming status"),
                            CASE_UPCOMING_ALIASES,
                            default="Available",
                            max_len=40,
                        )
                        lease_date = _parse_date(_get_cell(row, cmap, "lease date", "leased date"))
                        if lease_date and upcoming == "Available":
                            upcoming = "Leased"

                        fields_dict = {
                            "date_added": date_added,
                            "medallion_no": med,
                            "driver_hack": hack,
                            "contact_name": _clean_str(
                                _get_cell(row, cmap, "contact", "contact name", "driver", "driver name", "name"),
                                max_len=150,
                            ),
                            "scheduled_return_date": _parse_date(
                                _get_cell(row, cmap, "scheduled return date", "scheduled return", "scheduled date")
                            ),
                            "return_reason": _normalize_alias(
                                _get_cell(row, cmap, "return reason", "reason"),
                                RETURN_REASON_ALIASES,
                                max_len=80,
                            ),
                            "note": _clean_str(_get_cell(row, cmap, "note", "notes", "comments"), max_len=4000),
                            "vehicle_year": _parse_int(
                                _get_cell(row, cmap, "vehicle year", "year", "car year")
                            ),
                            "vehicle_model": _normalize_alias(
                                _get_cell(row, cmap, "vehicle model", "model", "car model"),
                                VEHICLE_MODEL_ALIASES,
                                max_len=80,
                            ),
                            "marked": marked,
                            "return_datetime": ret_dt_val,
                            "return_date": ret_date,
                            "validated": _parse_bool(_get_cell(row, cmap, "validated", "validate")),
                            "upcoming_status": upcoming,
                            "lease_date": lease_date,
                            "upcoming_hack": normalize_crm_hack(
                                _get_cell(row, cmap, "upcoming hack", "new driver hack", "next hack")
                            ),
                            "owner": _clean_str(
                                _get_cell(row, cmap, "owner", "case owner", "rep"),
                                max_len=120,
                            ),
                        }

                        existing = existing_by_ext.get(raw_ext)
                        if existing is not None:
                            for k, v in fields_dict.items():
                                setattr(existing, k, v)
                            to_update_c.append(existing)
                        else:
                            ins_val = _parse_bool(
                                _get_cell(row, cmap, "insurance validated", "insurance validate")
                            )
                            to_create_c.append(
                                CrmCase(
                                    external_id=raw_ext,
                                    insurance_validated=ins_val,
                                    **fields_dict,
                                )
                            )

                    if to_create_c:
                        CrmCase.objects.bulk_create(to_create_c, batch_size=500)
                        summary["cases_created"] = len(to_create_c)
                    if to_update_c:
                        CrmCase.objects.bulk_update(
                            to_update_c, case_update_fields, batch_size=500
                        )
                        summary["cases_updated"] = len(to_update_c)

            # ----------------------------------------------------------------
            # 3. Insurance (backfill insurance_validated=True on matching Opps & Cases)
            # ----------------------------------------------------------------
            ins_sheet_name = sheet_lookup.get("insurance")
            if ins_sheet_name:
                summary["sheets_processed"].append(ins_sheet_name)
                ws = wb[ins_sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if header:
                    cmap = _col_map(header)
                    opps_by_key: dict[tuple[str, str], list[CrmOpportunity]] = {}
                    for o in CrmOpportunity.objects.filter(insurance_validated=False):
                        if o.driver_hack or o.medallion_no:
                            opps_by_key.setdefault((o.driver_hack, o.medallion_no), []).append(o)
                    cases_by_key: dict[tuple[str, str], list[CrmCase]] = {}
                    for c in CrmCase.objects.filter(insurance_validated=False):
                        cases_by_key.setdefault((c.driver_hack, c.medallion_no), []).append(c)

                    opps_to_mark: dict[int, CrmOpportunity] = {}
                    cases_to_mark: dict[int, CrmCase] = {}
                    now_ts = timezone.now()

                    for row in rows_iter:
                        if not row or not any(c is not None and str(c).strip() != "" for c in row):
                            continue
                        summary["insurance_rows_scanned"] += 1
                        raw_val_col = _get_cell(
                            row, cmap, "validated", "insurance validated", "insurance validate", "status"
                        )
                        if raw_val_col is not None and str(raw_val_col).strip().lower() in (
                            "false",
                            "no",
                            "0",
                            "pending",
                            "unvalidated",
                        ):
                            continue
                        hack = normalize_crm_hack(
                            _get_cell(row, cmap, "hack", "driver hack", "hack license", "tlc")
                        )
                        med = normalize_crm_medallion(
                            _get_cell(row, cmap, "medallion", "medallion no", "med")
                        )
                        ins_date = _parse_date(
                            _get_cell(row, cmap, "date", "effective date", "close date", "return date", "timestamp")
                        )
                        if not hack and not med:
                            continue

                        for o in opps_by_key.get((hack, med), []):
                            if o.pk in opps_to_mark:
                                continue
                            o_date = o.close_date or (
                                o.created_datetime.date() if o.created_datetime else None
                            )
                            if ins_date is None or o_date is None or abs((ins_date - o_date).days) <= 21:
                                o.insurance_validated = True
                                o.insurance_validated_at = now_ts
                                opps_to_mark[o.pk] = o

                        for c in cases_by_key.get((hack, med), []):
                            if c.pk in cases_to_mark:
                                continue
                            c_date = c.return_date or c.date_added
                            if ins_date is None or c_date is None or abs((ins_date - c_date).days) <= 21:
                                c.insurance_validated = True
                                c.insurance_validated_at = now_ts
                                cases_to_mark[c.pk] = c

                    if opps_to_mark:
                        CrmOpportunity.objects.bulk_update(
                            list(opps_to_mark.values()),
                            ["insurance_validated", "insurance_validated_at"],
                            batch_size=500,
                        )
                        summary["insurance_opps_backfilled"] = len(opps_to_mark)
                    if cases_to_mark:
                        CrmCase.objects.bulk_update(
                            list(cases_to_mark.values()),
                            ["insurance_validated", "insurance_validated_at"],
                            batch_size=500,
                        )
                        summary["insurance_cases_backfilled"] = len(cases_to_mark)

            # ----------------------------------------------------------------
            # 4. Contacts (selective lean import)
            # ----------------------------------------------------------------
            contacts_sheet_name = sheet_lookup.get("contacts")
            if contacts_sheet_name:
                summary["sheets_processed"].append(contacts_sheet_name)
                ws = wb[contacts_sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if header:
                    cmap = _col_map(header)
                    pos_hacks: set[str] = set()
                    try:
                        for h in PosDriver.objects.exclude(hack_license__isnull=True).values_list(
                            "hack_license", flat=True
                        ):
                            nh = normalize_crm_hack(h)
                            if nh:
                                pos_hacks.add(nh)
                    except DatabaseError:
                        pass

                    existing_contact_hacks = set(
                        CrmContact.objects.values_list("hack_license", flat=True)
                    )
                    batch: list[CrmContact] = []
                    seen_batch: set[str] = set()

                    for row in rows_iter:
                        if not row or not any(c is not None and str(c).strip() != "" for c in row):
                            continue
                        summary["contacts_scanned"] += 1
                        hk = normalize_crm_hack(
                            _get_cell(row, cmap, "hack", "hack license", "tlc", "tlc license", "license")
                        )
                        if not hk or hk in existing_contact_hacks or hk in seen_batch:
                            summary["contacts_skipped_redundant"] += 1
                            continue

                        lead_source = _normalize_alias(
                            _get_cell(row, cmap, "lead source", "source"),
                            SOURCE_ALIASES,
                            max_len=80,
                        )
                        contact_owner = _clean_str(
                            _get_cell(row, cmap, "contact owner", "owner"),
                            max_len=120,
                        )
                        has_crm_meta = bool(
                            lead_source
                            or (contact_owner and contact_owner.lower() != "qml fleet")
                        )
                        if hk in pos_hacks and not has_crm_meta:
                            summary["contacts_skipped_redundant"] += 1
                            continue

                        fn = _clean_str(_get_cell(row, cmap, "first name", "first"), max_len=80)
                        ln = _clean_str(_get_cell(row, cmap, "last name", "last"), max_len=80)
                        if not fn and not ln:
                            full = _clean_str(_get_cell(row, cmap, "name", "full name", "driver name"), max_len=150)
                            if " " in full:
                                fn, ln = full.split(" ", 1)
                                fn, ln = fn[:80], ln[:80]
                            else:
                                fn = full[:80]

                        batch.append(
                            CrmContact(
                                hack_license=hk,
                                first_name=fn,
                                last_name=ln,
                                email=_clean_str(_get_cell(row, cmap, "email"), max_len=150),
                                phone=_clean_str(_get_cell(row, cmap, "phone", "cell", "cell phone"), max_len=40),
                                lead_source=lead_source,
                                contact_owner=contact_owner,
                                tlc_expiration_date=_parse_date(
                                    _get_cell(row, cmap, "tlc expiration", "tlc expiration date", "expiration date")
                                ),
                                notes=_clean_str(_get_cell(row, cmap, "notes", "note"), max_len=2000),
                            )
                        )
                        seen_batch.add(hk)

                        if len(batch) >= 1000:
                            CrmContact.objects.bulk_create(
                                batch, batch_size=1000, ignore_conflicts=True
                            )
                            summary["contacts_imported"] += len(batch)
                            batch.clear()

                    if batch:
                        CrmContact.objects.bulk_create(
                            batch, batch_size=1000, ignore_conflicts=True
                        )
                        summary["contacts_imported"] += len(batch)

            if dry_run:
                transaction.set_rollback(True)
            else:
                AuditLog.objects.create(
                    actor=actor,
                    module="crm",
                    record_id="crm_workbook_import",
                    action="CRM_WORKBOOK_IMPORTED",
                    diff_json={
                        "opportunities_created": summary["opportunities_created"],
                        "opportunities_updated": summary["opportunities_updated"],
                        "cases_created": summary["cases_created"],
                        "cases_updated": summary["cases_updated"],
                        "insurance_opps_backfilled": summary["insurance_opps_backfilled"],
                        "insurance_cases_backfilled": summary["insurance_cases_backfilled"],
                        "contacts_imported": summary["contacts_imported"],
                    },
                )
    finally:
        wb.close()

    if not dry_run:
        invalidate_crm_cache()

    return summary
