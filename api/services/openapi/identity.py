"""Verified OpenAPI identity shared by admission, operation dispatch and MCP."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from constants.oauth_bearer import Scope, SubjectType, TokenType
from services.authorization_server.contracts import StoredGrant
from services.openapi_resource.grant_policy import GRANT_BOUND_SCOPES


@dataclass(frozen=True, slots=True)
class AuthContext:
    """A detached identity without credential material. Subject and
    scopes derive from the token type, never from the row, so a corrupt row
    cannot elevate scope. A token bound to a grant never carries ``Scope.FULL``.
    """

    token_type: TokenType
    # Email, issuer and client may be unavailable on cached or non-OAuth identities.
    subject_email: str | None
    subject_issuer: str | None
    # External and machine credentials have no account.
    account_id: UUID | None
    client_id: str | None
    token_id: UUID
    # None when no expiry was supplied.
    expires_at: datetime | None
    # None means the token is not bound to a grant: `sk-`, `dpat_` and device tokens.
    grant: StoredGrant | None = None

    @property
    def subject_type(self) -> SubjectType:
        return self.token_type.subject

    @property
    def scopes(self) -> frozenset[Scope]:
        if self.grant is not None:
            return GRANT_BOUND_SCOPES
        if self.token_type is TokenType.PERSONAL_ACCESS:
            return frozenset()
        return self.token_type.subject.scopes

    @property
    def end_user_key(self) -> str | None:
        """Return the app-scoped user key without creating a user.

        Accounts have no such key. An absent SSO email is rejected only when a caller is required.
        """
        if self.subject_type is SubjectType.RESOURCE_ACCESS:
            return f"resource-token:{self.token_id}"
        if self.subject_type is SubjectType.EXTERNAL_SSO:
            return self.subject_email or None
        return None
