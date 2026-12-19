import pytest

from domain.plugins.permissions import PluginAction, PluginPermissions, TenantPluginDebugPermission
from enums.account import TenantAccountRole
from machinery.context import RequestContext
from services.plugin.plugin_permission_service import PluginPermissionDeniedError, PluginPermissionService


class InMemoryPermissions:
    def __init__(self) -> None:
        self.settings: dict[str, PluginPermissions] = {}

    def get_plugin_permissions(self, tenant_id: str) -> PluginPermissions | None:
        return self.settings.get(tenant_id)

    def set_plugin_permissions(self, tenant_id: str, permissions: PluginPermissions) -> None:
        self.settings[tenant_id] = permissions


def test_missing_settings_are_not_persisted_and_only_admins_can_change_them() -> None:
    context = RequestContext("request", None, "account", "workspace")
    store = InMemoryPermissions()
    service = PluginPermissionService(store=store)
    assert service.get_permission(context) == PluginPermissions()
    assert store.settings == {}
    service.require_permission(context, PluginAction.INSTALL, is_admin_or_owner=True)
    with pytest.raises(PluginPermissionDeniedError):
        service.require_permission(context, PluginAction.INSTALL, is_admin_or_owner=False)
    settings = PluginPermissions(debug_permission=TenantPluginDebugPermission.NOBODY)
    for role in (TenantAccountRole.NORMAL, TenantAccountRole.EDITOR, TenantAccountRole.DATASET_OPERATOR, None):
        with pytest.raises(PluginPermissionDeniedError):
            service.change_permission(context, settings, role=role)
    assert store.settings == {}
    service.change_permission(context, settings, role=TenantAccountRole.OWNER)
    assert store.settings == {"workspace": settings}
    with pytest.raises(PluginPermissionDeniedError):
        service.require_permission(context, PluginAction.DEBUG, is_admin_or_owner=True)
