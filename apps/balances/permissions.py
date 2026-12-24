from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.permissions import (
    can_edit_module,
    is_admin_user,
    require_module_access,
)


def user_is_balances_admin(user) -> bool:
    """Return True if user is an active STAFF Admin/superuser with EDIT access on balances."""
    return bool(is_admin_user(user) and can_edit_module(user, "balances"))


def user_can_write_balances(user) -> bool:
    """Return True if user has EDIT access on balances."""
    return can_edit_module(user, "balances")


def user_can_send_balance_sms(user) -> bool:
    """Return True if user has EDIT access on BOTH balances and sms modules."""
    return bool(can_edit_module(user, "balances") and can_edit_module(user, "sms"))


def balances_write_required(view_func):
    """Enforce balances module EDIT access (NONE or READ_ONLY -> 403)."""
    return require_module_access("balances", require_edit=True)(view_func)


def balances_sms_required(view_func):
    """Enforce EDIT access on BOTH balances and sms modules (strictest RBAC)."""

    @require_module_access("balances", require_edit=True)
    @require_module_access("sms", require_edit=True)
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        return view_func(request, *args, **kwargs)

    return _wrapped


def balances_admin_required(view_func):
    """Enforce Admin-only + EDIT access on destructive/config Driver Balances actions."""

    @require_module_access("balances", require_edit=True)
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
