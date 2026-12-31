"""
Centralized 6-theme WCAG-AA registry and strict cookie/mode resolution for Fleet 2.0.

Zero database queries: all lookups operate strictly on static allowlists and the
already-cached `TenantConfig.default_theme` value.
"""

from __future__ import annotations

from typing import Any

DEFAULT_THEME_KEY = "fleet_blue"
DEFAULT_MODE = "light"

THEME_COOKIE_NAME = "fleet2_theme"
MODE_COOKIE_NAME = "fleet2_mode"

VALID_MODES: frozenset[str] = frozenset({"light", "dark", "system"})

# Auth / onboarding / printable card routes that must ALWAYS inherit TenantConfig.default_theme
# in high-contrast light mode so stale user cookies never break public/auth branding or QR scans.
ORG_DEFAULT_LOCKED_PREFIXES: tuple[str, ...] = (
    "/login",
    "/apply",
    "/ops/account/mfa/setup",
    "/ops/account/mfa/verify",
    "/ops/crm/leads/qr-card",
)

THEMES: tuple[dict[str, str], ...] = (
    {
        "key": "fleet_blue",
        "label": "Fleet Blue",
        "description": "Default QML indigo & slate console",
        "swatch_hex": "#4338ca",
        "sidebar_hex": "#0f172a",
        "meta_theme_color_light": "#0f172a",
        "meta_theme_color_dark": "#090d16",
        "pdf_accent_hex": "#0F172A",
    },
    {
        "key": "nyc_taxi",
        "label": "NYC Taxi",
        "description": "Charcoal & warm medallion amber",
        "swatch_hex": "#d97706",
        "sidebar_hex": "#1c1917",
        "meta_theme_color_light": "#1c1917",
        "meta_theme_color_dark": "#0c0a09",
        "pdf_accent_hex": "#92400E",
    },
    {
        "key": "emerald_ops",
        "label": "Emerald Ops",
        "description": "Forest slate & dispatch emerald",
        "swatch_hex": "#059669",
        "sidebar_hex": "#062c22",
        "meta_theme_color_light": "#062c22",
        "meta_theme_color_dark": "#041b15",
        "pdf_accent_hex": "#065F46",
    },
    {
        "key": "steel_slate",
        "label": "Steel Slate",
        "description": "Executive monochrome steel & zinc",
        "swatch_hex": "#3f3f46",
        "sidebar_hex": "#18181b",
        "meta_theme_color_light": "#18181b",
        "meta_theme_color_dark": "#09090b",
        "pdf_accent_hex": "#27272A",
    },
    {
        "key": "crimson_dispatch",
        "label": "Crimson Dispatch",
        "description": "Charcoal & deep burgundy crimson",
        "swatch_hex": "#be123c",
        "sidebar_hex": "#290d14",
        "meta_theme_color_light": "#290d14",
        "meta_theme_color_dark": "#16070b",
        "pdf_accent_hex": "#881337",
    },
    {
        "key": "ocean_teal",
        "label": "Ocean Teal",
        "description": "Deep slate & maritime teal",
        "swatch_hex": "#0f766e",
        "sidebar_hex": "#0d2b2e",
        "meta_theme_color_light": "#0d2b2e",
        "meta_theme_color_dark": "#07181a",
        "pdf_accent_hex": "#115E59",
    },
)

THEME_BY_KEY: dict[str, dict[str, str]] = {t["key"]: t for t in THEMES}
THEME_KEYS: frozenset[str] = frozenset(THEME_BY_KEY.keys())
THEME_CHOICES: list[tuple[str, str]] = [(t["key"], t["label"]) for t in THEMES]


def normalize_theme_key(raw: str | None, *, fallback: str = DEFAULT_THEME_KEY) -> str:
    """Strictly validate a theme key against THEME_KEYS; never echo raw input."""
    safe_fallback = fallback if fallback in THEME_KEYS else DEFAULT_THEME_KEY
    candidate = (raw or "").strip().lower()
    if candidate in THEME_KEYS:
        return candidate
    return safe_fallback


def normalize_mode(raw: str | None, *, fallback: str = DEFAULT_MODE) -> str:
    """Strictly validate a color mode against {'light', 'dark', 'system'}."""
    safe_fallback = fallback if fallback in VALID_MODES else DEFAULT_MODE
    candidate = (raw or "").strip().lower()
    if candidate in VALID_MODES:
        return candidate
    return safe_fallback


def get_theme_spec(key: str | None) -> dict[str, str]:
    """Return the validated theme dictionary for a key (defaults to fleet_blue)."""
    return THEME_BY_KEY[normalize_theme_key(key)]


def is_org_default_locked_request(request) -> bool:
    """
    Return True when the request must ignore personal theme/mode cookies and render
    strictly in TenantConfig.default_theme + high-contrast light mode.
    """
    if request is None:
        return True
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return True
    path = getattr(request, "path", "") or ""
    return any(path == p or path.startswith(p + "/") for p in ORG_DEFAULT_LOCKED_PREFIXES)


def resolve_request_theme(
    request,
    *,
    org_default_theme: str | None,
    force_org_default: bool = False,
) -> dict[str, Any]:
    """
    Resolve active theme, mode, meta theme-color, and switcher metadata for SSR.
    All returned values are strictly allowlisted constants (safe for HTML attributes).
    """
    safe_org_theme = normalize_theme_key(org_default_theme, fallback=DEFAULT_THEME_KEY)
    org_spec = THEME_BY_KEY[safe_org_theme]
    locked = force_org_default or is_org_default_locked_request(request)

    if locked:
        active_theme = safe_org_theme
        active_mode = DEFAULT_MODE
        using_org_default = True
    else:
        cookies = getattr(request, "COOKIES", {}) or {}
        raw_theme_cookie = cookies.get(THEME_COOKIE_NAME)
        raw_mode_cookie = cookies.get(MODE_COOKIE_NAME)
        normalized_cookie_theme = (raw_theme_cookie or "").strip().lower()
        if normalized_cookie_theme in THEME_KEYS:
            active_theme = normalized_cookie_theme
            using_org_default = False
        else:
            active_theme = safe_org_theme
            using_org_default = True
        active_mode = normalize_mode(raw_mode_cookie, fallback=DEFAULT_MODE)

    active_spec = THEME_BY_KEY[active_theme]
    resolved_mode = "dark" if active_mode == "dark" else "light"
    meta_theme_color = (
        active_spec["meta_theme_color_dark"]
        if resolved_mode == "dark"
        else active_spec["meta_theme_color_light"]
    )
    meta_colors_map = {
        t["key"]: [t["meta_theme_color_light"], t["meta_theme_color_dark"]]
        for t in THEMES
    }

    return {
        "active_theme": active_theme,
        "active_theme_label": active_spec["label"],
        "active_theme_swatch": active_spec["swatch_hex"],
        "active_mode": active_mode,
        "resolved_mode": resolved_mode,
        "org_default_theme": safe_org_theme,
        "org_default_label": org_spec["label"],
        "org_meta_theme_color": org_spec["meta_theme_color_light"],
        "using_org_default": using_org_default,
        "is_locked_light": locked,
        "meta_theme_color": meta_theme_color,
        "meta_colors_map": meta_colors_map,
        "themes": THEMES,
    }
