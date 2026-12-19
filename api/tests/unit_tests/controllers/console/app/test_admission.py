"""Exercise the actual Console account and App gates ahead of the Classic log, preflight and model config handlers."""

from collections.abc import Callable
from uuid import UUID

import pytest
from flask import Flask
from sqlalchemy import text
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, NotFound, UnprocessableEntity
from werkzeug.local import LocalProxy

from controllers.common.rbac import locators
from controllers.console.app import (
    admission,
    agent,
    message,
    model_config,
    test_credentials,
    workflow_draft,
    workflow_publication,
)
from controllers.console.app.error import AppNotFoundError
from controllers.console.workspace.error import AccountNotInitializedError
from enums import DeploymentEdition
from enums.account import AccountStatus, TenantAccountRole
from enums.app import AppMode
from extensions.ext_application_services import ApplicationServices
from libs import login
from machinery.context import AppRequestContext, RequestContext
from models.account import Account
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from services.app.console_admission import ChatOperation, ConsoleMessageApp
from tests.helpers.unit.model_factories import make_account, make_app, make_tenant
from tests.helpers.unit.rbac_fakes import RBACDomain

APP_ID = UUID("12345678-1234-1234-1234-123456789abc")
CONTEXT = RequestContext("request", None, "account-1", "tenant-1")


def _get_logs() -> object:
    """Supply the keyword consumed by the App decorator, as the Flask path converter does."""
    get: Callable[..., object] = agent.AgentLogApi().get
    return get(app_id=APP_ID)


@pytest.fixture
def member(
    config_overrides: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
) -> Account:
    """Use a real initialized member and scoped SQLite reads while bypassing only the browser token."""
    account = make_account(tenant=make_tenant(), role=TenantAccountRole.EDITOR, timezone="UTC")
    config_overrides(
        DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, LOGIN_DISABLED=True, INIT_PASSWORD="", RBAC_ENABLED=False
    )
    monkeypatch.setattr(login, "current_user", LocalProxy(lambda: account))
    monkeypatch.setattr(login, "check_csrf_token", lambda *_: None)
    for module in (
        admission,
        agent,
        locators,
        message,
        model_config,
        test_credentials,
        workflow_draft,
        workflow_publication,
    ):
        monkeypatch.setattr(module, "application_services", lambda: application_service_graph)
    return account


@pytest.mark.parametrize("case", ["missing", "foreign", "disabled", "workflow", "archived", "mode"])
@pytest.mark.usefixtures("member")
def test_invisible_or_wrong_mode_precedes_invalid_log_query(app: Flask, sqlite_session: Session, case: str) -> None:
    """Missing query fields must not mask a missing, hidden, or unsupported App."""
    mode = AppMode.AGENT if case in {"workflow", "archived"} else AppMode.CHAT
    if case != "missing":
        workspace = "another" if case == "foreign" else CONTEXT.active_workspace_id
        sqlite_session.add(make_app(app_id=str(APP_ID), mode=mode, tenant_id=workspace))
        if mode == AppMode.AGENT:
            sqlite_session.add(
                Agent(
                    tenant_id=workspace,
                    name="Workflow runtime",
                    scope=AgentScope.WORKFLOW_ONLY,
                    source=AgentSource.WORKFLOW,
                    status=AgentStatus.ARCHIVED if case == "archived" else AgentStatus.ACTIVE,
                    backing_app_id=str(APP_ID),
                )
            )
        if case == "disabled":
            sqlite_session.flush()
            sqlite_session.execute(text("UPDATE apps SET status = 'disabled' WHERE id = :id"), {"id": str(APP_ID)})
        sqlite_session.commit()

    with app.test_request_context("/logs"), pytest.raises(AppNotFoundError) as error:
        _get_logs()
    expected = "App mode is not in the supported list: {'agent-chat'}" if case == "mode" else "App not found."
    assert error.value.description == expected


def test_admitted_app_is_detached_before_log_query_validation(
    app: Flask, member: Account, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    """An owned visible Classic App admits its scope before query validation and message retrieval."""
    sqlite_session.add_all([member, make_app(app_id=str(APP_ID), mode=AppMode.AGENT_CHAT)])
    sqlite_session.commit()
    assert application_service_graph.apps.admission.require_app(CONTEXT, str(APP_ID)) == AppRequestContext(
        app_id=str(APP_ID), tenant_id=CONTEXT.active_workspace_id
    )
    with app.test_request_context("/logs"), pytest.raises(UnprocessableEntity):
        _get_logs()
    with (
        app.test_request_context(f"/logs?message_id={APP_ID}&conversation_id={APP_ID}"),
        pytest.raises(ValueError, match="Conversation not found"),
    ):
        _get_logs()


# spec: workspace-rbac/ee-resource-owners-bypass-explicit-rbac-checks-while-other-members-require-permission
@pytest.mark.parametrize("preflight", [False, True])
@pytest.mark.usefixtures("member")
def test_permission_denial_precedes_app_or_draft_lookup(
    app: Flask, rbac_domain: RBACDomain, config_overrides: Callable[..., None], preflight: bool
) -> None:
    """Even when the App is missing the route's first applicable denial must remain forbidden."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    request_view: Callable[..., object] = (
        test_credentials.TestCredentialPreflightApi().post if preflight else agent.AgentLogApi().get
    )
    with app.test_request_context("/apps", method="POST" if preflight else "GET"), pytest.raises(Forbidden):
        request_view(app_id=APP_ID)
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": "app_test_and_run" if preflight else "app_view_layout",
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
def test_legacy_viewer_cannot_preflight_a_draft(app: Flask, member: Account) -> None:
    """Role denial takes precedence over the missing draft when RBAC is disabled."""
    member.role = TenantAccountRole.NORMAL
    with app.test_request_context("/preflight", method="POST"), pytest.raises(Forbidden):
        test_credentials.TestCredentialPreflightApi().post(app_id=str(APP_ID))


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
def test_model_config_requires_edit_before_initialization(app: Flask, member: Account) -> None:
    member.status = AccountStatus.UNINITIALIZED
    member.role = TenantAccountRole.NORMAL
    post: Callable[..., object] = model_config.ModelConfigResource().post
    with app.test_request_context("/model-config", method="POST"), pytest.raises(Forbidden):
        post(app_id=APP_ID)
    member.role = TenantAccountRole.EDITOR
    with app.test_request_context("/model-config", method="POST"), pytest.raises(AccountNotInitializedError):
        post(app_id=APP_ID)


# spec: workspace-rbac/ee-resource-owners-bypass-explicit-rbac-checks-while-other-members-require-permission
def test_model_config_requires_layout_permission_before_initialization(
    app: Flask, member: Account, rbac_domain: RBACDomain, config_overrides: Callable[..., None]
) -> None:
    member.status = AccountStatus.UNINITIALIZED
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    post: Callable[..., object] = model_config.ModelConfigResource().post
    with app.test_request_context("/model-config", method="POST"), pytest.raises(Forbidden):
        post(app_id=APP_ID)
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": "app_view_layout",
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


@pytest.mark.usefixtures("member")
def test_model_config_rejects_workflow_before_payload_validation(app: Flask, sqlite_session: Session) -> None:
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    post: Callable[..., object] = model_config.ModelConfigResource().post
    with app.test_request_context("/model-config", method="POST"), pytest.raises(AppNotFoundError):
        post(app_id=APP_ID)


@pytest.mark.usefixtures("member")
def test_chat_list_validates_payload_before_hiding_missing_app(app: Flask) -> None:
    """A malformed conversation filter precedes app lookup, unlike statistics date bounds."""
    get: Callable[..., object] = message.ChatMessageListApi().get
    with app.test_request_context("/chat-messages"), pytest.raises(UnprocessableEntity):
        get(app_id=APP_ID)
    with app.test_request_context(f"/chat-messages?conversation_id={APP_ID}"), pytest.raises(AppNotFoundError) as error:
        get(app_id=APP_ID)
    assert error.value.description == "App not found."


@pytest.mark.usefixtures("member")
@pytest.mark.parametrize("chat", [ChatOperation.MESSAGES, ChatOperation.SUGGESTIONS])
def test_console_message_modes_preserve_diagnostics_and_unrestricted_detail(
    sqlite_session: Session, application_service_graph: ApplicationServices, chat: ChatOperation
) -> None:
    """Only list and suggestion admission restrict modes. Feedback and detail accept visible completion apps."""
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.COMPLETION))
    sqlite_session.commit()
    with pytest.raises(AppNotFoundError) as error:
        message._message_app(CONTEXT, APP_ID, chat=chat)
    assert error.value.description == f"App mode does not support {chat.value}"
    assert application_service_graph.apps.admission.require_message_app(
        CONTEXT, str(APP_ID), chat=None
    ) == ConsoleMessageApp(tenant_id=CONTEXT.active_workspace_id, app_id=str(APP_ID), mode=AppMode.COMPLETION)


@pytest.mark.parametrize("features", [False, True])
def test_draft_editor_preserves_read_and_write_gate_order(
    app: Flask, member: Account, sqlite_session: Session, features: bool
) -> None:
    """Reads check editor permissions first. Writes hide missing apps before role and body validation."""
    member.role = TenantAccountRole.NORMAL
    read: Callable[..., object] = workflow_draft.DraftWorkflowApi().get
    write: Callable[..., object] = (
        workflow_draft.WorkflowFeaturesApi().post if features else workflow_draft.DraftWorkflowApi().post
    )
    with app.test_request_context("/draft"), pytest.raises(Forbidden):
        read(app_id=APP_ID)
    with app.test_request_context("/draft", method="POST"), pytest.raises(AppNotFoundError):
        write(app_id=APP_ID)
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    with app.test_request_context("/draft", method="POST"), pytest.raises(Forbidden):
        write(app_id=APP_ID)


@pytest.mark.usefixtures("member")
def test_draft_write_checks_layout_before_body_validation(
    app: Flask, sqlite_session: Session, config_overrides: Callable[..., None], rbac_domain: RBACDomain
) -> None:
    """Resolve the original Flask path even after app admission has consumed the keyword."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.ADVANCED_CHAT))
    sqlite_session.commit()
    write: Callable[..., object] = workflow_draft.DraftWorkflowApi().post
    with app.test_request_context("/draft", method="POST") as request_context:
        request_context.request.view_args = {"app_id": APP_ID}
        with pytest.raises(Forbidden):
            write(app_id=APP_ID)
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": "app_view_layout",
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


@pytest.mark.usefixtures("member")
def test_publication_release_gate_and_restore_have_distinct_order(
    app: Flask, config_overrides: Callable[..., None], rbac_domain: RBACDomain, sqlite_session: Session
) -> None:
    """Release precedes App lookup on publish. Restore hides missing Apps before asking for release."""
    config_overrides(RBAC_ENABLED=True, ENABLE_EVALUATION=False)
    rbac_domain.transport.response = {"allowed": False}
    publish: Callable[..., object] = workflow_publication.PublishedWorkflowApi().post
    evaluator: Callable[..., object] = workflow_publication.EvaluationPublishedWorkflowApi().post
    convert: Callable[..., object] = workflow_publication.WorkflowKindConvertApi().post
    restore: Callable[..., object] = workflow_publication.DraftWorkflowRestoreApi().post
    for view in (evaluator, convert):
        with app.test_request_context("/evaluation", method="POST"), pytest.raises(NotFound):
            view(app_id=APP_ID)
    with app.test_request_context("/restore", method="POST"), pytest.raises(AppNotFoundError):
        restore(app_id=APP_ID, workflow_id="source")
    assert not rbac_domain.transport.requests
    with app.test_request_context("/publish", method="POST"), pytest.raises(Forbidden):
        publish(app_id=APP_ID)
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    with app.test_request_context("/restore", method="POST") as request_context:
        request_context.request.view_args = {"app_id": APP_ID, "workflow_id": "source"}
        with pytest.raises(Forbidden):
            restore(app_id=APP_ID, workflow_id="source")
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": "app_release_and_version",
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ] * 2
