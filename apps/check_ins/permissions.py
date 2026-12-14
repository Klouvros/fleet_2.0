from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.permissions import (
    can_edit_module,
    is_admin_user,
    require_module_access,
)


def user_is_check_ins_admin(user) -> bool:
    """Return True if user is an active STAFF Admin/superuser with EDIT access on check_ins."""
    return bool(is_admin_user(user) and can_edit_module(user, "check_ins"))


def user_can_write_check_ins(user) -> bool:
    """Return True if user has EDIT access on check_ins."""
    return can_edit_module(user, "check_ins")


def check_ins_write_required(view_func):
    """Enforce check_ins module EDIT access (NONE or READ_ONLY -> 403)."""
    return require_module_access("check_ins", require_edit=True)(view_func)


def check_ins_admin_required(view_func):
    """Enforce Admin-only + EDIT access on destructive Check-In actions."""

    @require_module_access("check_ins", require_edit=True)
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_check_ins_admin(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped
