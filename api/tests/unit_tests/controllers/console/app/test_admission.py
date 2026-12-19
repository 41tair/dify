"""Exercise the actual Console account and App gates ahead of the Classic log, preflight and model config handlers."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from flask import Flask, Response
from sqlalchemy import text
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, NotFound, UnprocessableEntity

from adapters.app.console_runtime import ConsoleRuntime
from controllers.common.rbac import locators
from controllers.console.app import (
    admission,
    agent,
    completion,
    message,
    model_config,
    test_credentials,
    workflow,
    workflow_debug,
    workflow_draft,
    workflow_human_input_v2,
    workflow_publication,
    workflow_versions,
)
from controllers.console.app.error import AppNotFoundError
from controllers.console.workspace.error import AccountNotInitializedError
from enums.account import AccountStatus, TenantAccountRole
from enums.app import AppMode
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from machinery.context import AppRequestContext, RequestContext
from models.account import Account, TenantAccountJoin
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from runtime_contracts.generation import InvokeFrom
from services.app.console_admission import ChatOperation, ConsoleMessageApp
from services.app.console_generation import CHAT_MODES, COMPLETION_MODES, DebugTasks
from services.errors.app import ConsoleAppNotFoundError
from tests.helpers.unit.controllers.rbac_introspection import all_rbac_checks
from tests.helpers.unit.model_factories import make_app, make_tenant
from tests.helpers.unit.rbac_fakes import RBACDomain

APP_ID = UUID("12345678-1234-1234-1234-123456789abc")
CONTEXT = RequestContext("request", None, "account-1", "tenant-1")


def _get_logs() -> object:
    """Supply the keyword consumed by the App decorator, as the Flask path converter does."""
    get: Callable[..., object] = agent.AgentLogApi().get
    return get(app_id=APP_ID)


@pytest.fixture
def member(
    console_editor: Account,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
) -> Account:
    """Use a real initialized member and scoped SQLite reads while bypassing only the browser token."""
    for module in (
        admission,
        agent,
        completion,
        locators,
        message,
        model_config,
        test_credentials,
        workflow_draft,
        workflow_publication,
        workflow_versions,
    ):
        monkeypatch.setattr(module, "application_services", lambda: application_service_graph)
    return console_editor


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


def test_debugger_chat_needs_editor_but_completion_checks_app_for_viewer(app: Flask, member: Account) -> None:
    """Chat requires edit first. Completion keeps its separate admission without an editor requirement."""
    member.role = TenantAccountRole.NORMAL
    chat: Callable[..., object] = completion.ChatMessageApi().post
    complete: Callable[..., object] = completion.CompletionMessageApi().post
    with app.test_request_context("/chat", method="POST"), pytest.raises(Forbidden):
        chat(app_id=APP_ID)
    with app.test_request_context("/completion", method="POST"), pytest.raises(AppNotFoundError):
        complete(app_id=APP_ID)


# spec: workspace-rbac/ee-resource-owners-bypass-explicit-rbac-checks-while-other-members-require-permission
@pytest.mark.parametrize("chat", [True, False])
@pytest.mark.usefixtures("member")
def test_debugger_permission_precedes_app_and_payload(
    app: Flask, config_overrides: Callable[..., None], rbac_domain: RBACDomain, chat: bool
) -> None:
    """Both admitted routes require the run scene before app and payload validation."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    post: Callable[..., object] = completion.ChatMessageApi().post if chat else completion.CompletionMessageApi().post
    with app.test_request_context("/debug", method="POST"), pytest.raises(Forbidden):
        post(app_id=APP_ID)
    assert [r.json for r in rbac_domain.transport.requests] == [
        {
            "tenant_id": CONTEXT.active_workspace_id,
            "account_id": CONTEXT.account_id,
            "scene": "app_test_and_run",
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


@pytest.mark.parametrize("mode", [AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.COMPLETION])
@pytest.mark.parametrize("streaming", [False, True])
def test_debug_generation_uses_workspace_actor_and_releases_session_before_stream(
    app: Flask,
    member: Account,
    sqlite_session: Session,
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
    mode: AppMode,
    streaming: bool,
) -> None:
    """Run the admitted route with the real App and account, replacing only the model execution."""
    sqlite_session.add_all(
        [
            member,
            make_tenant(),
            make_app(app_id=str(APP_ID), mode=mode),
            TenantAccountJoin(
                tenant_id=CONTEXT.active_workspace_id, account_id=member.id, role=TenantAccountRole.EDITOR
            ),
        ]
    )
    sqlite_session.commit()

    def generate(**kwargs: object) -> dict[str, str] | Iterator[str]:
        assert kwargs["invoke_from"] == InvokeFrom.DEBUGGER
        assert kwargs["streaming"] is streaming
        user = kwargs["user"]
        assert isinstance(user, Account)
        assert (user.id, user.current_tenant_id) == (CONTEXT.account_id, CONTEXT.active_workspace_id)
        args = kwargs["args"]
        assert isinstance(args, dict)
        assert args["auto_generate_name"] is False
        assert args["model_config"] == {"key": "value"}
        assert "files" not in args

        def frames() -> Iterator[str]:
            session = kwargs["session"]
            assert isinstance(session, Session)
            assert not session.in_transaction()
            assert user not in session
            yield "data: done\n\n"

        return frames() if streaming else {"answer": "done"}

    runtime = application_service_graph.console_generation.runtime
    assert isinstance(runtime, ConsoleRuntime)
    monkeypatch.setattr(runtime, "_generate", generate)
    post: Callable[..., object] = (
        completion.CompletionMessageApi().post if mode == AppMode.COMPLETION else completion.ChatMessageApi().post
    )
    with app.test_request_context(
        "/debug",
        method="POST",
        json={
            "query": "hello",
            "inputs": {},
            "model_config": {"key": "value"},
            "response_mode": "streaming" if streaming else "blocking",
        },
    ):
        response = post(app_id=APP_ID)
        assert isinstance(response, Response)
        assert response.status_code == 200
        if streaming:
            assert response.mimetype == "text/event-stream"
            assert response.get_data(as_text=True) == "data: done\n\n"
        else:
            assert response.get_json() == {"answer": "done"}


@pytest.mark.parametrize("mode", [AppMode.CHAT, AppMode.COMPLETION, AppMode.ADVANCED_CHAT])
def test_stop_debug_task_checks_visibility_and_persisted_chatflow_owner(
    sqlite_session: Session, application_service_graph: ApplicationServices, mode: AppMode
) -> None:
    """Only the admitted App may address its debugger task or account-owned workflow."""
    tasks = create_autospec(DebugTasks, instance=True)
    service = replace(application_service_graph.console_generation, tasks=tasks)
    modes = COMPLETION_MODES if mode == AppMode.COMPLETION else (*CHAT_MODES, AppMode.ADVANCED_CHAT)
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=mode))
    sqlite_session.commit()
    with pytest.raises(ConsoleAppNotFoundError):
        service.stop_app(CONTEXT._replace(active_workspace_id="foreign"), str(APP_ID), "task", modes=modes)
    assert not tasks.mock_calls
    service.stop_app(CONTEXT, str(APP_ID), "task", modes=modes)
    if mode == AppMode.ADVANCED_CHAT:
        tasks.stop_task.assert_not_called()
        tasks.stop_workflow_task.assert_called_once_with(
            tenant_id=CONTEXT.active_workspace_id,
            app_id=str(APP_ID),
            task_id="task",
            app_mode=mode,
            owner=(CreatorUserRole.ACCOUNT, CONTEXT.account_id),
        )
    else:
        tasks.stop_workflow_task.assert_not_called()
        tasks.stop_task.assert_called_once_with("task", InvokeFrom.DEBUGGER, CONTEXT.account_id)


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
    restore: Callable[..., object] = workflow_versions.DraftWorkflowRestoreApi().post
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


@pytest.mark.parametrize(
    "read", [workflow_publication.PublishedWorkflowApi().get, workflow_versions.PublishedAllWorkflowApi().get]
)
@pytest.mark.parametrize("enabled", [False, True])
def test_version_reads_deny_before_app_lookup(
    app: Flask,
    member: Account,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    read: Callable[..., object],
    enabled: bool,
) -> None:
    """A missing App must not mask role or layout denials on either version query."""
    config_overrides(RBAC_ENABLED=enabled)
    member.role = TenantAccountRole.NORMAL
    rbac_domain.transport.response = {"allowed": False}
    with app.test_request_context("/workflows?limit=0"), pytest.raises(Forbidden):
        read(app_id=APP_ID)
    assert [(call.json or {}).get("scene") for call in rbac_domain.transport.requests] == (
        ["app_view_layout"] if enabled else []
    )


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
@pytest.mark.parametrize(
    "publish",
    [
        workflow_publication.PublishedWorkflowApi().post,
        workflow_publication.EvaluationPublishedWorkflowApi().post,
        workflow_publication.WorkflowKindConvertApi().post,
    ],
)
def test_release_role_follows_app_visibility(
    app: Flask,
    member: Account,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
    publish: Callable[..., object],
) -> None:
    """Without RBAC, hide missing Apps before denying non-editors and before parsing input."""
    config_overrides(ENABLE_EVALUATION=True)
    member.role = TenantAccountRole.NORMAL
    with app.test_request_context("/publish", method="POST"), pytest.raises(AppNotFoundError):
        publish(app_id=APP_ID)
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    with app.test_request_context("/publish", method="POST"), pytest.raises(Forbidden):
        publish(app_id=APP_ID)


@pytest.mark.parametrize(
    ("view", "method", "mode"),
    [
        (workflow_publication.ConvertToWorkflowApi().post, "POST", AppMode.CHAT),
        (workflow_publication.WorkflowByIdApi().patch, "PATCH", AppMode.WORKFLOW),
        (workflow_publication.WorkflowByIdApi().delete, "DELETE", AppMode.WORKFLOW),
    ],
)
@pytest.mark.usefixtures("member")
def test_workflow_edit_checks_app_before_rbac(
    app: Flask,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    view: Callable[..., object],
    method: str,
    mode: AppMode,
) -> None:
    """Conversion and version edits check the declared App permission once, only after mode admission."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    path = {"app_id": APP_ID} if method == "POST" else {"app_id": APP_ID, "workflow_id": "source"}
    with app.test_request_context("/workflows", method=method), pytest.raises(AppNotFoundError):
        view(**path)
    assert not rbac_domain.transport.requests
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=mode))
    sqlite_session.commit()
    with app.test_request_context("/workflows", method=method) as request_context:
        request_context.request.view_args = path
        with pytest.raises(Forbidden):
            view(**path)
    assert [check.scene.value for check in all_rbac_checks(view)] == ["app_edit"]
    assert [(call.json or {}).get("scene") for call in rbac_domain.transport.requests] == ["app_edit"]


# spec: workspace-rbac/ee-resource-owners-bypass-explicit-rbac-checks-while-other-members-require-permission
@pytest.mark.parametrize(
    ("write", "scene"),
    [
        (workflow_draft.WorkflowFeaturesApi().post, "app_view_layout"),
        (workflow_publication.PublishedWorkflowApi().post, "app_release_and_version"),
    ],
)
def test_workflow_grant_replaces_editor_role_once(
    app: Flask,
    member: Account,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    write: Callable[..., object],
    scene: str,
) -> None:
    """A granted non-editor reaches validation with one check whether RBAC runs before or after App lookup."""
    config_overrides(RBAC_ENABLED=True)
    member.role = TenantAccountRole.NORMAL
    rbac_domain.transport.response = {"allowed": True}
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    with app.test_request_context("/workflows", method="POST", json={"marked_name": "x" * 21}) as request_context:
        request_context.request.view_args = {"app_id": APP_ID}
        with pytest.raises(UnprocessableEntity):
            write(app_id=APP_ID)
    assert [check.scene.value for check in all_rbac_checks(write)] == [scene]
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": scene,
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


@pytest.mark.parametrize(
    ("method", "scene"),
    [
        (workflow.DefaultBlockConfigsApi().get, "app_view_layout"),
        (workflow.DefaultBlockConfigApi().get, "app_view_layout"),
        (workflow_debug.DraftWorkflowNodeRunApi().post, "app_test_and_run"),
        (workflow_debug.DraftWorkflowNodeLastRunApi().get, "app_view_layout"),
        (workflow_human_input_v2.WorkflowDraftMessageTemplateTestApi().post, "app_test_and_run"),
        (workflow_human_input_v2.AdvancedChatDraftMessageTemplateTestApi().post, "app_test_and_run"),
    ],
)
@pytest.mark.usefixtures("member")
def test_debug_permission_before_missing_app(
    app: Flask,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    method: Callable[..., object],
    scene: str,
) -> None:
    """Check the original run or layout permission before resolving a missing app."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    with app.test_request_context("/debug"), pytest.raises(Forbidden):
        method(app_id=APP_ID)
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": scene,
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]


@pytest.mark.usefixtures("member")
def test_app_admission_rejects_missing_path_id(app: Flask) -> None:
    """The app path is mandatory even for an authenticated editor."""
    run: Callable[..., object] = workflow_debug.DraftWorkflowNodeRunApi().post
    with app.test_request_context("/debug", method="POST"), pytest.raises(ValueError, match="missing app_id"):
        run(node_id="node")


@pytest.mark.parametrize("status", [AgentStatus.ACTIVE, AgentStatus.ARCHIVED])
def test_console_app_admission_preserves_roster_visibility(
    sqlite_session: Session, application_service_graph: ApplicationServices, status: AgentStatus
) -> None:
    """A roster agent keeps a visible app, unlike a workflow-only agent backing app."""
    sqlite_session.add_all(
        [
            make_app(app_id=str(APP_ID), mode=AppMode.AGENT),
            Agent(
                tenant_id=CONTEXT.active_workspace_id,
                name="Roster agent",
                scope=AgentScope.ROSTER,
                source=AgentSource.AGENT_APP,
                status=status,
                app_id=str(APP_ID),
            ),
        ]
    )
    sqlite_session.commit()
    assert application_service_graph.apps.admission.require_app(CONTEXT, str(APP_ID)) == AppRequestContext(
        tenant_id=CONTEXT.active_workspace_id, app_id=str(APP_ID)
    )


@pytest.mark.parametrize(
    ("method", "scene"),
    [
        (workflow_debug.WorkflowDraftHumanInputFormPreviewApi().post, "app_view_layout"),
        (workflow_debug.WorkflowDraftHumanInputDeliveryTestApi().post, "app_test_and_run"),
    ],
)
@pytest.mark.usefixtures("member")
def test_debug_form_checks_visible_app_before_rbac(
    app: Flask,
    sqlite_session: Session,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    method: Callable[..., object],
    scene: str,
) -> None:
    """Missing apps stay hidden. An admitted app retains its RBAC target before payload validation."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    with app.test_request_context("/form", method="POST"), pytest.raises(AppNotFoundError):
        method(app_id=APP_ID, node_id="form")
    assert not rbac_domain.transport.requests
    sqlite_session.add(make_app(app_id=str(APP_ID), mode=AppMode.WORKFLOW))
    sqlite_session.commit()
    with app.test_request_context("/form", method="POST"), pytest.raises(Forbidden):
        method(app_id=APP_ID, node_id="form")
    assert [call.json for call in rbac_domain.transport.requests] == [
        {
            "account_id": CONTEXT.account_id,
            "tenant_id": CONTEXT.active_workspace_id,
            "scene": scene,
            "resource_type": "app",
            "resource_id": str(APP_ID),
        }
    ]
