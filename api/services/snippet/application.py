"""Console snippet use cases. Only workspace-scoped references cross the HTTP boundary."""

from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from enums.app import AppMode
from machinery.context import RequestContext
from services.snippet.policy import validate_snippet_graph_forbidden_nodes
from services.workflow.draft_contracts import DraftReceipt
from services.workflow.run_queries import WorkflowNodeExecutionTrace
from services.workflow.version_contracts import EditorVersion


@dataclass(frozen=True, slots=True)
class SnippetScope:
    context: RequestContext
    id: str

    @property
    def tenant_id(self) -> str:
        """Derive ownership only from admitted workspace state."""
        return self.context.active_workspace_id


@dataclass(frozen=True, slots=True, kw_only=True)
class SnippetQuery:
    page: int
    limit: int
    keyword: str | None
    is_published: bool | None
    creators: list[str] | None
    tag_ids: list[str] | None


@dataclass(frozen=True, slots=True, kw_only=True)
class NewSnippet:
    name: str
    description: str | None
    type: str
    icon_info: dict[str, Any] | None
    input_fields: list[dict[str, Any]] | None
    graph: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class Version:
    workflow: EditorVersion
    input_fields: list[dict[str, Any]]


class MissingDraftError(Exception):
    """Single-node debugging requires an existing draft."""


class InvalidUpdateError(Exception):
    """A rejected metadata write. Errors while reading after commit are not write failures."""


class EmptyUpdateError(Exception):
    """An existing snippet has no metadata fields to change."""


class SnippetCatalog(Protocol):
    def require(self, scope: SnippetScope) -> None: ...
    def page(self, context: RequestContext, query: SnippetQuery) -> tuple[list[dict[str, Any]], int, bool]: ...
    def detail(self, scope: SnippetScope) -> dict[str, Any]: ...
    def create(self, context: RequestContext, command: NewSnippet) -> dict[str, Any]: ...
    def update(self, scope: SnippetScope, changes: dict[str, Any]) -> dict[str, Any]: ...
    def delete(self, scope: SnippetScope) -> tuple[str, ...]: ...
    def increment(self, scope: SnippetScope) -> int: ...


class SnippetVersions(Protocol):
    def version(self, scope: SnippetScope, *, draft: bool) -> Version | None: ...
    def page_versions(self, scope: SnippetScope, *, page: int, limit: int) -> tuple[list[Version], bool]: ...
    def sync(
        self,
        scope: SnippetScope,
        *,
        graph: dict[str, Any],
        unique_hash: str | None,
        input_fields: list[dict[str, Any]] | None,
    ) -> DraftReceipt: ...
    def publish(self, scope: SnippetScope) -> datetime: ...
    def restore(self, scope: SnippetScope, workflow_id: str) -> DraftReceipt: ...
    def update_version(self, scope: SnippetScope, workflow_id: str, changes: dict[str, Any]) -> Version | None: ...
    def delete_version(self, scope: SnippetScope, workflow_id: str) -> None: ...


class SnippetTransfers(Protocol):
    def export(self, scope: SnippetScope, *, include_secret: bool, workflow_id: str | None) -> tuple[str, str]: ...
    def dependencies(self, scope: SnippetScope) -> dict[str, Any]: ...
    def load(
        self,
        context: RequestContext,
        *,
        import_mode: str,
        yaml_content: str | None,
        yaml_url: str | None,
        snippet_id: str | None,
        name: str | None,
        description: str | None,
    ) -> dict[str, Any]: ...
    def confirm(self, context: RequestContext, import_id: str) -> dict[str, Any]: ...


type Stream = Mapping[str, Any] | Generator[str]


class SnippetExecution(Protocol):
    def defaults(self) -> list[dict[str, Any]]: ...
    def run(self, scope: SnippetScope, args: Mapping[str, Any]) -> Stream: ...
    def container(
        self, scope: SnippetScope, node_id: str, *, inputs: dict[str, Any] | None, iteration: bool
    ) -> Stream: ...
    def debug(
        self,
        scope: SnippetScope,
        node_id: str,
        *,
        inputs: dict[str, Any],
        query: str,
        files: list[dict[str, Any]] | None,
    ) -> WorkflowNodeExecutionTrace: ...
    def last(self, scope: SnippetScope, node_id: str) -> WorkflowNodeExecutionTrace | None: ...


class TaskControl(Protocol):
    def stop_workflow_task(
        self, *, tenant_id: str, app_id: str, task_id: str, app_mode: AppMode, owner: None
    ) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SnippetApplication:
    catalog: SnippetCatalog
    versions: SnippetVersions
    transfers: SnippetTransfers
    execution: SnippetExecution
    tasks: TaskControl
    cleanup: Callable[[SnippetScope, tuple[str, ...]], None]

    def admit(self, context: RequestContext, snippet_id: str) -> SnippetScope:
        """Require the workspace snippet before editor checks and payload parsing, or raise SnippetNotFoundError."""
        scope = SnippetScope(context, snippet_id)
        self.catalog.require(scope)
        return scope

    def create(self, context: RequestContext, command: NewSnippet) -> dict[str, Any]:
        """Reject forbidden nodes before writing metadata. The initial graph is saved separately by draft sync."""
        if command.graph is not None:
            validate_snippet_graph_forbidden_nodes(command.graph)
        return self.catalog.create(context, command)

    def update(self, scope: SnippetScope, changes: dict[str, Any]) -> dict[str, Any]:
        """Preserve lookup precedence for empty patches. Nonempty writes lock and recheck the owner."""
        if not changes:
            self.catalog.require(scope)
            raise EmptyUpdateError("No valid fields to update")
        return self.catalog.update(scope, changes)

    def delete(self, scope: SnippetScope) -> None:
        """Remove external objects only once scoped deletion has committed. Rollback leaves storage untouched."""
        keys = self.catalog.delete(scope)
        self.cleanup(scope, keys)

    def stop(self, scope: SnippetScope, task_id: str) -> None:
        """Stop an admitted workspace task using the snippet ID as the workflow owner."""
        self.tasks.stop_workflow_task(
            tenant_id=scope.tenant_id, app_id=scope.id, task_id=task_id, app_mode=AppMode.WORKFLOW, owner=None
        )
