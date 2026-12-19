"""Bridge pure installed app requests to the existing generation runtime."""

from collections.abc import Mapping
from typing import override

from sqlalchemy.orm import Session, sessionmaker

from adapters.generation_session import run_generation
from models import Account, App
from runtime_contracts.generation import GenerationResponse, InvokeFrom
from services.account_errors import AccountNotFoundError
from services.app.definition_contracts import AppDefinitionUnavailableError
from services.app_generate_service import AppGenerateService
from services.conversation_service import ConversationService
from services.installed_app_generation_service import InstalledAppGenerationRuntime


class AppGenerateServiceRuntime(InstalledAppGenerationRuntime):
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        app_generation: AppGenerateService,
    ) -> None:
        self._session_factory: sessionmaker[Session] = session_factory
        self._app_generation = app_generation

    @override
    def generate(
        self,
        *,
        app_id: str,
        account_id: str,
        args: Mapping[str, object],
        streaming: bool,
    ) -> GenerationResponse:
        conversation_id = args.get("conversation_id")
        app, account = self._load_generation_context(
            app_id=app_id,
            account_id=account_id,
            conversation_id=conversation_id if isinstance(conversation_id, str) else None,
        )
        return run_generation(
            self._session_factory,
            lambda session: self._app_generation.generate(
                session=session,
                app_model=app,
                user=account,
                args=args,
                invoke_from=InvokeFrom.EXPLORE,
                streaming=streaming,
            ),
        )

    def _load_generation_context(
        self, *, app_id: str, account_id: str, conversation_id: str | None = None
    ) -> tuple[App, Account]:
        with self._session_factory(expire_on_commit=False) as read_session:
            app = read_session.get(App, app_id)
            if app is None:
                raise AppDefinitionUnavailableError(f"App {app_id} no longer exists")
            account = read_session.get(Account, account_id)
            if account is None:
                raise AccountNotFoundError(f"Account {account_id} no longer exists")

            # Resolve the validated chat conversation before a streaming generator
            # is created, preserving the legacy eager 404 and ownership checks.
            if conversation_id:
                ConversationService.get_conversation(
                    app_model=app,
                    conversation_id=conversation_id,
                    user=account,
                    session=read_session,
                )
        return app, account
