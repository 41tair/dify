import pytest

from domain.plugins.permissions import (
    PluginAction,
    PluginPermissions,
    TenantPluginDebugPermission,
    TenantPluginInstallPermission,
)


@pytest.mark.parametrize("privileged", [False, True])
def test_missing_settings(privileged: bool) -> None:
    permissions = PluginPermissions()
    assert permissions.allows(PluginAction.INSTALL, is_admin_or_owner=privileged) is privileged
    assert permissions.allows(PluginAction.DEBUG, is_admin_or_owner=privileged)


@pytest.mark.parametrize("privileged", [False, True])
@pytest.mark.parametrize("install", list(TenantPluginInstallPermission))
@pytest.mark.parametrize("debug", list(TenantPluginDebugPermission))
def test_install_and_debug_are_independent(
    install: TenantPluginInstallPermission, debug: TenantPluginDebugPermission, privileged: bool
) -> None:
    permissions = PluginPermissions(install_permission=install, debug_permission=debug)
    allowed = {"everyone", "admins"} if privileged else {"everyone"}
    assert permissions.allows(PluginAction.INSTALL, is_admin_or_owner=privileged) == (install.value in allowed)
    assert permissions.allows(PluginAction.DEBUG, is_admin_or_owner=privileged) == (debug.value in allowed)
