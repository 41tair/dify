"""Unit tests for controllers.mcp.mcp endpoints."""

from __future__ import annotations

import json
from collections.abc import Callable
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from controllers import mcp as mcp_controller
from enums import DeploymentEdition
from enums.app import AppMode
from extensions.ext_application_services import ApplicationServices
from models.enums import EndUserType
from models.model import App, AppMCPServer, AppModelConfig, EndUser, IconType
from models.workflow import Workflow, WorkflowType
from runtime_contracts.generation import InvokeFrom
from runtime_contracts.mcp import types as mcp_types
from runtime_contracts.mcp.types import FORWARDED_IDENTITY_HEADER
from services.app.mcp_server_service import AppMCPServerStatus
from services.enterprise.base import MCPTokenError
from services.enterprise.enterprise_service import EnterpriseService
from services.errors.app import TriggerWorkflowServiceModeUnavailableError


@pytest.fixture
def client(application_service_graph: ApplicationServices, sqlite_session: Session) -> FlaskClient:
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.extensions["application_services"] = application_service_graph
    app.register_blueprint(mcp_controller.bp)
    sqlite_session.add_all(
        [_app(sqlite_session, AppMode.CHAT, with_model_config=True), _server(AppMCPServerStatus.ACTIVE)]
    )
    sqlite_session.commit()
    return app.test_client()


_TENANT_ID = str(uuid4())
_APP_ID = str(uuid4())
_SERVER_ID = str(uuid4())


def _server(status: AppMCPServerStatus | str) -> AppMCPServer:
    server = AppMCPServer(
        tenant_id=_TENANT_ID,
        app_id=_APP_ID,
        name="Test server",
        description="Test server",
        server_code="server-1",
        status=status,
        parameters="{}",
    )
    server.id = _SERVER_ID
    return server


def _app(
    session: Session,
    mode: AppMode,
    *,
    workflow_variables: list[dict[str, object]] | None = None,
    with_model_config: bool = False,
) -> App:
    app = App(
        id=_APP_ID,
        tenant_id=_TENANT_ID,
        name="test_app",
        description="",
        mode=mode,
        icon_type=IconType.EMOJI,
        icon="robot",
        icon_background="#ffffff",
        enable_site=False,
        enable_api=False,
        api_rpm=0,
        api_rph=0,
        is_demo=False,
        is_public=False,
        is_universal=False,
        max_active_requests=None,
        use_icon_as_answer_icon=False,
    )
    if workflow_variables is not None:
        workflow = Workflow.new(
            tenant_id=_TENANT_ID,
            app_id=_APP_ID,
            type=WorkflowType.WORKFLOW,
            version=Workflow.VERSION_DRAFT,
            graph=json.dumps({"nodes": [{"id": "start", "data": {"type": "start", "variables": workflow_variables}}]}),
            features="{}",
            created_by="user-1",
            environment_variables=[],
            conversation_variables=[],
            rag_pipeline_variables=[],
        )
        session.add(workflow)
        session.flush()
        app.workflow_id = workflow.id
    if with_model_config:
        config = AppModelConfig(app_id=_APP_ID)
        config.user_input_form = "[]"
        session.add(config)
        session.flush()
        app.app_model_config_id = config.id
    return app


def _initialize_payload(protocol_version: str = "2024-11-05") -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "initialize",
        "id": 1,
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        },
    }


def _tools_list_payload(request_id: int | None = 1) -> dict[str, object]:
    payload: dict[str, object] = {"jsonrpc": "2.0", "method": "tools/list", "params": {}}
    if request_id is not None:
        payload["id"] = request_id
    return payload


def _tools_call_payload() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "id": 1,
        "params": {"name": "test_app", "arguments": {"query": "test question"}},
    }


URL = "/mcp/server/server-1/mcp"


@pytest.mark.parametrize("version", [*sorted(mcp_types.SERVER_SUPPORTED_PROTOCOL_VERSIONS), "unsupported"])
def test_initialize_negotiates_and_reuses_shared_actor(
    client: FlaskClient, sqlite_session: Session, version: str
) -> None:
    for _ in range(2):
        response = client.post(URL, json=_initialize_payload(version), headers={"MCP-Protocol-Version": "unknown"})
        assert response.status_code == 200
        assert response.get_json()["result"]["protocolVersion"] == (
            version if version != "unsupported" else mcp_types.SERVER_LATEST_PROTOCOL_VERSION
        )
    user = sqlite_session.scalars(select(EndUser)).one()
    assert (user.session_id, user.name, user.type) == (_SERVER_ID, "test-client@1.0", EndUserType.MCP)


@pytest.mark.parametrize("request_id", [None, 1])
def test_unsupported_header_preserves_id(client: FlaskClient, request_id: int | None, sqlite_session: Session) -> None:
    response = client.post(URL, json=_tools_list_payload(request_id), headers={"MCP-Protocol-Version": "unknown"})
    assert response.status_code == 200
    assert response.get_json() == {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": mcp_types.INVALID_REQUEST, "message": "Unsupported MCP-Protocol-Version: unknown"},
    }
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "unknown"},
    ],
)
def test_notifications_ignore_unsupported_header(
    client: FlaskClient, payload: dict[str, str], sqlite_session: Session
) -> None:
    response = client.post(URL, json=payload, headers={"MCP-Protocol-Version": "unknown"})
    assert response.status_code == 202
    assert not response.data
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize(
    ("method", "error"), [("unknown", mcp_types.METHOD_NOT_FOUND), ("tools/call", mcp_types.INVALID_PARAMS)]
)
def test_invalid_message_stops_before_user_creation(
    client: FlaskClient, method: str, error: int, sqlite_session: Session
) -> None:
    response = client.post(URL, json={"jsonrpc": "2.0", "id": "bad", "method": method})
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == error
    assert response.get_json()["id"] == "bad"
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize("version", [None, *sorted(mcp_types.SERVER_SUPPORTED_PROTOCOL_VERSIONS)])
def test_list_and_call_negotiate_consistent_structured_output(
    client: FlaskClient, application_service_graph: ApplicationServices, version: str | None
) -> None:
    headers = {"MCP-Protocol-Version": version} if version else {}
    modern = version is not None and version >= "2025-06-18"
    listed = client.post(URL, json=_tools_list_payload(), headers=headers)
    tool = listed.get_json()["result"]["tools"][0]
    if modern:
        assert tool["outputSchema"] == {"type": "object"}
        assert tool["title"] == "test_app"
    else:
        assert set(tool) == {"name", "description", "inputSchema"}
    client.post(URL, json=_initialize_payload())

    def generate(*, session: Session, app_model: App, user: EndUser, **kwargs: object) -> dict[str, str]:
        assert not session.in_transaction()
        assert inspect(user).session is inspect(app_model).session is session
        assert user.session_id == _SERVER_ID
        assert kwargs == {
            "args": {"inputs": {}, "query": "test question"},
            "invoke_from": InvokeFrom.SERVICE_API,
            "streaming": False,
        }
        session.commit()
        assert session.scalar(select(EndUser.id)) == user.id
        return {"answer": "ok"}

    with patch.object(application_service_graph.app_generation, "generate", side_effect=generate):
        response = client.post(URL, json=_tools_call_payload(), headers=headers)
    result = response.get_json()["result"]
    assert result["content"][0]["text"] == "ok"
    assert ("structuredContent" in result) == modern
    if modern:
        assert result["structuredContent"] == {"answer": "ok"}


def test_missing_user_does_not_run_tool(
    client: FlaskClient, application_service_graph: ApplicationServices, sqlite_session: Session
) -> None:
    with patch.object(application_service_graph.app_generation, "generate") as generate:
        response = client.post(URL, json=_tools_call_payload())
    generate.assert_not_called()
    assert response.get_json()["error"] == {"code": mcp_types.INVALID_PARAMS, "message": "End user not found"}
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TriggerWorkflowServiceModeUnavailableError(), mcp_types.INVALID_REQUEST),
        (ValueError("invalid"), mcp_types.INVALID_PARAMS),
        (RuntimeError("internal"), mcp_types.INTERNAL_ERROR),
    ],
)
def test_generation_errors(
    client: FlaskClient, application_service_graph: ApplicationServices, error: Exception, code: int
) -> None:
    client.post(URL, json=_initialize_payload())
    with patch.object(application_service_graph.app_generation, "generate", side_effect=error):
        response = client.post(URL, json=_tools_call_payload())
    result = response.get_json()["error"]
    assert result["code"] == code
    if isinstance(error, TriggerWorkflowServiceModeUnavailableError):
        assert result["data"] == {"code": error.error_code}


@pytest.mark.parametrize("valid", [False, True])
def test_forwarded_identity_verified_before_provisioning(
    client: FlaskClient,
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
    sqlite_session: Session,
    valid: bool,
) -> None:
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)
    headers = {FORWARDED_IDENTITY_HEADER: "token"}
    with (
        patch.object(
            EnterpriseService,
            "verify_mcp_identity_token",
            return_value="alice@example.com",
            side_effect=None if valid else MCPTokenError("expired"),
        ) as verify,
        patch.object(application_service_graph.app_generation, "generate", return_value={"answer": "ok"}) as generate,
    ):
        client.post(URL, json=_tools_list_payload(), headers=headers)
        verify.assert_not_called()
        for _ in range(2):
            response = client.post(URL, json=_tools_call_payload(), headers=headers)
        verify.assert_called_with("token", _APP_ID)
        if valid:
            user = sqlite_session.scalars(select(EndUser)).one()
            assert user.session_id == user.name == "alice@example.com"
            assert [call.kwargs["user"].id for call in generate.call_args_list] == [user.id, user.id]
            assert response.get_json()["result"]["content"][0]["text"] == "ok"
        else:
            generate.assert_not_called()
            assert response.get_json()["error"] == {
                "code": mcp_types.INVALID_REQUEST,
                "message": "Forwarded identity rejected: expired",
            }
            assert sqlite_session.scalar(select(EndUser)) is None


def test_disable_during_token_check_blocks_user_creation(
    client: FlaskClient,
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
    sqlite_session: Session,
) -> None:
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)

    def disable(_token: str, _app_id: str) -> str:
        server = sqlite_session.get(AppMCPServer, _SERVER_ID)
        assert server is not None
        server.status = "inactive"
        sqlite_session.commit()
        return "alice@example.com"

    with (
        patch.object(EnterpriseService, "verify_mcp_identity_token", side_effect=disable),
        patch.object(application_service_graph.app_generation, "generate") as generate,
    ):
        response = client.post(URL, json=_tools_call_payload(), headers={FORWARDED_IDENTITY_HEADER: "token"})
    assert response.status_code == 404
    assert response.get_json()["id"] == 1
    generate.assert_not_called()
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize(
    ("edition", "token"), [(DeploymentEdition.COMMUNITY, "ignored"), (DeploymentEdition.ENTERPRISE, "")]
)
def test_shared_user_fallback(
    client: FlaskClient,
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
    edition: DeploymentEdition,
    token: str,
) -> None:
    config_overrides(DEPLOYMENT_EDITION=edition)
    with (
        patch.object(EnterpriseService, "verify_mcp_identity_token") as verify,
        patch.object(application_service_graph.app_generation, "generate", return_value={"answer": "ok"}) as generate,
    ):
        headers = {FORWARDED_IDENTITY_HEADER: token}
        client.post(URL, json=_initialize_payload(), headers=headers)
        client.post(URL, json=_tools_call_payload(), headers=headers)
    verify.assert_not_called()
    assert generate.call_args.kwargs["user"].session_id == _SERVER_ID


@pytest.mark.parametrize("mode", [AppMode.CHAT, AppMode.WORKFLOW])
def test_unavailable_form_cannot_create_actor(client: FlaskClient, sqlite_session: Session, mode: AppMode) -> None:
    target = sqlite_session.get(App, _APP_ID)
    assert target is not None
    target.app_model_config_id = None
    target.mode = mode
    sqlite_session.commit()
    response = client.post(URL, json=_initialize_payload())
    assert response.status_code == 400
    assert response.get_json() == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": mcp_types.INVALID_REQUEST, "message": "App is unavailable"},
    }
    assert sqlite_session.scalar(select(EndUser)) is None


@pytest.mark.parametrize("valid", [False, True])
def test_workflow_input_form_is_scoped_and_validated_before_initialization(
    application_service_graph: ApplicationServices, sqlite_session: Session, valid: bool
) -> None:
    app = Flask(__name__)
    app.extensions["application_services"] = application_service_graph
    app.register_blueprint(mcp_controller.bp)
    workflow_app = _app(
        sqlite_session,
        AppMode.WORKFLOW,
        workflow_variables=[
            {
                "type": "text-input" if valid else "invalid-type",
                "variable": "test_var",
                "label": "Test",
                "required": True,
            }
        ],
    )
    sqlite_session.add_all([workflow_app, _server(AppMCPServerStatus.ACTIVE)])
    sqlite_session.commit()
    if valid:
        response = app.test_client().post(URL, json=_tools_list_payload())
        schema = response.get_json()["result"]["tools"][0]["inputSchema"]
        assert schema["required"] == ["test_var"]
        assert schema["properties"] == {"test_var": {"type": "string", "description": ""}}
    else:
        response = app.test_client().post(URL, json=_initialize_payload())
        assert response.status_code == 400
        assert response.get_json()["id"] == 1
        assert response.get_json()["error"]["code"] == mcp_types.INVALID_PARAMS
        assert "Invalid user_input_form" in response.get_json()["error"]["message"]
    assert sqlite_session.scalar(select(EndUser)) is None


def test_unexpected_verifier_failure_does_not_enter_tool_error_payload(
    client: FlaskClient, config_overrides: Callable[..., None], sqlite_session: Session
) -> None:
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)
    with (
        client.application.test_request_context(
            URL, json=_tools_call_payload(), headers={FORWARDED_IDENTITY_HEADER: "token"}
        ),
        patch.object(
            EnterpriseService, "verify_mcp_identity_token", side_effect=RuntimeError("private verifier detail")
        ),
        pytest.raises(RuntimeError, match="private verifier detail"),
    ):
        mcp_controller.mcp.MCPAppApi().post("server-1")
    assert sqlite_session.scalar(select(EndUser)) is None
