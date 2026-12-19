"""Provider credential checks return only safe diagnostics and provider identity."""

from dataclasses import dataclass
from enum import StrEnum

from domain.human_input_v2.entities import IMProvider


class CredentialTestFailureKind(StrEnum):
    """Provider failures; UNKNOWN is an unclassified provider error response."""

    AUTHENTICATION_REJECTED = "authentication_rejected"
    PERMISSION_DENIED = "permission_denied"
    TENANT_ID_UNAVAILABLE = "tenant_id_unavailable"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class CredentialTestSuccess:
    """Confirmed provider authentication and stable tenant identity."""

    provider: IMProvider
    provider_tenant_id: str


@dataclass(frozen=True, slots=True)
class CredentialTestFailure:
    """Provider rejection with safe guidance and diagnostics supplied by the provider.

    ``provider_request_id`` is absent when the provider did not supply one. Callers must
    not synthesize an identifier or reinterpret the provider's error code.
    """

    kind: CredentialTestFailureKind
    reason: str
    provider_error_code: str | None = None
    missing_permissions: tuple[str, ...] = ()
    http_status: int | None = None
    provider_request_id: str | None = None


class IMProviderError(Exception):
    """A provider operation failed with a message suitable for configuration callers."""


class CredentialTestRejectedError(IMProviderError):
    """Carry an adapter's safe rejection and provider diagnostics to the API boundary."""

    def __init__(self, failure: CredentialTestFailure) -> None:
        super().__init__(failure.reason)
        self.failure = failure


class CredentialTestTimeoutError(IMProviderError):
    """A credential-test request timed out; the original error is its cause."""

    def __init__(self) -> None:
        super().__init__("The provider credential test request timed out.")
