"""Workspace workflow tools pin one version under the same App lock used by publication."""

import json
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, sessionmaker

from enums.tool import ToolProviderType
from models.account import Account
from models.model import App
from models.tools import WorkflowToolProvider
from models.workflow import Workflow
from repositories.tools.tool_labels import read_tool_labels, replace_tool_labels
from services.tools.workflow_contracts import (
    ExistingWorkflowTool,
    NewWorkflowTool,
    WorkflowDefinition,
    WorkflowProviderRecord,
    WorkflowToolMissingError,
    WorkflowToolSettings,
)


def provider_record(
    row: WorkflowToolProvider,
    workflow: Workflow | None,
    author: str | None,
    *,
    app_exists: bool,
    current_version: str | None,
    labels: tuple[str, ...],
) -> WorkflowProviderRecord:
    """Capture a scoped provider and only the graph and features required to construct its tool."""
    pinned = None
    if workflow is not None:
        try:
            pinned = WorkflowDefinition(
                workflow.id, workflow.app_id, workflow.graph_dict, workflow.normalized_features_dict
            )
        except (ValueError, TypeError):
            # A damaged stored definition is unavailable. Other providers in the same catalog remain usable.
            pinned = None
    return WorkflowProviderRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        app_id=row.app_id,
        name=row.name,
        label=row.label,
        icon=row.icon,
        description=row.description,
        parameter_configuration=row.parameter_configuration,
        privacy_policy=row.privacy_policy,
        version=row.version,
        author=author or "",
        labels=labels,
        app_exists=app_exists,
        current_version=current_version,
        pinned=pinned,
    )


def read_workflow_providers(
    session: Session, tenant_id: str, *, tool_id: str | None = None, app_id: str | None = None
) -> list[WorkflowProviderRecord]:
    """Read owned tools, author and both workflow versions in bulk, retaining orphan records for errors."""
    live = aliased(Workflow)
    p = WorkflowToolProvider
    stmt = (
        select(p, App.id, Workflow, live.version, Account.name)
        .select_from(p)
        .outerjoin(App, and_(App.id == p.app_id, App.tenant_id == p.tenant_id))
        .outerjoin(
            Workflow,
            and_(
                Workflow.app_id == App.id,
                Workflow.tenant_id == p.tenant_id,
                Workflow.version == p.version,
                Workflow.version != Workflow.VERSION_DRAFT,
            ),
        )
        .outerjoin(
            live,
            and_(
                live.id == App.workflow_id,
                live.app_id == App.id,
                live.tenant_id == p.tenant_id,
                live.version != Workflow.VERSION_DRAFT,
            ),
        )
        .outerjoin(Account, Account.id == p.user_id)
        .where(p.tenant_id == tenant_id)
    )
    if tool_id is not None:
        stmt = stmt.where(p.id == tool_id)
    elif app_id is not None:
        stmt = stmt.where(p.app_id == app_id)
    rows = session.execute(stmt).all()
    labels = read_tool_labels(session, ToolProviderType.WORKFLOW, (row.id for row, *_ in rows))
    return [
        provider_record(
            row, pinned, name, app_exists=owner is not None, current_version=version, labels=tuple(labels[row.id])
        )
        for row, owner, pinned, version, name in rows
    ]


def _duplicate(session: Session, tenant_id: str, target: NewWorkflowTool | ExistingWorkflowTool, name: str) -> bool:
    """Check the same tenant-qualified keys as the name and app unique constraints."""
    p = WorkflowToolProvider
    condition = (
        or_(p.name == name, p.app_id == target.app_id)
        if isinstance(target, NewWorkflowTool)
        else and_(p.name == name, p.id != target.tool_id)
    )
    return session.scalar(select(p.id).where(p.tenant_id == tenant_id, condition).limit(1)) is not None


class WorkflowToolRepository:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        """Bind a session factory without opening a shared transaction."""
        self._sessions = sessions

    def read(
        self, tenant_id: str, *, tool_id: str | None = None, app_id: str | None = None
    ) -> list[WorkflowProviderRecord]:
        """Return detached providers selected by ID, by app or across the admitted workspace."""
        with self._sessions() as session:
            return read_workflow_providers(session, tenant_id, tool_id=tool_id, app_id=app_id)

    def save(
        self,
        tenant_id: str,
        target: NewWorkflowTool | ExistingWorkflowTool,
        settings: WorkflowToolSettings,
        validate: Callable[[WorkflowProviderRecord], None],
    ) -> WorkflowProviderRecord:
        """Lock the app and pin its publication. Validation and label errors roll back all changes.

        A unique constraint resolves concurrent duplicate creates or renames. Only actual duplicate
        names or app references are mapped to a conflict, preserving other integrity errors.
        """
        conflict = (
            f"Tool with name {settings.name} or app_id {target.app_id} already exists"
            if isinstance(target, NewWorkflowTool)
            else f"Tool with name {settings.name} already exists"
        )
        try:
            with self._sessions.begin() as session:
                if _duplicate(session, tenant_id, target, settings.name):
                    raise ValueError(conflict)
                if isinstance(target, NewWorkflowTool):
                    app_id = target.app_id
                else:
                    app_id = session.scalar(
                        select(WorkflowToolProvider.app_id).where(
                            WorkflowToolProvider.tenant_id == tenant_id, WorkflowToolProvider.id == target.tool_id
                        )
                    )
                    if not app_id:
                        raise WorkflowToolMissingError(f"Tool {target.tool_id} not found")
                app = session.scalar(select(App).where(App.id == app_id, App.tenant_id == tenant_id).with_for_update())
                if app is None:
                    raise ValueError(f"App {app_id} not found")
                workflow = session.scalar(
                    select(Workflow).where(
                        Workflow.tenant_id == tenant_id,
                        Workflow.app_id == app_id,
                        Workflow.id == app.workflow_id,
                        Workflow.version != Workflow.VERSION_DRAFT,
                    )
                )
                if workflow is None:
                    raise ValueError(f"Workflow not found for app {app_id}")
                if isinstance(target, NewWorkflowTool):
                    row = WorkflowToolProvider(
                        tenant_id=tenant_id,
                        user_id=target.user_id,
                        app_id=app_id,
                        name=settings.name,
                        label=settings.label,
                        icon=json.dumps(settings.icon),
                        description=settings.description,
                        version=workflow.version,
                    )
                    if target.import_id:
                        row.id = target.import_id
                else:
                    row = session.scalar(
                        select(WorkflowToolProvider)
                        .where(
                            WorkflowToolProvider.tenant_id == tenant_id,
                            WorkflowToolProvider.id == target.tool_id,
                            WorkflowToolProvider.app_id == app_id,
                        )
                        .with_for_update()
                    )
                    if row is None:
                        raise WorkflowToolMissingError(f"Tool {target.tool_id} not found")
                    row.name, row.label, row.icon = settings.name, settings.label, json.dumps(settings.icon)
                    row.description, row.version = settings.description, workflow.version
                    row.updated_at = datetime.now()
                row.privacy_policy = settings.privacy_policy
                row.parameter_configuration = json.dumps([param.model_dump() for param in settings.parameters])
                with session.no_autoflush:
                    author = session.scalar(select(Account.name).where(Account.id == row.user_id))
                    labels = (
                        settings.labels
                        if settings.labels is not None
                        else read_tool_labels(session, ToolProviderType.WORKFLOW, [row.id])[row.id]
                    )
                record = provider_record(
                    row, workflow, author, app_exists=True, current_version=workflow.version, labels=tuple(labels)
                )
                validate(record)
                session.add(row)
                session.flush()
                if settings.labels is not None:
                    replace_tool_labels(session, row.id, ToolProviderType.WORKFLOW, labels)
                return record
        except IntegrityError as exc:
            with self._sessions() as session:
                if _duplicate(session, tenant_id, target, settings.name):
                    raise ValueError(conflict) from exc
            raise

    def delete(self, tenant_id: str, tool_id: str) -> bool:
        """Remove an owned provider and its label bindings together. Return False if already absent."""
        with self._sessions.begin() as session:
            row = session.scalar(
                select(WorkflowToolProvider)
                .where(WorkflowToolProvider.tenant_id == tenant_id, WorkflowToolProvider.id == tool_id)
                .with_for_update()
            )
            if row is None:
                return False
            replace_tool_labels(session, row.id, ToolProviderType.WORKFLOW, [])
            session.delete(row)
            return True


def read_workflow_icon(sessions: sessionmaker[Session], tenant_id: str, provider_id: str) -> str | None:
    """Load only the requested workspace icon without requiring its graph to be available."""
    with sessions() as session:
        return session.scalar(
            select(WorkflowToolProvider.icon).where(
                WorkflowToolProvider.tenant_id == tenant_id, WorkflowToolProvider.id == provider_id
            )
        )
