"""Compose the initial installation and its password gate against the same state."""

from sqlalchemy.orm import Session, sessionmaker

from extensions.ext_redis import RedisClientWrapper
from repositories.installation_state_repository import InstallationStateRepository
from services.account.adapters import InstallationTelemetryGateway
from services.account.service import AccountService, AccountSetupProvisioner
from services.init_validation_service import InitValidationService
from services.setup_adapters import RedisSetupLock
from services.setup_service import SetupService
from services.workspace.provisioning_service import WorkspaceProvisioningService


def build_installation_services(
    *,
    database_client: sessionmaker[Session],
    accounts: AccountService,
    workspaces: WorkspaceProvisioningService,
    redis: RedisClientWrapper,
    setup_required: bool,
    initialization_password: str,
) -> tuple[SetupService, InitValidationService]:
    """Given deployment settings and provisioners, bind both services without opening a transaction."""
    state = InstallationStateRepository(session_factory=database_client)
    validation = InitValidationService(
        state=state,
        setup_required=setup_required,
        expected_password=initialization_password,
    )
    setup = SetupService(
        state=state,
        accounts=AccountSetupProvisioner(
            accounts=accounts,
            workspaces=workspaces,
            installation=state,
            telemetry=InstallationTelemetryGateway(session_factory=database_client),
        ),
        lock=RedisSetupLock(client=redis),
        setup_required=setup_required,
        validation=validation,
    )
    return setup, validation
