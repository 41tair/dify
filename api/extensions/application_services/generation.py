"""Compose Console generation with workspace-scoped reads and existing execution and task owners."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.console_runtime import ConsoleRuntime
from adapters.app.generation import AppGenerateService
from adapters.app.instruction_prompts import INSTRUCTION_GENERATE_TEMPLATE_CODE, INSTRUCTION_GENERATE_TEMPLATE_PROMPT
from adapters.app.instructions import LLMGenerator
from adapters.app.workflow_generator import WorkflowGeneratorService
from repositories.app.instructions import InstructionRepository
from services.agent.agent_app_service import AgentAppAccessService
from services.app.console_admission import ConsoleAppAdmission
from services.app.console_generation import ConsoleGeneration, DebugTasks
from services.app.instructions import ConsoleInstructions
from services.feature_service import FeatureService
from tasks.collect_agent_resources_task import enqueue_agent_resource_collection


def build_console_generation(
    *,
    database_client: sessionmaker[Session],
    engine: AppGenerateService,
    tasks: DebugTasks,
    admission: ConsoleAppAdmission,
    agents: AgentAppAccessService,
) -> ConsoleGeneration:
    """Bind both Console entry points to the same execution engine and owner-aware cancellation."""
    return ConsoleGeneration(
        admission=admission,
        tasks=tasks,
        resolve_agent=agents.resolve_runtime_app_id,
        runtime=ConsoleRuntime(
            session_factory=database_client,
            preview_enabled=FeatureService.is_agent_preview_enabled,
            generate=engine.generate,
            collect_resources=enqueue_agent_resource_collection,
        ),
    )


def build_instructions(database_client: sessionmaker[Session]) -> ConsoleInstructions:
    """Bind creation, refinement and model selection to their shared editor implementations."""
    return ConsoleInstructions(
        inputs=InstructionRepository(database_client),
        models=LLMGenerator,
        graphs=WorkflowGeneratorService,
        prompt_template=INSTRUCTION_GENERATE_TEMPLATE_PROMPT,
        code_template=INSTRUCTION_GENERATE_TEMPLATE_CODE,
    )
