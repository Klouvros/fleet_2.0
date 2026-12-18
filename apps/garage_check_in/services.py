from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import re

from django.db import DatabaseError
from django.utils import timezone

from apps.core.models import DashboardSettings
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern
from apps.garage_check_in.models import GarageCheckInRecord, GarageCheckInSettings
from apps.inspections.services import (
    _classify_date,
    _format_eastern_time,
    _safe_valid_date,
)
from apps.insurance.services import get_not_approved_driver_alert
from apps.pos_mirror.models import (
    PosDriver,
    PosDriverBalance,
    PosDriverLeaseCard,
    PosDriverLiveMetric,
    PosMedallion,
)

ZERO = Decimal("0.00")


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection on CSV exports."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def normalize_medallion_input(raw: str | None) -> str:
    return re.sub(r"\s+", "", (raw or "")).upper()


def format_currency(amount: Decimal | None) -> str:
    val = Decimal(amount or 0).quantize(ZERO)
    if val < ZERO:
        return f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


def format_duration_minutes(minutes: int) -> str:
    mins = max(0, int(minutes))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h {rem}m"


def _resolve_medallion_and_driver(med_key: str) -> tuple[PosMedallion | None, dict]:
    """Fetch medallion and best-matching primary driver info from pos_mirror."""
    med = (
        PosMedallion.objects.active()
        .filter(medallion_no__iexact=med_key)
        .order_by("-taxi_id")
        .first()
    )
    if med is None:
        med = (
            PosMedallion.objects.filter(medallion_no__iexact=med_key)
            .order_by("-taxi_id")
            .first()
        )

    driver = (
        PosDriver.objects.filter(status_id=0, medallion_no__iexact=med_key)
        .order_by("-driver_id")
        .first()
    )
    if driver is None:
        driver = (
            PosDriver.objects.filter(status_id=1, medallion_no__iexact=med_key)
            .order_by("-driver_id")
            .first()
        )

    lease_card = None
    if driver is None:
        lease_card = (
            PosDriverLeaseCard.objects.filter(medallion_no__iexact=med_key)
            .order_by("status_id", "-card_dated", "-id")
            .first()
        )
        if lease_card and (lease_card.hack_license or "").strip():
            driver = (
                PosDriver.objects.filter(
                    hack_license__iexact=lease_card.hack_license.strip()
                )
                .order_by("status_id", "-driver_id")
                .first()
            )

    hack_license = ""
    driver_name = ""
    cell_phone = ""
    lease_type = ""
    driver_balance_raw: Decimal | None = None

    if driver is not None:
        hack_license = (driver.hack_license or "").strip().upper()
        driver_name = (driver.full_name or driver.nickname or "").strip()
        cell_phone = (driver.cell_phone or driver.home_phone or "").strip()
        lease_type = (driver.lease_type_txt or "").strip().upper()
        if driver.balance is not None:
            driver_balance_raw = Decimal(driver.balance).quantize(ZERO)
    elif lease_card is not None:
        hack_license = (lease_card.hack_license or "").strip().upper()
        driver_name = (lease_card.driver_name or "").strip()

    if not driver_name and med is not None:
        driver_name = (med.man_driver or "").strip()

    return med, {
        "driver": driver,
        "hack_license": hack_license,
        "driver_name": driver_name,
        "cell_phone": cell_phone,
        "lease_type": lease_type,
        "driver_balance_raw": driver_balance_raw,
    }


def lookup_medallion_for_garage(medallion_no: str) -> dict:
    """
    Live read-only medallion lookup against pos_mirror for Garage Check-In.
    Flags:
      - Expired TLC Inspection (tlc_date < eastern_today)
      - Expired Mile Run (mile_run_date < eastern_today)
      - Expired State Inspection (state_date < eastern_today when enabled)
      - High Installments (installments_remaining >= settings.high_installments_threshold > 0)
      - High Driver Balance owed (balance_owed >= settings.high_balance_threshold > 0)
      - Insurance: Not Approved driver alert
      - Soft notices for Due Soon inspections, already in garage, or unmatched medallion
    """
    med_key = normalize_medallion_input(medallion_no)
    cfg = GarageCheckInSettings.get_solo()
    dash_cfg = DashboardSettings.get_cached_values()
    today_ny = eastern_today()

    inst_threshold = Decimal(cfg.high_installments_threshold or ZERO).quantize(ZERO)
    bal_threshold = Decimal(cfg.high_balance_threshold or ZERO).quantize(ZERO)

    if not med_key:
        return {
            "query": "",
            "found": False,
            "is_active_medallion": False,
            "medallion_no": "",
            "high_installments_threshold": inst_threshold,
            "high_balance_threshold": bal_threshold,
            "flag_expired_state_inspection": bool(cfg.flag_expired_state_inspection),
            "alerts": [],
        }

    med = None
    driver_info = {
        "driver": None,
        "hack_license": "",
        "driver_name": "",
        "cell_phone": "",
        "lease_type": "",
        "driver_balance_raw": None,
    }
    installments_remaining = ZERO
    open_cc = ZERO
    bal_row = None
    mirror_error = ""

    try:
        med, driver_info = _resolve_medallion_and_driver(med_key)
        hack_license = driver_info["hack_license"]

        live_metric = None
        if hack_license:
            live_metric = PosDriverLiveMetric.objects.filter(
                hack_license__iexact=hack_license
            ).first()
        if live_metric is None:
            live_metric = (
                PosDriverLiveMetric.objects.filter(medallion_no__iexact=med_key)
                .order_by("-installments_remaining")
                .first()
            )
        if live_metric is not None:
            installments_remaining = Decimal(
                live_metric.installments_remaining or ZERO
            ).quantize(ZERO)
            open_cc = Decimal(live_metric.open_cc or ZERO).quantize(ZERO)

        if hack_license:
            bal_row = (
                PosDriverBalance.objects.filter(hack_license__iexact=hack_license)
                .order_by("balance")
                .first()
            )
        if bal_row is None:
            bal_row = (
                PosDriverBalance.objects.filter(medallion_no__iexact=med_key)
                .order_by("balance")
                .first()
            )
    except DatabaseError as exc:
        mirror_error = str(exc)

    raw_balance: Decimal | None = None
    if bal_row is not None and bal_row.balance is not None:
        raw_balance = Decimal(bal_row.balance).quantize(ZERO)
        if not driver_info["lease_type"] and bal_row.lease_type:
            driver_info["lease_type"] = bal_row.lease_type.strip().upper()
        if not driver_info["driver_name"] and bal_row.driver_name:
            driver_info["driver_name"] = bal_row.driver_name.strip()
    elif driver_info["driver_balance_raw"] is not None:
        raw_balance = driver_info["driver_balance_raw"]

    balance_owed = (
        abs(raw_balance).quantize(ZERO)
        if (raw_balance is not None and raw_balance < ZERO)
        else ZERO
    )

    not_approved_alert = (
        get_not_approved_driver_alert(driver_info["hack_license"])
        if driver_info["hack_license"]
        else None
    )

    open_records = list(
        GarageCheckInRecord.objects.filter(
            checked_out=False,
            medallion_no=med_key,
        )
        .select_related("mechanic")
        .order_by("checked_in_at", "id")
    )

    warn_days = {
        "tlc": int(dash_cfg.get("tlc_inspection_warn_days") or 14),
        "mile_run": int(dash_cfg.get("mile_run_warn_days") or 14),
        "state": int(dash_cfg.get("state_inspection_warn_days") or 30),
    }

    tlc_dt = (med.tlc_inspection_date or _safe_valid_date(med.tlc_inspection)) if med else None
    mile_dt = (med.mile_run_date or _safe_valid_date(med.mile_run)) if med else None
    state_dt = (med.state_inspection_date or _safe_valid_date(med.state_inspection)) if med else None
    tlc_time_display = _format_eastern_time(med.tlc_inspection) if med else ""

    tlc_info = _classify_date(tlc_dt, today_ny, warn_days["tlc"])
    tlc_info["time_display"] = tlc_time_display
    mile_info = _classify_date(mile_dt, today_ny, warn_days["mile_run"])
    state_info = _classify_date(state_dt, today_ny, warn_days["state"])

    flag_expired_tlc = bool(med and tlc_info["status"] == "OVERDUE")
    flag_expired_mile_run = bool(med and mile_info["status"] == "OVERDUE")
    flag_expired_state = bool(
        med and cfg.flag_expired_state_inspection and state_info["status"] == "OVERDUE"
    )
    flag_high_installments = bool(
        inst_threshold > ZERO and installments_remaining >= inst_threshold
    )
    flag_high_balance = bool(bal_threshold > ZERO and balance_owed >= bal_threshold)

    alerts: list[dict] = []
    if mirror_error:
        alerts.append(
            {
                "code": "MIRROR_ERROR",
                "severity": "amber",
                "title": "Bekman's Mirror Unavailable",
                "detail": "Live fleet lookup encountered a database error; check-in can still be saved manually.",
            }
        )
    elif med is None:
        alerts.append(
            {
                "code": "UNMATCHED_MEDALLION",
                "severity": "amber",
                "title": "Not Found in Bekman's",
                "detail": f"Medallion {med_key} was not matched in Bekman's (e.g. new/rehack vehicle). You may still check it in.",
            }
        )
    elif not med.is_active:
        alerts.append(
            {
                "code": "INACTIVE_MEDALLION",
                "severity": "amber",
                "title": f"Medallion Status: {med.status}",
                "detail": f"Medallion {med_key} is marked {med.status} in Bekman's.",
            }
        )

    if flag_expired_tlc:
        alerts.append(
            {
                "code": "EXPIRED_TLC",
                "severity": "red",
                "title": "EXPIRED TLC INSPECTION",
                "detail": f"TLC inspection expired on {tlc_dt.strftime('%m/%d/%Y')} ({tlc_info['days_overdue']}d overdue).",
            }
        )
    elif med and tlc_info["status"] == "DUE_SOON":
        alerts.append(
            {
                "code": "DUE_SOON_TLC",
                "severity": "amber",
                "title": f"TLC Inspection {tlc_info['status_label']}",
                "detail": f"Scheduled {tlc_dt.strftime('%m/%d/%Y')}{' ' + tlc_time_display if tlc_time_display else ''}.",
            }
        )

    if flag_expired_mile_run:
        alerts.append(
            {
                "code": "EXPIRED_MILE_RUN",
                "severity": "red",
                "title": "EXPIRED MILE RUN",
                "detail": f"Mile run expired on {mile_dt.strftime('%m/%d/%Y')} ({mile_info['days_overdue']}d overdue).",
            }
        )
    elif med and mile_info["status"] == "DUE_SOON":
        alerts.append(
            {
                "code": "DUE_SOON_MILE_RUN",
                "severity": "amber",
                "title": f"Mile Run {mile_info['status_label']}",
                "detail": f"Due {mile_dt.strftime('%m/%d/%Y')}.",
            }
        )

    if flag_expired_state:
        alerts.append(
            {
                "code": "EXPIRED_STATE",
                "severity": "red",
                "title": "EXPIRED NY STATE INSPECTION",
                "detail": f"NY State inspection expired on {state_dt.strftime('%m/%d/%Y')} ({state_info['days_overdue']}d overdue).",
            }
        )
    elif med and cfg.flag_expired_state_inspection and state_info["status"] == "DUE_SOON":
        alerts.append(
            {
                "code": "DUE_SOON_STATE",
                "severity": "amber",
                "title": f"State Inspection {state_info['status_label']}",
                "detail": f"Due {state_dt.strftime('%m/%d/%Y')}.",
            }
        )

    if flag_high_installments:
        alerts.append(
            {
                "code": "HIGH_INSTALLMENTS",
                "severity": "red",
                "title": f"HIGH INSTALLMENTS ({format_currency(installments_remaining)})",
                "detail": f"Installments remaining {format_currency(installments_remaining)} meets/exceeds {format_currency(inst_threshold)} limit.",
            }
        )

    if flag_high_balance:
        alerts.append(
            {
                "code": "HIGH_BALANCE",
                "severity": "red",
                "title": f"HIGH DRIVER BALANCE ({format_currency(balance_owed)})",
                "detail": f"Driver balance owed {format_currency(balance_owed)} meets/exceeds {format_currency(bal_threshold)} limit.",
            }
        )

    if not_approved_alert:
        alerts.append(
            {
                "code": "INSURANCE_NOT_APPROVED",
                "severity": "red",
                "title": "INSURANCE: NOT APPROVED DRIVER",
                "detail": not_approved_alert.get("reason") or "Driver is flagged Not Approved by Insurance.",
            }
        )

    if open_records:
        open_reasons = ", ".join(r.get_reason_display() for r in open_records)
        alerts.append(
            {
                "code": "ALREADY_IN_GARAGE",
                "severity": "amber",
                "title": f"Already in Garage ({len(open_records)} open)",
                "detail": f"Open ticket(s) for {med_key}: {open_reasons}. Concurrent tickets are allowed.",
            }
        )

    red_alerts = [a for a in alerts if a["severity"] == "red"]
    amber_alerts = [a for a in alerts if a["severity"] == "amber"]

    tlc_snapshot_dt: datetime | None = None
    if med and med.tlc_inspection is not None:
        tlc_snapshot_dt = (
            med.tlc_inspection
            if med.tlc_inspection.tzinfo
            else med.tlc_inspection.replace(tzinfo=EASTERN_TZ)
        )
    elif tlc_dt is not None:
        tlc_snapshot_dt = datetime(tlc_dt.year, tlc_dt.month, tlc_dt.day, tzinfo=EASTERN_TZ)

    return {
        "query": med_key,
        "found": med is not None,
        "is_active_medallion": bool(med and med.is_active),
        "medallion_no": (med.medallion_no if med else med_key).strip().upper(),
        "plate": (med.plate or "").strip() if med else "",
        "vin": (med.vin or "").strip() if med else "",
        "make_year": (med.make_year or "").strip() if med else "",
        "model": (med.model or "").strip() if med else "",
        "owner_name": (med.owner_name or "").strip() if med else "",
        "agent": (med.company_name or "").strip() if med else "",
        "ins_policy": (med.ins_policy or "").strip() if med else "",
        "wcomp_policy": (med.wcomp_policy or "").strip() if med else "",
        "status": (med.status or "").strip() if med else "",
        "lease_type": driver_info["lease_type"],
        "is_wkly": driver_info["lease_type"] == "WKLY",
        "driver_name": driver_info["driver_name"],
        "hack_license": driver_info["hack_license"],
        "cell_phone": driver_info["cell_phone"],
        "installments_remaining": installments_remaining,
        "installments_formatted": format_currency(installments_remaining),
        "open_cc": open_cc,
        "open_cc_formatted": format_currency(open_cc),
        "raw_balance": raw_balance,
        "balance_owed": balance_owed,
        "balance_owed_formatted": format_currency(balance_owed),
        "tlc_info": tlc_info,
        "mile_info": mile_info,
        "state_info": state_info,
        "tlc_inspection_snapshot": tlc_snapshot_dt,
        "mile_run_snapshot": mile_dt,
        "state_inspection_snapshot": state_dt,
        "flag_expired_tlc": flag_expired_tlc,
        "flag_expired_mile_run": flag_expired_mile_run,
        "flag_expired_state": flag_expired_state,
        "flag_high_installments": flag_high_installments,
        "flag_high_balance": flag_high_balance,
        "has_red_alerts": bool(red_alerts),
        "red_alerts": red_alerts,
        "amber_alerts": amber_alerts,
        "alerts": alerts,
        "not_approved_alert": not_approved_alert,
        "open_records": open_records,
        "high_installments_threshold": inst_threshold,
        "high_balance_threshold": bal_threshold,
        "high_installments_threshold_formatted": format_currency(inst_threshold),
        "high_balance_threshold_formatted": format_currency(bal_threshold),
        "flag_expired_state_inspection": bool(cfg.flag_expired_state_inspection),
    }


def apply_lookup_snapshots_to_record(record: GarageCheckInRecord, lookup: dict) -> None:
    """Populate authoritative Bekman's snapshots and flag booleans onto a GarageCheckInRecord."""
    record.medallion_no = lookup.get("medallion_no") or record.medallion_no
    record.lease_type_snapshot = lookup.get("lease_type") or ""
    record.installments_snapshot = (
        lookup["installments_remaining"] if lookup.get("found") or lookup.get("installments_remaining") else None
    )
    record.driver_balance_snapshot = lookup.get("raw_balance")
    record.driver_name_snapshot = lookup.get("driver_name") or ""
    record.hack_license_snapshot = lookup.get("hack_license") or ""
    record.cell_phone_snapshot = lookup.get("cell_phone") or ""
    record.tlc_inspection_snapshot = lookup.get("tlc_inspection_snapshot")
    record.mile_run_snapshot = lookup.get("mile_run_snapshot")
    record.state_inspection_snapshot = lookup.get("state_inspection_snapshot")
    record.vehicle_year_snapshot = lookup.get("make_year") or ""
    record.vehicle_model_snapshot = lookup.get("model") or ""
    record.agent_snapshot = lookup.get("agent") or ("QML" if lookup.get("found") else "")

    record.flag_expired_tlc = bool(lookup.get("flag_expired_tlc"))
    record.flag_expired_mile_run = bool(lookup.get("flag_expired_mile_run"))
    record.flag_expired_state = bool(lookup.get("flag_expired_state"))
    record.flag_high_installments = bool(lookup.get("flag_high_installments"))
    record.flag_high_balance = bool(lookup.get("flag_high_balance"))
    record.installments_threshold_snapshot = lookup.get(
        "high_installments_threshold", Decimal("1200.00")
    )
    record.balance_threshold_snapshot = lookup.get(
        "high_balance_threshold", Decimal("1200.00")
    )


def get_garage_live_kpis(include_checked_out_today: bool = True) -> dict:
    """Compute live garage queue KPIs for /ops/garage-check-in/ and /ops/ scorecard."""
    now = timezone.now()
    open_records = list(
        GarageCheckInRecord.objects.filter(checked_out=False).only(
            "id",
            "checked_in_at",
            "mechanic_id",
            "lease_type_snapshot",
            "flag_expired_tlc",
            "flag_expired_mile_run",
            "flag_expired_state",
            "flag_high_installments",
            "flag_high_balance",
        )
    )
    in_garage_count = len(open_records)
    unassigned_count = sum(1 for r in open_records if r.mechanic_id is None)
    flagged_count = sum(1 for r in open_records if r.has_any_flag)
    wkly_count = sum(1 for r in open_records if r.is_wkly)

    max_duration_minutes = 0
    for rec in open_records:
        if rec.checked_in_at:
            mins = max(0, int((now - rec.checked_in_at).total_seconds()) // 60)
            if mins > max_duration_minutes:
                max_duration_minutes = mins

    checked_out_today_count = 0
    if include_checked_out_today:
        ny_now = to_eastern(now)
        start_of_today = ny_now.replace(hour=0, minute=0, second=0, microsecond=0)
        checked_out_today_count = GarageCheckInRecord.objects.filter(
            checked_out=True,
            checked_out_at__gte=start_of_today,
        ).count()

    return {
        "in_garage_count": in_garage_count,
        "unassigned_count": unassigned_count,
        "flagged_count": flagged_count,
        "wkly_count": wkly_count,
        "max_duration_minutes": max_duration_minutes,
        "max_duration_display": (
            format_duration_minutes(max_duration_minutes) if in_garage_count else "0m"
        ),
        "checked_out_today_count": checked_out_today_count,
    }
