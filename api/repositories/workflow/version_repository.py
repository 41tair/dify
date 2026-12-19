"""Owner-scoped mutations shared by app and pipeline workflow versions."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from libs.datetime_utils import naive_utc_now
from models.agent import WorkflowAgentBindingType, WorkflowAgentNodeBinding
from models.model import App
from models.tools import WorkflowToolProvider
from models.workflow import Workflow
from services.errors.app import IsDraftWorkflowError
from services.errors.workflow_service import DraftWorkflowDeletionError, WorkflowInUseError
from services.workflow.reference import WorkflowRef


def draft_query(*, tenant_id: str, app_id: str) -> Select[tuple[Workflow]]:
    """Scope draft, identifier and existence reads to the same owner without adding locks or loading rows."""
    return select(Workflow).where(
        Workflow.tenant_id == tenant_id, Workflow.app_id == app_id, Workflow.version == Workflow.VERSION_DRAFT
    )


def find_draft_workflow(session: Session, *, tenant_id: str, app_id: str, for_update: bool = False) -> Workflow | None:
    """Read an owned draft. Writers lock and refresh cached state without flushing stale local edits."""
    stmt = draft_query(tenant_id=tenant_id, app_id=app_id).limit(1)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True, autoflush=False)
    return session.scalar(stmt)


def find_version(session: Session, ref: WorkflowRef, *, for_update: bool = False) -> Workflow | None:
    """Select within the full owner chain, locking the source until transaction end when requested."""
    stmt = select(Workflow).where(
        Workflow.tenant_id == ref.tenant_id, Workflow.app_id == ref.owner_id, Workflow.id == ref.workflow_id
    )
    return session.scalar(stmt.with_for_update() if for_update else stmt)


def find_published_version(session: Session, ref: WorkflowRef, *, for_update: bool = False) -> Workflow | None:
    """Resolve a caller-selected version within its owner. Reject a draft even when explicitly selected."""
    workflow = find_version(session, ref, for_update=for_update)
    if workflow is not None and workflow.version == Workflow.VERSION_DRAFT:
        raise IsDraftWorkflowError(
            f"Cannot use draft workflow version. Workflow ID: {ref.workflow_id}. "
            f"Please use a published workflow version or leave workflow_id empty."
        )
    return workflow


def active_version(session: Session, app: App) -> Workflow | None:
    """Treat missing, foreign and draft pointers as unpublished for all live callers."""
    if not app.workflow_id:
        return None
    current = find_version(session, WorkflowRef(app.tenant_id, app.id, app.workflow_id))
    return current if current is not None and current.version != Workflow.VERSION_DRAFT else None


def update_workflow(
    *,
    session: Session,
    account_id: str,
    data: dict[str, Any],
    workflow_ref: WorkflowRef,
) -> Workflow | None:
    """
    Update workflow attributes

    :param session: SQLAlchemy database session
    :param account_id: Account ID (for permission check)
    :param data: Dictionary containing fields to update
    :param workflow_ref: Owner-bound workflow reference
    :return: Updated workflow or None if not found
    """
    workflow = find_version(session, workflow_ref)

    if not workflow:
        return None

    allowed_fields = ["marked_name", "marked_comment"]

    for field, value in data.items():
        if field in allowed_fields:
            setattr(workflow, field, value)

    workflow.updated_by = account_id
    workflow.updated_at = naive_utc_now()

    return workflow


def delete_workflow(*, session: Session, workflow_ref: WorkflowRef, active_version_id: str | None = None) -> list[str]:
    """Stage a published Workflow and its binding owners for deletion.

    The exact owner key is tenant, App, Workflow, and Workflow version. The
    Workflow row lock serializes source-version reads and restoration with
    deletion. The caller must commit successfully before retiring the
    returned, sorted and deduplicated inline Agent candidates.

    :param session: SQLAlchemy database session
    :param workflow_ref: Owner-bound workflow reference
    :return: Inline Agent IDs whose owner binding is staged for deletion
    :raises: ValueError if workflow not found
    :raises: WorkflowInUseError if workflow is in use
    :raises: DraftWorkflowDeletionError if workflow is a draft version
    """
    workflow = find_version(session, workflow_ref, for_update=True)

    if not workflow:
        raise ValueError(f"Workflow with ID {workflow_ref.workflow_id} not found")

    if active_version_id == workflow.id:
        raise WorkflowInUseError("Cannot delete the active workflow version")

    # Check if workflow is a draft version
    if workflow.version == Workflow.VERSION_DRAFT:
        raise DraftWorkflowDeletionError("Cannot delete draft workflow versions")

    # Check if this workflow is currently referenced by an app
    app_stmt = select(App).where(App.workflow_id == workflow_ref.workflow_id)
    app = session.scalar(app_stmt)
    if app:
        # Cannot delete a workflow that's currently in use by an app
        raise WorkflowInUseError(f"Cannot delete workflow that is currently in use by app '{app.id}'")

    # Don't use workflow.tool_published as it's not accurate for specific workflow versions
    # Check if there's a tool provider using this specific workflow version
    tool_provider = session.scalar(
        select(WorkflowToolProvider).where(
            WorkflowToolProvider.tenant_id == workflow.tenant_id,
            WorkflowToolProvider.app_id == workflow.app_id,
            WorkflowToolProvider.version == workflow.version,
        )
    )

    if tool_provider:
        # Cannot delete a workflow that's published as a tool
        raise WorkflowInUseError("Cannot delete workflow that is published as a tool")

    bindings = session.scalars(
        select(WorkflowAgentNodeBinding).where(
            WorkflowAgentNodeBinding.tenant_id == workflow.tenant_id,
            WorkflowAgentNodeBinding.app_id == workflow.app_id,
            WorkflowAgentNodeBinding.workflow_id == workflow.id,
            WorkflowAgentNodeBinding.workflow_version == workflow.version,
        )
    ).all()
    retirement_candidates = sorted(
        {
            binding.agent_id
            for binding in bindings
            if binding.binding_type == WorkflowAgentBindingType.INLINE_AGENT and binding.agent_id
        }
    )
    for binding in bindings:
        session.delete(binding)
    session.delete(workflow)
    return retirement_candidates


def list_workflow_versions(
    session: Session,
    tenant_id: str,
    owner_id: str,
    page: int,
    limit: int,
    user_id: str | None,
    named_only: bool,
    *,
    include_draft: bool = True,
) -> tuple[Sequence[Workflow], bool]:
    """List owner-bound versions in editor order, with a stable tie breaker for paging."""
    stmt = (
        select(Workflow)
        .where(Workflow.tenant_id == tenant_id, Workflow.app_id == owner_id)
        # The draft leads the list; its `created_at` is the app's creation time, so it would
        # otherwise sort last. Published versions then order by publish time: `version` is a
        # stringified timestamp whose microseconds are omitted when zero, so ordering by it
        # misplaces versions across second boundaries, and `version_number` is NULL for
        # versions published before numbering was introduced.
        .order_by(
            (Workflow.version == Workflow.VERSION_DRAFT).desc(),
            Workflow.created_at.desc(),
            Workflow.id.desc(),
        )
        .limit(limit + 1)
        .offset((page - 1) * limit)
    )

    if user_id:
        stmt = stmt.where(Workflow.created_by == user_id)

    if named_only:
        stmt = stmt.where(Workflow.marked_name != "")

    if not include_draft:
        stmt = stmt.where(Workflow.version != Workflow.VERSION_DRAFT)

    workflows = session.scalars(stmt).all()

    has_more = len(workflows) > limit
    if has_more:
        workflows = workflows[:-1]

    return workflows, has_more


def list_app_versions(
    *,
    session: Session,
    app_model: App,
    page: int,
    limit: int,
    user_id: str | None,
    named_only: bool = False,
    include_draft: bool = True,
) -> tuple[Sequence[Workflow], bool]:
    """An app without a live pointer has no history, even when its draft already exists."""
    if not app_model.workflow_id:
        return [], False
    return list_workflow_versions(
        session, app_model.tenant_id, app_model.id, page, limit, user_id, named_only, include_draft=include_draft
    )
