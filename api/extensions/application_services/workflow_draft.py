"""Workflow draft editing dependencies."""

from sqlalchemy.orm import Session, sessionmaker

from extensions.ext_redis import RedisClientWrapper
from repositories.workflow.draft_repository import WorkflowDraftRepository
from services.agent.retirement_service import WorkflowAgentRetirementService
from services.workflow.draft import WorkflowDraftService
from services.workflow.draft_creation_lock import draft_creation_lease
from services.workflow.draft_preparation import prepare_draft


def build_workflow_drafts(
    *,
    database_client: sessionmaker[Session],
    redis: RedisClientWrapper,
    retirement: WorkflowAgentRetirementService,
) -> WorkflowDraftService:
    """Wire the editor to the supplied SQL, Redis and post-commit Agent dependencies."""
    return WorkflowDraftService(
        store=WorkflowDraftRepository(database_client),
        prepare=prepare_draft,
        creation_lease=lambda app: draft_creation_lease(redis, tenant_id=app.tenant_id, app_id=app.app_id),
        retire_agents=retirement.retire_unowned,
    )
