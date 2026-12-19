"""Scope configured execution reads consistently across history and tracing."""

from collections.abc import Callable
from dataclasses import dataclass

from machinery.context import AppRequestContext
from models.workflow import WorkflowNodeExecutionModel, WorkflowRun
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from repositories.api_workflow_run_repository import APIWorkflowRunRepository


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowExecutionReaders:
    """Open a configured reader only when the caller has admitted an execution lookup."""

    workflow_runs: Callable[[], APIWorkflowRunRepository]
    node_executions: Callable[[], DifyAPIWorkflowNodeExecutionRepository]


def scoped_workflow_run(reader: APIWorkflowRunRepository, scope: AppRequestContext, run_id: str) -> WorkflowRun | None:
    """Treat a mismatched result from any configured backend as a missing run."""
    run = reader.get_workflow_run_by_id(tenant_id=scope.tenant_id, app_id=scope.app_id, run_id=run_id)
    if run is None or (run.id, run.tenant_id, run.app_id) != (run_id, scope.tenant_id, scope.app_id):
        return None
    return run


def scoped_node_execution(
    reader: DifyAPIWorkflowNodeExecutionRepository, scope: AppRequestContext, execution_id: str
) -> WorkflowNodeExecutionModel | None:
    """Enforce app ownership as well as the node reader's tenant filter."""
    node = reader.get_execution_by_id(execution_id=execution_id, tenant_id=scope.tenant_id)
    if node is None or (node.id, node.tenant_id, node.app_id) != (execution_id, scope.tenant_id, scope.app_id):
        return None
    return node
