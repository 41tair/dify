"""PostgreSQL coverage for publishing and repinning a workflow tool with its labels."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.tools import build_workflow_tools
from models.model import App, AppMode
from models.tools import ToolLabelBinding, WorkflowToolProvider
from models.workflow import Workflow, WorkflowType
from runtime_contracts.tools.parameters import WorkflowToolParameterConfiguration
from services.tools.workflow_contracts import ExistingWorkflowTool, NewWorkflowTool, WorkflowToolSettings


def test_workflow_tool_publication_transaction(db_session_with_containers: Session) -> None:
    session = db_session_with_containers
    tenant, user, app_id, import_id = (str(uuid4()) for _ in range(4))
    app = App(
        id=app_id,
        tenant_id=tenant,
        name="Workflow",
        mode=AppMode.WORKFLOW,
        enable_site=True,
        enable_api=True,
        max_active_requests=0,
    )
    first = Workflow(
        tenant_id=tenant,
        app_id=app_id,
        type=WorkflowType.WORKFLOW,
        version="v1",
        graph='{"nodes":[]}',
        _features="{}",
        created_by=user,
        _environment_variables=[],
        _conversation_variables=[],
        _rag_pipeline_variables=[],
    )
    app.workflow_id = first.id
    session.add_all([app, first])
    session.commit()
    service = build_workflow_tools(sessionmaker(bind=session.get_bind()))
    settings = WorkflowToolSettings(
        "summarize", "Summary", {"background": "#fff", "content": "i"}, "Summarize", [], "", ["utilities"]
    )
    record = service.save(tenant, NewWorkflowTool(app_id, user, import_id), settings)
    assert record.id == import_id
    assert service.describe(tenant, app_id=app_id)["synced"]
    assert service.list_tools(tenant, record.id)[0].labels == ["utilities"]
    second = Workflow(
        tenant_id=tenant,
        app_id=app_id,
        type=WorkflowType.WORKFLOW,
        version="v2",
        graph='{"nodes":[{"id":"ask","data":{"type":"human-input"}}]}',
        _features="{}",
        created_by=user,
        _environment_variables=[],
        _conversation_variables=[],
        _rag_pipeline_variables=[],
    )
    app.workflow_id = second.id
    session.add(second)
    session.commit()
    target = ExistingWorkflowTool(record.id)
    missing = WorkflowToolParameterConfiguration.model_validate(
        {"name": "unknown", "description": "Missing", "form": "form"}
    )
    with pytest.raises(ValueError, match="variable not found"):
        service.save(tenant, target, replace(settings, name="invalid", parameters=[missing], labels=[]))
    assert not service.describe(tenant, tool_id=record.id)["synced"]
    assert service.list_tools(tenant, record.id)[0].labels == ["utilities"]
    updated = service.save(tenant, target, replace(settings, label="Updated", labels=[]))
    assert updated.version == "v2"
    assert updated.id == record.id
    assert service.list_tools(tenant, record.id)[0].labels == []
    service.delete(tenant, record.id, require_available=True)
    assert session.get(WorkflowToolProvider, record.id) is None
    assert session.scalar(select(ToolLabelBinding).where(ToolLabelBinding.tool_id == record.id)) is None
    assert session.get(App, app_id) is not None
