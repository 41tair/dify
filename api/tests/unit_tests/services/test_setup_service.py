from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import override

import pytest

from services.account.contracts import SetupInput, SetupStatus
from services.init_validation_service import InitValidationService
from services.setup_service import (
    InitializationValidationRequiredError,
    SetupAccountProvisioner,
    SetupAlreadyCompletedError,
    SetupLock,
    SetupService,
)


@dataclass
class Installation:
    setup_at: datetime | None = None
    tenants: bool = False
    reads: int = 0
    tenant_checks: int = 0

    def get_setup_at(self) -> datetime | None:
        self.reads += 1
        return self.setup_at

    def is_setup(self) -> bool:
        return self.get_setup_at() is not None

    def has_tenants(self) -> bool:
        self.tenant_checks += 1
        return self.tenants


@pytest.fixture
def state() -> Installation:
    return Installation()


def _service(
    *, state: Installation, accounts: SetupAccountProvisioner, lock: SetupLock, setup_required: bool
) -> SetupService:
    return SetupService(
        state=state,
        accounts=accounts,
        lock=lock,
        setup_required=setup_required,
        validation=InitValidationService(state=state, setup_required=setup_required, expected_password="secret"),
    )


@dataclass
class Accounts:
    provisioned: SetupInput | None = None
    failure: Exception | None = None

    def provision(self, setup: SetupInput) -> None:
        if self.failure is not None:
            raise self.failure
        assert self.provisioned is None
        self.provisioned = setup


@pytest.fixture
def accounts() -> Accounts:
    return Accounts()


@pytest.fixture
def setup_input() -> SetupInput:
    return SetupInput(
        email="Admin@Example.com",
        name="Admin",
        password="Passw0rd1",
        ip_address="203.0.113.7",
        language="en-US",
    )


@dataclass
class TrackingLock:
    inside: bool = False
    exited: bool = False

    @contextmanager
    def acquire(self) -> Generator[None]:
        self.inside = True
        try:
            yield
        finally:
            self.inside = False
            self.exited = True


@pytest.fixture
def lock() -> TrackingLock:
    return TrackingLock()


class FailingLock:
    def __init__(self, error: Exception) -> None:
        self._error = error

    @contextmanager
    def acquire(self) -> Generator[None]:
        raise self._error
        yield


def test_cloud_status_is_finished_without_reading_persistence(
    state: Installation, accounts: Accounts, lock: TrackingLock
) -> None:
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=False)

    assert service.get_status() == SetupStatus(completed=True)
    assert state.reads == 0


def test_self_hosted_status_is_not_started_without_setup(
    state: Installation, accounts: Accounts, lock: TrackingLock
) -> None:
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    assert service.get_status() == SetupStatus(completed=False)


def test_self_hosted_status_includes_setup_time(state: Installation, accounts: Accounts, lock: TrackingLock) -> None:
    setup_at = datetime(2026, 8, 6, 10, 30)
    state.setup_at = setup_at
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    assert service.get_status() == SetupStatus(completed=True, setup_at=setup_at)


def test_initialize_rejects_existing_setup(
    state: Installation,
    accounts: Accounts,
    lock: TrackingLock,
    setup_input: SetupInput,
) -> None:
    state.setup_at = datetime(2026, 8, 6, 10, 30)
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    with pytest.raises(SetupAlreadyCompletedError):
        service.initialize(setup_input, session_validated=True)

    assert state.tenant_checks == 0
    assert accounts.provisioned is None


def test_initialize_rejects_existing_tenant(
    state: Installation,
    accounts: Accounts,
    lock: TrackingLock,
    setup_input: SetupInput,
) -> None:
    state.tenants = True
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    with pytest.raises(SetupAlreadyCompletedError):
        service.initialize(setup_input, session_validated=True)

    assert accounts.provisioned is None


@pytest.mark.parametrize("persistent_state", ["setup", "tenant"])
def test_initialize_prioritizes_existing_persistent_state_over_validation(
    state: Installation,
    accounts: Accounts,
    lock: TrackingLock,
    setup_input: SetupInput,
    persistent_state: str,
) -> None:
    if persistent_state == "setup":
        state.setup_at = datetime(2026, 8, 6, 10, 30)
    else:
        state.tenants = True
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    with pytest.raises(SetupAlreadyCompletedError):
        service.initialize(setup_input, session_validated=False)

    assert accounts.provisioned is None


def test_initialize_requires_initialization_validation(
    state: Installation,
    accounts: Accounts,
    lock: TrackingLock,
    setup_input: SetupInput,
) -> None:
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    with pytest.raises(InitializationValidationRequiredError):
        service.initialize(setup_input, session_validated=False)

    assert accounts.provisioned is None


def test_initialize_normalizes_email_and_provisions_account(
    state: Installation,
    accounts: Accounts,
    lock: TrackingLock,
    setup_input: SetupInput,
) -> None:
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    service.initialize(setup_input, session_validated=True)

    assert accounts.provisioned == SetupInput(
        email="admin@example.com",
        name="Admin",
        password="Passw0rd1",
        ip_address="203.0.113.7",
        language="en-US",
    )
    assert lock.exited


def test_validated_initialize_reads_and_writes_only_while_holding_lock(
    setup_input: SetupInput,
) -> None:
    lock = TrackingLock()

    class LockedInstallation(Installation):
        @override
        def get_setup_at(self) -> None:
            assert lock.inside

        @override
        def has_tenants(self) -> bool:
            assert lock.inside
            return False

    class LockedAccounts(Accounts):
        @override
        def provision(self, setup: SetupInput) -> None:
            assert lock.inside
            super().provision(setup)

    state = LockedInstallation()
    accounts = LockedAccounts()
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    service.initialize(setup_input, session_validated=True)

    assert lock.exited


def test_initialize_does_not_read_or_write_when_lock_acquisition_fails(
    state: Installation,
    accounts: Accounts,
    setup_input: SetupInput,
) -> None:
    error = TimeoutError("lock acquisition timed out")
    service = _service(
        state=state,
        accounts=accounts,
        lock=FailingLock(error),
        setup_required=True,
    )

    with pytest.raises(TimeoutError, match="lock acquisition timed out") as raised:
        service.initialize(setup_input, session_validated=True)

    assert raised.value is error
    assert state.reads == 0
    assert state.tenant_checks == 0
    assert accounts.provisioned is None


def test_initialize_releases_lock_and_propagates_provision_failure(
    state: Installation,
    accounts: Accounts,
    setup_input: SetupInput,
) -> None:
    lock = TrackingLock()
    error = RuntimeError("provision failed")
    accounts.failure = error
    service = _service(state=state, accounts=accounts, lock=lock, setup_required=True)

    with pytest.raises(RuntimeError, match="provision failed") as raised:
        service.initialize(setup_input, session_validated=True)

    assert raised.value is error
    assert lock.exited
    assert not lock.inside


def test_compensated_setup_marker_does_not_authorize_waiting_browser(
    state: Installation, accounts: Accounts, setup_input: SetupInput
) -> None:
    """A previous attempt may roll back its committed marker before the waiting request acquires the lock."""
    state.setup_at = datetime(2026, 8, 6, 10, 30)

    class CompensatingLock:
        @contextmanager
        def acquire(self) -> Generator[None]:
            state.setup_at = None
            yield

    service = _service(state=state, accounts=accounts, lock=CompensatingLock(), setup_required=True)
    with pytest.raises(InitializationValidationRequiredError):
        service.initialize(setup_input, session_validated=False)

    assert state.reads == 1
    assert accounts.provisioned is None
