"""Console workflow debugging. Only detached drafts survive trigger polling."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from constants.trigger import TRIGGER_SCHEDULE_NODE_TYPE
from enums.app import AppMode
from graphon.entities.graph_config import NodeConfigDict
from machinery.context import AppRequestContext, RequestContext
from services.app.console_admission import ConsoleAppAdmission
from services.app.console_generation import DebugOutput
from services.errors.llm import InvokeRateLimitError
from services.trigger.debug_events import TriggerDebugEvent
from services.workflow.run_queries import WorkflowNodeExecutionTrace


class ContainerKind(StrEnum):
    LOOP = "loop"
    ITERATION = "iteration"


@dataclass(frozen=True, slots=True)
class ContainerRun:
    kind: ContainerKind
    node_id: str
    inputs: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class FormSubmission:
    action: str
    form_inputs: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class DeliveryTest:
    method_id: str


class DebugRunMissingError(Exception):
    """A draft or a requested execution is absent from the admitted app."""


class TriggerExecutionFailedError(Exception):
    """A node or multi-trigger execution failed after a successful poll."""


class PreparedDraft(Protocol):
    """A single scoped draft with no open transaction or deferred request lookups."""

    def config(self, node_id: str) -> NodeConfigDict: ...
    def execute(
        self, node_id: str, inputs: Mapping[str, Any], query: str, files: list[dict[str, Any]] | None
    ) -> WorkflowNodeExecutionTrace: ...
    def trigger_node(self, node_id: str, args: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def form(
        self, node_id: str, inputs: Mapping[str, Any], action: FormSubmission | DeliveryTest | None
    ) -> Mapping[str, Any]: ...


class DebugRuntime(Protocol):
    def draft(self, context: RequestContext, app: AppRequestContext, *, trigger: bool) -> PreparedDraft | None: ...
    def generate(
        self,
        context: RequestContext,
        app: AppRequestContext,
        run: Mapping[str, Any] | ContainerRun,
        *,
        mode: AppMode,
        root_node_id: str | None,
    ) -> DebugOutput: ...
    def last_run(self, app: AppRequestContext, node_id: str) -> WorkflowNodeExecutionTrace: ...


class TriggerPolling(Protocol):
    def poll(
        self, *, node_config: NodeConfigDict, tenant_id: str, user_id: str, app_id: str
    ) -> TriggerDebugEvent | None: ...
    def select_events(
        self, *, node_configs: Iterable[NodeConfigDict], tenant_id: str, user_id: str, app_id: str
    ) -> TriggerDebugEvent | None: ...


class WorkflowTasks(Protocol):
    def stop_workflow_task(
        self, *, tenant_id: str, app_id: str, task_id: str, app_mode: AppMode, owner: None
    ) -> bool: ...


class BlockConfigurations(Protocol):
    def get_default_block_configs(self) -> Sequence[Mapping[str, object]]: ...
    def get_default_block_config(
        self, node_type: str, filters: Mapping[str, object] | None = None
    ) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class WorkflowDebug:
    runtime: DebugRuntime
    triggers: TriggerPolling
    admission: ConsoleAppAdmission
    tasks: WorkflowTasks
    blocks: BlockConfigurations

    def start(
        self, context: RequestContext, app: AppRequestContext, run: Mapping[str, Any] | ContainerRun, *, mode: AppMode
    ) -> DebugOutput:
        """Start the admitted draft or container and return its stream after preparation closes."""
        return self.runtime.generate(context, app, run, mode=mode, root_node_id=None)

    def stop(self, context: RequestContext, app_id: str, task_id: str) -> None:
        """Admit a workflow editor before requesting cancellation without a task-owner constraint."""
        mode = self.admission.require_mode(context, app_id, modes=(AppMode.ADVANCED_CHAT, AppMode.WORKFLOW))
        self.tasks.stop_workflow_task(
            tenant_id=context.active_workspace_id, app_id=app_id, task_id=task_id, app_mode=mode, owner=None
        )

    def _draft(self, context: RequestContext, app: AppRequestContext, *, trigger: bool = False) -> PreparedDraft:
        """Keep the editor and trigger diagnostics distinct when no draft has been saved."""
        draft = self.runtime.draft(context, app, trigger=trigger)
        if draft is None:
            raise ValueError("Workflow not found" if trigger else "Workflow not initialized")
        return draft

    def node(
        self,
        context: RequestContext,
        app: AppRequestContext,
        node_id: str,
        *,
        inputs: Mapping[str, Any],
        query: str,
        files: list[dict[str, Any]] | None,
    ) -> WorkflowNodeExecutionTrace:
        """Run one authorized draft node and return its persisted execution, including the creator."""
        return self._draft(context, app).execute(node_id, inputs, query, files)

    def form(
        self,
        context: RequestContext,
        app: AppRequestContext,
        node_id: str,
        inputs: Mapping[str, Any],
        action: FormSubmission | DeliveryTest | None = None,
    ) -> Mapping[str, Any]:
        """Preview the form by default, or submit or deliver it against the same captured draft."""
        return self._draft(context, app).form(node_id, inputs, action)

    def last_run(self, app: AppRequestContext, node_id: str) -> WorkflowNodeExecutionTrace:
        """Read only the admitted draft's last execution or report which resource was absent."""
        return self.runtime.last_run(app, node_id)

    def trigger_node(self, context: RequestContext, app: AppRequestContext, node_id: str) -> Mapping[str, Any] | None:
        """Schedule node tests run immediately. Other node tests wait for the editor's own event."""
        draft = self._draft(context, app, trigger=True)
        config = draft.config(node_id)
        if config["data"].type == TRIGGER_SCHEDULE_NODE_TYPE:
            return draft.trigger_node(node_id, {})
        event = self.triggers.poll(
            node_config=config, tenant_id=app.tenant_id, app_id=app.app_id, user_id=context.account_id
        )
        return draft.trigger_node(node_id, event.workflow_args) if event else None

    def trigger(self, context: RequestContext, app: AppRequestContext, nodes: str | list[str]) -> DebugOutput | None:
        """Poll in request order without a session. Only the first event starts a fresh generation.

        Single-trigger errors propagate. Multi-trigger execution hides internal failure details.
        """
        draft = self._draft(context, app, trigger=True)
        if isinstance(nodes, str):
            event = self.triggers.poll(
                node_config=draft.config(nodes), tenant_id=app.tenant_id, app_id=app.app_id, user_id=context.account_id
            )
        else:
            event = self.triggers.select_events(
                node_configs=(draft.config(node) for node in nodes),
                tenant_id=app.tenant_id,
                app_id=app.app_id,
                user_id=context.account_id,
            )
        if event is None:
            return None
        try:
            return self.runtime.generate(
                context,
                app,
                event.workflow_args,
                mode=AppMode.WORKFLOW,
                root_node_id=nodes if isinstance(nodes, str) else event.node_id,
            )
        except InvokeRateLimitError:
            raise
        except Exception as error:
            if isinstance(nodes, str):
                raise
            raise TriggerExecutionFailedError from error
