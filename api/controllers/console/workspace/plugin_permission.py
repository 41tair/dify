"""Console plugin admission and workspace permission settings."""

from collections.abc import Callable
from functools import wraps
from typing import Any, Concatenate

from flask import Response
from flask_restx import Resource
from pydantic import BaseModel
from werkzeug.exceptions import Forbidden

from configs import dify_config
from controllers.common.fields import SuccessResponse
from controllers.common.rbac import RBACCheck, RBACPermission, Workspace
from controllers.common.schema import register_enum_models, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import model_validate
from domain.plugins.permissions import (
    PluginAction,
    PluginPermissions,
    TenantPluginDebugPermission,
    TenantPluginInstallPermission,
)
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from libs.login import current_account_with_tenant
from machinery.context import RequestContext
from services.plugin.plugin_permission_service import PluginPermissionDeniedError


def plugin_admission[T, **P, R](
    action: PluginAction, *, rbac: RBACPermission | None = None
) -> Callable[[Callable[Concatenate[T, str, P], R]], Callable[Concatenate[T, P], R | Response]]:
    """Admit a workspace account before billing and parsing, then inject its tenant ID.

    Task routes have no RBAC scene. As before, enabling RBAC skips local settings on every route.
    """

    def decorate(view: Callable[Concatenate[T, str, P], R]) -> Callable[Concatenate[T, P], R | Response]:
        @console_account_admission(rbac_checks=(RBACCheck(rbac, Workspace()),) if rbac is not None else None)
        @wraps(view)
        def admitted(self: T, context: RequestContext, /, *args: P.args, **kwargs: P.kwargs) -> R:
            if not dify_config.RBAC_ENABLED:
                try:
                    application_services().workspaces.plugin_permissions.require_permission(
                        context, action, is_admin_or_owner=current_account_with_tenant().account.is_admin_or_owner
                    )
                except PluginPermissionDeniedError as error:
                    raise Forbidden() from error
            return view(self, context.active_workspace_id, *args, **kwargs)

        return admitted

    return decorate


class ParserPermissionChange(BaseModel):
    # Omitted fields on change have different defaults from an unconfigured workspace.
    install_permission: TenantPluginInstallPermission = TenantPluginInstallPermission.EVERYONE
    debug_permission: TenantPluginDebugPermission = TenantPluginDebugPermission.EVERYONE


class PluginPermissionSettingsPayload(ParserPermissionChange):
    pass


class PluginPermissionResponse(ResponseModel):
    install_permission: TenantPluginInstallPermission
    debug_permission: TenantPluginDebugPermission


register_schema_models(console_ns, ParserPermissionChange, PluginPermissionSettingsPayload)
register_response_schema_models(console_ns, PluginPermissionResponse, SuccessResponse)
register_enum_models(console_ns, TenantPluginDebugPermission, TenantPluginInstallPermission)


@console_ns.route("/workspaces/current/plugin/permission/change")
class PluginChangePermissionApi(Resource):
    """After payload validation, persist both settings or deny the change without writing."""

    @console_ns.expect(console_ns.models[ParserPermissionChange.__name__])
    @console_ns.response(200, "Success", console_ns.models[SuccessResponse.__name__])
    @console_account_admission()
    @model_validate(ParserPermissionChange)
    def post(self, req_data: ParserPermissionChange, context: RequestContext) -> dict[str, bool]:
        try:
            application_services().workspaces.plugin_permissions.change_permission(
                context,
                PluginPermissions(
                    install_permission=req_data.install_permission, debug_permission=req_data.debug_permission
                ),
                is_admin_or_owner=current_account_with_tenant().account.is_admin_or_owner,
            )
        except PluginPermissionDeniedError as error:
            raise Forbidden() from error
        return {"success": True}


@console_ns.route("/workspaces/current/plugin/permission/fetch")
class PluginFetchPermissionApi(Resource):
    """Return the admitted workspace's effective permissions without changing them."""

    @console_ns.response(200, "Success", console_ns.models[PluginPermissionResponse.__name__])
    @console_account_admission()
    def get(self, context: RequestContext) -> dict[str, Any]:
        return dump_response(
            PluginPermissionResponse, application_services().workspaces.plugin_permissions.get_permission(context)
        )
