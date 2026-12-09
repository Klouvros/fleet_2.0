from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User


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
        return self.get_response(request)
