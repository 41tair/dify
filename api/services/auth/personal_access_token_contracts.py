"""The verified PAT identity shared with authentication consumers."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class AuthenticatedPersonalToken:
    """Only the verified owner and token metadata leave authentication. None means no expiry."""

    account_id: str
    token_id: str
    expires_at: datetime | None


class PersonalAccessTokenInvalidError(Exception):
    """A bearer does not identify a live PAT and active holder."""


class PersonalAccessTokenSigningKeyUnavailableError(Exception):
    """The server signing key must be initialized before issuing or verifying PATs."""


class PersonalAccessTokenNotFoundError(Exception):
    """No live PAT is owned by the requesting account."""


class PersonalAccessTokenAccessDeniedError(Exception):
    """A newly selected object is unavailable to this account."""
