"""Bind workflow authoring to the same draft, node runner and publisher used by the editor."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from graphon.variables import VariableBase
from libs.datetime_utils import naive_utc_now
from libs.key_providers import prepare_token_encryption
from machinery.context import AppRequestContext
from models import Account
from models.workflow import Workflow, WorkflowDataError
from repositories.workflow.app_versions import require_version_app
from repositories.workflow.draft_repository import draft_exists, lock_draft
from repositories.workflow.run_queries import detach_execution_creators
from repositories.workflow.version_repository import find_draft_workflow
from services.errors.app import ConsoleAppNotFoundError
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.workflow.authoring import EnvironmentEdit, MissingDraftNodeError, PreparedNode, PublishedDraft
from services.workflow.run_queries import WorkflowNodeExecutionTrace
from services.workflow.version_contracts import DraftMissingError
from services.workflow_node_execution_trace_service import terminal_trace
from services.workflow_service import WorkflowService
from services.workflow_variable_reference_validator import advisory_variable_reference_warning


def _draft(session: Session, app: AppRequestContext) -> Workflow:
    draft = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id)
    if draft is None:
        raise DraftMissingError()
    return draft


def _actor(session: Session, app: AppRequestContext, actor_id: str) -> Account:
    """Restore the admitted account's workspace binding for the workflow runtime."""
    account = session.get(Account, actor_id)
    if account is None:
        raise ConsoleAppNotFoundError("account not found")
    account.set_tenant_id_with_session(app.tenant_id, session=session)
    return account


@dataclass(frozen=True, slots=True)
class WorkflowDraftOperations:
    sessions: sessionmaker[Session]
    workflow: WorkflowService
    retrieval: KnowledgeRetriever

    def environment(self, app: AppRequestContext) -> Sequence[VariableBase]:
        """Release the draft read before resolving tenant decryption keys."""
        with self.sessions() as session:
            draft = _draft(session, app)
        return draft.environment_variables

    def edit_environment(
        self, app: AppRequestContext, actor_id: str, edit: EnvironmentEdit, *, new_secret: bool = False
    ) -> None:
        """Resolve new keys before locking and check the latest variables under the draft lock."""
        encrypt = None
        if new_secret:
            with self.sessions() as session:
                if not draft_exists(session, tenant_id=app.tenant_id, app_id=app.app_id):
                    raise DraftMissingError()
            encrypt = prepare_token_encryption(app.tenant_id)
        with self.sessions.begin() as session:
            draft = lock_draft(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if draft is None:
                raise DraftMissingError()
            draft.set_environment_variables(edit(draft.environment_variables), encrypt_secret=encrypt)
            draft.updated_by = actor_id
            draft.updated_at = naive_utc_now()

    def prepare(self, app: AppRequestContext, actor_id: str, node_id: str) -> PreparedNode:
        """Retain a detached draft snapshot while the caller obtains node inputs."""
        with self.sessions() as session:
            draft = _draft(session, app)
            try:
                node = draft.get_node_config_by_id(node_id)
            except WorkflowDataError as exc:
                raise MissingDraftNodeError() from exc
            owner = require_version_app(session, app)
            actor = _actor(session, app, actor_id)

        def execute(inputs: Mapping[str, Any], query: str) -> WorkflowNodeExecutionTrace:
            execution = self.workflow.run_draft_workflow_node(
                knowledge_retrieval=self.retrieval,
                app_model=owner,
                draft_workflow=draft,
                node_id=node_id,
                user_inputs=inputs,
                account=actor,
                query=query,
                reject_unread_inputs=True,
            )
            with self.sessions() as session:
                trace = terminal_trace(execution, session=session, strip_retry_history=False)
                detach_execution_creators(trace)
                return trace

        return PreparedNode(Workflow.get_node_type_from_node_config(node), execute)

    def publish(self, app: AppRequestContext, actor_id: str, name: str, comment: str) -> PublishedDraft:
        """Keep version creation and active-version selection in the same transaction."""
        with self.sessions.begin() as session:
            owner = require_version_app(session, app)
            version = self.workflow.publish_workflow(
                session=session,
                app_model=owner,
                account=_actor(session, app, actor_id),
                marked_name=name,
                marked_comment=comment,
            )
            owner.workflow_id = version.id
            owner.updated_by = actor_id
            owner.updated_at = naive_utc_now()
            return PublishedDraft(version.id, version.created_at, advisory_variable_reference_warning(version.graph))
