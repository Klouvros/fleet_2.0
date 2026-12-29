"""Tests for the Mobile PWA Shell, 7-day bounded sessions, autofill login, and RBAC mobile nav."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.urls import reverse

from apps.core.models import StaffModuleAccess, User
from apps.core.modules import ACCESS_EDIT, ACCESS_READ_ONLY

pytestmark = pytest.mark.django_db


def _make_staff(
    username: str,
    *,
    is_superuser: bool = False,
    has_finance_access: bool = False,
    modules: dict[str, str] | None = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@qmltaxi.example",
        password="TestPassword123!",
        user_type=User.UserType.STAFF,
        is_superuser=is_superuser,
        is_staff=is_superuser,
        has_finance_access=has_finance_access,
    )
    for mod_key, level in (modules or {}).items():
        StaffModuleAccess.objects.create(
            user=user,
            module_key=mod_key,
            access_level=level,
        )
    return user


# ============================================================================
# 1. Installable PWA Shell: /manifest.webmanifest & /sw.js (0 SQL queries)
# ============================================================================


def test_pwa_manifest_endpoint_zero_queries_and_icons_exist(
    client, django_assert_num_queries
):
    with django_assert_num_queries(0):
        resp = client.get("/manifest.webmanifest")

    assert resp.status_code == 200
    assert "application/manifest+json" in resp["Content-Type"]
    data = resp.json()
    assert data["name"] == "Fleet 2.0"
    assert data["short_name"] == "Fleet 2.0"
    assert data["display"] == "standalone"
    assert data["start_url"] == "/ops/"
    assert data["scope"] == "/"
    assert data["theme_color"] == "#0f172a"

    icons = data["icons"]
    sizes = {item["sizes"] for item in icons}
    assert {"192x192", "512x512"}.issubset(sizes)

    static_icons_dir = Path(django_settings.BASE_DIR) / "static" / "icons"
    for fname in ("icon-192.png", "icon-512.png", "apple-touch-icon.png"):
        icon_file = static_icons_dir / fname
        assert icon_file.exists(), f"Missing generated PWA icon: {icon_file}"
        assert icon_file.stat().st_size > 1000


def test_pwa_service_worker_zero_queries_and_strict_no_cache_policy(
    client, django_assert_num_queries
):
    with django_assert_num_queries(0):
        resp = client.get("/sw.js")

    assert resp.status_code == 200
    assert "application/javascript" in resp["Content-Type"]
    assert resp["Service-Worker-Allowed"] == "/"
    assert "no-cache" in resp["Cache-Control"]

    body = resp.content.decode("utf-8")
    # Early return for non-GET and HTML navigations (never wrapped in respondWith)
    assert 'req.method !== "GET" || req.mode === "navigate"' in body
    # Strict bypass for authenticated / API routes
    for sensitive_prefix in ("/ops", "/api", "/accounts", "/login", "/logout", "/admin"):
        assert f'path.startsWith("{sensitive_prefix}")' in body
    # Only static manifest + icon assets are eligible for caching
    assert 'path === "/manifest.webmanifest"' in body
    assert 'path.startsWith("/static/icons/")' in body


# ============================================================================
# 2. Bounded 7-Day Session Settings & Mobile Autofill Login
# ============================================================================


def test_bounded_7_day_session_settings():
    assert django_settings.SESSION_COOKIE_AGE == 604800
    assert django_settings.SESSION_EXPIRE_AT_BROWSER_CLOSE is False
    assert django_settings.SESSION_SAVE_EVERY_REQUEST is False
    assert django_settings.SESSION_COOKIE_HTTPONLY is True
    assert django_settings.SESSION_COOKIE_SAMESITE == "Lax"


def test_login_page_mobile_autofill_and_pwa_meta(client):
    resp = client.get(reverse("login"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'autocomplete="username"' in html
    assert 'autocomplete="current-password"' in html
    assert "text-base" in html
    assert "viewport-fit=cover" in html
    assert 'name="apple-mobile-web-app-status-bar-style" content="default"' in html
    assert 'rel="manifest"' in html
    assert "apple-touch-icon.png" in html


# ============================================================================
# 3. Dynamic mobile_quick_nav RBAC, Finance Gate & Sandboxed Role Isolation
# ============================================================================


def test_mobile_pwa_shell_and_bottom_bar_for_superuser_and_finance_exec(
    client, seeded_pos_mirror
):
    exec_user = _make_staff(
        "pwa_fin_exec",
        has_finance_access=True,
        modules={"csuite": ACCESS_EDIT, "after_hours": ACCESS_READ_ONLY, "crm": ACCESS_EDIT},
    )
    client.force_login(exec_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    # PWA shell meta tags + SW registration + safe iOS status bar
    assert "viewport-fit=cover" in html
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html
    assert 'name="apple-mobile-web-app-status-bar-style" content="default"' in html
    assert "/manifest.webmanifest" in html
    assert "serviceWorker.register" in html

    # Mobile search trigger + bottom bar with C-Suite & After-Hrs (priority slots 3-4)
    assert 'id="mobile-omni-search-trigger"' in html
    assert 'id="mobile-bottom-nav"' in html
    assert 'data-mobile-nav-module="csuite"' in html
    assert 'data-mobile-nav-module="after_hours"' in html
    assert "C-Suite" in html

    # Logout remains a CSRF-protected POST form
    assert 'action="/logout/"' in html
    assert 'method="post"' in html


def test_mobile_quick_nav_for_non_finance_ops_staff_never_exposes_finance(
    client, seeded_pos_mirror
):
    ops_user = _make_staff(
        "pwa_parts_insp_staff",
        has_finance_access=False,
        modules={
            "parts_audit": ACCESS_EDIT,
            "inspections": ACCESS_READ_ONLY,
            # Stale finance row must STILL be blocked by the hard Finance Gate
            "csuite": ACCESS_READ_ONLY,
        },
    )
    client.force_login(ops_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert 'id="mobile-bottom-nav"' in html
    assert 'id="mobile-omni-search-trigger"' in html
    assert 'data-mobile-nav-module="parts_audit"' in html
    assert 'data-mobile-nav-module="inspections"' in html
    assert 'data-mobile-nav-module="csuite"' not in html
    assert "data-finance-nav=" not in html
    assert "/ops/finance/csuite/" not in html


def test_mobile_quick_nav_fallback_for_non_priority_modules(client, seeded_pos_mirror):
    contracts_user = _make_staff(
        "pwa_contracts_savings",
        has_finance_access=False,
        modules={"contracts": ACCESS_EDIT, "savings": ACCESS_READ_ONLY},
    )
    client.force_login(contracts_user)
    resp = client.get(reverse("ops_dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert 'id="mobile-bottom-nav"' in html
    assert 'data-mobile-nav-module="contracts"' in html
    assert 'data-mobile-nav-module="savings"' in html


def test_sandboxed_roles_and_zero_module_staff_stay_strictly_jailed(
    client, seeded_pos_mirror
):
    # 1. Lead Setter Only (crm_leads_setter)
    setter = _make_staff("pwa_lead_setter", modules={"crm_leads_setter": ACCESS_EDIT})
    client.force_login(setter)
    q_resp = client.get(reverse("crm:lead_queue"))
    assert q_resp.status_code == 200
    q_html = q_resp.content.decode("utf-8")
    assert "omni-search-trigger" not in q_html
    assert "mobile-omni-search-trigger" not in q_html
    assert "mobile-bottom-nav" not in q_html
    assert client.get(reverse("global_omni_search") + "?q=1A32").status_code == 403
    assert (
        client.get(reverse("entity_medallion_drawer", kwargs={"medallion_no": "1A32"})).status_code
        == 403
    )

    # 2. Garage Check-In Kiosk Only (garage_check_in)
    garage = _make_staff("pwa_garage_kiosk", modules={"garage_check_in": ACCESS_EDIT})
    client.force_login(garage)
    g_resp = client.get(reverse("garage_check_in:dashboard"))
    assert g_resp.status_code == 200
    g_html = g_resp.content.decode("utf-8")
    assert "omni-search-trigger" not in g_html
    assert "mobile-omni-search-trigger" not in g_html
    assert "mobile-bottom-nav" not in g_html
    # base_kiosk.html stays untouched (no PWA SW registration injected into kiosk)
    assert "serviceWorker.register" not in g_html
    assert client.get(reverse("global_omni_search") + "?q=1A32").status_code == 403
    assert (
        client.get(reverse("entity_medallion_drawer", kwargs={"medallion_no": "1A32"})).status_code
        == 403
    )

    # 3. Zero-module active staff user
    zero_mod = _make_staff("pwa_zero_mod", modules={})
    client.force_login(zero_mod)
    z_resp = client.get(reverse("ops_dashboard"))
    assert z_resp.status_code == 200
    z_html = z_resp.content.decode("utf-8")
    assert "omni-search-trigger" not in z_html
    assert "mobile-omni-search-trigger" not in z_html
    assert "mobile-bottom-nav" not in z_html
    assert client.get(reverse("global_omni_search") + "?q=1A32").status_code == 403


# ============================================================================
# 4. Query Ceiling Verification (Cold-Cache <= 10 SQL Queries)
# ============================================================================


def test_mobile_pwa_shell_preserves_cold_cache_query_ceilings(
    client, seeded_pos_mirror, django_assert_max_num_queries
):
    ops_user = _make_staff(
        "pwa_perf_ops",
        modules={"inspections": ACCESS_READ_ONLY, "parts_audit": ACCESS_READ_ONLY},
    )
    client.force_login(ops_user)

    cache.clear()
    with django_assert_max_num_queries(10):
        resp_ops = client.get(reverse("ops_dashboard"))
    assert resp_ops.status_code == 200

    cache.clear()
    with django_assert_max_num_queries(10):
        resp_insp = client.get(reverse("inspections:dashboard"))
    assert resp_insp.status_code == 200
