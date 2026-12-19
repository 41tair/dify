"""Exercise Console version operations against the composed service and real SQLite transactions."""

import json
from collections.abc import Callable, Iterable
from dataclasses import replace
from inspect import unwrap

import pytest
from blinker import Signal
from flask import Flask
from sqlalchemy import event, select
from sqlalchemy.orm import Session, object_session, sessionmaker
from werkzeug.exceptions import BadRequest, Forbidden, NotFound, ServiceUnavailable

from controllers.common.errors import InvalidArgumentError
from controllers.console.app import workflow_publication as routes
from controllers.console.app import workflow_versions as versions
from controllers.console.app.error import DraftWorkflowNotSync, TriggerNodeLimitExceededError
from controllers.console.error import PaidPlanRequiredError
from core.helper import encrypter
from enums import CloudPlan, DeploymentEdition, WorkflowKind
from enums.account import TenantAccountRole
from enums.app import AppMode
from extensions.ext_application_services import ApplicationServices
from machinery.context import AppRequestContext, RequestContext
from models.account import TenantAccountJoin
from models.agent import WorkflowAgentBindingType, WorkflowAgentNodeBinding
from models.model import App, AppModelConfig
from models.workflow import Workflow
from services import workflow_service
from services import workflow_variable_reference_validator as advisory
from services.errors.billing import BillingError
from services.feature_service import FeatureService
from services.workflow.publication_contracts import WorkflowPublishEntitlement
from services.workflow.tool_credentials import WorkflowToolEndUserAuthError
from tests.helpers.unit.model_factories import make_account, make_app, make_tenant, make_workflow

_CONTEXT = RequestContext("request", None, "account-1", "tenant-1")
_APP = AppRequestContext(tenant_id="tenant-1", app_id="app-1")
_GRAPH: dict[str, object] = {
    "nodes": [{"id": "end", "data": {"type": "end", "outputs": [{"variable": "score"}]}}],
    "edges": [],
}


@pytest.fixture(autouse=True)
def publication(
    app: Flask,
    application_service_graph: ApplicationServices,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
) -> Signal:
    """Admit one workspace with no network receivers and a draft suitable for either kind."""
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE, ENABLE_EVALUATION=True)
    signal = Signal()
    monkeypatch.setattr(workflow_service, "app_published_workflow_was_updated", signal)
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    with sqlite_session_factory.begin() as session:
        session.add_all(
            [
                make_account(),
                make_tenant(),
                TenantAccountJoin(
                    tenant_id=_APP.tenant_id, account_id=_CONTEXT.account_id, role=TenantAccountRole.EDITOR
                ),
                make_app(mode=AppMode.WORKFLOW),
                make_workflow(workflow_id="draft", graph=_GRAPH),
            ]
        )
    return signal


def _publish(*, evaluation: bool = False) -> dict[str, object]:
    view = routes.EvaluationPublishedWorkflowApi() if evaluation else routes.PublishedWorkflowApi()
    return unwrap(view.post)(
        view, routes.PublishWorkflowPayload(marked_name="Title", marked_comment="Note"), _CONTEXT, _APP
    )


def _convert(app: Flask, target: str) -> dict[str, object]:
    view = routes.WorkflowKindConvertApi()
    with app.test_request_context("/convert-type", method="POST", query_string={"target_type": target}):
        return unwrap(view.post)(view, _CONTEXT, _APP)


def _active() -> dict[str, object] | None:
    view = routes.PublishedWorkflowApi()
    return unwrap(view.get)(view, _CONTEXT, _APP)


def test_evaluator_publication_and_conversion(app: Flask, publication: Signal) -> None:
    calls: list[WorkflowKind] = []

    def receive(sender: App, *, published_workflow: Workflow, session: Session) -> None:
        assert object_session(sender) is session
        assert session.in_transaction()
        calls.append(published_workflow.resolved_kind)

    publication.connect(receive)
    assert _active() is None
    response = _publish(evaluation=True)
    assert response["warning"] is None
    assert isinstance(response["created_at"], int)
    active = _active()
    assert active is not None
    assert active["marked_name"] == "Title"
    assert active["marked_comment"] == "Note"
    assert active["version_number"] == 1
    assert active["created_by"] == {"id": "account-1", "name": "Test User", "email": "test@example.com"}
    assert active["tool_published"] is False
    assert "warning" not in _publish()
    assert _convert(app, "evaluation")["kind"] == "evaluation"
    converted = _convert(app, "workflow")
    assert converted["kind"] == "standard"
    assert converted["type"] == "workflow"
    assert isinstance(converted["updated_at"], int)
    assert _convert(app, "evaluation")["workflow_id"] == converted["workflow_id"]
    assert calls == [WorkflowKind.EVALUATION, WorkflowKind.EVALUATION, WorkflowKind.STANDARD, WorkflowKind.EVALUATION]


@pytest.mark.parametrize("error", [RuntimeError, WorkflowToolEndUserAuthError])
def test_publication_receiver_error_rolls_back(
    publication: Signal, sqlite_session: Session, error: type[Exception]
) -> None:
    def fail(sender: App, *, published_workflow: Workflow, session: Session) -> None:
        assert published_workflow.version_number == 1
        sender.name = "rollback"
        session.flush()
        raise error("failed")

    publication.connect(fail)
    with pytest.raises(BadRequest if error is WorkflowToolEndUserAuthError else RuntimeError):
        _publish()
    assert _active() is None
    assert list(sqlite_session.scalars(select(Workflow.id))) == ["draft"]
    assert sqlite_session.scalars(select(App)).one().name != "rollback"


def test_changed_draft_repeats_preflight_before_activation(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """The second editor commits during credential checks. Only the newly validated graph may be published."""
    seen: list[str] = []

    def validate(_service: workflow_service.WorkflowService, draft: Workflow) -> None:
        assert object_session(draft) is None
        seen.append(draft.graph_dict["nodes"][0]["id"])
        if len(seen) == 1:
            with sqlite_session_factory.begin() as writer:
                writer.scalars(select(Workflow)).one().graph = json.dumps(
                    {"nodes": [{"id": "new", "data": {"type": "start"}}], "edges": []}
                )

    monkeypatch.setattr(workflow_service.WorkflowService, "_validate_publish_tool_credentials", validate)
    _publish()
    assert seen == ["end", "new"]
    with sqlite_session_factory() as session:
        row = session.scalars(select(Workflow).where(Workflow.version != Workflow.VERSION_DRAFT)).one()
        assert row.graph_dict["nodes"][0]["id"] == "new"
        assert row.version_number == 1


@pytest.mark.parametrize("evaluation", [False, True])
def test_persistent_edits_abort_publication_without_activating_unchecked_graph(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session], evaluation: bool
) -> None:
    """A busy editor must not leave a request retrying credential checks indefinitely."""

    def edit(_service: workflow_service.WorkflowService, draft: Workflow) -> None:
        assert object_session(draft) is None
        with sqlite_session_factory.begin() as writer:
            current = writer.scalars(select(Workflow)).one()
            graph = current.graph_dict
            revision = graph.get("revision", 0) + 1
            assert revision <= 3, "publication kept retrying after repeated conflicts"
            current.graph = json.dumps({**graph, "revision": revision})

    monkeypatch.setattr(workflow_service.WorkflowService, "_validate_publish_tool_credentials", edit)
    with pytest.raises(DraftWorkflowNotSync) as conflict:
        _publish(evaluation=evaluation)
    assert conflict.value.code == 409
    assert _active() is None
    with sqlite_session_factory() as reader:
        assert reader.scalars(select(Workflow)).one().graph_dict["revision"] == 3


@pytest.mark.parametrize("failure", ["none", "checker", "formatter"])
def test_warning_is_advisory_after_commit(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    graph = {
        "nodes": [
            {"id": "start", "data": {"type": "start"}},
            {"id": "branch", "data": {"type": "if-else"}},
            {"id": "producer", "data": {"type": "code", "title": "Producer"}},
            {
                "id": "consumer",
                "data": {"type": "answer", "title": "Consumer", "answer": "{{#producer.text#}}"},
            },
        ],
        "edges": [
            {"source": "start", "target": "branch"},
            {"source": "branch", "target": "producer", "sourceHandle": "true"},
            {"source": "branch", "target": "consumer", "sourceHandle": "false"},
        ],
    }
    sqlite_session.scalars(select(Workflow)).one().graph = json.dumps(graph)
    sqlite_session.commit()

    def fail(_value: object) -> None:
        raise RuntimeError("advisory failed")

    if failure != "none":
        monkeypatch.setattr(
            advisory,
            "validate_variable_references" if failure == "checker" else "format_variable_reference_errors",
            fail,
        )
    response = _publish()
    assert _active() is not None
    if failure == "none":
        assert all(word in str(response["warning"]) for word in ["Producer", "Consumer", "skipped branch"])
    else:
        assert "warning" not in response


@pytest.mark.parametrize("raw", [None, "{", "[]"])
def test_bad_advisory_input_does_not_fail_publication(raw: str | None) -> None:
    assert advisory.advisory_variable_reference_warning(raw) is None


@pytest.mark.parametrize("target", ["workflow", "evaluation"])
def test_conversion_errors_precede_missing_version(
    app: Flask, monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None], target: str
) -> None:
    with pytest.raises(NotFound, match="Published workflow not found"):
        _convert(app, target)
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
    monkeypatch.setattr(FeatureService, "get_workspace_plan", lambda _tenant: CloudPlan.SANDBOX)
    with pytest.raises(PaidPlanRequiredError):
        _convert(app, target)

    def unavailable(_tenant: str) -> None:
        raise BillingError()

    monkeypatch.setattr(FeatureService, "get_workspace_plan", unavailable)
    with pytest.raises(ServiceUnavailable, match="Billing entitlement is temporarily unavailable"):
        _convert(app, target)


@pytest.mark.parametrize("explicit", [False, True])
def test_evaluator_failures_leave_active_unchanged(
    config_overrides: Callable[..., None], monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    _publish(evaluation=True)
    config_overrides(ENABLE_EVALUATION=False)
    with pytest.raises(NotFound):
        _publish(evaluation=explicit)
    config_overrides(ENABLE_EVALUATION=True, DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
    monkeypatch.setattr(
        FeatureService,
        "get_workflow_publish_entitlement",
        lambda _tenant: WorkflowPublishEntitlement(CloudPlan.SANDBOX, 30),
    )
    with pytest.raises(PaidPlanRequiredError):
        _publish(evaluation=explicit)

    def fail(_tenant: str) -> None:
        raise BillingError()

    monkeypatch.setattr(FeatureService, "get_workflow_publish_entitlement", fail)
    with pytest.raises(ServiceUnavailable):
        _publish(evaluation=explicit)
    active = _active()
    assert active is not None
    assert active["version_number"] == 1


def test_sandbox_trigger_limit_and_invalid_evaluator(sqlite_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sqlite_session.scalars(select(Workflow)).one().graph = json.dumps(
        {"nodes": [{"id": str(i), "data": {"type": "trigger-webhook"}} for i in range(3)], "edges": []}
    )
    sqlite_session.commit()
    with pytest.raises(BadRequest, match="cannot contain trigger"):
        _publish(evaluation=True)
    monkeypatch.setattr(
        FeatureService,
        "get_workflow_publish_entitlement",
        lambda _tenant: WorkflowPublishEntitlement(CloudPlan.SANDBOX, 30),
    )
    with pytest.raises(TriggerNodeLimitExceededError) as error:
        _publish()
    assert error.value.code == 403
    assert error.value.data == {
        "code": "trigger_node_limit_exceeded",
        "message": TriggerNodeLimitExceededError.description,
        "status": 403,
        "details": {"count": 3, "limit": 2},
    }


def test_history_and_metadata_scoped_to_editor(sqlite_session: Session) -> None:
    history = versions.PublishedAllWorkflowApi()
    get = unwrap(history.get)
    assert get(history, versions.WorkflowListQuery(), _CONTEXT, _APP)["items"] == []
    with pytest.raises(Forbidden):
        get(history, versions.WorkflowListQuery(user_id="another"), _CONTEXT, _APP)
    _publish()
    page = get(history, versions.WorkflowListQuery(limit=1), _CONTEXT, _APP)
    assert page["items"][0]["id"] == "draft"
    assert page["has_more"] is True
    named = get(history, versions.WorkflowListQuery(user_id=_CONTEXT.account_id, named_only=True), _CONTEXT, _APP)
    assert len(named["items"]) == 1
    version_id = named["items"][0]["id"]
    view = routes.WorkflowByIdApi()
    patch = unwrap(view.patch)
    args = routes.WorkflowUpdatePayload(marked_comment="")
    updated = patch(view, args, _CONTEXT, _APP, version_id)
    assert updated["marked_name"] == "Title"
    assert updated["marked_comment"] == ""
    assert updated["updated_by"]["id"] == _CONTEXT.account_id
    with pytest.raises(InvalidArgumentError, match="No valid fields"):
        patch(view, routes.WorkflowUpdatePayload(), _CONTEXT, _APP, version_id)
    with pytest.raises(BadRequest, match="currently in use"):
        unwrap(view.delete)(view, _CONTEXT, _APP, version_id)
    sqlite_session.add(make_workflow(workflow_id="foreign", tenant_id="other", version="v1"))
    sqlite_session.commit()
    with pytest.raises(NotFound):
        patch(view, args, _CONTEXT, _APP, "foreign")


def test_restore_checks_scope_copies_and_notifies_after_commit(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> None:
    with sqlite_session_factory.begin() as session:
        session.add_all(
            [
                make_workflow(workflow_id="source", version="v1", graph={"nodes": [], "edges": []}),
                make_workflow(workflow_id="foreign", version="v2", app_id="other"),
                make_workflow(
                    workflow_id="invalid",
                    version="v3",
                    graph={"nodes": [{"data": {"type": "start"}}, {"data": {"type": "trigger-webhook"}}]},
                ),
            ]
        )
    calls: list[str] = []

    def observe(sender: App, *, synced_draft_workflow: Workflow) -> None:
        assert object_session(sender) is None
        with sqlite_session_factory() as reader:
            draft = reader.scalars(select(Workflow).where(Workflow.id == "draft")).one()
            assert draft.graph_dict == {"nodes": [], "edges": []}
            calls.append(synced_draft_workflow.unique_hash)

    monkeypatch.setattr("adapters.workflow.draft.app_draft_workflow_was_synced.send", observe)
    view = versions.DraftWorkflowRestoreApi()
    restore = unwrap(view.post)
    with pytest.raises(BadRequest, match="source workflow must be published"):
        restore(view, _CONTEXT, _APP, "draft")
    with pytest.raises(NotFound):
        restore(view, _CONTEXT, _APP, "foreign")
    with pytest.raises(BadRequest, match="cannot coexist"):
        restore(view, _CONTEXT, _APP, "invalid")
    result = restore(view, _CONTEXT, _APP, "source")
    assert calls == [result["hash"]]
    assert isinstance(result["updated_at"], int)


@pytest.mark.parametrize("rollback", [False, True])
def test_delete_retires_agents_only_after_commit(
    app: Flask,
    rollback: bool,
    sqlite_session_factory: sessionmaker[Session],
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sqlite_session_factory.begin() as session:
        session.add(make_workflow(workflow_id="target", version="v1"))
        session.add(
            WorkflowAgentNodeBinding(
                tenant_id=_APP.tenant_id,
                app_id=_APP.app_id,
                workflow_id="target",
                workflow_version="v1",
                node_id="node",
                binding_type=WorkflowAgentBindingType.INLINE_AGENT,
                agent_id="inline-agent",
                current_snapshot_id="snapshot",
                node_job_config={},
            )
        )
    retired: list[str] = []

    def retire(*, tenant_id: str, agent_ids: Iterable[str], account_id: str) -> None:
        assert (tenant_id, account_id) == (_APP.tenant_id, _CONTEXT.account_id)
        with sqlite_session_factory() as session:
            assert session.get(Workflow, "target") is None
        retired.extend(agent_ids)

    service = application_service_graph.workflow_publication
    drafts = replace(service.drafts, retire_agents=retire)
    graph = replace(application_service_graph, workflow_publication=replace(service, drafts=drafts))
    monkeypatch.setitem(app.extensions, "application_services", graph)
    view = routes.WorkflowByIdApi()
    delete = unwrap(view.delete)
    with pytest.raises(BadRequest):
        delete(view, _CONTEXT, _APP, "draft")
    with pytest.raises(NotFound):
        delete(view, _CONTEXT, _APP, "missing")
    if rollback:

        def fail(_session: Session) -> None:
            raise RuntimeError("commit failed")

        event.listen(sqlite_session_factory, "before_commit", fail)
        try:
            with pytest.raises(RuntimeError, match="commit failed"):
                delete(view, _CONTEXT, _APP, "target")
        finally:
            event.remove(sqlite_session_factory, "before_commit", fail)
        assert retired == []
        with sqlite_session_factory() as session:
            assert session.get(Workflow, "target") is not None
    else:
        assert delete(view, _CONTEXT, _APP, "target") == (None, 204)
        assert retired == ["inline-agent"]


@pytest.mark.parametrize(
    ("source", "target"), [(AppMode.CHAT, AppMode.ADVANCED_CHAT), (AppMode.COMPLETION, AppMode.WORKFLOW)]
)
def test_app_conversion_commits_destination_before_inheriting_permissions(
    app: Flask,
    source: AppMode,
    target: AppMode,
    sqlite_session_factory: sessionmaker[Session],
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sqlite_session_factory.begin() as session:
        config = AppModelConfig(
            app_id="source",
            pre_prompt="You are a helpful assistant.",
            model=json.dumps({"provider": "openai", "name": "gpt-4", "mode": "chat"}),
        )
        sender = make_app(app_id="source", mode=source)
        sender.app_model_config_id = config.id
        session.add_all([sender, config])
    inherited: list[str] = []

    def inherit(source_id: str, target_id: str) -> None:
        assert source_id == "source"
        with sqlite_session_factory() as session:
            created = session.get(App, target_id)
            assert created is not None
            assert created.mode == target
            assert created.name == "Converted"
            assert session.scalar(select(Workflow).where(Workflow.app_id == target_id)) is not None
        inherited.append(target_id)

    def permissions(context: RequestContext, app_id: str) -> list[str]:
        assert context == _CONTEXT
        assert inherited == [app_id]
        return ["app.edit"]

    monkeypatch.setattr(workflow_service.SystemFeatureService, "is_webapp_auth_enabled", lambda: True)
    monkeypatch.setattr(workflow_service.EnterpriseService.WebAppAuth, "inherit_app_access_mode", inherit)
    monkeypatch.setattr("services.workflow.workflow_converter.app_was_created", Signal())
    service = replace(application_service_graph.workflow_publication, permissions=permissions)
    graph = replace(application_service_graph, workflow_publication=service)
    monkeypatch.setitem(app.extensions, "application_services", graph)
    view = routes.ConvertToWorkflowApi()
    post = unwrap(view.post)
    app_context = AppRequestContext(tenant_id="tenant-1", app_id="source")
    with pytest.raises(ValueError, match="IconType"):
        post(view, routes.ConvertToWorkflowPayload(icon_type="invalid"), _CONTEXT, app_context)
    with sqlite_session_factory() as session:
        assert session.scalar(select(Workflow).where(Workflow.app_id == "source")) is None
    assert inherited == []
    result = post(view, routes.ConvertToWorkflowPayload(name="Converted"), _CONTEXT, app_context)
    assert result == {"new_app_id": inherited[0], "permission_keys": ["app.edit"]}


@pytest.mark.parametrize("target", ["workflow", "evaluation"])
@pytest.mark.parametrize("plan", [CloudPlan.PROFESSIONAL, CloudPlan.TEAM])
def test_conversion_rechecks_subscription_without_changing_denied_version(
    app: Flask,
    config_overrides: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    plan: CloudPlan,
    target: str,
) -> None:
    to_evaluation = target == "evaluation"
    _publish(evaluation=not to_evaluation)
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
    plans = iter([CloudPlan.SANDBOX, plan])

    def subscription(tenant_id: str) -> CloudPlan:
        assert tenant_id == _APP.tenant_id
        return next(plans)

    monkeypatch.setattr(FeatureService, "get_workspace_plan", subscription)
    with pytest.raises(PaidPlanRequiredError):
        _convert(app, target)
    active = sqlite_session.scalars(select(Workflow).where(Workflow.version != Workflow.VERSION_DRAFT)).one()
    assert active.resolved_kind == (WorkflowKind.STANDARD if to_evaluation else WorkflowKind.EVALUATION)
    sqlite_session.close()
    converted = _convert(app, target)
    assert converted["kind"] == ("evaluation" if to_evaluation else "standard")


def test_invalid_conversion_kind_rejected_before_loading_entitlement(
    application_service_graph: ApplicationServices,
) -> None:
    with pytest.raises(ValueError, match="target_kind must be either"):
        application_service_graph.workflow_publication.convert_kind(_APP, _CONTEXT.account_id, WorkflowKind.SNIPPET)


def test_publication_reuses_secret_ciphertext_and_masks_the_response(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    serialized = json.dumps(
        {"key": {"id": "variable", "name": "key", "value": "ciphertext", "value_type": "secret", "description": ""}}
    )
    with sqlite_session_factory.begin() as session:
        draft = session.scalars(select(Workflow)).one()
        draft._environment_variables = serialized

    def decrypt(*, tenant_id: str, token: str) -> str:
        assert tenant_id == _APP.tenant_id
        assert token == "ciphertext"
        return "private"

    monkeypatch.setattr(encrypter, "decrypt_token", decrypt)
    _publish()
    with sqlite_session_factory() as session:
        active = session.scalars(select(Workflow).where(Workflow.version != Workflow.VERSION_DRAFT)).one()
        assert active._environment_variables == serialized
    result = _active()
    assert result is not None
    assert result["environment_variables"] == [
        {
            "id": "variable",
            "name": "key",
            "value": encrypter.full_mask_token(),
            "value_type": "secret",
            "description": "",
        }
    ]
