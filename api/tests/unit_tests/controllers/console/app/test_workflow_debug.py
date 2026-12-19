"""Exercise the real Console workflow debugger against SQLite with isolated external effects."""

import inspect
import json
from collections.abc import Callable, Iterator, Mapping
from uuid import UUID, uuid4

import pytest
from flask import Flask
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, NotFound
from werkzeug.local import LocalProxy

from adapters.workflow.debug import DraftExecution
from controllers.console.app import admission
from controllers.console.app import workflow_debug as routes
from controllers.console.app.error import AppNotFoundError
from controllers.web.error import InvokeRateLimitError as InvokeRateLimitHttpError
from core.plugin.impl.exc import PluginInvokeError
from core.workflow.human_input_adapter import EmailDeliveryMethod
from domain.human_input.submission import HumanInputSubmissionValidationError
from enums import DeploymentEdition
from enums.app import AppMode
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from factories import file_factory
from graphon.enums import WorkflowNodeExecutionStatus
from libs import login
from machinery.context import AppRequestContext, RequestContext
from models.account import TenantAccountJoin, TenantAccountRole
from models.human_input import HumanInputForm
from models.model import App
from models.workflow import Workflow, WorkflowNodeExecutionModel, WorkflowNodeExecutionTriggeredFrom
from services.errors.conversation import ConversationNotExistsError
from services.errors.llm import InvokeRateLimitError
from services.human_input_delivery_test_service import DeliveryTestContext, HumanInputDeliveryTestService
from services.trigger.debug_events import TriggerDebugEvent
from services.workflow.debug import DeliveryTest
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account, make_app, make_tenant, make_workflow

_TENANT = str(uuid4())
_USER = str(uuid4())
_APP = str(uuid4())
_METHOD = str(uuid4())
_CONTEXT = RequestContext("request", None, _USER, _TENANT)
_SCOPE = AppRequestContext(tenant_id=_TENANT, app_id=_APP)


@pytest.fixture
def editor(
    sqlite_session: Session, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> ApplicationServices:
    """Persist the membership required by the actual console actor resolver."""
    sqlite_session.add_all(
        [
            make_tenant(tenant_id=_TENANT),
            make_app(tenant_id=_TENANT, app_id=_APP, mode=AppMode.WORKFLOW),
            make_account(account_id=_USER),
            TenantAccountJoin(tenant_id=_TENANT, account_id=_USER, role=TenantAccountRole.OWNER, current=True),
        ]
    )
    sqlite_session.commit()
    monkeypatch.setattr(routes, "application_services", lambda: application_service_graph)
    return application_service_graph


def _draft(session: Session, *, debug: bool = False, enabled: bool = True) -> None:
    """Commit two triggers and a form to verify that every operation reads the same scoped draft."""
    graph: dict[str, object] = {
        "nodes": [
            {"id": "schedule", "data": {"type": "trigger-schedule", "title": "Schedule"}},
            {"id": "hook", "data": {"type": "trigger-webhook", "title": "Hook"}},
            {
                "id": "ask",
                "data": {
                    "type": "human-input",
                    "title": "Ask",
                    "form_content": "Hello {{#source.object.name#}}",
                    "inputs": [
                        {
                            "type": "paragraph",
                            "output_variable_name": "comment",
                            "default": {"type": "variable", "selector": ["source", "object", "default"]},
                        }
                    ],
                    "user_actions": [{"id": "approve", "title": "Approve"}],
                    "delivery_methods": [
                        {
                            "id": _METHOD,
                            "type": "email",
                            "enabled": enabled,
                            "config": {
                                "recipients": {"items": [{"type": "external", "email": "tester@example.com"}]},
                                "subject": "Review",
                                "body": "{{#email.missing#}} {{#url#}}",
                                "debug_mode": debug,
                            },
                        }
                    ],
                },
            },
        ],
        "edges": [],
    }
    session.add(make_workflow(app_id=_APP, tenant_id=_TENANT, created_by=_USER, graph=graph))
    session.commit()


@pytest.fixture
def connections(sqlite_engine: Engine) -> Iterator[list[object]]:
    """Track checked-out connections during polling, external I/O and delayed stream reads."""
    active: list[object] = []

    def checkout(connection: object, *_args: object) -> None:
        active.append(connection)

    def checkin(connection: object, *_args: object) -> None:
        active.remove(connection)

    event.listen(sqlite_engine, "checkout", checkout)
    event.listen(sqlite_engine, "checkin", checkin)
    try:
        yield active
    finally:
        event.remove(sqlite_engine, "checkout", checkout)
        event.remove(sqlite_engine, "checkin", checkin)


def test_missing_draft_and_missing_run(editor: ApplicationServices, sqlite_session: Session) -> None:
    debug = editor.workflow_debug
    with pytest.raises(ValueError, match="Workflow not initialized"):
        debug.form(_CONTEXT, _SCOPE, "ask", {})
    with pytest.raises(ValueError, match="Workflow not found"):
        debug.trigger(_CONTEXT, _SCOPE, "hook")
    api = routes.DraftWorkflowNodeLastRunApi()
    with pytest.raises(NotFound, match="Workflow not found"):
        inspect.unwrap(api.get)(api, _CONTEXT, _SCOPE, "ask")
    _draft(sqlite_session)
    with pytest.raises(NotFound, match="last run not found"):
        inspect.unwrap(api.get)(api, _CONTEXT, _SCOPE, "ask")
    with pytest.raises(ValueError, match="Node type must be human-input"):
        debug.form(_CONTEXT, _SCOPE, "hook", {})
    with pytest.raises(ValueError, match="Delivery method not found"):
        debug.form(_CONTEXT, _SCOPE, "ask", {}, DeliveryTest("missing"))


@pytest.mark.usefixtures("editor")
def test_form_preview_and_submit(sqlite_session: Session) -> None:
    _draft(sqlite_session)
    values = {"#source.object.name#": "Alice", "#source.object.default#": "Approved"}
    preview = routes.WorkflowDraftHumanInputFormPreviewApi()
    body = routes.HumanInputFormPreviewPayload(inputs=values)
    result = inspect.unwrap(preview.post)(preview, body, _CONTEXT, _SCOPE, "ask")
    assert result["form_content"] == "Hello Alice"
    assert result["resolved_default_values"] == {"comment": "Approved"}
    submit = routes.WorkflowDraftHumanInputFormRunApi()
    request = routes.HumanInputFormPreviewSubmitPayload(inputs=values, action="approve", form_inputs={"comment": "ok"})
    outputs = inspect.unwrap(submit.post)(submit, request, _CONTEXT, _SCOPE, "ask")
    assert outputs == {
        "comment": "ok",
        "__action_id": "approve",
        "__action_value": "Approve",
        "__rendered_content": "Hello Alice",
    }


@pytest.mark.usefixtures("editor")
def test_dynamic_form_options_are_previewed_and_enforced_on_submit(sqlite_session: Session) -> None:
    """The captured form resolves select inputs for both operations without altering the draft."""
    _draft(sqlite_session)
    workflow = sqlite_session.scalar(select(Workflow))
    assert workflow is not None
    graph = json.loads(workflow.graph or "{}")
    graph["nodes"][-1]["data"]["inputs"] = [
        {
            "type": "select",
            "output_variable_name": "choice",
            "option_source": {"type": "variable", "selector": ["source", "choices"], "value": []},
        }
    ]
    workflow.graph = json.dumps(graph)
    sqlite_session.commit()
    values = {"#source.object.name#": "Alice", "#source.choices#": ["green", "blue"]}
    preview = routes.WorkflowDraftHumanInputFormPreviewApi()
    invalid = routes.HumanInputFormPreviewPayload(inputs=values | {"#source.choices#": [1, 2]})
    with pytest.raises(ValueError, match="Select options must be a list of strings"):
        inspect.unwrap(preview.post)(preview, invalid, _CONTEXT, _SCOPE, "ask")
    body = routes.HumanInputFormPreviewPayload(inputs=values)
    result = inspect.unwrap(preview.post)(preview, body, _CONTEXT, _SCOPE, "ask")
    assert result["inputs"][0]["option_source"] == {"type": "constant", "value": ["green", "blue"], "selector": []}

    submit = routes.WorkflowDraftHumanInputFormRunApi()
    request = routes.HumanInputFormPreviewSubmitPayload(inputs=values, action="approve", form_inputs={"choice": "red"})
    with pytest.raises(HumanInputSubmissionValidationError, match="Invalid value for select"):
        inspect.unwrap(submit.post)(submit, request, _CONTEXT, _SCOPE, "ask")
    request.form_inputs["choice"] = "green"
    assert inspect.unwrap(submit.post)(submit, request, _CONTEXT, _SCOPE, "ask")["choice"] == "green"
    sqlite_session.refresh(workflow)
    assert json.loads(workflow.graph or "{}") == graph


@pytest.mark.parametrize(("enabled", "debug"), [(False, False), (True, False), (True, True)])
def test_send_after_form_commit(
    editor: ApplicationServices,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    connections: list[object],
    enabled: bool,
    debug: bool,
) -> None:
    _draft(sqlite_session, debug=debug, enabled=enabled)
    sent: list[DeliveryTestContext] = []

    def send(_self: object, *, context: DeliveryTestContext, method: object) -> None:
        assert isinstance(method, EmailDeliveryMethod)
        assert method.enabled is enabled
        assert not connections
        with Session(sqlite_session.get_bind()) as session:
            assert session.get(HumanInputForm, context.template_vars["form_id"]) is not None
        sent.append(context)

    monkeypatch.setattr(HumanInputDeliveryTestService, "send_test", send)
    editor.workflow_debug.form(
        _CONTEXT,
        _SCOPE,
        "ask",
        {"#source.object.name#": "Alice", "#source.object.default#": "ok"},
        DeliveryTest(_METHOD),
    )
    (delivery,) = sent
    assert delivery.rendered_content == "Hello Alice"
    assert [r.email for r in delivery.recipients] == ["test@example.com" if debug else "tester@example.com"]
    assert delivery.recipients[0].form_token


# spec: trigger-workflow-execution/single-node-schedule-debug-executes-immediately-while-multi-node-debug-waits-for-due-time  # noqa: E501
def test_schedule_node_bypasses_polling_while_run_all_waits(
    editor: ApplicationServices, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, connections: list[object]
) -> None:
    _draft(sqlite_session)
    polled: list[str] = []

    def poll(**kwargs: object) -> None:
        assert not connections
        assert kwargs["tenant_id"] == _TENANT
        assert kwargs["user_id"] == _USER
        assert kwargs["app_id"] == _APP
        config = kwargs["node_config"]
        assert isinstance(config, dict)
        polled.append(config["id"])

    def execute(_self: object, node_id: str, args: Mapping[str, object]) -> dict[str, str]:
        assert not connections
        assert args == {}
        return {"node_id": node_id}

    monkeypatch.setattr(editor.triggers.debug, "poll", poll)
    monkeypatch.setattr(DraftExecution, "trigger_node", execute)
    node = routes.DraftWorkflowTriggerNodeApi()
    assert inspect.unwrap(node.post)(node, _CONTEXT, _SCOPE, "schedule") == {"node_id": "schedule"}
    assert polled == []
    all_nodes = routes.DraftWorkflowTriggerRunAllApi()
    payload = routes.DraftWorkflowTriggerRunAllPayload(node_ids=["schedule", "hook"])
    assert inspect.unwrap(all_nodes.post)(all_nodes, payload, _CONTEXT, _SCOPE) == {
        "status": "waiting",
        "retry_in": 2000,
    }
    assert polled == ["schedule", "hook"]


def test_first_ready_trigger_releases_read_before_stream(
    app: Flask,
    editor: ApplicationServices,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    connections: list[object],
) -> None:
    _draft(sqlite_session)

    def poll(**_kwargs: object) -> TriggerDebugEvent:
        assert not connections
        return TriggerDebugEvent(node_id="hook", workflow_args={"inputs": {"ok": True}})

    def stream() -> Iterator[str]:
        assert not connections
        yield "data: ready\n\n"

    def generate(**kwargs: object) -> Iterator[str]:
        assert not connections
        assert kwargs["root_node_id"] == "hook"
        assert kwargs["args"] == {"inputs": {"ok": True}}
        session = kwargs["session"]
        assert isinstance(session, Session)
        session.scalar(select(Workflow.id))
        return stream()

    monkeypatch.setattr(editor.triggers.debug, "poll", poll)
    monkeypatch.setattr(editor.app_generation, "generate", generate)
    api = routes.DraftWorkflowTriggerRunAllApi()
    payload = routes.DraftWorkflowTriggerRunAllPayload(node_ids=["hook", "no-such-node"])
    with app.test_request_context():
        response = inspect.unwrap(api.post)(api, payload, _CONTEXT, _SCOPE)
        assert response.mimetype == "text/event-stream"
        assert response.get_data(as_text=True) == "data: ready\n\n"
    assert not connections


@pytest.mark.parametrize("inputs", [None, {}, {"items": [1]}])
@pytest.mark.parametrize(
    ("resource", "model", "mode", "method"),
    [
        (
            routes.AdvancedChatDraftRunLoopNodeApi,
            routes.LoopNodeRunPayload,
            AppMode.ADVANCED_CHAT,
            "generate_single_loop",
        ),
        (
            routes.AdvancedChatDraftRunIterationNodeApi,
            routes.IterationNodeRunPayload,
            AppMode.ADVANCED_CHAT,
            "generate_single_iteration",
        ),
        (routes.WorkflowDraftRunLoopNodeApi, routes.LoopNodeRunPayload, AppMode.WORKFLOW, "generate_single_loop"),
        (
            routes.WorkflowDraftRunIterationNodeApi,
            routes.IterationNodeRunPayload,
            AppMode.WORKFLOW,
            "generate_single_iteration",
        ),
    ],
)
def test_container_stream_only_forwards_admitted_inputs(
    app: Flask,
    editor: ApplicationServices,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    resource: type,
    model: type,
    mode: AppMode,
    method: str,
    inputs: dict[str, object] | None,
) -> None:
    target = sqlite_session.get(App, _APP)
    assert target is not None
    target.mode = mode
    sqlite_session.commit()

    def launch(**kwargs: object) -> list[str]:
        assert kwargs["args"] == {"inputs": inputs}
        assert kwargs["node_id"] == "node"
        assert kwargs["streaming"] is True
        return ["data: ok\n\n"]

    monkeypatch.setattr(editor.app_generation, method, launch)
    payload = model.model_validate({"inputs": inputs, "trace_session_id": "untrusted"})
    with app.test_request_context():
        response = inspect.unwrap(resource.post)(resource(), payload, _CONTEXT, _SCOPE, "node")
        assert response.mimetype == "text/event-stream"
        assert response.get_data(as_text=True) == "data: ok\n\n"


def test_advanced_chat_trace_and_conversation_error(
    app: Flask, editor: ApplicationServices, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = sqlite_session.get(App, _APP)
    assert target is not None
    target.mode = AppMode.ADVANCED_CHAT
    sqlite_session.commit()

    def generate(**kwargs: object) -> None:
        assert kwargs["args"] == {"inputs": {}, "query": "", "external_trace_id": "trace"}
        raise ConversationNotExistsError

    monkeypatch.setattr(editor.app_generation, "generate", generate)
    api = routes.AdvancedChatDraftWorkflowRunApi()
    with (
        app.test_request_context(headers={"X-Trace-Id": "trace"}),
        pytest.raises(NotFound, match="Conversation Not Exists"),
    ):
        inspect.unwrap(api.post)(api, routes.AdvancedChatWorkflowRunPayload(inputs={}), _CONTEXT, _SCOPE)


def test_trigger_errors_keep_endpoint_specific_bodies(
    app: Flask, editor: ApplicationServices, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _draft(sqlite_session)
    api = routes.DraftWorkflowTriggerRunAllApi()
    payload = routes.DraftWorkflowTriggerRunAllPayload(node_ids=["hook"])

    def run() -> object:
        with app.test_request_context():
            return inspect.unwrap(api.post)(api, payload, _CONTEXT, _SCOPE)

    plugin_error = PluginInvokeError("invalid provider")

    def reject(**_kwargs: object) -> None:
        raise plugin_error

    monkeypatch.setattr(editor.triggers.debug, "poll", reject)
    assert run() == ({"status": "error", "error": plugin_error.to_user_friendly_error()}, 400)
    monkeypatch.setattr(
        editor.triggers.debug, "poll", lambda **_kwargs: TriggerDebugEvent(node_id="hook", workflow_args={})
    )

    def limited(**_kwargs: object) -> None:
        raise InvokeRateLimitError("busy")

    monkeypatch.setattr(editor.app_generation, "generate", limited)
    with pytest.raises(InvokeRateLimitHttpError):
        run()
    monkeypatch.setattr(editor.app_generation, "generate", reject)
    assert run() == ({"status": "error"}, 400)
    monkeypatch.setattr(DraftExecution, "_run", lambda *_args: reject())
    node = routes.DraftWorkflowTriggerNodeApi()
    assert inspect.unwrap(node.post)(node, _CONTEXT, _SCOPE, "hook") == (
        {"status": "error", "error": "An unexpected error occurred while running the node."},
        400,
    )


def test_last_run_scopes_draft_and_detaches_creator(editor: ApplicationServices, sqlite_session: Session) -> None:
    _draft(sqlite_session)
    workflow = sqlite_session.scalar(select(Workflow))
    assert workflow is not None
    row = WorkflowNodeExecutionModel(
        tenant_id=_TENANT,
        app_id=_APP,
        workflow_id=workflow.id,
        node_id="ask",
        node_type="human-input",
        index=1,
        triggered_from=WorkflowNodeExecutionTriggeredFrom.SINGLE_STEP,
        title="Ask",
        status=WorkflowNodeExecutionStatus.SUCCEEDED,
        created_by_role=CreatorUserRole.ACCOUNT,
        created_by=_USER,
        outputs='{"answer":"ok"}',
    )
    sqlite_session.add(row)
    sqlite_session.commit()
    trace = editor.workflow_debug.last_run(_SCOPE, "ask")
    assert isinstance(trace.created_by_account, dict)
    api = routes.DraftWorkflowNodeLastRunApi()
    result = inspect.unwrap(api.get)(api, _CONTEXT, _SCOPE, "ask")
    assert result["created_by_account"]["id"] == _USER
    assert result["outputs"] == {"answer": "ok"}
    assert result["status"] == "succeeded"


def test_stop_only_visible_workflow(editor: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def stop(**kwargs: object) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(editor.app_tasks, "stop_workflow_task", stop)
    api = routes.WorkflowTaskStopApi()
    with pytest.raises(AppNotFoundError):
        inspect.unwrap(api.post)(api, _CONTEXT, uuid4(), "task")
    result = inspect.unwrap(api.post)(api, _CONTEXT, UUID(_APP), "task")
    assert result == {"result": "success"}
    assert calls == [
        {"tenant_id": _TENANT, "app_id": _APP, "task_id": "task", "app_mode": AppMode.WORKFLOW, "owner": None}
    ]


def test_trigger_admission_order(
    app: Flask, editor: ApplicationServices, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = make_account(account_id=_USER, tenant=make_tenant(tenant_id=_TENANT), role=TenantAccountRole.NORMAL)
    apply_config_overrides(
        monkeypatch,
        DEPLOYMENT_EDITION=DeploymentEdition.CLOUD,
        LOGIN_DISABLED=True,
        INIT_PASSWORD="",
        RBAC_ENABLED=False,
    )
    monkeypatch.setattr(login, "current_user", LocalProxy(lambda: actor))
    monkeypatch.setattr(login, "check_csrf_token", lambda *_args: None)
    monkeypatch.setattr(admission, "application_services", lambda: editor)
    run: Callable[..., object] = routes.DraftWorkflowTriggerRunApi().post
    run_node: Callable[..., object] = routes.DraftWorkflowTriggerNodeApi().post
    with app.test_request_context("/", method="POST", json={"node_id": "hook"}):
        with pytest.raises(Forbidden):
            run(app_id=uuid4())
        with pytest.raises(AppNotFoundError):
            run_node(app_id=uuid4(), node_id="hook")
        actor.role = TenantAccountRole.EDITOR
        _draft(sqlite_session)
        monkeypatch.setattr(editor.triggers.debug, "poll", lambda **_kwargs: None)
        assert run(app_id=UUID(_APP)) == {"status": "waiting", "retry_in": 2000}


@pytest.mark.parametrize("enabled", [True, False])
def test_editor_file_policy_uses_admitted_tenant(
    editor: ApplicationServices, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    sqlite_session.add(
        make_workflow(
            tenant_id=_TENANT, app_id=_APP, graph={"nodes": []}, features={"file_upload": {"enabled": enabled}}
        )
    )
    sqlite_session.commit()
    files = [{"id": "input"}]
    tenants: list[object] = []

    def build(**kwargs: object) -> list[object]:
        assert kwargs["mappings"] == files
        tenants.append(kwargs["tenant_id"])
        return []

    monkeypatch.setattr(file_factory, "build_from_mappings", build)

    def execute(_self: object, *_args: object) -> None:
        raise ValueError("node reached")

    monkeypatch.setattr(DraftExecution, "_run", execute)
    with pytest.raises(ValueError, match="node reached"):
        editor.workflow_debug.node(_CONTEXT, _SCOPE, "start", inputs={}, query="", files=files)
    assert tenants == ([_TENANT] if enabled else [])
