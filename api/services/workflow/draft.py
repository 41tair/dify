"""Console draft editing on an admitted App, independent of HTTP and transaction implementations."""

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

from machinery.context import AppRequestContext
from services.errors.app import WorkflowHashNotEqualError
from services.workflow.draft_contracts import (
    CommittedDraft,
    DraftChanges,
    DraftReceipt,
    DraftSync,
    EmptyDraftError,
)
from services.workflow.version_contracts import EditorVersion


class DraftStore(Protocol):
    def read(self, app: AppRequestContext) -> EditorVersion | None:
        """Project only this tenant's App draft and close the read session."""
        ...

    def exists(self, app: AppRequestContext) -> bool:
        """End the existence check before waiting for the creation lease."""
        ...

    def save(self, app: AppRequestContext, account_id: str, changes: DraftChanges) -> CommittedDraft:
        """Lock and recheck the draft, then atomically persist graph, variables and Agent bindings."""
        ...

    def update_features(self, app: AppRequestContext, account_id: str, features: dict[str, Any]) -> None:
        """Update only the locked draft's features and editor metadata."""
        ...


class RetireAgents(Protocol):
    def __call__(self, *, tenant_id: str, agent_ids: Iterable[str], account_id: str) -> None:
        """Retire only agents that remain unowned after commit."""
        ...


@dataclass(frozen=True, slots=True)
class WorkflowDraftService:
    store: DraftStore
    prepare: Callable[[AppRequestContext, str, DraftSync], DraftChanges]
    creation_lease: Callable[[AppRequestContext], AbstractContextManager[None]]
    retire_agents: RetireAgents

    def read(self, app: AppRequestContext) -> EditorVersion | None:
        """Return the editor projection for the admitted app, or None when it has no draft."""
        return self.store.read(app)

    def sync(self, app: AppRequestContext, account_id: str, command: DraftSync) -> DraftReceipt:
        """Validate and authorize before locking. Notify only after a successful commit and lease release."""
        if command.graph.get("nodes") == [] and command.graph.get("edges") == [] and not command.force:
            raise EmptyDraftError("Saving an empty workflow requires force=true.")

        changes = self.prepare(app, account_id, command)
        initializing = changes.unique_hash is None
        if initializing and self.store.exists(app):
            raise WorkflowHashNotEqualError()

        with self.creation_lease(app) if initializing else nullcontext():
            saved = self.store.save(app, account_id, changes)

        return self.finish_sync(app, account_id, saved)

    def finish_sync(self, app: AppRequestContext, account_id: str, saved: CommittedDraft) -> DraftReceipt:
        """After a committed save or restore, retire orphaned Agents before notifying draft consumers."""
        self.retire_agents(tenant_id=app.tenant_id, agent_ids=saved.retirement_candidates, account_id=account_id)
        saved.notify()
        return saved.receipt

    def update_features(self, app: AppRequestContext, account_id: str, features: dict[str, Any]) -> None:
        """Persist an independent feature edit without issuing a graph-sync notification."""
        self.store.update_features(app, account_id, features)
