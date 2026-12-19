"""Tenant-scoped draft reads and atomic workflow writes shared by editor and import paths."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, sessionmaker

from enums.app import AppMode
from events.app_event import app_draft_workflow_was_synced
from graphon.variables import SecretVariable
from libs.datetime_utils import naive_utc_now
from libs.key_providers import prepare_token_encryption
from machinery.context import AppRequestContext
from models import Account, App
from models.workflow import Workflow, WorkflowType
from repositories.app.console_repository import find_console_app
from repositories.workflow.upload_file_references import lock_new_workflow_upload_file_references
from repositories.workflow.version_repository import find_draft_workflow
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.app.console_admission import require_app_mode
from services.errors.app import ConsoleAppNotFoundError
from services.workflow.draft_contracts import CommittedDraft, DraftChanges, DraftReceipt, WorkflowSnapshot
from services.workflow.draft_validation import validate_features_structure, validate_graph_structure
from services.workflow.environment_variable_patch import merge_environment_variable_patch


def draft_exists(session: Session, *, tenant_id: str, app_id: str) -> bool:
    """Return whether this App already has a draft without materializing its graph."""
    return session.execute(
        select(
            exists().where(
                Workflow.tenant_id == tenant_id,
                Workflow.app_id == app_id,
                Workflow.version == Workflow.VERSION_DRAFT,
            )
        )
    ).scalar_one()


def lock_draft(session: Session, *, tenant_id: str, app_id: str) -> Workflow | None:
    """Refresh any cached draft and hold its row lock until the caller commits or rolls back."""
    return session.scalar(
        select(Workflow)
        .where(Workflow.tenant_id == tenant_id, Workflow.app_id == app_id, Workflow.version == Workflow.VERSION_DRAFT)
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True, autoflush=False)
    )


def stage_draft(
    *,
    session: Session,
    app: App,
    workflow: Workflow | None,
    account_id: str,
    changes: DraftChanges,
    sync_agent_bindings: bool,
    encrypt_secret: Callable[[str], str] | None = None,
) -> tuple[Workflow, set[str]]:
    """Given a locked draft or protected first save, stage all changes in the caller's transaction."""
    changes.check_revision(workflow.unique_hash if workflow is not None else None)
    previous = (workflow.graph, workflow._conversation_variables) if workflow is not None else ()
    if not changes.graph_only or workflow is None:
        validate_features_structure(mode=app.mode, tenant_id=app.tenant_id, features=changes.features)
    validate_graph_structure(changes.graph)

    upserts = changes.environment_variable_upserts
    if workflow is None:
        variables = (
            merge_environment_variable_patch(
                changes.environment_variables, upserts, changes.deleted_environment_variable_ids
            )
            if upserts is not None
            else list(changes.environment_variables)
        )
        workflow = Workflow(
            tenant_id=app.tenant_id,
            app_id=app.id,
            type=WorkflowType.from_app_mode(app.mode),
            version=Workflow.VERSION_DRAFT,
            graph=json.dumps(changes.graph),
            _features=json.dumps(changes.features),
            created_by=account_id,
            _conversation_variables=changes.conversation_variables,
        )
        workflow.set_environment_variables(variables, encrypt_secret=encrypt_secret)
        session.add(workflow)
    else:
        workflow.graph = json.dumps(changes.graph)
        workflow.updated_by = account_id
        workflow.updated_at = naive_utc_now()
        # Collaborators can independently change features and variables between graph saves.
        if not changes.graph_only:
            workflow.features = json.dumps(changes.features)
            workflow.conversation_variables = changes.conversation_variables
        if upserts is not None:
            merged = merge_environment_variable_patch(
                workflow.environment_variables,
                upserts,
                changes.deleted_environment_variable_ids,
            )
            workflow.set_environment_variables(merged, encrypt_secret=encrypt_secret)
        elif not changes.graph_only and not changes.preserve_environment_variables:
            workflow.environment_variables = changes.environment_variables

    lock_new_workflow_upload_file_references(
        session,
        tenant_id=app.tenant_id,
        previous_payloads=previous,
        current_payloads=(workflow.graph, workflow._conversation_variables),
    )
    session.flush()
    retirement_candidates: set[str] = set()
    if sync_agent_bindings:
        retirement_candidates = WorkflowAgentPublishService.sync_agent_bindings_for_draft(
            session=session,
            draft_workflow=workflow,
            account_id=account_id,
        )
        WorkflowAgentPublishService.validate_agent_nodes_for_draft_sync(session=session, draft_workflow=workflow)
    return workflow, retirement_candidates


def _author(account: Account | None) -> dict[str, str] | None:
    """Project only editor-visible author fields while the read session is open."""
    return {"id": account.id, "name": account.name, "email": account.email} if account else None


def require_editor_app(session: Session, scope: AppRequestContext, *, for_update: bool = False) -> App:
    """Recheck workspace visibility and mode in the write transaction after any lease wait."""
    app = find_console_app(session, workspace_id=scope.tenant_id, app_id=scope.app_id, for_update=for_update)
    if app is None:
        raise ConsoleAppNotFoundError("App not found.")
    require_app_mode(app.mode, (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW))
    return app


@dataclass(frozen=True, slots=True)
class WorkflowDraftRepository:
    session_factory: sessionmaker[Session]

    def read(self, app: AppRequestContext) -> WorkflowSnapshot | None:
        """Materialize the editor projection without mutating the graph or its revision."""
        with self.session_factory() as session:
            draft = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if draft is None:
                return None
            graph = WorkflowAgentPublishService.project_draft_bindings_to_graph(session=session, draft_workflow=draft)
            snapshot = load_workflow_snapshot(session, draft, graph=graph)
        return snapshot()

    def exists(self, app: AppRequestContext) -> bool:
        """Avoid a lease wait on a known conflict. Save always rechecks under the lock."""
        with self.session_factory() as session:
            return draft_exists(session, tenant_id=app.tenant_id, app_id=app.app_id)

    def save(self, app: AppRequestContext, account_id: str, changes: DraftChanges) -> CommittedDraft:
        """Commit before returning a receipt and a deferred signal with detached sender and draft."""
        # Resolve the tenant key on its own short connection before acquiring the draft row lock.
        encrypt_secret = (
            prepare_token_encryption(app.tenant_id)
            if any(isinstance(variable, SecretVariable) for variable in changes.environment_variable_upserts or ())
            else None
        )
        with self.session_factory(expire_on_commit=False) as session, session.begin():
            sender = require_editor_app(session, app)
            draft, candidates = stage_draft(
                session=session,
                app=sender,
                workflow=lock_draft(session, tenant_id=app.tenant_id, app_id=app.app_id),
                account_id=account_id,
                changes=changes,
                sync_agent_bindings=True,
                encrypt_secret=encrypt_secret,
            )
            receipt = DraftReceipt(draft.unique_hash, draft.updated_at or draft.created_at)

        return committed_draft(sender, draft, candidates, receipt)

    def update_features(self, app: AppRequestContext, account_id: str, features: dict[str, Any]) -> None:
        """Serialize feature-only edits with concurrent graph saves and preserve all variables."""
        with self.session_factory.begin() as session:
            sender = require_editor_app(session, app)
            workflow = lock_draft(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if workflow is None:
                raise ValueError("No draft workflow found.")
            validate_features_structure(mode=sender.mode, tenant_id=app.tenant_id, features=features)
            workflow.features = json.dumps(features)
            workflow.updated_by = account_id
            workflow.updated_at = naive_utc_now()


def committed_draft(sender: App, draft: Workflow, candidates: set[str], receipt: DraftReceipt) -> CommittedDraft:
    """Bind the detached signal payload for the just-committed draft until the service notifies consumers."""

    def notify() -> None:
        """Publish this committed snapshot after releasing the lease and retiring orphaned Agents."""
        app_draft_workflow_was_synced.send(sender, synced_draft_workflow=draft)

    return CommittedDraft(receipt, candidates, notify)


def load_workflow_snapshot(
    session: Session, draft: Workflow, *, graph: dict[str, Any] | None = None
) -> Callable[[], WorkflowSnapshot]:
    """Read related records in scope. Decode variables after closing read sessions to avoid nested key lookups."""
    created_by = _author(draft.get_created_by_account(session=session))
    updated_by = _author(draft.get_updated_by_account(session=session))
    tool_published = draft.get_tool_published(session=session)

    def snapshot() -> WorkflowSnapshot:
        """Materialize loaded fields. Only the editor's draft read overlays Agent bindings."""
        return WorkflowSnapshot(
            id=draft.id,
            unique_hash=draft.unique_hash,
            features=draft.features_dict,
            version=draft.version,
            version_number=draft.version_number,
            marked_name=draft.marked_name,
            marked_comment=draft.marked_comment,
            created_by=created_by,
            created_at=draft.created_at,
            updated_by=updated_by,
            updated_at=draft.updated_at,
            tool_published=tool_published,
            environment_variables=draft.environment_variables,
            conversation_variables=draft.conversation_variables,
            rag_pipeline_variables=draft.rag_pipeline_variables,
            graph=graph if graph is not None else dict(draft.graph_dict),
        )

    return snapshot
