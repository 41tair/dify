"""Workspace plugin policy. The stored and wire spelling of NOBODY is "noone"."""

import enum
from dataclasses import dataclass


class TenantPluginInstallPermission(enum.StrEnum):
    EVERYONE = "everyone"
    ADMINS = "admins"
    NOBODY = "noone"


class TenantPluginDebugPermission(enum.StrEnum):
    EVERYONE = "everyone"
    ADMINS = "admins"
    NOBODY = "noone"


class PluginAction(enum.StrEnum):
    INSTALL = "install"
    DEBUG = "debug"


@dataclass(frozen=True, slots=True)
class PluginPermissions:
    """Console and pipeline defaults apply only when the workspace has no stored row."""

    install_permission: TenantPluginInstallPermission = TenantPluginInstallPermission.ADMINS
    debug_permission: TenantPluginDebugPermission = TenantPluginDebugPermission.EVERYONE

    def allows(self, action: PluginAction, *, is_admin_or_owner: bool) -> bool:
        """Given an admitted member's role, decide only the requested operation without I/O."""
        if action is PluginAction.INSTALL:
            return self.install_permission == TenantPluginInstallPermission.EVERYONE or (
                self.install_permission == TenantPluginInstallPermission.ADMINS and is_admin_or_owner
            )
        return self.debug_permission == TenantPluginDebugPermission.EVERYONE or (
            self.debug_permission == TenantPluginDebugPermission.ADMINS and is_admin_or_owner
        )
