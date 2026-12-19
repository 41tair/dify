"""Authenticated workspace channel discovery and app-scoped message-template tests."""

from collections.abc import Mapping
from typing import Never

import pytest
from flask import Flask, g
from flask.testing import FlaskClient
from flask_login import LoginManager
from pydantic import JsonValue
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from controllers.console import bp as console_bp
from controllers.console.app import workflow_human_input_v2 as controller
from controllers.console.human_input_v2 import channel as channel_controller
from domain.human_input_v2.channel_credentials import ChannelEncryptedCredentials
from domain.human_input_v2.entities import DebugChannel, EmailProviderType, IMProvider
from enums import DeploymentEdition
from enums.app import AppMode
from extensions.ext_application_services import ApplicationServices
from extensions.ext_mail import mail
from models.account import Account, AccountStatus, Tenant, TenantAccountRole
from models.human_input_v2 import HumanInputEmailProvider, HumanInputIMChannel
from services.human_input_v2.im_channel_contracts import IMChannelStatus
from services.human_input_v2.message_template_test_service import MessageTemplateTestService
from tests.helpers.unit.model_factories import make_app

_TEST_CHANNELS_URL = "/console/api/workspaces/current/human-input/v2/test-channels"


@pytest.fixture(scope="module")
def template_console_app() -> Flask:
    application = Flask(__name__)
    LoginManager(application)
    application.register_blueprint(console_bp)

    @application.before_request
    def authenticate() -> None:
        g._login_user = application.extensions["test_account"]

    return application


@pytest.fixture
def channel_client(
    application_service_graph: ApplicationServices,
    template_console_app: Flask,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FlaskClient, Account]:
    tenant = Tenant(name="Channel discovery workspace")
    account = Account(name="Editor", email="editor@example.com", status=AccountStatus.ACTIVE)
    account.role = TenantAccountRole.EDITOR
    account._current_tenant = tenant
    with sqlite_session_factory.begin() as session:
        session.add_all([tenant, account])
        session.add(
            HumanInputIMChannel(
                owner_key=f"workspace:{tenant.id}",
                provider=IMProvider.SLACK,
                provider_tenant_id="slack-workspace",
                app_identifier="slack-app",
                webhook_id="private-webhook",
                encrypted_credentials=ChannelEncryptedCredentials(ciphertext="not-decryptable"),
                status=IMChannelStatus.CONNECTED,
            )
        )
    monkeypatch.setitem(template_console_app.extensions, "test_account", account)
    monkeypatch.setattr(dify_config, "LOGIN_DISABLED", False)
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", DeploymentEdition.COMMUNITY)
    monkeypatch.setattr("controllers.console.wraps._is_setup_completed", lambda: True)
    monkeypatch.setattr("libs.login.check_csrf_token", lambda *_args: None)
    monkeypatch.setitem(template_console_app.extensions, "application_services", application_service_graph)
    return template_console_app.test_client(), account


@pytest.mark.parametrize("role", list(TenantAccountRole))
@pytest.mark.parametrize("rbac_enabled", [False, True])
def test_authenticated_workspace_members_can_discover_test_channels_without_an_app(
    channel_client: tuple[FlaskClient, Account],
    monkeypatch: pytest.MonkeyPatch,
    role: TenantAccountRole,
    rbac_enabled: bool,
) -> None:
    client, account = channel_client
    account.role = role
    monkeypatch.setattr(dify_config, "RBAC_ENABLED", rbac_enabled)

    response = client.get(_TEST_CHANNELS_URL)

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"channels": ["slack"]}
    if role not in (TenantAccountRole.OWNER, TenantAccountRole.ADMIN):
        assert client.get("/console/api/workspaces/current/human-input/v2/channels").status_code == 403


def test_test_channels_follow_the_authenticated_accounts_current_workspace(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    client, account = channel_client
    other = Tenant(name="Another channel workspace")
    with sqlite_session_factory.begin() as session:
        session.add(other)
        session.add(
            HumanInputIMChannel(
                owner_key=f"workspace:{other.id}",
                provider=IMProvider.FEISHU,
                provider_tenant_id="feishu-workspace",
                app_identifier="feishu-app",
                webhook_id="other-webhook",
                encrypted_credentials=ChannelEncryptedCredentials(ciphertext="not-decryptable"),
                status=IMChannelStatus.CONNECTED,
            )
        )

    response = client.get(_TEST_CHANNELS_URL, query_string={"tenant_id": other.id})
    assert response.status_code == 200
    assert response.get_json() == {"channels": ["slack"]}

    account._current_tenant = other
    switched = client.get(_TEST_CHANNELS_URL)
    assert switched.status_code == 200
    assert switched.get_json() == {"channels": ["feishu"]}


@pytest.mark.parametrize("edition", [DeploymentEdition.COMMUNITY, DeploymentEdition.CLOUD])
def test_test_channel_discovery_preserves_tenant_email_capability(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    edition: DeploymentEdition,
) -> None:
    client, account = channel_client
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", edition)
    tenant_id = account.current_tenant_id
    assert tenant_id is not None
    with sqlite_session_factory.begin() as session:
        session.add(
            HumanInputEmailProvider(
                tenant_id=tenant_id,
                provider=EmailProviderType.RESEND,
                sender_email="sender@example.com",
                sender_name="Sender",
                encrypted_credentials=ChannelEncryptedCredentials(ciphertext="not-decryptable"),
            )
        )

    response = client.get(_TEST_CHANNELS_URL)

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"channels": ["email", "slack"] if edition == DeploymentEdition.CLOUD else ["slack"]}


def test_test_channel_discovery_returns_empty_when_workspace_is_unconfigured(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    client, account = channel_client
    with sqlite_session_factory.begin() as session:
        session.execute(
            delete(HumanInputIMChannel).where(HumanInputIMChannel.owner_key == f"workspace:{account.current_tenant_id}")
        )

    response = client.get(_TEST_CHANNELS_URL)

    assert response.status_code == 200
    assert response.get_json() == {"channels": []}


@pytest.mark.parametrize("edition", [DeploymentEdition.COMMUNITY, DeploymentEdition.ENTERPRISE])
def test_test_channel_discovery_requires_dify_authentication_before_channel_reads(
    monkeypatch: pytest.MonkeyPatch,
    edition: DeploymentEdition,
) -> None:
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", edition)
    monkeypatch.setattr(dify_config, "LOGIN_DISABLED", False)
    monkeypatch.setattr("controllers.console.wraps._is_setup_completed", lambda: True)
    monkeypatch.setattr("libs.login._resolve_current_user", lambda: None)

    def unexpected_read(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("Unauthenticated requests must not read channel configuration")

    monkeypatch.setattr(channel_controller, "application_services", unexpected_read)
    application = Flask(__name__)
    LoginManager(application)
    application.register_blueprint(console_bp)

    response = application.test_client().get(_TEST_CHANNELS_URL)

    assert response.status_code == 401


@pytest.mark.parametrize("mail_available", [False, True])
@pytest.mark.parametrize("role", list(TenantAccountRole))
def test_enterprise_workspace_members_discover_deployment_test_channels(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    mail_available: bool,
    role: TenantAccountRole,
) -> None:
    client, account = channel_client
    account.role = role
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", DeploymentEdition.ENTERPRISE)
    monkeypatch.setattr(mail, "is_inited", lambda: mail_available)
    with sqlite_session_factory.begin() as session:
        session.add(
            HumanInputIMChannel(
                owner_key="deployment",
                provider=IMProvider.FEISHU,
                provider_tenant_id="enterprise-feishu",
                app_identifier="enterprise-app",
                webhook_id="enterprise-private-webhook",
                encrypted_credentials=ChannelEncryptedCredentials(ciphertext="not-decryptable"),
                status=IMChannelStatus.CONNECTED,
            )
        )

    response = client.get(_TEST_CHANNELS_URL)

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"channels": ["email", "feishu"] if mail_available else ["feishu"]}
    assert client.get("/console/api/workspaces/current/human-input/v2/channels").status_code == 501


@pytest.mark.parametrize("mail_available", [False, True])
def test_enterprise_test_channel_discovery_does_not_fall_back_to_workspace_configuration(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    mail_available: bool,
) -> None:
    client, account = channel_client
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", DeploymentEdition.ENTERPRISE)
    monkeypatch.setattr(mail, "is_inited", lambda: mail_available)
    tenant_id = account.current_tenant_id
    assert tenant_id is not None
    with sqlite_session_factory.begin() as session:
        session.add(
            HumanInputEmailProvider(
                tenant_id=tenant_id,
                provider=EmailProviderType.RESEND,
                sender_email="sender@example.com",
                sender_name="Sender",
                encrypted_credentials=ChannelEncryptedCredentials(ciphertext="not-decryptable"),
            )
        )

    response = client.get(_TEST_CHANNELS_URL)

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"channels": ["email"] if mail_available else []}


_APP_ID = "00000000-0000-0000-0000-000000000001"


def _template_url(prefix: str) -> str:
    return f"/console/api/apps/{_APP_ID}/{prefix}/draft/human-input/nodes/approval/message-template/test"


@pytest.mark.parametrize(
    ("prefix", "mode"),
    [("workflows", AppMode.WORKFLOW), ("advanced-chat/workflows", AppMode.ADVANCED_CHAT)],
)
def test_template_test_dispatches_for_current_editor(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    mode: AppMode,
) -> None:
    """Use the real account and app boundaries. No request value can choose another recipient."""
    client, account = channel_client
    tenant_id = account.current_tenant_id
    assert tenant_id is not None
    sqlite_session.add(make_app(app_id=_APP_ID, tenant_id=tenant_id, mode=mode))
    sqlite_session.commit()
    sends: list[tuple[str, str, DebugChannel, dict[str, JsonValue]]] = []

    def send(
        service: MessageTemplateTestService,
        *,
        app_id: str,
        node_id: str,
        channel: DebugChannel,
        inputs: Mapping[str, JsonValue],
    ) -> None:
        assert (service._tenant_id, service._account_id, service._account_email) == (
            tenant_id,
            account.id,
            account.email,
        )
        sends.append((app_id, node_id, channel, dict(inputs)))

    monkeypatch.setattr(MessageTemplateTestService, "send_test", send)
    response = client.post(_template_url(prefix), json={"channel": "email", "inputs": {"#start.name#": "Alice"}})
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {}
    assert sends == [(_APP_ID, "approval", DebugChannel.EMAIL, {"#start.name#": "Alice"})]


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (controller.MessageTemplateTestError("No channel."), 400, "message_template_test_invalid"),
        (controller.MessageTemplateSendError("Provider failed."), 502, "message_template_test_send_failed"),
    ],
)
def test_send_failures_have_explicit_http_errors(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status: int,
    code: str,
) -> None:
    client, account = channel_client
    tenant_id = account.current_tenant_id
    assert tenant_id is not None
    sqlite_session.add(make_app(app_id=_APP_ID, tenant_id=tenant_id, mode=AppMode.WORKFLOW))
    sqlite_session.commit()

    def fail(
        _self: MessageTemplateTestService,
        *,
        app_id: str,
        node_id: str,
        channel: DebugChannel,
        inputs: Mapping[str, JsonValue],
    ) -> Never:
        assert (app_id, node_id, channel, dict(inputs)) == (_APP_ID, "approval", DebugChannel.SLACK, {})
        raise error

    monkeypatch.setattr(MessageTemplateTestService, "send_test", fail)
    response = client.post(_template_url("workflows"), json={"channel": "slack"})
    assert response.status_code == status, response.get_json()
    assert response.get_json()["code"] == code


@pytest.mark.parametrize(
    ("prefix", "mode"),
    [("workflows", AppMode.WORKFLOW), ("advanced-chat/workflows", AppMode.ADVANCED_CHAT)],
)
def test_template_visibility_precedes_editor_check_and_payload(
    channel_client: tuple[FlaskClient, Account],
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    mode: AppMode,
) -> None:
    """With RBAC disabled, hide missing and wrong-mode apps before rejecting non-editors."""
    client, account = channel_client
    account.role = TenantAccountRole.NORMAL
    monkeypatch.setattr(dify_config, "RBAC_ENABLED", False)
    tenant_id = account.current_tenant_id
    assert tenant_id is not None
    url = _template_url(prefix)
    assert client.post(url, json={}).status_code == 404
    model = make_app(app_id=_APP_ID, tenant_id=tenant_id, mode=AppMode.CHAT)
    sqlite_session.add(model)
    sqlite_session.commit()
    assert client.post(url, json={}).status_code == 404
    model.mode = mode
    sqlite_session.commit()
    assert client.post(url, json={}).status_code == 403


@pytest.mark.parametrize("prefix", ["workflows", "advanced-chat/workflows"])
def test_enterprise_template_test_requires_authentication_without_channel_management_gate(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    from flask_login import LoginManager

    from configs import dify_config
    from controllers.console import bp as console_bp
    from enums import DeploymentEdition

    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", DeploymentEdition.ENTERPRISE)
    monkeypatch.setattr(dify_config, "LOGIN_DISABLED", False)
    monkeypatch.setattr("controllers.console.wraps._is_setup_completed", lambda: True)
    monkeypatch.setattr("libs.login._resolve_current_user", lambda: None)

    def unexpected_build() -> Never:
        raise AssertionError("Unauthenticated requests must not build the service")

    monkeypatch.setattr(controller, "application_services", unexpected_build)
    application = Flask(__name__)
    LoginManager(application)
    application.register_blueprint(console_bp)

    response = application.test_client().post(
        _template_url(prefix),
        json={"invalid": "payload"},
    )

    assert response.status_code == 401
