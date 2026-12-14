from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.permissions import (
    can_edit_module,
    is_admin_user,
    require_module_access,
)


def user_is_tif_admin(user) -> bool:
    """
    Return True if user is an active STAFF Admin/superuser with Finance Gate
    AND EDIT access on tif.
    """
    return bool(is_admin_user(user) and can_edit_module(user, "tif"))


def user_can_write_tif(user) -> bool:
    """Return True if user has Finance Gate + EDIT access on tif."""
    return can_edit_module(user, "tif")


def tif_write_required(view_func):
    """Enforce Finance Gate + tif module EDIT access (NONE or READ_ONLY -> 403)."""
    return require_module_access("tif", require_edit=True)(view_func)


def tif_admin_required(view_func):
    """Enforce Admin + Finance Gate + tif EDIT access on destructive/override TIF actions."""

    @require_module_access("tif", require_edit=True)
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_tif_admin(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped
