"""Workflow inspection values shared by import, release and graph comparison."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from pydantic import BaseModel, Field

from graphon.enums import BuiltinNodeTypes

CONTAINER_NODE_TYPES: Final = frozenset({BuiltinNodeTypes.ITERATION, BuiltinNodeTypes.LOOP})


class IssueSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class IssueCode(StrEnum):
    GRAPH_INVALID = "graph_invalid"
    MODE_INCOMPATIBLE = "mode_incompatible"
    UNKNOWN_NODE_TYPE = "unknown_node_type"
    NODE_DATA_INVALID = "node_data_invalid"
    EDGE_ENDPOINT_MISSING = "edge_endpoint_missing"
    BRANCH_HANDLE_INVALID = "branch_handle_invalid"
    REFERENCE_MISSING = "reference_missing"
    CONTAINER_START_MISSING = "container_start_missing"
    OUTPUT_NAME_DUPLICATE = "output_name_duplicate"
    BRANCH_UNCONNECTED = "branch_unconnected"
    RESOURCE_UNAVAILABLE = "resource_unavailable"

    @property
    def severity(self) -> IssueSeverity:
        return IssueSeverity.WARNING if self in _WARNING_CODES else IssueSeverity.ERROR


_WARNING_CODES: Final = frozenset({IssueCode.BRANCH_UNCONNECTED, IssueCode.RESOURCE_UNAVAILABLE})


@dataclass(frozen=True)
class GraphIssue:
    code: IssueCode
    message: str
    node_id: str | None = None
    loc: tuple[str | int, ...] = field(default_factory=tuple)
    subject: tuple[str, ...] = field(default_factory=tuple, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class DslRevision:
    """Overwrite guard and redacted identifiers derived from one draft."""

    token: str
    secret_ids: frozenset[str]


@dataclass(frozen=True)
class WorkflowSnapshot:
    graph: Mapping[str, Any]
    features: Mapping[str, Any]
    environment_variable_names: frozenset[str]


class NodeChange(BaseModel):
    id: str
    type: str
    title: str
    fields: list[str]


class WorkflowDiff(BaseModel):
    published: bool = Field(description="false when the app was never published; then everything counts as added")
    nodes_added: list[NodeChange]
    nodes_removed: list[NodeChange]
    nodes_changed: list[NodeChange]
    edges_added: list[str]
    edges_removed: list[str]
    features_changed: bool
    env_added: list[str]
    env_removed: list[str]
