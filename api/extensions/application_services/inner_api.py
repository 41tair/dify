"""Share the workspace, end-user and file adapters across inner admission and Agent requests."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.agent import build_agent_file_request_service
from repositories.plugin_end_user_repository import PluginEndUserRepository
from repositories.workspace.workspace_repository import WorkspaceRepository
from services.agent.file_request_service import AgentFileRequestService
from services.file_request_service import FileRequestService
from services.inner_api.admission import InnerApiAdmission


@dataclass(frozen=True, slots=True)
class InnerApiServices:
    admission: InnerApiAdmission
    files: FileRequestService
    agent_files: AgentFileRequestService


def build_inner_api_services(
    *, database_client: sessionmaker[Session], workspaces: WorkspaceRepository
) -> InnerApiServices:
    """Wire the inner callers to one set of adapters without opening a session."""
    users = PluginEndUserRepository(database_client)
    files = FileRequestService()
    return InnerApiServices(
        admission=InnerApiAdmission(tenant_id_for=workspaces.resolve_id, users=users),
        files=files,
        agent_files=build_agent_file_request_service(users=users, workspaces=workspaces, files=files),
    )
