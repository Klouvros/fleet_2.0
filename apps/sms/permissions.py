from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.permissions import (
    can_edit_module,
    is_admin_user,
    require_module_access,
)


def user_is_sms_admin(user) -> bool:
    """Return True if user is an active STAFF Admin/superuser with EDIT access on sms."""
    return bool(is_admin_user(user) and can_edit_module(user, "sms"))


def user_can_write_sms(user) -> bool:
    """Return True if user has EDIT access on sms."""
    return can_edit_module(user, "sms")


def sms_write_required(view_func):
    """Enforce sms module EDIT access (NONE or READ_ONLY -> 403)."""
    return require_module_access("sms", require_edit=True)(view_func)


def sms_admin_required(view_func):
    """Enforce Admin-only + EDIT access on SMS schedule/admin controls."""

    @require_module_access("sms", require_edit=True)
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_sms_admin(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped
