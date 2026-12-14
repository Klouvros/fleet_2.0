"""Curb / Taxitronic SOAP client & XML parser for GET_TRIPS_LOG11 (per-medallion trip counts)."""

import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape as xml_escape

import requests

from apps.driver_requests.curb import (
    CURB_IGNORED_DRIVER_IDS,
    CURB_SOAP_NAMESPACE,
    normalize_curb_hack,
)
from apps.driver_requests.models import CurbApiSettings

CURB_GET_TRIPS_LOG11_SOAP_ACTION = '"https://www.taxitronic.org/VTS_SERVICE/GET_TRIPS_LOG11"'
BISECT_ROW_THRESHOLD = 4900
MAX_BISECT_DEPTH = 6


def _build_get_trips_log11_envelope(
    *,
    user_id: str,
    password: str,
    merchant: str,
    cab_number: str,
    driver_id: str,
    date_from: str,
    date_to: str,
    recon_stat: str = "-1",
) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        f'<GET_TRIPS_LOG11 xmlns="{CURB_SOAP_NAMESPACE}">'
        f"<UserId>{xml_escape(user_id)}</UserId>"
        f"<Password>{xml_escape(password)}</Password>"
        f"<Merchant>{xml_escape(merchant)}</Merchant>"
        f"<CABNUMBER>{xml_escape(cab_number)}</CABNUMBER>"
        f"<DRIVERID>{xml_escape(driver_id)}</DRIVERID>"
        f"<DATE_FROM>{xml_escape(date_from)}</DATE_FROM>"
        f"<DATE_TO>{xml_escape(date_to)}</DATE_TO>"
        f"<RECON_STAT>{xml_escape(recon_stat)}</RECON_STAT>"
        "</GET_TRIPS_LOG11>"
        "</soap:Body>"
        "</soap:Envelope>"
    )


def _extract_trips_log11_result(xml_text: str) -> tuple[bool, str, str]:
    """Extract the <GET_TRIPS_LOG11Result> payload (or inner XML) from a SOAP response."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return False, "", f"Invalid SOAP XML response: {exc}"

    ns = {"vts": CURB_SOAP_NAMESPACE}
    result_el = root.find(".//vts:GET_TRIPS_LOG11Result", ns)
    if result_el is None:
        for elem in root.iter():
            tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if tag == "GET_TRIPS_LOG11Result":
                result_el = elem
                break

    if result_el is None:
        fault_el = root.find(".//faultstring")
        if fault_el is not None and (fault_el.text or "").strip():
            return False, "", f"SOAP Fault: {(fault_el.text or '').strip()}"
        # Support raw <TRIPS> XML passed directly in unit tests
        root_tag = root.tag.split("}")[-1] if "}" in root.tag else root.tag
        if root_tag.upper() == "TRIPS":
            return True, xml_text.strip(), ""
        return False, "", "Missing GET_TRIPS_LOG11Result in Curb SOAP response"

    # If the server embedded child XML nodes directly rather than escaped text
    if len(list(result_el)) > 0:
        inner_parts = [ET.tostring(child, encoding="unicode") for child in result_el]
        return True, "".join(inner_parts).strip(), ""

    return True, (result_el.text or "").strip(), ""


def _parse_trip_start_date(raw: str) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in (
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Fallback: take first whitespace token as MM/DD/YYYY
    date_part = text.split()[0]
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def _has_positive_imptax(raw_val: str) -> bool:
    """Return True strictly when IMPTAX is a valid number > 0 (TLC Improvement Surcharge)."""
    cleaned = (raw_val or "").strip()
    if not cleaned:
        return False
    try:
        return Decimal(cleaned) > Decimal("0")
    except (InvalidOperation, ValueError):
        return False


def parse_trips_log11_xml(raw_payload: str) -> tuple[bool, list[dict], str]:
    """
    Parse Taxitronic <TRIPS><RECORD .../></TRIPS> XML payload.
    Returns (ok, records, error_message) where each record has id, cabnumber, driver, start_date, trip_date.
    """
    text = (raw_payload or "").strip()
    if not text:
        return True, [], ""

    if not text.startswith("<"):
        if text.upper().startswith("NO DATA") or text.upper().startswith("NO TRIPS"):
            return True, [], ""
        return False, [], text[:200]

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        return False, [], f"Invalid TRIPS XML payload: {exc}"

    root_tag = (root.tag.split("}")[-1] if "}" in root.tag else root.tag).upper()
    if root_tag == "ERROR":
        return False, [], (root.text or "Curb trips error").strip()[:200]

    records: list[dict] = []
    for elem in root.iter():
        tag = (elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag).upper()
        if tag != "RECORD":
            continue
        attrs = {k.upper(): (v or "").strip() for k, v in elem.attrib.items()}
        trip_id = attrs.get("ID") or ""
        cab = attrs.get("CABNUMBER") or ""
        driver = attrs.get("DRIVER") or attrs.get("DRIVERID") or ""
        start_raw = attrs.get("START_DATE") or ""
        imptax_raw = attrs.get("IMPTAX") or ""
        trip_date = _parse_trip_start_date(start_raw)
        records.append(
            {
                "id": trip_id,
                "cabnumber": cab.upper(),
                "driver": driver,
                "start_date": start_raw,
                "imptax": imptax_raw,
                "trip_date": trip_date,
            }
        )

    return True, records, ""


def fetch_cab_trips_range(
    medallion_no: str,
    date_from: date,
    date_to_exclusive: date,
    settings_obj: CurbApiSettings | None = None,
    timeout: int = 45,
    _depth: int = 0,
) -> dict:
    """
    Query Curb Taxitronic GET_TRIPS_LOG11 for a single medallion across [date_from, date_to_exclusive).
    - Auto-bisects when >= 4,900 records are returned (preventing silent 5,000-row truncation).
    - Filters out CURB_IGNORED_DRIVER_IDS ('111333').
    - Deduplicates by trip ID and aggregates daily trip counts strictly within [date_from, date_to_exclusive).
    Returns {"ok": bool, "daily_counts": dict[date, int], "trip_ids": dict[str, date], "error": str}.
    """
    cab_clean = (medallion_no or "").strip().upper()
    if not cab_clean:
        return {"ok": False, "daily_counts": {}, "trip_ids": {}, "error": "Medallion number is required."}
    if date_to_exclusive <= date_from:
        return {"ok": True, "daily_counts": {}, "trip_ids": {}, "error": ""}

    config = settings_obj if settings_obj is not None else CurbApiSettings.get_solo()
    if not config.is_configured:
        return {
            "ok": False,
            "daily_counts": {},
            "trip_ids": {},
            "error": "Curb API credentials are not configured.",
        }

    try:
        password = config.get_password()
    except ValueError:
        return {
            "ok": False,
            "daily_counts": {},
            "trip_ids": {},
            "error": "Unable to decrypt stored Curb API password.",
        }

    envelope = _build_get_trips_log11_envelope(
        user_id=config.user_id,
        password=password,
        merchant=config.merchant,
        cab_number=cab_clean,
        driver_id="",
        date_from=date_from.strftime("%m/%d/%Y"),
        date_to=date_to_exclusive.strftime("%m/%d/%Y"),
        recon_stat="-1",
    )
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": CURB_GET_TRIPS_LOG11_SOAP_ACTION,
    }

    try:
        response = requests.post(
            config.endpoint_url,
            data=envelope.encode("utf-8"),
            headers=headers,
            timeout=timeout,
        )
    except requests.Timeout:
        return {
            "ok": False,
            "daily_counts": {},
            "trip_ids": {},
            "error": f"Curb GET_TRIPS_LOG11 timed out after {timeout}s.",
        }
    except requests.RequestException as exc:
        return {
            "ok": False,
            "daily_counts": {},
            "trip_ids": {},
            "error": f"Curb GET_TRIPS_LOG11 network error: {exc.__class__.__name__}",
        }

    if response.status_code != 200:
        return {
            "ok": False,
            "daily_counts": {},
            "trip_ids": {},
            "error": f"Curb GET_TRIPS_LOG11 returned HTTP {response.status_code}.",
        }

    found, raw_val, extract_err = _extract_trips_log11_result(response.text or "")
    if not found:
        return {"ok": False, "daily_counts": {}, "trip_ids": {}, "error": extract_err}

    ok, records, parse_err = parse_trips_log11_xml(raw_val)
    if not ok:
        return {"ok": False, "daily_counts": {}, "trip_ids": {}, "error": parse_err}

    # 5,000-row auto-bisect safety guard
    span_days = (date_to_exclusive - date_from).days
    if len(records) >= BISECT_ROW_THRESHOLD and span_days > 1 and _depth < MAX_BISECT_DEPTH:
        mid = date_from + timedelta(days=span_days // 2)
        left = fetch_cab_trips_range(
            cab_clean,
            date_from,
            mid,
            settings_obj=config,
            timeout=timeout,
            _depth=_depth + 1,
        )
        if not left["ok"]:
            return left
        right = fetch_cab_trips_range(
            cab_clean,
            mid,
            date_to_exclusive,
            settings_obj=config,
            timeout=timeout,
            _depth=_depth + 1,
        )
        if not right["ok"]:
            return right

        merged_ids: dict[str, date] = {}
        merged_ids.update(left["trip_ids"])
        merged_ids.update(right["trip_ids"])
        daily_counts: dict[date, int] = {}
        for trip_day in merged_ids.values():
            if date_from <= trip_day < date_to_exclusive:
                daily_counts[trip_day] = daily_counts.get(trip_day, 0) + 1
        return {
            "ok": True,
            "daily_counts": daily_counts,
            "trip_ids": merged_ids,
            "error": "",
        }

    trip_ids: dict[str, date] = {}
    for idx, rec in enumerate(records):
        if not _has_positive_imptax(rec.get("imptax", "")):
            continue
        driver_norm = normalize_curb_hack(rec["driver"])
        if driver_norm and driver_norm in CURB_IGNORED_DRIVER_IDS:
            continue
        trip_day = rec["trip_date"]
        if trip_day is None or not (date_from <= trip_day < date_to_exclusive):
            continue
        unique_key = rec["id"] or f"__anon_{cab_clean}_{driver_norm}_{rec['start_date']}_{idx}"
        if unique_key not in trip_ids:
            trip_ids[unique_key] = trip_day

    daily_counts = {}
    for trip_day in trip_ids.values():
        daily_counts[trip_day] = daily_counts.get(trip_day, 0) + 1

    return {
        "ok": True,
        "daily_counts": daily_counts,
        "trip_ids": trip_ids,
        "error": "",
    }
