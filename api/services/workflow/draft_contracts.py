"""Plain input, edit policy and snapshots shared by workflow draft adapters."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from graphon.variables import VariableBase
from services.errors.app import WorkflowHashNotEqualError


class EmptyDraftError(ValueError):
    """An autosave would clear the entire graph without explicit confirmation."""


@dataclass(frozen=True, slots=True, kw_only=True)
class DraftSync:
    graph: dict[str, Any]
    features: dict[str, Any]
    unique_hash: str | None
    force: bool
    graph_only: bool
    conversation_variables: Sequence[dict[str, Any]]
    environment_variable_upserts: Sequence[dict[str, Any]] | None
    deleted_environment_variable_ids: Sequence[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class DraftChanges:
    """Validated variables and save policy shared with transactional DSL imports and snippet saves."""

    graph: dict[str, Any]
    features: dict[str, Any]
    unique_hash: str | None
    graph_only: bool
    conversation_variables: Sequence[VariableBase]
    environment_variable_upserts: Sequence[VariableBase] | None
    deleted_environment_variable_ids: Sequence[str]
    environment_variables: Sequence[VariableBase] = ()
    preserve_environment_variables: bool = True
    serialize_creation: bool = True

    def check_revision(self, current_hash: str | None) -> None:
        """Compare against the locked revision. Serialized updates cannot recreate a missing draft."""
        if (current_hash is not None or self.serialize_creation) and self.unique_hash != current_hash:
            raise WorkflowHashNotEqualError()


@dataclass(frozen=True, slots=True)
class DraftReceipt:
    unique_hash: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CommittedDraft:
    receipt: DraftReceipt
    retirement_candidates: set[str]
    notify: Callable[[], None]
