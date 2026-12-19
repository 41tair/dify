"""Tenant-scoped editor and published history. No ORM values leave the read transaction."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow.environment_variables import load_environment_variables, mask_secret_token
from machinery.context import AppRequestContext
from models import Account, App, Workflow
from models.enums import AppStatus
from repositories.workflow.version_repository import active_version, list_app_versions
from services.errors.app import ConsoleAppNotFoundError
from services.workflow.graph_contracts import DslRevision
from services.workflow.graph_diff import draft_content_hash, stored_secret_ids
from services.workflow.version_contracts import EditorVersion, VersionAuthor, VersionQuery, VersionSummary


def read_dsl_revision(draft: Workflow) -> DslRevision:
    """Project the selected draft once. Revision and secret identity never require plaintext."""
    environment = load_environment_variables(
        tenant_id=draft.tenant_id, serialized_variables=draft._environment_variables, decrypt_token=mask_secret_token
    )
    token = draft_content_hash(
        graph=draft.graph_dict,
        features=draft.features_dict,
        environment=environment,
        conversation=draft.conversation_variables,
    )
    return DslRevision(token, stored_secret_ids(environment))


def require_version_app(session: Session, scope: AppRequestContext, *, lock: bool = False) -> App:
    """Recheck the admitted owner and status. Lock the app to serialize first-draft creation on restore."""
    stmt = select(App).where(App.id == scope.app_id, App.tenant_id == scope.tenant_id, App.status == AppStatus.NORMAL)
    app = session.scalar(stmt.with_for_update() if lock else stmt)
    if app is None:
        raise ConsoleAppNotFoundError("app not found")
    return app


def workflow_authors(session: Session, ids: set[str]) -> dict[str, VersionAuthor]:
    """Batch only the three visible account columns for already scoped workflow and run rows."""
    if not ids:
        return {}
    return {
        uid: VersionAuthor(uid, name, email)
        for uid, name, email in session.execute(
            select(Account.id, Account.name, Account.email).where(Account.id.in_(ids))
        )
    }


def editor_versions(session: Session, rows: Sequence[Workflow]) -> list[EditorVersion]:
    """Batch account details for a single app page. Preserve its app-wide tool flag and mask secrets at source."""
    if not rows:
        return []
    owner = rows[0]
    if any((row.tenant_id, row.app_id) != (owner.tenant_id, owner.app_id) for row in rows):
        raise ValueError("Editor versions must belong to the same app")
    ids = {uid for row in rows for uid in (row.created_by, row.updated_by) if uid}
    authors = workflow_authors(session, ids)
    tool_published = owner.get_tool_published(session)
    return [
        EditorVersion(
            id=row.id,
            graph=row.graph_dict,
            features=row.features_dict,
            hash=row.unique_hash,
            version=row.version,
            version_number=row.version_number,
            marked_name=row.marked_name,
            marked_comment=row.marked_comment,
            created_by=authors.get(row.created_by),
            created_at=row.created_at,
            updated_by=authors.get(row.updated_by) if row.updated_by else None,
            updated_at=row.updated_at,
            tool_published=tool_published,
            environment_variables=load_environment_variables(
                tenant_id=row.tenant_id,
                serialized_variables=row._environment_variables,
                decrypt_token=mask_secret_token,
            ),
            conversation_variables=row.conversation_variables,
            rag_pipeline_variables=row.rag_pipeline_variables,
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class AppVersionRepository:
    sessions: sessionmaker[Session]

    def published(self, app: AppRequestContext) -> EditorVersion | None:
        """Materialize the editor view before closing the session, or return None when unpublished."""
        with self.sessions() as session:
            row = active_version(session, require_version_app(session, app))
            return editor_versions(session, [row])[0] if row else None

    def editor_history(self, app: AppRequestContext, query: VersionQuery) -> tuple[list[EditorVersion], bool]:
        """Page a visible app's versions, preserving draft-first ordering and the admitted author filter."""
        with self.sessions() as session:
            rows, more = list_app_versions(
                session=session,
                app_model=require_version_app(session, app),
                page=query.page,
                limit=query.limit,
                user_id=query.user_id,
                named_only=query.named_only,
            )
            return editor_versions(session, rows), more

    def published_history(self, app: AppRequestContext, query: VersionQuery) -> tuple[list[VersionSummary], bool]:
        """Read only published summaries. Avoid loading any editor variables or author details."""
        with self.sessions() as session:
            owner = require_version_app(session, app)
            rows, more = list_app_versions(
                session=session,
                app_model=owner,
                page=query.page,
                limit=query.limit,
                user_id=None,
                named_only=query.named_only,
                include_draft=False,
            )
            return [
                VersionSummary(
                    row.id,
                    row.marked_name,
                    row.marked_comment,
                    row.created_by,
                    row.created_at,
                    row.id == owner.workflow_id,
                )
                for row in rows
            ], more
