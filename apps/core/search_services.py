"""Global Ctrl+K Omni-Search service (<= 1 parameterized SQL query, strict RBAC & Finance Gate)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from urllib.parse import urlencode

from django.db import DatabaseError, connection
from django.urls import reverse

from apps.core.modules import (
    get_allowed_modules,
    user_can_use_global_search,
    user_has_finance_access,
)
from apps.core.time_utils import EASTERN_TZ, eastern_today, to_eastern

MAX_RESULTS_PER_GROUP = 5
MIN_QUERY_LENGTH = 2


def escape_like(value: str) -> str:
    """Escape SQL LIKE/ILIKE wildcards (\\, %, _) for safe ESCAPE '\\' matching."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_search_query(raw_q: str | None) -> dict:
    """Normalize user search text into clean matching helpers."""
    raw = " ".join((raw_q or "").strip().split())
    upper = raw.upper()
    digits = re.sub(r"\D", "", raw)
    has_letters = bool(re.search(r"[A-Za-z]", raw))
    stripped_phone_chars = re.sub(r"[\s\-().+]", "", raw)
    is_pure_digits = bool(digits) and not has_letters and (stripped_phone_chars == digits)
    tokens = [tok for tok in raw.split(" ") if tok]
    return {
        "raw": raw,
        "upper": upper,
        "digits": digits,
        "has_letters": has_letters,
        "is_pure_digits": is_pure_digits,
        "tokens": tokens,
    }


def _parse_json_val(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _parse_iso_date(val) -> date | None:
    if not val:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        d = val
    elif isinstance(val, datetime):
        converted = to_eastern(val) if val.tzinfo else val.replace(tzinfo=EASTERN_TZ)
        d = converted.date() if converted else val.date()
    else:
        text = str(val).strip()
        if not text:
            return None
        try:
            if len(text) == 10:
                d = date.fromisoformat(text)
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                converted = to_eastern(dt) if dt.tzinfo else dt.replace(tzinfo=EASTERN_TZ)
                d = converted.date() if converted else dt.date()
        except ValueError:
            return None
    if d.year < 2000 or d.year > 2099:
        return None
    return d


def _format_phone_display(raw: str | None) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        d10 = digits[-10:]
        return f"{d10[:3]}-{d10[3:6]}-{d10[6:]}"
    return (raw or "").strip()


def _normalize_lease_type_short(raw: str | None) -> str:
    val = (raw or "").strip().upper()
    if not val:
        return ""
    if "MOD" in val:
        return "MOD"
    if "MANAGER" in val or val == "MGR":
        return "MANAGER"
    if "DOV" in val:
        return "DOV"
    if "WKLY" in val or "WEEKLY" in val:
        return "WKLY"
    return val[:20]


def _overdue_inspection_labels(med_row: dict, today_ny: date) -> list[str]:
    tlc_d = _parse_iso_date(med_row.get("tlc_inspection_date")) or _parse_iso_date(
        med_row.get("tlc_inspection")
    )
    mile_d = _parse_iso_date(med_row.get("mile_run_date")) or _parse_iso_date(
        med_row.get("mile_run")
    )
    state_d = _parse_iso_date(med_row.get("state_inspection_date")) or _parse_iso_date(
        med_row.get("state_inspection")
    )
    overdue: list[str] = []
    if tlc_d is not None and tlc_d < today_ny:
        overdue.append("TLC")
    if mile_d is not None and mile_d < today_ny:
        overdue.append("Mile Run")
    if state_d is not None and state_d < today_ny:
        overdue.append("State")
    return overdue


def run_global_omni_search(user, raw_q: str | None) -> dict:
    """
    Execute bounded Global Omni-Search in <= 1 SQL query using conditional PostgreSQL CTEs.
    - Strictly skips Insurance Policies and CRM CTEs when the user lacks those permissions.
    - Never projects or returns Finance dollar figures (annual_premium, commissions, etc.).
    - Guards phone REGEXP_REPLACE and multi-word name tokens to protect ~18k-row pos_drivers.
    """
    norm = normalize_search_query(raw_q)
    raw = norm["raw"]

    empty_payload = {
        "query": raw,
        "too_short": len(raw) < MIN_QUERY_LENGTH,
        "medallions": [],
        "drivers": [],
        "policies": [],
        "crm": [],
        "total_count": 0,
        "can_search_policies": False,
        "can_search_crm": False,
    }

    if not user_can_use_global_search(user):
        return empty_payload

    allowed = get_allowed_modules(user)
    has_finance = user_has_finance_access(user)
    can_insurance_ops = "insurance_ops" in allowed
    can_insurance_finance = has_finance and ("insurance_finance" in allowed)
    can_search_policies = can_insurance_ops or can_insurance_finance
    can_search_crm = "crm" in allowed

    empty_payload["can_search_policies"] = can_search_policies
    empty_payload["can_search_crm"] = can_search_crm

    if len(raw) < MIN_QUERY_LENGTH:
        return empty_payload

    esc_raw = escape_like(raw)
    contains_pat = f"%{esc_raw}%"
    prefix_pat = f"{esc_raw}%"
    exact_upper = norm["upper"]
    digits = norm["digits"]
    use_phone_match = (len(digits) >= 4) and (not norm["has_letters"])
    use_name_match = not norm["is_pure_digits"]
    phone_pat = f"%{escape_like(digits)}%" if use_phone_match else ""

    cte_parts: list[str] = []
    select_fields: list[str] = []
    params: list = []

    # ------------------------------------------------------------------
    # 1. Medallions (pos_medallions + primary active pos_drivers only)
    # ------------------------------------------------------------------
    cte_parts.append(
        """
        med_dedup AS (
            SELECT DISTINCT ON (UPPER(TRIM(medallion_no)))
                taxi_id,
                UPPER(TRIM(medallion_no)) AS medallion_no,
                COALESCE(TRIM(plate), '') AS plate,
                COALESCE(TRIM(vin), '') AS vin,
                COALESCE(TRIM(ins_policy), '') AS ins_policy,
                COALESCE(TRIM(wcomp_policy), '') AS wcomp_policy,
                COALESCE(TRIM(man_driver), '') AS man_driver,
                status_id,
                COALESCE(TRIM(status), '') AS status,
                CASE
                    WHEN status_id = 0 OR UPPER(COALESCE(TRIM(status), '')) = 'ACTIVE' THEN TRUE
                    ELSE FALSE
                END AS is_active,
                tlc_inspection_date,
                tlc_inspection,
                mile_run_date,
                mile_run,
                state_inspection_date,
                state_inspection
            FROM pos_medallions
            WHERE medallion_no IS NOT NULL
              AND TRIM(medallion_no) <> ''
              AND (
                  medallion_no ILIKE %s ESCAPE '\\'
                  OR COALESCE(plate, '') ILIKE %s ESCAPE '\\'
                  OR COALESCE(vin, '') ILIKE %s ESCAPE '\\'
                  OR COALESCE(ins_policy, '') ILIKE %s ESCAPE '\\'
                  OR COALESCE(wcomp_policy, '') ILIKE %s ESCAPE '\\'
              )
            ORDER BY
                UPPER(TRIM(medallion_no)),
                CASE
                    WHEN status_id = 0 OR UPPER(COALESCE(TRIM(status), '')) = 'ACTIVE' THEN 0
                    ELSE 1
                END,
                taxi_id DESC
        ),
        med_ranked AS (
            SELECT
                m.*,
                COALESCE(
                    NULLIF(
                        TRIM(COALESCE(pd.first_name, '') || ' ' || COALESCE(pd.last_name, '')),
                        ''
                    ),
                    m.man_driver
                ) AS primary_driver_name,
                COALESCE(TRIM(pd.lease_type_txt), '') AS lease_type_txt
            FROM med_dedup m
            LEFT JOIN LATERAL (
                SELECT d.first_name, d.last_name, d.lease_type_txt
                FROM pos_drivers d
                WHERE d.status_id = 0
                  AND UPPER(TRIM(COALESCE(d.medallion_no, ''))) = m.medallion_no
                ORDER BY d.driver_id ASC
                LIMIT 1
            ) pd ON TRUE
            ORDER BY
                CASE WHEN m.is_active THEN 0 ELSE 1 END,
                CASE WHEN m.medallion_no = %s THEN 0
                     WHEN m.medallion_no ILIKE %s ESCAPE '\\' THEN 1
                     ELSE 2 END,
                m.medallion_no ASC
            LIMIT %s
        )
        """
    )
    params.extend(
        [
            contains_pat,
            contains_pat,
            contains_pat,
            contains_pat,
            contains_pat,
            exact_upper,
            prefix_pat,
            MAX_RESULTS_PER_GROUP,
        ]
    )
    select_fields.append(
        "'medallions', COALESCE((SELECT json_agg(row_to_json(med_ranked)) FROM med_ranked), '[]'::json)"
    )

    # ------------------------------------------------------------------
    # 2. Drivers (pos_drivers with phone & multi-word name guardrails)
    # ------------------------------------------------------------------
    drv_predicates: list[str] = ["COALESCE(hack_license, '') ILIKE %s ESCAPE '\\'"]
    drv_params: list = [prefix_pat]

    if use_phone_match:
        drv_predicates.append(
            "REGEXP_REPLACE(COALESCE(cell_phone, ''), '[^0-9]', '', 'g') LIKE %s ESCAPE '\\'"
        )
        drv_predicates.append(
            "REGEXP_REPLACE(COALESCE(home_phone, ''), '[^0-9]', '', 'g') LIKE %s ESCAPE '\\'"
        )
        drv_params.extend([phone_pat, phone_pat])

    if use_name_match:
        tokens = norm["tokens"]
        if len(tokens) >= 2:
            t0 = f"%{escape_like(tokens[0])}%"
            t1 = f"%{escape_like(tokens[1])}%"
            drv_predicates.append(
                "((COALESCE(first_name, '') ILIKE %s ESCAPE '\\' AND COALESCE(last_name, '') ILIKE %s ESCAPE '\\')"
                " OR (COALESCE(first_name, '') ILIKE %s ESCAPE '\\' AND COALESCE(last_name, '') ILIKE %s ESCAPE '\\')"
                " OR TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) ILIKE %s ESCAPE '\\')"
            )
            drv_params.extend([t0, t1, t1, t0, contains_pat])
        else:
            drv_predicates.append(
                "(COALESCE(first_name, '') ILIKE %s ESCAPE '\\'"
                " OR COALESCE(last_name, '') ILIKE %s ESCAPE '\\'"
                " OR COALESCE(nickname, '') ILIKE %s ESCAPE '\\')"
            )
            drv_params.extend([contains_pat, contains_pat, contains_pat])

    drv_where = " OR ".join(drv_predicates)
    cte_parts.append(
        f"""
        drv_ranked AS (
            SELECT
                driver_id,
                TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) AS full_name,
                COALESCE(TRIM(nickname), '') AS nickname,
                UPPER(TRIM(COALESCE(hack_license, ''))) AS hack_license,
                COALESCE(TRIM(cell_phone), '') AS cell_phone,
                COALESCE(TRIM(home_phone), '') AS home_phone,
                UPPER(TRIM(COALESCE(medallion_no, ''))) AS medallion_no,
                status_id,
                CASE WHEN status_id IN (0, 1) THEN TRUE ELSE FALSE END AS is_active
            FROM pos_drivers
            WHERE {drv_where}
            ORDER BY
                CASE WHEN status_id IN (0, 1) THEN 0 ELSE 1 END,
                CASE WHEN UPPER(TRIM(COALESCE(hack_license, ''))) = %s THEN 0
                     WHEN COALESCE(hack_license, '') ILIKE %s ESCAPE '\\' THEN 1
                     ELSE 2 END,
                status_id ASC,
                COALESCE(last_name, '') ASC,
                COALESCE(first_name, '') ASC
            LIMIT %s
        )
        """
    )
    params.extend(drv_params)
    params.extend([exact_upper, prefix_pat, MAX_RESULTS_PER_GROUP])
    select_fields.append(
        "'drivers', COALESCE((SELECT json_agg(row_to_json(drv_ranked)) FROM drv_ranked), '[]'::json)"
    )

    # ------------------------------------------------------------------
    # 3. Insurance Policies (ONLY if insurance_ops OR Finance-gated insurance_finance)
    #    NEVER selects annual_premium / financial amounts.
    # ------------------------------------------------------------------
    if can_search_policies:
        cte_parts.append(
            """
            pol_ranked AS (
                SELECT * FROM (
                    SELECT
                        'LIABILITY' AS kind,
                        policy_number,
                        derived_policy,
                        UPPER(TRIM(COALESCE(medallion_no, ''))) AS medallion_no,
                        COALESCE(TRIM(insured_name), '') AS insured_name,
                        COALESCE(TRIM(status), '') AS status,
                        is_active
                    FROM insurance_liabilitypolicy
                    WHERE policy_number ILIKE %s ESCAPE '\\'
                       OR derived_policy ILIKE %s ESCAPE '\\'
                       OR medallion_no ILIKE %s ESCAPE '\\'
                    UNION ALL
                    SELECT
                        'WC' AS kind,
                        policy_number,
                        '' AS derived_policy,
                        '' AS medallion_no,
                        COALESCE(TRIM(insured_name), '') AS insured_name,
                        COALESCE(TRIM(managing_co), '') AS status,
                        is_active
                    FROM insurance_workerscomppolicy
                    WHERE policy_number ILIKE %s ESCAPE '\\'
                ) p
                ORDER BY
                    CASE WHEN p.is_active THEN 0 ELSE 1 END,
                    CASE WHEN UPPER(p.policy_number) = %s OR UPPER(p.derived_policy) = %s THEN 0 ELSE 1 END,
                    p.kind ASC,
                    p.policy_number ASC
                LIMIT %s
            )
            """
        )
        params.extend(
            [
                contains_pat,
                contains_pat,
                prefix_pat,
                contains_pat,
                exact_upper,
                exact_upper,
                MAX_RESULTS_PER_GROUP,
            ]
        )
        select_fields.append(
            "'policies', COALESCE((SELECT json_agg(row_to_json(pol_ranked)) FROM pol_ranked), '[]'::json)"
        )

    # ------------------------------------------------------------------
    # 4. CRM Leads & Contacts (ONLY if user has `crm` access)
    # ------------------------------------------------------------------
    if can_search_crm:
        lead_preds: list[str] = ["COALESCE(hack_license, '') ILIKE %s ESCAPE '\\'"]
        lead_params: list = [prefix_pat]
        contact_preds: list[str] = ["COALESCE(hack_license, '') ILIKE %s ESCAPE '\\'"]
        contact_params: list = [prefix_pat]

        if use_phone_match:
            lead_preds.append(
                "REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g') LIKE %s ESCAPE '\\'"
            )
            lead_params.append(phone_pat)
            contact_preds.append(
                "REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g') LIKE %s ESCAPE '\\'"
            )
            contact_params.append(phone_pat)

        if use_name_match:
            lead_preds.append("COALESCE(full_name, '') ILIKE %s ESCAPE '\\'")
            lead_params.append(contains_pat)
            contact_preds.append(
                "(COALESCE(first_name, '') ILIKE %s ESCAPE '\\'"
                " OR COALESCE(last_name, '') ILIKE %s ESCAPE '\\'"
                " OR TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) ILIKE %s ESCAPE '\\')"
            )
            contact_params.extend([contains_pat, contains_pat, contains_pat])

        lead_where = " OR ".join(lead_preds)
        contact_where = " OR ".join(contact_preds)
        cte_parts.append(
            f"""
            crm_ranked AS (
                SELECT
                    c.*,
                    (
                        SELECT d.driver_id
                        FROM pos_drivers d
                        WHERE c.hack_license <> ''
                          AND UPPER(TRIM(COALESCE(d.hack_license, ''))) = c.hack_license
                        ORDER BY CASE WHEN d.status_id IN (0, 1) THEN 0 ELSE 1 END, d.driver_id DESC
                        LIMIT 1
                    ) AS pos_driver_id
                FROM (
                    SELECT
                        'LEAD' AS kind,
                        id,
                        COALESCE(TRIM(full_name), '') AS display_name,
                        COALESCE(TRIM(phone), '') AS phone,
                        UPPER(TRIM(COALESCE(hack_license, ''))) AS hack_license,
                        COALESCE(TRIM(status), '') AS status,
                        COALESCE(TRIM(source), '') AS source,
                        updated_at
                    FROM crm_crmlead
                    WHERE {lead_where}
                    UNION ALL
                    SELECT
                        'CONTACT' AS kind,
                        id,
                        TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) AS display_name,
                        COALESCE(TRIM(phone), '') AS phone,
                        UPPER(TRIM(COALESCE(hack_license, ''))) AS hack_license,
                        '' AS status,
                        COALESCE(TRIM(lead_source), '') AS source,
                        updated_at
                    FROM crm_crmcontact
                    WHERE {contact_where}
                ) c
                ORDER BY
                    CASE WHEN c.kind = 'LEAD' THEN 0 ELSE 1 END,
                    c.updated_at DESC,
                    c.id DESC
                LIMIT %s
            )
            """
        )
        params.extend(lead_params)
        params.extend(contact_params)
        params.append(MAX_RESULTS_PER_GROUP)
        select_fields.append(
            "'crm', COALESCE((SELECT json_agg(row_to_json(crm_ranked)) FROM crm_ranked), '[]'::json)"
        )

    sql = f"WITH {', '.join(cte_parts)} SELECT json_build_object({', '.join(select_fields)})"

    try:
        with connection.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
    except DatabaseError:
        return empty_payload

    payload = _parse_json_val(row[0]) if row and row[0] is not None else {}
    today_ny = eastern_today()

    # Format Medallions
    medallions: list[dict] = []
    for m in payload.get("medallions") or []:
        med_no = (m.get("medallion_no") or "").strip().upper()
        if not med_no:
            continue
        overdue_labels = _overdue_inspection_labels(m, today_ny)
        drawer_url = reverse("entity_medallion_drawer", args=[med_no])
        medallions.append(
            {
                "medallion_no": med_no,
                "plate": (m.get("plate") or "").strip(),
                "vin": (m.get("vin") or "").strip(),
                "is_active": bool(m.get("is_active")),
                "status": (m.get("status") or "").strip() or ("ACTIVE" if m.get("is_active") else "INACTIVE"),
                "lease_type": _normalize_lease_type_short(m.get("lease_type_txt")),
                "driver_name": (m.get("primary_driver_name") or "").strip(),
                "has_overdue_alert": bool(overdue_labels),
                "overdue_labels": overdue_labels,
                "drawer_url": drawer_url,
            }
        )

    # Format Drivers
    drivers: list[dict] = []
    for d in payload.get("drivers") or []:
        drv_id = d.get("driver_id")
        if drv_id is None:
            continue
        full_name = (d.get("full_name") or "").strip() or (d.get("nickname") or "").strip() or f"Driver #{drv_id}"
        status_id = d.get("status_id")
        is_active = bool(d.get("is_active"))
        if status_id == 0:
            role_pill = "Primary"
        elif status_id == 1:
            role_pill = "Secondary"
        else:
            role_pill = "Inactive"
        phone_raw = (d.get("cell_phone") or "").strip() or (d.get("home_phone") or "").strip()
        drawer_url = reverse("entity_driver_drawer", args=[drv_id])
        drivers.append(
            {
                "driver_id": drv_id,
                "full_name": full_name,
                "hack_license": (d.get("hack_license") or "").strip(),
                "medallion_no": (d.get("medallion_no") or "").strip(),
                "phone": _format_phone_display(phone_raw),
                "is_active": is_active,
                "role_pill": role_pill,
                "drawer_url": drawer_url,
            }
        )

    # Format Insurance Policies (strictly non-finance link for insurance_ops-only users)
    policies: list[dict] = []
    if can_search_policies:
        for p in payload.get("policies") or []:
            pol_no = (p.get("policy_number") or "").strip()
            if not pol_no:
                continue
            kind = (p.get("kind") or "LIABILITY").upper()
            med_no = (p.get("medallion_no") or "").strip().upper()
            drawer_url = ""
            if med_no:
                drawer_url = reverse("entity_medallion_drawer", args=[med_no])
                target_url = drawer_url
            elif can_insurance_finance:
                tab = "wc" if kind == "WC" else "liability"
                target_url = f"{reverse('insurance:finance_dashboard')}?{urlencode({'tab': tab, 'q': pol_no})}"
            else:
                target_url = f"{reverse('insurance:ops_dashboard')}?{urlencode({'q': pol_no})}"

            policies.append(
                {
                    "kind": kind,
                    "kind_label": "Workers' Comp" if kind == "WC" else "Liability",
                    "policy_number": pol_no,
                    "derived_policy": (p.get("derived_policy") or "").strip(),
                    "medallion_no": med_no,
                    "insured_name": (p.get("insured_name") or "").strip(),
                    "status": (p.get("status") or "").strip(),
                    "is_active": bool(p.get("is_active")),
                    "drawer_url": drawer_url,
                    "target_url": target_url,
                }
            )

    # Format CRM Leads & Contacts
    crm_items: list[dict] = []
    if can_search_crm:
        for c in payload.get("crm") or []:
            kind = (c.get("kind") or "LEAD").upper()
            display_name = (c.get("display_name") or "").strip() or (c.get("hack_license") or "").strip() or _format_phone_display(c.get("phone"))
            hack = (c.get("hack_license") or "").strip()
            phone_disp = _format_phone_display(c.get("phone"))
            q_val = hack or phone_disp or display_name
            if kind == "LEAD":
                target_url = f"{reverse('crm:lead_list')}?{urlencode({'q': q_val})}"
            else:
                target_url = f"{reverse('crm:dashboard')}?{urlencode({'tab': 'contacts', 'q': q_val})}"
            pos_driver_id = c.get("pos_driver_id")
            driver_drawer_url = (
                reverse("entity_driver_drawer", args=[pos_driver_id])
                if pos_driver_id is not None
                else ""
            )
            crm_items.append(
                {
                    "kind": kind,
                    "kind_label": "Lead" if kind == "LEAD" else "Contact",
                    "display_name": display_name,
                    "phone": phone_disp,
                    "hack_license": hack,
                    "status": (c.get("status") or "").strip(),
                    "source": (c.get("source") or "").strip(),
                    "target_url": target_url,
                    "driver_drawer_url": driver_drawer_url,
                }
            )

    total_count = len(medallions) + len(drivers) + len(policies) + len(crm_items)
    return {
        "query": raw,
        "too_short": False,
        "medallions": medallions,
        "drivers": drivers,
        "policies": policies,
        "crm": crm_items,
        "total_count": total_count,
        "can_search_policies": can_search_policies,
        "can_search_crm": can_search_crm,
    }
