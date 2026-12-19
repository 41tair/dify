"""Draft ownership, transaction boundaries, and detached workflow projections."""

import pytest
from sqlalchemy import Select, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from adapters.workflow.draft import WorkflowDraftStore
from enums import WorkflowKind
from machinery.context import AppRequestContext
from repositories.workflow.app_versions import AppVersionRepository, editor_versions
from repositories.workflow.draft_repository import draft_exists, lock_draft
from repositories.workflow.draft_variable_repository import find_draft_workflow_id
from repositories.workflow.version_repository import find_draft_workflow
from services.workflow.version_contracts import VersionQuery
from tests.helpers.unit.model_factories import make_account, make_app, make_workflow


def test_draft_lock_refreshes_without_flushing_stale_edits_or_committing(sqlite_session: Session) -> None:
    """A lock request must refresh the identity map, even for a previously loaded dirty row."""
    draft = make_workflow(workflow_id="draft", marked_name="stored")
    sqlite_session.add(draft)
    sqlite_session.commit()
    assert draft.marked_name == "stored"
    draft.marked_name = "stale"
    reads: list[str] = []

    def observe(state: ORMExecuteState) -> None:
        statement = state.statement
        if isinstance(statement, Select):
            reads.append(str(statement.compile(dialect=postgresql.dialect())))

    event.listen(sqlite_session, "do_orm_execute", observe)
    try:
        locked = lock_draft(sqlite_session, tenant_id="tenant-1", app_id="app-1")
    finally:
        event.remove(sqlite_session, "do_orm_execute", observe)
    assert len(reads) == 1
    assert "FOR UPDATE" in reads[0]
    assert locked is draft
    assert locked.marked_name == "stored"
    locked.marked_name = "pending"
    sqlite_session.flush()
    sqlite_session.rollback()
    assert draft.marked_name == "stored"


def test_draft_readers_agree_on_owner_and_preserve_optional_kind(sqlite_session: Session) -> None:
    sqlite_session.add_all(
        [
            make_workflow(workflow_id="other", tenant_id="other"),
            make_workflow(workflow_id="published", version="1"),
            make_workflow(workflow_id="snippet", app_id="snippet-app", kind=WorkflowKind.SNIPPET),
        ]
    )
    sqlite_session.flush()
    assert not draft_exists(sqlite_session, tenant_id="tenant-1", app_id="app-1")
    assert find_draft_workflow(sqlite_session, tenant_id="tenant-1", app_id="app-1") is None
    assert lock_draft(sqlite_session, tenant_id="tenant-1", app_id="app-1") is None
    assert find_draft_workflow_id(sqlite_session, tenant_id="tenant-1", owner_id="app-1") is None
    assert draft_exists(sqlite_session, tenant_id="tenant-1", app_id="snippet-app")
    assert (
        find_draft_workflow_id(sqlite_session, tenant_id="tenant-1", owner_id="snippet-app", kind=WorkflowKind.SNIPPET)
        == "snippet"
    )
    assert (
        find_draft_workflow_id(sqlite_session, tenant_id="tenant-1", owner_id="snippet-app", kind=WorkflowKind.STANDARD)
        is None
    )


def test_draft_and_history_share_author_and_revision_projections(sqlite_session_factory: sessionmaker[Session]) -> None:
    scope = AppRequestContext(tenant_id="tenant-1", app_id="app-1")
    with sqlite_session_factory.begin() as session:
        draft = make_workflow(workflow_id="draft")
        draft.updated_by = "editor"
        session.add_all(
            [
                make_account(),
                make_account(account_id="editor", name="Other", email="other@example.com"),
                make_app(workflow_id="published"),
                draft,
                make_workflow(workflow_id="published", version="1"),
            ]
        )
    current = WorkflowDraftStore(sqlite_session_factory).read(scope)
    history, more = AppVersionRepository(sqlite_session_factory).editor_history(
        scope, VersionQuery(page=1, limit=1, named_only=False)
    )
    assert more
    assert current is not None
    assert history == [current]
    assert current.created_by is not None
    assert current.created_by.id == "account-1"
    assert current.updated_by is not None
    assert current.updated_by.id == "editor"


def test_editor_projection_rejects_mixed_owners_before_reading_any_authors(sqlite_session: Session) -> None:
    with pytest.raises(ValueError, match="same app"):
        editor_versions(sqlite_session, [make_workflow(), make_workflow(tenant_id="other")])
