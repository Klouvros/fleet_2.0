from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User

CONTRACT_ADMIN_GROUP = "Admin"
CONTRACT_WRITE_GROUPS = ("Admin", "Operations")


def user_is_contract_admin(user) -> bool:
    """Return True if user is a superuser or belongs to the Admin group."""
    if not getattr(user, "is_authenticated", False):
        return False
    if user.user_type != User.UserType.STAFF:
        return False
    return bool(user.is_superuser or user.groups.filter(name=CONTRACT_ADMIN_GROUP).exists())


def user_can_write_contracts(user) -> bool:
    """Return True if user belongs to Admin or Operations (or is superuser)."""
    if not getattr(user, "is_authenticated", False):
        return False
    if user.user_type != User.UserType.STAFF:
        return False
    return bool(
        user.is_superuser
        or user.groups.filter(name__in=CONTRACT_WRITE_GROUPS).exists()
    )


def contracts_write_required(view_func):
    """Enforce Admin or Operations write access on contract mutation views."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_can_write_contracts(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped


def contracts_admin_required(view_func):
    """Enforce strictly Admin group (or superuser) access on destructive contract actions."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_is_contract_admin(request.user):
            return render(request, "403.html", status=403)
        return view_func(request, *args, **kwargs)

    return _wrapped
