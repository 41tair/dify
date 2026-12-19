"""Web-app and web-app access cards: one route for regular apps, one for agent apps."""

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
from controllers.openapi._contract import Effect, Example, Kind, endpoint
from controllers.openapi._models import (
    AdvancedChatWebApp,
    AdvancedChatWebAppPatch,
    AgentWebApp,
    ChatWebApp,
    ChatWebAppPatch,
    WebApp,
    WebAppAccess,
    WebAppAccessPayload,
    WebAppPatch,
    WebAppToken,
    WorkflowWebApp,
    WorkflowWebAppPatch,
)
from controllers.openapi.auth.requirements import (
    ADMIN_ROLES,
    EDITOR_ROLES,
    SET_AGENT_WEBAPP_ACCESS_OP,
    SET_WEBAPP_ACCESS_OP,
    CheckWebAppAuthEnterprise,
    account_settings_guards,
)
from enums.app import AppMode
from machinery.context import RequestContext

_SITE_READ: Final = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())
_SITE_WRITE: Final = RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp())
_AGENT_SITE_READ: Final = RBACCheck(RBACPermission.AGENT_ACCESS_POINT_VIEW, AgentBehindApp())
_AGENT_SITE_WRITE: Final = RBACCheck(RBACPermission.AGENT_ACCESS_POINT_MANAGE, AgentBehindApp())
_ACCESS: Final = RBACCheck(RBACPermission.APP_ACCESS_CONFIG, PlainApp())
_AGENT_ACCESS: Final = RBACCheck(RBACPermission.AGENT_ACCESS_CONFIG, AgentBehindApp())

_WEBAPP_EXAMPLE: Final = Example(title="Read the web app settings", input={"app_id": "<app_id>"})
_WEBAPP_ON_EXAMPLE: Final = Example(
    title="Turn the web app on and set its title", input={"app_id": "<app_id>", "enabled": True, "title": "Support"}
)
_RESET_EXAMPLE: Final = Example(title="Rotate the web app URL", input={"app_id": "<app_id>"})
_ACCESS_EXAMPLE: Final = Example(title="Read who may open the web app", input={"app_id": "<app_id>"})
_ACCESS_SET_EXAMPLE: Final = Example(
    title="Let every member open the web app", input={"app_id": "<app_id>", "access_mode": "private_all"}
)


@openapi_ns.route("/apps/<string:app_id>/webapp/workflow")
class WorkflowWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.workflow",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="A workflow app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(_SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.WORKFLOW,), roles=None),
        returns=(HTTPStatus.OK, WorkflowWebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), WorkflowWebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.workflow",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a workflow app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.WORKFLOW,), roles=EDITOR_ROLES
        ),
        body=WorkflowWebAppPatch,
        returns=(HTTPStatus.OK, WorkflowWebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: WorkflowWebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), WorkflowWebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/advanced-chat")
class AdvancedChatWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.advanced_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="An advanced-chat app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.ADVANCED_CHAT,), roles=None
        ),
        returns=(HTTPStatus.OK, AdvancedChatWebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), AdvancedChatWebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.advanced_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an advanced-chat app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.ADVANCED_CHAT,), roles=EDITOR_ROLES
        ),
        body=AdvancedChatWebAppPatch,
        returns=(HTTPStatus.OK, AdvancedChatWebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: AdvancedChatWebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), AdvancedChatWebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/chat")
class ChatWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="A chat app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(_SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.CHAT,), roles=None),
        returns=(HTTPStatus.OK, ChatWebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), ChatWebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a chat app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.CHAT,), roles=EDITOR_ROLES
        ),
        body=ChatWebAppPatch,
        returns=(HTTPStatus.OK, ChatWebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatWebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), ChatWebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/agent-chat")
class AgentChatWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.agent_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="An agent-chat app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.AGENT_CHAT,), roles=None
        ),
        returns=(HTTPStatus.OK, ChatWebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), ChatWebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.agent_chat",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an agent-chat app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT_CHAT,), roles=EDITOR_ROLES
        ),
        body=ChatWebAppPatch,
        returns=(HTTPStatus.OK, ChatWebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatWebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), ChatWebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/completion")
class CompletionWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.completion",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="A completion app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.COMPLETION,), roles=None
        ),
        returns=(HTTPStatus.OK, WebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), WebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.completion",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change a completion app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.COMPLETION,), roles=EDITOR_ROLES
        ),
        body=WebAppPatch,
        returns=(HTTPStatus.OK, WebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: WebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), WebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/agent")
class AgentWebAppApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="An agent app's web app: on or off, its URL token and page settings",
        examples=(_WEBAPP_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_SITE_READ, scope=Scope.APPS_READ, modes=(AppMode.AGENT,), roles=None
        ),
        returns=(HTTPStatus.OK, AgentWebApp, "Web app"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp(ctx, str(UUID(app_id)), AgentWebApp)

    @endpoint(
        context="workspace",
        op="set.webapp.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Change an agent app's web app; only the fields passed change",
        examples=(_WEBAPP_ON_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT,), roles=EDITOR_ROLES
        ),
        body=ChatWebAppPatch,
        returns=(HTTPStatus.OK, AgentWebApp, "Web app"),
    )
    def patch(self, ctx: RequestContext, app_id: str, *, body: ChatWebAppPatch):
        return settings.webapp(ctx, str(UUID(app_id)), AgentWebApp, patch=body)


@openapi_ns.route("/apps/<string:app_id>/webapp/agent:reset")
class AgentWebAppResetApi(Resource):
    @endpoint(
        context="workspace",
        op="reset.webapp.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Rotate an agent app's web app URL; the old URL stops working",
        examples=(_RESET_EXAMPLE,),
        requirements=account_settings_guards(
            _AGENT_SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT,), roles=ADMIN_ROLES
        ),
        returns=(HTTPStatus.OK, WebAppToken, "New URL token"),
    )
    def post(self, ctx: RequestContext, app_id: str):
        return settings.reset_webapp(ctx, str(UUID(app_id)))


@openapi_ns.route("/apps/<string:app_id>/webapp-access/agent")
class AgentWebAppAccessApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp_access.agent",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Who may open an agent app's web app (Enterprise)",
        examples=(_ACCESS_EXAMPLE,),
        requirements=(
            *account_settings_guards(_AGENT_ACCESS, scope=Scope.APPS_READ, modes=(AppMode.AGENT,), roles=EDITOR_ROLES),
            CheckWebAppAuthEnterprise(),
        ),
        returns=(HTTPStatus.OK, WebAppAccess, "Web-app access"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp_access(str(UUID(app_id)))

    @endpoint(
        context="workspace",
        op=SET_AGENT_WEBAPP_ACCESS_OP,
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Set who may open an agent app's web app (Enterprise)",
        examples=(_ACCESS_SET_EXAMPLE,),
        requirements=(
            *account_settings_guards(
                _AGENT_ACCESS, scope=Scope.WORKSPACE_WRITE, modes=(AppMode.AGENT,), roles=EDITOR_ROLES
            ),
            CheckWebAppAuthEnterprise(),
        ),
        body=WebAppAccessPayload,
        returns=(HTTPStatus.OK, WebAppAccess, "Web-app access"),
    )
    def put(self, ctx: RequestContext, app_id: str, *, body: WebAppAccessPayload):
        return settings.update_webapp_access(str(UUID(app_id)), body)


@openapi_ns.route("/apps/<string:app_id>/webapp:reset")
class WebAppResetApi(Resource):
    @endpoint(
        context="workspace",
        op="reset.webapp",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Rotate an app's web app URL; the old URL stops working (agent apps: reset.webapp.agent)",
        examples=(_RESET_EXAMPLE,),
        requirements=account_settings_guards(
            _SITE_WRITE, scope=Scope.WORKSPACE_WRITE, modes=settings.REGULAR_MODES, roles=ADMIN_ROLES
        ),
        returns=(HTTPStatus.OK, WebAppToken, "New URL token"),
    )
    def post(self, ctx: RequestContext, app_id: str):
        return settings.reset_webapp(ctx, str(UUID(app_id)))


@openapi_ns.route("/apps/<string:app_id>/webapp-access")
class WebAppAccessApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.webapp_access",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Who may open an app's web app (Enterprise; agent apps: describe.webapp_access.agent)",
        examples=(_ACCESS_EXAMPLE,),
        requirements=(
            *account_settings_guards(_ACCESS, scope=Scope.APPS_READ, modes=settings.REGULAR_MODES, roles=EDITOR_ROLES),
            CheckWebAppAuthEnterprise(),
        ),
        returns=(HTTPStatus.OK, WebAppAccess, "Web-app access"),
    )
    def get(self, ctx: RequestContext, app_id: str):
        return settings.webapp_access(str(UUID(app_id)))

    @endpoint(
        context="workspace",
        op=SET_WEBAPP_ACCESS_OP,
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Set who may open an app's web app (Enterprise; agent apps: set.webapp_access.agent)",
        examples=(_ACCESS_SET_EXAMPLE,),
        requirements=(
            *account_settings_guards(
                _ACCESS, scope=Scope.WORKSPACE_WRITE, modes=settings.REGULAR_MODES, roles=EDITOR_ROLES
            ),
            CheckWebAppAuthEnterprise(),
        ),
        body=WebAppAccessPayload,
        returns=(HTTPStatus.OK, WebAppAccess, "Web-app access"),
    )
    def put(self, ctx: RequestContext, app_id: str, *, body: WebAppAccessPayload):
        return settings.update_webapp_access(str(UUID(app_id)), body)
