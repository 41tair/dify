"""Application service for first-time Dify setup."""

from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol

from services.account.contracts import SetupInput, SetupStatus
from services.init_validation_service import InitValidationService


class SetupState(Protocol):
    """Read global bootstrap facts in independent short sessions, propagating database failures."""

    def get_setup_at(self) -> datetime | None: ...

    def has_tenants(self) -> bool: ...


class SetupAccountProvisioner(Protocol):
    def provision(self, setup: SetupInput) -> None: ...


class SetupLock(Protocol):
    def acquire(self) -> AbstractContextManager[None]: ...


class SetupAlreadyCompletedError(Exception):
    """Raised when setup has already created persistent installation state."""


class InitializationValidationRequiredError(Exception):
    """Raised when initialization-password validation has not completed."""


class SetupService:
    def __init__(
        self,
        *,
        state: SetupState,
        accounts: SetupAccountProvisioner,
        lock: SetupLock,
        setup_required: bool,
        validation: InitValidationService,
    ) -> None:
        """Bind the installation state and matching validation policy without performing I/O."""
        self._validation = validation
        self._state = state
        self._accounts = accounts
        self._lock = lock
        self._setup_required = setup_required

    def get_status(self) -> SetupStatus:
        """Return public setup progress, skipping persistence on deployments without local setup."""
        if not self._setup_required:
            return SetupStatus(completed=True)

        setup_at = self._state.get_setup_at()
        return SetupStatus(completed=setup_at is not None, setup_at=setup_at)

    def initialize(self, setup: SetupInput, *, session_validated: bool) -> None:
        """Resolve the browser flag before locking, then provision only an empty installation.

        Existing setup or tenants take precedence over missing validation. The setup lock
        serializes the existence checks and provisioning, including failure compensation.
        """
        initialization_validated = self._validation.is_validated(session_validated=session_validated)
        with self._lock.acquire():
            if self._state.get_setup_at() is not None or self._state.has_tenants():
                raise SetupAlreadyCompletedError

            if not initialization_validated:
                raise InitializationValidationRequiredError

            self._accounts.provision(
                SetupInput(
                    email=setup.email.lower(),
                    name=setup.name,
                    password=setup.password,
                    ip_address=setup.ip_address,
                    language=setup.language,
                )
            )
