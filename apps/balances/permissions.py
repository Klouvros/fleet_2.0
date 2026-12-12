from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User
from apps.core.modules import ADMIN_GROUP_NAME, has_module_access, is_admin_user

BALANCES_WRITE_GROUPS = (ADMIN_GROUP_NAME, "Operations")


def user_is_balances_admin(user) -> bool:
    """Return True if user is an active STAFF Admin or superuser."""
    return is_admin_user(user)


def user_can_write_balances(user) -> bool:
    """Return True if user has balances module access and belongs to Admin or Operations."""
    if not has_module_access(user, "balances"):
        return False
    if is_admin_user(user):
        return True
    return bool(
        user.user_type == User.UserType.STAFF
        and user.groups.filter(name__in=BALANCES_WRITE_GROUPS).exists()
    )


def balances_write_required(view_func):
    """Enforce balances module access PLUS Admin/Operations write role (Read-Only -> 403)."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_can_write_balances(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped


def balances_admin_required(view_func):
    """Enforce Admin-only access on destructive Driver Balances actions (sheet delete)."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_balances_admin(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped
