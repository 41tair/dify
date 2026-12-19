"""Inner EndUser reads and tenant-scoped plugin provisioning."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from models.enums import DEFAULT_END_USER_SESSION_ID, EndUserType
from models.model import EndUser
from services.entities.inner_api import InnerEndUser


def _resolve_in_session(session: Session, *, tenant_id: str, user_id: str | None) -> EndUser:
    """Resolve an untrusted plugin user id as an EndUser in the caller's tenant.

    None or an empty user id selects the anonymous session. Non-anonymous UUIDs
    first match the tenant's EndUser primary key, then fall back to session id;
    text ids match session id only. If no row exists, flush a new EndUser in
    the caller-owned transaction. The caller commits or rolls back and handles
    database failures.
    """
    if not user_id:
        user_id = DEFAULT_END_USER_SESSION_ID
    is_anonymous = user_id == DEFAULT_END_USER_SESSION_ID
    user_model = None

    # Prefer an explicit EndUser UUID. A daemon session UUID must still
    # deduplicate against session_id on the next invocation (see #36736).
    tenant_users = select(EndUser).where(EndUser.tenant_id == tenant_id)
    if not is_anonymous and _is_uuid(user_id):
        user_model = session.scalar(tenant_users.where(EndUser.id == user_id).limit(1))
    if user_model is None:
        user_model = session.scalar(tenant_users.where(EndUser.session_id == user_id).limit(1))

    if user_model is None:
        user_model = EndUser(
            tenant_id=tenant_id,
            type=EndUserType.SERVICE_API,
            _is_anonymous=is_anonymous,
            session_id=user_id,
        )
        session.add(user_model)
        session.flush()
        session.refresh(user_model)
    return user_model


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


class PluginEndUserRepository:
    """Resolve plugin end-user ids without exposing persistence models or sessions."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    @staticmethod
    def _identity(user: EndUser) -> InnerEndUser:
        """Copy a loaded row before the owning session closes, including stored anonymity."""
        return InnerEndUser(
            id=user.id,
            tenant_id=user.tenant_id,
            session_id=user.session_id,
            type=user.type,
            app_id=user.app_id,
            name=user.name,
            external_user_id=user.external_user_id,
            account_id=user.account_id,
            anonymous=user._is_anonymous,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    def find_signed_user(self, user_id: str) -> InnerEndUser | None:
        """The signed global primary key is the only scope supplied by enterprise HMAC."""
        with self._sessions() as session:
            user = session.get(EndUser, user_id)
            return self._identity(user) if user is not None else None

    def resolve(self, tenant_id: str, user_id: str | None) -> InnerEndUser:
        """Return the tenant-bound identity after commit, translating failures only after rollback."""
        try:
            with self._sessions.begin() as session:
                user = _resolve_in_session(session, tenant_id=tenant_id, user_id=user_id)
                return self._identity(user)
        except Exception as exc:
            raise ValueError("user not found") from exc

    def resolve_id(self, tenant_id: str, user_id: str | None) -> str:
        """Resolve a plugin session for Agent file ownership and expose only the committed ID."""
        return self.resolve(tenant_id, user_id).id
