"""Adapt admitted Web and Service API values to the model methods still used by the generation runtime."""

from collections.abc import Mapping

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.generation import AppGenerateService
from adapters.generation_session import run_generation
from models.enums import EndUserType
from models.model import App, AppMode, EndUser
from runtime_contracts.generation import GenerationResponse, InvokeFrom
from services.conversation_service import ConversationService
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser
from services.errors.conversation import GenerationScopeMismatchError


def web_generation_models(app: WebPassportApp, user: WebPassportEndUser) -> tuple[App, EndUser]:
    """Use only the authorized publication and actor, without a second lookup or any persistence.

    The generation runtime needs App configuration methods and dispatches by actor class.
    Mixed app or tenant scopes raise ValueError before either input is built.
    These transient inputs must never be saved. Neither is a source for rechecking live access.
    """
    if app.id != user.app_id or app.tenant_id != user.tenant_id:
        raise GenerationScopeMismatchError("Web generation requires a matching app and end user.")
    return (
        App(
            id=app.id,
            tenant_id=app.tenant_id,
            mode=AppMode(app.mode),
            name=app.name,
            enable_site=app.enable_site,
            enable_api=app.enable_api,
            app_model_config_id=app.app_model_config_id,
            workflow_id=app.workflow_id,
            max_active_requests=app.max_active_requests,
            tracing=app.tracing,
        ),
        EndUser(
            id=user.id,
            app_id=user.app_id,
            tenant_id=user.tenant_id,
            type=EndUserType(user.type),
            session_id=user.session_id,
            account_id=user.account_id,
            external_user_id=user.external_user_id,
            name=user.name,
            _is_anonymous=user.anonymous,
        ),
    )


class PublicGenerationRuntime:
    def __init__(self, *, sessions: sessionmaker[Session], generation: AppGenerateService) -> None:
        """Use the composed session factory and the shared execution runtime."""
        self._sessions = sessions
        self._generation = generation

    def generate(
        self,
        *,
        app: WebPassportApp,
        actor: WebPassportEndUser,
        args: Mapping[str, object],
        invoke_from: InvokeFrom,
        streaming: bool,
    ) -> GenerationResponse:
        """Check supplied chat ownership before taking a quota slot or opening a stream."""
        model, user = web_generation_models(app, actor)
        conversation_id = args.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            with self._sessions(expire_on_commit=False) as read:
                ConversationService.get_conversation(
                    app_model=model, conversation_id=conversation_id, user=user, session=read
                )
        return run_generation(
            self._sessions,
            lambda session: self._generation.generate(
                session=session, app_model=model, user=user, args=args, invoke_from=invoke_from, streaming=streaming
            ),
        )
