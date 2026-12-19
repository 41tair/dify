"""Request-local admission state. Only detached values may be passed to identity handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi.auth.subjects import ResourceAccessSubject, Subject
from enums.account import TenantAccountRole
from enums.creator import CreatorUserRole
from machinery.context import AppRequestContext, CallerIdentity, RequestContext
from machinery.logging_context import get_request_id, get_trace_id
from machinery.scope import UNRESTRICTED, IdScope
from services.app.service_api_contracts import ServiceApiAppRecord
from services.entities.upload_file import FileUploadActor, FileUploadContext
from services.workspace.contracts import WorkspaceSnapshot

if TYPE_CHECKING:
    from controllers.openapi.auth.login import Login


class RouteContractError(LookupError):
    """A handler read a value that its declared requirements never resolved."""


@dataclass(frozen=True, slots=True)
class IdentityContext:
    """Stable login and scopes for account and discovery operations. Workspace is absent on unscoped routes."""

    subject: Subject
    caller_identity: CallerIdentity
    workspace: WorkspaceSnapshot | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AppCallerContext(AppRequestContext):
    """The resolved account or app end user. An end user's ID differs from the login token ID."""

    caller_id: str
    caller_role: CreatorUserRole
    mode: str
    resource_access: bool = False

    @property
    def uploader(self) -> FileUploadContext:
        return FileUploadContext(
            actor=FileUploadActor(id=self.caller_id, creator_role=self.caller_role), tenant_id=self.tenant_id
        )


@dataclass
class Admission:
    """Cache only successful route resolutions. The optional Flask login is private to dispatch."""

    subject: Subject
    view_args: Mapping[str, str]
    grant_scopes: frozenset[Scope] = field(kw_only=True)
    pat_policy: PersonalAccessTokenPolicy | None = field(default=None, kw_only=True)
    request_id: str = field(default_factory=get_request_id)
    trace_id: str | None = field(default_factory=get_trace_id)
    resource_app_ids: frozenset[str] | None = field(default=None, init=False)
    personal_workspace_ids: IdScope = field(default=UNRESTRICTED, init=False)
    personal_app_ids: IdScope = field(default=UNRESTRICTED, init=False)
    _app: ServiceApiAppRecord | None = field(default=None, init=False)
    _workspace: WorkspaceSnapshot | None = field(default=None, init=False)
    _workspace_role: TenantAccountRole | None = field(default=None, init=False)
    _caller: Login | None = field(default=None, init=False)

    @property
    def identity(self) -> IdentityContext:
        """Project the admitted scopes without a login model, session or further reads."""
        caller = CallerIdentity(
            request_id=self.request_id,
            trace_id=self.trace_id,
            account_id=str(self.subject.account_id or self.subject.token_id),
            resource_app_ids=self.resource_app_ids,
            personal_app_ids=self.personal_app_ids,
            personal_workspace_ids=self.personal_workspace_ids,
        )
        workspace = self._workspace
        if workspace is not None and self._workspace_role is not None:
            workspace = replace(workspace, role=self._workspace_role.value)
        return IdentityContext(self.subject, caller, workspace)

    @property
    def app_caller(self) -> AppCallerContext:
        """Require an app, its authorized workspace and the mounted caller without performing more reads."""
        if self._caller is None or self.workspace.id != self.app.tenant_id:
            raise RouteContractError("app caller requires a resolved user and its app workspace")
        return AppCallerContext(
            tenant_id=self.workspace.id,
            app_id=self.app.app_id,
            caller_role=self.subject.caller_role,
            caller_id=self._caller.caller_id,
            mode=self.app.mode,
            resource_access=isinstance(self.subject, ResourceAccessSubject),
        )

    @property
    def request_context(self) -> RequestContext:
        """Require a resolved workspace and return its stable request identity."""
        identity = self.identity.caller_identity.in_workspace(self.workspace.id)
        return identity._replace(interface_language=self._caller.interface_language) if self._caller else identity

    @property
    def app(self) -> ServiceApiAppRecord:
        """Return the previously selected app or fail a misdeclared route."""
        if self._app is None:
            raise RouteContractError("app was not loaded: no requirement on this route asked for it")
        return self._app

    @property
    def workspace(self) -> WorkspaceSnapshot:
        """Return the previously selected workspace or fail a misdeclared route."""
        if self._workspace is None:
            raise RouteContractError("workspace was not loaded: no requirement on this route asked for it")
        return self._workspace
