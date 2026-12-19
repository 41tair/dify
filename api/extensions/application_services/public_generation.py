"""Compose public generation against the shared execution, task and run owners."""

from sqlalchemy.orm import Session, sessionmaker

from services.app.public_generation import PublicGenerationService, PublicTasks
from services.app_generate_service import AppGenerateService
from services.feature_service import FeatureService
from services.web_generation_adapters import PublicGenerationRuntime
from services.workflow.run_queries import RunReader


def build_public_generation(
    *,
    sessions: sessionmaker[Session],
    generation: AppGenerateService,
    tasks: PublicTasks,
    runs: RunReader,
) -> PublicGenerationService:
    """Bind admission policies and scoped execution without opening a database session."""
    return PublicGenerationService(
        runtime=PublicGenerationRuntime(sessions=sessions, generation=generation),
        tasks=tasks,
        runs=runs,
        version_allowed=FeatureService.can_execute_workflow_version,
    )
