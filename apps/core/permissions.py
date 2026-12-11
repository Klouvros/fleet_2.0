from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User

ADMIN_GROUP_NAME = "Admin"


def user_is_ops_admin(user) -> bool:
    """Return True if user is an active STAFF user in the Admin group or a superuser."""
    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    if user.user_type != User.UserType.STAFF:
        return False
    return bool(user.is_superuser or user.groups.filter(name=ADMIN_GROUP_NAME).exists())


def staff_required(view_func):
    """View decorator enforcing authenticated STAFF access as defense-in-depth."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not request.user.is_active or request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped


def admin_required(view_func):
    """View decorator enforcing active STAFF Admin/superuser access."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_ops_admin(request.user):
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
