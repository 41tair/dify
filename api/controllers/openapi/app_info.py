"""App-info and Service API cards, one route per app mode."""

from __future__ import annotations

from http import HTTPStatus
from typing import Final
from uuid import UUID

from flask_restx import Resource

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.rbac import AgentBehindApp, PlainApp, RBACCheck, RBACPermission
from controllers.openapi import _app_settings as settings
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint
from controllers.openapi._models import (
    AgentAppInfo,
    AgentAppInfoPatch,
    AgentServiceApi,
    AppInfoPatch,
    AppSettingsInfo,
    ChatAppInfo,
    ChatAppInfoPatch,
    ServiceApi,
    ServiceApiPatch,
)
from controllers.openapi.auth.requirements import ADMIN_ROLES, EDITOR_ROLES, account_settings_guards
from enums.app import AppMode
from machinery.context import RequestContext

_INFO_READ: Final = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())
_INFO_WRITE: Final = RBACCheck(RBACPermission.APP_EDIT, PlainApp())
_AGENT_INFO_READ: Final = RBACCheck(RBACPermission.AGENT_PREVIEW, AgentBehindApp())
_AGENT_INFO_WRITE: Final = RBACCheck(RBACPermission.AGENT_EDIT, AgentBehindApp())
_API: Final = RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp())
_AGENT_API_READ: Final = RBACCheck(RBACPermission.AGENT_ACCESS_POINT_VIEW, AgentBehindApp())
_AGENT_API_WRITE: Final = RBACCheck(RBACPermission.AGENT_ACCESS_POINT_MANAGE, AgentBehindApp())

_INFO_EXAMPLE: Final = Example(title="Read the app info", input={"app_id": "<app_id>"})
_RENAME_EXAMPLE: Final = Example(title="Rename the app", input={"app_id": "<app_id>", "name": "Release notes"})
_API_EXAMPLE: Final = Example(title="Read the Service API state", input={"app_id": "<app_id>"})
_API_ON_EXAMPLE: Final = Example(title="Turn the Service API on", input={"app_id": "<app_id>", "enabled": True})


@openapi_ns.route("/apps/<string:app_id>/app-info/workflow")
class WorkflowAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.workflow",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon and run cap of a workflow app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(_INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.WORKFLOW,), roles=None),
        returns=(HTTPStatus.OK, AppSettingsInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), AppSettingsInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.workflow",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a workflow app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.WORKFLOW,), roles=EDITOR_ROLES
        ),
        body=AppInfoPatch,
        returns=(HTTPStatus.OK, AppSettingsInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: AppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), AppSettingsInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/app-info/advanced-chat")
class AdvancedChatAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.advanced_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon and run cap of an advanced-chat app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.ADVANCED_CHAT,), roles=None
        ),
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.advanced_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an advanced-chat app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.ADVANCED_CHAT,), roles=EDITOR_ROLES
        ),
        body=ChatAppInfoPatch,
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatAppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/app-info/chat")
class ChatAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon and run cap of a chat app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(_INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.CHAT,), roles=None),
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a chat app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.CHAT,), roles=EDITOR_ROLES
        ),
        body=ChatAppInfoPatch,
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatAppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/app-info/agent-chat")
class AgentChatAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.agent_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon and run cap of an agent-chat app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.AGENT_CHAT,), roles=None
        ),
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.agent_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an agent-chat app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT_CHAT,), roles=EDITOR_ROLES
        ),
        body=ChatAppInfoPatch,
        returns=(HTTPStatus.OK, ChatAppInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatAppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), ChatAppInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/app-info/completion")
class CompletionAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.completion",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon and run cap of a completion app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.COMPLETION,), roles=None
        ),
        returns=(HTTPStatus.OK, AppSettingsInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), AppSettingsInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.completion",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a completion app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.COMPLETION,), roles=EDITOR_ROLES
        ),
        body=AppInfoPatch,
        returns=(HTTPStatus.OK, AppSettingsInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: AppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), AppSettingsInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/app-info/agent")
class AgentAppInfoApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.app_info.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Name, description, icon, role and run cap of an agent app",
        examples=(_INFO_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_INFO_READ, scope=Scope.APPS_READ, modes=(AppMode.AGENT,), roles=None
        ),
        returns=(HTTPStatus.OK, AgentAppInfo, "App info"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.app_info(ctx, str(UUID(app_id)), AgentAppInfo)

    @endpoint(
        context="workspace",
        op="set.app_info.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an agent app's info; only the fields passed change",
        examples=(_RENAME_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_INFO_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT,), roles=EDITOR_ROLES
        ),
        body=AgentAppInfoPatch,
        returns=(HTTPStatus.OK, AgentAppInfo, "App info"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: AgentAppInfoPatch):
        return settings.app_info(ctx, str(UUID(app_id)), AgentAppInfo, patch=body)


@openapi_ns.route("/apps/<string:app_id>/service-api")
class ServiceApiApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.service_api",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Whether an app's Service API is on, and its base URL (agent apps: describe.service_api.agent)",
        examples=(_API_EXAMPLE,),
        requirements=account_settings_guards(
            _API, scope=Scope.APPS_READ, modes=settings.REGULAR_MODES, roles=EDITOR_ROLES
        ),
        returns=(HTTPStatus.OK, ServiceApi, "Service API"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.service_api(ctx, str(UUID(app_id)), ServiceApi)

    @endpoint(
        context="workspace",
        op="set.service_api",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Turn an app's Service API on or off (agent apps: set.service_api.agent)",
        examples=(_API_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _API, scope=Scope.WORKSPACE_WRITE, modes=settings.REGULAR_MODES, roles=ADMIN_ROLES
        ),
        body=ServiceApiPatch,
        returns=(HTTPStatus.OK, ServiceApi, "Service API"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ServiceApiPatch):
        return settings.service_api(ctx, str(UUID(app_id)), ServiceApi, enabled=body.enabled)


@openapi_ns.route("/apps/<string:app_id>/service-api/agent")
class AgentServiceApiApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.service_api.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Whether an agent app's Service API is on, and its base URL",
        examples=(_API_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_API_READ, scope=Scope.APPS_READ, modes=(AppMode.AGENT,), roles=EDITOR_ROLES
        ),
        returns=(HTTPStatus.OK, AgentServiceApi, "Service API"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.service_api(ctx, str(UUID(app_id)), AgentServiceApi)

    @endpoint(
        context="workspace",
        op="set.service_api.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Turn an agent app's Service API on or off",
        examples=(_API_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_API_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT,), roles=ADMIN_ROLES
        ),
        body=ServiceApiPatch,
        returns=(HTTPStatus.OK, AgentServiceApi, "Service API"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ServiceApiPatch):
        return settings.service_api(ctx, str(UUID(app_id)), AgentServiceApi, enabled=body.enabled)
