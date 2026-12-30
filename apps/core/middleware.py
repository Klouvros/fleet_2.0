from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.core.models import User
from apps.core.modules import is_garage_only_user, is_lead_setter_only_user
from apps.core.security import user_has_confirmed_totp, user_requires_mfa


class OpsStaffAccessMiddleware:
    """Enforce that every /ops/ route requires an authenticated STAFF user."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/ops" or request.path.startswith("/ops/"):
            if not request.user.is_authenticated:
                return redirect_to_login(
                    request.get_full_path(),
                    login_url=settings.LOGIN_URL,
                )
            if request.user.user_type != User.UserType.STAFF:
                return render(request, "403.html", status=403)
            if is_garage_only_user(request.user):
                if request.path in ("/ops", "/ops/"):
                    return redirect("/ops/garage-check-in/")
                if not request.path.startswith("/ops/garage-check-in/"):
                    return render(
                        request,
                        "403.html",
                        {"denied_reason": "This account is locked to Garage Check-In only."},
                        status=403,
                    )
            if is_lead_setter_only_user(request.user):
                if request.path in ("/ops", "/ops/"):
                    return redirect("/ops/crm/leads/queue/")
                if not (
                    request.path.startswith("/ops/crm/leads/queue/")
                    or request.path.startswith("/ops/account/password/")
                ):
                    return render(
                        request,
                        "403.html",
                        {"denied_reason": "This account is restricted to the Leasing Lead Queue only."},
                        status=403,
                    )
        return self.get_response(request)


class PrivilegedMfaEnforcementMiddleware:
    """
    Enforce TOTP MFA (django-otp) for privileged Fleet 2.0 accounts (Admin, Superuser,
    Finance Gate, /admin/) and any staff user who voluntarily opted in to TOTP.

    - Zero extra SQL queries on anonymous endpoints (/healthz/, /sw.js, /manifest.webmanifest, /apply/).
    - Zero friction for non-privileged staff and sandboxed kiosk / lead-setter accounts without TOTP.
    - Respects HTMX requests by returning HX-Redirect instead of injecting full HTML into fragments.
    """

    MFA_EXEMPT_PREFIXES = (
        "/ops/account/mfa/",
        "/admin/login/",
        "/admin/logout/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not getattr(settings, "FLEET2_ENFORCE_PRIVILEGED_MFA", False):
            return self.get_response(request)

        path = request.path
        is_ops_path = path == "/ops" or path.startswith("/ops/")
        is_admin_path = path == "/admin" or path.startswith("/admin/")
        if not (is_ops_path or is_admin_path):
            return self.get_response(request)

        if any(path.startswith(prefix) for prefix in self.MFA_EXEMPT_PREFIXES):
            return self.get_response(request)

        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return self.get_response(request)

        # Already OTP-verified in the current 7-day session
        if getattr(user, "is_verified", lambda: False)():
            return self.get_response(request)

        has_confirmed = user_has_confirmed_totp(user)
        requires_mfa = user_requires_mfa(user) or is_admin_path

        if has_confirmed:
            target_base = reverse("account_mfa_verify")
        elif requires_mfa:
            target_base = reverse("account_mfa_setup")
        else:
            return self.get_response(request)

        next_param = quote(request.get_full_path(), safe="/?=&")
        target_url = f"{target_base}?next={next_param}"
        if request.headers.get("HX-Request") == "true":
            resp = HttpResponse(status=403)
            resp["HX-Redirect"] = target_url
            return resp
        return redirect(target_url)
