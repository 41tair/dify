"""Console plugin admission and workspace permission settings."""

from collections.abc import Callable
from functools import wraps
from typing import Any, Concatenate

from flask import Response
from flask_restx import Resource
from pydantic import BaseModel
from werkzeug.exceptions import Forbidden, ServiceUnavailable

from controllers.common.fields import SuccessResponse
from controllers.common.rbac import RBACCheck, RBACPermission, Workspace
from controllers.common.schema import register_enum_models, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.error import PaidPlanRequiredError
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import account_initialization_required, is_admin_or_owner_required, model_validate
from domain.plugins.permissions import (
    PluginAction,
    PluginPermissions,
    TenantPluginDebugPermission,
    TenantPluginInstallPermission,
)
from enums.account import TenantAccountRole
from extensions.application_services.rbac import rbac_admission
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.external_api import document_errors
from libs.helper import dump_response
from libs.login import current_account_with_tenant
from machinery.context import RequestContext
from services.errors.billing import BillingError
from services.feature_service import FeatureService
from services.plugin.plugin_permission_service import PluginPermissionDeniedError


def plugin_admission[T, **P, R](
    action: PluginAction, *, rbac: RBACPermission | None = None, local_package: bool = False
) -> Callable[[Callable[Concatenate[T, RequestContext, P], R]], Callable[Concatenate[T, P], R | Response]]:
    """Check local installation or debug policy before billing, parsing or contacting the daemon.

    RBAC replaces the local policy even for tasks without a scene. Only debugging and local
    packages need plan checks. Marketplace and task requests never read the billing plan.
    """

    def decorate(view: Callable[Concatenate[T, RequestContext, P], R]) -> Callable[Concatenate[T, P], R | Response]:
        @console_account_admission(rbac_checks=(RBACCheck(rbac, Workspace()),) if rbac is not None else None)
        @wraps(view)
        def admitted(self: T, context: RequestContext, /, *args: P.args, **kwargs: P.kwargs) -> R:
            if not rbac_admission.enabled:
                try:
                    application_services().workspaces.plugin_permissions.require_permission(
                        context, action, is_admin_or_owner=current_account_with_tenant().account.is_admin_or_owner
                    )
                except PluginPermissionDeniedError as error:
                    raise Forbidden() from error
            if action == PluginAction.DEBUG or local_package:
                entitled = (
                    FeatureService.can_debug_plugin
                    if action == PluginAction.DEBUG
                    else FeatureService.can_install_local_plugin_package
                )
                try:
                    allowed = entitled(context.active_workspace_id)
                except BillingError as error:
                    raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from error
                if not allowed:
                    raise PaidPlanRequiredError()
            return view(self, context, *args, **kwargs)

        if action == PluginAction.DEBUG or local_package:
            return document_errors(admitted, PaidPlanRequiredError)
        return admitted

    return decorate


def endpoint_admission[T, **P, R](
    view: Callable[Concatenate[T, RequestContext, P], R],
) -> Callable[Concatenate[T, P], R | Response]:
    """Both endpoint route families check management access before initialization and validation."""
    return console_account_admission(
        allowed_roles=frozenset({TenantAccountRole.OWNER, TenantAccountRole.ADMIN}),
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
        require_initialized=False,
    )(account_initialization_required(view))


def plugin_preferences_admission[T, M: BaseModel, **P, R](
    model: type[M], *, require_admin: bool = False
) -> Callable[[Callable[Concatenate[T, M, RequestContext, P], R]], Callable[Concatenate[T, P], R | Response]]:
    """Check preferences RBAC before parsing, then require a local administrator only for changes."""

    def decorate(view: Callable[Concatenate[T, M, RequestContext, P], R]) -> Callable[Concatenate[T, P], R | Response]:
        validated = model_validate(model)(is_admin_or_owner_required(view) if require_admin else view)
        return console_account_admission(rbac_checks=(RBACCheck(RBACPermission.PLUGIN_PREFERENCES, Workspace()),))(
            validated
        )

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
