"""Compose Agent App use cases against the per-test SQLite database."""

import pytest
from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.agent import (
    AgentAppServices,
    build_agent_app_repository,
    build_agent_app_services,
    build_workspace_skill_reader,
)
from repositories.agent.agent_roster_repository import SQLAlchemyAgentRosterRepository
from repositories.file.file_grant_repository import FileGrantRepository
from services.file_request_service import FileRequestService
from tests.helpers.unit.rbac_fakes import RBACDomain


@pytest.fixture
def agent_app_services(sqlite_session_factory: sessionmaker[Session], rbac_domain: RBACDomain) -> AgentAppServices:
    return build_agent_app_services(
        workspace_skills=build_workspace_skill_reader(database_client=sqlite_session_factory),
        database_client=sqlite_session_factory,
        rbac_members=rbac_domain.rbac.members,
        roster=SQLAlchemyAgentRosterRepository(session_factory=sqlite_session_factory),
        apps=build_agent_app_repository(database_client=sqlite_session_factory),
        config_files=FileGrantRepository(session_factory=sqlite_session_factory),
        file_requests=FileRequestService(),
    )
