"""Workflow inspector HTTP and SSE contracts, including iteration after Flask teardown."""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Iterator, Sequence
from inspect import unwrap
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from flask import has_app_context

from controllers.console.app import workflow_node_output_inspector as ctrl
from graphon.enums import WorkflowExecutionStatus
from machinery.context import AppRequestContext, RequestContext
from services.workflow import node_output_inspector_service as inspector
from services.workflow.inspector_events import InspectorMessage
from services.workflow.node_output_inspector_service import (
    NodeOutputInspectorError,
    NodeOutputInspectorService,
    NodeOutputStatus,
    NodeOutputsView,
    NodeStatus,
    WorkflowRunSnapshotView,
)

type _OpenStream = Callable[[AppRequestContext, UUID], Iterator[str]]
type _Subscribe = Callable[[Sequence[InspectorMessage | None]], None]

# ──────────────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────────────


CONTEXT = RequestContext(request_id="request", trace_id=None, account_id="account", active_workspace_id="tenant-1")


@pytest.fixture
def app_model() -> AppRequestContext:
    return AppRequestContext(tenant_id="tenant-1", app_id="app-1")


@pytest.fixture
def run_id() -> UUID:
    return UUID("00000000-0000-0000-0000-0000000000aa")


def _snapshot_view(*, status: str, node_id: str = "agent-1") -> WorkflowRunSnapshotView:
    return WorkflowRunSnapshotView(
        workflow_run_id="00000000-0000-0000-0000-0000000000aa",
        workflow_run_status=WorkflowExecutionStatus(status),
        node_outputs=[
            NodeOutputsView(
                node_id=node_id,
                node_kind="agent",
                node_display_name="Greeter",
                node_status=NodeStatus.RUNNING if status == "running" else NodeStatus.READY,
                outputs=[],
            )
        ],
    )


def _node_view(*, node_id: str = "agent-1", node_status: NodeStatus = NodeStatus.READY) -> NodeOutputsView:
    return NodeOutputsView(
        node_id=node_id,
        node_kind="agent",
        node_display_name="Greeter",
        node_status=node_status,
        outputs=[],
    )


# ──────────────────────────────────────────────────────────────────────────────
# _sse_envelope
# ──────────────────────────────────────────────────────────────────────────────


def test_sse_envelope_serializes_dict_payload() -> None:
    out = ctrl._sse_envelope("snapshot", {"foo": "bar"}, 7)
    lines = out.rstrip("\n").split("\n")
    assert lines[0] == "event: snapshot"
    assert lines[1] == "id: 7"
    assert lines[2] == 'data: {"foo": "bar"}'
    assert out.endswith("\n\n")  # SSE record separator


def test_sse_envelope_passes_strings_through_unmodified() -> None:
    """A raw string payload (e.g. ``:keepalive``) is emitted as-is."""
    out = ctrl._sse_envelope("snapshot", ":keepalive", 1)
    assert "data: :keepalive\n" in out


def test_sse_envelope_handles_unicode_payload() -> None:
    out = ctrl._sse_envelope("node_changed", {"name": "你好"}, 3)
    assert "你好" in out  # ensure_ascii=False


# ──────────────────────────────────────────────────────────────────────────────
# _stream_inspector_events — fast path (already-terminal run)
# ──────────────────────────────────────────────────────────────────────────────


def _drain(stream: Iterator[str]) -> list[str]:
    return list(stream)


@pytest.fixture
def open_stream() -> _OpenStream:
    def _open(scope: AppRequestContext, run_id: UUID) -> Iterator[str]:
        return (chunk.decode() for chunk in ctrl._serve_event_stream(scope, run_id).iter_encoded())

    return _open


def _parse(record: str) -> tuple[str, dict[str, object] | None]:
    """Pull ``event`` + ``data`` (json-decoded) out of one SSE record."""
    event = None
    data: dict[str, object] | None = None
    for line in record.rstrip("\n").split("\n"):
        if line.startswith("event: "):
            event = line[len("event: ") :]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[len("data: ") :])
            except json.JSONDecodeError:
                data = None
    assert event is not None
    return event, data


@pytest.fixture
def patch_service(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    service = NodeOutputInspectorService(
        reader=MagicMock(), declarations=lambda *_: None, preview_url=lambda *_: None, subscribe=lambda _: iter(())
    )
    fake = MagicMock()
    for method in ("node_detail", "snapshot_workflow_run", "output_preview"):
        monkeypatch.setattr(service, method, getattr(fake, method))
    fake.workflow_output_inspector = service
    monkeypatch.setattr(ctrl, "application_services", lambda: fake)
    return fake


@pytest.fixture
def patch_subscribe(monkeypatch: pytest.MonkeyPatch, patch_service: MagicMock) -> _Subscribe:
    """Patch the pub/sub subscribe iterator."""

    def _make(messages: Sequence[InspectorMessage | None]) -> None:
        def _subscribe(workflow_run_id: str, *, timeout_seconds: float = 1.0) -> Iterator[InspectorMessage]:
            for m in messages:
                if m is None:
                    # heartbeat sentinel
                    yield InspectorMessage(
                        kind="node_changed",
                        workflow_run_id=workflow_run_id,
                        node_id=None,
                        status=None,
                    )
                else:
                    yield m

        monkeypatch.setattr(patch_service.workflow_output_inspector, "_subscribe", _subscribe)

    return _make


def test_stream_fast_path_when_run_already_terminal(
    patch_service: MagicMock, open_stream: _OpenStream, app_model: AppRequestContext, run_id: UUID
) -> None:
    """A run that's already ``succeeded`` should produce ``snapshot`` →
    ``workflow_run_completed`` and close without subscribing to pub/sub."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="succeeded")
    records = _drain(open_stream(app_model, run_id))
    assert len(records) == 2
    e0, d0 = _parse(records[0])
    e1, d1 = _parse(records[1])
    assert e0 == "snapshot"
    assert d0 is not None
    assert d0["workflow_run_status"] == "succeeded"
    assert e1 == "workflow_run_completed"
    assert d1 is not None
    assert d1["workflow_run_status"] == "succeeded"


def test_stream_fast_path_each_terminal_status(
    patch_service: MagicMock, open_stream: _OpenStream, app_model: AppRequestContext, run_id: UUID
) -> None:
    """All four terminal statuses take the fast-path. Note the enum value for
    partial success is the hyphenated ``partial-succeeded``."""
    for terminal in ("succeeded", "failed", "stopped", "partial-succeeded"):
        patch_service.snapshot_workflow_run.return_value = _snapshot_view(status=terminal)
        records = _drain(open_stream(app_model, run_id))
        events = [_parse(r)[0] for r in records]
        assert events == ["snapshot", "workflow_run_completed"], terminal


def test_initial_snapshot_raises_the_404_before_the_response_exists(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID
) -> None:
    """A missing run must be an HTTP 404. The handlers resolve the snapshot before building the
    streaming ``Response``; raising inside the generator would arrive after the 200 went out."""
    patch_service.snapshot_workflow_run.side_effect = NodeOutputInspectorError(
        "workflow_run_not_found", "Workflow run not found."
    )
    with pytest.raises(ctrl._InspectorNotFound) as exc:
        ctrl._serve_event_stream(app_model, run_id)
    assert exc.value.error_code == "workflow_run_not_found"
    assert not patch_service.node_detail.called


# ──────────────────────────────────────────────────────────────────────────────
# _stream_inspector_events — live path (run is running)
# ──────────────────────────────────────────────────────────────────────────────


def test_stream_live_emits_snapshot_then_node_changed_then_completion(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """Happy path: snapshot → 2× node_changed → workflow_run_completed."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.return_value = _node_view(node_id="agent-1")

    msgs = [
        InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="agent-1", status="running"),
        InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="agent-1", status="succeeded"),
        InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="succeeded"),
    ]
    patch_subscribe(msgs)

    events = [_parse(r)[0] for r in _drain(open_stream(app_model, run_id))]
    assert events == ["snapshot", "node_changed", "node_changed", "workflow_run_completed"]
    # node_detail should be called once per delta (not once per heartbeat)
    assert patch_service.node_detail.call_count == 2


def test_stream_emits_heartbeat_after_n_idle_ticks(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    monkeypatch: pytest.MonkeyPatch,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """When pub/sub returns the heartbeat sentinel ``_HEARTBEAT_EVERY_TICKS``
    times in a row, the generator emits a ``:keepalive`` SSE comment."""
    monkeypatch.setattr(inspector, "_HEARTBEAT_EVERY_TICKS", 2)
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.return_value = _node_view()

    # 2 heartbeats → keepalive, then real message + completion.
    patch_subscribe(
        [
            None,
            None,
            InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="failed"),
        ]
    )
    records = _drain(open_stream(app_model, run_id))
    raw = "".join(records)
    assert ":keepalive\n\n" in raw
    assert "workflow_run_completed" in raw


def test_stream_hard_timeout_force_closes_without_terminal(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    monkeypatch: pytest.MonkeyPatch,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """If the engine crashes / drops the terminal event, the generator force-
    closes after ``_STREAM_HARD_TIMEOUT_TICKS`` ticks rather than hanging."""
    monkeypatch.setattr(inspector, "_STREAM_HARD_TIMEOUT_TICKS", 3)
    monkeypatch.setattr(inspector, "_HEARTBEAT_EVERY_TICKS", 100)  # avoid keepalive noise
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")

    # 5 heartbeats, no terminal → generator should bail after 3 ticks.
    patch_subscribe([None] * 10)
    records = _drain(open_stream(app_model, run_id))
    events = [_parse(r)[0] for r in records]
    assert events == ["snapshot"]  # only snapshot, then forced close


def test_stream_skips_messages_with_missing_node_id(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """Defensive: malformed node_changed without node_id is silently dropped."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_subscribe(
        [
            InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="", status="running"),
            InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="succeeded"),
        ]
    )
    events = [_parse(r)[0] for r in _drain(open_stream(app_model, run_id))]
    assert events == ["snapshot", "workflow_run_completed"]
    assert patch_service.node_detail.call_count == 0


def test_stream_skips_node_detail_404_without_breaking_stream(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """When node_detail 404s mid-stream (node still being persisted), the
    generator just drops that delta and keeps streaming."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.side_effect = NodeOutputInspectorError("node_not_in_workflow_run", "transient")
    patch_subscribe(
        [
            InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="agent-1", status="running"),
            InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="succeeded"),
        ]
    )
    events = [_parse(r)[0] for r in _drain(open_stream(app_model, run_id))]
    assert events == ["snapshot", "workflow_run_completed"]


def test_stream_emits_error_event_on_node_detail_unexpected_exception(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """Any non-Inspector exception (DB outage, JSON decode error) becomes a
    user-visible ``error`` SSE record; the stream keeps running."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.side_effect = RuntimeError("db gone")
    patch_subscribe(
        [
            InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="agent-1", status="running"),
            InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="succeeded"),
        ]
    )
    records = _drain(open_stream(app_model, run_id))
    events = [_parse(r) for r in records]
    kinds = [e for e, _ in events]
    assert kinds == ["snapshot", "error", "workflow_run_completed"]
    err_event, err_data = events[1]
    assert err_data is not None
    assert err_data["node_id"] == "agent-1"
    message = err_data["message"]
    assert isinstance(message, str)
    assert "failed" in message


def test_stream_refreshes_nodes_after_the_app_context_is_gone(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """Flask pops the app context before it iterates a streamed body, so the refresh must
    not depend on ``db.session``. Draining in an empty ``contextvars.Context`` reproduces
    what the WSGI server does after the handler returns."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.return_value = _node_view(node_id="agent-1")
    patch_subscribe(
        [
            InspectorMessage(kind="node_changed", workflow_run_id=str(run_id), node_id="agent-1", status="running"),
            InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status="succeeded"),
        ]
    )
    stream = open_stream(app_model, run_id)

    def drain_outside_app_context() -> list[str]:
        assert not has_app_context()
        return _drain(stream)

    records = contextvars.Context().run(drain_outside_app_context)

    assert [_parse(r)[0] for r in records] == ["snapshot", "node_changed", "workflow_run_completed"]
    assert patch_service.node_detail.call_args.kwargs["scope"] == app_model


def test_disconnect_releases_live_subscription(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID
) -> None:
    closed = []

    def subscribe(run: str) -> Iterator[InspectorMessage]:
        try:
            yield InspectorMessage(kind="node_changed", workflow_run_id=run, node_id="agent-1")
        finally:
            closed.append(run)

    patch_service.workflow_output_inspector._subscribe = subscribe
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_service.node_detail.return_value = _node_view()
    response = ctrl._serve_event_stream(app_model, run_id)
    chunks = response.iter_encoded()
    assert b"snapshot" in next(chunks)
    assert b"node_changed" in next(chunks)
    response.close()
    assert closed == [str(run_id)]


def test_stream_workflow_completed_status_falls_back_to_unknown(
    patch_service: MagicMock,
    patch_subscribe: _Subscribe,
    open_stream: _OpenStream,
    app_model: AppRequestContext,
    run_id: UUID,
) -> None:
    """If the pub/sub message arrives with status=None (publish race), the SSE
    payload still carries ``workflow_run_status`` with the ``unknown``
    sentinel so the frontend never sees a missing field."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    patch_subscribe(
        [InspectorMessage(kind="workflow_completed", workflow_run_id=str(run_id), node_id=None, status=None)]
    )
    records = _drain(open_stream(app_model, run_id))
    e, d = _parse(records[-1])
    assert e == "workflow_run_completed"
    assert d is not None
    assert d["workflow_run_status"] == "unknown"


# ──────────────────────────────────────────────────────────────────────────────
# Resource classes — import-level smoke + service-method delegation
# ──────────────────────────────────────────────────────────────────────────────


def test_resource_classes_are_registered() -> None:
    """All 8 Inspector Resource classes must be importable from the module so
    flask-restx can discover them via the namespace decorators."""
    for name in (
        "WorkflowDraftRunNodeOutputsApi",
        "WorkflowDraftRunNodeOutputDetailApi",
        "WorkflowDraftRunNodeOutputPreviewApi",
        "WorkflowDraftRunNodeOutputEventsApi",
        "WorkflowPublishedRunNodeOutputsApi",
        "WorkflowPublishedRunNodeOutputDetailApi",
        "WorkflowPublishedRunNodeOutputPreviewApi",
        "WorkflowPublishedRunNodeOutputEventsApi",
    ):
        assert hasattr(ctrl, name), name


def test_inspector_not_found_preserves_error_code() -> None:
    """Sanity: the controller's bespoke 404 wrapper hangs onto the
    Inspector's specific error code rather than collapsing to a generic
    ``not_found``."""
    err = NodeOutputInspectorError("node_not_in_workflow_run", "boom")
    wrapped = ctrl._inspector_not_found(err)
    assert isinstance(wrapped, ctrl.NodeNotInWorkflowRunError)
    assert wrapped.error_code == "node_not_in_workflow_run"
    assert wrapped.code == 404
    assert wrapped.description == "boom"


def test_inspector_not_found_relays_codes_the_contract_does_not_know() -> None:
    relayed = ctrl._inspector_not_found(NodeOutputInspectorError("inspector_offline", "later"))
    assert relayed.code == 404
    assert relayed.data == {"code": "inspector_offline", "message": "later", "status": 404}


# ──────────────────────────────────────────────────────────────────────────────
# _serve_* — shared REST handler bodies (covered by both draft + published)
# ──────────────────────────────────────────────────────────────────────────────


def test_serve_snapshot_happy_path(patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID) -> None:
    """Returns the snapshot view as JSON-serialisable dict."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")
    result = ctrl._serve_snapshot(app_model, run_id)
    assert isinstance(result, dict)
    assert result["workflow_run_id"] == "00000000-0000-0000-0000-0000000000aa"
    patch_service.snapshot_workflow_run.assert_called_once_with(scope=app_model, workflow_run_id=str(run_id))


def test_serve_snapshot_translates_inspector_error_to_404(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID
) -> None:
    """``NodeOutputInspectorError`` becomes the controller's 404 wrapper with
    the specific ``error_code`` preserved."""
    patch_service.snapshot_workflow_run.side_effect = NodeOutputInspectorError("workflow_run_not_found", "no such run")
    with pytest.raises(ctrl._InspectorNotFound) as exc:
        ctrl._serve_snapshot(app_model, run_id)
    assert exc.value.error_code == "workflow_run_not_found"


def test_serve_node_detail_happy_path(patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID) -> None:
    patch_service.node_detail.return_value = _node_view(node_id="agent-1")
    result = ctrl._serve_node_detail(app_model, run_id, "agent-1")
    assert result["node_id"] == "agent-1"
    patch_service.node_detail.assert_called_once_with(scope=app_model, workflow_run_id=str(run_id), node_id="agent-1")


def test_serve_node_detail_translates_inspector_error(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID
) -> None:
    patch_service.node_detail.side_effect = NodeOutputInspectorError("node_not_in_workflow_run", "missing")
    with pytest.raises(ctrl._InspectorNotFound) as exc:
        ctrl._serve_node_detail(app_model, run_id, "ghost")
    assert exc.value.error_code == "node_not_in_workflow_run"


def test_serve_output_preview_happy_path(patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID) -> None:
    from services.workflow.node_output_inspector_service import (
        DeclaredOutputType,
        OutputPreviewView,
    )

    patch_service.output_preview.return_value = OutputPreviewView(
        node_id="agent-1",
        output_name="text",
        type=DeclaredOutputType.STRING,
        status=NodeOutputStatus.READY,
        value="Hello",
    )
    result = ctrl._serve_output_preview(app_model, run_id, "agent-1", "text")
    assert result["value"] == "Hello"
    assert result["status"] == "ready"
    patch_service.output_preview.assert_called_once_with(
        scope=app_model,
        workflow_run_id=str(run_id),
        node_id="agent-1",
        output_name="text",
    )


def test_serve_output_preview_translates_inspector_error(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID
) -> None:
    patch_service.output_preview.side_effect = NodeOutputInspectorError("node_output_not_declared", "no such output")
    with pytest.raises(ctrl._InspectorNotFound) as exc:
        ctrl._serve_output_preview(app_model, run_id, "agent-1", "phantom")
    assert exc.value.error_code == "node_output_not_declared"


# ──────────────────────────────────────────────────────────────────────────────
# Resource handlers — called past their decorator stack
# ──────────────────────────────────────────────────────────────────────────────
#
# Both surfaces receive the admitted account and app reference.


@pytest.mark.parametrize(
    "resource_cls",
    [ctrl.WorkflowDraftRunNodeOutputsApi, ctrl.WorkflowPublishedRunNodeOutputsApi],
)
def test_snapshot_handlers_pass_the_admitted_scope(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID, resource_cls: type
) -> None:
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="running")

    result = unwrap(resource_cls.get)(resource_cls(), CONTEXT, app_id=app_model.app_id, run_id=run_id)

    assert result["workflow_run_id"] == str(run_id)
    patch_service.snapshot_workflow_run.assert_called_once_with(scope=app_model, workflow_run_id=str(run_id))


@pytest.mark.parametrize(
    "resource_cls",
    [ctrl.WorkflowDraftRunNodeOutputDetailApi, ctrl.WorkflowPublishedRunNodeOutputDetailApi],
)
def test_node_detail_handlers_pass_the_admitted_scope(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID, resource_cls: type
) -> None:
    patch_service.node_detail.return_value = _node_view(node_id="agent-1")

    result = unwrap(resource_cls.get)(
        resource_cls(), CONTEXT, app_id=app_model.app_id, run_id=run_id, node_id="agent-1"
    )

    assert result["node_id"] == "agent-1"
    patch_service.node_detail.assert_called_once_with(scope=app_model, workflow_run_id=str(run_id), node_id="agent-1")


@pytest.mark.parametrize(
    "resource_cls",
    [ctrl.WorkflowDraftRunNodeOutputPreviewApi, ctrl.WorkflowPublishedRunNodeOutputPreviewApi],
)
def test_output_preview_handlers_pass_the_admitted_scope(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID, resource_cls: type
) -> None:
    from services.workflow.node_output_inspector_service import DeclaredOutputType, OutputPreviewView

    patch_service.output_preview.return_value = OutputPreviewView(
        node_id="agent-1",
        output_name="text",
        type=DeclaredOutputType.STRING,
        status=NodeOutputStatus.READY,
        value="Hello",
    )

    result = unwrap(resource_cls.get)(
        resource_cls(), CONTEXT, app_id=app_model.app_id, run_id=run_id, node_id="agent-1", output_name="text"
    )

    assert result["value"] == "Hello"
    patch_service.output_preview.assert_called_once_with(
        scope=app_model,
        workflow_run_id=str(run_id),
        node_id="agent-1",
        output_name="text",
    )


@pytest.mark.parametrize(
    "resource_cls",
    [ctrl.WorkflowDraftRunNodeOutputEventsApi, ctrl.WorkflowPublishedRunNodeOutputEventsApi],
)
def test_event_handlers_resolve_the_snapshot_with_the_admitted_scope(
    patch_service: MagicMock, app_model: AppRequestContext, run_id: UUID, resource_cls: type
) -> None:
    """The snapshot is read through the handler's session before the stream starts."""
    patch_service.snapshot_workflow_run.return_value = _snapshot_view(status="succeeded")

    response = unwrap(resource_cls.get)(resource_cls(), CONTEXT, app_id=app_model.app_id, run_id=run_id)

    patch_service.snapshot_workflow_run.assert_called_once_with(scope=app_model, workflow_run_id=str(run_id))
    assert response.mimetype == "text/event-stream"
    events = [_parse(r)[0] for r in response.response]
    assert events == ["snapshot", "workflow_run_completed"]
