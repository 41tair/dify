"""Persistence contracts for the Workflow and Snippet Composer."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import NamedTuple, Protocol, TypedDict

from models.agent_config_entities import AgentSoulConfig, WorkflowNodeJobConfig
from services.agent.app_composer_store import AgentComposerDatasetLabel, AgentComposerIdentity, AgentComposerSnapshot
from services.entities.agent_entities import ComposerSavePayload
from services.entities.app_entities import AppCreationSettings, CreateAppParams


class WorkflowComposerTargetKind(StrEnum):
    """Select the workspace-scoped owner lookup for the target ID."""

    WORKFLOW = "workflow"
    SNIPPET = "snippet"


class WorkflowComposerTarget(NamedTuple):
    kind: WorkflowComposerTargetKind
    id: str


class WorkflowComposerAppMissingError(Exception):
    """No eligible Console App exists for the requested workspace."""


class WorkflowComposerSnippetMissingError(Exception):
    """No snippet exists for the requested workspace."""


class WorkflowComposerCopyRejectedError(Exception):
    """The draft binding or roster source is ineligible for an inline copy."""


class WorkflowComposerBindingChangedError(Exception):
    """The binding or publication target changed before the prepared save could commit."""


class WorkflowComposerRosterNameConflictError(Exception):
    """The workspace already has a roster Agent with the requested name."""


class WorkflowComposerSourceSnapshotChangedError(Exception):
    """The caller selected a snapshot that is no longer active for the roster source."""


class WorkflowAgentReference(TypedDict):
    app_id: str
    workflow_id: str
    node_id: str


class WorkflowAgentImpact(TypedDict):
    current_snapshot_id: str | None
    workflow_node_count: int
    bindings: list[WorkflowAgentReference]


@dataclass(frozen=True, slots=True)
class WorkflowComposerBinding:
    id: str
    binding_type: str
    agent_id: str | None
    current_snapshot_id: str | None
    workflow_id: str
    node_id: str


@dataclass(frozen=True, slots=True)
class WorkflowComposerState:
    app_id: str
    workflow_id: str
    node_id: str
    agent_soul: dict[str, object]
    node_job: dict[str, object]
    effective_declared_outputs: list[dict[str, object]]
    agent: AgentComposerIdentity | None = None
    active_config_snapshot: AgentComposerSnapshot | None = None
    binding: WorkflowComposerBinding | None = None
    locked: bool = False
    impact_summary: WorkflowAgentImpact | None = None
    backing_app_id: str | None = None
    debug_conversation_id: str | None = None
    debug_conversation_message_count: int = 0


@dataclass(frozen=True, slots=True)
class WorkflowComposerCandidateSource:
    """Detach the current draft graph, jobs, editor variables, and Soul metadata."""

    graph: Mapping[str, object] = field(default_factory=dict)
    node_job: WorkflowNodeJobConfig | None = None
    agent_soul: AgentSoulConfig | None = None
    upstream_jobs: Mapping[str, WorkflowNodeJobConfig] = field(default_factory=dict)
    draft_variables: Mapping[str, list[tuple[str, str | None]]] = field(default_factory=dict)
    system_variables: list[tuple[str, str | None]] = field(default_factory=list)
    datasets: Mapping[str, AgentComposerDatasetLabel] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkflowComposerRosterSource:
    """The draft and optional binding selected for a roster save, with its effective creation values."""

    workflow_id: str
    binding: WorkflowComposerBinding | None
    params: CreateAppParams
    soul: AgentSoulConfig


@dataclass(frozen=True, slots=True)
class WorkflowComposerCreatedApp:
    app_id: str
    agent_id: str


@dataclass(frozen=True, slots=True)
class WorkflowComposerRosterSaved:
    state: WorkflowComposerState
    created_app: WorkflowComposerCreatedApp
    displaced_inline_agent_id: str | None


class WorkflowComposerStore(Protocol):
    """Resolve tenant-owned targets and return detached Composer state."""

    def get(
        self,
        *,
        tenant_id: str,
        target: WorkflowComposerTarget,
        node_id: str,
        account_id: str,
        snapshot_id: str | None,
    ) -> WorkflowComposerState:
        """Load an owned draft node and commit any first-time editor conversation initialization."""
        ...

    def copy_from_roster(
        self,
        *,
        tenant_id: str,
        target: WorkflowComposerTarget,
        node_id: str,
        account_id: str,
        source_agent_id: str,
        source_snapshot_id: str | None,
        idempotency_key: str | None,
    ) -> WorkflowComposerState:
        """Copy the bound active roster Agent's callable snapshot and Skills into an inline Agent.

        A supplied snapshot must match the active version. An already-inline node
        with a retry key returns its current state and ensures the editor's Build
        conversation exists. The binding and related writes commit together.
        """
        ...

    def impact(self, *, tenant_id: str, target: WorkflowComposerTarget, snapshot_id: str | None) -> WorkflowAgentImpact:
        """Return the selected snapshot's tenant-scoped references after admitting the target."""
        ...

    def require_target(self, *, tenant_id: str, target: WorkflowComposerTarget) -> None:
        """Reject a missing or ineligible App or Snippet without requiring a draft."""
        ...

    def missing_composer_datasets(self, *, tenant_id: str, dataset_ids: list[str]) -> list[str]:
        """Return malformed and unavailable dataset IDs in the request order."""
        ...

    def candidate_source(
        self, *, tenant_id: str, target: WorkflowComposerTarget, node_id: str, account_id: str
    ) -> WorkflowComposerCandidateSource:
        """Return detached metadata for an owned target, or empty data when its draft is absent."""
        ...

    def save_node_job(
        self,
        *,
        tenant_id: str,
        target: WorkflowComposerTarget,
        node_id: str,
        account_id: str,
        payload: ComposerSavePayload,
    ) -> WorkflowComposerState:
        """Recheck ownership and atomically persist the authorized job and graph."""
        ...

    def version_publication_app_id(
        self, *, tenant_id: str, target: WorkflowComposerTarget, node_id: str, payload: ComposerSavePayload
    ) -> str | None:
        """Validate the selected version and return its roster binding target, if applicable."""
        ...

    def save_version(
        self,
        *,
        tenant_id: str,
        target: WorkflowComposerTarget,
        node_id: str,
        account_id: str,
        payload: ComposerSavePayload,
        expected_publication_app_id: str | None,
    ) -> WorkflowComposerState:
        """Recheck the publication scope and commit the version, bindings, Skills, and graph together."""
        ...

    def roster_save_source(
        self, *, tenant_id: str, target: WorkflowComposerTarget, node_id: str, payload: ComposerSavePayload
    ) -> WorkflowComposerRosterSource:
        """Resolve the owned draft and prepare the effective identity and Soul for roster creation."""
        ...

    def save_roster(
        self,
        *,
        tenant_id: str,
        target: WorkflowComposerTarget,
        node_id: str,
        account_id: str,
        payload: ComposerSavePayload,
        source: WorkflowComposerRosterSource,
        settings: AppCreationSettings,
        default_model: tuple[str, str] | None,
    ) -> WorkflowComposerRosterSaved:
        """Commit roster creation and node replacement together after rechecking the prepared source."""
        ...
