"""Short workspace-scoped snippet transactions and detached editor views."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from machinery.context import RequestContext
from models.account import Account
from models.snippet import CustomizedSnippet, SnippetType
from models.workflow import Workflow
from repositories.snippet.draft_owner_repository import require_snippet_id
from repositories.snippet.store import SnippetRepository, find_snippet_workflow
from repositories.workflow.draft_repository import workflow_snapshot
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.errors.snippet import SnippetNotFoundError
from services.snippet.application import InvalidUpdateError, NewSnippet, SnippetQuery, SnippetScope, Version
from services.tag_application_service import TagTargetQuery
from services.workflow.draft_contracts import DraftReceipt


def _account(row: Account | None) -> dict[str, str] | None:
    """Copy only the three visible account fields from the current transaction."""
    return {"id": row.id, "name": row.name, "email": row.email} if row else None


def _metadata(row: CustomizedSnippet, session: Session) -> dict[str, Any]:
    """Materialize shared fields, including scoped tags, before closing the read."""
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "type": row.type,
        "version": row.version,
        "use_count": row.use_count,
        "is_published": row.is_published,
        "icon_info": row.icon_info,
        "tags": [{"id": t.id, "name": t.name, "type": t.type} for t in row.get_tags(session=session)],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def list_record(row: CustomizedSnippet, session: Session) -> dict[str, Any]:
    """List results carry audit IDs and the author's name without loading the graph."""
    return _metadata(row, session) | {
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "author_name": row.get_author_name(session=session),
    }


def detail_record(row: CustomizedSnippet, session: Session) -> dict[str, Any]:
    """Resolve graph, editor fields and both author records on the admitted snippet."""
    workflow = find_snippet_workflow(session, row, row.workflow_id)
    return _metadata(row, session) | {
        "graph": workflow.graph_dict if workflow and workflow.graph else {},
        "input_fields": row.input_fields_list,
        "created_by": _account(row.get_created_by_account(session=session)),
        "updated_by": _account(row.get_updated_by_account(session=session)),
    }


def _version(session: Session, workflow: Workflow, snippet: CustomizedSnippet, *, draft: bool = False) -> Version:
    """Project draft bindings only on draft reads. Persisted version graphs remain unchanged."""
    graph = (
        WorkflowAgentPublishService.project_draft_bindings_to_graph(session=session, draft_workflow=workflow)
        if draft
        else workflow.graph_dict
    )
    snapshot = workflow_snapshot(
        workflow,
        graph=dict(graph),
        created_by=_account(workflow.get_created_by_account(session=session)),
        updated_by=_account(workflow.get_updated_by_account(session=session)),
        tool_published=workflow.get_tool_published(session=session),
    )
    if draft:
        snapshot = replace(snapshot, conversation_variables=[])
    return Version(snapshot, snippet.input_fields_list)


def require_row(repository: SnippetRepository, scope: SnippetScope, *, lock: bool = False) -> CustomizedSnippet:
    """Require a matching tenant and snippet. Only a transaction-bound repository may request a write lock."""
    row = repository.get_snippet_by_id(tenant_id=scope.tenant_id, snippet_id=scope.id, lock=lock)
    if row is None:
        raise SnippetNotFoundError
    return row


@dataclass(frozen=True, slots=True)
class SnippetConsoleRepository:
    sessions: sessionmaker[Session]
    snippets: SnippetRepository
    tags: TagTargetQuery

    def require(self, scope: SnippetScope) -> None:
        """Reject a missing or out-of-workspace snippet before editor admission."""
        with self.sessions() as session:
            require_snippet_id(session, workspace_id=scope.tenant_id, snippet_id=scope.id)

    def page(self, context: RequestContext, query: SnippetQuery) -> tuple[list[dict[str, Any]], int, bool]:
        """Return only the filtered workspace page, total and continuation flag."""
        with self.sessions() as session:
            rows, total, more = self.snippets.get_snippets(
                session=session,
                tenant_id=context.active_workspace_id,
                tags=self.tags,
                page=query.page,
                limit=query.limit,
                keyword=query.keyword,
                is_published=query.is_published,
                creators=query.creators,
                tag_ids=query.tag_ids,
            )
            return [list_record(row, session) for row in rows], total, more

    def detail(self, scope: SnippetScope) -> dict[str, Any]:
        """Return a detached detail or fail without exposing a foreign snippet."""
        with self.sessions() as session:
            return detail_record(require_row(self.snippets.with_session(session), scope), session)

    def create(self, context: RequestContext, command: NewSnippet) -> dict[str, Any]:
        """Create metadata and validate image ownership atomically, returning database defaults."""
        kind = SnippetType.GROUP if command.type == SnippetType.GROUP else SnippetType.NODE
        with self.sessions.begin() as session:
            row = self.snippets.with_session(session).create_snippet(
                tenant_id=context.active_workspace_id,
                account_id=context.account_id,
                name=command.name,
                snippet_type=kind,
                description=command.description,
                icon_info=command.icon_info,
                input_fields=command.input_fields,
            )
            return detail_record(row, session)

    def update(self, scope: SnippetScope, changes: dict[str, Any]) -> dict[str, Any]:
        """Reject invalid changes before commit. Read response data only after a successful commit."""
        try:
            with self.sessions.begin() as session:
                row = require_row(self.snippets.with_session(session), scope)
                self.snippets.update_snippet(
                    session=session, snippet=row, account_id=scope.context.account_id, data=changes
                )
        except ValueError as error:
            raise InvalidUpdateError(str(error)) from error
        return self.detail(scope)

    def delete(self, scope: SnippetScope) -> tuple[str, ...]:
        """Stage deletion and dependent cleanup in a single transaction under the owner lock."""
        with self.sessions.begin() as session:
            row = require_row(self.snippets.with_session(session), scope, lock=True)
            return self.snippets.delete_snippet(session=session, snippet=row, account_id=scope.context.account_id)

    def increment(self, scope: SnippetScope) -> int:
        """Return the new usage count from one atomic scoped increment or reject a missing owner."""
        with self.sessions.begin() as session:
            count = session.scalar(
                update(CustomizedSnippet)
                .where(CustomizedSnippet.id == scope.id, CustomizedSnippet.tenant_id == scope.tenant_id)
                .values(use_count=CustomizedSnippet.use_count + 1)
                .returning(CustomizedSnippet.use_count)
            )
            if count is None:
                raise SnippetNotFoundError
            return count

    def version(self, scope: SnippetScope, *, draft: bool) -> Version | None:
        """Read the requested version including the current snippet input fields."""
        with self.sessions() as session:
            store = self.snippets.with_session(session)
            row = require_row(store, scope)
            if not draft and not row.is_published:
                return None
            workflow = store.get_draft_workflow(row) if draft else store.get_published_workflow(row)
            return _version(session, workflow, row, draft=draft) if workflow else None

    def page_versions(self, scope: SnippetScope, *, page: int, limit: int) -> tuple[list[Version], bool]:
        """Return published versions in storage order and a continuation flag."""
        with self.sessions() as session:
            row = require_row(self.snippets.with_session(session), scope)
            versions, more = self.snippets.get_all_published_workflows(
                session=session, snippet=row, page=page, limit=limit
            )
            return [_version(session, workflow, row) for workflow in versions], more

    def sync(
        self,
        scope: SnippetScope,
        *,
        graph: dict[str, Any],
        unique_hash: str | None,
        input_fields: list[dict[str, Any]] | None,
    ) -> DraftReceipt:
        """Check the locked draft hash and commit graph and input fields together before retirement."""
        workflow = self.snippets.sync_draft_workflow(
            snippet=require_row(self.snippets, scope),
            graph=dict(graph),
            unique_hash=unique_hash,
            input_fields=input_fields,
            account_id=scope.context.account_id,
        )
        return DraftReceipt(workflow.unique_hash, workflow.updated_at or workflow.created_at)

    def restore(self, scope: SnippetScope, workflow_id: str) -> DraftReceipt:
        """Restore a published snapshot under the draft lock and return its committed revision."""
        workflow = self.snippets.restore_published_workflow_to_draft(
            snippet=require_row(self.snippets, scope), workflow_id=workflow_id, account_id=scope.context.account_id
        )
        return DraftReceipt(workflow.unique_hash, workflow.updated_at or workflow.created_at)

    def publish(self, scope: SnippetScope) -> datetime:
        """Commit the version, agent bindings and active pointer together, or roll all of them back."""
        with self.sessions.begin() as session:
            row = require_row(self.snippets.with_session(session), scope, lock=True)
            workflow = self.snippets.publish_workflow(session=session, snippet=row, account_id=scope.context.account_id)
            session.flush()
            return workflow.created_at

    def update_version(self, scope: SnippetScope, workflow_id: str, changes: dict[str, Any]) -> Version | None:
        """Change metadata only on a matching workflow and return its editor snapshot."""
        with self.sessions.begin() as session:
            row = require_row(self.snippets.with_session(session), scope, lock=True)
            workflow = self.snippets.update_workflow(
                session=session, snippet=row, workflow_id=workflow_id, account_id=scope.context.account_id, data=changes
            )
            return _version(session, workflow, row) if workflow else None

    def delete_version(self, scope: SnippetScope, workflow_id: str) -> None:
        """Lock the active pointer before checking draft and publication restrictions."""
        with self.sessions.begin() as session:
            row = require_row(self.snippets.with_session(session), scope, lock=True)
            self.snippets.delete_workflow(session=session, snippet=row, workflow_id=workflow_id)
