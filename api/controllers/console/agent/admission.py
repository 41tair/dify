"""Built-in workspace roles used when Agent RBAC checks are disabled."""

from enums.account import TenantAccountRole

AGENT_EDIT_ROLES = frozenset(role for role in TenantAccountRole if TenantAccountRole.is_editing_role(role))
