"""Workspace and run access constraints for published evaluators."""

from collections.abc import Sequence

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.orm import Session

from libs.helper import escape_like_pattern
from models.model import App
from models.workflow import Workflow, WorkflowKind, WorkflowType
from services.app.access import AppRunAccessFilter


def published_evaluators(tenant_id: str, run_access: AppRunAccessFilter | None) -> Select[tuple[Workflow]]:
    """Limit both list and direct lookups to the current published versions the caller may run."""
    stmt = (
        select(Workflow)
        .join(
            App,
            and_(
                Workflow.app_id == App.id,
                App.tenant_id == tenant_id,
                App.workflow_id == Workflow.id,
            ),
        )
        .where(
            Workflow.tenant_id == tenant_id,
            Workflow.type == WorkflowType.WORKFLOW,
            Workflow.kind == WorkflowKind.EVALUATION,
            Workflow.version != Workflow.VERSION_DRAFT,
            App.status == "normal",
        )
    )
    if run_access is not None:
        if run_access.allowed_app_ids is None:
            if run_access.denied_app_ids:
                stmt = stmt.where(
                    or_(App.maintainer == run_access.account_id, App.id.not_in(run_access.denied_app_ids))
                )
        else:
            allowed_app_ids = run_access.allowed_app_ids - run_access.denied_app_ids
            stmt = stmt.where(or_(App.maintainer == run_access.account_id, App.id.in_(allowed_app_ids)))

    return stmt


def list_published_evaluation_workflows(
    *,
    session: Session,
    tenant_id: str,
    page: int,
    limit: int,
    user_id: str | None = None,
    named_only: bool = False,
    keyword: str | None = None,
    run_access: AppRunAccessFilter | None = None,
) -> tuple[Sequence[Workflow], bool]:
    """List tenant evaluators, filtering run access before offset and has-more calculation.

    ``run_access=None`` preserves unrestricted internal callers. When a
    caller supplies a scope, neither an inaccessible App nor its workflow
    consumes a page slot or appears in the result.
    """
    stmt = published_evaluators(tenant_id, run_access)
    if user_id:
        stmt = stmt.where(Workflow.created_by == user_id)
    if named_only:
        stmt = stmt.where(Workflow.marked_name != "")
    if keyword and (normalized_keyword := keyword.strip()):
        escaped_keyword = escape_like_pattern(normalized_keyword)
        pattern = f"%{escaped_keyword}%"
        stmt = stmt.where(
            or_(
                Workflow.marked_name.ilike(pattern, escape="\\"),
                App.name.ilike(pattern, escape="\\"),
            )
        )

    workflows = session.scalars(
        stmt.order_by(Workflow.created_at.desc()).offset((page - 1) * limit).limit(limit + 1)
    ).all()
    has_more = len(workflows) > limit
    return workflows[:limit], has_more
