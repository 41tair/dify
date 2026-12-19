"""Resolved request data and declared PAT policy: no fetching, no checking, no
opinion about the shape of the request. `loaders.py` fills a slot once; the
properties hand handlers the non-optional value, and raise when no requirement
on the route loaded it, so a handler can never fetch its way past a missing
declaration.

The subject is a detached view of the verified credential. Only the loaders
materialize its caller when a requirement needs one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi.auth.subjects import Subject
from machinery.context import CallerIdentity, RequestContext
from machinery.logging_context import get_request_id, get_trace_id
from machinery.scope import UNRESTRICTED, IdScope
from models.account import Account, Tenant, TenantAccountRole
from models.model import App, EndUser
from services.entities.upload_file import FileUploadActor, FileUploadContext
from services.run_job import RunPlan

type Caller = Account | EndUser


class RouteContractError(LookupError):
    """A route's declarations and its code disagree: a handler read a slot no
    requirement loaded, read the caller as a type the route does not admit, or
    a requirement asked for a path parameter the route does not carry. Never
    caught on purpose - it only ever means an endpoint was wired wrong.
    """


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
    # Set by the job layer when it starts a graph run as a job; None in stream mode.
    run_plan: RunPlan | None = field(default=None, init=False)
    _app: App | None = field(default=None, init=False)
    _workspace: Tenant | None = field(default=None, init=False)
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
    def workspace(self) -> Tenant:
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
