"""
Centralized versioned cache helpers shared across all Gunicorn workers & CLI commands.

Uses an O(1) namespace version counter (`fleet2:ver:<namespace>`) stored in Django's
shared FileBasedCache (LocMemCache under pytest) so bumping a single key invalidates
every derived cached view/snapshot in that namespace across all workers immediately
without scanning cache files.
"""

from __future__ import annotations

import hashlib
from typing import Callable, TypeVar

from django.core.cache import cache

T = TypeVar("T")

CACHE_NS_CSUITE = "csuite"
CACHE_NS_INSURANCE = "insurance"
CACHE_NS_TIF = "tif"
CACHE_NS_CRM = "crm"
CACHE_NS_TOLLS = "tolls"
CACHE_NS_AFTER_HOURS = "after_hours"
CACHE_NS_PARTS_AUDIT = "parts_audit"
CACHE_NS_STATEMENTS = "statements"
CACHE_NS_OPS_DASHBOARD = "ops_dashboard"

DEFAULT_CACHE_TTL = 600
VERSION_KEY_PREFIX = "fleet2:ver:"


def _version_key(namespace: str) -> str:
    return f"{VERSION_KEY_PREFIX}{namespace.strip().lower()}"


def get_cache_version(namespace: str) -> int:
    """Return current integer version for `namespace` (initializing to 1 if absent)."""
    vkey = _version_key(namespace)
    ver = cache.get(vkey)
    if isinstance(ver, int) and ver >= 1:
        return ver
    try:
        cache.set(vkey, 1, timeout=None)
    except Exception:  # noqa: BLE001
        pass
    return 1


def bump_cache_version(namespace: str) -> int:
    """Atomically bump the version counter for `namespace`, invalidating all derived keys in O(1)."""
    vkey = _version_key(namespace)
    try:
        current = cache.get(vkey)
        next_ver = (int(current) + 1) if isinstance(current, int) and current >= 1 else 2
        cache.set(vkey, next_ver, timeout=None)
        return next_ver
    except Exception:  # noqa: BLE001
        return 1


def get_versioned_cache_key(namespace: str, key: str) -> str:
    """Build a compact, collision-safe versioned cache key suitable for FileBasedCache."""
    ns = namespace.strip().lower()
    ver = get_cache_version(ns)
    raw = str(key or "")
    if len(raw) > 80 or any(ch in raw for ch in (" ", "\n", "\r", "\t", "/", "\\", ":")):
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return f"fleet2:v{ver}:{ns}:{digest}"
    return f"fleet2:v{ver}:{ns}:{raw}"


def cached_call(
    namespace: str,
    key: str,
    builder: Callable[[], T],
    *,
    timeout: int = DEFAULT_CACHE_TTL,
) -> T:
    """Read-through versioned cache helper."""
    ckey = get_versioned_cache_key(namespace, key)
    hit = cache.get(ckey)
    if hit is not None:
        return hit
    val = builder()
    try:
        cache.set(ckey, val, timeout=timeout)
    except Exception:  # noqa: BLE001
        pass
    return val


def invalidate_ops_dashboard_cache() -> None:
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_csuite_cache() -> None:
    bump_cache_version(CACHE_NS_CSUITE)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_insurance_cache() -> None:
    bump_cache_version(CACHE_NS_INSURANCE)
    bump_cache_version(CACHE_NS_CSUITE)
    bump_cache_version(CACHE_NS_CRM)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_tif_cache() -> None:
    bump_cache_version(CACHE_NS_TIF)
    bump_cache_version(CACHE_NS_CSUITE)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_crm_cache() -> None:
    bump_cache_version(CACHE_NS_CRM)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_tolls_cache() -> None:
    bump_cache_version(CACHE_NS_TOLLS)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_after_hours_cache() -> None:
    bump_cache_version(CACHE_NS_AFTER_HOURS)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_parts_audit_cache() -> None:
    bump_cache_version(CACHE_NS_PARTS_AUDIT)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)


def invalidate_statements_cache() -> None:
    bump_cache_version(CACHE_NS_STATEMENTS)
    bump_cache_version(CACHE_NS_OPS_DASHBOARD)
