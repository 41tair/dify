"""Detached Guest migration facts and failures shared across transfer and admission."""

from collections.abc import Sequence
from dataclasses import dataclass

from runtime_contracts.web_execution import EndUserBusyError
from services.end_user_connections.entities import WebConnectionContext
from services.end_user_connections.errors import ConnectionConflictError, ConnectionError, ConnectionIdentityError
from services.web_passport_service import (
    WebPassportAccessDeniedError,
    WebPassportAuthenticationRequiredError,
    WebPassportNotFoundError,
    WebPassportUnauthorizedError,
)


@dataclass(frozen=True)
class GuestMigrationSource:
    context: WebConnectionContext
    app_code: str
    app_name: str
    connection_count: int
    conversation_count: int
    app_mode: str


@dataclass(frozen=True)
class MigrationCounts:
    connections: int
    conversations: int


@dataclass(frozen=True)
class ConnectionClaimResult:
    index: int
    app_code: str
    access_token: str
    claimed_connections: int
    claimed_conversations: int
    stop_requested_runs: int


class ConnectionClaimUnavailableError(ConnectionError):
    def __init__(self) -> None:
        super().__init__("Guest migration is temporarily unavailable. Please retry.")


class GuestMigrationNotReadyError(ConnectionError):
    def __init__(self) -> None:
        super().__init__("Guest runs are still stopping. Retry the migration.")


@dataclass(frozen=True)
class ConnectionClaimFailure:
    index: int
    error: (
        ConnectionIdentityError
        | EndUserBusyError
        | ConnectionConflictError
        | ConnectionClaimUnavailableError
        | GuestMigrationNotReadyError
        | WebPassportUnauthorizedError
        | WebPassportNotFoundError
        | WebPassportAuthenticationRequiredError
        | WebPassportAccessDeniedError
    )


class ConnectionClaimPreflightError(ConnectionError):
    def __init__(self, failures: Sequence[ConnectionClaimFailure]) -> None:
        super().__init__("Guest migration preflight failed. No resources were transferred.")
        self.failures = tuple(failures)
