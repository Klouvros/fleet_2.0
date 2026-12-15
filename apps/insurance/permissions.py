from apps.core.permissions import (
    can_edit_module,
    has_module_access,
    require_module_access,
    require_superuser,
)

insurance_finance_access = require_module_access("insurance_finance")
insurance_finance_edit_required = require_module_access("insurance_finance", require_edit=True)

insurance_ops_access = require_module_access("insurance_ops")
insurance_ops_edit_required = require_module_access("insurance_ops", require_edit=True)


def user_can_edit_insurance_finance(user) -> bool:
    return can_edit_module(user, "insurance_finance")


def user_can_edit_insurance_ops(user) -> bool:
    return can_edit_module(user, "insurance_ops")


def user_can_view_insurance_ops(user) -> bool:
    return has_module_access(user, "insurance_ops")


def user_can_view_insurance_finance(user) -> bool:
    return has_module_access(user, "insurance_finance")


__all__ = [
    "insurance_finance_access",
    "insurance_finance_edit_required",
    "insurance_ops_access",
    "insurance_ops_edit_required",
    "require_superuser",
    "user_can_edit_insurance_finance",
    "user_can_edit_insurance_ops",
    "user_can_view_insurance_ops",
    "user_can_view_insurance_finance",
]
