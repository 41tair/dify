"""Bridge version operations to shared graph validation, agent bindings and draft listeners."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow.environment_variables import load_environment_variables, mask_secret_token
from adapters.workflow.graph_credentials import credential_check
from events.app_event import app_draft_workflow_was_synced
from libs.datetime_utils import naive_utc_now
from machinery.context import AppRequestContext
from models import WorkflowRunTriggeredFrom
from repositories.api_workflow_run_repository import APIWorkflowRunRepository
from repositories.workflow.app_versions import read_dsl_revision, require_version_app
from repositories.workflow.upload_file_references import lock_new_workflow_upload_file_references
from repositories.workflow.version_repository import active_version, find_draft_workflow, find_published_version
from services.agent.retirement_service import WorkflowAgentRetirementService
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.errors.app import WorkflowNotFoundError
from services.workflow.draft_validation import validate_features_structure, validate_graph_structure
from services.workflow.graph_check import check_graph
from services.workflow.graph_contracts import WorkflowSnapshot
from services.workflow.reference import WorkflowRef
from services.workflow.version_contracts import DraftTest, ReleaseInputs, RestoredDraft, RevisionKind
from services.workflow_restore import apply_published_workflow_snapshot_to_draft


@dataclass(frozen=True, slots=True)
class VersionOperations:
    sessions: sessionmaker[Session]
    runs: APIWorkflowRunRepository
    retirement: WorkflowAgentRetirementService

    def latest_test(self, app: AppRequestContext) -> DraftTest | None:
        """Use run history ordering across all authors, excluding production runs."""
        rows = self.runs.get_paginated_workflow_runs(
            tenant_id=app.tenant_id, app_id=app.app_id, triggered_from=WorkflowRunTriggeredFrom.DEBUGGING, limit=1
        ).data
        if not rows:
            return None
        run = rows[0]
        return DraftTest(run.status, run.graph_dict, run.created_at)

    def inspect_draft(self, app: AppRequestContext) -> ReleaseInputs | None:
        """Read one scoped pair of snapshots. Keep credential material inside validation."""
        with self.sessions() as session:
            owner = require_version_app(session, app)
            draft = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if draft is None:
                return None
            mode, enable_api, enable_site = owner.mode, owner.enable_api, owner.enable_site
            graph, features, updated_at = draft.graph_dict, draft.features_dict, draft.updated_at
            stored_environment = draft._environment_variables
            published = active_version(session, owner)
            baseline = None
            if published:
                variables = load_environment_variables(
                    tenant_id=app.tenant_id,
                    serialized_variables=published._environment_variables,
                    decrypt_token=mask_secret_token,
                )
                baseline = WorkflowSnapshot(
                    published.graph_dict, published.features_dict, frozenset(v.name for v in variables)
                )

        # Only draft credentials are needed. Release the read transaction before consulting the key provider.
        environment = {
            v.name: v
            for v in load_environment_variables(tenant_id=app.tenant_id, serialized_variables=stored_environment)
        }
        snapshot = WorkflowSnapshot(graph, features, frozenset(environment))
        with self.sessions() as session:
            issues = check_graph(
                snapshot.graph, mode=mode, resources=credential_check(app.tenant_id, environment, session)
            )
        return ReleaseInputs(mode, enable_api, enable_site, updated_at, snapshot, baseline, issues)

    def restore(self, app: AppRequestContext, version_id: str, account_id: str, kind: RevisionKind) -> RestoredDraft:
        """Copy an owned publication under source and draft locks. Reject invalid sources without any writes.

        The transaction commits graph, serialized secrets, upload references and agent bindings together.
        Notify listeners only after commit and agent retirement. Never change the live pointer.
        """
        with self.sessions.begin() as session:
            owner = require_version_app(session, app, lock=True)
            source = find_published_version(
                session, WorkflowRef(owner.tenant_id, owner.id, version_id), for_update=True
            )
            if source is None:
                raise WorkflowNotFoundError("Workflow not found.")
            validate_features_structure(
                mode=owner.mode, tenant_id=owner.tenant_id, features=source.normalized_features_dict
            )
            validate_graph_structure(graph=source.graph_dict)
            draft = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id, for_update=True)
            previous = (draft.graph, draft._conversation_variables) if draft else ()
            draft, created = apply_published_workflow_snapshot_to_draft(
                tenant_id=app.tenant_id,
                app_id=app.app_id,
                source_workflow=source,
                draft_workflow=draft,
                account_id=account_id,
                updated_at_factory=naive_utc_now,
            )
            if created:
                session.add(draft)
            lock_new_workflow_upload_file_references(
                session,
                tenant_id=app.tenant_id,
                previous_payloads=previous,
                current_payloads=(draft.graph, draft._conversation_variables),
            )
            session.flush()
            candidates = WorkflowAgentPublishService.restore_agent_node_bindings_to_draft(
                session=session, source_workflow=source, draft_workflow=draft, account_id=account_id
            )
            session.flush()
            session.expunge(owner)
            session.expunge(draft)

        self.retirement.retire_unowned(tenant_id=app.tenant_id, agent_ids=candidates, account_id=account_id)
        app_draft_workflow_was_synced.send(owner, synced_draft_workflow=draft)
        revision = read_dsl_revision(draft).token if kind is RevisionKind.DSL else draft.unique_hash
        return RestoredDraft(draft.id, revision, draft.updated_at or draft.created_at)
