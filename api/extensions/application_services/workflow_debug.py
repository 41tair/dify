"""Bind editor debugging to the existing generation, trigger and task services."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.generation import AppGenerateService
from adapters.files.access import DatabaseFileAccessController
from adapters.workflow.debug import WorkflowDebugRuntime
from adapters.workflow.debug_forms import DebugForms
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
    retrieval: KnowledgeRetriever,
    admission: ConsoleAppAdmission,
    tasks: WorkflowTasks,
    triggers: TriggerPolling,
) -> WorkflowDebug:
    """Share configured sessions and dispatchers without opening a transaction during composition."""
    delivery = HumanInputDeliveryTestService(DeliveryTestRegistry([EmailDeliveryTestHandler(sessions)]))
    runtime = WorkflowDebugRuntime(
        sessions, generation, retrieval, DebugForms(sessions, delivery), DatabaseFileAccessController()
    )
    return WorkflowDebug(runtime, triggers, admission, tasks, WorkflowService)
