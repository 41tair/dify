"""Adapt the existing authenticated Web Passport result to Connection authority."""

from typing import Protocol

from services.end_user_connections.entities import WebConnectionContext
from services.end_user_connections.errors import ConnectionConfigurationError, ConnectionIdentityError


class ConnectionApp(Protocol):
    """Only these verified app facts are shared by Web Passport and generation callers."""

    @property
    def id(self) -> str: ...
    @property
    def tenant_id(self) -> str: ...
    @property
    def mode(self) -> str: ...


class ConnectionActor(Protocol):
    """Persisted actor ownership. Session and external identifiers never establish Account access."""

    @property
    def id(self) -> str: ...
    @property
    def tenant_id(self) -> str: ...
    @property
    def app_id(self) -> str | None: ...
    @property
    def type(self) -> str: ...
    @property
    def account_id(self) -> str | None: ...


def connection_context_from_web_passport(*, app: ConnectionApp, end_user: ConnectionActor) -> WebConnectionContext:
    """Call only with a verified Web actor or the corresponding generation runtime models.

    This does not verify JWTs or replace Web App entry admission. Personal
    Connection services enforce the deployment's anonymous Connection policy. Do not pass request DTOs here
    or infer an Account from external_user_id, session_id, or workspace membership.
    Service API/Portal identity reconstruction remains their separate entry task.
    """
    if (
        not app.id
        or not app.tenant_id
        or not end_user.id
        or end_user.tenant_id != app.tenant_id
        or end_user.app_id != app.id
        or end_user.type != "browser"
        or end_user.account_id == ""
    ):
        raise ConnectionIdentityError()
    if app.mode not in ("advanced-chat", "workflow"):
        raise ConnectionConfigurationError()
    return WebConnectionContext(
        tenant_id=app.tenant_id,
        app_id=app.id,
        end_user_id=end_user.id,
        account_id=end_user.account_id,
    )
