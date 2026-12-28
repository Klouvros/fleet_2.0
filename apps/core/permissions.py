from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User
from apps.core.modules import (
    ACCESS_EDIT,
    ACCESS_NONE,
    ACCESS_READ_ONLY,
    ADMIN_GROUP_NAME,
    FINANCE_CATEGORY,
    OPERATIONS_CATEGORY,
    can_edit_module,
    can_manage_tif_settings,
    clear_user_permission_cache,
    get_allowed_finance_modules,
    get_allowed_modules,
    get_allowed_operations_modules,
    get_editable_modules,
    get_finance_module_keys,
    get_module_access_level,
    get_operations_module_keys,
    has_module_access,
    is_admin_user,
    is_finance_module,
    user_can_use_global_search,
    user_has_finance_access,
)

SAFE_HTTP_METHODS = ("GET", "HEAD", "OPTIONS")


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


def require_superuser(view_func):
    """View decorator enforcing active STAFF Superuser access."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if (
            not request.user.is_active
            or request.user.user_type != User.UserType.STAFF
            or not request.user.is_superuser
        ):
            return render(
                request,
                "403.html",
                {
                    "denied_reason": (
                        "This action requires Superuser authorization."
                    )
                },
                status=403,
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def require_finance_access(view_func):
    """View decorator enforcing active STAFF access plus Superuser-granted Finance Gate."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not request.user.is_active or request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        if not user_has_finance_access(request.user):
            return render(
                request,
                "403.html",
                {
                    "denied_reason": (
                        "Finance Gate access is restricted. "
                        "Contact a Superuser to request authorization."
                    )
                },
                status=403,
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def require_tif_settings_access(view_func):
    """View decorator enforcing can_manage_tif_settings(request.user)."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not request.user.is_active or request.user.user_type != User.UserType.STAFF:
            return render(request, "403.html", status=403)
        if not can_manage_tif_settings(request.user):
            return render(
                request,
                "403.html",
                {
                    "denied_reason": (
                        "TIF Settings requires Finance Gate authorization and Admin Edit access."
                    )
                },
                status=403,
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def require_global_search_access(view_func):
    """
    View decorator enforcing Global Ctrl+K Omni-Search & 360° Entity Drawer access.
    Blocks unauthenticated, non-STAFF, garage-kiosk-only, lead-setter-only, and
    zero-module staff accounts with HTTP 403.
    """

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(),
                login_url=settings.LOGIN_URL,
            )
        if not user_can_use_global_search(request.user):
            return render(
                request,
                "403.html",
                {
                    "denied_reason": (
                        "Global fleet search and 360° entity drawers are not enabled for this account."
                    )
                },
                status=403,
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def require_module_access(
    module_key: str,
    *,
    require_edit: bool = False,
    allow_readonly_post: bool = False,
):
    """
    View decorator enforcing active STAFF access, Finance Gate (when applicable),
    and per-module 3-state access control (NONE / READ_ONLY / EDIT).

    - NONE -> 403
    - require_edit=True and level != EDIT -> 403
    - Centralized Write Guard: non-GET/HEAD/OPTIONS without allow_readonly_post=True
      and level != EDIT -> 403
    - Sets request.module_key, request.module_access_level, and request.can_edit_module.
    """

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

            level = get_module_access_level(request.user, module_key)
            if level == ACCESS_NONE:
                denied_reason = (
                    "Finance Gate access is required for this module. "
                    "Contact a Superuser to request authorization."
                    if is_finance_module(module_key)
                    else (
                        "You do not have access to this module. "
                        "Contact an Admin to request access."
                    )
                )
                return render(
                    request,
                    "403.html",
                    {"denied_reason": denied_reason},
                    status=403,
                )

            if require_edit and level != ACCESS_EDIT:
                return render(
                    request,
                    "403.html",
                    {
                        "denied_reason": (
                            "You have Read-Only access to this module. Changes are disabled."
                        )
                    },
                    status=403,
                )

            if (
                request.method not in SAFE_HTTP_METHODS
                and not allow_readonly_post
                and level != ACCESS_EDIT
            ):
                return render(
                    request,
                    "403.html",
                    {
                        "denied_reason": (
                            "You have Read-Only access to this module. Changes are disabled."
                        )
                    },
                    status=403,
                )

            request.module_key = module_key
            request.module_access_level = level
            request.can_edit_module = level == ACCESS_EDIT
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
    "ACCESS_EDIT",
    "ACCESS_NONE",
    "ACCESS_READ_ONLY",
    "ADMIN_GROUP_NAME",
    "FINANCE_CATEGORY",
    "OPERATIONS_CATEGORY",
    "StaffRequiredMixin",
    "admin_required",
    "can_edit_module",
    "can_manage_tif_settings",
    "clear_user_permission_cache",
    "get_allowed_finance_modules",
    "get_allowed_modules",
    "get_allowed_operations_modules",
    "get_editable_modules",
    "get_finance_module_keys",
    "get_module_access_level",
    "get_operations_module_keys",
    "has_module_access",
    "is_admin_user",
    "is_finance_module",
    "require_finance_access",
    "require_global_search_access",
    "require_module_access",
    "require_superuser",
    "require_tif_settings_access",
    "staff_required",
    "user_can_use_global_search",
    "user_has_finance_access",
    "user_is_ops_admin",
]
