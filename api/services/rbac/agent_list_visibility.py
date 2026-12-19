"""Shared policy for Agent visibility in resource lists."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from machinery.context import RequestContext
from services.rbac.contracts import MyPermissionsResponse, ResourcePermissionSnapshot, ResourceWhitelistResources
from services.rbac.ports import RBACSettings

AGENT_LIST_PERMISSION_KEYS: frozenset[str] = frozenset({"agent.acl.preview"})


def has_agent_list_permission(permission_keys: Sequence[str]) -> bool:
    """Return whether a permission set admits an Agent to resource lists."""
    return any(permission_key in AGENT_LIST_PERMISSION_KEYS for permission_key in permission_keys)


def visible_agent_ids(permissions: MyPermissionsResponse, whitelist: ResourceWhitelistResources) -> set[str] | None:
    """Resolve the established whitelist and preview permission policy; None means unrestricted."""
    has_default_preview = has_agent_list_permission(
        permissions.agent.default_permission_keys
    ) or has_agent_list_permission(permissions.workspace.permission_keys)
    permission_agent_ids = (
        None
        if has_default_preview
        else {
            override.resource_id
            for override in permissions.agent.overrides
            if has_agent_list_permission(override.permission_keys)
        }
    )
    return permission_agent_ids if whitelist.unrestricted else set(whitelist.resource_ids)


class AgentPermissionQuery(Protocol):
    def permissions(self, workspace_id: str, account_id: str, *, agent_id: str | None = None) -> MyPermissionsResponse:
        """Return member permissions for the workspace, optionally scoped to one Agent."""
        ...


@dataclass(frozen=True, slots=True)
class AgentAccess:
    """Resolve admitted Agent identities and permission keys before opening a roster transaction."""

    members: AgentPermissionQuery
    settings: RBACSettings
    whitelist: Callable[[str, str], ResourceWhitelistResources]

    def permissions(self, context: RequestContext) -> tuple[set[str] | None, ResourcePermissionSnapshot]:
        """Return the caller's roster boundary and keys, including built-in keys when RBAC is off."""
        tenant_id = context.active_workspace_id
        permissions = self.members.permissions(tenant_id, context.account_id)
        if not self.settings.enabled:
            return None, permissions.agent
        whitelist = self.whitelist(tenant_id, context.account_id)
        return visible_agent_ids(permissions, whitelist), permissions.agent

    def visible_ids(self, context: RequestContext) -> set[str] | None:
        """Skip both reads for unrestricted invite options when RBAC is disabled."""
        return self.permissions(context)[0] if self.settings.enabled else None

    def permission_keys(self, context: RequestContext, agent_id: str) -> list[str]:
        """Resolve a detached detail's Agent-specific permissions in the admitted workspace."""
        permissions = self.members.permissions(context.active_workspace_id, context.account_id, agent_id=agent_id)
        return permissions.agent.permission_keys_by_resource_ids([agent_id]).get(agent_id, [])
