import uuid
from collections.abc import Callable

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest

from controllers.common.fields import SimpleResultResponse
from controllers.openapi import workflow_tools
from controllers.openapi._errors import ProviderNotFound
from controllers.openapi._models import WorkflowToolCreatePayload, WorkflowToolResponse, WorkflowToolSetPayload
from controllers.openapi.workflow_tools import WorkflowToolApi, WorkflowToolsApi
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.model import AppMode
from tests.helpers.unit.model_factories import make_app, make_workflow

_TOOL_ID = str(uuid.uuid4())
_APP_ID = str(uuid.uuid4())


def _handler(view: Callable[..., object]) -> Callable[..., object]:
    handler = vars(view).get("__handler__")
    assert callable(handler)
    return handler


def _create_payload() -> WorkflowToolCreatePayload:
    return WorkflowToolCreatePayload(
        workflow_app_id=_APP_ID,
        name="summarizer",
        label="Summarizer",
        icon={"background": "#252525", "content": "\U0001f4dd"},
        description="Summarize a document",
        parameters=[],
    )


def _set_payload() -> WorkflowToolSetPayload:
    return WorkflowToolSetPayload(
        name="summarizer_v2",
        label="Summarizer v2",
        icon={"background": "#252525", "content": "\U0001f4dd"},
        description="Summarize a document",
        parameters=[],
    )


def test_a_create_payload_rejects_a_bad_app_id_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        WorkflowToolCreatePayload.model_validate(
            {
                "workflow_app_id": "not-a-uuid",
                "name": "x",
                "label": "X",
                "icon": {"background": "#fff", "content": "i"},
                "description": "d",
            }
        )
    with pytest.raises(ValidationError):
        WorkflowToolSetPayload.model_validate(
            {
                "name": "x",
                "label": "X",
                "icon": {"background": "#fff", "content": "i"},
                "description": "d",
                "surprise": 1,
            }
        )


def test_publish_replace_and_delete_with_workspace_isolation(
    app: Flask, monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    monkeypatch.setattr(workflow_tools, "application_services", lambda: application_service_graph)
    owner = make_app(app_id=_APP_ID, tenant_id="ws", mode=AppMode.WORKFLOW, workflow_id="w1")
    first = make_workflow(
        workflow_id="w1", app_id=_APP_ID, tenant_id="ws", version="v1", graph={"nodes": [], "edges": []}
    )
    sqlite_session.add_all([owner, first])
    sqlite_session.commit()
    ctx = RequestContext("request", None, "user", "ws")
    foreign = RequestContext("request", None, "user", "foreign")
    collection = WorkflowToolsApi()
    item = WorkflowToolApi()
    create = _handler(collection.post)
    read = _handler(item.get)
    replace = _handler(item.put)
    delete = _handler(item.delete)
    with app.test_request_context():
        response = create(collection, ctx, "ws", body=_create_payload())
        assert isinstance(response, tuple)
        tool, status = response
        assert status == 201
        assert isinstance(tool, WorkflowToolResponse)
        assert tool.synced
        assert tool.workflow_app_id == _APP_ID
        key = tool.workflow_tool_id
        with pytest.raises(BadRequest, match="already exists"):
            create(collection, ctx, "ws", body=_create_payload())
        with pytest.raises(ProviderNotFound):
            read(item, foreign, "foreign", key)
        with pytest.raises(ProviderNotFound):
            replace(item, foreign, "foreign", key, body=_set_payload())
        with pytest.raises(ProviderNotFound):
            delete(item, foreign, "foreign", key)
        owner.workflow_id = "w2"
        sqlite_session.add(
            make_workflow(
                workflow_id="w2", app_id=_APP_ID, tenant_id="ws", version="v2", graph={"nodes": [], "edges": []}
            )
        )
        sqlite_session.commit()
        old = read(item, ctx, "ws", key)
        assert isinstance(old, WorkflowToolResponse)
        assert not old.synced
        updated = replace(item, ctx, "ws", key, body=_set_payload())
        assert isinstance(updated, WorkflowToolResponse)
        assert updated.synced
        assert updated.name == "summarizer_v2"
        assert updated.workflow_tool_id == key
        assert delete(item, ctx, "ws", key) == SimpleResultResponse(result="success")
        with pytest.raises(ProviderNotFound):
            delete(item, ctx, "ws", key)
