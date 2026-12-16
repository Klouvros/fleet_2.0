from functools import wraps

from apps.core.modules import can_edit_module, is_admin_user
from apps.core.permissions import (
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


crm_access_required = require_module_access("crm")
crm_edit_required = require_module_access("crm", require_edit=True)
crm_superuser_required = require_superuser
crm_settings_admin_required = admin_required
