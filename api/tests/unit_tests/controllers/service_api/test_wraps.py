"""Public admission behavior against persisted credentials and real Flask identities."""

from uuid import uuid4

import pytest
from flask import Flask
from flask_login import LoginManager, current_user
from sqlalchemy import Engine, inspect
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import Forbidden

from controllers.common.errors import UnauthorizedError
from controllers.service_api.wraps import FetchUserArg, WhereisUserArg, validate_app_token
from extensions.ext_application_services import ApplicationServices
from extensions.ext_database import db
from models import Account, Tenant, TenantAccountJoin
from models.account import TenantAccountRole
from models.enums import ApiTokenType
from models.model import ApiToken, App, AppMode, EndUser


@pytest.mark.parametrize("separator", ["\u00a0", "\u001c", "\u000b", "\u2003"])
def test_non_http_whitespace_never_resolves_resource_token(app: Flask, separator: str) -> None:
    """Without services installed, malformed headers still terminate at the parser."""
    with (
        app.test_request_context("/", headers={"Authorization": f"Bearer{separator}sk-token"}),
        pytest.raises(UnauthorizedError),
    ):
        validate_app_token(lambda: "ok")()


@pytest.fixture
def admitted_app(
    app: Flask,
    application_service_graph: ApplicationServices,
    sqlite_engine: Engine,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> App:
    """Bind a historical key without a tenant and a workspace owner to the real application graph."""
    LoginManager(app)
    app.extensions["application_services"] = application_service_graph
    monkeypatch.setitem(db._app_engines, app, {None: sqlite_engine})
    tenant = Tenant(name="Workspace")
    owner = Account(name="Owner", email="owner@example.org")
    model = App(tenant_id=tenant.id, name="App", mode=AppMode.CHAT, enable_site=False, enable_api=True)
    with sqlite_session_factory.begin() as session:
        session.add_all(
            [
                tenant,
                owner,
                model,
                TenantAccountJoin(tenant_id=tenant.id, account_id=owner.id, role=TenantAccountRole.OWNER),
                ApiToken(app_id=model.id, type=ApiTokenType.APP, token="app-historical"),
                ApiToken(app_id=model.id, tenant_id=str(uuid4()), type=ApiTokenType.APP, token="app-foreign"),
            ]
        )
    return model


@pytest.mark.parametrize("source", list(WhereisUserArg))
def test_user_sources_do_not_hold_a_request_connection(app: Flask, admitted_app: App, source: WhereisUserArg) -> None:
    """Each declared source supplies the external ID. Login and handler run without a request transaction."""

    @validate_app_token(fetch_user_arg=FetchUserArg(fetch_from=source, required=True))
    def view(*, app_model: App, end_user: EndUser) -> str:
        assert inspect(app_model).detached
        assert app_model.id == admitted_app.id == end_user.app_id
        assert current_user.id == end_user.id
        assert not db.session().in_transaction()
        return end_user.session_id

    app.add_url_rule("/", view_func=view, methods=["POST"])
    with app.test_request_context(
        "/?user=query",
        method="POST",
        headers={"Authorization": "Bearer app-historical"},
        json={"user": "json"} if source == WhereisUserArg.JSON else None,
        data={"user": "form"} if source == WhereisUserArg.FORM else None,
    ):
        assert app.dispatch_request() == source.value


def test_owner_login_is_scoped_without_request_reads(app: Flask, admitted_app: App) -> None:
    """An owner identity is available to the handler even after the admission reads have closed."""

    @validate_app_token
    def view(*, app_model: App) -> str:
        assert current_user.current_tenant_id == admitted_app.tenant_id
        assert current_user.role == TenantAccountRole.OWNER
        assert not db.session().in_transaction()
        return app_model.id

    app.add_url_rule("/", view_func=view)
    with app.test_request_context("/", headers={"Authorization": "Bearer app-historical"}):
        assert app.dispatch_request() == admitted_app.id


def test_foreign_key_cannot_use_historical_fallback(app: Flask, admitted_app: App) -> None:
    """A supplied tenant is authoritative even when a valid app exists under a different tenant."""
    with (
        app.test_request_context("/", headers={"Authorization": "Bearer app-foreign"}),
        pytest.raises(Forbidden, match="The app no longer exists"),
    ):
        validate_app_token(lambda: "unexpected")()


class TestFetchUserArg:
    def test_fetch_user_arg_defaults(self) -> None:
        arg = FetchUserArg(fetch_from=WhereisUserArg.JSON)

        assert arg.fetch_from == WhereisUserArg.JSON
        assert arg.required is False

    def test_fetch_user_arg_required(self) -> None:
        arg = FetchUserArg(fetch_from=WhereisUserArg.QUERY, required=True)

        assert arg.fetch_from == WhereisUserArg.QUERY
        assert arg.required is True
