"""Version selection, restoration and draft release policy for admitted workflow apps."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from graphon.enums import WorkflowExecutionStatus
from machinery.context import AppRequestContext
from services.workflow.graph_contracts import WorkflowDiff, WorkflowSnapshot
from services.workflow.version_contracts import (
    DraftMissingError,
    DraftTest,
    EditorVersion,
    ReleaseCheck,
    ReleaseInputs,
    RestoredDraft,
    RevisionKind,
    VersionAuthorForbiddenError,
    VersionQuery,
    VersionSummary,
)


class VersionQueries(Protocol):
    def published(self, app: AppRequestContext) -> EditorVersion | None:
        """Read the admitted app's active version, if published."""
        ...

    def editor_history(self, app: AppRequestContext, query: VersionQuery) -> tuple[Sequence[EditorVersion], bool]:
        """Read one masked editor page, including the draft first."""
        ...

    def published_history(self, app: AppRequestContext, query: VersionQuery) -> tuple[Sequence[VersionSummary], bool]:
        """Read only published summaries and mark the active version."""
        ...


@dataclass(frozen=True, slots=True)
class WorkflowVersions:
    queries: VersionQueries
    restore: Callable[[AppRequestContext, str, str, RevisionKind], RestoredDraft]
    inspect_draft: Callable[[AppRequestContext], ReleaseInputs | None]
    latest_test: Callable[[AppRequestContext], DraftTest | None]
    same_graph: Callable[[Mapping[str, Any], Mapping[str, Any]], bool]
    compare: Callable[[WorkflowSnapshot | None, WorkflowSnapshot], WorkflowDiff]

    def editor_history(
        self, app: AppRequestContext, account_id: str, query: VersionQuery
    ) -> tuple[Sequence[EditorVersion], bool]:
        """Accept an omitted, empty or self filter. Reject another author before reading history."""
        if query.user_id and query.user_id != account_id:
            raise VersionAuthorForbiddenError()
        return self.queries.editor_history(app, query)

    def check_release(self, app: AppRequestContext) -> ReleaseCheck:
        """Check the latest debugging run by any user. A save after it started invalidates even an identical graph."""
        inputs = self.inspect_draft(app)
        if inputs is None:
            raise DraftMissingError()
        last = self.latest_test(app)
        tested = (
            last is not None
            and last.status == WorkflowExecutionStatus.SUCCEEDED
            and self.same_graph(last.graph, inputs.draft.graph)
            and inputs.updated_at <= last.created_at
        )
        return ReleaseCheck(
            mode=inputs.mode,
            enable_api=inputs.enable_api,
            enable_site=inputs.enable_site,
            issues=inputs.issues,
            tested=tested,
            changes=self.compare(inputs.published, inputs.draft),
        )
