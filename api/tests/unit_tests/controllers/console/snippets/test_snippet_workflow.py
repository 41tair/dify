"""Console snippet routes using the real composition root and scoped SQLite transactions."""

from collections.abc import Callable, Iterator
from inspect import unwrap

import pytest
from flask import Flask
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest, Forbidden, NotFound, UnprocessableEntity
from werkzeug.local import LocalProxy

from controllers.common.errors import InvalidArgumentError
from controllers.console.app.error import DraftWorkflowNotExist, DraftWorkflowNotSync
from controllers.console.snippets import snippet_workflow as routes
from controllers.console.workspace import snippets as workspace
from enums import DeploymentEdition
from enums.app import AppMode
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from graphon.enums import WorkflowNodeExecutionStatus
from libs import login
from machinery.context import RequestContext
from models.account import Account, TenantAccountJoin, TenantAccountRole
from models.snippet import CustomizedSnippet
from models.workflow import Workflow, WorkflowKind, WorkflowNodeExecutionModel, WorkflowNodeExecutionTriggeredFrom
from services.snippet.application import SnippetScope
from services.workflow_service import WorkflowService
from tests.helpers.unit.controllers.rbac_introspection import all_rbac_checks
from tests.helpers.unit.model_factories import make_account, make_tenant, make_workflow
from tests.helpers.unit.rbac_fakes import RBACDomain

CONTEXT = RequestContext("request", None, "account-1", "tenant-1")
SCOPE = SnippetScope(CONTEXT, "snippet-1")
GRAPH: dict[str, object] = {"nodes": [], "edges": []}
INPUTS = [{"variable": "keyword", "type": "text-input"}]


@pytest.fixture(autouse=True)
def services(
    application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch, sqlite_session: Session
) -> None:
    monkeypatch.setattr(routes, "application_services", lambda: application_service_graph)
    snippet = CustomizedSnippet(
        id=SCOPE.id, tenant_id=SCOPE.tenant_id, name="Owned snippet", type="node", created_by=CONTEXT.account_id
    )
    sqlite_session.add_all(
        [
            snippet,
            make_account(),
            make_tenant(),
            TenantAccountJoin(tenant_id=SCOPE.tenant_id, account_id=CONTEXT.account_id, role=TenantAccountRole.EDITOR),
        ]
    )
    sqlite_session.commit()
    sqlite_session.expunge_all()


@pytest.fixture
def draft(sqlite_session: Session) -> str:
    row = make_workflow(workflow_id="draft-1", app_id=SCOPE.id, kind=WorkflowKind.SNIPPET, graph=GRAPH)
    sqlite_session.add(row)
    sqlite_session.commit()
    sqlite_session.expunge_all()
    return "draft-1"


@pytest.fixture
def member(
    config_overrides: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
) -> Account:
    """Exercise both Console entry points with the same initialized workspace member."""
    account = make_account(tenant=make_tenant(), role=TenantAccountRole.NORMAL, timezone="UTC")
    config_overrides(
        DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, LOGIN_DISABLED=True, INIT_PASSWORD="", RBAC_ENABLED=False
    )
    monkeypatch.setattr(login, "current_user", LocalProxy(lambda: account))
    monkeypatch.setattr(login, "check_csrf_token", lambda *_: None)
    monkeypatch.setattr(workspace, "application_services", lambda: application_service_graph)
    return account


@pytest.mark.usefixtures("member")
@pytest.mark.parametrize("enabled", [False, True])
def test_workflow_hides_snippet_before_editor_and_payload_checks(
    app: Flask, config_overrides: Callable[..., None], rbac_domain: RBACDomain, enabled: bool
) -> None:
    """Deny an existing draft before validation but never reveal a missing snippet through permissions."""
    config_overrides(RBAC_ENABLED=enabled)
    rbac_domain.transport.response = {"allowed": False}
    write: Callable[..., object] = routes.SnippetDraftWorkflowApi().post
    with app.test_request_context("/draft", method="POST"), pytest.raises(NotFound):
        write(snippet_id="missing")
    assert not rbac_domain.transport.requests
    with app.test_request_context("/draft", method="POST"), pytest.raises(Forbidden):
        write(snippet_id=SCOPE.id)
    assert [c.scene.value for c in all_rbac_checks(write)] == ["snippets_create_and_modify"]
    if enabled:
        assert (rbac_domain.transport.only_request.json or {}).get("scene") == "snippets_create_and_modify"
    else:
        assert not rbac_domain.transport.requests


@pytest.mark.usefixtures("member")
def test_workspace_checks_before_lookup_and_workflow_checks_after_grant(
    app: Flask, config_overrides: Callable[..., None], rbac_domain: RBACDomain
) -> None:
    """Workspace deletion requires management. A granted workflow edit reaches payload validation."""
    delete: Callable[..., object] = workspace.CustomizedSnippetDetailApi().delete
    create: Callable[..., object] = workspace.CustomizedSnippetsApi().post
    with app.test_request_context("/snippets", method="POST"), pytest.raises(Forbidden):
        create()
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": False}
    with app.test_request_context("/snippets", method="DELETE"), pytest.raises(Forbidden):
        delete(snippet_id="missing")
    with app.test_request_context("/snippets", method="POST"), pytest.raises(Forbidden):
        create()
    rbac_domain.transport.response = {"allowed": True}
    write: Callable[..., object] = routes.SnippetDraftWorkflowApi().post
    with app.test_request_context("/draft", method="POST"), pytest.raises(UnprocessableEntity):
        write(snippet_id=SCOPE.id)
    assert [(call.json or {}).get("scene") for call in rbac_domain.transport.requests] == [
        "snippets_management",
        "snippets_create_and_modify",
        "snippets_create_and_modify",
    ]


def test_editor_only_routes_do_not_gain_rbac_checks(
    app: Flask, member: Account, config_overrides: Callable[..., None], rbac_domain: RBACDomain
) -> None:
    """Draft configuration and use counting require an editor only when RBAC is disabled."""
    config: Callable[..., object] = routes.SnippetDraftConfigApi().get
    increment: Callable[..., object] = workspace.CustomizedSnippetUseCountIncrementApi().post
    for view in (config, increment):
        with app.test_request_context("/snippets"), pytest.raises(Forbidden):
            view(snippet_id=SCOPE.id)
    config_overrides(RBAC_ENABLED=True)
    with app.test_request_context("/snippets"):
        assert config(snippet_id=SCOPE.id) == {"parallel_depth_limit": 3}
    with app.test_request_context("/snippets", method="POST"):
        assert increment(snippet_id=SCOPE.id) == ({"result": "success", "use_count": 1}, 200)
    assert not rbac_domain.transport.requests


def test_snippet_admission_uses_workspace_and_rejects_missing_path(app: Flask, member: Account) -> None:
    """History requires a scoped snippet even for a caller who needs no editor role."""
    read: Callable[..., object] = routes.SnippetWorkflowRunsApi().get
    with app.test_request_context("/runs"), pytest.raises(ValueError, match="missing snippet_id"):
        read()
    with app.test_request_context("/runs?limit=2"):
        assert read(snippet_id=SCOPE.id) == {"data": [], "has_more": False, "limit": 2}
    member._current_tenant = make_tenant(tenant_id="foreign")
    with app.test_request_context("/runs"), pytest.raises(NotFound, match="Snippet not found"):
        read(snippet_id=SCOPE.id)


def test_draft_missing_and_invalid_graph() -> None:
    api = routes.SnippetDraftWorkflowApi()
    with pytest.raises(DraftWorkflowNotExist):
        unwrap(api.get)(api, SCOPE)
    with pytest.raises(InvalidArgumentError):
        unwrap(api.post)(
            api, routes.SnippetDraftSyncPayload(graph={"nodes": [{"id": "x", "data": {"type": "start"}}]}), SCOPE
        )
    published = routes.SnippetPublishedWorkflowApi()
    assert unwrap(published.get)(published, SCOPE) is None
    with pytest.raises(InvalidArgumentError):
        unwrap(published.post)(published, SCOPE)
    config = routes.SnippetDraftConfigApi()
    assert unwrap(config.get)(config, SCOPE) == {"parallel_depth_limit": 3}


def test_draft_sync_conflict_does_not_replace_saved_inputs() -> None:
    api = routes.SnippetDraftWorkflowApi()
    saved = unwrap(api.post)(api, routes.SnippetDraftSyncPayload(graph=GRAPH, input_fields=INPUTS), SCOPE)
    assert saved["result"] == "success"
    with pytest.raises(DraftWorkflowNotSync):
        unwrap(api.post)(api, routes.SnippetDraftSyncPayload(graph=GRAPH, hash="stale", input_fields=[]), SCOPE)
    result = unwrap(api.get)(api, SCOPE)
    assert result["hash"] == saved["hash"]
    assert result["input_fields"] == INPUTS
    assert result["conversation_variables"] == []
    assert result["created_by"]["id"] == CONTEXT.account_id


def test_published_version_lifecycle_and_active_deletion_guard() -> None:
    draft_api = routes.SnippetDraftWorkflowApi()
    unwrap(draft_api.post)(draft_api, routes.SnippetDraftSyncPayload(graph=GRAPH, input_fields=INPUTS), SCOPE)
    api = routes.SnippetPublishedWorkflowApi()
    assert unwrap(api.post)(api, SCOPE)["result"] == "success"
    published = unwrap(api.get)(api, SCOPE)
    assert published["input_fields"] == INPUTS
    assert published["created_by"]["id"] == CONTEXT.account_id
    workflow_id = published["id"]
    versions = routes.SnippetPublishedAllWorkflowApi()
    page = unwrap(versions.get)(versions, routes.SnippetWorkflowListQuery(), SCOPE)
    assert page["items"] == [published]
    metadata = routes.SnippetWorkflowByIdApi()
    updated = unwrap(metadata.patch)(metadata, routes.WorkflowUpdatePayload(marked_name="Saved"), SCOPE, workflow_id)
    assert updated["marked_name"] == "Saved"
    assert updated["input_fields"] == INPUTS
    with pytest.raises(BadRequest):
        unwrap(metadata.delete)(metadata, SCOPE, workflow_id)
    restore = routes.SnippetDraftWorkflowRestoreApi()
    assert unwrap(restore.post)(restore, SCOPE, workflow_id)["result"] == "success"
    unwrap(api.post)(api, SCOPE)
    assert unwrap(metadata.delete)(metadata, SCOPE, workflow_id) == (None, 204)


def test_version_errors_distinguish_empty_draft_and_missing(draft: str) -> None:
    restore = routes.SnippetDraftWorkflowRestoreApi()
    with pytest.raises(NotFound):
        unwrap(restore.post)(restore, SCOPE, "absent")
    with pytest.raises(BadRequest):
        unwrap(restore.post)(restore, SCOPE, draft)
    api = routes.SnippetWorkflowByIdApi()
    with pytest.raises(InvalidArgumentError):
        unwrap(api.patch)(api, routes.WorkflowUpdatePayload(), SCOPE, "absent")
    with pytest.raises(NotFound):
        unwrap(api.patch)(api, routes.WorkflowUpdatePayload(marked_name="Updated"), SCOPE, "absent")
    with pytest.raises(NotFound):
        unwrap(api.delete)(api, SCOPE, "absent")
    with pytest.raises(BadRequest):
        unwrap(api.delete)(api, SCOPE, draft)


def test_unknown_run_contracts() -> None:
    detail = routes.SnippetWorkflowRunDetailApi()
    with pytest.raises(NotFound, match="Workflow run not found"):
        unwrap(detail.get)(detail, SCOPE, "absent")
    executions = routes.SnippetWorkflowRunNodeExecutionsApi()
    assert unwrap(executions.get)(executions, SCOPE, "absent") == {"data": []}


def test_debug_requires_draft_before_file_resolution() -> None:
    api = routes.SnippetDraftNodeRunApi()
    payload = routes.SnippetDraftNodeRunPayload(inputs={}, files=[{"id": "missing"}])
    with pytest.raises(NotFound, match="Draft workflow not found"):
        unwrap(api.post)(api, payload, SCOPE, "node")
    last = routes.SnippetDraftNodeLastRunApi()
    with pytest.raises(NotFound, match="Draft workflow not found"):
        unwrap(last.get)(last, SCOPE, "node")


@pytest.mark.usefixtures("draft")
def test_missing_last_run() -> None:
    api = routes.SnippetDraftNodeLastRunApi()
    with pytest.raises(NotFound, match="Node last run not found"):
        unwrap(api.get)(api, SCOPE, "node")


def test_stop_task_scopes_to_owner(
    monkeypatch: pytest.MonkeyPatch, application_service_graph: ApplicationServices
) -> None:
    calls: list[dict[str, object]] = []

    def stop(**kwargs: object) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(application_service_graph.app_tasks, "stop_workflow_task", stop)
    api = routes.SnippetWorkflowTaskStopApi()
    assert unwrap(api.post)(api, SCOPE, "task") == {"result": "success"}
    assert calls == [
        {
            "tenant_id": SCOPE.tenant_id,
            "app_id": SCOPE.id,
            "task_id": "task",
            "app_mode": AppMode.WORKFLOW,
            "owner": None,
        }
    ]


@pytest.mark.usefixtures("draft")
@pytest.mark.parametrize(
    ("resource", "model", "method"),
    [
        (routes.SnippetDraftRunLoopNodeApi, routes.SnippetLoopNodeRunPayload, "generate_single_loop"),
        (routes.SnippetDraftRunIterationNodeApi, routes.SnippetIterationNodeRunPayload, "generate_single_iteration"),
        (routes.SnippetDraftWorkflowRunApi, routes.SnippetDraftRunPayload, "generate"),
    ],
)
def test_stream_uses_only_scoped_actor_and_admitted_inputs(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
    resource: type,
    model: type,
    method: str,
) -> None:
    calls: list[dict[str, object]] = []

    def generate(**kwargs: object) -> Iterator[str]:
        calls.append(kwargs)
        yield "data: ok\n\n"

    monkeypatch.setattr(application_service_graph.snippet_generation, method, generate)
    payload = model.model_validate({"inputs": {"items": [1]}, "trace_session_id": "untrusted"})
    with app.test_request_context("/", method="POST"):
        args: list[str] = [] if method == "generate" else ["node"]
        response = unwrap(resource.post)(resource(), payload, SCOPE, *args)
        assert response.mimetype == "text/event-stream"
        assert response.get_data(as_text=True) == "data: ok\n\n"
    (sent,) = calls
    user = sent["user"]
    assert isinstance(user, Account)
    assert user.id == CONTEXT.account_id
    assert user.current_tenant_id == SCOPE.tenant_id
    row = sent["snippet"]
    assert isinstance(row, CustomizedSnippet)
    assert row.id == SCOPE.id
    assert sent["args"] == {"inputs": {"items": [1]}}
    assert sent["streaming"] is True


def test_default_configs_skip_empty_values(monkeypatch: pytest.MonkeyPatch) -> None:
    class Node:
        @staticmethod
        def get_default_config() -> dict[str, str]:
            return {"type": "llm"}

    class Empty:
        @staticmethod
        def get_default_config() -> None:
            return None

    from adapters.snippet import console

    monkeypatch.setattr(
        console,
        "get_node_type_classes_mapping",
        lambda: {
            "llm": {console.LATEST_VERSION: Node},
            "empty": {console.LATEST_VERSION: Empty},
        },
    )
    api = routes.SnippetDefaultBlockConfigsApi()
    assert unwrap(api.get)(api, SCOPE) == [{"type": "llm"}]


def test_single_node_and_last_run_share_the_scoped_trace(
    draft: str,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(_service: WorkflowService, **arguments: object) -> WorkflowNodeExecutionModel:
        workflow = arguments["draft_workflow"]
        assert isinstance(workflow, Workflow)
        assert (workflow.id, workflow.app_id, workflow.tenant_id) == (draft, SCOPE.id, SCOPE.tenant_id)
        assert arguments["user_inputs"] == {"keyword": "hello"}
        assert arguments["query"] == "ask"
        row = WorkflowNodeExecutionModel(
            id="exec-1",
            tenant_id=SCOPE.tenant_id,
            app_id=SCOPE.id,
            workflow_id=draft,
            triggered_from=WorkflowNodeExecutionTriggeredFrom.SINGLE_STEP,
            index=1,
            node_id="node",
            node_type="llm",
            title="Test node",
            inputs='{"keyword":"hello"}',
            outputs='{"text":"success"}',
            process_data='{"details":"preserved"}',
            status=WorkflowNodeExecutionStatus.SUCCEEDED,
            elapsed_time=1.2,
            created_by_role=CreatorUserRole.ACCOUNT,
            created_by=CONTEXT.account_id,
        )
        sqlite_session.add(row)
        sqlite_session.commit()
        sqlite_session.refresh(row)
        sqlite_session.refresh(row, ["offload_data"])
        sqlite_session.expunge(row)
        return row

    monkeypatch.setattr(WorkflowService, "run_draft_workflow_node", execute)
    api = routes.SnippetDraftNodeRunApi()
    payload = routes.SnippetDraftNodeRunPayload(inputs={"keyword": "hello"}, query="ask")
    result = unwrap(api.post)(api, payload, SCOPE, "node")
    assert result["created_by_account"]["id"] == CONTEXT.account_id
    assert result["outputs"] == {"text": "success"}
    assert result["process_data"] == {"details": "preserved"}
    last = routes.SnippetDraftNodeLastRunApi()
    assert unwrap(last.get)(last, SCOPE, "node") == result
