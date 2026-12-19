"""Unit tests for NodeOutputInspectorService (Stage 4 §8).

The service reads persisted workflow runs and node executions while the agent
v2 binding resolver and file URL boundaries remain isolated from network I/O.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any, Protocol
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session, sessionmaker

from adapters import workflow_inspector
from adapters.workflow_inspector import resolve_preview_url
from enums.creator import CreatorUserRole
from graphon.enums import WorkflowExecutionStatus, WorkflowNodeExecutionStatus
from machinery.context import AppRequestContext
from models.agent import (
    Agent,
    AgentConfigSnapshot,
    AgentScope,
    AgentSource,
    AgentStatus,
    WorkflowAgentBindingType,
    WorkflowAgentNodeBinding,
)
from models.agent_config_entities import (
    AgentSoulConfig,
    DeclaredArrayItem,
    DeclaredOutputConfig,
    DeclaredOutputType,
    WorkflowNodeJobConfig,
)
from models.enums import WorkflowRunTriggeredFrom
from models.workflow import (
    WorkflowNodeExecutionModel,
    WorkflowNodeExecutionTriggeredFrom,
    WorkflowRun,
    WorkflowType,
)
from repositories.agent.workflow_binding import WorkflowAgentBindingBundle
from repositories.sqlalchemy_api_workflow_node_execution_repository import (
    DifyAPISQLAlchemyWorkflowNodeExecutionRepository,
)
from repositories.sqlalchemy_api_workflow_run_repository import DifyAPISQLAlchemyWorkflowRunRepository
from repositories.workflow.run_queries import WorkflowRunQueries
from runtime_contracts.file_reference import build_file_reference
from services.workflow.node_output_inspector_service import (
    NodeOutputInspectorError,
    NodeOutputInspectorService,
    NodeOutputStatus,
    NodeStatus,
)

# ──────────────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────────────


SCOPE = AppRequestContext(tenant_id="tenant-1", app_id="app-1")


def _workflow_run(
    *,
    run_id: str = "run-1",
    workflow_id: str = "workflow-1",
    tenant_id: str = "tenant-1",
    app_id: str = "app-1",
    triggered_from: WorkflowRunTriggeredFrom = WorkflowRunTriggeredFrom.DEBUGGING,
    status: WorkflowExecutionStatus = WorkflowExecutionStatus.RUNNING,
    nodes: list[dict[str, Any]] | None = None,
    graph: str | None = None,
) -> WorkflowRun:
    workflow_run = WorkflowRun(
        id=run_id,
        workflow_id=workflow_id,
        tenant_id=tenant_id,
        app_id=app_id,
        type=WorkflowType.WORKFLOW,
        triggered_from=triggered_from,
        version="1",
        status=status,
        graph=graph if graph is not None else json.dumps({"nodes": nodes or []}),
        inputs="{}",
        outputs="{}",
        error=None,
        elapsed_time=0,
        total_tokens=0,
        total_steps=0,
        created_by_role=CreatorUserRole.ACCOUNT,
        created_by="account-1",
        finished_at=None,
    )
    workflow_run.created_at = datetime(2024, 1, 1, tzinfo=UTC)
    return workflow_run


def _execution(
    *,
    node_id: str,
    node_type: str = "agent",
    title: str = "",
    status: WorkflowNodeExecutionStatus = WorkflowNodeExecutionStatus.SUCCEEDED,
    outputs: dict[str, Any] | None = None,
    execution_metadata: dict[str, Any] | None = None,
    index: int = 1,
    created_at: datetime | None = None,
    finished_at: datetime | None = None,
    tenant_id: str = "tenant-1",
    app_id: str = "app-1",
    workflow_id: str = "workflow-1",
    workflow_run_id: str = "run-1",
) -> WorkflowNodeExecutionModel:
    execution = WorkflowNodeExecutionModel(
        tenant_id=tenant_id,
        app_id=app_id,
        workflow_id=workflow_id,
        triggered_from=WorkflowNodeExecutionTriggeredFrom.WORKFLOW_RUN,
        workflow_run_id=workflow_run_id,
        predecessor_node_id=None,
        node_execution_id=None,
        node_id=node_id,
        node_type=node_type,
        title=title or node_id,
        status=status,
        inputs=None,
        process_data=None,
        outputs=json.dumps(outputs) if outputs is not None else None,
        error=None,
        elapsed_time=0,
        execution_metadata=json.dumps(execution_metadata) if execution_metadata is not None else None,
        index=index,
        created_by_role=CreatorUserRole.ACCOUNT,
        created_by="account-1",
        finished_at=finished_at,
    )
    execution.created_at = created_at or datetime.now(UTC)
    return execution


def _agent_v2_node(*, node_id: str = "agent-node-1", title: str = "My Agent") -> dict[str, Any]:
    return {
        "id": node_id,
        "data": {"type": "agent", "version": "2", "agent_node_kind": "dify_agent", "title": title},
    }


def _non_agent_node(*, node_id: str = "tool-node-1", node_type: str = "tool", title: str = "Slack") -> dict[str, Any]:
    return {
        "id": node_id,
        "data": {"type": node_type, "title": title},
    }


class SessionFor(Protocol):
    def __call__(
        self,
        *,
        workflow_run: WorkflowRun | None,
        executions: Sequence[WorkflowNodeExecutionModel] = (),
    ) -> Session: ...


@pytest.fixture
def session_for(sqlite_session: Session) -> SessionFor:
    """Persist one scenario in the shared SQLite session."""

    def create_session(
        *,
        workflow_run: WorkflowRun | None,
        executions: Sequence[WorkflowNodeExecutionModel] = (),
    ) -> Session:
        if workflow_run is not None:
            sqlite_session.add(workflow_run)
        sqlite_session.add_all(executions)
        sqlite_session.commit()
        sqlite_session.expunge_all()
        return sqlite_session

    return create_session


def _stub_binding_resolver(*, declared_outputs: list[DeclaredOutputConfig]) -> MagicMock:
    """Build a fake ``WorkflowAgentBindingResolver`` whose ``.resolve`` returns
    a binding with ``node_job_config_dict.declared_outputs``."""
    binding = WorkflowAgentNodeBinding(
        id="binding-1",
        tenant_id="tenant-1",
        app_id="app-1",
        workflow_id="workflow-1",
        workflow_version="draft",
        node_id="agent-node-1",
        binding_type=WorkflowAgentBindingType.INLINE_AGENT,
        agent_id="agent-1",
        current_snapshot_id="snapshot-1",
        node_job_config=WorkflowNodeJobConfig(workflow_prompt="stub", declared_outputs=declared_outputs),
    )
    agent = Agent(
        id="agent-1",
        tenant_id="tenant-1",
        name="Agent",
        scope=AgentScope.WORKFLOW_ONLY,
        source=AgentSource.WORKFLOW,
        status=AgentStatus.ACTIVE,
    )
    snapshot = AgentConfigSnapshot(
        id="snapshot-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        version=1,
        config_snapshot=AgentSoulConfig(),
    )
    resolver = MagicMock()
    resolver.resolve.return_value = WorkflowAgentBindingBundle(binding=binding, agent=agent, snapshot=snapshot)
    return resolver


def _reader(sessions: sessionmaker[Session]) -> WorkflowRunQueries:
    return WorkflowRunQueries(
        session_factory=sessions,
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(sessions),
        node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sessions),
    )


def test_replay_nodes_use_the_original_workflow_and_exclude_other_scopes(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    saved = _execution(node_id="saved", execution_metadata={"loop_id": "loop1"})
    saved.node_execution_id = "original-execution"
    tool = _execution(node_id="tool", index=2)
    tool.triggered_from = WorkflowNodeExecutionTriggeredFrom.WORKFLOW_TOOL
    session_for(
        workflow_run=_workflow_run(),
        executions=[
            saved,
            tool,
            _execution(node_id="other", workflow_id="other", index=3),
            _execution(node_id="foreign", tenant_id="foreign", index=4),
        ],
    )

    reader = _reader(sqlite_session_factory)
    run = reader.run(SCOPE, "run-1")
    assert run is not None
    assert [(node.execution_id, node.node_id, node.loop_id) for node in reader.replay_nodes(run)] == [
        ("original-execution", "saved", "loop1")
    ]


def test_observe_recovers_completion_between_snapshot_and_subscribe(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    from services.workflow.inspector_events import InspectorMessage

    session_for(workflow_run=_workflow_run())
    service = NodeOutputInspectorService(
        reader=_reader(sqlite_session_factory),
        declarations=lambda *_: None,
        preview_url=lambda *_: None,
        subscribe=lambda run_id: iter([InspectorMessage(kind="node_changed", workflow_run_id=run_id)]),
    )
    events = service.observe(SCOPE, "run-1")
    snapshot = next(events)
    assert snapshot is not None
    assert snapshot[0] == "snapshot"
    with sqlite_session_factory.begin() as session:
        run = session.get_one(WorkflowRun, "run-1")
        run.status = WorkflowExecutionStatus.SUCCEEDED
    assert list(events) == [
        ("workflow_run_completed", {"workflow_run_id": "run-1", "workflow_run_status": "succeeded"})
    ]


def _make_service(
    sessions: sessionmaker[Session],
    declared_outputs: list[DeclaredOutputConfig] | None = None,
    *,
    resolver: MagicMock | None = None,
) -> NodeOutputInspectorService:
    return NodeOutputInspectorService(
        reader=_reader(sessions),
        declarations=partial(
            workflow_inspector.declared_outputs,
            resolver or _stub_binding_resolver(declared_outputs=declared_outputs or []),
        ),
        preview_url=lambda value, tenant: workflow_inspector.resolve_preview_url(value, tenant_id=tenant),
        subscribe=lambda _: iter(()),
    )


def test_paused_root_node_is_visible_but_tool_and_foreign_outputs_are_not(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    run = _workflow_run(nodes=[_non_agent_node(node_id="same")])
    paused = _execution(node_id="same", status=WorkflowNodeExecutionStatus.PAUSED)
    tool = _execution(node_id="same", outputs={"secret": "internal"}, index=2)
    tool.triggered_from = WorkflowNodeExecutionTriggeredFrom.WORKFLOW_TOOL
    foreign = _execution(node_id="same", app_id="other", index=3)
    session_for(workflow_run=run, executions=[paused, tool, foreign])

    detail = _make_service(sqlite_session_factory).node_detail(scope=SCOPE, workflow_run_id="run-1", node_id="same")
    assert detail.node_status == NodeStatus.FAILED
    assert detail.outputs == []


def test_snapshot_404_when_workflow_run_missing(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    other_tenant_run = _workflow_run(run_id="missing", tenant_id="tenant-2")
    session_for(workflow_run=other_tenant_run)
    with pytest.raises(NodeOutputInspectorError) as exc:
        service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="missing")
    assert exc.value.code == "workflow_run_not_found"


def test_snapshot_accepts_published_run_d1_lifted(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """D-1 was lifted 2026-05-26: any ``triggered_from`` is now accepted."""
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(
        nodes=[_agent_v2_node(node_id="agent-1")],
        triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
    )
    session_for(workflow_run=run, executions=[])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.workflow_run_id == "run-1"
    assert [n.node_id for n in snapshot.node_outputs] == ["agent-1"]


def test_historical_agent_version_two_uses_inferred_outputs(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    resolver = MagicMock()
    service = _make_service(sqlite_session_factory, resolver=resolver)
    run = _workflow_run(nodes=[{"id": "legacy-agent", "data": {"type": "agent", "version": "2", "title": "Legacy"}}])
    execution = _execution(node_id="legacy-agent", outputs={"text": "legacy output"})
    session_for(workflow_run=run, executions=[execution])

    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")

    assert [(output.name, output.type) for output in snapshot.node_outputs[0].outputs] == [("text", None)]
    resolver.resolve.assert_not_called()


def test_snapshot_accepts_webhook_triggered_run(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """Webhook / schedule / plugin triggers are also published-side."""
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(
        nodes=[_agent_v2_node(node_id="agent-1")],
        triggered_from=WorkflowRunTriggeredFrom.WEBHOOK,
    )
    session_for(workflow_run=run, executions=[])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.workflow_run_id == "run-1"


def test_node_detail_404_when_node_id_absent_from_graph(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    session_for(workflow_run=run, executions=[])
    with pytest.raises(NodeOutputInspectorError) as exc:
        service.node_detail(scope=SCOPE, workflow_run_id="run-1", node_id="ghost")
    assert exc.value.code == "node_not_in_workflow_run"


def test_output_preview_404_when_output_name_unknown(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", outputs={"text": "hello"})
    session_for(workflow_run=run, executions=[ex])
    with pytest.raises(NodeOutputInspectorError) as exc:
        service.output_preview(
            scope=SCOPE,
            workflow_run_id="run-1",
            node_id="agent-1",
            output_name="missing",
        )
    assert exc.value.code == "node_output_not_declared"


def test_output_preview_404_when_node_id_absent_from_graph(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    session_for(workflow_run=run, executions=[])
    with pytest.raises(NodeOutputInspectorError) as exc:
        service.output_preview(
            scope=SCOPE,
            workflow_run_id="run-1",
            node_id="ghost",
            output_name="report",
        )
    assert exc.value.code == "node_not_in_workflow_run"


# ──────────────────────────────────────────────────────────────────────────────
# Snapshot happy path
# ──────────────────────────────────────────────────────────────────────────────


def test_snapshot_status_pending_when_node_has_no_execution(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    session_for(workflow_run=run, executions=[])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")

    assert len(snapshot.node_outputs) == 1
    node = snapshot.node_outputs[0]
    assert node.node_status == NodeStatus.IDLE
    assert node.outputs[0].status == NodeOutputStatus.PENDING


def test_snapshot_status_running(session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", status=WorkflowNodeExecutionStatus.RUNNING)
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.node_outputs[0].node_status == NodeStatus.RUNNING
    assert snapshot.node_outputs[0].outputs[0].status == NodeOutputStatus.RUNNING


def test_snapshot_status_failed_node_marks_all_outputs_failed(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="a", type=DeclaredOutputType.STRING),
            DeclaredOutputConfig(name="b", type=DeclaredOutputType.NUMBER),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", status=WorkflowNodeExecutionStatus.FAILED)
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    statuses = {o.name: o.status for o in snapshot.node_outputs[0].outputs}
    assert statuses == {
        "text": NodeOutputStatus.FAILED,
        "a": NodeOutputStatus.FAILED,
        "b": NodeOutputStatus.FAILED,
    }


def test_snapshot_status_ready_when_outputs_present_and_no_failure_metadata(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", outputs={"text": "hello"})
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    output = snapshot.node_outputs[0].outputs[0]
    assert output.status == NodeOutputStatus.READY
    assert output.value_preview == "hello"


def test_snapshot_marks_type_check_failure(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[DeclaredOutputConfig(name="summary", type=DeclaredOutputType.STRING)],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(
        node_id="agent-1",
        outputs={"summary": 42},
        execution_metadata={
            "output_type_check": {
                "passed": False,
                "results": [
                    {
                        "name": "summary",
                        "type": "string",
                        "status": "type_check_failed",
                        "reason": "wrong shape",
                    }
                ],
            }
        },
    )
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    output = next(output for output in snapshot.node_outputs[0].outputs if output.name == "summary")
    assert output.status == NodeOutputStatus.TYPE_CHECK_FAILED
    assert output.type_check is not None
    assert output.type_check.passed is False
    assert output.type_check.reason == "wrong shape"


def test_snapshot_marks_output_check_failure_when_type_check_passed(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(
                name="report",
                type=DeclaredOutputType.FILE,
            )
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(
        node_id="agent-1",
        outputs={"report": {"file_id": "550e8400-e29b-41d4-a716-446655440000"}},
        execution_metadata={
            "output_type_check": {"passed": True, "results": [{"name": "report", "status": "ready"}]},
            "output_check": {
                "passed": False,
                "results": [{"name": "report", "status": "failed", "reason": "benchmark mismatch"}],
            },
        },
    )
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.file_helpers.get_signed_file_url",
        return_value="https://signed.example/x",
    ):
        snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    output = next(output for output in snapshot.node_outputs[0].outputs if output.name == "report")
    assert output.status == NodeOutputStatus.OUTPUT_CHECK_FAILED
    assert output.output_check is not None
    assert output.output_check.passed is False
    assert output.output_check.reason == "benchmark mismatch"


def test_snapshot_marks_not_produced_when_declared_output_missing_from_payload(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="optional_meta", type=DeclaredOutputType.OBJECT, required=False),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", outputs={"text": "hi"})  # optional_meta missing
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    statuses = {o.name: o.status for o in snapshot.node_outputs[0].outputs}
    assert statuses == {"text": NodeOutputStatus.READY, "optional_meta": NodeOutputStatus.NOT_PRODUCED}


# ──────────────────────────────────────────────────────────────────────────────
# Non-agent node — outputs inferred from execution payload
# ──────────────────────────────────────────────────────────────────────────────


def test_non_agent_node_outputs_inferred_from_payload_keys(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_non_agent_node(node_id="tool-1", node_type="tool")])
    ex = _execution(
        node_id="tool-1",
        node_type="tool",
        outputs={"message": "sent", "thread_ts": "1234"},
    )
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    output_names = sorted(o.name for o in snapshot.node_outputs[0].outputs)
    assert output_names == ["message", "thread_ts"]
    # All inferred outputs should have ``type=None`` since we don't know the
    # schema yet.
    assert all(o.type is None for o in snapshot.node_outputs[0].outputs)


# ──────────────────────────────────────────────────────────────────────────────
# File preview / signed URL
# ──────────────────────────────────────────────────────────────────────────────


def test_file_output_preview_includes_signed_url(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="report", type=DeclaredOutputType.FILE),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    file_payload = {
        "transfer_method": "local_file",
        "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440000"),
    }
    ex = _execution(node_id="agent-1", outputs={"report": file_payload})
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.resolve_preview_url",
        return_value="https://signed.example/x.pdf",
    ):
        snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    preview_value = next(output.value_preview for output in snapshot.node_outputs[0].outputs if output.name == "report")
    assert isinstance(preview_value, dict)
    assert preview_value["preview_url"] == "https://signed.example/x.pdf"
    assert preview_value["reference"] == file_payload["reference"]


def test_file_output_preview_endpoint_returns_full_value_with_signed_url(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="report", type=DeclaredOutputType.FILE),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    file_payload = {
        "transfer_method": "tool_file",
        "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440000"),
    }
    ex = _execution(node_id="agent-1", outputs={"report": file_payload})
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.resolve_preview_url",
        return_value="https://signed.example/x.pdf",
    ):
        preview = service.output_preview(
            scope=SCOPE,
            workflow_run_id="run-1",
            node_id="agent-1",
            output_name="report",
        )
    assert preview.output_name == "report"
    assert preview.status == NodeOutputStatus.READY
    assert isinstance(preview.value, dict)
    assert preview.value["preview_url"] == "https://signed.example/x.pdf"


def test_resolve_preview_url_uses_standard_file_factory() -> None:
    file_payload = {
        "transfer_method": "tool_file",
        "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440000"),
    }
    file = MagicMock()
    with (
        patch("adapters.workflow_inspector.DatabaseFileAccessController") as controller_cls,
        patch("adapters.workflow_inspector.build_from_mapping", return_value=file) as build_file,
        patch(
            "adapters.workflow_inspector.file_helpers.resolve_file_url",
            return_value="https://signed.example/x.pdf",
        ) as resolve_file_url,
    ):
        assert resolve_preview_url(file_payload, tenant_id="tenant-1") == "https://signed.example/x.pdf"

    build_file.assert_called_once_with(
        mapping=file_payload,
        tenant_id="tenant-1",
        access_controller=controller_cls.return_value,
    )
    resolve_file_url.assert_called_once_with(file)


def test_array_file_output_preview_includes_signed_urls_for_each_item(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(
                name="attachments",
                type=DeclaredOutputType.ARRAY,
                array_item=DeclaredArrayItem(type=DeclaredOutputType.FILE),
            ),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    file_payloads = [
        {
            "transfer_method": "tool_file",
            "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440001"),
        },
        {
            "transfer_method": "tool_file",
            "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440002"),
        },
    ]
    ex = _execution(node_id="agent-1", outputs={"attachments": file_payloads})
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.resolve_preview_url",
        side_effect=[
            "https://signed.example/1.pdf",
            "https://signed.example/2.pdf",
            "https://signed.example/1-detail.pdf",
            "https://signed.example/2-detail.pdf",
            "https://signed.example/1-full.pdf",
            "https://signed.example/2-full.pdf",
        ],
    ):
        snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
        preview = service.output_preview(
            scope=SCOPE,
            workflow_run_id="run-1",
            node_id="agent-1",
            output_name="attachments",
        )

    snapshot_value = next(
        output.value_preview for output in snapshot.node_outputs[0].outputs if output.name == "attachments"
    )
    assert isinstance(snapshot_value, list)
    assert [item["preview_url"] for item in snapshot_value] == [
        "https://signed.example/1.pdf",
        "https://signed.example/2.pdf",
    ]
    assert isinstance(preview.value, list)
    assert [item["preview_url"] for item in preview.value] == [
        "https://signed.example/1-full.pdf",
        "https://signed.example/2-full.pdf",
    ]


def test_file_output_preview_uses_none_when_signed_url_resolution_fails(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="report", type=DeclaredOutputType.FILE),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    file_payload = {
        "transfer_method": "local_file",
        "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440000"),
    }
    ex = _execution(node_id="agent-1", outputs={"report": file_payload})
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.resolve_preview_url",
        side_effect=RuntimeError("boom"),
    ):
        snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")

    preview_value = next(output.value_preview for output in snapshot.node_outputs[0].outputs if output.name == "report")
    assert isinstance(preview_value, dict)
    assert preview_value["preview_url"] is None


def test_object_output_preview_does_not_augment_canonical_file_mapping_shape(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(name="meta", type=DeclaredOutputType.OBJECT),
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    raw_value = {
        "transfer_method": "tool_file",
        "reference": build_file_reference(record_id="550e8400-e29b-41d4-a716-446655440000"),
    }
    ex = _execution(node_id="agent-1", outputs={"meta": raw_value})
    session_for(workflow_run=run, executions=[ex])
    with patch(
        "adapters.workflow_inspector.resolve_preview_url",
        return_value="https://signed.example/x.pdf",
    ):
        snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
        preview = service.output_preview(
            scope=SCOPE,
            workflow_run_id="run-1",
            node_id="agent-1",
            output_name="meta",
        )

    meta_output = next(output for output in snapshot.node_outputs[0].outputs if output.name == "meta")
    assert meta_output.value_preview == raw_value
    assert preview.value == raw_value


# ──────────────────────────────────────────────────────────────────────────────
# Retry / metadata
# ──────────────────────────────────────────────────────────────────────────────


def test_retried_count_pulled_from_attempt_metadata(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(
        node_id="agent-1",
        outputs={"text": "ok"},
        execution_metadata={"attempt": 2},
    )
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.node_outputs[0].outputs[0].retried == 2


# ──────────────────────────────────────────────────────────────────────────────
# Latest-execution-per-node grouping
# ──────────────────────────────────────────────────────────────────────────────


def test_keeps_latest_execution_per_node_by_index(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """When a node has multiple executions (retries / iterations) keep the
    canonical one — the row with the highest ``index``."""
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    older = _execution(node_id="agent-1", outputs={"text": "old"}, index=1)
    newer = _execution(node_id="agent-1", outputs={"text": "new"}, index=5)
    other_tenant = _execution(node_id="agent-1", outputs={"text": "other tenant"}, index=99, tenant_id="tenant-2")
    other_run = _execution(node_id="agent-1", outputs={"text": "other run"}, index=100, workflow_run_id="run-2")
    recursive_tool = _execution(node_id="agent-1", outputs={"text": "recursive child"}, index=101)
    recursive_tool.triggered_from = WorkflowNodeExecutionTriggeredFrom.WORKFLOW_TOOL
    session_for(workflow_run=run, executions=[older, newer, other_tenant, other_run, recursive_tool])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.node_outputs[0].outputs[0].value_preview == "new"


# ──────────────────────────────────────────────────────────────────────────────
# Array item declarations round-trip correctly
# ──────────────────────────────────────────────────────────────────────────────


def test_array_typed_output_with_array_item_renders_correctly(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
        declared_outputs=[
            DeclaredOutputConfig(
                name="attachments",
                type=DeclaredOutputType.ARRAY,
                array_item=DeclaredArrayItem(type=DeclaredOutputType.FILE),
            )
        ],
    )
    run = _workflow_run(nodes=[_agent_v2_node(node_id="agent-1")])
    ex = _execution(node_id="agent-1", outputs={"attachments": []})
    session_for(workflow_run=run, executions=[ex])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    output = next(output for output in snapshot.node_outputs[0].outputs if output.name == "attachments")
    assert output.type == DeclaredOutputType.ARRAY


# ──────────────────────────────────────────────────────────────────────────────
# Graph parsing edge cases
# ──────────────────────────────────────────────────────────────────────────────


def test_unparseable_graph_blob_yields_empty_snapshot_not_500(
    session_for: SessionFor, sqlite_session_factory: sessionmaker[Session]
) -> None:
    service = _make_service(
        sqlite_session_factory,
    )
    run = _workflow_run(graph="{not valid json")
    session_for(workflow_run=run, executions=[])
    snapshot = service.snapshot_workflow_run(scope=SCOPE, workflow_run_id="run-1")
    assert snapshot.node_outputs == []
