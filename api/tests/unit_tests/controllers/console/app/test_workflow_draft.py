"""Console editor transport, locking and commit behavior through the composed application service."""

import inspect
import json
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, sessionmaker
from werkzeug.exceptions import ServiceUnavailable, UnsupportedMediaType

from adapters.workflow import draft as draft_adapter
from controllers.common.errors import InvalidArgumentError
from controllers.console.app.error import DraftWorkflowNotSync
from controllers.console.app.workflow_draft import (
    DraftWorkflowApi,
    SyncDraftWorkflowPayload,
    WorkflowFeaturesApi,
    WorkflowFeaturesPayload,
)
from core.helper import encrypter
from events.app_event import app_draft_workflow_was_synced
from extensions.ext_application_services import ApplicationServices
from extensions.ext_redis import RedisClientWrapper
from machinery.context import AppRequestContext, RequestContext
from models.model import App, AppMode
from models.workflow import Workflow
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.workflow import draft_creation_lock
from tests.helpers.unit.model_factories import make_app, make_workflow

_CONTEXT = RequestContext("request", None, "account-1", "tenant-1")
_SCOPE = AppRequestContext(app_id="app-1", tenant_id="tenant-1")
_EMPTY: dict[str, list[object]] = {"nodes": [], "edges": []}
_GRAPH: dict[str, list[object]] = {"nodes": [{"id": "start", "data": {"type": "start"}}], "edges": []}


@pytest.fixture(autouse=True)
def editor(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
    sqlite_session_factory: sessionmaker[Session],
    redis_transport: tuple[RedisClientWrapper, MagicMock],
) -> Iterator[None]:
    """Use the real graph and SQL transactions, replacing only Redis transport and signal subscribers."""
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    with sqlite_session_factory.begin() as session:
        session.add(make_app(mode=AppMode.WORKFLOW))
    redis_transport[1].return_value = 1
    with app_draft_workflow_was_synced.muted():
        yield


def _save(app: Flask, *, content_type: str = "application/json", **fields: object) -> dict[str, object]:
    api = DraftWorkflowApi()
    with app.test_request_context(
        "/draft", method="POST", content_type=content_type, data=json.dumps({"graph": _GRAPH, "features": {}, **fields})
    ):
        return inspect.unwrap(api.post)(api, _CONTEXT, _SCOPE)


@pytest.mark.parametrize("content_type", ["application/json", "text/plain", "Text/Plain; charset=UTF-8"])
def test_confirmation_and_hash_are_independent(app: Flask, content_type: str, sqlite_session: Session) -> None:
    initial = _save(app, content_type=content_type)
    assert initial["result"] == "success"
    assert isinstance(initial["updated_at"], int)
    confirmations: tuple[dict[str, bool], ...] = ({}, {"force": False})
    for confirmation in confirmations:
        with pytest.raises(InvalidArgumentError, match="Saving an empty workflow requires force=true"):
            _save(app, content_type=content_type, graph=_EMPTY, hash=initial["hash"], **confirmation)
    for incomplete in ({}, {"nodes": []}, {"edges": []}, {"nodes": None, "edges": []}):
        with pytest.raises(InvalidArgumentError, match="Saving an empty workflow requires force=true"):
            _save(app, content_type=content_type, graph=incomplete, hash=initial["hash"])
    assert sqlite_session.scalars(select(Workflow)).one().graph_dict == _GRAPH
    sqlite_session.expire_all()
    with pytest.raises(DraftWorkflowNotSync) as exc:
        _save(app, content_type=content_type, graph=_EMPTY, hash="stale", force=True)
    assert exc.value.code == 409
    saved = _save(app, content_type=content_type, graph=_EMPTY, hash=initial["hash"], force=True)
    assert saved["hash"] != initial["hash"]
    assert sqlite_session.scalars(select(Workflow)).one().graph_dict == _EMPTY


@pytest.mark.parametrize("content_type", ["application/json", "text/plain"])
def test_transport_validation(app: Flask, content_type: str) -> None:
    with (
        app.test_request_context("/draft", method="POST", content_type=content_type, data="[]"),
        pytest.raises(InvalidArgumentError, match="Invalid JSON data"),
    ):
        inspect.unwrap(DraftWorkflowApi.post)(DraftWorkflowApi(), _CONTEXT, _SCOPE)
    for force in ("true", 1, None):
        with pytest.raises(ValidationError if content_type == "application/json" else InvalidArgumentError):
            _save(app, content_type=content_type, force=force)
    with pytest.raises(InvalidArgumentError, match="missing name"):
        _save(app, content_type=content_type, conversation_variables=[{}])


@pytest.mark.parametrize("content_type", ["text/html", "text/plain-extra", "text/html; note=text/plain"])
def test_unsupported_media_type(app: Flask, content_type: str) -> None:
    with pytest.raises(UnsupportedMediaType):
        _save(app, content_type=content_type)


def test_sync_draft_workflow_rejects_overlapping_environment_patch_ids() -> None:
    with pytest.raises(ValidationError, match="cannot be upserted and deleted"):
        SyncDraftWorkflowPayload.model_validate(
            {
                "graph": {},
                "features": {},
                "environment_variable_patch": {
                    "environment_variables": [{"id": "env-model"}],
                    "deleted_environment_variable_ids": ["env-model"],
                },
            }
        )


def test_sync_draft_workflow_rejects_legacy_environment_variables() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        SyncDraftWorkflowPayload.model_validate(
            {
                "graph": {},
                "features": {},
                "environment_variables": [],
            }
        )


def test_collaborative_save_keeps_features_and_variables(app: Flask, sqlite_session: Session) -> None:
    def variable(name: str) -> dict[str, str]:
        return {"id": name, "name": name, "value": name, "value_type": "string"}

    saved = _save(
        app,
        conversation_variables=[variable("topic")],
        environment_variable_patch={"environment_variables": [variable("first"), variable("second")]},
    )
    view = WorkflowFeaturesApi()
    features = WorkflowFeaturesPayload.model_validate(
        {"features": {"file_upload": {"enabled": False}, "custom": "server"}}
    )
    assert inspect.unwrap(view.post)(view, features, _CONTEXT, _SCOPE) == {"result": "success"}
    _save(
        app,
        graph={"nodes": [], "edges": [{"id": "edge"}]},
        hash=saved["hash"],
        _is_collaborative=True,
        features={"custom": "stale"},
        environment_variable_patch={
            "environment_variables": [variable("third")],
            "deleted_environment_variable_ids": ["first"],
        },
    )
    draft = sqlite_session.scalars(select(Workflow)).one()
    assert draft.features_dict["custom"] == "server"
    assert [value.name for value in draft.conversation_variables] == ["topic"]
    assert [value.name for value in draft.environment_variables] == ["second", "third"]
    assert draft.updated_by == _CONTEXT.account_id


def test_stale_update_cannot_create_missing_draft(app: Flask, sqlite_session: Session) -> None:
    with pytest.raises(DraftWorkflowNotSync):
        _save(app, hash="deleted")
    assert sqlite_session.scalar(select(Workflow.id)) is None


def test_busy_creation(
    app: Flask, redis_transport: tuple[RedisClientWrapper, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis_transport[1].return_value = None
    monkeypatch.setattr(draft_creation_lock, "_DRAFT_CREATION_WAIT_SECONDS", 0)
    with pytest.raises(ServiceUnavailable, match="Workflow draft initialization is busy"):
        _save(app)


def test_first_save_rechecks_after_wait(
    app: Flask, redis_transport: tuple[RedisClientWrapper, MagicMock], sqlite_session_factory: sessionmaker[Session]
) -> None:
    def acquire(command: str, *_args: object, **_kwargs: object) -> int:
        if command == "SET":
            with sqlite_session_factory.begin() as session:
                session.add(make_workflow(workflow_id="winner"))
        return 1

    redis_transport[1].side_effect = acquire
    with pytest.raises(DraftWorkflowNotSync):
        _save(app)
    with sqlite_session_factory() as reader:
        assert list(reader.scalars(select(Workflow.id))) == ["winner"]


def test_rollback_then_notify_only_after_commit_and_release(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    redis_transport: tuple[RedisClientWrapper, MagicMock],
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    events: list[str] = []

    def observe(sender: App, *, synced_draft_workflow: Workflow) -> None:
        assert object_session(sender) is None
        assert object_session(synced_draft_workflow) is None
        with sqlite_session_factory() as reader:
            assert reader.scalar(select(Workflow.id)) == synced_draft_workflow.id
        events.append("notify")

    def redis(command: str, *_args: object, **_kwargs: object) -> int:
        events.append(command)
        return 1

    def fail(*, session: Session, draft_workflow: Workflow) -> None:
        assert session.scalar(select(Workflow.id)) == draft_workflow.id
        raise ValueError("binding validation failed")

    monkeypatch.setattr(app_draft_workflow_was_synced, "send", observe)
    redis_transport[1].side_effect = redis
    with monkeypatch.context() as patch:
        patch.setattr(WorkflowAgentPublishService, "validate_agent_nodes_for_draft_sync", fail)
        with pytest.raises(ValueError, match="binding validation failed"):
            _save(app)
    with sqlite_session_factory() as reader:
        assert reader.scalar(select(Workflow.id)) is None
    _save(app)
    with pytest.raises(DraftWorkflowNotSync):
        _save(app)
    assert events == ["SET", "EVALSHA", "SET", "EVALSHA", "notify"]


def test_secret_patch_retains_ciphertext_and_masks_response(
    app: Flask, monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """A masked rename and unrelated edits preserve the value without re-encrypting it."""
    encrypted: list[str] = []

    def prepare(tenant_id: str) -> Callable[[str], str]:
        assert tenant_id == _SCOPE.tenant_id

        def encrypt(value: str) -> str:
            encrypted.append(value)
            return "stored-token"

        return encrypt

    def decrypt(*, tenant_id: str, token: str) -> str:
        assert tenant_id == _SCOPE.tenant_id
        assert token == "stored-token"
        return "secret-value"

    monkeypatch.setattr(draft_adapter, "prepare_token_encryption", prepare)
    monkeypatch.setattr(encrypter, "decrypt_token", decrypt)
    variable = {"id": "secret", "value_type": "secret", "name": "original", "value": "secret-value"}
    initial = _save(app, environment_variable_patch={"environment_variables": [variable]})
    renamed = {**variable, "name": "renamed", "value": encrypter.full_mask_token()}
    changed = _save(app, hash=initial["hash"], environment_variable_patch={"environment_variables": [renamed]})
    _save(app, hash=changed["hash"])
    assert encrypted == ["secret-value"]
    with sqlite_session_factory() as session:
        draft = session.scalars(select(Workflow)).one()
        assert json.loads(draft._environment_variables)["renamed"]["value"] == "stored-token"

    def reject_decrypt(**_kwargs: str) -> str:
        pytest.fail("An editor read must mask stored secrets without calling the key provider")

    monkeypatch.setattr(encrypter, "decrypt_token", reject_decrypt)
    with app.test_request_context("/draft"):
        response = inspect.unwrap(DraftWorkflowApi.get)(DraftWorkflowApi(), _CONTEXT, _SCOPE)
    assert response["environment_variables"][0]["value"] == encrypter.full_mask_token()


def test_feature_edit_requires_a_draft_and_does_not_notify(
    app: Flask, monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """An independent feature edit preserves the graph and emits no graph-sync event."""
    view = WorkflowFeaturesApi()
    update = inspect.unwrap(view.post)
    payload = WorkflowFeaturesPayload.model_validate({"features": {"custom": "independent"}})
    with pytest.raises(ValueError, match="No draft workflow found"):
        update(view, payload, _CONTEXT, _SCOPE)
    initial = _save(app)

    def unexpected_notification(*_args: object, **_kwargs: object) -> None:
        pytest.fail("feature edit signaled graph synchronization")

    monkeypatch.setattr(app_draft_workflow_was_synced, "send", unexpected_notification)
    update(view, payload, _CONTEXT, _SCOPE)
    with sqlite_session_factory() as session:
        draft = session.scalars(select(Workflow)).one()
        assert draft.unique_hash == initial["hash"]
        assert draft.features_dict["custom"] == "independent"
