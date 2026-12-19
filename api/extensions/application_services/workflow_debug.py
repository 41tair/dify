"""Bind editor debugging to the existing generation, trigger and task services."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.generation import AppGenerateService
from adapters.files.access import DatabaseFileAccessController
from adapters.workflow.debug import WorkflowDebugRuntime
from adapters.workflow.debug_forms import DebugForms
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from services.app.console_admission import ConsoleAppAdmission
from services.human_input_delivery_test_service import (
    DeliveryTestRegistry,
    EmailDeliveryTestHandler,
    HumanInputDeliveryTestService,
)
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.workflow.debug import TriggerPolling, WorkflowDebug, WorkflowTasks
from services.workflow_service import WorkflowService


def build_workflow_debug(
    *,
    sessions: sessionmaker[Session],
    generation: AppGenerateService,
    workflows: WorkflowService,
    nodes: DifyAPIWorkflowNodeExecutionRepository,
    retrieval: KnowledgeRetriever,
    admission: ConsoleAppAdmission,
    tasks: WorkflowTasks,
    triggers: TriggerPolling,
) -> WorkflowDebug:
    """Share configured sessions and dispatchers without opening a transaction during composition."""
    delivery = HumanInputDeliveryTestService(DeliveryTestRegistry([EmailDeliveryTestHandler(sessions)]))
    runtime = WorkflowDebugRuntime(
        sessions=sessions,
        engine=generation,
        retrieval=retrieval,
        forms=DebugForms(sessions, delivery),
        access=DatabaseFileAccessController(),
        workflows=workflows,
        nodes=nodes,
    )
    return WorkflowDebug(runtime, triggers, admission, tasks, workflows)
