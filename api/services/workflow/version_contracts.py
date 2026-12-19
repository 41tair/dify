"""Detached version projections. Only the editor reads full graphs and masked variables."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from enums.app import AppMode
from graphon.enums import WorkflowExecutionStatus
from graphon.variables import VariableBase
from services.workflow.graph_contracts import GraphIssue, WorkflowDiff, WorkflowSnapshot


class VersionAuthorForbiddenError(Exception):
    """An editor may filter history only by their own account."""


class DraftMissingError(Exception):
    """The admitted app has no draft to inspect."""


@dataclass(frozen=True, slots=True)
class VersionQuery:
    page: int
    limit: int
    named_only: bool
    user_id: str | None = None


@dataclass(frozen=True, slots=True)
class VersionSummary:
    id: str
    marked_name: str
    marked_comment: str
    created_by: str
    created_at: datetime
    current: bool


@dataclass(frozen=True, slots=True)
class VersionAuthor:
    id: str
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class EditorVersion:
    id: str
    graph: Mapping[str, Any]
    features: Mapping[str, Any]
    hash: str
    version: str
    version_number: int | None
    marked_name: str
    marked_comment: str
    created_by: VersionAuthor | None
    created_at: datetime
    updated_by: VersionAuthor | None
    updated_at: datetime
    tool_published: bool
    environment_variables: Sequence[VariableBase]
    conversation_variables: Sequence[VariableBase]
    rag_pipeline_variables: Sequence[Mapping[str, Any]]


class RevisionKind(StrEnum):
    """Editor saves compare graph hashes. DSL imports compare the whole importable draft."""

    GRAPH = "graph"
    DSL = "dsl"


@dataclass(frozen=True, slots=True)
class RestoredDraft:
    id: str
    revision: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DraftTest:
    status: WorkflowExecutionStatus
    graph: Mapping[str, Any]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ReleaseInputs:
    mode: AppMode
    enable_api: bool
    enable_site: bool
    updated_at: datetime
    draft: WorkflowSnapshot
    published: WorkflowSnapshot | None
    issues: Sequence[GraphIssue]


@dataclass(frozen=True, slots=True)
class ReleaseCheck:
    mode: AppMode
    enable_api: bool
    enable_site: bool
    issues: Sequence[GraphIssue]
    tested: bool
    changes: WorkflowDiff

    @property
    def ready(self) -> bool:
        """Require a passing test of this draft and a clean inspection, including warnings."""
        return not self.issues and self.tested
