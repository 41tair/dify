"""Console publication, version history and conversion on an admitted App."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from enums import WorkflowKind
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import DraftChangedError
from services.workflow.draft import WorkflowDraftService
from services.workflow.draft_contracts import CommittedDraft, DraftReceipt, WorkflowSnapshot
from services.workflow.publication_contracts import (
    ConvertedApp,
    ConvertedVersion,
    PublishedVersion,
    PublishReceipt,
    PublishVersion,
    WorkflowAuthorMismatchError,
    WorkflowPage,
    WorkflowPublishEntitlement,
)

# Allow a transient edit without looping on external preflight when the draft keeps changing.
_MAX_PUBLISH_ATTEMPTS = 3


class PublicationStore(Protocol):
    def active(self, app: AppRequestContext) -> WorkflowSnapshot | None:
        """Return the active version or None without retaining a transaction."""
        ...

    def page(
        self, app: AppRequestContext, page: int, limit: int, user_id: str | None, named_only: bool
    ) -> WorkflowPage:
        """Read one owner-scoped page in editor order, including the draft when published."""
        ...

    def active_kind(self, app: AppRequestContext) -> WorkflowKind:
        """Resolve the implicit publication kind before looking up billing policy."""
        ...

    def publish(
        self,
        app: AppRequestContext,
        account_id: str,
        command: PublishVersion,
        kind: WorkflowKind,
        entitlement: WorkflowPublishEntitlement | None,
    ) -> PublishedVersion | None:
        """Activate a validated version atomically. A changed draft or kind returns None for fresh preflight."""
        ...

    def convert_kind(self, app: AppRequestContext, account_id: str, target: WorkflowKind) -> ConvertedVersion:
        """Convert the active version and its dependent records in one transaction."""
        ...

    def convert_app(self, app: AppRequestContext, account_id: str, options: dict[str, str]) -> str:
        """Commit a converted App and inherit its WebApp access before returning its ID."""
        ...

    def restore(self, app: AppRequestContext, account_id: str, workflow_id: str) -> CommittedDraft:
        """Restore a locked published snapshot and its bindings, returning committed effects."""
        ...

    def update(
        self, app: AppRequestContext, account_id: str, workflow_id: str, fields: dict[str, str]
    ) -> WorkflowSnapshot:
        """Write editable metadata on a scoped version or raise WorkflowNotFoundError."""
        ...

    def delete(self, app: AppRequestContext, workflow_id: str) -> list[str]:
        """Delete only unused published versions. Return inline Agent candidates after commit."""
        ...


@dataclass(frozen=True, slots=True)
class WorkflowPublicationService:
    store: PublicationStore
    drafts: WorkflowDraftService
    authorize: Callable[[str, bool], WorkflowPublishEntitlement | None]
    require_evaluation: Callable[[str], None]
    warning: Callable[[str], str | None]
    permissions: Callable[[RequestContext, str], list[str]]

    def active(self, app: AppRequestContext) -> WorkflowSnapshot | None:
        """Return the admitted App's published workflow, if any."""
        return self.store.active(app)

    def page(
        self, app: AppRequestContext, account_id: str, *, page: int, limit: int, user_id: str | None, named_only: bool
    ) -> WorkflowPage:
        """Allow the requesting editor to filter only by their own identity."""
        if user_id and user_id != account_id:
            raise WorkflowAuthorMismatchError()
        return self.store.page(app, page, limit, user_id, named_only)

    def publish(self, app: AppRequestContext, account_id: str, command: PublishVersion) -> PublishReceipt:
        """Preserve evaluator kind on ordinary publishes and compute advisory warnings only after commit."""
        for _ in range(_MAX_PUBLISH_ATTEMPTS):
            kind = WorkflowKind.EVALUATION if command.evaluation else self.store.active_kind(app)
            entitlement = self.authorize(app.tenant_id, kind == WorkflowKind.EVALUATION)
            published = self.store.publish(app, account_id, command, kind, entitlement)
            if published is not None:
                break
        else:
            raise DraftChangedError()
        warning = None if command.evaluation else self.warning(published.graph)
        return PublishReceipt(published.created_at, warning)

    def convert_kind(self, app: AppRequestContext, account_id: str, target: WorkflowKind) -> ConvertedVersion:
        """Require entitlement for either direction, even when the published kind already matches."""
        if target not in {WorkflowKind.STANDARD, WorkflowKind.EVALUATION}:
            raise ValueError("target_kind must be either 'standard' or 'evaluation'")
        self.require_evaluation(app.tenant_id)
        return self.store.convert_kind(app, account_id, target)

    def convert_app(self, app: AppRequestContext, context: RequestContext, options: dict[str, str]) -> ConvertedApp:
        """Resolve permissions on the newly committed App only after access inheritance succeeds."""
        new_id = self.store.convert_app(app, context.account_id, options)
        return ConvertedApp(new_id, self.permissions(context, new_id))

    def restore(self, app: AppRequestContext, account_id: str, workflow_id: str) -> DraftReceipt:
        """Commit before orphan retirement and the standard draft notification."""
        saved = self.store.restore(app, account_id, workflow_id)
        return self.drafts.finish_sync(app, account_id, saved)

    def update(
        self, app: AppRequestContext, account_id: str, workflow_id: str, fields: dict[str, str]
    ) -> WorkflowSnapshot:
        """Apply the supplied non-null name and comment fields to this App's version."""
        return self.store.update(app, account_id, workflow_id, fields)

    def delete(self, app: AppRequestContext, account_id: str, workflow_id: str) -> None:
        """Retire orphaned agents only after a successful deletion commit."""
        candidates = self.store.delete(app, workflow_id)
        self.drafts.retire_agents(tenant_id=app.tenant_id, agent_ids=candidates, account_id=account_id)
