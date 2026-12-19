"""Compatibility context for handlers that still need ORM objects.

Only the handler adapter may create this context after admission has completed.
Unloaded fields fail without querying or expanding the authorized resource scope.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, NotFound

from constants.oauth_bearer import Scope
from controllers.common.session import with_session
from controllers.openapi.auth.admission import Admission, RouteContractError
from controllers.openapi.auth.login import Caller
from controllers.openapi.auth.subjects import ResourceAccessSubject, Subject
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from machinery.context import CallerIdentity, RequestContext
from machinery.logging_context import get_request_id, get_trace_id
from machinery.scope import UNRESTRICTED, IdScope
from models.account import Account
from models.model import App
from services.app.service_api_contracts import ServiceApiAppNotFoundError, ServiceApiAppRecord
from services.entities.upload_file import FileUploadActor, FileUploadContext
from services.errors.app import AppAbnormalStatusError, ConsoleAppNotFoundError
from services.openapi.admission import require_selected_app


class Workspace(Protocol):
    @property
    def id(self) -> str: ...


@dataclass
class Context:
    subject: Subject
    session: Session
    view_args: Mapping[str, str]
    request_id: str = field(default_factory=get_request_id)
    trace_id: str | None = field(default_factory=get_trace_id)
    # The grant scopes the request needs, from the route's spec.
    grant_scopes: frozenset[Scope] = field(kw_only=True)
    resource_app_ids: frozenset[str] | None = field(default=None, init=False)
    personal_workspace_ids: IdScope = field(default=UNRESTRICTED, init=False)
    personal_app_ids: IdScope = field(default=UNRESTRICTED, init=False)
    _app: App | None = field(default=None, init=False)
    _workspace: Workspace | None = field(default=None, init=False)
    _workspace_role: TenantAccountRole | None = field(default=None, init=False)
    _caller: Caller | None = field(default=None, init=False)

    @property
    def caller_identity(self) -> CallerIdentity:
        """Pass only stable identity values across the application boundary."""
        return CallerIdentity(
            request_id=self.request_id,
            trace_id=self.trace_id,
            account_id=str(self.subject.account_id or self.subject.token_id),
            resource_app_ids=self.resource_app_ids,
            personal_app_ids=self.personal_app_ids,
            personal_workspace_ids=self.personal_workspace_ids,
        )

    @property
    def request_context(self) -> RequestContext:
        """The caller identity acting in the loaded workspace."""
        return self.caller_identity.in_workspace(str(self.workspace.id))

    @property
    def app(self) -> App:
        return _loaded(self._app, "app")

    @property
    def workspace(self) -> Workspace:
        return _loaded(self._workspace, "workspace")

    @property
    def workspace_role(self) -> TenantAccountRole:
        return _loaded(self._workspace_role, "workspace_role")

    @property
    def caller(self) -> Caller:
        # Spelled out: a generic over `T | None` would widen the union to its base.
        if self._caller is None:
            raise _missing("caller")
        return self._caller

    @property
    def account(self) -> Account:
        """Only return a mounted account, never an app end user."""
        caller = self.caller
        if not isinstance(caller, Account):
            raise RouteContractError(f"the caller is a {type(caller).__name__}, not the Account this handler reads")
        return caller


def file_upload_context(ctx: Context) -> FileUploadContext:
    """Snapshot the resolved caller and workspace before releasing admission for storage I/O.

    An external caller uploads as the app's EndUser. The bearer token only owns temporary transfers.
    """
    return FileUploadContext(
        actor=FileUploadActor(id=ctx.caller.id, creator_role=ctx.subject.caller_role),
        tenant_id=ctx.workspace.id,
    )


def end_read_transaction(ctx: Context) -> None:
    """Release the router's connection before reading files, calling storage or waiting for a job.

    Only handlers sharing the router session need this. Its non-expiring rows remain readable after commit.
    """
    if ctx.session.in_transaction():
        ctx.session.commit()


def _loaded[T](value: T | None, name: str) -> T:
    if value is None:
        raise _missing(name)
    return value


def _missing(name: str) -> RouteContractError:
    return RouteContractError(f"{name} was not loaded: no requirement on this route asked for it")


def _handler_app(selected: ServiceApiAppRecord, *, machine: bool) -> App:
    """Recheck the admitted owner with the shared detached App reader before opening a handler transaction.

    Do not disclose unavailable bindings to a resource token, or reveal lifecycle details to an account.
    """
    try:
        app, record = application_services().service_api.load_app_identity(selected.tenant_id, selected.app_id)
        require_selected_app(record, app_id=selected.app_id, tenant_id=selected.tenant_id, require_api=machine)
    except (AppAbnormalStatusError, ServiceApiAppNotFoundError, ConsoleAppNotFoundError) as exc:
        if machine:
            raise Forbidden("resource_not_authorized") from exc
        raise NotFound("app not found") from exc
    return app


def orm_context(admitted: Admission, session: Session) -> Context:
    """Bind admitted slots and a detached App without starting the handler transaction."""
    ctx = Context(
        admitted.subject,
        session,
        admitted.view_args,
        request_id=admitted.request_id,
        trace_id=admitted.trace_id,
        grant_scopes=admitted.grant_scopes,
    )
    ctx._workspace = admitted._workspace
    ctx._workspace_role = admitted._workspace_role
    ctx._caller = admitted._caller.user if admitted._caller is not None else None
    ctx.personal_workspace_ids = admitted.personal_workspace_ids
    ctx.personal_app_ids = admitted.personal_app_ids
    ctx.resource_app_ids = admitted.resource_app_ids
    if admitted._app is not None:
        ctx._app = _handler_app(admitted.app, machine=isinstance(admitted.subject, ResourceAccessSubject))
    return ctx


@with_session
def call_orm_handler(admitted: Admission, session: Session, call: Callable[..., Any]) -> Any:
    """Run an admitted ORM handler in one session, committing on success and rolling back exceptions."""
    return call(ctx=orm_context(admitted, session))
