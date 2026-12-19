"""Compose workflow history with the shared debugging-run reader and agent lifecycle."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow.version_operations import VersionOperations
from repositories.sqlalchemy_api_workflow_run_repository import DifyAPISQLAlchemyWorkflowRunRepository
from repositories.workflow.app_versions import AppVersionRepository
from services.agent.retirement_service import WorkflowAgentRetirementService
from services.workflow.graph_diff import diff_workflows, same_graph
from services.workflow.versions import WorkflowVersions


def build_workflow_versions(
    sessions: sessionmaker[Session],
    runs: DifyAPISQLAlchemyWorkflowRunRepository,
    retirement: WorkflowAgentRetirementService,
) -> WorkflowVersions:
    """Bind the version operations to the supplied infrastructure without opening a session."""
    operations = VersionOperations(sessions, runs, retirement)
    return WorkflowVersions(
        queries=AppVersionRepository(sessions),
        restore=operations.restore,
        inspect_draft=operations.inspect_draft,
        latest_test=operations.latest_test,
        same_graph=same_graph,
        compare=diff_workflows,
    )
