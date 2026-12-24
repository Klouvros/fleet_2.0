from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from apps.core.models import User
from apps.core.modules import (
    ACCESS_EDIT,
    ACCESS_NONE,
    can_edit_module,
    get_module_access_level,
    has_module_access,
    is_admin_user,
)
from apps.core.permissions import (
    SAFE_HTTP_METHODS,
    admin_required,
    require_module_access,
    require_superuser,
)


def user_can_edit_crm(user) -> bool:
    return can_edit_module(user, "crm")


def user_is_crm_admin(user) -> bool:
    return bool(
        user and user.is_authenticated and (user.is_superuser or is_admin_user(user))
    )


def user_is_crm_manager(user) -> bool:
    """Return True if user has full CRM module access (not a sandboxed setter-only account)."""
    return has_module_access(user, "crm")


def user_can_edit_lead_queue(user) -> bool:
    return can_edit_module(user, "crm") or can_edit_module(user, "crm_leads_setter")


def require_lead_queue_access(*, require_edit: bool = False):
    """
    Allow access to the Setter Power Queue for users with either `crm` or `crm_leads_setter`.
    Enforces READ_ONLY -> 403 on all POST/non-safe requests and sets `request.is_crm_manager`.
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

            crm_level = get_module_access_level(request.user, "crm")
            setter_level = get_module_access_level(request.user, "crm_leads_setter")

            if crm_level != ACCESS_NONE:
                eff_level = crm_level
                eff_key = "crm"
                is_manager = True
            elif setter_level != ACCESS_NONE:
                eff_level = setter_level
                eff_key = "crm_leads_setter"
                is_manager = False
            else:
                return render(
                    request,
                    "403.html",
                    {"denied_reason": "You do not have access to the Leasing Lead Queue."},
                    status=403,
                )

            if require_edit and eff_level != ACCESS_EDIT:
                return render(
                    request,
                    "403.html",
                    {"denied_reason": "You have Read-Only access to this module. Changes are disabled."},
                    status=403,
                )

            if request.method not in SAFE_HTTP_METHODS and eff_level != ACCESS_EDIT:
                return render(
                    request,
                    "403.html",
                    {"denied_reason": "You have Read-Only access to this module. Changes are disabled."},
                    status=403,
                )

            request.module_key = eff_key
            request.module_access_level = eff_level
            request.can_edit_module = eff_level == ACCESS_EDIT
            request.is_crm_manager = is_manager
            return view_func(request, *args, **kwargs)

        return _wrapped

    return _decorator


crm_access_required = require_module_access("crm")
crm_edit_required = require_module_access("crm", require_edit=True)
crm_lead_queue_access_required = require_lead_queue_access(require_edit=False)
crm_lead_queue_edit_required = require_lead_queue_access(require_edit=True)
crm_superuser_required = require_superuser
crm_settings_admin_required = admin_required
