from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User
from apps.core.modules import ADMIN_GROUP_NAME, has_module_access, is_admin_user


def user_is_ops_admin(user) -> bool:
    """Return True if user is an active STAFF user in the Admin group or a superuser."""
    return is_admin_user(user)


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


def require_module_access(module_key: str):
    """View decorator enforcing active STAFF access plus per-module access control."""

    def _decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(
                    request.get_full_path(),
                    login_url=settings.LOGIN_URL,
                )
            if not request.user.is_active or request.user.user_type != User.UserType.STAFF:
                return render(request, "403.html", status=403)
            if not has_module_access(request.user, module_key):
                return render(
                    request,
                    "403.html",
                    {
                        "denied_reason": (
                            "You do not have access to this module. "
                            "Contact an Admin to request access."
                        )
                    },
                    status=403,
                )
            return view_func(request, *args, **kwargs)

        return _wrapped

    return _decorator


class StaffRequiredMixin:
    """CBV mixin enforcing authenticated STAFF access as defense-in-depth."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not request.user.is_active or request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        return super().dispatch(request, *args, **kwargs)


__all__ = [
    "ADMIN_GROUP_NAME",
    "StaffRequiredMixin",
    "admin_required",
    "require_module_access",
    "staff_required",
    "user_is_ops_admin",
]
