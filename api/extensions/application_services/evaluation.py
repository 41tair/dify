"""Bind evaluation operations to the workspace database, storage and RBAC policy."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from adapters.evaluation.console import EvaluationOperations
from configs import dify_config
from extensions.ext_storage import storage
from repositories.evaluation.sources import EvaluationSources
from services.app.access import resolve_app_run_access_filter
from services.app.console_admission import ConsoleAppVisibility
from services.evaluation.console import EvaluationConsole


@dataclass(frozen=True, slots=True)
class EvaluationServices:
    runs: EvaluationConsole
    operations: EvaluationOperations


def build_evaluations(*, database_client: sessionmaker[Session], apps: ConsoleAppVisibility) -> EvaluationServices:
    """Use the same workspace and account for target visibility, upload reads, and execution."""
    operations = EvaluationOperations(
        database_client,
        lambda workspace, account: (
            resolve_app_run_access_filter(workspace, account) if dify_config.RBAC_ENABLED else None
        ),
    )
    return EvaluationServices(
        runs=EvaluationConsole(
            apps=apps,
            sources=EvaluationSources(database_client),
            commands=operations,
            read_file=lambda key: storage.load_once(key),
        ),
        operations=operations,
    )
