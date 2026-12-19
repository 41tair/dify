"""Node Output Inspector service (Stage 4 §8).

PRD §Node Output Inspector renames every workflow "Variable" to a "Node Output"
and re-organizes the panel by **producer node** rather than consumer node. This
service backs the new REST surface
``/apps/{app_id}/workflows/draft/runs/{run_id}/node-outputs[/...]`` with three
read-only views:

* :meth:`snapshot_workflow_run` — every node + its declared outputs + per-output
  status, for one debug workflow run.
* :meth:`node_detail` — the same shape filtered down to one node.
 * :meth:`output_preview` — full payload for one output, with signed download
   URL when the output is a canonical Agent v2 file mapping.

Design constraints baked into this version:

1. **No new tables** (§8.1). Topology comes from ``WorkflowRun.graph`` (the
   graph snapshot taken at execution time so the view stays consistent even
   if the draft was edited mid-run). Execution facts come from
   ``NodeOutputRecord`` rows already produced by the workflow
   runtime.
2. **Draft + published runs** (decision D-1 lifted 2026-05-26). The Inspector
   accepts ``WorkflowRunTriggeredFrom.DEBUGGING`` (draft test runs) as well as
   ``APP_RUN`` / ``WEBHOOK`` / ``SCHEDULE`` / ``PLUGIN`` / ``RAG_PIPELINE_*``
   triggers; the underlying graph + executions are uniform across all of them.
   Cross-tenant / cross-app rows still 404 via the standard tenant/app scope.
3. **Declared outputs by node kind**:
   * Agent v2 nodes resolve their declared list via
     :class:`WorkflowAgentBindingResolver` (the binding owns custom declarations;
     the system ``text`` output is derived for display).
   * Other node kinds don't have a declared-output schema yet; we surface the
     keys present in the execution payload as a best-effort list typed
     ``unknown`` so the panel can still render them.
4. **Per-output status** is derived from the metadata the agent_v2 stack
   already records (``output_type_check`` and ``output_check`` blobs); falling
   back to the node's overall status when those signals aren't present.
5. **SSE stream** (design §8.5) lives in
   :mod:`controllers.console.app.workflow_node_output_inspector` alongside the
   REST endpoints. The Inspector and the babysit chat SSE share the
   ``{event, data, id}`` envelope per decision D-5.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from domain.agent.declared_output import DeclaredOutputType
from domain.workflow.agent_node import is_dify_agent_node_data
from graphon.enums import WorkflowExecutionStatus, WorkflowNodeExecutionStatus
from machinery.context import AppRequestContext
from services.workflow.run_queries import NodeOutputRecord, OutputReader, WorkflowRunSnapshot

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Public dataclasses / enums (Pydantic — these go straight on the wire)
# ──────────────────────────────────────────────────────────────────────────────


class NodeOutputStatus(StrEnum):
    """Lifecycle status of a single declared output within a run."""

    PENDING = "pending"  # node not started
    RUNNING = "running"  # node running, output not ready yet
    READY = "ready"
    TYPE_CHECK_FAILED = "type_check_failed"
    OUTPUT_CHECK_FAILED = "output_check_failed"
    NOT_PRODUCED = "not_produced"  # node succeeded but did not produce this declared output
    FAILED = "failed"  # node itself failed/exception/stopped


class NodeStatus(StrEnum):
    """Coarse node-level status used by Inspector to pick a banner."""

    IDLE = "idle"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"


class CheckResultView(BaseModel):
    """``type_check`` / ``output_check`` per-output summary block."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    reason: str | None = None


class NodeOutputView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: DeclaredOutputType | None = None
    status: NodeOutputStatus
    value_preview: Any = Field(default=None)
    type_check: CheckResultView | None = None
    output_check: CheckResultView | None = None
    retried: int = 0


class NodeOutputsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    node_kind: str
    node_display_name: str
    node_status: NodeStatus
    node_started_at: datetime | None = None
    node_completed_at: datetime | None = None
    outputs: list[NodeOutputView] = Field(default_factory=list)


class WorkflowRunSnapshotView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str
    workflow_run_status: WorkflowExecutionStatus
    node_outputs: list[NodeOutputsView] = Field(default_factory=list)


class OutputPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    output_name: str
    type: DeclaredOutputType | None = None
    status: NodeOutputStatus
    value: Any = Field(default=None)


class NodeOutputInspectorError(Exception):
    """Raised when a request cannot be served (404-level conditions)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ──────────────────────────────────────────────────────────────────────────────
# Internal helpers — declared outputs per node
# ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OutputDeclaration:
    """Declared output the Inspector should expose, with a normalized type.

    ``inferred`` is ``True`` when the node kind has no declared-output schema
    (we derived the list from the execution payload). The frontend can use
    this to dim the type column.
    """

    name: str
    declared_type: DeclaredOutputType | None
    array_item_type: DeclaredOutputType | None
    inferred: bool


def _is_agent_v2_node(node: Mapping[str, Any]) -> bool:
    """Return whether a graph node explicitly identifies the new Dify Agent node."""

    data = node.get("data") or {}
    if not isinstance(data, Mapping):
        return False
    return is_dify_agent_node_data(data)


def _graph_nodes(workflow_run: WorkflowRunSnapshot) -> list[Mapping[str, Any]]:
    """Parse ``WorkflowRun.graph`` (LongText JSON) into a node list.

    The graph blob may be missing / unparseable for very old runs; we treat
    that as "no nodes" rather than failing the Inspector, so the panel still
    renders an empty state.
    """
    if not workflow_run.graph:
        return []
    try:
        parsed = json.loads(workflow_run.graph)
    except (json.JSONDecodeError, TypeError):
        logger.warning("NodeOutputInspector: workflow_run %s has unparseable graph blob", workflow_run.id)
        return []
    if not isinstance(parsed, Mapping):
        return []
    nodes = parsed.get("nodes")
    if not isinstance(nodes, list):
        return []
    return [n for n in nodes if isinstance(n, Mapping) and "id" in n]


# ──────────────────────────────────────────────────────────────────────────────
# Internal helpers — per-output status derivation
# ──────────────────────────────────────────────────────────────────────────────


def _decode_json_blob(blob: str | None) -> Mapping[str, Any] | None:
    if not blob:
        return None
    try:
        decoded = json.loads(blob)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(decoded, Mapping):
        return None
    return decoded


def _node_status_for(execution: NodeOutputRecord | None) -> NodeStatus:
    if execution is None:
        return NodeStatus.IDLE
    if execution.status == WorkflowNodeExecutionStatus.RUNNING:
        return NodeStatus.RUNNING
    if execution.status == WorkflowNodeExecutionStatus.SUCCEEDED:
        return NodeStatus.READY
    return NodeStatus.FAILED


def _type_check_by_name(metadata: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    if not metadata:
        return {}
    block = metadata.get("output_type_check")
    if not isinstance(block, Mapping):
        return {}
    results = block.get("results") or []
    if not isinstance(results, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for r in results:
        if isinstance(r, Mapping) and isinstance(r.get("name"), str):
            indexed[r["name"]] = r
    return indexed


def _output_check_by_name(metadata: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    if not metadata:
        return {}
    block = metadata.get("output_check")
    if not isinstance(block, Mapping):
        return {}
    results = block.get("results") or []
    if not isinstance(results, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for r in results:
        if isinstance(r, Mapping) and isinstance(r.get("name"), str):
            indexed[r["name"]] = r
    return indexed


def _retried_attempt_count(metadata: Mapping[str, Any] | None) -> int:
    """The agent_v2 runtime records the final attempt index in metadata.

    ``attempt`` is 0-indexed so a single execution with no retry has
    ``attempt == 0`` and a Inspector-friendly ``retried == 0``.
    """
    if not metadata:
        return 0
    attempt = metadata.get("attempt")
    if isinstance(attempt, int) and attempt > 0:
        return attempt
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# Value preview (file refs get signed URLs)
# ──────────────────────────────────────────────────────────────────────────────


_PREVIEW_TEXT_LIMIT = 500
# The subscriber polls at one-second intervals.
_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "stopped", "partial-succeeded"})
_HEARTBEAT_EVERY_TICKS = 15
_STREAM_HARD_TIMEOUT_TICKS = 1800


def _looks_like_file_ref(value: Any) -> bool:
    """Return whether ``value`` looks like a canonical Agent v2 file mapping."""
    if not isinstance(value, Mapping):
        return False
    transfer_method = value.get("transfer_method")
    if transfer_method == "remote_url":
        return isinstance(value.get("url"), str) and bool(value.get("url"))
    return isinstance(transfer_method, str) and isinstance(value.get("reference"), str) and bool(value.get("reference"))


class Notification(Protocol):
    """Only the fields used to distinguish heartbeats, node updates and completion are required."""

    @property
    def kind(self) -> str: ...
    @property
    def status(self) -> str | None: ...
    @property
    def node_id(self) -> str | None: ...


class NodeOutputInspectorService:
    """Every refresh rechecks tenant and app ownership. No request session survives a stream yield."""

    def __init__(
        self,
        *,
        reader: OutputReader,
        declarations: Callable[[str, str, str, str], list[OutputDeclaration] | None],
        preview_url: Callable[[Mapping[str, Any], str], str | None],
        subscribe: Callable[[str], Iterable[Notification]],
    ) -> None:
        """Bind run, declaration, file and subscription adapters without opening resources."""
        self._reader = reader
        self._declarations = declarations
        self._preview_url = preview_url
        self._subscribe = subscribe

    def _signed_file(self, value: Mapping[str, Any], tenant_id: str) -> dict[str, Any]:
        """Preserve the file reference and expose a null URL on a signing failure."""
        try:
            url = self._preview_url(value, tenant_id)
        except Exception:
            logger.warning("NodeOutputInspector: signed URL failed", exc_info=True)
            url = None
        return {**value, "preview_url": url}

    def _value(self, value: Any, *, tenant_id: str, declaration: OutputDeclaration, compact: bool) -> Any:
        """Sign only canonical declared file values. Only compact previews truncate long strings."""
        if declaration.declared_type == DeclaredOutputType.FILE and _looks_like_file_ref(value):
            return self._signed_file(value, tenant_id)
        if (
            declaration.declared_type == DeclaredOutputType.ARRAY
            and declaration.array_item_type == DeclaredOutputType.FILE
            and isinstance(value, list)
            and all(_looks_like_file_ref(item) for item in value)
        ):
            return [self._signed_file(item, tenant_id) for item in value]
        if compact and isinstance(value, str) and len(value) > _PREVIEW_TEXT_LIMIT:
            return value[:_PREVIEW_TEXT_LIMIT] + "…"
        return value

    def observe(self, scope: AppRequestContext, run_id: str) -> Iterator[tuple[str, dict[str, Any]] | None]:
        """Resolve the snapshot before HTTP success. Later refreshes use short reads with the original scope."""
        snapshot = self.snapshot_workflow_run(scope=scope, workflow_run_id=run_id)
        return self._events(scope, run_id, snapshot)

    def _events(
        self, scope: AppRequestContext, run_id: str, snapshot: WorkflowRunSnapshotView
    ) -> Iterator[tuple[str, dict[str, Any]] | None]:
        """Emit a snapshot, then refresh notifications. None is a heartbeat. Disconnect releases the subscription."""
        yield "snapshot", snapshot.model_dump(mode="json")
        status = snapshot.workflow_run_status.value
        if status in _TERMINAL_STATUSES:
            yield "workflow_run_completed", {"workflow_run_id": run_id, "workflow_run_status": status}
            return
        idle = 0
        messages = self._subscribe(run_id)
        try:
            for tick, message in enumerate(messages, 1):
                if tick > _STREAM_HARD_TIMEOUT_TICKS:
                    logger.warning(
                        "Inspector SSE: forcing close after %ds without terminal event for run %s",
                        _STREAM_HARD_TIMEOUT_TICKS,
                        run_id,
                    )
                    return
                if message.kind == "node_changed" and message.node_id is None and message.status is None:
                    # Redis may have missed the completion between the snapshot and subscription.
                    if tick == 1:
                        current = self._reader.run(scope, run_id)
                        if current is None:
                            return
                        if current.status.value in _TERMINAL_STATUSES:
                            yield (
                                "workflow_run_completed",
                                {
                                    "workflow_run_id": run_id,
                                    "workflow_run_status": current.status.value,
                                },
                            )
                            return
                    idle += 1
                    if idle >= _HEARTBEAT_EVERY_TICKS:
                        yield None
                        idle = 0
                else:
                    idle = 0
                    if message.kind == "workflow_completed":
                        yield (
                            "workflow_run_completed",
                            {"workflow_run_id": run_id, "workflow_run_status": message.status or "unknown"},
                        )
                        return
                    if message.node_id:
                        try:
                            view = self.node_detail(scope=scope, workflow_run_id=run_id, node_id=message.node_id)
                        except NodeOutputInspectorError:
                            pass  # A notification can arrive before the node is visible.
                        except Exception:
                            logger.warning(
                                "Inspector SSE: node_detail failed for run %s node %s",
                                run_id,
                                message.node_id,
                                exc_info=True,
                            )
                            yield "error", {"node_id": message.node_id, "message": "failed to refresh node detail"}
                        else:
                            yield "node_changed", view.model_dump(mode="json")
        finally:
            close = getattr(messages, "close", None)
            if close is not None:
                close()

    def snapshot_workflow_run(self, *, scope: AppRequestContext, workflow_run_id: str) -> WorkflowRunSnapshotView:
        """Build the per-node snapshot for one debug workflow run."""
        workflow_run, executions = self._load_run_and_executions(scope=scope, workflow_run_id=workflow_run_id)
        executions_by_node = self._index_executions_by_node(executions)
        graph_nodes = _graph_nodes(workflow_run)

        node_views: list[NodeOutputsView] = []
        for raw_node in graph_nodes:
            node_id = str(raw_node["id"])
            execution = executions_by_node.get(node_id)
            view = self._build_node_view(
                tenant_id=scope.tenant_id,
                app_id=scope.app_id,
                workflow_id=workflow_run.workflow_id,
                raw_node=raw_node,
                execution=execution,
            )
            node_views.append(view)

        return WorkflowRunSnapshotView(
            workflow_run_id=workflow_run.id,
            workflow_run_status=workflow_run.status,
            node_outputs=node_views,
        )

    def node_detail(self, *, scope: AppRequestContext, workflow_run_id: str, node_id: str) -> NodeOutputsView:
        """Per-node Inspector entry — returns one ``NodeOutputsView``."""
        workflow_run, executions = self._load_run_and_executions(scope=scope, workflow_run_id=workflow_run_id)
        graph_nodes = _graph_nodes(workflow_run)
        raw_node = next((n for n in graph_nodes if str(n.get("id")) == node_id), None)
        if raw_node is None:
            raise NodeOutputInspectorError(
                "node_not_in_workflow_run",
                f"Node {node_id!r} does not appear in workflow run {workflow_run_id!r}.",
            )

        execution = self._index_executions_by_node(executions).get(node_id)
        return self._build_node_view(
            tenant_id=scope.tenant_id,
            app_id=scope.app_id,
            workflow_id=workflow_run.workflow_id,
            raw_node=raw_node,
            execution=execution,
        )

    def output_preview(
        self,
        *,
        scope: AppRequestContext,
        workflow_run_id: str,
        node_id: str,
        output_name: str,
    ) -> OutputPreviewView:
        """Full payload for one declared output (with signed file URL)."""
        workflow_run, executions = self._load_run_and_executions(scope=scope, workflow_run_id=workflow_run_id)
        graph_nodes = _graph_nodes(workflow_run)
        raw_node = next((n for n in graph_nodes if str(n.get("id")) == node_id), None)
        if raw_node is None:
            raise NodeOutputInspectorError(
                "node_not_in_workflow_run",
                f"Node {node_id!r} does not appear in workflow run {workflow_run_id!r}.",
            )

        execution = self._index_executions_by_node(executions).get(node_id)
        detail = self._build_node_view(
            tenant_id=scope.tenant_id,
            app_id=scope.app_id,
            workflow_id=workflow_run.workflow_id,
            raw_node=raw_node,
            execution=execution,
        )
        view = next((o for o in detail.outputs if o.name == output_name), None)
        if view is None:
            raise NodeOutputInspectorError(
                "node_output_not_declared",
                f"Output {output_name!r} is not declared on node {node_id!r}.",
            )
        declaration = next(
            (
                d
                for d in self._resolve_declared_outputs(
                    tenant_id=scope.tenant_id,
                    app_id=scope.app_id,
                    workflow_id=workflow_run.workflow_id,
                    node_id=node_id,
                    raw_node=raw_node,
                    execution=execution,
                )
                if d.name == output_name
            ),
            OutputDeclaration(name=output_name, declared_type=view.type, array_item_type=None, inferred=True),
        )

        # ``node_detail`` already produced a truncated value_preview; reload
        # the raw value from the execution payload so the preview endpoint can
        # return the full thing (still wrapped through ``_value`` for
        # signed file URLs).
        full_value: Any = None
        if execution is not None:
            outputs = _decode_json_blob(execution.outputs) or {}
            if output_name in outputs:
                full_value = self._value(
                    outputs[output_name], compact=False, tenant_id=scope.tenant_id, declaration=declaration
                )

        return OutputPreviewView(
            node_id=node_id,
            output_name=output_name,
            type=view.type,
            status=view.status,
            value=full_value,
        )

    # ── DB loading ────────────────────────────────────────────────────────

    def _load_run_and_executions(
        self, *, scope: AppRequestContext, workflow_run_id: str
    ) -> tuple[WorkflowRunSnapshot, Sequence[NodeOutputRecord]]:
        """Hide missing and foreign runs before any execution, binding or file lookup."""
        run = self._reader.run(scope, workflow_run_id)
        if run is None:
            raise NodeOutputInspectorError("workflow_run_not_found", "Workflow run not found.")
        return run, self._reader.outputs(scope, run.id)

    @staticmethod
    def _index_executions_by_node(
        executions: Sequence[NodeOutputRecord],
    ) -> dict[str, NodeOutputRecord]:
        """Keep the latest execution per ``node_id``.

        A given node may have multiple rows when retries or iterations occur;
        ``index`` is the per-run sequence counter, so we keep the one with
        the highest index as the canonical "current" view.
        """
        latest: dict[str, NodeOutputRecord] = {}
        for execution in executions:
            existing = latest.get(execution.node_id)
            if existing is None or execution.index > existing.index:
                latest[execution.node_id] = execution
        return latest

    # ── Per-node view construction ────────────────────────────────────────

    def _build_node_view(
        self,
        *,
        tenant_id: str,
        app_id: str,
        workflow_id: str,
        raw_node: Mapping[str, Any],
        execution: NodeOutputRecord | None,
    ) -> NodeOutputsView:
        node_id = str(raw_node["id"])
        data = raw_node.get("data") or {}
        if not isinstance(data, Mapping):
            data = {}

        node_kind = str(data.get("type") or (execution.node_type if execution else "") or "unknown")
        display_name = str(data.get("title") or (execution.title if execution else node_id))
        node_status = _node_status_for(execution)

        declarations = self._resolve_declared_outputs(
            tenant_id=tenant_id,
            app_id=app_id,
            workflow_id=workflow_id,
            node_id=node_id,
            raw_node=raw_node,
            execution=execution,
        )

        outputs_dict = _decode_json_blob(execution.outputs) if execution else None
        metadata_dict = _decode_json_blob(execution.execution_metadata) if execution else None
        type_check_by_name = _type_check_by_name(metadata_dict)
        output_check_by_name = _output_check_by_name(metadata_dict)
        retried = _retried_attempt_count(metadata_dict)

        output_views: list[NodeOutputView] = []
        for declaration in declarations:
            output_views.append(
                self._build_output_view(
                    tenant_id=tenant_id,
                    declaration=declaration,
                    node_status=node_status,
                    outputs_dict=outputs_dict,
                    type_check_by_name=type_check_by_name,
                    output_check_by_name=output_check_by_name,
                    retried=retried,
                )
            )

        return NodeOutputsView(
            node_id=node_id,
            node_kind=node_kind,
            node_display_name=display_name,
            node_status=node_status,
            node_started_at=execution.created_at if execution else None,
            node_completed_at=execution.finished_at if execution else None,
            outputs=output_views,
        )

    def _build_output_view(
        self,
        *,
        tenant_id: str,
        declaration: OutputDeclaration,
        node_status: NodeStatus,
        outputs_dict: Mapping[str, Any] | None,
        type_check_by_name: Mapping[str, Mapping[str, Any]],
        output_check_by_name: Mapping[str, Mapping[str, Any]],
        retried: int,
    ) -> NodeOutputView:
        name = declaration.name
        declared_type = declaration.declared_type

        if node_status == NodeStatus.IDLE:
            return NodeOutputView(
                name=name,
                type=declared_type,
                status=NodeOutputStatus.PENDING,
                retried=retried,
            )
        if node_status == NodeStatus.RUNNING:
            return NodeOutputView(
                name=name,
                type=declared_type,
                status=NodeOutputStatus.RUNNING,
                retried=retried,
            )
        if node_status == NodeStatus.FAILED:
            return NodeOutputView(
                name=name,
                type=declared_type,
                status=NodeOutputStatus.FAILED,
                retried=retried,
            )

        # ── node succeeded ────────────────────────────────────────────
        type_check_result = type_check_by_name.get(name)
        output_check_result = output_check_by_name.get(name)
        type_check_view = self._coerce_check_view(type_check_result)
        output_check_view = self._coerce_check_view(output_check_result)

        # type check loses first; output check next; otherwise ready.
        status: NodeOutputStatus
        if type_check_result and not _is_passing(type_check_result):
            status = NodeOutputStatus.TYPE_CHECK_FAILED
        elif output_check_result and not _is_passing(output_check_result):
            status = NodeOutputStatus.OUTPUT_CHECK_FAILED
        elif outputs_dict is not None and name not in outputs_dict:
            status = NodeOutputStatus.NOT_PRODUCED
        else:
            status = NodeOutputStatus.READY

        value_preview = (
            self._value(outputs_dict.get(name), compact=True, tenant_id=tenant_id, declaration=declaration)
            if outputs_dict and name in outputs_dict
            else None
        )

        return NodeOutputView(
            name=name,
            type=declared_type,
            status=status,
            value_preview=value_preview,
            type_check=type_check_view,
            output_check=output_check_view,
            retried=retried,
        )

    @staticmethod
    def _coerce_check_view(result: Mapping[str, Any] | None) -> CheckResultView | None:
        if not result:
            return None
        # type_check rows use ``status``; output_check rows use ``status`` too —
        # both record per-output state. We treat ``status == "ready"``/"passed"
        # as passing and everything else as failing, so the view stays
        # stable regardless of which producer wrote the metadata.
        return CheckResultView(passed=_is_passing(result), reason=result.get("reason"))

    # ── Declared-output resolution ────────────────────────────────────────

    def _resolve_declared_outputs(
        self,
        *,
        tenant_id: str,
        app_id: str,
        workflow_id: str,
        node_id: str,
        raw_node: Mapping[str, Any],
        execution: NodeOutputRecord | None,
    ) -> list[OutputDeclaration]:
        if _is_agent_v2_node(raw_node):
            declarations = self._declarations(tenant_id, app_id, workflow_id, node_id)
            if declarations is not None:
                return declarations

        return self._infer_outputs_from_payload(execution=execution)

    @staticmethod
    def _infer_outputs_from_payload(*, execution: NodeOutputRecord | None) -> list[OutputDeclaration]:
        if execution is None:
            return []
        outputs = _decode_json_blob(execution.outputs)
        if not outputs:
            return []
        return [
            OutputDeclaration(name=name, declared_type=None, array_item_type=None, inferred=True) for name in outputs
        ]


def _is_passing(result: Mapping[str, Any]) -> bool:
    """A check-result row is "passing" when its ``status`` is the ready/passed
    sentinel emitted by the type-checker / output-check executor."""
    status = result.get("status")
    return status in {"ready", "passed", "not_produced"}
