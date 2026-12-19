"""Compose the shared version dispatcher from the workflow and frozen form readers."""

from functools import partial

from kombu.exceptions import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_v2.submissions import build_submission_file, enqueue_card_updates, enqueue_resume
from domain.human_input_v2.resolved_form import ResolvedForm
from extensions.application_services.human_input_delivery import build_card_service
from extensions.application_services.human_input_otp import build_email_otp_service
from extensions.ext_redis import RedisClientWrapper
from factories.human_input_v2_form_presentation import refresh_form_file_urls
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from repositories.human_input_v2.submissions import SQLAlchemyFormTransactions
from repositories.workflow.human_input.form_repository import HumanInputFormSubmissionRepository
from services.human_input_service import Form, HumanInputService, ServiceAPIHumanInputService
from services.human_input_v2.form_commands import FormCommands, FormSubmissionV1
from services.human_input_v2.form_queries import FormQueries
from services.human_input_v2.submission_service import HumanInputSubmissionService
from services.web_app_runtime_query_service import WebAppBootstrap, WebAppRuntimeQueryService, WebAppRuntimeRecord

type HumanInputCommands = FormCommands[Form]
type HumanInputForms = FormQueries[Form, ResolvedForm, WebAppRuntimeRecord, WebAppBootstrap]


def build_human_input_forms(
    sessions: sessionmaker[Session],
    apps: AppDefinitionQueryRepository,
    runtime: WebAppRuntimeQueryService,
    redis: RedisClientWrapper,
) -> tuple[HumanInputForms, HumanInputCommands]:
    """Bind the application's database for both versions. Opening a form is deferred until admission."""
    repository = HumanInputFormSubmissionRepository(sessions)
    v1 = HumanInputService(sessions, form_repository=repository)
    service_v1 = ServiceAPIHumanInputService(sessions, form_repository=repository)
    frozen = build_submission_service(session_factory=sessions)
    queries = FormQueries(legacy=v1, frozen=frozen, site=apps.get_form_runtime, bootstrap=runtime.form_bootstrap)
    commands = FormCommands(
        v1=FormSubmissionV1(
            v1.get_form_by_token, v1.ensure_form_active, v1.normalize_form, repository, v1.enqueue_resume
        ),
        service_v1=FormSubmissionV1(
            service_v1.get_form_by_token,
            service_v1.ensure_form_active,
            service_v1.normalize_form,
            repository,
            v1.enqueue_resume,
        ),
        frozen=frozen,
        proof=partial(build_email_otp_service, sessions, redis),
    )
    return queries, commands


def build_submission_service(*, session_factory: sessionmaker[Session]) -> HumanInputSubmissionService:
    """Use the same transaction owner for all recipients and defer external work until called."""
    return HumanInputSubmissionService(
        transactions=SQLAlchemyFormTransactions(session_factory=session_factory),
        refresh=refresh_form_file_urls,
        build_file=build_submission_file,
        enqueue_updates=partial(enqueue_card_updates, build_card_service(session_factory=session_factory)),
        resume=enqueue_resume,
        broker_error=OperationalError,
    )
