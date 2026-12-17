"""Curb Taxitronic SOAP 1.1 client for Get_Payments & Get_Manual_Payments."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from xml.sax.saxutils import escape as xml_escape

import requests
from django.db import transaction

from apps.core.cache_utils import invalidate_csuite_cache
from apps.core.models import AuditLog
from apps.core.time_utils import EASTERN_TZ, eastern_today
from apps.csuite.models import CurbChargeback, CurbSettlementDay
from apps.driver_requests.curb import CURB_SOAP_NAMESPACE
from apps.driver_requests.models import CurbApiSettings

TWO_PLACES = Decimal("0.01")
SIX_PLACES = Decimal("0.000001")
ZERO = Decimal("0.00")

SOAP_ACTION_GET_PAYMENTS = f'"{CURB_SOAP_NAMESPACE}Get_Payments"'
SOAP_ACTION_GET_MANUAL_PAYMENTS = f'"{CURB_SOAP_NAMESPACE}Get_Manual_Payments"'


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _parse_dec(val: str | None, default: Decimal = ZERO) -> Decimal:
    cleaned = (val or "").strip().replace("$", "").replace(",", "")
    if not cleaned:
        return default
    try:
        return Decimal(cleaned).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return default


def _parse_curb_datetime(raw: str | None) -> tuple[date | None, datetime | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    # Handle ISO 8601 (2026-12-07T08:15:00) and US date/datetime formats (12/07/2026 08:15:00 AM)
    iso_clean = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=EASTERN_TZ)
        return dt.date(), dt
    except ValueError:
        pass
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.date(), dt.replace(tzinfo=EASTERN_TZ)
        except ValueError:
            continue
    return None, None


def _child_text(elem: ET.Element, *names: str) -> str:
    lower_names = {n.lower() for n in names}
    # Check attributes first
    for k, v in elem.attrib.items():
        if k.lower() in lower_names and v is not None:
            return v.strip()
    # Then direct/nested child tags
    for child in elem:
        if _strip_ns(child.tag).lower() in lower_names:
            return (child.text or "").strip()
    return ""


def _extract_result_container(xml_text: str, result_tag: str) -> tuple[bool, ET.Element | None, str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return False, None, f"Invalid Curb SOAP XML: {exc}"

    target_el = None
    for elem in root.iter():
        if _strip_ns(elem.tag) == result_tag:
            target_el = elem
            break

    if target_el is None:
        fault = root.find(".//faultstring")
        if fault is not None and (fault.text or "").strip():
            return False, None, f"SOAP Fault: {(fault.text or '').strip()}"
        return False, None, f"Missing <{result_tag}> in Curb SOAP response"

    if len(target_el) > 0:
        return True, target_el, ""

    inner_text = (target_el.text or "").strip()
    if not inner_text:
        return True, target_el, ""
    if inner_text.startswith("<"):
        try:
            return True, ET.fromstring(inner_text), ""
        except ET.ParseError as exc:
            return False, None, f"Invalid embedded XML inside <{result_tag}>: {exc}"
    return False, None, inner_text[:200]


def parse_curb_payments_xml(xml_text: str) -> tuple[bool, list[dict], str]:
    """
    Parse SOAP response from Curb Get_Payments.
    Computes exact `effective_deductions = Total - (SubTotal + ProcessingFees + ServiceFee + DisbursementFee + ManualPayments)`
    so deductions match the Curb CSV / workbook to $0.00.
    """
    ok, container, err = _extract_result_container(xml_text, "Get_PaymentsResult")
    if not ok or container is None:
        return False, [], err

    parsed: list[dict] = []
    for elem in container.iter():
        if _strip_ns(elem.tag).lower() != "payment":
            continue
        payment_id = _child_text(elem, "PaymentId", "PaymentID", "Id")
        rec_date, pay_ts = _parse_curb_datetime(
            _child_text(elem, "PaymentDate", "Date", "ReceiptDate")
        )
        if not payment_id and rec_date:
            payment_id = f"CURB-{rec_date.isoformat()}"
        if not payment_id or rec_date is None:
            continue

        sub_total = _parse_dec(_child_text(elem, "SubTotal"))
        proc_fees = _parse_dec(_child_text(elem, "ProcessingFees"))
        manual_pmts = _parse_dec(_child_text(elem, "ManualPayments"))
        service_fee = _parse_dec(_child_text(elem, "ServiceFee"))
        disbursement_fee = _parse_dec(_child_text(elem, "DisbursementFee"))
        raw_ded_str = _child_text(elem, "Deductions")
        raw_api_ded = _parse_dec(raw_ded_str) if raw_ded_str else None
        total = _parse_dec(_child_text(elem, "Total"))
        status = _child_text(elem, "Status") or "Paid"

        effective_deductions = (
            total - (sub_total + proc_fees + service_fee + disbursement_fee + manual_pmts)
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        proc_rate = (
            (proc_fees / sub_total).quantize(SIX_PLACES, rounding=ROUND_HALF_UP)
            if sub_total != ZERO
            else Decimal("0.000000")
        )

        parsed.append(
            {
                "payment_id": payment_id[:80],
                "receipt_date": rec_date,
                "payment_timestamp": pay_ts,
                "sub_total": sub_total,
                "processing_fees": proc_fees,
                "deductions": effective_deductions,
                "raw_api_deductions": raw_api_ded,
                "service_fee": service_fee,
                "disbursement_fee": disbursement_fee,
                "chargebacks": manual_pmts,
                "total": total,
                "processing_rate": proc_rate,
                "status": status[:30],
            }
        )
    return True, parsed, ""


def parse_curb_manual_payments_xml(xml_text: str) -> tuple[bool, list[dict], str]:
    """Parse SOAP response from Curb Get_Manual_Payments into CurbChargeback rows."""
    ok, container, err = _extract_result_container(xml_text, "Get_Manual_PaymentsResult")
    if not ok or container is None:
        return False, [], err

    parsed: list[dict] = []
    for elem in container.iter():
        if _strip_ns(elem.tag).lower() != "manualpayment":
            continue
        mp_id = _child_text(elem, "ManualPaymentId", "ManualPaymentID", "Id")
        cb_date, _ = _parse_curb_datetime(
            _child_text(elem, "Date", "ManualPaymentDate", "ChargebackDate", "PaymentDate")
        )
        if not mp_id or cb_date is None:
            continue
        orig_date, _ = _parse_curb_datetime(
            _child_text(elem, "OriginalTransDate", "TransDate", "TripDate")
        )
        parsed.append(
            {
                "manual_payment_id": mp_id[:60],
                "category": _child_text(elem, "Category", "CategoryName")[:60],
                "status_name": _child_text(elem, "StatusName", "Status")[:40],
                "chargeback_date": cb_date,
                "original_trans_date": orig_date,
                "amount": _parse_dec(_child_text(elem, "Amount")),
                "medallion_no": _child_text(elem, "VehicleId", "CabNumber", "Medallion").upper()[:20],
                "driver_hack": _child_text(elem, "DriverId", "DriverID", "HackLicense")[:40],
                "trip_number": _child_text(elem, "TripNumber", "TripId")[:40],
                "case_number": _child_text(elem, "CaseNumber", "CaseNo")[:60],
                "note": _child_text(elem, "Note", "Notes", "Description")[:300],
            }
        )
    return True, parsed, ""


def _build_date_range_envelope(
    *,
    method_name: str,
    user_id: str,
    password: str,
    merchant: str,
    start_date: date,
    end_date: date,
) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        f'<{method_name} xmlns="{CURB_SOAP_NAMESPACE}">'
        f"<UserId>{xml_escape(user_id)}</UserId>"
        f"<Password>{xml_escape(password)}</Password>"
        f"<Merchant>{xml_escape(merchant)}</Merchant>"
        f"<startDate>{start_date.strftime('%m/%d/%Y')}</startDate>"
        f"<endDate>{end_date.strftime('%m/%d/%Y')}</endDate>"
        f"</{method_name}>"
        "</soap:Body>"
        "</soap:Envelope>"
    )


def _post_curb_soap(
    *,
    method_name: str,
    soap_action: str,
    start_date: date,
    end_date: date,
    settings_obj: CurbApiSettings | None = None,
    timeout: int = 30,
) -> tuple[bool, str, str]:
    cfg = settings_obj if settings_obj is not None else CurbApiSettings.get_solo()
    if not cfg.is_enabled:
        return False, "", "Curb API is disabled in Admin Settings."
    if not cfg.is_configured:
        return False, "", "Curb API credentials are not configured."
    try:
        password = cfg.get_password()
    except ValueError:
        return False, "", "Unable to decrypt stored Curb API password."

    envelope = _build_date_range_envelope(
        method_name=method_name,
        user_id=cfg.user_id,
        password=password,
        merchant=cfg.merchant,
        start_date=start_date,
        end_date=end_date,
    )
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": soap_action,
    }
    try:
        resp = requests.post(
            cfg.endpoint_url,
            data=envelope.encode("utf-8"),
            headers=headers,
            timeout=timeout,
        )
    except requests.Timeout:
        return False, "", f"Curb {method_name} request timed out after {timeout}s."
    except requests.RequestException as exc:
        return False, "", f"Curb {method_name} network error: {exc.__class__.__name__}"

    if resp.status_code != 200:
        return False, "", f"Curb {method_name} returned HTTP {resp.status_code}."
    return True, resp.text or "", ""


def fetch_curb_payments(
    start_date: date,
    end_date: date,
    *,
    settings_obj: CurbApiSettings | None = None,
    timeout: int = 30,
) -> dict:
    ok, xml_text, err = _post_curb_soap(
        method_name="Get_Payments",
        soap_action=SOAP_ACTION_GET_PAYMENTS,
        start_date=start_date,
        end_date=end_date,
        settings_obj=settings_obj,
        timeout=timeout,
    )
    if not ok:
        return {"ok": False, "payments": [], "error": err}
    parsed_ok, payments, parse_err = parse_curb_payments_xml(xml_text)
    return {"ok": parsed_ok, "payments": payments, "error": parse_err}


def fetch_curb_manual_payments(
    start_date: date,
    end_date: date,
    *,
    settings_obj: CurbApiSettings | None = None,
    timeout: int = 30,
) -> dict:
    ok, xml_text, err = _post_curb_soap(
        method_name="Get_Manual_Payments",
        soap_action=SOAP_ACTION_GET_MANUAL_PAYMENTS,
        start_date=start_date,
        end_date=end_date,
        settings_obj=settings_obj,
        timeout=timeout,
    )
    if not ok:
        return {"ok": False, "manual_payments": [], "error": err}
    parsed_ok, manual_payments, parse_err = parse_curb_manual_payments_xml(xml_text)
    return {"ok": parsed_ok, "manual_payments": manual_payments, "error": parse_err}


def sync_csuite_curb_payments(
    *,
    days: int = 14,
    start_date: date | None = None,
    end_date: date | None = None,
    settings_obj: CurbApiSettings | None = None,
    actor=None,
) -> dict:
    """
    Sync Curb Get_Payments & Get_Manual_Payments into CurbSettlementDay & CurbChargeback.
    Chunks requests into <= 30-day windows and deduplicates against XLSX-<date> placeholder rows.
    """
    cfg = settings_obj if settings_obj is not None else CurbApiSettings.get_solo()
    if not cfg.is_enabled or not cfg.is_configured:
        return {
            "skipped": True,
            "reason": "Curb API is disabled or not configured.",
            "settlements_synced": 0,
            "chargebacks_synced": 0,
            "errors": [],
        }

    final_end = end_date or eastern_today()
    final_start = start_date or (final_end - timedelta(days=max(1, int(days))))
    if final_start > final_end:
        final_start, final_end = final_end, final_start

    all_payments: list[dict] = []
    all_chargebacks: list[dict] = []
    errors: list[str] = []

    cursor = final_start
    while cursor <= final_end:
        chunk_end = min(final_end, cursor + timedelta(days=29))
        p_res = fetch_curb_payments(cursor, chunk_end, settings_obj=cfg)
        if p_res["ok"]:
            all_payments.extend(p_res["payments"])
        elif p_res["error"]:
            errors.append(f"Get_Payments ({cursor}..{chunk_end}): {p_res['error']}")

        m_res = fetch_curb_manual_payments(cursor, chunk_end, settings_obj=cfg)
        if m_res["ok"]:
            all_chargebacks.extend(m_res["manual_payments"])
        elif m_res["error"]:
            errors.append(f"Get_Manual_Payments ({cursor}..{chunk_end}): {m_res['error']}")

        cursor = chunk_end + timedelta(days=1)

    settlements_upserted = 0
    chargebacks_upserted = 0

    with transaction.atomic():
        for row in all_payments:
            rec_date = row["receipt_date"]
            pid = row["payment_id"]
            defaults = {
                "receipt_date": rec_date,
                "payment_timestamp": row["payment_timestamp"],
                "sub_total": row["sub_total"],
                "processing_fees": row["processing_fees"],
                "deductions": row["deductions"],
                "raw_api_deductions": row["raw_api_deductions"],
                "service_fee": row["service_fee"],
                "disbursement_fee": row["disbursement_fee"],
                "chargebacks": row["chargebacks"],
                "total": row["total"],
                "processing_rate": row["processing_rate"],
                "status": row["status"],
                "source": CurbSettlementDay.Source.CURB_API,
            }

            existing_by_pid = CurbSettlementDay.objects.filter(payment_id=pid).first()
            xlsx_placeholder_id = f"XLSX-{rec_date.isoformat()}"
            if existing_by_pid is not None:
                for k, v in defaults.items():
                    setattr(existing_by_pid, k, v)
                existing_by_pid.save()
                # Remove any stale workbook placeholder for the same date
                CurbSettlementDay.objects.filter(
                    payment_id=xlsx_placeholder_id
                ).exclude(pk=existing_by_pid.pk).delete()
            else:
                xlsx_row = CurbSettlementDay.objects.filter(
                    payment_id=xlsx_placeholder_id
                ).first()
                if xlsx_row is not None:
                    # Upgrade workbook row in-place to live Curb API record
                    xlsx_row.payment_id = pid
                    for k, v in defaults.items():
                        setattr(xlsx_row, k, v)
                    xlsx_row.save()
                else:
                    CurbSettlementDay.objects.create(payment_id=pid, **defaults)
            settlements_upserted += 1

        for cb in all_chargebacks:
            CurbChargeback.objects.update_or_create(
                manual_payment_id=cb["manual_payment_id"],
                defaults={
                    "category": cb["category"],
                    "status_name": cb["status_name"],
                    "chargeback_date": cb["chargeback_date"],
                    "original_trans_date": cb["original_trans_date"],
                    "amount": cb["amount"],
                    "medallion_no": cb["medallion_no"],
                    "driver_hack": cb["driver_hack"],
                    "trip_number": cb["trip_number"],
                    "case_number": cb["case_number"],
                    "note": cb["note"],
                },
            )
            chargebacks_upserted += 1

        AuditLog.objects.create(
            actor=actor,
            module="csuite",
            record_id="curb_payments_sync",
            action="CSUITE_CURB_PAYMENTS_SYNCED",
            diff_json={
                "start_date": final_start.isoformat(),
                "end_date": final_end.isoformat(),
                "settlements_synced": settlements_upserted,
                "chargebacks_synced": chargebacks_upserted,
                "error_count": len(errors),
            },
        )

    invalidate_csuite_cache()
    from apps.csuite.weekly_services import safe_lock_completed_csuite_weeks

    safe_lock_completed_csuite_weeks(actor=actor)

    return {
        "skipped": False,
        "start_date": final_start,
        "end_date": final_end,
        "settlements_synced": settlements_upserted,
        "chargebacks_synced": chargebacks_upserted,
        "errors": errors,
    }
