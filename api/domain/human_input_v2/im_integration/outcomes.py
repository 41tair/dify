"""Outcomes of IM synchronization, lock acquisition and conditional reconciliation."""

from dataclasses import dataclass
from enum import StrEnum

from pydantic import NaiveDatetime

from domain.human_input_v2.values import (
    ContactId,
    IMIdentityId,
    IMSyncRunId,
)

from .sync_reconciliation import ReconciliationReasonCode
from .sync_records import (
    IMSyncRun,
    StaleRevision,
)


class ActiveRunDecisionKind(StrEnum):
    """Outcome of Channel-locked sync run creation."""

    # No active run existed and a new revision-bound synchronization run was committed.
    CREATED = "created"

    # An active run already exists, so the repository returns it instead of creating a duplicate.
    EXISTING_ACTIVE = "existing_active"

    # The captured Channel revision is no longer current and no new run may be created from it.
    STALE_REVISION = "stale_revision"


@dataclass(frozen=True, slots=True)
class ActiveRunDecision:
    """New or existing active run, or a stable stale-revision rejection."""

    kind: ActiveRunDecisionKind
    run: IMSyncRun | None
    stale_revision: StaleRevision | None = None


class ApplyReconciliationStatus(StrEnum):
    """Stable outcome of one idempotent revision-guarded apply."""

    # The plan was applied to current state and its append-only result facts were committed.
    APPLIED = "applied"

    # This completed run was applied earlier; persisted facts are returned for idempotent replay.
    ALREADY_APPLIED = "already_applied"

    # Channel configuration changed after capture, so the plan cannot mutate current state.
    STALE_REVISION = "stale_revision"

    LOCK_UNAVAILABLE = "lock_unavailable"
    LOCK_LOST = "lock_lost"
    PRECONDITION_FAILED = "precondition_failed"
    DIRECTORY_READ_FAILED = "directory_read_failed"
    PLAN_BLOCKED = "plan_blocked"
    UNEXPECTED_APPLY_FAILURE = "unexpected_apply_failure"


@dataclass(frozen=True, slots=True)
class ResolvedReconciliationWarning:
    warning_key: str
    reason: ReconciliationReasonCode
    identity_ids: tuple[IMIdentityId, ...]
    contact_ids: tuple[ContactId, ...]


@dataclass(frozen=True, slots=True)
class ApplyReconciliationResult:
    """Transport-neutral persisted outcome of one conditional plan apply."""

    status: ApplyReconciliationStatus
    sync_run_id: IMSyncRunId
    committed_at: NaiveDatetime | None
    result_count: int
    change_count: int
    warnings: tuple[ResolvedReconciliationWarning, ...]


__all__ = [
    "ActiveRunDecision",
    "ActiveRunDecisionKind",
    "ApplyReconciliationResult",
    "ApplyReconciliationStatus",
    "ResolvedReconciliationWarning",
]
