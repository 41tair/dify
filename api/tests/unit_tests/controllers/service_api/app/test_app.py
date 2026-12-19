"""Service API resources exercised through bearer admission, owner login and real app queries."""

from uuid import uuid4

import pytest
from flask import Flask
from flask_login import current_user, user_logged_in
from sqlalchemy import delete, text
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, Unauthorized

from controllers.service_api.app.app import AppInfoApi, AppMetaApi, AppParameterApi
from controllers.service_api.app.error import AgentNotPublishedError, AppUnavailableError
from controllers.service_api.app.site import AppSiteApi
from extensions.ext_database import db
from machinery.context import AppRequestContext
from models.account import Tenant, TenantAccountJoin, TenantAccountRole, TenantStatus
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from models.enums import CustomizeTokenStrategy
from models.model import App, AppMode, AppModelConfig, IconType, Site

_HEADERS = {"Authorization": "Bearer token"}


def test_get_parameters(app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session) -> None:
    model = sqlite_session.get_one(App, admitted_resource.app_id)
    config = AppModelConfig(app_id=model.id, opening_statement="Hello")
    sqlite_session.add(config)
    sqlite_session.flush()
    model.app_model_config_id = config.id
    sqlite_session.commit()

    with app.test_request_context("/parameters", headers=_HEADERS):
        response = AppParameterApi().get()
    assert response["opening_statement"] == "Hello"
    assert response["user_input_form"] == []


@pytest.mark.usefixtures("admitted_resource")
def test_missing_config(app: Flask) -> None:
    with app.test_request_context("/parameters", headers=_HEADERS), pytest.raises(AppUnavailableError):
        AppParameterApi().get()


def test_unpublished_agent(app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session) -> None:
    model = sqlite_session.get_one(App, admitted_resource.app_id)
    model.mode = AppMode.AGENT
    sqlite_session.add(
        Agent(
            id=str(uuid4()),
            tenant_id=model.tenant_id,
            name="Agent",
            scope=AgentScope.ROSTER,
            source=AgentSource.AGENT_APP,
            status=AgentStatus.ACTIVE,
            app_id=model.id,
        )
    )
    sqlite_session.commit()

    with app.test_request_context("/parameters", headers=_HEADERS), pytest.raises(AgentNotPublishedError):
        AppParameterApi().get()


@pytest.mark.usefixtures("admitted_resource")
def test_get_meta_without_tools(app: Flask) -> None:
    with app.test_request_context("/meta", headers=_HEADERS):
        assert AppMetaApi().get() == {"tool_icons": {}}


def test_get_info_logs_in_owner(app: Flask, admitted_resource: AppRequestContext) -> None:
    with app.test_request_context("/info", headers=_HEADERS):
        response = AppInfoApi().get()
        assert current_user.current_tenant_id == admitted_resource.tenant_id
        assert current_user.role == TenantAccountRole.OWNER
        assert not db.session().in_transaction()

    assert response == {
        "name": "Test App",
        "description": "A test application",
        "tags": [],
        "mode": AppMode.CHAT.value,
        "author_name": "Test Author",
    }


@pytest.mark.parametrize("resource", [AppInfoApi, AppMetaApi])
def test_app_removed_after_admission(
    app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session, resource: type[AppInfoApi | AppMetaApi]
) -> None:
    def remove_app(_sender: Flask, **_kwargs: object) -> None:
        sqlite_session.execute(delete(App).where(App.id == admitted_resource.app_id))
        sqlite_session.commit()

    with user_logged_in.connected_to(remove_app, app), app.test_request_context("/", headers=_HEADERS):
        with pytest.raises(AppUnavailableError) as raised:
            resource().get()

    assert raised.value.data == {
        "code": "app_unavailable",
        "message": "App unavailable, please check your app configurations.",
        "status": 400,
    }


def test_get_site(app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session) -> None:
    sqlite_session.add(
        Site(
            app_id=admitted_resource.app_id,
            title="Test Site",
            icon_type=IconType.EMOJI,
            icon="robot",
            default_language="en-US",
            customize_token_strategy=CustomizeTokenStrategy.NOT_ALLOW,
        )
    )
    sqlite_session.commit()
    with app.test_request_context("/site", headers=_HEADERS):
        response = AppSiteApi().get()

    assert response["title"] == "Test Site"
    assert response["icon"] == "robot"
    assert response["icon_url"] is None


@pytest.mark.usefixtures("admitted_resource")
def test_get_site_maps_missing_site_to_forbidden(app: Flask) -> None:
    with app.test_request_context("/site", headers=_HEADERS), pytest.raises(Forbidden):
        AppSiteApi().get()


@pytest.mark.parametrize("state", ["missing", "disabled", "archived", "ownerless"])
def test_authentication_rejects_empty_or_invisible_database_state(
    app: Flask,
    admitted_resource: AppRequestContext,
    sqlite_session: Session,
    state: str,
) -> None:
    expected_error: type[Exception] = Forbidden
    if state == "missing":
        sqlite_session.execute(delete(App).where(App.id == admitted_resource.app_id))
    elif state == "disabled":
        sqlite_session.get_one(App, admitted_resource.app_id).enable_api = False
    elif state == "archived":
        sqlite_session.get_one(Tenant, admitted_resource.tenant_id).status = TenantStatus.ARCHIVE
    else:
        sqlite_session.execute(delete(TenantAccountJoin))
        expected_error = Unauthorized
    sqlite_session.commit()
    with app.test_request_context("/info", headers=_HEADERS), pytest.raises(expected_error):
        AppInfoApi().get()


def test_unknown_app_mode_is_rejected_before_login(
    app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session
) -> None:
    sqlite_session.execute(
        text("UPDATE apps SET mode = 'private-mode' WHERE id = :id"), {"id": admitted_resource.app_id}
    )
    sqlite_session.commit()
    with app.test_request_context("/info", headers=_HEADERS), pytest.raises(Forbidden, match="status is abnormal"):
        AppInfoApi().get()
