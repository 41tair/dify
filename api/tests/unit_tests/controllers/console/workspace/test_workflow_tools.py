import inspect
from uuid import uuid4

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy.orm import Session

from controllers.console.workspace import workflow_tools as routes
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.model import AppMode
from tests.helpers.unit.model_factories import make_app, make_workflow


def test_workflow_provider_routes(
    app: Flask, monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, application_service_graph: ApplicationServices
) -> None:
    monkeypatch.setattr(routes, "application_services", lambda: application_service_graph)
    app_id = str(uuid4())
    owner = make_app(app_id=app_id, tenant_id="ws", mode=AppMode.WORKFLOW, workflow_id="w1")
    workflow = make_workflow(
        workflow_id="w1", app_id=app_id, tenant_id="ws", version="v1", graph={"nodes": [], "edges": []}
    )
    sqlite_session.add_all([owner, workflow])
    sqlite_session.commit()
    ctx = RequestContext("request", None, "user", "ws")
    create = routes.ToolWorkflowProviderCreateApi()
    update = routes.ToolWorkflowProviderUpdateApi()
    delete = routes.ToolWorkflowProviderDeleteApi()
    read = routes.ToolWorkflowProviderGetApi()
    tools = routes.ToolWorkflowProviderListToolApi()
    catalog = routes.ToolWorkflowListApi()
    payload = routes.WorkflowToolCreatePayload.model_validate(
        {
            "workflow_app_id": app_id,
            "name": "summarize",
            "label": "Summary",
            "description": "Summarize",
            "icon": {"background": "#fff", "content": "i"},
            "labels": ["utilities", "invalid", "utilities"],
        }
    )
    with app.test_request_context("/"):
        assert inspect.unwrap(create.post)(create, payload, "ws", "user") == {"result": "success"}
        with pytest.raises(ValidationError, match="workflow_tool_id or workflow_app_id"):
            inspect.unwrap(read.get)(read, ctx)
    with app.test_request_context(f"/?workflow_app_id={app_id}"):
        detail = inspect.unwrap(read.get)(read, ctx)
        key = detail["workflow_tool_id"]
        assert detail["tool"]["labels"] == ["utilities"]
        providers = inspect.unwrap(catalog.get)(catalog, ctx)
        assert providers[0]["id"] == key
        assert providers[0]["workflow_app_id"] == app_id
        assert providers[0]["tools"][0]["name"] == "summarize"
    with app.test_request_context(f"/?workflow_tool_id={key}"):
        assert inspect.unwrap(tools.get)(tools, ctx)[0]["name"] == "summarize"
        updated = routes.WorkflowToolUpdatePayload.model_validate(
            {**payload.model_dump(exclude={"workflow_app_id", "labels"}), "name": "new_name", "workflow_tool_id": key}
        )
        assert inspect.unwrap(update.post)(update, updated, "ws") == {"result": "success"}
        detail = inspect.unwrap(read.get)(read, ctx)
        assert detail["name"] == "new_name"
        assert detail["tool"]["labels"] == []
        for _ in range(2):
            assert inspect.unwrap(delete.post)(
                delete, routes.WorkflowToolDeletePayload(workflow_tool_id=key), "ws"
            ) == {"result": "success"}
        assert inspect.unwrap(catalog.get)(catalog, ctx) == []
