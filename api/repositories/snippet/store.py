import json
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.agent_retirement import retire_unowned_workflow_agents
from libs.helper import escape_like_pattern
from models import TagBinding
from models.agent import (
    WORKFLOW_ONLY_AGENT_SOURCES,
    Agent,
    AgentScope,
    AgentStatus,
    WorkflowAgentBindingType,
    WorkflowAgentNodeBinding,
)
from models.model import UploadFile
from models.snippet import CustomizedSnippet, SnippetType
from models.tools import WorkflowToolProvider
from models.workflow import (
    Workflow,
    WorkflowAppLog,
    WorkflowArchiveLog,
    WorkflowDraftVariable,
    WorkflowDraftVariableFile,
    WorkflowKind,
    WorkflowNodeExecutionModel,
    WorkflowRun,
    WorkflowType,
)
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from repositories.file.upload_file_repository import lock_and_validate_owned_upload_files_in_session
from repositories.snippet.draft_owner_repository import require_snippet_id
from repositories.workflow.upload_file_references import lock_new_workflow_upload_file_references
from services.errors.app import IsDraftWorkflowError, WorkflowHashNotEqualError, WorkflowNotFoundError
from services.errors.workflow_service import DraftWorkflowDeletionError, WorkflowInUseError
from services.snippet.policy import validate_snippet_graph_forbidden_nodes
from services.tag_application_service import TagTargetQuery
from services.workflow_restore import apply_published_workflow_snapshot_to_draft


def snippet_image_upload_file_id(icon_info: object) -> str | None:
    if not isinstance(icon_info, Mapping) or icon_info.get("icon_type") != "image":
        return None
    icon = icon_info.get("icon")
    return icon if isinstance(icon, str) and icon else None


def find_snippet_workflow(session: Session, snippet: CustomizedSnippet, workflow_id: str | None) -> Workflow | None:
    """Never follow a workflow pointer across a workspace, snippet or workflow kind."""
    if not workflow_id:
        return None
    return session.scalar(
        select(Workflow).where(
            Workflow.tenant_id == snippet.tenant_id,
            Workflow.app_id == snippet.id,
            Workflow.kind == WorkflowKind.SNIPPET.value,
            Workflow.id == workflow_id,
        )
    )


class SnippetRepository:
    """Workspace-scoped snippet rows and workflow mutations, including caller-owned import transactions."""

    def __init__(
        self,
        session_maker: sessionmaker[Session],
        *,
        session: Session | None = None,
        node_executions: DifyAPIWorkflowNodeExecutionRepository,
    ) -> None:
        """Initialize SnippetRepository with repository dependencies."""
        self._session = session
        self._session_maker = session_maker
        self._node_execution_service_repo = node_executions

    def with_session(self, session: Session) -> "SnippetRepository":
        """Bind this service's transaction ownership to a caller-provided session."""
        return SnippetRepository(
            session_maker=self._session_maker,
            session=session,
            node_executions=self._node_execution_service_repo,
        )

    @contextmanager
    def _session_scope(self) -> Generator[Session]:
        current_session = self._session
        if current_session is not None:
            yield current_session
            return

        with self._session_maker(expire_on_commit=False) as session:
            yield session

    def _commit_if_owned(self, session: Session) -> None:
        if self._session is None:
            session.commit()

    @staticmethod
    def _snippet_kind_filter():
        """Match snippet workflows by business kind."""
        return Workflow.kind == WorkflowKind.SNIPPET.value

    @staticmethod
    def _delete_draft_variable_files(*, session: Session, snippet: CustomizedSnippet) -> tuple[str, ...]:
        """Stage file row removal and return storage keys for post-commit cleanup."""
        file_ids = list(
            session.scalars(
                select(WorkflowDraftVariable.file_id).where(
                    WorkflowDraftVariable.app_id == snippet.id,
                    WorkflowDraftVariable.file_id.is_not(None),
                )
            ).all()
        )
        if not file_ids:
            return ()

        file_records = session.execute(
            select(WorkflowDraftVariableFile.id, WorkflowDraftVariableFile.upload_file_id, UploadFile.key)
            .join(UploadFile, UploadFile.id == WorkflowDraftVariableFile.upload_file_id)
            .where(
                UploadFile.tenant_id == snippet.tenant_id,
                WorkflowDraftVariableFile.tenant_id == snippet.tenant_id,
                WorkflowDraftVariableFile.app_id == snippet.id,
                WorkflowDraftVariableFile.id.in_(file_ids),
            )
        ).all()
        upload_file_ids = [upload_id for _, upload_id, _ in file_records]
        if upload_file_ids:
            session.execute(
                delete(UploadFile)
                .where(UploadFile.tenant_id == snippet.tenant_id, UploadFile.id.in_(upload_file_ids))
                .execution_options(synchronize_session=False)
            )
        session.execute(
            delete(WorkflowDraftVariableFile)
            .where(
                WorkflowDraftVariableFile.tenant_id == snippet.tenant_id,
                WorkflowDraftVariableFile.app_id == snippet.id,
                WorkflowDraftVariableFile.id.in_(file_ids),
            )
            .execution_options(synchronize_session=False)
        )

        return tuple(key for _, _, key in file_records)

    # --- CRUD Operations ---

    def get_snippets(
        self,
        *,
        tenant_id: str,
        session: Session,
        page: int = 1,
        limit: int = 20,
        keyword: str | None = None,
        is_published: bool | None = None,
        creators: list[str] | None = None,
        tag_ids: list[str] | None = None,
        tags: TagTargetQuery,
    ) -> tuple[Sequence[CustomizedSnippet], int, bool]:
        """
        Get paginated list of snippets with optional search.

        :param tenant_id: Tenant ID
        :param page: Page number (1-indexed)
        :param limit: Number of items per page
        :param keyword: Optional search keyword for name/description
        :param is_published: Optional filter by published status (True/False/None for all)
        :param creators: Optional filter by creator account IDs
        :param tag_ids: Optional filter by tag IDs
        :return: Tuple of (snippets list, total count, has_more flag)
        """
        stmt = (
            select(CustomizedSnippet)
            .where(CustomizedSnippet.tenant_id == tenant_id)
            .order_by(CustomizedSnippet.created_at.desc())
        )

        if keyword:
            escaped_keyword = escape_like_pattern(keyword)
            stmt = stmt.where(
                CustomizedSnippet.name.ilike(f"%{escaped_keyword}%", escape="\\")
                | CustomizedSnippet.description.ilike(f"%{escaped_keyword}%", escape="\\")
            )

        if is_published is not None:
            stmt = stmt.where(CustomizedSnippet.is_published == is_published)

        if creators:
            stmt = stmt.where(CustomizedSnippet.created_by.in_(creators))

        if tag_ids:
            target_ids = tags.find_target_ids(tag_type="snippet", tenant_id=tenant_id, tag_ids=tag_ids, match_all=True)
            if target_ids:
                stmt = stmt.where(CustomizedSnippet.id.in_(target_ids))
            else:
                return [], 0, False

        # Get total count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = session.scalar(count_stmt) or 0

        # Apply pagination
        stmt = stmt.limit(limit + 1).offset((page - 1) * limit)
        snippets = list(session.scalars(stmt).all())

        has_more = len(snippets) > limit
        if has_more:
            snippets = snippets[:-1]

        return snippets, total, has_more

    def get_snippet_by_id(
        self,
        *,
        snippet_id: str,
        tenant_id: str,
        lock: bool = False,
    ) -> CustomizedSnippet | None:
        """
        Get snippet by ID with tenant isolation.

        :param snippet_id: Snippet ID
        :param tenant_id: Tenant ID
        :param lock: In a write transaction, lock and refresh any earlier snapshot before mutation.
        :return: CustomizedSnippet or None
        """
        with self._session_scope() as session:
            stmt = select(CustomizedSnippet).where(
                CustomizedSnippet.id == snippet_id,
                CustomizedSnippet.tenant_id == tenant_id,
            )
            if lock:
                stmt = stmt.with_for_update().execution_options(populate_existing=True)
            return session.scalar(stmt)

    def create_snippet(
        self,
        *,
        tenant_id: str,
        name: str,
        description: str | None,
        snippet_type: SnippetType,
        icon_info: dict | None,
        input_fields: list[dict] | None,
        account_id: str,
    ) -> CustomizedSnippet:
        """
        Create a new snippet.

        :param tenant_id: Tenant ID
        :param name: Snippet name
        :param description: Snippet description
        :param snippet_type: Type of snippet (node or group)
        :param icon_info: Icon information
        :param input_fields: Input field definitions
        :param account_id: Creator account
        :return: Created CustomizedSnippet
        """
        snippet = CustomizedSnippet(
            tenant_id=tenant_id,
            name=name,
            description=description or "",
            type=snippet_type.value,
            icon_info=icon_info,
            input_fields=json.dumps(input_fields) if input_fields else None,
            created_by=account_id,
        )

        with self._session_scope() as session:
            session.add(snippet)
            session.flush()
            image_file_id = snippet_image_upload_file_id(icon_info)
            if image_file_id is not None:
                lock_and_validate_owned_upload_files_in_session(
                    session,
                    tenant_id=tenant_id,
                    upload_file_ids=(image_file_id,),
                )
            self._commit_if_owned(session)

        return snippet

    @staticmethod
    def update_snippet(
        *,
        session: Session,
        snippet: CustomizedSnippet,
        account_id: str,
        data: dict,
    ) -> CustomizedSnippet:
        """
        Update snippet attributes.

        :param session: Database session
        :param snippet: Snippet to update
        :param account_id: ID of account making the update
        :param data: Dictionary of fields to update
        :return: Updated CustomizedSnippet
        """
        locked = session.scalar(
            select(CustomizedSnippet)
            .where(CustomizedSnippet.id == snippet.id, CustomizedSnippet.tenant_id == snippet.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            raise ValueError("Snippet not found")
        snippet = locked
        previous_image_id = snippet_image_upload_file_id(snippet.icon_info)

        if "name" in data:
            snippet.name = data["name"]

        if "description" in data:
            snippet.description = data["description"]

        if "icon_info" in data:
            current_image_id = snippet_image_upload_file_id(data["icon_info"])
            if current_image_id is not None and current_image_id != previous_image_id:
                lock_and_validate_owned_upload_files_in_session(
                    session,
                    tenant_id=snippet.tenant_id,
                    upload_file_ids=(current_image_id,),
                )
            snippet.icon_info = data["icon_info"]

        snippet.updated_by = account_id
        snippet.updated_at = datetime.now(UTC).replace(tzinfo=None)

        session.add(snippet)
        return snippet

    @staticmethod
    def delete_snippet(
        *,
        session: Session,
        snippet: CustomizedSnippet,
        account_id: str | None = None,
    ) -> tuple[str, ...]:
        """Stage Snippet deletion in the caller's transaction.

        Workflow rows and all of their binding owners are deleted in that
        transaction. A single ``after_commit`` callback performs Agent
        retirement, so rollback does not trigger cleanup.

        :param session: Database session
        :param snippet: Snippet to delete
        :return: Draft file storage keys for cleanup after commit
        """
        from models.evaluation import EvaluationTargetType
        from services.evaluation_service import EvaluationService

        EvaluationService.stage_target_evaluation_cleanup(
            session=session,
            tenant_id=snippet.tenant_id,
            target_type=EvaluationTargetType.SNIPPETS.value,
            target_id=snippet.id,
        )
        keys = SnippetRepository._delete_draft_variable_files(session=session, snippet=snippet)
        candidate_agent_ids = {
            agent_id
            for agent_id in session.scalars(
                select(WorkflowAgentNodeBinding.agent_id).where(
                    WorkflowAgentNodeBinding.tenant_id == snippet.tenant_id,
                    WorkflowAgentNodeBinding.app_id == snippet.id,
                    WorkflowAgentNodeBinding.binding_type == WorkflowAgentBindingType.INLINE_AGENT,
                    WorkflowAgentNodeBinding.agent_id.is_not(None),
                )
            ).all()
            if agent_id
        }
        candidate_agent_ids.update(
            session.scalars(
                select(Agent.id).where(
                    Agent.tenant_id == snippet.tenant_id,
                    Agent.app_id == snippet.id,
                    Agent.scope == AgentScope.WORKFLOW_ONLY,
                    Agent.source.in_(WORKFLOW_ONLY_AGENT_SOURCES),
                    Agent.status == AgentStatus.ACTIVE,
                )
            ).all()
        )
        if candidate_agent_ids:
            tenant_id = snippet.tenant_id

            def collect_agent_resources(_session: Session) -> None:
                retire_unowned_workflow_agents(
                    tenant_id=tenant_id,
                    agent_ids=candidate_agent_ids,
                    account_id=account_id,
                )

            event.listen(session, "after_commit", collect_agent_resources, once=True)

        session.execute(
            delete(WorkflowAgentNodeBinding)
            .where(
                WorkflowAgentNodeBinding.tenant_id == snippet.tenant_id,
                WorkflowAgentNodeBinding.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowDraftVariable)
            .where(WorkflowDraftVariable.app_id == snippet.id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowToolProvider)
            .where(
                WorkflowToolProvider.tenant_id == snippet.tenant_id,
                WorkflowToolProvider.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowAppLog)
            .where(
                WorkflowAppLog.tenant_id == snippet.tenant_id,
                WorkflowAppLog.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowArchiveLog)
            .where(
                WorkflowArchiveLog.tenant_id == snippet.tenant_id,
                WorkflowArchiveLog.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowNodeExecutionModel)
            .where(
                WorkflowNodeExecutionModel.tenant_id == snippet.tenant_id,
                WorkflowNodeExecutionModel.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(WorkflowRun)
            .where(
                WorkflowRun.tenant_id == snippet.tenant_id,
                WorkflowRun.app_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(Workflow)
            .where(
                Workflow.tenant_id == snippet.tenant_id,
                Workflow.app_id == snippet.id,
                SnippetRepository._snippet_kind_filter(),
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(TagBinding)
            .where(
                TagBinding.tenant_id == snippet.tenant_id,
                TagBinding.target_id == snippet.id,
            )
            .execution_options(synchronize_session=False)
        )
        session.delete(snippet)
        return keys

    # --- Workflow Operations ---

    def get_draft_workflow(self, snippet: CustomizedSnippet) -> Workflow | None:
        """
        Get draft workflow for snippet.

        :param snippet: CustomizedSnippet instance
        :return: Draft Workflow or None
        """
        with self._session_scope() as session:
            stmt = select(Workflow).where(
                Workflow.tenant_id == snippet.tenant_id,
                Workflow.app_id == snippet.id,
                self._snippet_kind_filter(),
                Workflow.version == "draft",
            )
            return session.scalar(stmt)

    def _lock_draft_workflow(self, session: Session, snippet: CustomizedSnippet) -> Workflow | None:
        """Serialize first saves on their owning snippet even before a draft row exists."""
        require_snippet_id(session, workspace_id=snippet.tenant_id, snippet_id=snippet.id, lock=True)
        return session.scalar(
            select(Workflow)
            .where(
                Workflow.tenant_id == snippet.tenant_id,
                Workflow.app_id == snippet.id,
                self._snippet_kind_filter(),
                Workflow.version == Workflow.VERSION_DRAFT,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def get_published_workflow(self, snippet: CustomizedSnippet) -> Workflow | None:
        """
        Get published workflow for snippet.

        :param snippet: CustomizedSnippet instance
        :return: Published Workflow or None
        """
        if not snippet.workflow_id:
            return None

        with self._session_scope() as session:
            return find_snippet_workflow(session, snippet, snippet.workflow_id)

    def get_published_workflow_by_id(self, snippet: CustomizedSnippet, workflow_id: str) -> Workflow | None:
        """
        Get a published workflow snapshot by ID for snippet history restore.

        :param snippet: CustomizedSnippet instance
        :param workflow_id: Workflow ID
        :return: Published Workflow or None
        :raises IsDraftWorkflowError: If the workflow ID points to a draft workflow
        """
        with self._session_scope() as session:
            workflow = find_snippet_workflow(session, snippet, workflow_id)
        if not workflow:
            return None
        if workflow.version == Workflow.VERSION_DRAFT:
            raise IsDraftWorkflowError("source workflow must be published")
        return workflow

    def sync_draft_workflow(
        self,
        *,
        snippet: CustomizedSnippet,
        graph: dict,
        unique_hash: str | None,
        account_id: str,
        input_fields: list[dict] | None = None,
        sync_agent_bindings: bool = True,
    ) -> Workflow:
        """
        Sync draft workflow for snippet.

        Snippet workflows do not persist environment variables (always empty) or
        conversation variables (always empty).

        :param snippet: CustomizedSnippet instance
        :param graph: Workflow graph configuration
        :param unique_hash: Hash for conflict detection
        :param account_id: str making the change
        :param input_fields: Input fields for snippet
        :return: Synced Workflow
        :raises WorkflowHashNotEqualError: If hash mismatch
        """
        validate_snippet_graph_forbidden_nodes(graph)

        from services.agent.workflow_publish_service import WorkflowAgentPublishService

        retirement_candidates: set[str] = set()
        with self._session_scope() as session:
            workflow = self._lock_draft_workflow(session, snippet)
            if workflow and workflow.unique_hash != unique_hash:
                raise WorkflowHashNotEqualError()

            previous_payloads = (workflow.graph, workflow._conversation_variables) if workflow else ()
            serialized_graph = json.dumps(graph)
            # Validate before dirtying a bound Workflow. The file lookup can
            # autoflush, so the proposed graph must not be persisted beforehand.
            lock_new_workflow_upload_file_references(
                session,
                tenant_id=snippet.tenant_id,
                previous_payloads=previous_payloads,
                current_payloads=(serialized_graph,),
            )
            if workflow is None:
                workflow = Workflow(
                    tenant_id=snippet.tenant_id,
                    app_id=snippet.id,
                    _features="{}",
                    type=WorkflowType.WORKFLOW,
                    kind=WorkflowKind.SNIPPET,
                    version=Workflow.VERSION_DRAFT,
                    graph=serialized_graph,
                    created_by=account_id,
                    _environment_variables=[],
                    _conversation_variables=[],
                )
            else:
                workflow.graph = serialized_graph
                workflow.type = WorkflowType.WORKFLOW
                workflow.kind = WorkflowKind.SNIPPET
                workflow.updated_by = account_id
                workflow.updated_at = datetime.now(UTC).replace(tzinfo=None)
                workflow.environment_variables = []
                workflow.conversation_variables = []

            if input_fields is not None:
                snippet.input_fields = json.dumps(input_fields)
                snippet.updated_by = account_id
                snippet.updated_at = datetime.now(UTC).replace(tzinfo=None)

            session.add(workflow)
            session.add(snippet)
            if sync_agent_bindings:
                session.flush()
                retirement_candidates = WorkflowAgentPublishService.sync_agent_bindings_for_draft(
                    session=session,
                    draft_workflow=workflow,
                    account_id=account_id,
                )
                WorkflowAgentPublishService.validate_agent_nodes_for_draft_sync(
                    session=session,
                    draft_workflow=workflow,
                )
            self._commit_if_owned(session)
        if self._session is None:
            retire_unowned_workflow_agents(
                tenant_id=snippet.tenant_id,
                agent_ids=retirement_candidates,
                account_id=account_id,
            )
        return workflow

    def restore_published_workflow_to_draft(
        self,
        *,
        snippet: CustomizedSnippet,
        workflow_id: str,
        account_id: str,
    ) -> Workflow:
        """
        Restore a published snippet workflow snapshot into the draft workflow.

        :param snippet: CustomizedSnippet instance
        :param workflow_id: Published workflow ID
        :param account_id: str making the change
        :return: Restored draft Workflow
        :raises WorkflowNotFoundError: If the source workflow does not exist
        :raises IsDraftWorkflowError: If the source workflow is a draft
        :raises ValueError: If the restored graph is invalid for snippets
        """
        source_workflow = self.get_published_workflow_by_id(snippet=snippet, workflow_id=workflow_id)
        if not source_workflow:
            raise WorkflowNotFoundError("Workflow not found.")

        validate_snippet_graph_forbidden_nodes(source_workflow.graph_dict)

        with self._session_scope() as session:
            draft_workflow = self._lock_draft_workflow(session, snippet)
            previous_payloads = (draft_workflow.graph, draft_workflow._conversation_variables) if draft_workflow else ()
            lock_new_workflow_upload_file_references(
                session,
                tenant_id=snippet.tenant_id,
                previous_payloads=previous_payloads,
                current_payloads=(source_workflow.graph, source_workflow._conversation_variables),
            )
            draft_workflow, _is_new_draft = apply_published_workflow_snapshot_to_draft(
                tenant_id=snippet.tenant_id,
                app_id=snippet.id,
                source_workflow=source_workflow,
                draft_workflow=draft_workflow,
                account_id=account_id,
                updated_at_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
            )
            session.add(draft_workflow)
            session.flush()
            from services.agent.workflow_publish_service import WorkflowAgentPublishService

            retirement_candidates = WorkflowAgentPublishService.restore_agent_node_bindings_to_draft(
                session=session,
                source_workflow=source_workflow,
                draft_workflow=draft_workflow,
                account_id=account_id,
            )
            self._commit_if_owned(session)
        if self._session is None:
            retire_unowned_workflow_agents(
                tenant_id=snippet.tenant_id,
                agent_ids=retirement_candidates,
                account_id=account_id,
            )
        return draft_workflow

    def publish_workflow(
        self,
        *,
        session: Session,
        snippet: CustomizedSnippet,
        account_id: str,
    ) -> Workflow:
        """
        Publish the draft workflow as a new version.

        :param session: Database session
        :param snippet: CustomizedSnippet instance
        :param account_id: str making the change
        :return: Published Workflow
        :raises ValueError: If no draft workflow exists
        """
        draft_workflow_stmt = (
            select(Workflow)
            .where(
                Workflow.tenant_id == snippet.tenant_id,
                Workflow.app_id == snippet.id,
                self._snippet_kind_filter(),
                Workflow.version == "draft",
            )
            .with_for_update()
        )
        draft_workflow = session.scalar(draft_workflow_stmt)
        if not draft_workflow:
            raise ValueError("No valid workflow found.")

        validate_snippet_graph_forbidden_nodes(draft_workflow.graph_dict)

        from core.workflow.llm_environment_variable import validate_llm_environment_model_references

        validate_llm_environment_model_references(
            graph=draft_workflow.graph_dict,
            environment_variables=draft_workflow.environment_variables,
        )

        from services.agent.workflow_publish_service import WorkflowAgentPublishService

        WorkflowAgentPublishService.validate_agent_nodes_for_publish(
            session=session,
            draft_workflow=draft_workflow,
        )

        # Create new published workflow
        workflow = Workflow.new(
            tenant_id=snippet.tenant_id,
            app_id=snippet.id,
            type=WorkflowType.WORKFLOW.value,
            version=str(datetime.now(UTC).replace(tzinfo=None)),
            graph=draft_workflow.graph,
            features=draft_workflow.features,
            created_by=account_id,
            environment_variables=[],
            conversation_variables=[],
            rag_pipeline_variables=draft_workflow.rag_pipeline_variables,
            kind=WorkflowKind.SNIPPET.value,
        )
        lock_new_workflow_upload_file_references(
            session,
            tenant_id=snippet.tenant_id,
            current_payloads=(workflow.graph, workflow._conversation_variables),
        )
        session.add(workflow)
        WorkflowAgentPublishService.copy_agent_node_bindings_to_published(
            session=session,
            draft_workflow=draft_workflow,
            published_workflow=workflow,
        )

        # Update snippet version
        snippet.version += 1
        snippet.is_published = True
        snippet.workflow_id = workflow.id
        snippet.updated_by = account_id
        session.add(snippet)

        return workflow

    def get_all_published_workflows(
        self,
        *,
        session: Session,
        snippet: CustomizedSnippet,
        page: int,
        limit: int,
    ) -> tuple[Sequence[Workflow], bool]:
        """
        Get all published workflow versions for snippet.

        :param session: Database session
        :param snippet: CustomizedSnippet instance
        :param page: Page number
        :param limit: Items per page
        :return: Tuple of (workflows list, has_more flag)
        """
        if not snippet.workflow_id:
            return [], False

        stmt = (
            select(Workflow)
            .where(
                Workflow.app_id == snippet.id,
                self._snippet_kind_filter(),
                Workflow.version != "draft",
            )
            .order_by(Workflow.version.desc())
            .limit(limit + 1)
            .offset((page - 1) * limit)
        )

        workflows = list(session.scalars(stmt).all())
        has_more = len(workflows) > limit
        if has_more:
            workflows = workflows[:-1]

        return workflows, has_more

    def update_workflow(
        self,
        *,
        session: Session,
        snippet: CustomizedSnippet,
        workflow_id: str,
        account_id: str,
        data: dict[str, Any],
    ) -> Workflow | None:
        """
        Update a published snippet workflow version's display metadata.

        :param session: Database session
        :param snippet: CustomizedSnippet instance
        :param workflow_id: Workflow ID
        :param account_id: str making the change
        :param data: Dictionary containing fields to update
        :return: Updated workflow or None if not found
        """
        stmt = select(Workflow).where(
            Workflow.id == workflow_id,
            Workflow.tenant_id == snippet.tenant_id,
            Workflow.app_id == snippet.id,
            self._snippet_kind_filter(),
            Workflow.version != Workflow.VERSION_DRAFT,
        )
        workflow = session.scalar(stmt)
        if not workflow:
            return None

        allowed_fields = {"marked_name", "marked_comment"}
        for field, value in data.items():
            if field in allowed_fields:
                setattr(workflow, field, value)

        workflow.updated_by = account_id
        workflow.updated_at = datetime.now(UTC).replace(tzinfo=None)
        session.add(workflow)
        return workflow

    def delete_workflow(
        self,
        *,
        session: Session,
        snippet: CustomizedSnippet,
        workflow_id: str,
    ) -> bool:
        """
        Delete a published snippet workflow version.

        :param session: Database session
        :param snippet: CustomizedSnippet instance
        :param workflow_id: Workflow ID
        :return: True if successful
        :raises: ValueError if workflow not found
        :raises: WorkflowInUseError if workflow is the snippet's active version or published as a tool
        :raises: DraftWorkflowDeletionError if workflow is a draft version
        """
        stmt = select(Workflow).where(
            Workflow.id == workflow_id,
            Workflow.tenant_id == snippet.tenant_id,
            Workflow.app_id == snippet.id,
            self._snippet_kind_filter(),
        )
        workflow = session.scalar(stmt)
        if not workflow:
            raise ValueError(f"Workflow with ID {workflow_id} not found")

        if workflow.version == Workflow.VERSION_DRAFT:
            raise DraftWorkflowDeletionError("Cannot delete draft workflow versions")

        if snippet.workflow_id == workflow.id:
            raise WorkflowInUseError(f"Cannot delete workflow that is currently in use by snippet '{snippet.id}'")

        tool_provider = session.scalar(
            select(WorkflowToolProvider).where(
                WorkflowToolProvider.tenant_id == snippet.tenant_id,
                WorkflowToolProvider.app_id == snippet.id,
                WorkflowToolProvider.version == workflow.version,
            )
        )
        if tool_provider:
            raise WorkflowInUseError("Cannot delete workflow that is published as a tool")

        session.delete(workflow)
        return True

    # --- Node Execution Operations ---

    def get_snippet_node_last_run(
        self,
        *,
        snippet: CustomizedSnippet,
        workflow: Workflow,
        node_id: str,
    ) -> WorkflowNodeExecutionModel | None:
        """
        Get the most recent execution for a specific node in a snippet workflow.

        :param snippet: CustomizedSnippet instance
        :param workflow: Workflow instance
        :param node_id: Node identifier
        :return: WorkflowNodeExecutionModel or None
        """
        return self._node_execution_service_repo.get_node_last_execution(
            tenant_id=snippet.tenant_id,
            app_id=snippet.id,
            workflow_id=workflow.id,
            node_id=node_id,
        )
