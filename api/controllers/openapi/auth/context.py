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
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.session import with_session
from controllers.openapi.auth.admission import Admission, AppCallerContext, RouteContractError
from controllers.openapi.auth.login import Caller
from controllers.openapi.auth.subjects import ResourceAccessSubject, Subject
from machinery.context import CallerIdentity, RequestContext
from machinery.logging_context import get_request_id, get_trace_id
from machinery.scope import UNRESTRICTED, IdScope
from models.account import Account, TenantAccountRole
from models.enums import AppStatus
from models.model import App, EndUser
from services.app_service import AppService
from services.entities.upload_file import FileUploadActor, FileUploadContext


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
    # None means the endpoint has not opted into PAT access; PAT admission must deny it.
    pat_policy: PersonalAccessTokenPolicy | None = field(default=None, kw_only=True)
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
        return _narrowed(self.caller, Account)

    @property
    def end_user(self) -> EndUser:
        return _narrowed(self.caller, EndUser)


def prepare_stream_job(ctx: Context | AppCallerContext) -> tuple[AppCallerContext, Callable[[], None] | None]:
    """Release any legacy reconnect read transaction before launch and again before waiting."""
    if isinstance(ctx, AppCallerContext):
        return ctx, None
    caller = AppCallerContext(
        tenant_id=ctx.app.tenant_id,
        app_id=ctx.app.id,
        mode=ctx.app.mode,
        caller_id=ctx.caller.id,
        caller_role=ctx.subject.caller_role,
        resource_access=isinstance(ctx.subject, ResourceAccessSubject),
    )
    end_read_transaction(ctx)
    return caller, lambda: end_read_transaction(ctx)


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
    ctx.session.commit()


def _loaded[T](value: T | None, name: str) -> T:
    if value is None:
        raise _missing(name)
    return value


def _missing(name: str) -> RouteContractError:
    return RouteContractError(f"{name} was not loaded: no requirement on this route asked for it")


def _narrowed[C: Caller](caller: Caller, expected: type[C]) -> C:
    if not isinstance(caller, expected):
        raise RouteContractError(
            f"the caller is a {type(caller).__name__}, not the {expected.__name__} this handler reads"
        )
    return caller


def orm_context(admitted: Admission, session: Session) -> Context:
    """Bind only admitted slots to the handler transaction. Recheck app ownership before exposing an attached model."""
    ctx = Context(
        admitted.subject,
        session,
        admitted.view_args,
        request_id=admitted.request_id,
        trace_id=admitted.trace_id,
        pat_policy=admitted.pat_policy,
        grant_scopes=admitted.grant_scopes,
    )
    ctx._workspace = admitted._workspace
    ctx._workspace_role = admitted._workspace_role
    ctx._caller = admitted._caller.user if admitted._caller is not None else None
    ctx.personal_workspace_ids = admitted.personal_workspace_ids
    ctx.personal_app_ids = admitted.personal_app_ids
    ctx.resource_app_ids = admitted.resource_app_ids
    if admitted._app is not None:
        selected = admitted.app
        app = AppService.get_app_in_workspace(tenant_id=selected.tenant_id, app_id=selected.app_id, session=session)
        machine = isinstance(admitted.subject, ResourceAccessSubject)
        if app is None or app.status != AppStatus.NORMAL or (machine and not app.enable_api):
            if machine:
                raise Forbidden("resource_not_authorized")
            raise NotFound("app not found")
        ctx._app = app
    return ctx


@with_session
def call_orm_handler(admitted: Admission, session: Session, call: Callable[..., Any]) -> Any:
    """Run an admitted ORM handler in one session, committing on success and rolling back exceptions."""
    return call(ctx=orm_context(admitted, session))
