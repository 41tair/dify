"""Compose the shared version dispatcher from the workflow and frozen form readers."""

from sqlalchemy.orm import Session, sessionmaker

from core.human_input_v2.resolved_form import ResolvedForm
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from repositories.workflow.human_input.form_repository import HumanInputFormSubmissionRepository
from services.human_input_service import Form, HumanInputService
from services.human_input_v2.form_queries import FormQueries
from services.human_input_v2.submission_service import HumanInputSubmissionService
from services.web_app_runtime_query_service import WebAppBootstrap, WebAppRuntimeQueryService, WebAppRuntimeRecord

type HumanInputForms = FormQueries[Form, ResolvedForm, WebAppRuntimeRecord, WebAppBootstrap]


def build_human_input_forms(
    sessions: sessionmaker[Session], apps: AppDefinitionQueryRepository, runtime: WebAppRuntimeQueryService
) -> HumanInputForms:
    """Bind the application's database for both versions. Opening a form is deferred until admission."""
    return FormQueries(
        legacy=HumanInputService(sessions, form_repository=HumanInputFormSubmissionRepository(sessions)),
        frozen=HumanInputSubmissionService(session_factory=sessions),
        site=apps.get_form_runtime,
        bootstrap=runtime.form_bootstrap,
    )
