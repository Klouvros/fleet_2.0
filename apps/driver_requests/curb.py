"""Curb / Taxitronic SOAP client and response parser for Read_CabDrivers."""

import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import requests

from apps.driver_requests.models import CurbApiSettings

CURB_SOAP_NAMESPACE = "https://www.taxitronic.org/VTS_SERVICE/"
CURB_READ_CAB_DRIVERS_SOAP_ACTION = '"https://www.taxitronic.org/VTS_SERVICE/Read_CabDrivers"'
CURB_IGNORED_DRIVER_IDS = frozenset({"111333"})


def normalize_curb_hack(hack: str) -> str:
    """
    Normalize a hack license / Curb DRIVERID for matching.
    Strips whitespace; if leading numeric digits exist (e.g., '5920173 C' or '5131057 H'),
    returns those leading numeric digits ('5920173' / '5131057').
    """
    cleaned = (hack or "").strip()
    if not cleaned:
        return ""
    match = re.match(r"^(\d+)", cleaned)
    if match:
        return match.group(1)
    return cleaned.upper()


def parse_read_cab_drivers_result(raw_result: str) -> tuple[bool, set[str], str]:
    """
    Parse the <Read_CabDriversResult> payload returned by Taxitronic VTS_SERVICE.

    Observed payloads:
    - "DRIVERID=5318178" -> (True, {"5318178"}, "")
    - "DRIVERID=5431814,5760683" -> (True, {"5431814", "5760683"}, "")
    - "DRIVERID=489154,5532456,5557219" -> (True, {"489154", "5532456", "5557219"}, "")
    - "DRIVERID=" -> (True, set(), "")
    - "ERROR CAB NUMBER" or anything not starting with "DRIVERID=" -> (False, set(), error)
    """
    text = (raw_result or "").strip()
    if not text:
        return False, set(), "Empty Curb response"

    if not text.upper().startswith("DRIVERID="):
        return False, set(), text

    payload = text[len("DRIVERID=") :].strip()
    if not payload:
        return True, set(), ""

    drivers: set[str] = set()
    for token in payload.split(","):
        cleaned = normalize_curb_hack(token)
        if cleaned and cleaned not in CURB_IGNORED_DRIVER_IDS:
            drivers.add(cleaned)
    return True, drivers, ""


def _build_read_cab_drivers_envelope(
    *, user_id: str, password: str, merchant: str, cab: str
) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        f'<Read_CabDrivers xmlns="{CURB_SOAP_NAMESPACE}">'
        f"<UserId>{xml_escape(user_id)}</UserId>"
        f"<Password>{xml_escape(password)}</Password>"
        f"<Merchant>{xml_escape(merchant)}</Merchant>"
        f"<CAB>{xml_escape(cab)}</CAB>"
        "</Read_CabDrivers>"
        "</soap:Body>"
        "</soap:Envelope>"
    )


def _extract_read_cab_drivers_result(xml_text: str) -> tuple[bool, str, str]:
    """
    Parse SOAP XML response and extract text inside <Read_CabDriversResult>.
    Returns (found, raw_value, error_message).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return False, "", f"Invalid SOAP XML response: {exc}"

    ns = {"vts": CURB_SOAP_NAMESPACE}
    result_el = root.find(".//vts:Read_CabDriversResult", ns)
    if result_el is None:
        # Fallback: check local tag name in case namespace differs subtly in error responses
        for elem in root.iter():
            tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if tag == "Read_CabDriversResult":
                result_el = elem
                break

    if result_el is None:
        fault_el = root.find(".//faultstring")
        if fault_el is not None and (fault_el.text or "").strip():
            return False, "", f"SOAP Fault: {(fault_el.text or '').strip()}"
        return False, "", "Missing Read_CabDriversResult in Curb SOAP response"

    return True, (result_el.text or "").strip(), ""


def fetch_cab_drivers_from_curb(
    cab: str,
    settings_obj: CurbApiSettings | None = None,
    timeout: int = 15,
) -> dict:
    """
    Query Curb Taxitronic SOAP API Read_CabDrivers for a single medallion/cab number.
    Never logs or returns plaintext passwords.
    Returns {"ok": bool, "drivers": set[str], "raw": str, "error": str}.
    """
    cab_clean = (cab or "").strip().upper()
    if not cab_clean:
        return {"ok": False, "drivers": set(), "raw": "", "error": "Medallion / cab number is required."}

    config = settings_obj if settings_obj is not None else CurbApiSettings.get_solo()
    if not config.is_configured:
        return {
            "ok": False,
            "drivers": set(),
            "raw": "",
            "error": "Curb API credentials are not configured.",
        }

    try:
        password = config.get_password()
    except ValueError:
        return {
            "ok": False,
            "drivers": set(),
            "raw": "",
            "error": "Unable to decrypt stored Curb API password.",
        }

    envelope = _build_read_cab_drivers_envelope(
        user_id=config.user_id,
        password=password,
        merchant=config.merchant,
        cab=cab_clean,
    )
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": CURB_READ_CAB_DRIVERS_SOAP_ACTION,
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
            "drivers": set(),
            "raw": "",
            "error": f"Curb API request timed out after {timeout}s.",
        }
    except requests.RequestException as exc:
        return {
            "ok": False,
            "drivers": set(),
            "raw": "",
            "error": f"Curb API network error: {exc.__class__.__name__}",
        }

    if response.status_code != 200:
        return {
            "ok": False,
            "drivers": set(),
            "raw": "",
            "error": f"Curb API returned HTTP {response.status_code}.",
        }

    found, raw_val, xml_err = _extract_read_cab_drivers_result(response.text or "")
    if not found:
        return {"ok": False, "drivers": set(), "raw": "", "error": xml_err}

    ok, drivers, parse_err = parse_read_cab_drivers_result(raw_val)
    return {
        "ok": ok,
        "drivers": drivers,
        "raw": raw_val,
        "error": parse_err,
    }
