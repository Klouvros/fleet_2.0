"""RBAC-modular bulk-fetch services for Unified 360° Medallion & Driver Slide-Over Drawers.

Design invariants:
- Strictly skips SQL queries for any module the requesting user lacks permission to view.
- Finance Gate (`user_has_finance_access(user)` AND module permission) enforced before
  ever projecting `annual_premium`, `regular_rate_override`, WC premiums, or `tolls` rows.
- Medallion 360° <= 5 SQL queries (even for Superusers); Driver 360° <= 4 SQL queries.
- All dates/timestamps formatted in America/New_York via `apps/core/time_utils.py`.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.db import DatabaseError, connection
from django.urls import reverse

from apps.after_hours.models import CATEGORY_LABELS
from apps.core.modules import (
    get_allowed_modules,
    get_editable_modules,
    user_can_use_global_search,
    user_has_finance_access,
)
from apps.core.time_utils import EASTERN_TZ, eastern_today, format_est_datetime, to_eastern
from apps.insurance.models import normalize_derived_policy, normalize_lease_type

ZERO = Decimal("0.00")


def _parse_json_val(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _parse_dt(val) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return to_eastern(val)
    text = str(val).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return to_eastern(dt)
    except ValueError:
        return None


def _parse_valid_date(val) -> date | None:
    if not val:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        d = val
    elif isinstance(val, datetime):
        dt_ny = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = dt_ny.date() if dt_ny else val.date()
    else:
        text = str(val).strip()
        if not text:
            return None
        try:
            if len(text) == 10:
                d = date.fromisoformat(text)
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                dt_ny = to_eastern(dt) if dt.tzinfo else dt.replace(tzinfo=EASTERN_TZ)
                d = dt_ny.date() if dt_ny else dt.date()
        except ValueError:
            return None
    if d.year < 2000 or d.year > 2099:
        return None
    return d


def _format_eastern_time_only(val) -> str:
    if not val:
        return ""
    if isinstance(val, datetime):
        dt_ny = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
    else:
        text = str(val).strip()
        if len(text) <= 10:
            return ""
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            dt_ny = to_eastern(dt) if dt.tzinfo else dt.replace(tzinfo=EASTERN_TZ)
        except ValueError:
            return ""
    if dt_ny is None or dt_ny.year < 2000 or dt_ny.year > 2099:
        return ""
    if dt_ny.hour == 0 and dt_ny.minute == 0:
        return ""
    hour_12 = dt_ny.hour % 12 or 12
    return f"{hour_12}:{dt_ny.strftime('%M %p')} ET"


def _format_date_short(d: date | None) -> str:
    if d is None:
        return "—"
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _format_phone(raw: str | None) -> tuple[str, str, str]:
    """Return `(display, tel_href, last10_digits)`."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        d10 = digits[-10:]
        return f"{d10[:3]}-{d10[3:6]}-{d10[6:]}", f"tel:+1{d10}", d10
    cleaned = (raw or "").strip()
    return cleaned, (f"tel:{cleaned}" if cleaned else ""), ""


def _fmt_money(val) -> str:
    if val is None or val == "":
        return "—"
    dec = Decimal(str(val)).quantize(Decimal("0.01"))
    if dec < ZERO:
        return f"-${abs(dec):,.2f}"
    return f"${dec:,.2f}"


def _fmt_currency_abs(val) -> str:
    dec = abs(Decimal(str(val or ZERO)).quantize(Decimal("0.01")))
    return f"${dec:,.2f}"


def _classify_inspection_date(target: date | None, today_ny: date, warn_days: int) -> dict:
    if target is None:
        return {
            "date": None,
            "date_display": "Missing",
            "status": "MISSING",
            "pill_label": "Missing",
            "pill_tone": "slate",
        }
    delta = (target - today_ny).days
    if delta < 0:
        return {
            "date": target,
            "date_display": _format_date_short(target),
            "status": "OVERDUE",
            "pill_label": f"Overdue ({abs(delta)}d)",
            "pill_tone": "red",
        }
    if delta <= warn_days:
        return {
            "date": target,
            "date_display": _format_date_short(target),
            "status": "DUE_SOON",
            "pill_label": "Due Today" if delta == 0 else f"Due in {delta}d",
            "pill_tone": "amber",
        }
    return {
        "date": target,
        "date_display": _format_date_short(target),
        "status": "OK",
        "pill_label": f"OK ({delta}d)",
        "pill_tone": "emerald",
    }


def _evaluate_mod_wc_compliance(
    *,
    has_wc_policy: bool,
    wc_exempt_approved: bool,
    lease_type: str,
    active_driver_count: int,
) -> dict:
    """Mirror apps/insurance/services.py MOD 1-driver exemption rules without heavy imports."""
    lt = normalize_lease_type(lease_type)
    if has_wc_policy:
        return {
            "status": "COVERED",
            "label": "WC Covered",
            "is_violation": False,
            "tone": "emerald",
            "reason": "",
        }
    if wc_exempt_approved:
        if lt == "MOD" and active_driver_count <= 1:
            return {
                "status": "EXEMPT_APPROVED",
                "label": "MOD 1-Driver Exempt",
                "is_violation": False,
                "tone": "emerald",
                "reason": "",
            }
        reason = (
            f"Lease type changed from MOD ({lt or 'Unknown'})"
            if lt != "MOD"
            else f"MOD WC Exemption Violated: {active_driver_count} active drivers (max 1)"
        )
        return {
            "status": "EXEMPTION_VIOLATION",
            "label": "EXEMPTION VIOLATION",
            "is_violation": True,
            "tone": "red",
            "reason": reason,
        }
    if lt == "MOD" and active_driver_count == 1:
        return {
            "status": "EXEMPT_ELIGIBLE",
            "label": "MOD Exempt Eligible",
            "is_violation": False,
            "tone": "amber",
            "reason": "1 active driver on MOD lease — awaiting Admin approval",
        }
    return {
        "status": "MISSING_WC",
        "label": "Missing WC Policy",
        "is_violation": False,
        "tone": "amber",
        "reason": "No active Workers' Comp policy on file",
    }


def _normalize_ezpass_variants(raw_tag: str | None) -> list[str]:
    cleaned = (raw_tag or "").strip().upper()
    if not cleaned:
        return []
    stripped = cleaned.lstrip("0")
    if stripped and stripped != cleaned:
        return [cleaned, stripped]
    return [cleaned]


def _format_comms_rows(raw_comms: list[dict]) -> list[dict]:
    items: list[dict] = []
    for row in raw_comms or []:
        dt = _parse_dt(row.get("created_at"))
        items.append(
            {
                "channel": (row.get("channel") or "SMS").upper(),
                "status": (row.get("status") or "").strip(),
                "label": (row.get("label") or "").strip(),
                "preview": (row.get("preview") or "").strip()[:140],
                "target": (row.get("target") or "").strip(),
                "created_at_est": format_est_datetime(dt) if dt else "—",
            }
        )
    return items


def _format_after_hours_rows(raw_calls: list[dict]) -> list[dict]:
    items: list[dict] = []
    for c in raw_calls or []:
        cat = (c.get("category") or "").strip().upper()
        cat_label = CATEGORY_LABELS.get(cat, cat.replace("_", " ").title() if cat else "Pending Analysis")
        tier = (c.get("alert_tier") or "NONE").strip().upper()
        dt = _parse_dt(c.get("started_at")) or _parse_dt(c.get("created_at"))
        items.append(
            {
                "id": c.get("id"),
                "category": cat,
                "category_label": cat_label,
                "alert_tier": tier,
                "status": (c.get("status") or "").strip(),
                "caller_name": (c.get("caller_name") or "").strip(),
                "summary": (c.get("summary") or "").strip()[:220],
                "when_est": format_est_datetime(dt) if dt else "—",
            }
        )
    return items


# ============================================================================
# 1. Medallion 360° Drawer Service (<= 5 SQL queries for Superuser)
# ============================================================================


def build_medallion_drawer_data(user, medallion_no: str) -> dict | None:
    """
    Assemble RBAC-modular 360° Medallion context in <= 5 SQL queries.
    - Completely skips queries for modules the user does not have access to.
    - Keeps MedallionInsuranceLink untouched in Q1 when user lacks insurance access.
    - Enforces Finance Gate strictly for insurance_finance and tolls.
    """
    if not user_can_use_global_search(user):
        return None

    med_key = (medallion_no or "").strip().upper()
    if not med_key:
        return None

    allowed = get_allowed_modules(user)
    editable = get_editable_modules(user)
    has_finance = user_has_finance_access(user)

    can_inspections = "inspections" in allowed
    can_hack_ups = "hack_ups" in allowed
    can_garage = "garage_check_in" in allowed
    can_garage_edit = "garage_check_in" in editable
    can_insurance_ops = "insurance_ops" in allowed
    can_insurance_finance = has_finance and ("insurance_finance" in allowed)
    can_tolls = has_finance and ("tolls" in allowed)
    can_after_hours = "after_hours" in allowed
    can_sms = "sms" in allowed
    can_sms_edit = "sms" in editable
    can_statements = "statements" in allowed

    # ------------------------------------------------------------------
    # Q1: Core Medallion + Owner + Active Primary/Secondary Drivers
    #     (Never touches MedallionInsuranceLink)
    # ------------------------------------------------------------------
    q1_sql = """
        WITH target_med AS (
            SELECT
                taxi_id,
                UPPER(TRIM(medallion_no)) AS medallion_no,
                COALESCE(TRIM(plate), '') AS plate,
                COALESCE(TRIM(vin), '') AS vin,
                COALESCE(TRIM(make_year), '') AS make_year,
                COALESCE(TRIM(maker), '') AS maker,
                COALESCE(TRIM(model), '') AS model,
                COALESCE(wav_accessible, FALSE) AS wav_accessible,
                COALESCE(TRIM(ezpass_num), '') AS ezpass_num,
                status_id,
                COALESCE(TRIM(status), '') AS status,
                CASE
                    WHEN status_id = 0 OR UPPER(COALESCE(TRIM(status), '')) = 'ACTIVE' THEN TRUE
                    ELSE FALSE
                END AS is_active,
                owner_id,
                COALESCE(TRIM(owner_name), '') AS owner_name,
                COALESCE(TRIM(company_name), '') AS company_name,
                COALESCE(TRIM(man_driver), '') AS man_driver,
                COALESCE(TRIM(ins_company), '') AS ins_company,
                COALESCE(TRIM(ins_policy), '') AS ins_policy,
                COALESCE(TRIM(wcomp_company), '') AS wcomp_company,
                COALESCE(TRIM(wcomp_policy), '') AS wcomp_policy,
                date_hire,
                tlc_inspection_date,
                tlc_inspection,
                mile_run_date,
                mile_run,
                state_inspection_date,
                state_inspection
            FROM pos_medallions
            WHERE UPPER(TRIM(medallion_no)) = %s
            ORDER BY
                CASE
                    WHEN status_id = 0 OR UPPER(COALESCE(TRIM(status), '')) = 'ACTIVE' THEN 0
                    ELSE 1
                END,
                taxi_id DESC
            LIMIT 1
        ),
        active_drivers AS (
            SELECT DISTINCT ON (d.driver_id)
                d.driver_id,
                TRIM(COALESCE(d.first_name, '') || ' ' || COALESCE(d.last_name, '')) AS full_name,
                COALESCE(TRIM(d.nickname), '') AS nickname,
                UPPER(TRIM(COALESCE(d.hack_license, ''))) AS hack_license,
                COALESCE(TRIM(d.cell_phone), '') AS cell_phone,
                COALESCE(TRIM(d.email), '') AS email,
                COALESCE(TRIM(d.lease_type_txt), '') AS lease_type_txt,
                COALESCE(lc.status_id, d.status_id) AS role_status_id
            FROM pos_drivers d
            LEFT JOIN pos_driver_lease_cards lc
                ON lc.status_id IN (0, 1)
               AND UPPER(TRIM(COALESCE(lc.medallion_no, ''))) = %s
               AND UPPER(TRIM(COALESCE(lc.hack_license, ''))) = UPPER(TRIM(COALESCE(d.hack_license, '')))
               AND COALESCE(TRIM(d.hack_license), '') <> ''
            WHERE (
                (UPPER(TRIM(COALESCE(d.medallion_no, ''))) = %s AND d.status_id IN (0, 1))
                OR lc.id IS NOT NULL
            )
            ORDER BY d.driver_id, COALESCE(lc.status_id, d.status_id) ASC
        )
        SELECT json_build_object(
            'medallion', (SELECT row_to_json(target_med) FROM target_med),
            'drivers', COALESCE(
                (
                    SELECT json_agg(row_to_json(ad) ORDER BY ad.role_status_id ASC, ad.driver_id ASC)
                    FROM active_drivers ad
                ),
                '[]'::json
            )
        )
    """
    try:
        with connection.cursor() as cur:
            cur.execute(q1_sql, [med_key, med_key, med_key])
            q1_row = cur.fetchone()
    except DatabaseError:
        return None

    q1_data = _parse_json_val(q1_row[0]) if q1_row and q1_row[0] is not None else {}
    med = q1_data.get("medallion")
    if not med:
        return None

    raw_drivers = q1_data.get("drivers") or []
    active_drivers: list[dict] = []
    active_hacks: list[str] = []
    lease_type = ""
    for d in raw_drivers:
        drv_id = d.get("driver_id")
        role_sid = d.get("role_status_id")
        role_label = "Primary" if role_sid == 0 else ("Secondary" if role_sid == 1 else "Driver")
        full_name = (d.get("full_name") or "").strip() or (d.get("nickname") or "").strip() or f"Driver #{drv_id}"
        hack = (d.get("hack_license") or "").strip().upper()
        if hack and hack not in active_hacks:
            active_hacks.append(hack)
        if not lease_type and role_sid == 0 and (d.get("lease_type_txt") or "").strip():
            lease_type = normalize_lease_type(d.get("lease_type_txt"))
        phone_disp, phone_href, _ = _format_phone(d.get("cell_phone"))
        active_drivers.append(
            {
                "driver_id": drv_id,
                "full_name": full_name,
                "hack_license": hack,
                "role": role_label,
                "role_status_id": role_sid,
                "phone": phone_disp,
                "phone_href": phone_href,
                "email": (d.get("email") or "").strip(),
                "drawer_url": reverse("entity_driver_drawer", args=[drv_id]),
            }
        )
    if not lease_type:
        for d in raw_drivers:
            if (d.get("lease_type_txt") or "").strip():
                lease_type = normalize_lease_type(d.get("lease_type_txt"))
                break

    today_ny = eastern_today()
    vehicle_desc = " ".join(
        p for p in (med.get("make_year"), med.get("maker"), med.get("model")) if p
    ).strip()
    date_hire_d = _parse_valid_date(med.get("date_hire"))

    # ------------------------------------------------------------------
    # Q2: Compliance Card (ONLY if inspections / hack_ups / garage_check_in)
    # ------------------------------------------------------------------
    compliance_card = None
    if can_inspections or can_hack_ups or can_garage:
        q2_fields: list[str] = []
        q2_params: list = []
        if can_inspections:
            q2_fields.append(
                "'dash_warn', (SELECT json_build_object("
                "'tlc', COALESCE(tlc_inspection_warn_days, 14), "
                "'mile_run', COALESCE(mile_run_warn_days, 14), "
                "'state', COALESCE(state_inspection_warn_days, 30)"
                ") FROM core_dashboardsettings WHERE id = 1 LIMIT 1)"
            )
        if can_hack_ups:
            q2_fields.append(
                "'open_hack_up', (SELECT json_build_object("
                "'id', id, 'hack_type', hack_type, 'vehicle_type', vehicle_type, "
                "'vehicle_year', vehicle_year, 'vehicle_model', vehicle_model, "
                "'tlc_appt_date', tlc_appt_date, 'hack_up', hack_up, 'reserved', reserved"
                ") FROM hack_ups_hackupvehicle "
                "WHERE leased = FALSE AND UPPER(TRIM(medallion_no)) = %s "
                "ORDER BY created_at DESC, id DESC LIMIT 1)"
            )
            q2_params.append(med_key)
        if can_garage:
            q2_fields.append(
                "'active_garage', (SELECT json_build_object("
                "'id', g.id, 'reason', g.reason, 'checked_in_at', g.checked_in_at, "
                "'issue_description', g.issue_description, 'mechanic_name', COALESCE(m.name, ''), "
                "'flag_expired_tlc', g.flag_expired_tlc, 'flag_expired_mile_run', g.flag_expired_mile_run, "
                "'flag_expired_state', g.flag_expired_state, 'flag_high_balance', g.flag_high_balance"
                ") FROM garage_check_in_garagecheckinrecord g "
                "LEFT JOIN garage_check_in_garagemechanic m ON m.id = g.mechanic_id "
                "WHERE g.checked_out = FALSE AND UPPER(TRIM(g.medallion_no)) = %s "
                "ORDER BY g.checked_in_at DESC, g.id DESC LIMIT 1)"
            )
            q2_params.append(med_key)

        q2_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT json_build_object({', '.join(q2_fields)})", q2_params)
                q2_row = cur.fetchone()
                q2_data = _parse_json_val(q2_row[0]) if q2_row and q2_row[0] is not None else {}
        except DatabaseError:
            q2_data = {}

        inspections_info = None
        if can_inspections:
            warn_cfg = q2_data.get("dash_warn") or {}
            tlc_d = _parse_valid_date(med.get("tlc_inspection_date")) or _parse_valid_date(
                med.get("tlc_inspection")
            )
            mile_d = _parse_valid_date(med.get("mile_run_date")) or _parse_valid_date(
                med.get("mile_run")
            )
            state_d = _parse_valid_date(med.get("state_inspection_date")) or _parse_valid_date(
                med.get("state_inspection")
            )
            tlc_info = _classify_inspection_date(tlc_d, today_ny, int(warn_cfg.get("tlc") or 14))
            tlc_info["time_display"] = _format_eastern_time_only(med.get("tlc_inspection"))
            mile_info = _classify_inspection_date(
                mile_d, today_ny, int(warn_cfg.get("mile_run") or 14)
            )
            state_info = _classify_inspection_date(
                state_d, today_ny, int(warn_cfg.get("state") or 30)
            )
            inspections_info = {
                "tlc": tlc_info,
                "mile_run": mile_info,
                "state": state_info,
                "any_overdue": any(
                    x["status"] == "OVERDUE" for x in (tlc_info, mile_info, state_info)
                ),
            }

        open_hack_up = None
        raw_hu = q2_data.get("open_hack_up")
        if can_hack_ups and raw_hu:
            appt_d = _parse_valid_date(raw_hu.get("tlc_appt_date"))
            if raw_hu.get("hack_up") and not raw_hu.get("reserved"):
                stage = "On-Site · Unreserved"
            elif raw_hu.get("hack_up") and raw_hu.get("reserved"):
                stage = "On-Site · Reserved"
            elif appt_d and appt_d < today_ny:
                stage = "TLC Appt Passed"
            elif appt_d:
                stage = f"TLC Appt {_format_date_short(appt_d)}"
            else:
                stage = "In Pipeline"
            veh_lbl = " ".join(
                str(x) for x in (raw_hu.get("vehicle_year"), raw_hu.get("vehicle_model")) if x
            ).strip()
            open_hack_up = {
                "id": raw_hu.get("id"),
                "hack_type": raw_hu.get("hack_type") or "",
                "vehicle_type": raw_hu.get("vehicle_type") or "",
                "vehicle_label": veh_lbl or "Vehicle TBD",
                "stage": stage,
                "tlc_appt_display": _format_date_short(appt_d) if appt_d else "—",
            }

        active_garage = None
        raw_g = q2_data.get("active_garage")
        if can_garage and raw_g:
            cin_dt = _parse_dt(raw_g.get("checked_in_at"))
            active_garage = {
                "id": raw_g.get("id"),
                "reason": raw_g.get("reason") or "",
                "mechanic_name": raw_g.get("mechanic_name") or "Unassigned",
                "issue_description": (raw_g.get("issue_description") or "").strip()[:160],
                "checked_in_est": format_est_datetime(cin_dt) if cin_dt else "—",
            }

        compliance_card = {
            "show_inspections": can_inspections,
            "show_hack_ups": can_hack_ups,
            "show_garage": can_garage,
            "inspections": inspections_info,
            "open_hack_up": open_hack_up,
            "active_garage": active_garage,
        }

    # ------------------------------------------------------------------
    # Q3: Insurance & Risk Card (ONLY if insurance_ops or Finance-gated insurance_finance)
    #     Finance dollar columns are ONLY projected when can_insurance_finance is True.
    # ------------------------------------------------------------------
    insurance_card = None
    if can_insurance_ops or can_insurance_finance:
        pos_ins_pol = normalize_derived_policy(med.get("ins_policy"))
        pos_wc_pol = (med.get("wcomp_policy") or "").strip().upper()
        cutoff_12m = today_ny - timedelta(days=365)

        liab_fin_cols = (
            ", 'annual_premium', annual_premium, 'regular_rate_override', regular_rate_override"
            if can_insurance_finance
            else ""
        )
        wc_fin_cols = (
            ", 'annual_premium', annual_premium, 'pay_plan', pay_plan"
            if can_insurance_finance
            else ""
        )

        q3_sql = f"""
            WITH link_row AS (
                SELECT
                    liability_policy_no,
                    wc_policy_no,
                    lease_type,
                    wc_exempt_approved,
                    wc_exempt_notes,
                    surcharge_exempt,
                    surcharge_exempt_note,
                    staff_notes
                FROM insurance_medallioninsurancelink
                WHERE UPPER(TRIM(medallion_no)) = %s
                LIMIT 1
            ),
            eff_keys AS (
                SELECT
                    COALESCE(NULLIF(UPPER(TRIM((SELECT liability_policy_no FROM link_row))), ''), %s) AS liab_key,
                    COALESCE(NULLIF(UPPER(TRIM((SELECT wc_policy_no FROM link_row))), ''), %s) AS wc_key
            )
            SELECT json_build_object(
                'link', (SELECT row_to_json(link_row) FROM link_row),
                'liability', (
                    SELECT json_build_object(
                        'policy_number', policy_number,
                        'derived_policy', derived_policy,
                        'status', status,
                        'insured_name', insured_name,
                        'effective_date', effective_date,
                        'lease_type', lease_type,
                        'is_active', is_active
                        {liab_fin_cols}
                    )
                    FROM insurance_liabilitypolicy
                    WHERE UPPER(TRIM(medallion_no)) = %s
                       OR (
                           (SELECT liab_key FROM eff_keys) <> ''
                           AND derived_policy = (SELECT liab_key FROM eff_keys)
                       )
                    ORDER BY
                        CASE WHEN is_active THEN 0 ELSE 1 END,
                        CASE WHEN UPPER(TRIM(medallion_no)) = %s THEN 0 ELSE 1 END,
                        effective_date DESC NULLS LAST,
                        id DESC
                    LIMIT 1
                ),
                'wc', (
                    SELECT json_build_object(
                        'policy_number', policy_number,
                        'insured_name', insured_name,
                        'managing_co', managing_co,
                        'effective_date', effective_date,
                        'is_active', is_active
                        {wc_fin_cols}
                    )
                    FROM insurance_workerscomppolicy
                    WHERE (SELECT wc_key FROM eff_keys) <> ''
                      AND UPPER(TRIM(policy_number)) = (SELECT wc_key FROM eff_keys)
                    ORDER BY CASE WHEN is_active THEN 0 ELSE 1 END, id DESC
                    LIMIT 1
                ),
                'surcharge_reasons', COALESCE((
                    SELECT json_agg(json_build_object(
                        'scope', scope,
                        'driver_hack', UPPER(TRIM(COALESCE(driver_hack, ''))),
                        'driver_name', driver_name,
                        'reason_label', reason_label,
                        'reason_note', reason_note
                    ) ORDER BY scope ASC, id ASC)
                    FROM insurance_surchargereason
                    WHERE is_active = TRUE
                      AND UPPER(TRIM(medallion_no)) = %s
                ), '[]'::json),
                'not_approved', COALESCE((
                    SELECT json_agg(json_build_object(
                        'driver_hack', driver_hack,
                        'driver_name', driver_name,
                        'reason', reason,
                        'disposition', disposition,
                        'declined_date', declined_date
                    ) ORDER BY id DESC)
                    FROM insurance_notapproveddriver
                    WHERE disposition <> 'REINSTATED'
                      AND (
                          UPPER(TRIM(medallion_no)) = %s
                          OR (
                              cardinality(%s::text[]) > 0
                              AND UPPER(TRIM(driver_hack)) = ANY(%s::text[])
                          )
                      )
                ), '[]'::json),
                'watch_list', COALESCE((
                    SELECT json_agg(json_build_object(
                        'driver_hack', driver_hack,
                        'driver_name', driver_name,
                        'status', status,
                        'baseline_accidents', baseline_accidents
                    ) ORDER BY id ASC)
                    FROM insurance_driverwatchlistentry
                    WHERE status IN ('WATCHING', 'SURCHARGED')
                      AND cardinality(%s::text[]) > 0
                      AND UPPER(TRIM(driver_hack)) = ANY(%s::text[])
                ), '[]'::json),
                'acc_records', (
                    SELECT json_build_object(
                        'total', COUNT(*),
                        'last_12m', COUNT(*) FILTER (WHERE accident_date >= %s),
                        'claims', COUNT(*) FILTER (WHERE has_claim_note = TRUE),
                        'latest_date', MAX(accident_date)
                    )
                    FROM insurance_accidentrecord
                    WHERE UPPER(TRIM(medallion_no)) = %s
                ),
                'pos_acc', (
                    SELECT json_build_object(
                        'total', COUNT(*),
                        'last_12m', COUNT(*) FILTER (WHERE accident_date >= %s),
                        'latest_date', MAX(accident_date)
                    )
                    FROM pos_accidents
                    WHERE UPPER(TRIM(medallion_no)) = %s
                )
            )
        """
        q3_params = [
            med_key,
            pos_ins_pol,
            pos_wc_pol,
            med_key,
            med_key,
            med_key,
            med_key,
            active_hacks,
            active_hacks,
            active_hacks,
            active_hacks,
            cutoff_12m,
            med_key,
            cutoff_12m,
            med_key,
        ]
        q3_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(q3_sql, q3_params)
                q3_row = cur.fetchone()
                q3_data = _parse_json_val(q3_row[0]) if q3_row and q3_row[0] is not None else {}
        except DatabaseError:
            q3_data = {}

        link_obj = q3_data.get("link") or {}
        liab_obj = q3_data.get("liability")
        wc_obj = q3_data.get("wc")

        # Keep active DRIVER-scoped surcharge reasons strictly tied to active drivers on this medallion
        active_hacks_set = set(active_hacks)
        valid_reasons: list[dict] = []
        for sr in q3_data.get("surcharge_reasons") or []:
            if (sr.get("scope") or "").upper() == "DRIVER":
                hk = (sr.get("driver_hack") or "").strip().upper()
                if not hk or hk not in active_hacks_set:
                    continue
            valid_reasons.append(sr)

        effective_lt = (
            lease_type
            or normalize_lease_type(link_obj.get("lease_type"))
            or normalize_lease_type((liab_obj or {}).get("lease_type"))
        )
        wc_policy_no = (
            (wc_obj or {}).get("policy_number")
            or (link_obj.get("wc_policy_no") or "").strip().upper()
            or pos_wc_pol
        )
        has_active_wc = bool((wc_obj and wc_obj.get("is_active")) or wc_policy_no)
        mod_compliance = _evaluate_mod_wc_compliance(
            has_wc_policy=has_active_wc,
            wc_exempt_approved=bool(link_obj.get("wc_exempt_approved")),
            lease_type=effective_lt,
            active_driver_count=len(active_drivers),
        )

        acc_rec = q3_data.get("acc_records") or {}
        pos_acc = q3_data.get("pos_acc") or {}
        if int(acc_rec.get("total") or 0) > 0:
            acc_total = int(acc_rec.get("total") or 0)
            acc_12m = int(acc_rec.get("last_12m") or 0)
            acc_claims = int(acc_rec.get("claims") or 0)
            acc_latest = _parse_valid_date(acc_rec.get("latest_date"))
        else:
            acc_total = int(pos_acc.get("total") or 0)
            acc_12m = int(pos_acc.get("last_12m") or 0)
            acc_claims = 0
            acc_latest = _parse_valid_date(pos_acc.get("latest_date"))

        # Build finance-only sub-dict ONLY when Finance Gate + insurance_finance passes
        finance_figures = None
        if can_insurance_finance:
            finance_figures = {
                "liability_annual_premium": (
                    _fmt_money(liab_obj.get("annual_premium"))
                    if liab_obj and liab_obj.get("annual_premium") is not None
                    else "—"
                ),
                "liability_rate_override": (
                    _fmt_money(liab_obj.get("regular_rate_override"))
                    if liab_obj and liab_obj.get("regular_rate_override") is not None
                    else ""
                ),
                "wc_annual_premium": (
                    _fmt_money(wc_obj.get("annual_premium"))
                    if wc_obj and wc_obj.get("annual_premium") is not None
                    else "—"
                ),
                "wc_pay_plan": (wc_obj or {}).get("pay_plan") or "",
            }

        liab_eff_d = _parse_valid_date((liab_obj or {}).get("effective_date"))
        insurance_card = {
            "show_finance_figures": can_insurance_finance,
            "liability_policy_no": (
                (liab_obj or {}).get("policy_number")
                or (link_obj.get("liability_policy_no") or "").strip().upper()
                or (med.get("ins_policy") or "").strip().upper()
            ),
            "liability_status": (liab_obj or {}).get("status") or (
                "Active" if (liab_obj and liab_obj.get("is_active")) else ""
            ),
            "liability_effective_display": _format_date_short(liab_eff_d) if liab_eff_d else "",
            "wc_policy_no": wc_policy_no,
            "wc_managing_co": (wc_obj or {}).get("managing_co") or "",
            "mod_compliance": mod_compliance,
            "surcharge_exempt": bool(link_obj.get("surcharge_exempt")),
            "surcharge_reasons": valid_reasons,
            "not_approved_drivers": q3_data.get("not_approved") or [],
            "watch_list_entries": q3_data.get("watch_list") or [],
            "accidents": {
                "total": acc_total,
                "last_12m": acc_12m,
                "claims": acc_claims,
                "latest_display": _format_date_short(acc_latest) if acc_latest else "",
            },
            "finance_figures": finance_figures,
        }

    # ------------------------------------------------------------------
    # Q4: Finance / Unassigned Tolls Card (ONLY if tolls + Finance Gate)
    # ------------------------------------------------------------------
    tolls_card = None
    if can_tolls:
        tag_variants = _normalize_ezpass_variants(med.get("ezpass_num"))
        q4_sql = """
            WITH cfg AS (
                SELECT COALESCE((SELECT lookback_days FROM toll_settings WHERE id = 1 LIMIT 1), 30) AS lookback_days
            )
            SELECT
                (SELECT lookback_days FROM cfg) AS lookback_days,
                COUNT(*) AS open_count,
                COALESCE(SUM(toll_amount), 0) AS open_total
            FROM toll_reconciliations
            WHERE status IN ('UNRESOLVED', 'IN_REVIEW')
              AND toll_amount > 0
              AND post_date >= (%s::date - ((SELECT lookback_days FROM cfg) * INTERVAL '1 day'))::date
              AND (
                  UPPER(TRIM(COALESCE(suggested_medallion, ''))) = %s
                  OR (
                      cardinality(%s::text[]) > 0
                      AND UPPER(TRIM(COALESCE(tag, ''))) = ANY(%s::text[])
                  )
              )
        """
        try:
            with connection.cursor() as cur:
                cur.execute(q4_sql, [today_ny, med_key, tag_variants, tag_variants])
                t_row = cur.fetchone()
            lookback_days = int(t_row[0] or 30) if t_row else 30
            open_count = int(t_row[1] or 0) if t_row else 0
            open_total = Decimal(str(t_row[2] or ZERO)).quantize(Decimal("0.01")) if t_row else ZERO
        except DatabaseError:
            lookback_days, open_count, open_total = 30, 0, ZERO

        tolls_card = {
            "lookback_days": lookback_days,
            "open_count": open_count,
            "open_total": open_total,
            "open_total_formatted": _fmt_money(open_total),
            "ezpass_num": (med.get("ezpass_num") or "").strip(),
        }

    # ------------------------------------------------------------------
    # Q5: Recent Comms, After-Hours & Statements Card (ONLY if authorized)
    # ------------------------------------------------------------------
    comms_card = None
    statements_card = None
    if can_after_hours or can_sms or can_statements:
        q5_fields: list[str] = []
        q5_params: list = []
        if can_after_hours:
            q5_fields.append(
                """
                'after_hours', COALESCE((
                    SELECT json_agg(row_to_json(ah))
                    FROM (
                        SELECT id, category, alert_tier, status, caller_name, summary, started_at, created_at
                        FROM after_hours_afterhourscalllog
                        WHERE UPPER(TRIM(COALESCE(matched_medallion, ''))) = %s
                           OR UPPER(TRIM(COALESCE(medallion_reported, ''))) = %s
                           OR (
                               cardinality(%s::text[]) > 0
                               AND UPPER(TRIM(COALESCE(hack_license, ''))) = ANY(%s::text[])
                           )
                        ORDER BY COALESCE(started_at, created_at) DESC, id DESC
                        LIMIT 3
                    ) ah
                ), '[]'::json)
                """
            )
            q5_params.extend([med_key, med_key, active_hacks, active_hacks])
        if can_sms:
            q5_fields.append(
                """
                'touchpoints', COALESCE((
                    SELECT json_agg(row_to_json(tp))
                    FROM (
                        SELECT * FROM (
                            SELECT
                                'SMS' AS channel,
                                status,
                                COALESCE(label, '') AS label,
                                COALESCE(message_body, '') AS preview,
                                COALESCE(phone, '') AS target,
                                created_at
                            FROM sms_smsmessagelog
                            WHERE UPPER(TRIM(COALESCE(medallion_no, ''))) = %s
                               OR (
                                   cardinality(%s::text[]) > 0
                                   AND UPPER(TRIM(COALESCE(hack_license, ''))) = ANY(%s::text[])
                               )
                            UNION ALL
                            SELECT
                                'EMAIL' AS channel,
                                status,
                                COALESCE(rendered_subject, '') AS label,
                                COALESCE(rendered_body, '') AS preview,
                                COALESCE(email_address, '') AS target,
                                COALESCE(sent_at, created_at) AS created_at
                            FROM sms_emailrecipientlog
                            WHERE UPPER(TRIM(COALESCE(medallion_no, ''))) = %s
                               OR (
                                   cardinality(%s::text[]) > 0
                                   AND UPPER(TRIM(COALESCE(driver_hack, ''))) = ANY(%s::text[])
                               )
                        ) merged
                        ORDER BY merged.created_at DESC
                        LIMIT 3
                    ) tp
                ), '[]'::json)
                """
            )
            q5_params.extend(
                [med_key, active_hacks, active_hacks, med_key, active_hacks, active_hacks]
            )
        if can_statements:
            q5_fields.append(
                """
                'statements', COALESCE((
                    SELECT json_agg(row_to_json(st))
                    FROM (
                        SELECT
                            receipt_id,
                            receipt_date,
                            primary_driver_id,
                            primary_driver_name,
                            payment_amount,
                            ending_balance,
                            reconciliation_status
                        FROM statements_record
                        WHERE UPPER(TRIM(COALESCE(medallion_no, ''))) = %s
                        ORDER BY receipt_date DESC, receipt_id DESC
                        LIMIT 4
                    ) st
                ), '[]'::json)
                """
            )
            q5_params.append(med_key)

        q5_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT json_build_object({', '.join(q5_fields)})", q5_params)
                q5_row = cur.fetchone()
                q5_data = _parse_json_val(q5_row[0]) if q5_row and q5_row[0] is not None else {}
        except DatabaseError:
            q5_data = {}

        if can_after_hours or can_sms:
            comms_card = {
                "show_after_hours": can_after_hours,
                "show_sms": can_sms,
                "after_hours_calls": _format_after_hours_rows(q5_data.get("after_hours") or []),
                "touchpoints": _format_comms_rows(q5_data.get("touchpoints") or []),
            }
        if can_statements:
            stmt_items: list[dict] = []
            for st in q5_data.get("statements") or []:
                rid = int(st.get("receipt_id") or 0)
                p_drv = int(st.get("primary_driver_id") or 0)
                r_date = _parse_valid_date(st.get("receipt_date"))
                pay_dec = Decimal(str(st.get("payment_amount") or ZERO)).quantize(Decimal("0.01"))
                end_dec = Decimal(str(st.get("ending_balance") or ZERO)).quantize(Decimal("0.01"))
                if end_dec > ZERO:
                    amt_lbl = f"+{_fmt_currency_abs(end_dec)} Credit"
                    amt_tone = "emerald"
                elif pay_dec < ZERO and end_dec == ZERO:
                    amt_lbl = f"+{_fmt_currency_abs(pay_dec)} Paid"
                    amt_tone = "emerald"
                elif end_dec < ZERO:
                    amt_lbl = f"-{_fmt_currency_abs(end_dec)} Owed"
                    amt_tone = "red"
                else:
                    amt_lbl = "$0.00 Settled"
                    amt_tone = "slate"
                stmt_items.append(
                    {
                        "receipt_id": rid,
                        "date_display": _format_date_short(r_date) if r_date else "—",
                        "driver_name": (st.get("primary_driver_name") or "").strip(),
                        "amount_label": amt_lbl,
                        "amount_tone": amt_tone,
                        "status": (st.get("reconciliation_status") or "").strip(),
                        "pdf_url": reverse("statements:pdf_preview", args=[rid, p_drv, "PRIMARY"]),
                    }
                )
            statements_card = {"items": stmt_items}

    # ------------------------------------------------------------------
    # Permission-Gated 1-Click Deep Links (READ_ONLY hides write CTAs)
    # ------------------------------------------------------------------
    deep_links: list[dict] = []
    if can_inspections:
        deep_links.append(
            {
                "label": "Inspections",
                "url": f"{reverse('inspections:dashboard')}?{urlencode({'status': 'all', 'q': med_key})}",
            }
        )
    if can_insurance_ops:
        deep_links.append(
            {
                "label": "Insurance Ops",
                "url": f"{reverse('insurance:ops_dashboard')}?{urlencode({'tab': 'surcharges', 'filter': 'all', 'q': med_key})}",
            }
        )
    if can_insurance_finance:
        deep_links.append(
            {
                "label": "Insurance Finance",
                "url": f"{reverse('insurance:finance_dashboard')}?{urlencode({'tab': 'liability', 'q': med_key})}",
            }
        )
    if can_garage:
        deep_links.append(
            {
                "label": "Garage History",
                "url": f"{reverse('garage_check_in:dashboard')}?{urlencode({'tab': 'history', 'q': med_key})}",
            }
        )
        if can_garage_edit:
            deep_links.append(
                {
                    "label": "+ Garage Check-In",
                    "url": reverse("garage_check_in:new"),
                    "is_write": True,
                }
            )
    if can_hack_ups:
        deep_links.append(
            {
                "label": "Hack Ups",
                "url": f"{reverse('hack_ups:dashboard')}?{urlencode({'q': med_key})}",
            }
        )
    if can_tolls:
        deep_links.append(
            {
                "label": "Unassigned Tolls",
                "url": f"{reverse('tolls:dashboard')}?{urlencode({'tab': 'unresolved', 'q': med_key})}",
            }
        )
    if can_sms:
        if can_sms_edit:
            deep_links.append(
                {
                    "label": "SMS Composer",
                    "url": f"{reverse('sms:dashboard')}?{urlencode({'tab': 'batch', 'medallions': med_key})}",
                    "is_write": True,
                }
            )
        else:
            deep_links.append(
                {
                    "label": "SMS Logs",
                    "url": f"{reverse('sms:dashboard')}?{urlencode({'tab': 'logs', 'q': med_key})}",
                }
            )
    if can_after_hours:
        deep_links.append(
            {
                "label": "After-Hours",
                "url": f"{reverse('after_hours:dashboard')}?{urlencode({'q': med_key})}",
            }
        )
    if can_statements:
        deep_links.append(
            {
                "label": "Statements",
                "url": f"{reverse('statements:dashboard')}?{urlencode({'q': med_key})}",
            }
        )

    return {
        "entity_type": "medallion",
        "full_page_url": reverse("entity_medallion_drawer", args=[med_key]),
        "medallion": {
            "medallion_no": med_key,
            "plate": (med.get("plate") or "").strip(),
            "vin": (med.get("vin") or "").strip(),
            "vehicle_desc": vehicle_desc,
            "wav_accessible": bool(med.get("wav_accessible")),
            "is_active": bool(med.get("is_active")),
            "status": (med.get("status") or "").strip() or ("ACTIVE" if med.get("is_active") else "INACTIVE"),
            "lease_type": lease_type,
            "date_hire_display": _format_date_short(date_hire_d) if date_hire_d else "—",
            "owner_name": (med.get("owner_name") or "").strip(),
            "company_name": (med.get("company_name") or "").strip(),
            "man_driver": (med.get("man_driver") or "").strip(),
        },
        "active_drivers": active_drivers,
        "compliance_card": compliance_card,
        "insurance_card": insurance_card,
        "tolls_card": tolls_card,
        "comms_card": comms_card,
        "statements_card": statements_card,
        "deep_links": deep_links,
    }


# ============================================================================
# 2. Driver 360° Drawer Service (<= 4 SQL queries for Superuser)
# ============================================================================


def build_driver_drawer_data(user, driver_id: int) -> dict | None:
    """
    Assemble RBAC-modular 360° Driver context in <= 4 SQL queries.
    - Skips Balances, Comms/After-Hours, and CRM SQL completely when unauthorized.
    - Shows NotApprovedDriver warning banner only for insurance_ops / check_ins / crm users.
    """
    if not user_can_use_global_search(user):
        return None

    allowed = get_allowed_modules(user)
    editable = get_editable_modules(user)

    can_not_approved = any(m in allowed for m in ("insurance_ops", "check_ins", "crm"))
    can_balances = "balances" in allowed
    can_sms = "sms" in allowed
    can_sms_edit = "sms" in editable
    can_after_hours = "after_hours" in allowed
    can_crm = "crm" in allowed
    can_check_ins = "check_ins" in allowed
    can_statements = "statements" in allowed

    # ------------------------------------------------------------------
    # Q1: Core Driver + Linked Medallions + Optional NotApprovedDriver
    # ------------------------------------------------------------------
    na_field = (
        """
        , 'not_approved', (
            SELECT json_build_object(
                'driver_hack', driver_hack,
                'driver_name', driver_name,
                'reason', reason,
                'disposition', disposition,
                'declined_date', declined_date
            )
            FROM insurance_notapproveddriver
            WHERE disposition <> 'REINSTATED'
              AND (SELECT hack_license FROM target_driver) <> ''
              AND UPPER(TRIM(driver_hack)) = (SELECT hack_license FROM target_driver)
            ORDER BY id DESC
            LIMIT 1
        )
        """
        if can_not_approved
        else ""
    )

    q1_sql = f"""
        WITH target_driver AS (
            SELECT
                driver_id,
                TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) AS full_name,
                COALESCE(TRIM(nickname), '') AS nickname,
                UPPER(TRIM(COALESCE(hack_license, ''))) AS hack_license,
                COALESCE(TRIM(cell_phone), '') AS cell_phone,
                COALESCE(TRIM(home_phone), '') AS home_phone,
                COALESCE(TRIM(email), '') AS email,
                status_id,
                balance,
                UPPER(TRIM(COALESCE(medallion_no, ''))) AS medallion_no,
                COALESCE(TRIM(lease_type_txt), '') AS lease_type_txt,
                tlc_exp,
                dmv_exp,
                date_hire,
                COALESCE(alert, FALSE) AS alert,
                COALESCE(TRIM(alert_message), '') AS alert_message
            FROM pos_drivers
            WHERE driver_id = %s
            LIMIT 1
        ),
        med_keys AS (
            SELECT medallion_no AS med_no, status_id AS role_sid
            FROM target_driver
            WHERE medallion_no <> ''
            UNION
            SELECT UPPER(TRIM(lc.medallion_no)) AS med_no, lc.status_id AS role_sid
            FROM pos_driver_lease_cards lc, target_driver td
            WHERE td.hack_license <> ''
              AND UPPER(TRIM(COALESCE(lc.hack_license, ''))) = td.hack_license
              AND lc.status_id IN (0, 1)
              AND COALESCE(TRIM(lc.medallion_no), '') <> ''
        ),
        linked_meds AS (
            SELECT DISTINCT ON (mk.med_no)
                mk.med_no AS medallion_no,
                mk.role_sid,
                COALESCE(TRIM(m.plate), '') AS plate,
                COALESCE(TRIM(m.make_year), '') AS make_year,
                COALESCE(TRIM(m.model), '') AS model,
                CASE
                    WHEN m.status_id = 0 OR UPPER(COALESCE(TRIM(m.status), '')) = 'ACTIVE' THEN TRUE
                    ELSE FALSE
                END AS is_active
            FROM med_keys mk
            LEFT JOIN pos_medallions m
                ON UPPER(TRIM(m.medallion_no)) = mk.med_no
            ORDER BY
                mk.med_no,
                CASE
                    WHEN m.status_id = 0 OR UPPER(COALESCE(TRIM(m.status), '')) = 'ACTIVE' THEN 0
                    ELSE 1
                END,
                m.taxi_id DESC NULLS LAST
        )
        SELECT json_build_object(
            'driver', (SELECT row_to_json(target_driver) FROM target_driver),
            'medallions', COALESCE(
                (SELECT json_agg(row_to_json(linked_meds) ORDER BY is_active DESC, medallion_no ASC) FROM linked_meds),
                '[]'::json
            )
            {na_field}
        )
    """
    try:
        with connection.cursor() as cur:
            cur.execute(q1_sql, [driver_id])
            q1_row = cur.fetchone()
    except DatabaseError:
        return None

    q1_data = _parse_json_val(q1_row[0]) if q1_row and q1_row[0] is not None else {}
    drv = q1_data.get("driver")
    if not drv:
        return None

    full_name = (drv.get("full_name") or "").strip() or (drv.get("nickname") or "").strip() or f"Driver #{driver_id}"
    hack = (drv.get("hack_license") or "").strip().upper()
    phone_raw = (drv.get("cell_phone") or "").strip() or (drv.get("home_phone") or "").strip()
    phone_disp, phone_href, phone_last10 = _format_phone(phone_raw)
    phone_e164 = f"+1{phone_last10}" if phone_last10 else ""
    email = (drv.get("email") or "").strip()
    status_id = drv.get("status_id")
    is_active = status_id in (0, 1)
    if status_id == 0:
        status_label = "Active · Primary"
    elif status_id == 1:
        status_label = "Active · Secondary"
    else:
        status_label = "Inactive"

    linked_medallions: list[dict] = []
    for m in q1_data.get("medallions") or []:
        mno = (m.get("medallion_no") or "").strip().upper()
        if not mno:
            continue
        rsid = m.get("role_sid")
        linked_medallions.append(
            {
                "medallion_no": mno,
                "plate": (m.get("plate") or "").strip(),
                "is_active": bool(m.get("is_active")),
                "role": "Primary" if rsid == 0 else ("Secondary" if rsid == 1 else ""),
                "drawer_url": reverse("entity_medallion_drawer", args=[mno]),
            }
        )
    primary_medallion = (drv.get("medallion_no") or "").strip().upper() or (
        linked_medallions[0]["medallion_no"] if linked_medallions else ""
    )

    not_approved_banner = None
    raw_na = q1_data.get("not_approved") if can_not_approved else None
    if raw_na:
        dec_d = _parse_valid_date(raw_na.get("declined_date"))
        not_approved_banner = {
            "driver_hack": raw_na.get("driver_hack") or hack,
            "reason": (raw_na.get("reason") or "").strip() or "Carrier-declined driver",
            "disposition": raw_na.get("disposition") or "ACTIVE_BLOCK",
            "declined_display": _format_date_short(dec_d) if dec_d else "",
        }

    today_ny = eastern_today()

    # ------------------------------------------------------------------
    # Q2: Balances & At-Risk Card (ONLY if balances)
    # ------------------------------------------------------------------
    balances_card = None
    if can_balances:
        q2_sql = """
            SELECT json_build_object(
                'pos_balance', (
                    SELECT json_build_object(
                        'balance_date', balance_date,
                        'balance', balance,
                        'lease_type', lease_type,
                        'medallion_no', medallion_no
                    )
                    FROM pos_driver_balances
                    WHERE %s <> '' AND UPPER(TRIM(COALESCE(hack_license, ''))) = %s
                    ORDER BY balance_date DESC, id DESC
                    LIMIT 1
                ),
                'live_metric', (
                    SELECT json_build_object(
                        'open_cc', cc_unsettled_7d,
                        'installments_remaining', installments_remaining,
                        'synced_at', synced_at
                    )
                    FROM pos_driver_live_metrics
                    WHERE %s <> '' AND UPPER(TRIM(hack_license)) = %s
                    LIMIT 1
                ),
                'presets', (
                    SELECT json_build_object(
                        'weekly_lease_total', COALESCE(SUM(amount) FILTER (
                            WHERE expense_type_id = 1
                              AND COALESCE(deleted, FALSE) = FALSE
                              AND COALESCE(pause, FALSE) = FALSE
                              AND (date_to IS NULL OR date_to::date >= %s)
                        ), 0),
                        'active_lease_count', COUNT(*) FILTER (
                            WHERE expense_type_id = 1
                              AND COALESCE(deleted, FALSE) = FALSE
                              AND COALESCE(pause, FALSE) = FALSE
                              AND (date_to IS NULL OR date_to::date >= %s)
                        ),
                        'paused_count', COUNT(*) FILTER (
                            WHERE COALESCE(deleted, FALSE) = FALSE
                              AND COALESCE(pause, FALSE) = TRUE
                        )
                    )
                    FROM pos_driver_presets
                    WHERE driver_id = %s
                ),
                'latest_entry', (
                    SELECT json_build_object(
                        'sheet_title', s.title,
                        'week_date', s.week_date,
                        'monday_balance', e.monday_balance,
                        'payment_status', e.payment_status
                    )
                    FROM balances_weeklybalanceentry e
                    JOIN balances_weeklybalancesheet s ON s.id = e.sheet_id
                    WHERE %s <> '' AND UPPER(TRIM(e.hack_license)) = %s
                    ORDER BY s.week_date DESC, e.id DESC
                    LIMIT 1
                )
            )
        """
        q2_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(
                    q2_sql,
                    [hack, hack, hack, hack, today_ny, today_ny, driver_id, hack, hack],
                )
                q2_row = cur.fetchone()
                q2_data = _parse_json_val(q2_row[0]) if q2_row and q2_row[0] is not None else {}
        except DatabaseError:
            q2_data = {}

        pos_bal_obj = q2_data.get("pos_balance")
        live_obj = q2_data.get("live_metric") or {}
        preset_obj = q2_data.get("presets") or {}
        entry_obj = q2_data.get("latest_entry")

        raw_current_bal = (
            pos_bal_obj.get("balance")
            if pos_bal_obj and pos_bal_obj.get("balance") is not None
            else drv.get("balance")
        )
        current_bal_dec = (
            Decimal(str(raw_current_bal)).quantize(Decimal("0.01"))
            if raw_current_bal is not None
            else ZERO
        )
        open_cc_dec = Decimal(str(live_obj.get("open_cc") or ZERO)).quantize(Decimal("0.01"))
        inst_dec = Decimal(str(live_obj.get("installments_remaining") or ZERO)).quantize(
            Decimal("0.01")
        )
        weekly_preset_dec = Decimal(str(preset_obj.get("weekly_lease_total") or ZERO)).quantize(
            Decimal("0.01")
        )

        balances_card = {
            "current_balance": current_bal_dec,
            "current_balance_formatted": _fmt_money(current_bal_dec),
            "is_negative": current_bal_dec < ZERO,
            "open_cc_formatted": _fmt_money(open_cc_dec),
            "installments_formatted": _fmt_money(inst_dec),
            "weekly_preset_formatted": _fmt_money(weekly_preset_dec),
            "active_lease_preset_count": int(preset_obj.get("active_lease_count") or 0),
            "paused_preset_count": int(preset_obj.get("paused_count") or 0),
            "latest_entry": (
                {
                    "sheet_title": entry_obj.get("sheet_title") or "",
                    "monday_balance_formatted": _fmt_money(entry_obj.get("monday_balance")),
                    "payment_status": entry_obj.get("payment_status") or "",
                }
                if entry_obj
                else None
            ),
        }

    # ------------------------------------------------------------------
    # Q3: Recent Comms, After-Hours & Statements Card (ONLY if authorized)
    # ------------------------------------------------------------------
    comms_card = None
    statements_card = None
    if can_sms or can_after_hours or can_statements:
        q3_fields: list[str] = []
        q3_params: list = []
        phone_like = f"%{phone_last10}" if phone_last10 else ""
        if can_sms:
            q3_fields.append(
                """
                'touchpoints', COALESCE((
                    SELECT json_agg(row_to_json(tp))
                    FROM (
                        SELECT * FROM (
                            SELECT
                                'SMS' AS channel,
                                status,
                                COALESCE(label, '') AS label,
                                COALESCE(message_body, '') AS preview,
                                COALESCE(phone, '') AS target,
                                created_at
                            FROM sms_smsmessagelog
                            WHERE (%s <> '' AND UPPER(TRIM(COALESCE(hack_license, ''))) = %s)
                               OR (%s <> '' AND REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g') LIKE %s)
                            UNION ALL
                            SELECT
                                'EMAIL' AS channel,
                                status,
                                COALESCE(rendered_subject, '') AS label,
                                COALESCE(rendered_body, '') AS preview,
                                COALESCE(email_address, '') AS target,
                                COALESCE(sent_at, created_at) AS created_at
                            FROM sms_emailrecipientlog
                            WHERE (%s <> '' AND UPPER(TRIM(COALESCE(driver_hack, ''))) = %s)
                               OR (%s <> '' AND LOWER(TRIM(COALESCE(email_address, ''))) = LOWER(%s))
                        ) merged
                        ORDER BY merged.created_at DESC
                        LIMIT 5
                    ) tp
                ), '[]'::json)
                """
            )
            q3_params.extend(
                [hack, hack, phone_last10, phone_like, hack, hack, email, email]
            )
        if can_after_hours:
            q3_fields.append(
                """
                'after_hours', COALESCE((
                    SELECT json_agg(row_to_json(ah))
                    FROM (
                        SELECT id, category, alert_tier, status, caller_name, summary, started_at, created_at
                        FROM after_hours_afterhourscalllog
                        WHERE matched_driver_id = %s
                           OR (%s <> '' AND UPPER(TRIM(COALESCE(hack_license, ''))) = %s)
                           OR (%s <> '' AND REGEXP_REPLACE(COALESCE(from_number, ''), '[^0-9]', '', 'g') LIKE %s)
                        ORDER BY COALESCE(started_at, created_at) DESC, id DESC
                        LIMIT 3
                    ) ah
                ), '[]'::json)
                """
            )
            q3_params.extend([str(driver_id), hack, hack, phone_last10, phone_like])
        if can_statements:
            norm_hack_digits = re.sub(r"\D", "", hack or "").lstrip("0")
            q3_fields.append(
                """
                'statements', COALESCE((
                    SELECT json_agg(row_to_json(st))
                    FROM (
                        SELECT DISTINCT ON (receipt_id)
                            receipt_id,
                            receipt_date,
                            medallion_no,
                            role,
                            reconciliation_status
                        FROM (
                            SELECT
                                r.receipt_id,
                                r.receipt_date,
                                r.medallion_no,
                                'PRIMARY' AS role,
                                r.reconciliation_status,
                                0 AS role_ord
                            FROM statements_record r
                            WHERE r.primary_driver_id = %s
                            UNION ALL
                            SELECT
                                r.receipt_id,
                                r.receipt_date,
                                r.medallion_no,
                                d.recipient_role AS role,
                                r.reconciliation_status,
                                1 AS role_ord
                            FROM statements_delivery d
                            JOIN statements_record r ON r.id = d.statement_id
                            WHERE d.driver_id = %s
                            UNION ALL
                            SELECT
                                r.receipt_id,
                                r.receipt_date,
                                r.medallion_no,
                                'SECONDARY' AS role,
                                r.reconciliation_status,
                                2 AS role_ord
                            FROM statements_record r
                            WHERE %s <> ''
                              AND r.primary_driver_id <> %s
                              AND (
                                  EXISTS (
                                      SELECT 1 FROM pos_mirror.pos_receipt_cc_trans cc
                                      WHERE cc.receipt_id = r.receipt_id
                                        AND LTRIM(REGEXP_REPLACE(COALESCE(cc.dr_prof_lic, ''), '[^0-9]', '', 'g'), '0') = %s
                                  )
                                  OR EXISTS (
                                      SELECT 1 FROM pos_mirror.pos_receipt_trip_summary ts
                                      WHERE ts.receipt_id = r.receipt_id
                                        AND LTRIM(REGEXP_REPLACE(COALESCE(ts.driver_lic, ''), '[^0-9]', '', 'g'), '0') = %s
                                  )
                                  OR EXISTS (
                                      SELECT 1 FROM pos_mirror.pos_receipt_ezpass ez
                                      WHERE ez.receipt_id = r.receipt_id
                                        AND LTRIM(REGEXP_REPLACE(COALESCE(ez.driver_lic, ''), '[^0-9]', '', 'g'), '0') = %s
                                  )
                                  OR EXISTS (
                                      SELECT 1 FROM pos_mirror.pos_receipt_tickets tk
                                      WHERE tk.receipt_id = r.receipt_id
                                        AND LTRIM(REGEXP_REPLACE(COALESCE(tk.driver_lic, ''), '[^0-9]', '', 'g'), '0') = %s
                                  )
                              )
                        ) combined
                        ORDER BY receipt_id DESC, role_ord ASC
                        LIMIT 4
                    ) st
                ), '[]'::json)
                """
            )
            q3_params.extend(
                [
                    driver_id,
                    driver_id,
                    norm_hack_digits,
                    driver_id,
                    norm_hack_digits,
                    norm_hack_digits,
                    norm_hack_digits,
                    norm_hack_digits,
                ]
            )

        q3_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT json_build_object({', '.join(q3_fields)})", q3_params)
                q3_row = cur.fetchone()
                q3_data = _parse_json_val(q3_row[0]) if q3_row and q3_row[0] is not None else {}
        except DatabaseError:
            q3_data = {}

        if can_sms or can_after_hours:
            comms_card = {
                "show_sms": can_sms,
                "show_after_hours": can_after_hours,
                "touchpoints": _format_comms_rows(q3_data.get("touchpoints") or []),
                "after_hours_calls": _format_after_hours_rows(q3_data.get("after_hours") or []),
            }
        if can_statements:
            stmt_items_drv: list[dict] = []
            for st in q3_data.get("statements") or []:
                rid = int(st.get("receipt_id") or 0)
                role_str = (st.get("role") or "PRIMARY").upper()
                r_date = _parse_valid_date(st.get("receipt_date"))
                stmt_items_drv.append(
                    {
                        "receipt_id": rid,
                        "date_display": _format_date_short(r_date) if r_date else "—",
                        "medallion_no": (st.get("medallion_no") or "").strip(),
                        "role": role_str,
                        "status": (st.get("reconciliation_status") or "").strip(),
                        "pdf_url": reverse("statements:pdf_preview", args=[rid, driver_id, role_str]),
                    }
                )
            statements_card = {"items": stmt_items_drv}

    # ------------------------------------------------------------------
    # Q4: CRM Pipeline Card (ONLY if crm)
    # ------------------------------------------------------------------
    crm_card = None
    if can_crm:
        q4_sql = """
            WITH matched_lead AS (
                SELECT
                    id,
                    full_name,
                    phone,
                    status,
                    source,
                    priority,
                    won_verified_by_pos,
                    won_medallion_number,
                    next_follow_up_at
                FROM crm_crmlead
                WHERE (%s <> '' AND UPPER(TRIM(COALESCE(hack_license, ''))) = %s)
                   OR (%s <> '' AND phone = %s)
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
            )
            SELECT json_build_object(
                'lead', (SELECT row_to_json(matched_lead) FROM matched_lead),
                'next_appt', (
                    SELECT json_build_object(
                        'id', a.id,
                        'scheduled_at', a.scheduled_at,
                        'status', a.status,
                        'rep_username', COALESCE(u.username, '')
                    )
                    FROM crm_crmappointment a
                    LEFT JOIN core_user u ON u.id = a.sales_rep_id
                    WHERE a.lead_id = (SELECT id FROM matched_lead)
                      AND a.status IN ('BOOKED', 'CONFIRMED', 'RESCHEDULED')
                    ORDER BY a.scheduled_at ASC, a.id ASC
                    LIMIT 1
                ),
                'opportunities', COALESCE((
                    SELECT json_agg(row_to_json(op))
                    FROM (
                        SELECT id, stage, medallion_no, lease_type, quoted_amount, follow_up_date, created_datetime
                        FROM crm_crmopportunity
                        WHERE (%s <> '' AND UPPER(TRIM(COALESCE(driver_hack, ''))) = %s)
                           OR (%s <> '' AND REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g') LIKE %s)
                        ORDER BY created_datetime DESC, id DESC
                        LIMIT 2
                    ) op
                ), '[]'::json),
                'contact', (
                    SELECT json_build_object(
                        'id', id,
                        'hack_license', hack_license,
                        'lead_source', lead_source,
                        'contact_owner', contact_owner
                    )
                    FROM crm_crmcontact
                    WHERE %s <> '' AND UPPER(TRIM(hack_license)) = %s
                    LIMIT 1
                )
            )
        """
        phone_like = f"%{phone_last10}" if phone_last10 else ""
        q4_data: dict = {}
        try:
            with connection.cursor() as cur:
                cur.execute(
                    q4_sql,
                    [
                        hack,
                        hack,
                        phone_e164,
                        phone_e164,
                        hack,
                        hack,
                        phone_last10,
                        phone_like,
                        hack,
                        hack,
                    ],
                )
                q4_row = cur.fetchone()
                q4_data = _parse_json_val(q4_row[0]) if q4_row and q4_row[0] is not None else {}
        except DatabaseError:
            q4_data = {}

        lead_obj = q4_data.get("lead")
        next_appt = q4_data.get("next_appt")
        next_appt_formatted = None
        if next_appt:
            appt_dt = _parse_dt(next_appt.get("scheduled_at"))
            next_appt_formatted = {
                "status": next_appt.get("status") or "",
                "rep_username": next_appt.get("rep_username") or "",
                "scheduled_est": format_est_datetime(appt_dt) if appt_dt else "—",
            }
        opps_formatted: list[dict] = []
        for op in q4_data.get("opportunities") or []:
            fu_d = _parse_valid_date(op.get("follow_up_date"))
            opps_formatted.append(
                {
                    "id": op.get("id"),
                    "stage": op.get("stage") or "",
                    "medallion_no": (op.get("medallion_no") or "").strip(),
                    "lease_type": (op.get("lease_type") or "").strip(),
                    "follow_up_display": _format_date_short(fu_d) if fu_d else "",
                }
            )
        crm_card = {
            "lead": lead_obj,
            "next_appointment": next_appt_formatted,
            "opportunities": opps_formatted,
            "contact": q4_data.get("contact"),
        }

    # ------------------------------------------------------------------
    # Permission-Gated 1-Click Deep Links
    # ------------------------------------------------------------------
    search_token = hack or phone_disp or full_name
    deep_links: list[dict] = []
    if can_sms:
        if can_sms_edit:
            if primary_medallion:
                deep_links.append(
                    {
                        "label": "SMS Composer",
                        "url": f"{reverse('sms:dashboard')}?{urlencode({'tab': 'batch', 'medallions': primary_medallion})}",
                        "is_write": True,
                    }
                )
            else:
                deep_links.append(
                    {
                        "label": "Direct SMS",
                        "url": f"{reverse('sms:dashboard')}?tab=direct",
                        "is_write": True,
                    }
                )
        deep_links.append(
            {
                "label": "SMS Logs",
                "url": f"{reverse('sms:dashboard')}?{urlencode({'tab': 'logs', 'q': search_token})}",
            }
        )
    if can_crm:
        deep_links.append(
            {
                "label": "CRM Leads",
                "url": f"{reverse('crm:lead_list')}?{urlencode({'q': search_token})}",
            }
        )
        deep_links.append(
            {
                "label": "CRM Pipeline",
                "url": f"{reverse('crm:dashboard')}?{urlencode({'tab': 'opportunities', 'q': search_token})}",
            }
        )
    if can_balances:
        deep_links.append(
            {
                "label": "Balances",
                "url": f"{reverse('balances:dashboard')}?{urlencode({'q': hack or primary_medallion or full_name})}",
            }
        )
    if can_check_ins:
        deep_links.append(
            {
                "label": "Office Check-Ins",
                "url": f"{reverse('check_ins:dashboard')}?{urlencode({'tab': 'history', 'q': hack or full_name})}",
            }
        )
    if can_after_hours:
        deep_links.append(
            {
                "label": "After-Hours",
                "url": f"{reverse('after_hours:dashboard')}?{urlencode({'q': hack or phone_disp or full_name})}",
            }
        )
    if can_statements:
        deep_links.append(
            {
                "label": "Statements",
                "url": f"{reverse('statements:dashboard')}?{urlencode({'q': hack or primary_medallion or full_name})}",
            }
        )

    tlc_exp_d = _parse_valid_date(drv.get("tlc_exp"))
    dmv_exp_d = _parse_valid_date(drv.get("dmv_exp"))
    hire_d = _parse_valid_date(drv.get("date_hire"))

    return {
        "entity_type": "driver",
        "full_page_url": reverse("entity_driver_drawer", args=[driver_id]),
        "driver": {
            "driver_id": driver_id,
            "full_name": full_name,
            "hack_license": hack,
            "is_active": is_active,
            "status_label": status_label,
            "phone": phone_disp,
            "phone_href": phone_href,
            "missing_phone": not bool(phone_disp),
            "email": email,
            "missing_email": not bool(email),
            "lease_type": normalize_lease_type(drv.get("lease_type_txt")),
            "tlc_exp_display": _format_date_short(tlc_exp_d) if tlc_exp_d else "—",
            "dmv_exp_display": _format_date_short(dmv_exp_d) if dmv_exp_d else "—",
            "date_hire_display": _format_date_short(hire_d) if hire_d else "—",
            "alert": bool(drv.get("alert")),
            "alert_message": (drv.get("alert_message") or "").strip(),
        },
        "medallions": linked_medallions,
        "not_approved_banner": not_approved_banner,
        "balances_card": balances_card,
        "comms_card": comms_card,
        "statements_card": statements_card,
        "crm_card": crm_card,
        "deep_links": deep_links,
    }
