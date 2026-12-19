"""Transaction boundaries for Console workflow versions and App conversion."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from enums import WorkflowKind
from enums.app import AppMode
from libs.datetime_utils import naive_utc_now
from machinery.context import AppRequestContext
from models import Account
from repositories.app.console_repository import find_console_app
from repositories.workflow.draft_repository import (
    committed_draft,
    load_workflow_snapshot,
    lock_draft,
    require_editor_app,
)
from repositories.workflow.version_repository import delete_workflow, find_draft_workflow, update_workflow
from services.app.console_admission import require_app_mode
from services.errors.app import ConsoleAppNotFoundError, WorkflowNotFoundError
from services.errors.workflow_service import DraftWorkflowDeletionError, WorkflowInUseError
from services.workflow.draft_contracts import CommittedDraft, DraftReceipt, WorkflowSnapshot
from services.workflow.publication_contracts import (
    ConvertedVersion,
    PublishedVersion,
    PublishVersion,
    WorkflowPage,
    WorkflowPublishEntitlement,
)
from services.workflow.reference import WorkflowRef
from services.workflow_service import WorkflowService


@dataclass(frozen=True, slots=True)
class WorkflowPublicationRepository:
    session_factory: sessionmaker[Session]
    workflows: WorkflowService

    def active(self, app: AppRequestContext) -> WorkflowSnapshot | None:
        """Read the pointed-to version and related fields within the authorized workspace."""
        with self.session_factory() as session:
            sender = require_editor_app(session, app)
            version = self.workflows.get_published_workflow(sender, session=session)
            if version is None:
                return None
            read = load_workflow_snapshot(session, version)
        return read()

    def page(
        self, app: AppRequestContext, page: int, limit: int, user_id: str | None, named_only: bool
    ) -> WorkflowPage:
        """Load the page, preserving draft-first ordering and the empty unpublished history."""
        with self.session_factory() as session:
            sender = require_editor_app(session, app)
            rows, more = self.workflows.get_all_published_workflow(
                session=session, app_model=sender, page=page, limit=limit, user_id=user_id, named_only=named_only
            )
            readers = [load_workflow_snapshot(session, row) for row in rows]
        return WorkflowPage(items=tuple(read() for read in readers), page=page, limit=limit, has_more=more)

    def active_kind(self, app: AppRequestContext) -> WorkflowKind:
        """Close the scoped kind lookup before checking subscription limits."""
        with self.session_factory() as session:
            return self.workflows.resolve_publish_workflow_kind(
                session=session, app_model=require_editor_app(session, app), requested_kind=None
            )

    def publish(
        self,
        app: AppRequestContext,
        account_id: str,
        command: PublishVersion,
        kind: WorkflowKind,
        entitlement: WorkflowPublishEntitlement | None,
    ) -> PublishedVersion | None:
        """Validate provider access outside the write transaction. Recheck the validation inputs under lock."""
        with self.session_factory() as reader:
            candidate = find_draft_workflow(reader, tenant_id=app.tenant_id, app_id=app.app_id)
            if candidate is None:
                raise ValueError("No valid workflow found.")
        self.workflows.validate_publication(candidate, entitlement, session=self.session_factory)
        with self.session_factory.begin() as session:
            draft = lock_draft(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if draft is None:
                raise ValueError("No valid workflow found.")
            if (draft.id, draft.graph, draft._environment_variables) != (
                candidate.id,
                candidate.graph,
                candidate._environment_variables,
            ):
                return None
            sender = require_editor_app(session, app, for_update=True)
            if command.evaluation:
                require_app_mode(sender.mode, (AppMode.WORKFLOW,))
            elif (
                self.workflows.resolve_publish_workflow_kind(session=session, app_model=sender, requested_kind=None)
                != kind
            ):
                return None
            workflow = self.workflows.stage_publication(
                session=session,
                app_model=sender,
                draft_workflow=draft,
                workflow_kind=kind,
                publish_entitlement=entitlement,
                account_id=account_id,
                marked_name=command.marked_name,
                marked_comment=command.marked_comment,
            )
            sender.workflow_id = workflow.id
            sender.updated_by = account_id
            sender.updated_at = naive_utc_now()
            return PublishedVersion(workflow.created_at, workflow.graph)

    def convert_kind(self, app: AppRequestContext, account_id: str, target: WorkflowKind) -> ConvertedVersion:
        """Recheck the active pointer and run the conversion receivers before committing."""
        with self.session_factory.begin() as session:
            sender = require_editor_app(session, app, for_update=True)
            require_app_mode(sender.mode, (AppMode.WORKFLOW,))
            workflow = self.workflows.stage_kind_change(
                session=session, app_model=sender, account_id=account_id, target_kind=target
            )
            return ConvertedVersion(
                workflow.id, workflow.type.value, workflow.resolved_kind, workflow.updated_at or workflow.created_at
            )

    def convert_app(self, app: AppRequestContext, account_id: str, options: dict[str, str]) -> str:
        """The converter commits the new App, draft and creation receivers before Enterprise access inheritance."""
        with self.session_factory(expire_on_commit=False) as session:
            source = find_console_app(session, workspace_id=app.tenant_id, app_id=app.app_id)
            actor = session.get(Account, account_id)
            if source is None or actor is None:
                raise ConsoleAppNotFoundError("App not found.")
            require_app_mode(source.mode, (AppMode.CHAT, AppMode.COMPLETION))
            converted = self.workflows.convert_to_workflow(source, actor, options, session=session)
            return converted.id

    def restore(self, app: AppRequestContext, account_id: str, workflow_id: str) -> CommittedDraft:
        """Keep both rows locked until all variables, files and Agent bindings have been restored."""
        with self.session_factory(expire_on_commit=False) as session, session.begin():
            sender = require_editor_app(session, app)
            draft, candidates = self.workflows.stage_restore(
                session=session, app_model=sender, workflow_id=workflow_id, account_id=account_id
            )
            receipt = DraftReceipt(draft.unique_hash, draft.updated_at or draft.created_at)
        return committed_draft(sender, draft, candidates, receipt)

    def update(
        self, app: AppRequestContext, account_id: str, workflow_id: str, fields: dict[str, str]
    ) -> WorkflowSnapshot:
        """Update metadata only on the admitted App and retain response projections from the same transaction."""
        with self.session_factory(expire_on_commit=False) as session, session.begin():
            version = update_workflow(
                session=session,
                account_id=account_id,
                data=fields,
                workflow_ref=WorkflowRef(app.tenant_id, app.app_id, workflow_id),
            )
            if version is None:
                raise WorkflowNotFoundError("Workflow not found")
            read = load_workflow_snapshot(session, version)
        return read()

    def delete(self, app: AppRequestContext, workflow_id: str) -> list[str]:
        """Recheck draft, active and Tool ownership and commit before returning retirement candidates."""
        with self.session_factory.begin() as session:
            try:
                return delete_workflow(
                    session=session, workflow_ref=WorkflowRef(app.tenant_id, app.app_id, workflow_id)
                )
            except (WorkflowInUseError, DraftWorkflowDeletionError):
                raise
            except ValueError as error:
                raise WorkflowNotFoundError(str(error)) from error
