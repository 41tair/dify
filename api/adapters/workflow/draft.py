"""Implement the draft store using the caller-owned draft writer and transactional Agent bindings."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from events.app_event import app_draft_workflow_was_synced
from graphon.variables import SecretVariable
from libs.datetime_utils import naive_utc_now
from libs.key_providers import prepare_token_encryption
from machinery.context import AppRequestContext
from models import App
from models.workflow import Workflow
from repositories.workflow.app_versions import editor_versions
from repositories.workflow.draft_repository import draft_exists, lock_draft, require_editor_app, write_draft
from repositories.workflow.version_repository import find_draft_workflow
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.workflow.draft_contracts import CommittedDraft, DraftChanges, DraftReceipt
from services.workflow.draft_validation import validate_features_structure, validate_graph_structure
from services.workflow.version_contracts import EditorVersion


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
    if not changes.graph_only or workflow is None:
        validate_features_structure(mode=app.mode, tenant_id=app.tenant_id, features=changes.features)
    validate_graph_structure(changes.graph)

    workflow = write_draft(
        session=session,
        app=app,
        workflow=workflow,
        account_id=account_id,
        changes=changes,
        encrypt_secret=encrypt_secret,
    )
    retirement_candidates: set[str] = set()
    if sync_agent_bindings:
        retirement_candidates = WorkflowAgentPublishService.sync_agent_bindings_for_draft(
            session=session,
            draft_workflow=workflow,
            account_id=account_id,
        )
        WorkflowAgentPublishService.validate_agent_nodes_for_draft_sync(session=session, draft_workflow=workflow)
    return workflow, retirement_candidates


@dataclass(frozen=True, slots=True)
class WorkflowDraftStore:
    session_factory: sessionmaker[Session]

    def read(self, app: AppRequestContext) -> EditorVersion | None:
        """Materialize the editor projection without mutating the graph or its revision."""
        with self.session_factory() as session:
            draft = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if draft is None:
                return None
            # Hash the stored graph before applying the editor-only Agent overlay.
            version = editor_versions(session, [draft])[0]
            graph = WorkflowAgentPublishService.project_draft_bindings_to_graph(session=session, draft_workflow=draft)
            return replace(version, graph=graph)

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

        def notify() -> None:
            """Publish this committed snapshot after releasing the lease and retiring orphaned Agents."""
            app_draft_workflow_was_synced.send(sender, synced_draft_workflow=draft)

        return CommittedDraft(receipt, candidates, notify)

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
