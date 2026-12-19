"""Workspace plugin permissions for admitted members, independent of request sessions."""

from dataclasses import dataclass
from typing import Protocol

from domain.plugins.permissions import PluginAction, PluginPermissions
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

    def get_stored_permission(self, context: RequestContext) -> PluginPermissions | None:
        """Read the admitted workspace without defaults. OpenAPI distinguishes absence from admins."""
        return self.store.get_plugin_permissions(context.active_workspace_id)

    def get_permission(self, context: RequestContext) -> PluginPermissions:
        """Return the admitted workspace's effective Console policy without persisting defaults."""
        return self.get_stored_permission(context) or PluginPermissions()

    def require_permission(self, context: RequestContext, action: PluginAction, *, is_admin_or_owner: bool) -> None:
        """For a non-RBAC member, raise on a denied action before any plugin operation starts."""
        if not self.get_permission(context).allows(action, is_admin_or_owner=is_admin_or_owner):
            raise PluginPermissionDeniedError

    def change_permission(
        self, context: RequestContext, permissions: PluginPermissions, *, is_admin_or_owner: bool
    ) -> None:
        """Given validated settings and the account privilege flag, deny before writing or commit both values."""
        if not is_admin_or_owner:
            raise PluginPermissionDeniedError
        self.store.set_plugin_permissions(context.active_workspace_id, permissions)
