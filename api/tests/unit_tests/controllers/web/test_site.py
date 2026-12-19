from dataclasses import replace

import pytest
from flask import Blueprint, Flask
from pytest_mock import MockerFixture
from werkzeug.exceptions import Forbidden, ServiceUnavailable

from controllers.common.app_access_error import register_app_access_error_metadata
from controllers.web import site as site_module
from extensions.ext_application_services import ApplicationServices
from libs.external_api import ExternalApi
from services.app_definition_query_service import AppSiteConfiguration
from services.entities.passport_entities import WebPassportIdentity
from services.web_app_runtime_query_service import (
    WebAppBootstrap,
    WebAppRuntimeUnavailableError,
)
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.web_passport import passport_app, passport_user


def _bootstrap() -> WebAppBootstrap:
    site = AppSiteConfiguration(
        title="Test Site",
        chat_color_theme="light",
        chat_color_theme_inverted=False,
        icon_type="image",
        icon="file-1",
        icon_background="#ffffff",
        description="Description",
        copyright="Copyright",
        privacy_policy="Privacy",
        input_placeholder="Ask anything",
        custom_disclaimer="Disclaimer",
        default_language="en-US",
        prompt_public=True,
        show_workflow_steps=True,
        use_icon_as_answer_icon=False,
    )
    return WebAppBootstrap(
        app_id="app-id",
        mode="agent-chat",
        enable_site=True,
        site={**site._asdict(), "icon_url": "https://files.example.com/icon.png"},
        plan="pro",
        can_replace_logo=True,
        custom_config={
            "remove_webapp_brand": True,
            "replace_webapp_logo": "https://files.example.com/files/workspaces/tenant-id/webapp-logo",
        },
    )


def test_app_site_api_queries_the_admitted_app_runtime(
    account_application_services: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serialize the app selected by Passport admission with the current browser actor."""
    calls: list[tuple[str, str]] = []

    def load(app_id: str, *, tenant_id: str) -> WebAppBootstrap:
        calls.append((app_id, tenant_id))
        return _bootstrap()

    monkeypatch.setattr(account_application_services.web_app_runtime, "get_bootstrap", load)
    monkeypatch.setattr(site_module, "application_services", lambda: account_application_services)
    app_model = replace(passport_app("agent-chat"), id="app-id")
    end_user = replace(passport_user(), id="end-user-id", app_id=app_model.id)
    result = site_module.AppSiteApi().get(app_model, end_user)

    assert calls == [("app-id", "tenant-1")]
    assert result["app_id"] == "app-id"
    assert result["mode"] == "agent-chat"
    assert result["end_user_id"] == "end-user-id"
    assert result["site"]["prompt_public"] is True
    assert result["site"]["icon_url"] == "https://files.example.com/icon.png"
    assert result["model_config"] is None
    assert result["custom_config"] == {
        "remove_webapp_brand": True,
        "replace_webapp_logo": "https://files.example.com/files/workspaces/tenant-id/webapp-logo",
    }


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (WebAppRuntimeUnavailableError("Site not found"), 404),
        (ServiceUnavailable("dependency unavailable"), 503),
        (Forbidden("business permission denied"), 403),
        (RuntimeError("programming bug"), 500),
    ],
)
def test_site_final_response_only_reclassifies_terminal_runtime_failure(
    failure: Exception,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    account_application_services: ApplicationServices,
) -> None:
    from controllers.web import wraps

    app = Flask(__name__)
    app.config.update(TESTING=True, RESTX_ERROR_404_HELP=False)
    bp = Blueprint("site_fixture", __name__, url_prefix="/api")
    register_app_access_error_metadata(bp, surface="web")
    api = ExternalApi(bp)
    api.add_resource(site_module.AppSiteApi, "/site")
    app.register_blueprint(bp)
    mocker.patch.object(account_application_services.web_app_runtime, "get_bootstrap", side_effect=failure)
    monkeypatch.setattr(site_module, "application_services", lambda: account_application_services)
    monkeypatch.setattr(
        wraps,
        "decode_web_passport",
        lambda: WebPassportIdentity("code", passport_app("chat"), passport_user()),
    )
    apply_config_overrides(monkeypatch, NETWORK_ACCESS_TRUSTED_PROXY_CIDRS="172.18.0.0/16")
    response = app.test_client().get("/api/site", environ_overrides={"REMOTE_ADDR": "203.0.113.42"})
    assert response.status_code == status
    if status == 404:
        assert (
            response.data
            == b'{"client_ip":"203.0.113.42","code":"app_not_found","message":"App not found.","status":404}'
        )
        assert response.headers["Content-Type"] == "application/json"
        assert response.headers["Cache-Control"] == "no-store"
    else:
        assert response.get_json()["code"] != "app_not_found"
        assert "client_ip" not in response.get_json()
