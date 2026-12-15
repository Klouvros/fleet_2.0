import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from django.db import transaction
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.time_utils import eastern_today
from apps.insurance.models import (
    InsuranceSettings,
    LiabilityPolicy,
    MedallionInsuranceLink,
    MedallionSurcharge,
    WorkersCompDueItem,
    WorkersCompPolicy,
    normalize_derived_policy,
    normalize_lease_type,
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
    if raw is None or raw == "":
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
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%Y/%m/%d", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).date()
        except ValueError:
            continue
    return None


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
    existing = {p.derived_policy.upper(): p for p in LiabilityPolicy.objects.all()}
    before_active = [p for p in existing.values() if p.is_active]
    before_count = len(before_active)
    before_total = _q2(sum((Decimal(p.annual_premium) for p in before_active), ZERO))
    before_monthly_net = (
        _q4((before_total / Decimal(before_count)) * cfg.net_factor / TWELVE)
        if before_count > 0
        else Decimal("0.0000")
    )

    created_count = 0
    updated_count = 0
    projected_active: dict[str, Decimal] = {p.derived_policy.upper(): Decimal(p.annual_premium) for p in before_active}
    for dkey, item in parsed.items():
        if dkey in existing:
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
                obj = existing.get(dkey)
                if obj is None:
                    LiabilityPolicy.objects.create(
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
                else:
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
        parsed[pol_no] = {
            "policy_number": pol_no[:40],
            "insured_name": str(_row_val(row, col_ins) or "").strip()[:150],
            "pay_plan": str(_row_val(row, col_plan) or "").strip().upper()[:30],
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
                    WorkersCompPolicy.objects.create(
                        policy_number=pno,
                        insured_name=item["insured_name"],
                        pay_plan=item["pay_plan"],
                        annual_premium=item["annual_premium"],
                        medallion_count_override=item["medallion_count_override"],
                        is_active=True,
                        updated_by=actor,
                    )
                else:
                    if item["insured_name"]:
                        obj.insured_name = item["insured_name"]
                    if item["pay_plan"]:
                        obj.pay_plan = item["pay_plan"]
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
    col_mgmt = _find_col(hmap, "managing co", "managing")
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

    parsed: list[dict] = []
    for row in rows[hdr_idx + 1 :]:
        pol_no = str(_row_val(row, col_pol) or "").strip().upper()
        if not pol_no or pol_no in ("TOTAL", "GRAND TOTAL", "POLICY"):
            continue
        parsed.append(
            {
                "policy_number": pol_no[:40],
                "medallion_no": str(_row_val(row, col_med) or "").strip().upper()[:20],
                "broker": str(_row_val(row, col_broker) or "").strip()[:40],
                "managing_co": str(_row_val(row, col_mgmt) or "").strip()[:40],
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

    before_open = WorkersCompDueItem.objects.filter(is_resolved=False).count()
    preserved_resolved = WorkersCompDueItem.objects.filter(is_resolved=True).count()
    total_asof_due = _q2(sum((r["asof_due_amt"] for r in parsed), ZERO))
    pending_cancels = sum(1 for r in parsed if r["can_date"] or r["can_pend"])

    if not dry_run:
        cfg = InsuranceSettings.get_solo()
        with transaction.atomic():
            # Replace only open unresolved due rows; preserve resolved audit history cleanly
            WorkersCompDueItem.objects.filter(is_resolved=False).delete()
            WorkersCompDueItem.objects.bulk_create(
                [WorkersCompDueItem(**item, is_resolved=False) for item in parsed]
            )
            cfg.last_wc_due_upload_at = timezone.now()
            if actor is not None:
                cfg.updated_by = actor
            cfg.save(update_fields=["last_wc_due_upload_at", "updated_by", "updated_at"])

            AuditLog.objects.create(
                actor=actor,
                module="insurance_finance",
                record_id="wc_due_statement",
                action="INSURANCE_WC_DUE_IMPORTED",
                diff_json={
                    "filename": filename,
                    "before_open": before_open,
                    "after_open": len(parsed),
                    "preserved_resolved": preserved_resolved,
                    "total_asof_due": str(total_asof_due),
                },
            )

    return {
        "statement_type": "wc_due",
        "statement_label": "Hereford Workers' Comp Due Statement",
        "dry_run": dry_run,
        "parsed_count": len(parsed),
        "before_count": before_open,
        "after_count": len(parsed),
        "preserved_resolved_count": preserved_resolved,
        "total_asof_due": total_asof_due,
        "pending_cancellations": pending_cancels,
        "sample_rows": parsed[:10],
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

        for label, prefixes, bucket in (
            ("liability", ("insurance policies",), liab_rows),
            ("fleet_links", ("fleet medallion insurance polic", "fleet medallion insurance"), fleet_pol_rows),
            ("wc_due", ("workers comp due", "wc due"), wc_due_rows),
            ("drivers", ("all current drivers", "current drivers"), drivers_rows),
            ("surcharges", ("surcharges_qml", "surcharge worksheet"), surcharges_rows),
            ("sheet37", ("sheet37",), sheet37_rows),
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
        col_mgmt = _find_col(hmap, "managing co", "managing")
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
                        "medallion_no": str(_row_val(row, col_med) or "").strip().upper()[:20],
                        "broker": str(_row_val(row, col_broker) or "").strip()[:40],
                        "managing_co": str(_row_val(row, col_mgmt) or "").strip()[:40],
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
                    derived_policy=dkey,
                    defaults={
                        "policy_number": item["policy_number"],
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
                    "total_annual_premium": str(proj_total),
                },
            )

    return {
        "workbook_type": "insurance_xlsx",
        "dry_run": dry_run,
        "loaded_sheets": loaded_sheets,
        "counts": {
            "liability_policies": len(liab_parsed),
            "medallion_links": len(links_parsed),
            "wc_due_items": len(wc_due_parsed),
            "surcharges": len(surcharges_parsed),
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
                WorkersCompPolicy.objects.update_or_create(
                    policy_number=pno,
                    defaults={
                        "insured_name": item["insured_name"],
                        "pay_plan": item["pay_plan"],
                        "annual_premium": item["annual_premium"],
                        "medallion_count_override": item["medallion_count_override"],
                        "is_active": True,
                        "updated_by": actor,
                    },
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
