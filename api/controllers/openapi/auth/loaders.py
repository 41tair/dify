"""Translate detached admission reads to the error contract of the selected route."""

from __future__ import annotations

from enum import StrEnum

from flask import request
from werkzeug.exceptions import Forbidden, NotFound, Unauthorized

from controllers.openapi.auth.admission import Admission, RouteContractError
from controllers.openapi.auth.login import Login
from controllers.openapi.auth.subjects import AccountSubject, ExternalSsoSubject, Subject
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from services.app.service_api_contracts import ServiceApiAppRecord
from services.errors.app import ConsoleAppNotFoundError
from services.errors.workspace import WorkspaceNotFoundError
from services.workspace.contracts import WorkspaceSnapshot


class PathParam(StrEnum):
    """The route path parameters the auth layer reads."""

    APP_ID = "app_id"
    WORKSPACE_ID = "workspace_id"
    FORM_TOKEN = "form_token"


def route_has_app(ctx: Admission) -> bool:
    """Whether the route carries an app at all, read off the path params the
    router stored. The store holds what the request resolved; the shape of the
    request is a question its readers answer for themselves.
    """
    return PathParam.APP_ID in ctx.view_args


def route_has_workspace(ctx: Admission) -> bool:
    """Whether the request addresses a workspace: an app-scoped route through its app, any other by naming one in
    its path or query (an empty value still names one, and then answers 404). `get.console_app` is the one route
    whose workspace is optional.
    """
    if route_has_app(ctx):
        return True
    if PathParam.WORKSPACE_ID in ctx.view_args:
        return True
    return PathParam.WORKSPACE_ID in request.args


def load_app(ctx: Admission) -> ServiceApiAppRecord:
    """Read the addressed app once. Missing path declarations fail loudly, unavailable apps answer 404."""
    if ctx._app is None:
        if PathParam.APP_ID not in ctx.view_args:
            raise RouteContractError("app_id is not a path parameter of this route")
        try:
            ctx._app = application_services().openapi_admission.app(ctx.view_args[PathParam.APP_ID])
        except ConsoleAppNotFoundError as error:
            raise NotFound("app not found") from error
    return ctx._app


def load_workspace(ctx: Admission) -> WorkspaceSnapshot:
    """An app owner takes precedence over the request. Hide unavailable explicit workspaces with 404."""
    if ctx._workspace is None:
        admission = application_services().openapi_admission
        if route_has_app(ctx):
            app = load_app(ctx)
            try:
                ctx._workspace = admission.workspace(app.tenant_id)
            except WorkspaceNotFoundError as error:
                raise Forbidden("workspace unavailable") from error
        else:
            workspace_id = ctx.view_args.get(PathParam.WORKSPACE_ID) or request.args.get(PathParam.WORKSPACE_ID)
            try:
                ctx._workspace = admission.requested_workspace(workspace_id)
            except WorkspaceNotFoundError as error:
                raise NotFound("workspace not found") from error
    return ctx._workspace


def load_caller(ctx: Admission) -> Login:
    """Cache the Flask identity only after successful resolution. Do not provision users on earlier failures."""
    if ctx._caller is None:
        ctx._caller = _fetch_caller(ctx)
    return ctx._caller


def _fetch_caller(ctx: Admission) -> Login:
    """Bind accounts only to a loaded workspace. Require a live grant before provisioning a machine caller."""
    subject = ctx.subject
    if isinstance(subject, AccountSubject):
        workspace_id = ctx._workspace.id if ctx._workspace is not None else None
        return Login.account(str(subject.account_id), workspace_id=workspace_id)
    user_id = subject.auth.end_user_key
    if user_id is None:
        raise Unauthorized("missing context for external user resolution")
    if isinstance(subject, ExternalSsoSubject):
        workspace, app = load_workspace(ctx), load_app(ctx)
    else:
        workspace, app = ctx.workspace, ctx.app
    return Login.end_user(tenant_id=workspace.id, app_id=app.app_id, user_id=user_id)


def webapp_user_id(subject: Subject) -> str | None:
    """Return the private-app account ID or None. Only an asserted SSO email triggers an exact lookup."""
    if isinstance(subject, AccountSubject):
        return str(subject.account_id) if subject.account_id is not None else None
    if isinstance(subject, ExternalSsoSubject) and subject.auth.subject_email:
        account = application_services().accounts.identity.get_account_by_email(subject.auth.subject_email)
        return account.id if account is not None else None
    return None


def load_workspace_role(ctx: Admission) -> TenantAccountRole:
    """Resolve the workspace before its account. A nonmember or inactive login learns nothing about it."""
    if ctx._workspace_role is None:
        workspace = load_workspace(ctx)
        ctx._workspace_role = load_caller(ctx).workspace_role(workspace.id)
    return ctx._workspace_role
