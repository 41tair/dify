"""Exercise workflow tool visibility, validation and rollback against a real repository."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.tools import build_workflow_tools
from models.model import AppMode
from models.tools import ToolLabelBinding, WorkflowToolProvider
from runtime_contracts.tools.parameters import WorkflowToolParameterConfiguration
from services.tools.workflow_contracts import (
    ExistingWorkflowTool,
    NewWorkflowTool,
    WorkflowToolMissingError,
    WorkflowToolSettings,
)
from tests.helpers.unit.model_factories import make_app, make_workflow

_SETTINGS = WorkflowToolSettings(
    "summarize", "Summary", {"background": "#fff", "content": "i"}, "Summarize", [], "", ["utilities"]
)


def test_pin_and_reject_invalid_updates(sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]) -> None:
    service = build_workflow_tools(sqlite_session_factory)
    target = NewWorkflowTool("app", "author", "import-id")
    with pytest.raises(ValueError, match="App app not found"):
        service.save("ws", target, _SETTINGS)
    app = make_app(app_id="app", tenant_id="ws", mode=AppMode.WORKFLOW)
    sqlite_session.add(app)
    sqlite_session.commit()
    with pytest.raises(ValueError, match="Workflow not found"):
        service.save("ws", target, _SETTINGS)
    app.workflow_id = "v1"
    sqlite_session.add(
        make_workflow(
            workflow_id="v1",
            tenant_id="ws",
            app_id="app",
            version="1",
            graph={"nodes": [{"id": "ask", "data": {"type": "human-input"}}]},
        )
    )
    sqlite_session.commit()
    missing = WorkflowToolParameterConfiguration.model_validate(
        {"name": "unknown", "description": "Missing", "form": "form"}
    )
    with pytest.raises(ValueError, match="variable not found"):
        service.save("ws", target, replace(_SETTINGS, parameters=[missing]))
    assert sqlite_session.scalar(select(WorkflowToolProvider)) is None
    record = service.save("ws", target, _SETTINGS)
    assert record.id == target.import_id
    with pytest.raises(ValueError, match="already exists"):
        service.save("ws", target, replace(_SETTINGS, name="another"))
    with pytest.raises(ValueError, match="already exists"):
        service.save("ws", NewWorkflowTool("other", "author"), _SETTINGS)
    update = ExistingWorkflowTool(record.id)
    with pytest.raises(ValueError, match="variable not found"):
        service.save("ws", update, replace(_SETTINGS, name="invalid", parameters=[missing], labels=[]))
    assert service.describe("ws", tool_id=record.id)["name"] == _SETTINGS.name
    assert service.list_tools("ws", record.id)[0].labels == ["utilities"]
    assert service.save("ws", update, replace(_SETTINGS, labels=None)).labels == ("utilities",)
    service.delete("ws", record.id, require_available=False)
    assert sqlite_session.scalar(select(ToolLabelBinding)) is None
    with pytest.raises(WorkflowToolMissingError):
        service.save("ws", update, _SETTINGS)
    with pytest.raises(WorkflowToolMissingError):
        service.describe("ws", app_id=target.app_id)
    with pytest.raises(WorkflowToolMissingError):
        service.list_tools("ws", record.id)


@pytest.mark.parametrize("stale", ["missing", "invalid", "draft"])
def test_bad_pinned_version_does_not_hide_valid_tools(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session], stale: str
) -> None:
    service = build_workflow_tools(sqlite_session_factory)
    for name in ("valid", "stale"):
        app = make_app(app_id=name, tenant_id="ws", mode=AppMode.WORKFLOW, workflow_id=name)
        workflow = make_workflow(workflow_id=name, tenant_id="ws", app_id=name, version="1", graph={"nodes": []})
        sqlite_session.add_all([app, workflow])
        sqlite_session.commit()
        service.save("ws", NewWorkflowTool(name, "user", name), replace(_SETTINGS, name=name))
    if stale == "missing":
        sqlite_session.delete(workflow)
    elif stale == "draft":
        provider = sqlite_session.get(WorkflowToolProvider, "stale")
        assert provider is not None
        provider.version = workflow.version = "draft"
    else:
        workflow.graph = "bad json"
    sqlite_session.commit()
    assert [tool.id for tool in service.catalog_entries("ws", include_tool=True)] == ["valid"]
    assert service.catalog_entries("other", include_tool=False) == []
    with pytest.raises(WorkflowToolMissingError):
        service.describe("ws", tool_id="stale", require_available=True)
