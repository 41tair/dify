"""Workspace plugin permissions for admitted members, independent of request sessions."""

from dataclasses import dataclass
from typing import Protocol

from domain.plugins.permissions import PluginAction, PluginPermissions
from enums.account import TenantAccountRole
from machinery.context import RequestContext


class PluginPermissionStore(Protocol):
    def get_plugin_permissions(self, tenant_id: str) -> PluginPermissions | None:
        """Read one tenant in a short session. Only a missing row returns None, read errors propagate."""
        ...

    def set_plugin_permissions(self, tenant_id: str, permissions: PluginPermissions) -> None:
        """Commit both values together or roll back and propagate the failure.

        Lock existing rows for replacement. The unique tenant constraint rejects concurrent first inserts.
        """
        ...


class PluginPermissionDeniedError(Exception):
    """The admitted member lacks permission for the requested operation."""


@dataclass(frozen=True, slots=True)
class PluginPermissionService:
    store: PluginPermissionStore

    def get_permission(self, context: RequestContext) -> PluginPermissions:
        """Return the admitted workspace's effective policy without persisting defaults."""
        return self.store.get_plugin_permissions(context.active_workspace_id) or PluginPermissions()

    def require_permission(self, context: RequestContext, action: PluginAction, *, is_admin_or_owner: bool) -> None:
        """For a non-RBAC member, raise on a denied action before any plugin operation starts."""
        if not self.get_permission(context).allows(action, is_admin_or_owner=is_admin_or_owner):
            raise PluginPermissionDeniedError

    def change_permission(
        self, context: RequestContext, permissions: PluginPermissions, *, role: TenantAccountRole | None
    ) -> None:
        """Only a workspace owner or admin may replace both settings. Missing roles and RBAC grants cannot write."""
        if not TenantAccountRole.is_privileged_role(role):
            raise PluginPermissionDeniedError
        self.store.set_plugin_permissions(context.active_workspace_id, permissions)
