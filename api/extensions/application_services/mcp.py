"""Compose app publication and request execution with the same scoped server repository."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.mcp_generation import MCPGeneration, verify_identity
from repositories.app.mcp_server_repository import AppMCPServerRepository
from repositories.app_scoped_end_user_repository import AppScopedEndUserRepo
from services.app.mcp_runtime import AppMCPRuntime
from services.app.mcp_server_service import AppMCPServerService
from services.app_generate_service import AppGenerateService
from services.feature_service import FeatureService


def build_app_mcp(
    database_client: sessionmaker[Session], generation: AppGenerateService
) -> tuple[AppMCPServerService, AppMCPRuntime]:
    """Bind publication, identity checks and execution without database or network I/O."""
    servers = AppMCPServerRepository(session_factory=database_client)
    runtime = AppMCPRuntime(
        servers=servers,
        users=AppScopedEndUserRepo(session_factory=database_client),
        forwarding_enabled=FeatureService.is_mcp_identity_forwarding_enabled,
        verify=verify_identity,
        generate=MCPGeneration(database_client, generation).generate,
    )
    return AppMCPServerService(servers=servers), runtime
