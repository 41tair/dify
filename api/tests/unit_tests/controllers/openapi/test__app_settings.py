import uuid
from collections.abc import Callable
from dataclasses import replace
from http import HTTPStatus

import pytest
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import NotFound

from controllers.openapi import _app_settings
from controllers.openapi._app_settings import WebAppPath
from controllers.openapi._errors import WebAppAccessModeConsoleOnly, WebAppAccessUnavailable, WebAppPublicAccessDisabled
from controllers.openapi._models import AppSettingsInfo, ServiceApi, WebApp, WebAppAccessPayload
from enums import WebAppAccessMode
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models import AppMode
from models.agent import AgentSource
from models.enums import CustomizeTokenStrategy
from models.model import App, Site
from repositories.webapp_access_query_repository import WebAppAccessQueryRepository
from services.enterprise.enterprise_service import EnterpriseService, WebAppSettings
from services.errors.enterprise import EnterpriseServiceError
from services.webapp_access_adapters import EnterpriseWebAppAccessPolicyGateway
from services.webapp_access_query_service import WebAppAccessQueryService
from tests.helpers.unit.agent_model_factories import make_test_agent
from tests.unit_tests.controllers.openapi.conftest import AdmittedWorld


@pytest.mark.parametrize(
    ("route", "payload", "code"),
    [
        ("app-info", {"name": "Taken"}, "conflict"),
        ("service-api", {"enabled": True}, "agent_not_published"),
        ("webapp", {"enabled": True, "title": "Saved"}, "agent_not_published"),
    ],
)
def test_agent_settings_keep_openapi_conflict_responses(
    admitted_bearer: AdmittedWorld,
    sqlite_session: Session,
    route: str,
    payload: dict[str, object],
    code: str,
) -> None:
    world = admitted_bearer
    app = sqlite_session.get(App, world.app_id)
    assert app is not None
    app.mode = AppMode.AGENT
    app.enable_api = app.enable_site = False
    site = Site(
        app_id=app.id, title="Original", default_language="en-US", customize_token_strategy=CustomizeTokenStrategy.ALLOW
    )
    sqlite_session.add(site)
    sqlite_session.add_all(
        [
            make_test_agent(tenant_id=world.workspace_id, app_id=app.id, source=AgentSource.AGENT_APP),
            make_test_agent(tenant_id=world.workspace_id, agent_id="other-agent", name="Taken"),
        ]
    )
    sqlite_session.commit()

    response = world.client.patch(f"/openapi/v1/apps/{world.app_id}/{route}/agent", headers=world.headers, json=payload)

    assert response.status_code == HTTPStatus.CONFLICT, response.get_json()
    assert response.get_json()["code"] == code
    sqlite_session.refresh(app)
    assert app.name == "caller app"
    assert not app.enable_api
    assert not app.enable_site
    sqlite_session.refresh(site)
    assert site.title == ("Saved" if route == "webapp" else "Original")


@pytest.fixture(autouse=True)
def _settings_services(monkeypatch: pytest.MonkeyPatch, account_application_services: ApplicationServices) -> None:
    monkeypatch.setattr(_app_settings, "application_services", lambda: account_application_services)


def _enterprise_cannot_read_access_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_app_access_mode_by_id(_app_id: str) -> WebAppSettings:
        raise EnterpriseServiceError("No data found.")

    monkeypatch.setattr(EnterpriseService.WebAppAuth, "get_app_access_mode_by_id", get_app_access_mode_by_id)


def _record_access_mode_writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    writes: list[tuple[str, str]] = []

    def update_app_access_mode(app_id: str, access_mode: str) -> None:
        writes.append((app_id, access_mode))

    monkeypatch.setattr(EnterpriseService.WebAppAuth, "update_app_access_mode", update_app_access_mode)
    return writes


def test_webapp_access_read_failure_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
    account_application_services: ApplicationServices,
) -> None:
    _enterprise_cannot_read_access_modes(monkeypatch)
    webapp_access = WebAppAccessQueryService(
        access=WebAppAccessQueryRepository(session_factory=sqlite_session_factory),
        policy=EnterpriseWebAppAccessPolicyGateway(webapp_auth=EnterpriseService.WebAppAuth),
        webapp_auth_enabled=True,
        get_access_modes=lambda **_: {},
        get_user_permissions=lambda **_: {},
    )
    services = replace(account_application_services, webapp_access=webapp_access)
    monkeypatch.setattr(_app_settings, "application_services", lambda: services)

    with pytest.raises(WebAppAccessUnavailable):
        _app_settings.webapp_access("app-1")


def test_webapp_access_write_failure_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(_app_id: str, _access_mode: str) -> None:
        raise EnterpriseServiceError("Unavailable")

    monkeypatch.setattr(EnterpriseService.WebAppAuth, "update_app_access_mode", unavailable)
    with pytest.raises(WebAppAccessUnavailable):
        _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=WebAppAccessMode.PRIVATE_ALL))


def test_set_webapp_access_returns_the_written_mode_without_reading_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing read after a saved write must not report the write as failed."""
    _enterprise_cannot_read_access_modes(monkeypatch)
    writes = _record_access_mode_writes(monkeypatch)

    result = _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=WebAppAccessMode.PRIVATE_ALL))

    assert result.access_mode == WebAppAccessMode.PRIVATE_ALL
    assert writes == [("app-1", WebAppAccessMode.PRIVATE_ALL)]


def test_set_webapp_access_public_is_refused_when_the_server_disables_public_access(
    monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
) -> None:
    config_overrides(WEBAPP_PUBLIC_ACCESS_ENABLED=False)
    writes = _record_access_mode_writes(monkeypatch)

    with pytest.raises(WebAppPublicAccessDisabled):
        _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=WebAppAccessMode.PUBLIC))

    assert writes == []


@pytest.mark.parametrize("mode", [WebAppAccessMode.PRIVATE_ALL, WebAppAccessMode.SSO_VERIFIED])
def test_set_webapp_access_non_public_modes_are_unaffected_by_the_public_switch(
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    mode: WebAppAccessMode,
) -> None:
    config_overrides(WEBAPP_PUBLIC_ACCESS_ENABLED=False)
    writes = _record_access_mode_writes(monkeypatch)

    result = _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=mode))

    assert result.access_mode == mode
    assert writes == [("app-1", mode)]


def test_set_webapp_access_public_is_written_when_the_server_allows_it(
    monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
) -> None:
    config_overrides(WEBAPP_PUBLIC_ACCESS_ENABLED=True)
    writes = _record_access_mode_writes(monkeypatch)

    result = _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=WebAppAccessMode.PUBLIC))

    assert result.access_mode == WebAppAccessMode.PUBLIC
    assert writes == [("app-1", WebAppAccessMode.PUBLIC)]


def test_set_webapp_access_private_still_answers_console_only_when_public_is_disabled(
    config_overrides: Callable[..., None],
) -> None:
    config_overrides(WEBAPP_PUBLIC_ACCESS_ENABLED=False)

    with pytest.raises(WebAppAccessModeConsoleOnly):
        _app_settings.update_webapp_access("app-1", WebAppAccessPayload(access_mode=WebAppAccessMode.PRIVATE))


@pytest.mark.parametrize(
    ("mode", "path"),
    [
        (AppMode.WORKFLOW, WebAppPath.WORKFLOW),
        (AppMode.ADVANCED_CHAT, WebAppPath.CHAT),
        (AppMode.CHAT, WebAppPath.CHAT),
        (AppMode.AGENT_CHAT, WebAppPath.CHAT),
        (AppMode.COMPLETION, WebAppPath.COMPLETION),
        (AppMode.AGENT, WebAppPath.AGENT),
    ],
)
def test_web_app_path_follows_the_app_mode(mode: AppMode, path: WebAppPath) -> None:
    assert WebAppPath.of(mode) is path


def test_unpublished_agent_masks_api_without_losing_limits(
    admitted_bearer: AdmittedWorld,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
) -> None:
    world = admitted_bearer
    config_overrides(SERVICE_API_URL="https://api.example.com/prefix/v1/")
    app = sqlite_session.get(App, world.app_id)
    assert app is not None
    app.mode, app.api_rpm, app.api_rph = AppMode.AGENT, 10, 50
    sqlite_session.add(make_test_agent(tenant_id=world.workspace_id, app_id=app.id, source=AgentSource.AGENT_APP))
    sqlite_session.commit()

    response = world.client.get(f"/openapi/v1/apps/{world.app_id}/service-api/agent", headers=world.headers)

    assert response.status_code == HTTPStatus.OK, response.get_json()
    assert response.get_json() == {
        "enabled": False,
        "access_ready": False,
        "api_rpm": 10,
        "api_rph": 50,
        "base_url": "https://api.example.com/prefix/v1",
    }
    sqlite_session.refresh(app)
    assert app.enable_api


def test_webapp_patch_and_token_rotation_keep_site_fields(
    admitted_bearer: AdmittedWorld,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
) -> None:
    world = admitted_bearer
    config_overrides(APP_WEB_URL="https://apps.example.com")
    sqlite_session.add(
        Site(
            app_id=world.app_id,
            title="Keep",
            code="old",
            default_language="en-US",
            customize_token_strategy=CustomizeTokenStrategy.ALLOW,
            description="Before",
        )
    )
    sqlite_session.commit()

    base = f"/openapi/v1/apps/{uuid.UUID(world.app_id).hex}/webapp"
    response = world.client.patch(
        f"{base}/workflow",
        headers=world.headers,
        json={"enabled": False, "title": None, "description": "", "show_workflow_steps": False},
    )
    assert response.status_code == HTTPStatus.OK, response.get_json()
    data = response.get_json()
    assert (data["enabled"], data["title"], data["description"], data["show_workflow_steps"]) == (
        False,
        "Keep",
        "",
        False,
    )
    assert data["url"] == "https://apps.example.com/workflow/old"

    rotated = world.client.post(f"{base}:reset", headers=world.headers)
    assert rotated.status_code == HTTPStatus.OK, rotated.get_json()
    token = rotated.get_json()["access_token"]
    assert token
    assert token != "old"
    assert rotated.get_json()["url"] == f"https://apps.example.com/workflow/{token}"


def test_settings_translate_missing_app_after_admission(
    account_application_services: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When an admitted app disappears, all three cards must return the same missing-resource status."""
    monkeypatch.setattr(_app_settings, "application_services", lambda: account_application_services)
    context = RequestContext("read", None, str(uuid.uuid4()), str(uuid.uuid4()))
    missing = str(uuid.uuid4())
    with pytest.raises(NotFound):
        _app_settings.app_info(context, missing, AppSettingsInfo)
    with pytest.raises(NotFound):
        _app_settings.service_api(context, missing, ServiceApi)
    with pytest.raises(NotFound):
        _app_settings.webapp(context, missing, WebApp)
