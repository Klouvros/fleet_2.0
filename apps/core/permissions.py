from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User


def staff_required(view_func):
    """View decorator enforcing authenticated STAFF access as defense-in-depth."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped


class StaffRequiredMixin:
    """CBV mixin enforcing authenticated STAFF access as defense-in-depth."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        return super().dispatch(request, *args, **kwargs)
