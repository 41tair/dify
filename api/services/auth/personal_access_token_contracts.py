"""Account PAT records and failures shared by admission, persistence and management."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from libs.datetime_utils import naive_utc_now
from machinery.scope import UNRESTRICTED, IdScope


class PersonalAccessTokenNotFoundError(Exception):
    """No live PAT is owned by the requesting account."""


class PersonalAccessTokenExpiredError(Exception):
    """An expired PAT cannot be copied or edited."""


class PersonalAccessTokenCreateConflictError(Exception):
    """An idempotency key was reused for a different or revoked creation."""


class PersonalAccessTokenAccessDeniedError(Exception):
    """A newly selected object is unavailable to this account."""


class PersonalAccessTokenUpdateConflictError(Exception):
    """Another edit changed the PAT since this draft was loaded."""


class PersonalAccessTokenInvalidError(Exception):
    """A bearer does not identify a live PAT and active holder."""


class PersonalAccessTokenSigningKeyUnavailableError(Exception):
    """The server signing key must be initialized before issuing or verifying PATs."""


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenGrant:
    """Discovery filters: ``UNRESTRICTED`` leaves that domain unrestricted by the
    PAT; an empty set denies every object; a nonempty set permits only those IDs.
    Current account permissions remain mandatory for all three cases.
    """

    app_ids: IdScope = UNRESTRICTED
    workspace_ids: IdScope = UNRESTRICTED


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenResourceRef:
    resource_type: Literal["app", "dataset", "app_deployment"]
    resource_id: str


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenScopes:
    resource_mode: Literal["all", "selected", "none"] = "all"
    resources: tuple[PersonalAccessTokenResourceRef, ...] = ()
    workspace_mode: Literal["all", "selected", "none"] = "all"
    workspace_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenResourceView:
    resource_type: str
    resource_id: str
    workspace_id: str
    display_name: str
    workspace_name: str
    available: bool
    reason: str | None
    maintainer: str | None = None
    api_enabled: bool = True
    parent_app_id: str | None = None
    display_name_snapshot: str = ""
    workspace_name_snapshot: str = ""
    app_deployments: tuple[PersonalAccessTokenResourceView, ...] = ()


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenWorkspaceView:
    workspace_id: str
    display_name: str
    available: bool
    reason: str | None
    role: str | None = None


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenResourcePage:
    data: tuple[PersonalAccessTokenResourceView, ...]
    next_cursor: int | None

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenWorkspacePage:
    data: tuple[PersonalAccessTokenWorkspaceView, ...]
    next_cursor: int | None

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenSummary:
    id: str
    name: str
    secret_last_four: str
    created_at: datetime
    expires_at: datetime | None
    resource_scope_mode: str
    workspace_scope_mode: str
    version: int = 1
    has_access_issue: bool = False
    last_used_at: datetime | None = None
    resource_count: int = 0
    workspace_count: int = 0
    unavailable_count: int = 0

    @property
    def status(self) -> Literal["active", "expired", "access_issue"]:
        if self.expires_at is not None and self.expires_at <= naive_utc_now():
            return "expired"
        return "access_issue" if self.has_access_issue else "active"


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenDetails:
    token: PersonalAccessTokenSummary
    resources: tuple[PersonalAccessTokenResourceView, ...]
    workspaces: tuple[PersonalAccessTokenWorkspaceView, ...]


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenRecord:
    summary: PersonalAccessTokenSummary
    account_id: str
    secret_digest: str = field(repr=False)
    creation_key: str | None = None
    creation_fingerprint: str | None = None
    scopes: PersonalAccessTokenScopes = PersonalAccessTokenScopes()
    validated_resources: tuple[PersonalAccessTokenResourceView, ...] = field(default=(), repr=False)
    # Populated by store reads (`get`/`authenticate`); empty on create inputs.
    resource_workspace_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenDeploymentSnapshot:
    current_workspace_id: str | None
    resources: tuple[PersonalAccessTokenResourceView, ...]


class PersonalAccessTokenCatalogUnavailableError(Exception):
    """Deployment metadata could not be checked; this is not permission loss."""


@dataclass(frozen=True, slots=True)
class PersonalAccessTokenCreateResult:
    token: PersonalAccessTokenSummary
    secret: str | None


@dataclass(frozen=True, slots=True)
class AuthenticatedPersonalToken:
    """Only the verified owner and token metadata leave authentication. None means no expiry."""

    account_id: str
    token_id: str
    expires_at: datetime | None
