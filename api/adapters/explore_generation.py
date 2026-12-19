"""Bridge admitted installations and trials to the ORM generation runtime."""

import logging
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from models import Account, App
from runtime_contracts.generation import GenerationResponse, GenerationStream, InvokeFrom
from services.account_errors import AccountNotFoundError
from services.app.definition_contracts import AppDefinitionUnavailableError
from services.app_generate_service import AppGenerateService
from services.conversation_service import ConversationService
from services.entities.explore import ExploreApp, InstalledAppRef, TrialAppRef

logger = logging.getLogger(__name__)


class AppGenerateServiceRuntime:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        app_generation: AppGenerateService,
    ) -> None:
        self._session_factory: sessionmaker[Session] = session_factory
        self._app_generation = app_generation

    def generate(
        self,
        *,
        app: ExploreApp,
        account_id: str,
        args: Mapping[str, object],
        streaming: bool,
    ) -> GenerationResponse:
        """Release app and account reads before the runtime's quota and rate-limit checks."""
        app_model, account = self._load_generation_context(app, account_id, args.get("conversation_id"))
        stream: GenerationStream | None = None
        try:
            with self._session_factory(expire_on_commit=False) as session:
                response: GenerationResponse = self._app_generation.generate(
                    session=session,
                    app_model=app_model,
                    user=account,
                    args=args,
                    invoke_from=InvokeFrom.EXPLORE,
                    streaming=streaming,
                )
                if not isinstance(response, Mapping):
                    stream = response
                session.commit()
                return response
        except BaseException:
            # A failed commit or session close leaves ownership with this adapter.
            if stream is not None:
                try:
                    stream.close()
                except BaseException:
                    logger.warning("Failed to close an undelivered Explore generation stream")
            raise

    def _load_generation_context(
        self, app: ExploreApp, account_id: str, conversation_id: object
    ) -> tuple[App, Account]:
        with self._session_factory(expire_on_commit=False) as session:
            app_model = session.scalar(
                select(App).where(App.id == app.app_id, App.tenant_id == app.app_owner_tenant_id)
            )
            if app_model is None:
                raise AppDefinitionUnavailableError(
                    f"App {app.app_id} no longer exists in tenant {app.app_owner_tenant_id}"
                )
            if isinstance(app, TrialAppRef) and app_model.mode != app.app_mode:
                raise AppDefinitionUnavailableError(
                    f"App {app.app_id} mode changed from {app.app_mode} to {app_model.mode} after admission"
                )
            account = session.get(Account, account_id)
            if account is None:
                raise AccountNotFoundError(f"Account {account_id} no longer exists")

            # Installed chat checks conversation ownership eagerly, before constructing a stream.
            if isinstance(app, InstalledAppRef) and isinstance(conversation_id, str) and conversation_id:
                ConversationService.get_conversation(
                    app_model=app_model,
                    conversation_id=conversation_id,
                    user=account,
                    session=session,
                )
        return app_model, account
