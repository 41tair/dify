"""App API keys with tenant scoping and repository-owned transactions."""

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from models.agent import AgentScope
from models.enums import ApiTokenType
from models.model import ApiToken, App
from repositories.agent.agent_app_queries import find_roster_agent_app_id, is_agent_app_access_ready
from services.auth.api_key_contracts import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    ApiKeyRecord,
    ApiKeyResourceNotFoundError,
    AppApiKeyNotReadyError,
)


class AppApiKeyRepository:
    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def resolve_agent_app_id(self, workspace_id: str, agent_id: str) -> str:
        with self._session_factory() as session:
            app_id = find_roster_agent_app_id(session, tenant_id=workspace_id, agent_id=agent_id)
            if app_id is None:
                raise ApiKeyResourceNotFoundError("Agent not found.")
            return app_id

    def list_keys(self, workspace_id: str, app_id: str) -> tuple[ApiKeyRecord, ...]:
        with self._session_factory() as session:
            self._get_app(session, workspace_id, app_id)
            return tuple(self._record(key) for key in session.scalars(self._key_query(workspace_id, app_id)))

    def create_key(self, workspace_id: str, app_id: str, *, max_keys: int, prefix: str) -> ApiKeyRecord:
        """Lock the scoped App before checking readiness and counting historical and current keys.

        An inaccessible App, unpublished Agent or exhausted limit leaves the key set unchanged.
        """
        with self._session_factory.begin() as session:
            app = self._get_app(session, workspace_id, app_id, for_update=True)
            if not is_agent_app_access_ready(session, app):
                raise AppApiKeyNotReadyError
            count = session.scalar(select(func.count()).select_from(self._key_query(workspace_id, app_id).subquery()))
            if count is not None and count >= max_keys:
                raise ApiKeyLimitExceededError(max_keys)
            key = ApiToken(
                tenant_id=workspace_id,
                app_id=app_id,
                type=ApiTokenType.APP,
                token=ApiToken.generate_api_key(prefix, 24, session=session),
            )
            session.add(key)
            session.flush()
            return self._record(key)

    def delete_key(self, workspace_id: str, app_id: str, key_id: str) -> ApiKeyRecord:
        with self._session_factory.begin() as session:
            self._get_app(session, workspace_id, app_id)
            key = session.scalar(self._key_query(workspace_id, app_id).where(ApiToken.id == key_id))
            if key is None:
                raise ApiKeyNotFoundError
            record = self._record(key)
            session.delete(key)
            return record

    @staticmethod
    def _get_app(session: Session, workspace_id: str, app_id: str, *, for_update: bool = False) -> App:
        query = select(App).where(App.id == app_id, App.tenant_id == workspace_id)
        if for_update:
            query = query.with_for_update()
        app = session.scalar(query)
        if app is not None:
            binding = app.agent_app_binding_with_session(session=session, include_archived=True)
            if binding is not None and binding.scope == AgentScope.WORKFLOW_ONLY:
                app = None
        if app is None:
            raise ApiKeyResourceNotFoundError("App not found.")
        return app

    @staticmethod
    def _key_query(workspace_id: str, app_id: str) -> Select[tuple[ApiToken]]:
        # Historical keys have no tenant_id; the owning App is validated first.
        return select(ApiToken).where(
            or_(ApiToken.tenant_id == workspace_id, ApiToken.tenant_id.is_(None)),
            ApiToken.type == ApiTokenType.APP,
            ApiToken.app_id == app_id,
        )

    @staticmethod
    def _record(key: ApiToken) -> ApiKeyRecord:
        return ApiKeyRecord(
            id=key.id, type=key.type, token=key.token, last_used_at=key.last_used_at, created_at=key.created_at
        )
