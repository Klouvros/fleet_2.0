from apps.core.permissions import (
    can_edit_module,
    require_module_access,
    require_superuser,
)


def user_can_edit_csuite(user) -> bool:
    """Return True if user has Finance Gate + EDIT access on csuite."""
    return can_edit_module(user, "csuite")


def csuite_edit_required(view_func):
    """Enforce Finance Gate + csuite EDIT access (NONE or READ_ONLY -> 403)."""
    return require_module_access("csuite", require_edit=True)(view_func)


__all__ = [
    "csuite_edit_required",
    "require_superuser",
    "user_can_edit_csuite",
]
