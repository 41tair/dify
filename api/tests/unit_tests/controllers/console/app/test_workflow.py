from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from datetime import datetime

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest, Forbidden, HTTPException, NotFound

from controllers.console.app import workflow as workflow_module
from controllers.console.app import workflow_draft, workflow_versions
from controllers.console.app.error import DraftWorkflowNotExist
from controllers.console.app.workflow_publication import EvaluationPublishedWorkflowApi, WorkflowKindConvertApi
from core.helper import encrypter
from domain.workflow.llm_environment_variable import LLMEnvironmentVariable
from events.app_event import app_draft_workflow_was_synced
from extensions.ext_application_services import ApplicationServices
from fields.workflow_version_fields import PipelineVariableResponse, WorkflowResponse, WorkflowResponseSource
from graphon.variables import SecretVariable, StringVariable
from graphon.variables.variables import RAGPipelineVariable
from machinery.context import AppRequestContext, RequestContext
from models.account import Account
from models.model import App, AppMode
from models.workflow import Workflow, WorkflowType


@pytest.fixture(autouse=True)
def _identity_workflow_encryption(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep variable serialization focused on ORM behavior, not the external key provider."""

    monkeypatch.setattr(encrypter, "encrypt_token", lambda *, tenant_id, token: token)
    monkeypatch.setattr(encrypter, "decrypt_token", lambda *, tenant_id, token: token)


class _AppGenerationBoundary:
    def generate(self, **_kwargs: object) -> object:
        raise AssertionError("the test must install its generation behavior")


@dataclass(frozen=True)
class _AppGenerationServices:
    app_generation: _AppGenerationBoundary


@pytest.fixture
def app_generation(monkeypatch: pytest.MonkeyPatch) -> _AppGenerationBoundary:
    generator = _AppGenerationBoundary()
    services = _AppGenerationServices(app_generation=generator)
    monkeypatch.setattr(workflow_module, "application_services", lambda: services)
    return generator


def _account() -> Account:
    account = Account(name="Alice", email="alice@example.com")
    account.id = "user-1"
    return account


def _app(*, app_id: str = "app", tenant_id: str = "t1") -> App:
    return App(
        id=app_id,
        tenant_id=tenant_id,
        name="Workflow App",
        description="",
        mode=AppMode.WORKFLOW,
        enable_site=True,
        enable_api=True,
        max_active_requests=0,
    )


def _make_workflow(**overrides) -> Workflow:
    graph = overrides.pop("graph_dict", {"nodes": [], "edges": []})
    features = overrides.pop("features_dict", {"file_upload": {"enabled": False}})
    environment_variables = overrides.pop(
        "environment_variables",
        [
            SecretVariable(
                id="env-1",
                name="API_KEY",
                value="plain-token",
                selector=["env", "API_KEY"],
                description="API key",
            )
        ],
    )
    conversation_variables = overrides.pop(
        "conversation_variables",
        [
            StringVariable(
                id="conv-1",
                name="topic",
                value="hello",
                selector=["conversation", "topic"],
                description="Topic",
            )
        ],
    )
    rag_pipeline_variables = overrides.pop(
        "rag_pipeline_variables",
        [
            RAGPipelineVariable.model_validate(
                {
                    "variable": "query",
                    "type": "text-input",
                    "label": "Query",
                    "belong_to_node_id": "shared",
                    "max_length": 0,
                    "required": False,
                    "unit": "",
                    "default_value": "",
                    "options": [],
                    "placeholder": "",
                    "tooltips": "",
                    "allowed_file_types": ["custom"],
                    "allowed_file_extensions": [".pdf"],
                    "allowed_file_upload_methods": ["local_file"],
                }
            )
        ],
    )
    workflow = Workflow(
        id="workflow-1",
        tenant_id="t1",
        app_id="app",
        type=WorkflowType.WORKFLOW,
        version="1",
        graph=json.dumps(graph),
        marked_name="Release 1",
        marked_comment="Initial release",
        created_by="user-1",
        updated_by=None,
        _features=json.dumps(features),
    )
    workflow.created_at = datetime(2024, 1, 1, 12, 0, 0)
    workflow.updated_at = datetime(2024, 1, 1, 12, 1, 0)
    if environment_variables and isinstance(environment_variables[0], dict):
        workflow._environment_variables = json.dumps(
            {str(index): value for index, value in enumerate(environment_variables)}
        )
    else:
        workflow.environment_variables = environment_variables
    workflow.conversation_variables = conversation_variables
    workflow.rag_pipeline_variables = rag_pipeline_variables
    for key, value in overrides.items():
        setattr(workflow, key, value)
    return workflow


@pytest.fixture
def version_scope(
    sqlite_session: Session, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> AppRequestContext:
    monkeypatch.setattr(workflow_versions, "application_services", lambda: application_service_graph)
    owner = _app()
    publication = _make_workflow()
    owner.workflow_id = publication.id
    sqlite_session.add_all([owner, _account(), publication])
    sqlite_session.commit()
    return AppRequestContext(tenant_id=owner.tenant_id, app_id=owner.id)


_EDITOR = RequestContext("request", None, "user-1", "t1")


def test_restore_returns_editor_hash_and_does_not_republish(
    version_scope: AppRequestContext, sqlite_session: Session
) -> None:
    api = workflow_versions.DraftWorkflowRestoreApi()
    with app_draft_workflow_was_synced.muted():
        response = inspect.unwrap(api.post)(api, _EDITOR, version_scope, "workflow-1")
    draft = sqlite_session.scalar(select(Workflow).where(Workflow.version == Workflow.VERSION_DRAFT))
    assert draft is not None
    assert response == {"result": "success", "hash": draft.unique_hash, "updated_at": int(draft.updated_at.timestamp())}
    assert draft.created_by == _EDITOR.account_id
    owner = sqlite_session.get(App, version_scope.app_id)
    assert owner is not None
    assert owner.workflow_id == "workflow-1"


@pytest.mark.parametrize(
    ("source", "error", "detail"),
    [
        ("unknown", NotFound, "Workflow not found."),
        ("foreign", NotFound, "Workflow not found."),
        ("draft", BadRequest, "source workflow must be published"),
        ("invalid", BadRequest, "Start node and trigger nodes cannot coexist"),
    ],
)
def test_restore_refusal_leaves_draft_untouched(
    version_scope: AppRequestContext, sqlite_session: Session, source: str, error: type[Exception], detail: str
) -> None:
    draft = _make_workflow()
    draft.id, draft.version = "draft", Workflow.VERSION_DRAFT
    candidate = _make_workflow(
        graph_dict={"nodes": [{"data": {"type": "start"}}, {"data": {"type": "trigger-webhook"}}]}
    )
    candidate.id = "invalid"
    foreign = _make_workflow()
    foreign.id, foreign.tenant_id = "foreign", "other"
    sqlite_session.add_all([draft, candidate, foreign])
    sqlite_session.commit()
    before = draft.graph
    api = workflow_versions.DraftWorkflowRestoreApi()
    with pytest.raises(error, match=detail):
        inspect.unwrap(api.post)(api, _EDITOR, version_scope, source)
    sqlite_session.refresh(draft)
    assert draft.graph == before


def test_editor_page_has_masked_versions_and_forbids_another_author(version_scope: AppRequestContext) -> None:
    api = workflow_versions.PublishedAllWorkflowApi()
    handler = inspect.unwrap(api.get)
    with pytest.raises(Forbidden):
        handler(api, workflow_versions.WorkflowListQuery(user_id="other"), _EDITOR, version_scope)
    response = handler(api, workflow_versions.WorkflowListQuery(user_id=""), _EDITOR, version_scope)
    assert response["items"][0]["id"] == "workflow-1"
    assert response["items"][0]["environment_variables"][0]["value"] == encrypter.full_mask_token()
    assert response["page"] == 1
    assert response["limit"] == 10
    assert response["has_more"] is False


def _read_draft(monkeypatch: pytest.MonkeyPatch, services: ApplicationServices) -> dict[str, object]:
    monkeypatch.setattr(workflow_draft, "application_services", lambda: services)
    api = workflow_draft.DraftWorkflowApi()
    return inspect.unwrap(api.get)(
        api, RequestContext("request", None, "user-1", "t1"), AppRequestContext(tenant_id="t1", app_id="app")
    )


def test_draft_workflow_get_serializes_response_model(
    monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    workflow = _make_workflow(version=Workflow.VERSION_DRAFT)
    sqlite_session.add_all([_account(), workflow])
    sqlite_session.commit()
    response = _read_draft(monkeypatch, application_service_graph)

    assert response["id"] == "workflow-1"
    assert response["graph"] == {"nodes": [], "edges": []}
    assert response["features"] == {"file_upload": {"enabled": False}}
    assert response["hash"] == workflow.unique_hash
    assert response["created_by"] == {"id": "user-1", "name": "Alice", "email": "alice@example.com"}
    assert response["updated_by"] is None
    assert response["created_at"] == int(datetime(2024, 1, 1, 12, 0, 0).timestamp())
    assert response["updated_at"] == int(datetime(2024, 1, 1, 12, 1, 0).timestamp())
    assert response["environment_variables"] == [
        {
            "id": "env-1",
            "name": "API_KEY",
            "value": encrypter.full_mask_token(),
            "value_type": "secret",
            "description": "API key",
        }
    ]
    assert response["conversation_variables"] == [
        {
            "id": "conv-1",
            "name": "topic",
            "value": "hello",
            "value_type": "string",
            "description": "Topic",
        }
    ]
    assert response["rag_pipeline_variables"] == [
        {
            "label": "Query",
            "variable": "query",
            "type": "text-input",
            "belong_to_node_id": "shared",
            "max_length": 0,
            "required": False,
            "unit": "",
            "default_value": "",
            "options": [],
            "placeholder": "",
            "tooltips": "",
            "allowed_file_types": ["custom"],
            "allowed_file_extensions": [".pdf"],
            "allowed_file_upload_methods": ["local_file"],
        }
    ]


def test_published_workflow_ignores_draft_pointer(version_scope: AppRequestContext, sqlite_session: Session) -> None:
    workflow = sqlite_session.get_one(Workflow, "workflow-1")
    workflow.version = Workflow.VERSION_DRAFT
    sqlite_session.commit()
    api = workflow_versions.PublishedWorkflowQuery()
    assert inspect.unwrap(api.get)(api, _EDITOR, version_scope) is None


def test_published_workflow_get_reads_detached_version(version_scope: AppRequestContext) -> None:
    api = workflow_versions.PublishedWorkflowQuery()
    response = inspect.unwrap(api.get)(api, _EDITOR, version_scope)
    assert response["id"] == "workflow-1"
    assert response["created_by"] == {"id": "user-1", "name": "Alice", "email": "alice@example.com"}
    assert response["updated_by"] is None
    assert response["tool_published"] is False


def test_pipeline_variable_response_accepts_legacy_file_field_names() -> None:
    response = PipelineVariableResponse.model_validate(
        {
            "label": "Query",
            "variable": "query",
            "type": "single-file",
            "belong_to_node_id": "shared",
            "max_length": 0,
            "required": False,
            "unit": "",
            "default_value": "",
            "options": [],
            "placeholder": "",
            "tooltips": "",
            "allowed_file_types": [],
            "allow_file_extension": [".txt"],
            "allow_file_upload_methods": ["remote_url"],
        }
    ).model_dump(mode="json")

    assert response["allowed_file_extensions"] == [".txt"]
    assert response["allowed_file_upload_methods"] == ["remote_url"]


def test_pipeline_variable_response_accepts_explicit_null_optional_fields() -> None:
    pipeline_variable = RAGPipelineVariable.model_validate(
        {
            "label": "Query",
            "variable": "query",
            "type": "text-input",
            "belong_to_node_id": "shared",
            "max_length": None,
            "unit": None,
            "default_value": None,
            "options": None,
            "placeholder": None,
            "tooltips": None,
            "allowed_file_types": None,
            "allowed_file_extensions": None,
            "allowed_file_upload_methods": None,
        }
    ).model_dump(mode="json")

    response = PipelineVariableResponse.model_validate(pipeline_variable).model_dump(mode="json")

    assert response["max_length"] is None
    assert response["allowed_file_types"] is None
    assert response["allowed_file_extensions"] is None
    assert response["allowed_file_upload_methods"] is None


def test_workflow_response_masks_secret_environment_variables(sqlite_session: Session) -> None:
    workflow = _make_workflow(
        environment_variables=[
            SecretVariable(id="env-secret", name="API_KEY", value="plain-token", selector=["env", "API_KEY"]),
            StringVariable(id="env-string", name="REGION", value="us-east-1", selector=["env", "REGION"]),
        ]
    )
    sqlite_session.add_all([_account(), workflow])
    sqlite_session.commit()

    response = WorkflowResponse.model_validate(
        WorkflowResponseSource(workflow, session=sqlite_session),
        from_attributes=True,
    ).model_dump(mode="json")

    assert response["environment_variables"] == [
        {
            "id": "env-secret",
            "name": "API_KEY",
            "value": encrypter.full_mask_token(),
            "value_type": "secret",
            "description": "",
        },
        {
            "id": "env-string",
            "name": "REGION",
            "value": "us-east-1",
            "value_type": "string",
            "description": "",
        },
    ]


def test_workflow_response_preserves_llm_environment_variable_type(sqlite_session: Session) -> None:
    workflow = _make_workflow(
        environment_variables=[
            LLMEnvironmentVariable(
                id="env-llm",
                name="for_summarize",
                value={"provider": "provider", "name": "model", "mode": "chat"},
                selector=["env", "for_summarize"],
            )
        ]
    )
    sqlite_session.add_all([_account(), workflow])
    sqlite_session.commit()

    response = WorkflowResponse.model_validate(
        WorkflowResponseSource(workflow, session=sqlite_session),
        from_attributes=True,
    ).model_dump(mode="json")

    assert response["environment_variables"] == [
        {
            "id": "env-llm",
            "name": "for_summarize",
            "value": {"provider": "provider", "name": "model", "mode": "chat"},
            "value_type": "llm",
            "description": "",
        }
    ]


def test_workflow_response_rejects_invalid_environment_variable_dict(sqlite_session: Session) -> None:
    workflow = _make_workflow(environment_variables=[{"value_type": "not-a-segment-type"}])
    sqlite_session.add_all([_account(), workflow])
    sqlite_session.commit()

    with pytest.raises(ValidationError):
        WorkflowResponse.model_validate(
            WorkflowResponseSource(workflow, session=sqlite_session),
            from_attributes=True,
        )


def test_draft_workflow_get_not_found(
    monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    sqlite_session.add_all(
        [_make_workflow(), _make_workflow(id="foreign", tenant_id="other", version=Workflow.VERSION_DRAFT)]
    )
    sqlite_session.commit()
    with pytest.raises(DraftWorkflowNotExist):
        _read_draft(monkeypatch, application_service_graph)


def test_draft_workflow_get_projects_agent_node_job_to_graph(
    monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    workflow = _make_workflow(
        version=Workflow.VERSION_DRAFT,
        graph_dict={
            "nodes": [
                {
                    "id": "agent-node",
                    "data": {
                        "type": "agent",
                        "version": "2",
                        "agent_node_kind": "dify_agent",
                    },
                }
            ],
            "edges": [],
        },
    )
    sqlite_session.add_all([_account(), workflow])
    sqlite_session.commit()
    projected_graph = {
        "nodes": [
            {
                "id": "agent-node",
                "data": {
                    "type": "agent",
                    "version": "2",
                    "agent_node_kind": "dify_agent",
                    "agent_task": "Summarize it.",
                    "agent_declared_outputs": [{"name": "summary", "type": "string"}],
                },
            }
        ],
        "edges": [],
    }

    from services.agent.workflow_publish_service import WorkflowAgentPublishService

    monkeypatch.setattr(
        WorkflowAgentPublishService,
        "project_draft_bindings_to_graph",
        lambda **_k: projected_graph,
    )

    response = _read_draft(monkeypatch, application_service_graph)
    assert response["hash"] == workflow.unique_hash
    assert workflow.graph_dict != projected_graph
    assert response["graph"] == projected_graph


@pytest.mark.parametrize("resource_class", [EvaluationPublishedWorkflowApi, WorkflowKindConvertApi])
def test_evaluation_workflow_mutations_reject_community(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    resource_class: type[EvaluationPublishedWorkflowApi] | type[WorkflowKindConvertApi],
) -> None:
    monkeypatch.setattr("controllers.console.wraps.FeatureService.is_evaluation_supported", lambda: False)

    with app.test_request_context(), pytest.raises(HTTPException) as exc_info:
        resource_class().post()

    assert exc_info.value.code == 404
