"""
Lightweight O(1) cache-version invalidation receivers on model save/delete.

Ensures direct ORM mutations (Admin, management commands, views, and tests)
never serve stale cached snapshots or `/ops/` scorecards, while explicit
`invalidate_*_cache()` calls in bulk importers/views handle `bulk_create`/`update`.
"""

from __future__ import annotations

from django.db.models.signals import post_delete, post_save

from apps.core.cache_utils import (
    invalidate_crm_cache,
    invalidate_csuite_cache,
    invalidate_insurance_cache,
    invalidate_ops_dashboard_cache,
    invalidate_tif_cache,
)

_OPS_SCORECARD_APPS = frozenset(
    {
        "contracts",
        "driver_audit",
        "savings",
        "hack_ups",
        "balances",
        "check_ins",
        "driver_requests",
        "sms",
    }
)


def _invalidate_on_model_change(sender, **kwargs) -> None:
    meta = getattr(sender, "_meta", None)
    if meta is None:
        return
    app_label = meta.app_label
    model_name = meta.model_name
    if app_label == "core":
        if model_name == "tenantconfig":
            from apps.core.models import TenantConfig

            TenantConfig.clear_cache()
        elif model_name == "opsmodulesettings":
            from apps.core.models import OpsModuleSettings

            OpsModuleSettings.clear_cache()
        elif model_name == "dashboardsettings":
            from django.core.cache import cache
            from apps.core.models import DASHBOARD_SETTINGS_CACHE_KEY

            cache.delete(DASHBOARD_SETTINGS_CACHE_KEY)
            invalidate_ops_dashboard_cache()
        return
    if app_label == "csuite":
        if model_name in ("csuitereportemailconfig", "csuitereportemaillog"):
            return
        invalidate_csuite_cache()
    elif app_label == "insurance":
        invalidate_insurance_cache()
    elif app_label == "tif":
        if model_name == "tifsettings":
            from apps.tif.models import TifSettings

            TifSettings.clear_cache()
        invalidate_tif_cache()
    elif app_label == "crm":
        invalidate_crm_cache()
    elif app_label == "contracts":
        invalidate_csuite_cache()
    elif app_label in _OPS_SCORECARD_APPS:
        invalidate_ops_dashboard_cache()


def register_cache_invalidation_signals() -> None:
    post_save.connect(
        _invalidate_on_model_change,
        dispatch_uid="fleet2_cache_inv_post_save",
    )
    post_delete.connect(
        _invalidate_on_model_change,
        dispatch_uid="fleet2_cache_inv_post_delete",
    )
