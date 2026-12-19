"""Bounded reads and generation preparation for authorized Console workflow runs."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.features.file_upload import FileUploadConfigManager
from adapters.app.generation import AppGenerateService
from adapters.files.access import DatabaseFileAccessController
from adapters.workflow.debug_forms import DebugForms
from enums.app import AppMode
from factories import file_factory
from graphon.entities.graph_config import NodeConfigDict
from graphon.file import File
from graphon.model_runtime.utils.encoders import jsonable_encoder
from machinery.context import AppRequestContext, RequestContext
from models import Account, App
from models.workflow import Workflow, WorkflowNodeExecutionModel
from repositories.app.console_repository import console_app_actor, require_console_app
from repositories.workflow.factory import WorkflowRepositoryFactory
from repositories.workflow.run_queries import detach_trace_creator
from repositories.workflow.version_repository import find_draft_workflow
from runtime_contracts.generation import InvokeFrom
from services.app.console_admission import require_app_mode
from services.app.console_generation import DebugOutput
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.workflow.debug import (
    ContainerKind,
    ContainerRun,
    DebugRunMissingError,
    DeliveryTest,
    FormSubmission,
    TriggerExecutionFailedError,
)
from services.workflow.run_queries import WorkflowNodeExecutionTrace
from services.workflow_node_execution_trace_service import node_execution_trace
from services.workflow_service import WorkflowService


@dataclass(frozen=True, slots=True)
class WorkflowDebugRuntime:
    sessions: sessionmaker[Session]
    engine: AppGenerateService
    retrieval: KnowledgeRetriever
    forms: DebugForms
    access: DatabaseFileAccessController

    def generate(
        self,
        context: RequestContext,
        app: AppRequestContext,
        run: Mapping[str, Any] | ContainerRun,
        *,
        mode: AppMode,
        root_node_id: str | None,
    ) -> DebugOutput:
        """Recheck visibility and mode after a poll. Release the read before generation and commit before SSE."""
        with self.sessions(expire_on_commit=False) as session:
            model = require_console_app(session, context, app.app_id)
            require_app_mode(model.mode, (mode,))
            account = console_app_actor(session, context)
            session.commit()
            if isinstance(run, ContainerRun):
                launch = (
                    self.engine.generate_single_loop
                    if run.kind == ContainerKind.LOOP
                    else self.engine.generate_single_iteration
                )
                result = launch(
                    app_model=model,
                    user=account,
                    session=session,
                    node_id=run.node_id,
                    args={"inputs": run.inputs},
                    streaming=True,
                )
            else:
                result = self.engine.generate(
                    app_model=model,
                    user=account,
                    session=session,
                    args=run,
                    invoke_from=InvokeFrom.DEBUGGER,
                    streaming=True,
                    root_node_id=root_node_id,
                )
            session.commit()
            return result

    def draft(self, context: RequestContext, app: AppRequestContext, *, trigger: bool) -> "DraftExecution | None":
        """Capture the admitted app, actor and graph in a short read. Never keep a session during polling."""
        with self.sessions() as session:
            model = require_console_app(session, context, app.app_id)
            require_app_mode(model.mode, (AppMode.WORKFLOW,) if trigger else (AppMode.WORKFLOW, AppMode.ADVANCED_CHAT))
            workflow = find_draft_workflow(session, tenant_id=model.tenant_id, app_id=model.id)
            if workflow is None:
                return None
            account = console_app_actor(session, context)
            return DraftExecution(self, model, account, workflow)

    def last_run(self, app: AppRequestContext, node_id: str) -> WorkflowNodeExecutionTrace:
        """Identify the current draft before asking the configured execution reader for this app and node."""
        with self.sessions() as session:
            workflow = find_draft_workflow(session, tenant_id=app.tenant_id, app_id=app.app_id)
            if workflow is None:
                raise DebugRunMissingError("Workflow not found")
            draft_id = workflow.id
        reader = WorkflowRepositoryFactory.create_api_workflow_node_execution_repository(self.sessions)
        row = reader.get_node_last_execution(
            tenant_id=app.tenant_id, app_id=app.app_id, workflow_id=draft_id, node_id=node_id
        )
        if row is None:
            raise DebugRunMissingError("last run not found")
        return self.trace(row)

    def trace(self, row: WorkflowNodeExecutionModel) -> WorkflowNodeExecutionTrace:
        """Resolve creator data before returning the terminal node, preserving the debugger's raw retry history."""
        with self.sessions() as session:
            return detach_trace_creator(node_execution_trace(row, session=session, process_data=row.process_data_dict))


@dataclass(frozen=True, slots=True)
class DraftExecution:
    runtime: WorkflowDebugRuntime
    app: App
    account: Account
    workflow: Workflow

    def config(self, node_id: str) -> NodeConfigDict:
        """Validate one node on demand so an earlier ready event short-circuits later lookups."""
        return self.workflow.get_node_config_by_id(node_id)

    def _files(self, files: list[dict[str, Any]] | None) -> Sequence[File]:
        """Trust only the captured workflow's tenant and upload policy when rebuilding files."""
        config = FileUploadConfigManager.convert(self.workflow.features_dict, is_vision=False)
        if config is None:
            return []
        return file_factory.build_from_mappings(
            mappings=files or [],
            tenant_id=self.workflow.tenant_id,
            config=config,
            access_controller=self.runtime.access,
        )

    def _run(
        self, node_id: str, inputs: Mapping[str, Any], query: str, files: Sequence[File]
    ) -> WorkflowNodeExecutionModel:
        """Execute the same draft used to resolve inputs before returning the persisted row."""
        return WorkflowService(self.runtime.sessions).run_draft_workflow_node(
            knowledge_retrieval=self.runtime.retrieval,
            app_model=self.app,
            draft_workflow=self.workflow,
            node_id=node_id,
            user_inputs=inputs,
            account=self.account,
            query=query,
            files=files,
        )

    def execute(
        self, node_id: str, inputs: Mapping[str, Any], query: str, files: list[dict[str, Any]] | None
    ) -> WorkflowNodeExecutionTrace:
        """Return the editor trace with creator details for an ordinary single-step run."""
        return self.runtime.trace(self._run(node_id, inputs, query, self._files(files)))

    def trigger_node(self, node_id: str, args: Mapping[str, Any]) -> Mapping[str, Any]:
        """Trigger runs return the raw encoded execution. Only execution failures become a generic error."""
        raw = args.get("files")
        files = self._files(raw if isinstance(raw, list) else None)
        try:
            return jsonable_encoder(self._run(node_id, args.get("inputs") or {}, "", files))
        except Exception as error:
            raise TriggerExecutionFailedError from error

    def form(
        self, node_id: str, inputs: Mapping[str, Any], action: FormSubmission | DeliveryTest | None
    ) -> Mapping[str, Any]:
        """Use the captured workflow and editor for preview, submission or test delivery."""
        return self.runtime.forms.run(self.app, self.account, self.workflow, node_id, inputs, action)
