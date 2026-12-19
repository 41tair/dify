"""Verify plugin permission transactions against the container database."""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.plugins.permissions import PluginPermissions, TenantPluginDebugPermission, TenantPluginInstallPermission
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from models.account import TenantPluginPermission


def test_permission_lifecycle(db_session_with_containers: Session) -> None:
    context = RequestContext("request", None, str(uuid4()), str(uuid4()))
    service = application_services().workspaces.plugin_permissions
    assert service.get_permission(context) == PluginPermissions()

    query = select(TenantPluginPermission.id).where(TenantPluginPermission.tenant_id == context.active_workspace_id)
    assert db_session_with_containers.scalar(query) is None
    initial = PluginPermissions(install_permission=TenantPluginInstallPermission.EVERYONE)
    service.change_permission(context, initial, role=TenantAccountRole.ADMIN)
    assert service.get_permission(context) == initial
    original_id = db_session_with_containers.scalars(query).one()

    replacement = PluginPermissions(debug_permission=TenantPluginDebugPermission.ADMINS)
    service.change_permission(context, replacement, role=TenantAccountRole.OWNER)
    assert service.get_permission(context) == replacement
    assert db_session_with_containers.scalars(query).one() == original_id
