"""SQLAlchemy persistence for Web Passport admission and issuance."""

from collections.abc import Callable

from sqlalchemy import Select, and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from models.enums import EndUserType
from models.model import App, EndUser, Site
from repositories.app.public_runtime import active_web_app_stmt
from services.app.audio.contracts import WebAudioAppRef
from services.entities.passport_entities import (
    EndUserRecord,
    WebAppRecord,
    WebPassportApp,
    WebPassportEndUser,
    WebPassportEndUserResolution,
    WebPassportIdentity,
)
from services.web_passport_service import WebPassportUserNotFoundError
from services.webapp_access_query_service import WebAppAccessAppNotFoundError


def _passport_identity_stmt(app_id: str | None, app_code: str, end_user_id: str | None):
    """Read the live site, selected publication and scoped user in one statement."""
    return (
        active_web_app_stmt()
        .where(Site.code == app_code)
        .with_only_columns(App, EndUser)
        .outerjoin(
            EndUser,
            and_(
                EndUser.id == end_user_id,
                EndUser.app_id == App.id,
                EndUser.tenant_id == App.tenant_id,
                EndUser.type == EndUserType.BROWSER,
            ),
        )
        .where(App.id == app_id)
    )


def find_web_audio_app(session: Session, ref: WebAudioAppRef) -> App:
    """Recheck the admitted site, owner and actor after parsing audio. Fail closed on any mismatch."""
    statement = _passport_identity_stmt(ref.app_id, ref.app_code, ref.end_user_id)
    app = session.scalar(
        statement.with_only_columns(App).where(App.tenant_id == ref.tenant_id, EndUser.id.is_not(None))
    )
    if app is None:
        raise WebAppAccessAppNotFoundError()
    return app


def web_passport_identity(app: App, user: EndUser, *, app_code: str) -> WebPassportIdentity:
    """Snapshot a live site and its joined user without reading other tables or retaining either model."""
    if user.app_id != app.id or user.tenant_id != app.tenant_id:
        raise WebPassportUserNotFoundError()
    return WebPassportIdentity(
        app_code=app_code,
        app=WebPassportApp(
            id=app.id,
            tenant_id=app.tenant_id,
            mode=app.mode,
            name=app.name,
            app_model_config_id=app.app_model_config_id,
            workflow_id=app.workflow_id,
            max_active_requests=app.max_active_requests,
            tracing=app.tracing,
        ),
        end_user=WebPassportEndUser(
            id=user.id,
            app_id=app.id,
            tenant_id=app.tenant_id,
            type=user.type,
            account_id=user.account_id,
            session_id=user.session_id,
            external_user_id=user.external_user_id,
            name=user.name,
            anonymous=user._is_anonymous,
        ),
    )


class WebPassportRepository:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        generate_session_id: Callable[[], str],
    ) -> None:
        self._session_factory = session_factory
        self._generate_session_id = generate_session_id

    def get_identity(self, app_id: str, app_code: str, end_user_id: str | None) -> WebPassportIdentity | None:
        """Resolve the live site and actor together, then release the session before policy checks."""
        with self._session_factory() as session:
            row = session.execute(_passport_identity_stmt(app_id, app_code, end_user_id)).one_or_none()
            if row is None:
                return None
            app, user = row
            if user is None:
                raise WebPassportUserNotFoundError()
            return web_passport_identity(app, user, app_code=app_code)

    def get_active_web_app(self, app_code: str) -> WebAppRecord | None:
        stmt = active_web_app_stmt().where(Site.code == app_code).limit(1)
        with self._session_factory() as session:
            row = session.execute(stmt).one_or_none()
        if row is None:
            return None
        site_id, app_id, tenant_id, persisted_app_code = row
        return WebAppRecord(
            site_id=str(site_id),
            app_id=str(app_id),
            tenant_id=str(tenant_id),
            app_code=str(persisted_app_code),
        )

    def is_web_app_active(self, app: WebAppRecord) -> bool:
        with self._session_factory() as session:
            return self._is_web_app_active(session, app)

    def resolve_standard_end_user(
        self,
        app: WebAppRecord,
        session_id: str | None,
    ) -> WebPassportEndUserResolution:
        with self._session_factory.begin() as session:
            if not self._is_web_app_active(session, app):
                return WebPassportEndUserResolution(app_active=False, end_user=None)

            if session_id:
                end_user = self._find_end_user_by_session_id(session, app, session_id)
                if end_user is not None:
                    return WebPassportEndUserResolution(app_active=True, end_user=end_user)
            else:
                session_id = self._generate_unique_session_id(session)

            end_user = self._create_anonymous_end_user(session, app, session_id)
            return WebPassportEndUserResolution(app_active=True, end_user=end_user)

    def resolve_authenticated_end_user(
        self,
        app: WebAppRecord,
        *,
        end_user_id: str | None,
        session_id: str | None,
    ) -> WebPassportEndUserResolution:
        with self._session_factory.begin() as session:
            if not self._is_web_app_active(session, app):
                return WebPassportEndUserResolution(app_active=False, end_user=None)

            end_user = None
            if session_id:
                end_user = self._find_end_user_by_session_id(session, app, session_id)
                if end_user is None:
                    end_user = self._create_anonymous_end_user(session, app, session_id)
            elif end_user_id:
                end_user = self._find_end_user_by_id(session, app, end_user_id)

            return WebPassportEndUserResolution(app_active=True, end_user=end_user)

    def resolve_account_end_user(self, app: WebAppRecord, account_id: str) -> WebPassportEndUserResolution:
        stmt = select(EndUser.id).where(
            EndUser.tenant_id == app.tenant_id,
            EndUser.app_id == app.app_id,
            EndUser.type == EndUserType.BROWSER,
            EndUser.account_id == account_id,
        )
        with self._session_factory.begin() as session:
            if not self._is_web_app_active(session, app):
                return WebPassportEndUserResolution(app_active=False, end_user=None)
            end_user_id = session.scalar(stmt)
            if end_user_id is None:
                try:
                    with session.begin_nested():
                        end_user = EndUser(
                            tenant_id=app.tenant_id,
                            app_id=app.app_id,
                            type=EndUserType.BROWSER,
                            account_id=account_id,
                            _is_anonymous=False,
                            session_id=self._generate_unique_session_id(session),
                        )
                        session.add(end_user)
                        session.flush()
                        end_user_id = end_user.id
                except IntegrityError:
                    # A concurrent first visit may have created the same mapping.
                    end_user_id = session.scalar(stmt.with_for_update())
                    if end_user_id is None:
                        raise
            return WebPassportEndUserResolution(app_active=True, end_user=EndUserRecord(id=end_user_id))

    def _is_web_app_active(self, session: Session, app: WebAppRecord) -> bool:
        stmt = active_web_app_stmt().where(
            Site.code == app.app_code,
            Site.id == app.site_id,
            App.id == app.app_id,
            App.tenant_id == app.tenant_id,
        )
        return session.execute(stmt.limit(1)).one_or_none() is not None

    @staticmethod
    def _guest_ids(app: WebAppRecord) -> Select[tuple[str]]:
        """Only non-account browser identities can be restored by Web Passport hints."""
        return select(EndUser.id).where(
            EndUser.tenant_id == app.tenant_id,
            EndUser.app_id == app.app_id,
            EndUser.type == EndUserType.BROWSER,
            EndUser.account_id.is_(None),
        )

    @classmethod
    def _find_end_user_by_id(cls, session: Session, app: WebAppRecord, end_user_id: str) -> EndUserRecord | None:
        """Resolve an authenticated Web visitor only in the admitted browser scope."""
        persisted_id = session.scalar(cls._guest_ids(app).where(EndUser.id == end_user_id))
        return EndUserRecord(id=persisted_id) if persisted_id is not None else None

    @classmethod
    def _find_end_user_by_session_id(cls, session: Session, app: WebAppRecord, session_id: str) -> EndUserRecord | None:
        """Restore an existing Web visitor without selecting an actor on another channel."""
        end_user_id = session.scalar(cls._guest_ids(app).where(EndUser.session_id == session_id))
        return EndUserRecord(id=end_user_id) if end_user_id is not None else None

    @staticmethod
    def _create_anonymous_end_user(
        session: Session,
        app: WebAppRecord,
        session_id: str,
    ) -> EndUserRecord:
        end_user = EndUser(
            tenant_id=app.tenant_id,
            app_id=app.app_id,
            type=EndUserType.BROWSER,
            _is_anonymous=True,
            session_id=session_id,
        )
        session.add(end_user)
        session.flush()
        return EndUserRecord(id=end_user.id)

    def _generate_unique_session_id(self, session: Session) -> str:
        while True:
            session_id = self._generate_session_id()
            stmt = select(func.count()).select_from(EndUser).where(EndUser.session_id == session_id)
            if not session.scalar(stmt):
                return session_id
