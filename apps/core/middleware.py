from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect, render

from apps.core.models import User
from apps.core.modules import is_garage_only_user, is_lead_setter_only_user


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
