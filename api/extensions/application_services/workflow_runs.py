"""Bind workflow history, replay reads and the output inspector to the same application database."""

from dataclasses import dataclass
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from adapters import workflow_inspector
from adapters.workflow.run_history import WorkflowRunHistory
from adapters.workflow_replay import WorkflowEventSource
from configs import dify_config
from extensions.application_services.rbac import rbac_admission
from repositories.agent.workflow_binding import WorkflowAgentBindingResolver
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from repositories.sqlalchemy_api_workflow_run_repository import DifyAPISQLAlchemyWorkflowRunRepository
from services.rbac.resource_queries import ResourceQueryService
from services.workflow import inspector_events
from services.workflow.events import WorkflowEventService
from services.workflow.node_output_inspector_service import NodeOutputInspectorService
from services.workflow.run_queries import RunReader
from services.workflow_run_service import WorkflowRunService, source_access


@dataclass(frozen=True, slots=True)
class WorkflowRunServices:
    history: WorkflowRunService
    events: WorkflowEventService
    reader: RunReader
    inspector: NodeOutputInspectorService


def build_workflow_runs(
    *, sessions: sessionmaker[Session], nodes: DifyAPIWorkflowNodeExecutionRepository, resources: ResourceQueryService
) -> WorkflowRunServices:
    """Bind the existing run and node query owners without opening a transaction or subscription."""
    reader = WorkflowRunHistory(
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(session_maker=sessions),
        node_executions=nodes,
        session_factory=sessions,
    )
    check_source = partial(source_access, admission=rbac_admission, resources=resources)
    return WorkflowRunServices(
        history=WorkflowRunService(
            queries=reader,
            source_access=check_source,
            app_web_url=dify_config.APP_WEB_URL,
        ),
        reader=reader,
        events=WorkflowEventService(
            reader=reader, source=WorkflowEventSource(sessions, reader, nodes), source_access=check_source
        ),
        inspector=NodeOutputInspectorService(
            reader=reader,
            declarations=partial(workflow_inspector.declared_outputs, WorkflowAgentBindingResolver(sessions)),
            preview_url=workflow_inspector.resolve_preview_url,
            subscribe=inspector_events.subscribe,
        ),
    )
