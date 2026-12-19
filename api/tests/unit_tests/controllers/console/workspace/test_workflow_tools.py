from collections.abc import Callable
from uuid import uuid4

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy.orm import Session

from controllers.console.workspace import workflow_tools as routes
from enums import DeploymentEdition
from enums.account import TenantAccountRole
from extensions.ext_application_services import ApplicationServices
from models.model import AppMode
from tests.helpers.unit.model_factories import make_account, make_app, make_tenant, make_workflow


def test_workflow_provider_routes(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    application_service_graph: ApplicationServices,
    config_overrides: Callable[..., None],
) -> None:
    monkeypatch.setattr(routes, "application_services", lambda: application_service_graph)
    app_id = str(uuid4())
    owner = make_app(app_id=app_id, tenant_id="ws", mode=AppMode.WORKFLOW, workflow_id="w1")
    workflow = make_workflow(
        workflow_id="w1", app_id=app_id, tenant_id="ws", version="v1", graph={"nodes": [], "edges": []}
    )
    sqlite_session.add_all([owner, workflow])
    sqlite_session.commit()
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, LOGIN_DISABLED=True, RBAC_ENABLED=False)
    member = make_account(account_id="user", tenant=make_tenant(tenant_id="ws"), role=TenantAccountRole.OWNER)
    monkeypatch.setattr("libs.login.current_user", member)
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
    with app.test_request_context("/", method="POST", json=payload.model_dump(mode="json")):
        assert create.post() == {"result": "success"}
    with app.test_request_context("/"):
        with pytest.raises(ValidationError, match="workflow_tool_id or workflow_app_id"):
            read.get()
    with app.test_request_context(f"/?workflow_app_id={app_id}"):
        detail = read.get()
        assert isinstance(detail, dict)
        key = detail["workflow_tool_id"]
        assert detail["tool"]["labels"] == ["utilities"]
        providers = catalog.get()
        assert isinstance(providers, list)
        assert providers[0]["id"] == key
        assert providers[0]["workflow_app_id"] == app_id
        assert providers[0]["tools"][0]["name"] == "summarize"
    with app.test_request_context(f"/?workflow_tool_id={key}"):
        listed = tools.get()
        assert isinstance(listed, list)
        assert listed[0]["name"] == "summarize"
        updated = routes.WorkflowToolUpdatePayload.model_validate(
            {**payload.model_dump(exclude={"workflow_app_id", "labels"}), "name": "new_name", "workflow_tool_id": key}
        )
    with app.test_request_context("/", method="POST", json=updated.model_dump(mode="json")):
        assert update.post() == {"result": "success"}
    with app.test_request_context(f"/?workflow_tool_id={key}"):
        detail = read.get()
        assert isinstance(detail, dict)
        assert detail["name"] == "new_name"
        assert detail["tool"]["labels"] == []
    for _ in range(2):
        with app.test_request_context("/", method="POST", json={"workflow_tool_id": key}):
            assert delete.post() == {"result": "success"}
    with app.test_request_context("/"):
        assert catalog.get() == []
