from django.db import OperationalError, ProgrammingError
from django.utils import timezone

from apps.core.models import DashboardSettings
from apps.core.modules import (
    ACCESS_READ_ONLY,
    FINANCE_CATEGORY,
    OPERATIONS_CATEGORY,
    can_manage_tif_settings,
    can_manage_toll_settings,
    get_allowed_finance_modules,
    get_allowed_modules,
    get_allowed_operations_modules,
    get_editable_modules,
    get_ordered_modules,
    is_admin_user,
    is_garage_only_user,
    is_lead_setter_only_user,
    user_can_use_global_search,
    user_has_finance_access,
)
from apps.core.time_utils import format_est_datetime
from apps.pos_mirror.models import PosSyncHeartbeat

SYNC_FRESHNESS_THRESHOLD_MINUTES = 15


def pos_sync_status(request):
    """Provide live POS sync freshness metadata to all templates."""
    default_context = {
        "pos_sync": {
            "is_fresh": False,
            "status": "stale",
            "age_minutes": None,
            "label": "Bekman's Sync Offline",
            "last_success_at": None,
            "last_success_at_est": "",
        }
    }

    try:
        heartbeat = PosSyncHeartbeat.get_primary()
    except (OperationalError, ProgrammingError):
        return default_context

    if not heartbeat or not heartbeat.last_success_at:
        return default_context

    threshold_minutes = DashboardSettings.get_cached_values().get(
        "bekmans_stale_minutes", SYNC_FRESHNESS_THRESHOLD_MINUTES
    )
    age_seconds = max(0, (timezone.now() - heartbeat.last_success_at).total_seconds())
    age_minutes = int(age_seconds // 60)
    is_fresh = (
        heartbeat.status.upper() == "OK"
        and age_seconds <= threshold_minutes * 60
    )

    if is_fresh:
        label = f"Bekman's Synced: {age_minutes}m ago"
        status = "fresh"
    else:
        label = f"Bekman's Sync Stale: {age_minutes}m ago"
        status = "stale"

    return {
        "pos_sync": {
            "is_fresh": is_fresh,
            "status": status,
            "age_minutes": age_minutes,
            "label": label,
            "last_success_at": heartbeat.last_success_at,
            "last_success_at_est": format_est_datetime(heartbeat.last_success_at),
        }
    }


def staff_access_context(request):
    """Expose centralized RBAC, Finance Gate, and per-module access flags to all templates."""
    user = getattr(request, "user", None)
    module_level = getattr(request, "module_access_level", None)
    try:
        dash_settings = DashboardSettings.get_cached_values()
    except (OperationalError, ProgrammingError):
        dash_settings = {
            "bekmans_stale_minutes": SYNC_FRESHNESS_THRESHOLD_MINUTES,
            "show_finance_scorecards": True,
            "show_operations_scorecards": True,
            "announcement_banner": "",
        }
    base_ctx = {
        "dashboard_settings": dash_settings,
        "allowed_modules": set(),
        "editable_modules": set(),
        "allowed_operations_modules": set(),
        "allowed_finance_modules": set(),
        "ops_nav_modules": [],
        "finance_nav_modules": [],
        "has_finance_access": False,
        "can_manage_tif_settings": False,
        "can_manage_toll_settings": False,
        "is_admin_staff": False,
        "is_garage_only_user": False,
        "is_lead_setter_only_user": False,
        "can_use_global_search": False,
        "current_module_access_level": module_level,
        "current_module_can_edit": bool(getattr(request, "can_edit_module", False)),
        "current_module_is_readonly": module_level == ACCESS_READ_ONLY,
    }
    if not user or not getattr(user, "is_authenticated", False):
        return base_ctx
    try:
        admin_flag = is_admin_user(user)
        finance_flag = user_has_finance_access(user)
        allowed = get_allowed_modules(user)
        editable = get_editable_modules(user)
        allowed_ops = get_allowed_operations_modules(user)
        allowed_fin = get_allowed_finance_modules(user)
        manage_tif = can_manage_tif_settings(user)
        manage_tolls = can_manage_toll_settings(user)
        garage_only_flag = is_garage_only_user(user)
        lead_setter_only_flag = is_lead_setter_only_user(user)
        global_search_flag = user_can_use_global_search(user)
        ops_nav = [
            m
            for m in get_ordered_modules(OPERATIONS_CATEGORY)
            if m["key"] in allowed_ops
            and not (m["key"] == "crm_leads_setter" and "crm" in allowed_ops)
        ]
        fin_nav = (
            [
                m
                for m in get_ordered_modules(FINANCE_CATEGORY)
                if m["key"] in allowed_fin
            ]
            if finance_flag and allowed_fin
            else []
        )
    except (OperationalError, ProgrammingError):
        return base_ctx

    base_ctx.update(
        {
            "allowed_modules": allowed,
            "editable_modules": editable,
            "allowed_operations_modules": allowed_ops,
            "allowed_finance_modules": allowed_fin,
            "ops_nav_modules": ops_nav,
            "finance_nav_modules": fin_nav,
            "has_finance_access": finance_flag,
            "can_manage_tif_settings": manage_tif,
            "can_manage_toll_settings": manage_tolls,
            "is_admin_staff": admin_flag,
            "is_garage_only_user": garage_only_flag,
            "is_lead_setter_only_user": lead_setter_only_flag,
            "can_use_global_search": global_search_flag,
        }
    )
    return base_ctx
