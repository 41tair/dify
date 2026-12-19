"""Scoped workflow run and node records shared by history, event replay and release checks.

A snapshot preserves the persisted creator and run graph. Consumers authorize the original
owner before replay and never substitute the current draft or request identity.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, NamedTuple, Protocol, TypedDict

from pydantic import BaseModel, ConfigDict

from enums.creator import CreatorUserRole
from enums.invocation import WorkflowRunTriggeredFrom
from graphon.enums import WorkflowExecutionStatus, WorkflowNodeExecutionMetadataKey, WorkflowNodeExecutionStatus
from machinery.context import AppRequestContext


class WorkflowRunListArgs(TypedDict, total=False):
    """Expected shape of the args dict passed to workflow run pagination methods."""

    limit: int
    last_id: str
    status: str


@dataclass(frozen=True, slots=True)
class WorkflowRunPausedNode:
    node_id: str
    node_title: str
    form_id: str
    form_version: Literal["1", "2"]
    form_token: str | None
    backstage_input_url: str | None = None


@dataclass(frozen=True, slots=True)
class WorkflowRunPauseDetails:
    paused_at: datetime | None
    paused_nodes: tuple[WorkflowRunPausedNode, ...]


class SentExternalCancellation(NamedTuple):
    invocation_id: str
    external_task_id: str | None
    cancellation_state: str


class WorkflowNodeExecutionTrace(BaseModel):
    """Read model preserving node-execution identity for terminal and virtual retry traces."""

    id: str
    tenant_id: str
    app_id: str
    workflow_id: str
    triggered_from: str
    workflow_run_id: str | None = None
    index: int | None = None
    predecessor_node_id: str | None = None
    node_execution_id: str | None = None
    node_id: str | None = None
    node_type: str | None = None
    title: str | None = None
    inputs: Mapping[str, Any] | None = None
    process_data: Mapping[str, Any] | None = None
    outputs: Mapping[str, Any] | None = None
    status: str | None = None
    error: str | None = None
    elapsed_time: float | None = None
    execution_metadata: Mapping[str, Any] | None = None
    extras: Any = None
    created_at: int | None = None
    created_by_role: str | None = None
    created_by: str
    created_by_account: Any = None
    created_by_end_user: Any = None
    finished_at: int | None = None
    inputs_truncated: bool = False
    outputs_truncated: bool = False
    process_data_truncated: bool = False
    retry_index: int | None = None

    model_config = ConfigDict(arbitrary_types_allowed=True)


class WorkflowNodeExecutionSnapshotRow(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def node_execution_id(self) -> str | None: ...
    @property
    def node_id(self) -> str: ...
    @property
    def node_type(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def index(self) -> int: ...
    @property
    def status(self) -> WorkflowNodeExecutionStatus: ...
    @property
    def elapsed_time(self) -> float | None: ...
    @property
    def created_at(self) -> datetime: ...
    @property
    def finished_at(self) -> datetime | None: ...
    @property
    def execution_metadata(self) -> str | None: ...


@dataclass(frozen=True)
class WorkflowNodeExecutionSnapshot:
    """
    Minimal snapshot of workflow node execution for stream recovery.

    Only includes fields required by snapshot events.
    """

    execution_id: str  # Unique execution identifier (node_execution_id or row id).
    node_id: str  # Workflow graph node id.
    node_type: str  # Workflow graph node type (e.g. "human-input").
    title: str  # Human-friendly node title.
    index: int  # Execution order index within the workflow run.
    status: str  # Execution status (running/succeeded/failed/paused).
    elapsed_time: float  # Execution elapsed time in seconds.
    created_at: datetime  # Execution created timestamp.
    finished_at: datetime | None  # Execution finished timestamp.
    iteration_id: str | None = None  # Iteration id from execution metadata, if any.
    loop_id: str | None = None  # Loop id from execution metadata, if any.

    @classmethod
    def from_execution(cls, row: WorkflowNodeExecutionSnapshotRow) -> WorkflowNodeExecutionSnapshot:
        metadata: dict[str, object] = {}
        if row.execution_metadata:
            try:
                parsed_metadata = json.loads(row.execution_metadata)
                if isinstance(parsed_metadata, dict):
                    metadata = parsed_metadata
            except json.JSONDecodeError:
                metadata = {}
        iteration_id = metadata.get(WorkflowNodeExecutionMetadataKey.ITERATION_ID.value)
        loop_id = metadata.get(WorkflowNodeExecutionMetadataKey.LOOP_ID.value)
        elapsed_time = row.elapsed_time
        if elapsed_time is None:
            elapsed_time = (row.finished_at - row.created_at).total_seconds() if row.finished_at else 0.0
        return cls(
            execution_id=row.node_execution_id or row.id,
            node_id=row.node_id,
            node_type=row.node_type,
            title=row.title,
            index=row.index,
            status=row.status,
            elapsed_time=float(elapsed_time),
            created_at=row.created_at,
            finished_at=row.finished_at,
            iteration_id=str(iteration_id) if iteration_id else None,
            loop_id=str(loop_id) if loop_id else None,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowRunSnapshot:
    """Persisted identity and JSON values. Lists never have to decode unused or malformed legacy payloads."""

    id: str
    tenant_id: str
    app_id: str
    workflow_id: str
    type: str
    created_by_role: CreatorUserRole
    created_by: str
    status: WorkflowExecutionStatus
    created_at: datetime
    version: str
    triggered_from: WorkflowRunTriggeredFrom
    task_id: str | None
    graph: str | None
    inputs: str | None
    outputs: str | None
    error: str | None
    elapsed_time: float
    total_tokens: int
    total_steps: int | None
    finished_at: datetime | None
    exceptions_count: int | None
    retry_index: int | None = None
    created_by_account: Mapping[str, Any] | None = None
    created_by_end_user: Mapping[str, Any] | None = None
    message_id: str | None = None
    conversation_id: str | None = None

    @property
    def graph_dict(self) -> Mapping[str, Any]:
        """Decode the executed graph on demand, preserving the empty graph default."""
        return json.loads(self.graph) if self.graph else {}

    @property
    def inputs_dict(self) -> Mapping[str, Any]:
        """Decode the persisted inputs when a detail or replay consumer asks for them."""
        return json.loads(self.inputs) if self.inputs else {}

    @property
    def outputs_dict(self) -> Mapping[str, Any]:
        """Decode the persisted outputs, defaulting an absent value to an empty object."""
        return json.loads(self.outputs) if self.outputs else {}


@dataclass(frozen=True, slots=True)
class RunPage:
    data: tuple[WorkflowRunSnapshot, ...]
    limit: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class NodeOutputRecord:
    """Inline payloads from one visible node execution, before inspector validation."""

    node_id: str
    node_type: str
    title: str
    index: int
    status: WorkflowNodeExecutionStatus
    outputs: str | None
    execution_metadata: str | None
    created_at: datetime
    finished_at: datetime | None


class RunReader(Protocol):
    """Only a tenant and app match may yield a run, regardless of its trigger or creator."""

    def run(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None: ...

    def replay_nodes(self, run: WorkflowRunSnapshot) -> Sequence[WorkflowNodeExecutionSnapshot]: ...


class RunHistory(Protocol):
    def detail(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None: ...
    def run(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None: ...
    def page(
        self,
        scope: AppRequestContext,
        *,
        triggered_from: WorkflowRunTriggeredFrom,
        limit: int,
        last_id: str | None,
        status: str | None,
        with_messages: bool,
    ) -> RunPage: ...
    def counts(
        self,
        scope: AppRequestContext,
        *,
        triggered_from: WorkflowRunTriggeredFrom,
        status: str | None,
        time_range: str | None,
    ) -> dict[str, int]: ...
    def traces(
        self, scope: AppRequestContext, run_id: str, *, parent_id: str | None
    ) -> list[WorkflowNodeExecutionTrace]: ...
    def cancellations(self, scope: AppRequestContext, run_id: str) -> Mapping[str, SentExternalCancellation]: ...
    def pause(self, workspace_id: str, run_id: str) -> WorkflowRunPauseDetails | None: ...


class OutputReader(Protocol):
    def run(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None: ...
    def outputs(self, scope: AppRequestContext, run_id: str) -> Sequence[NodeOutputRecord]: ...
