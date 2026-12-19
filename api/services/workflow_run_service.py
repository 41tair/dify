"""Read workflow history without retaining persistence models or request-local state."""

from collections.abc import Callable, Mapping
from dataclasses import replace

from domain.rbac.permissions import RBACPermission, RBACResourceScope, app_target
from domain.workflow.tool_execution import WORKFLOW_TOOL_INVOCATION_ID_KEY, WORKFLOW_TOOL_ROOT_APP_ID_KEY
from enums.invocation import WorkflowRunTriggeredFrom
from graphon.enums import WorkflowExecutionStatus, WorkflowNodeExecutionStatus
from machinery.context import AppRequestContext, RequestContext
from services.rbac.admission import RBACAdmission
from services.rbac.contracts import AdmissionDecision, LocatedCheck
from services.rbac.resource_queries import ResourceQueryService
from services.workflow.run_queries import (
    RunHistory,
    RunPage,
    WorkflowNodeExecutionTrace,
    WorkflowRunListArgs,
    WorkflowRunPauseDetails,
    WorkflowRunSnapshot,
)


class ToolSourceDeniedError(Exception):
    """An otherwise visible run invokes a tool from a forbidden source."""


class ToolSourceMissingError(Exception):
    """A workflow tool source is hidden from the caller."""


def _scope(context: RequestContext, app_id: str) -> AppRequestContext:
    """Combine the admitted workspace with the requested app for every history lookup."""
    return AppRequestContext(tenant_id=context.active_workspace_id, app_id=app_id)


def source_access(
    context: RequestContext, app_id: str, *, admission: RBACAdmission, resources: ResourceQueryService
) -> AdmissionDecision:
    """Use plain-app ownership for one source. Disabled RBAC must skip resource reads entirely."""
    tenant_id = context.active_workspace_id

    def checks():
        binding = resources.get_app_agent_binding(tenant_id, app_id)
        yield LocatedCheck(
            RBACPermission.APP_CREATE_AND_MANAGEMENT,
            app_target(app_id, binding, RBACResourceScope.APP),
            lambda tenant, identity: resources.get_app_maintainer(tenant, identity.id),
        )

    return admission.decide(tenant_id, context.account_id, checks())


class WorkflowRunService:
    def __init__(
        self,
        *,
        queries: RunHistory,
        source_access: Callable[[RequestContext, str], AdmissionDecision],
        app_web_url: str,
    ) -> None:
        """Bind history, per-source admission and the deployment's optional public form base URL."""
        self._queries = queries
        self._source_access = source_access
        self._app_web_url = app_web_url

    def get_paginate_advanced_chat_workflow_runs(
        self,
        context: RequestContext,
        *,
        app_id: str,
        args: WorkflowRunListArgs,
        triggered_from: WorkflowRunTriggeredFrom = WorkflowRunTriggeredFrom.DEBUGGING,
    ) -> RunPage:
        """Return the scoped history page with optional message and conversation references."""
        return self._page(context, app_id, args, triggered_from, with_messages=True)

    def get_paginate_workflow_runs(
        self,
        context: RequestContext,
        *,
        app_id: str,
        args: WorkflowRunListArgs,
        triggered_from: WorkflowRunTriggeredFrom = WorkflowRunTriggeredFrom.DEBUGGING,
    ) -> RunPage:
        """Return an admitted history page without chat message queries."""
        return self._page(context, app_id, args, triggered_from, with_messages=False)

    def _page(
        self,
        context: RequestContext,
        app_id: str,
        args: WorkflowRunListArgs,
        triggered_from: WorkflowRunTriggeredFrom,
        *,
        with_messages: bool,
    ) -> RunPage:
        """Apply the original limit and cursor defaults to the scoped run read."""
        return self._queries.page(
            _scope(context, app_id),
            triggered_from=triggered_from,
            limit=int(args.get("limit", 20)),
            last_id=args.get("last_id"),
            status=args.get("status"),
            with_messages=with_messages,
        )

    def get_workflow_run(self, context: RequestContext, *, app_id: str, run_id: str) -> WorkflowRunSnapshot | None:
        """Return the persisted run with creator facts or None outside the admitted scope."""
        return self._queries.detail(_scope(context, app_id), run_id)

    def get_workflow_runs_count(
        self,
        context: RequestContext,
        *,
        app_id: str,
        status: str | None = None,
        time_range: str | None = None,
        triggered_from: WorkflowRunTriggeredFrom = WorkflowRunTriggeredFrom.DEBUGGING,
    ) -> dict[str, int]:
        """Count visible runs using the same trigger filter as pagination."""
        return self._queries.counts(
            _scope(context, app_id), status=status, time_range=time_range, triggered_from=triggered_from
        )

    def get_workflow_run_node_executions(
        self, context: RequestContext, *, app_id: str, run_id: str
    ) -> list[WorkflowNodeExecutionTrace]:
        """Return an empty list for invisible runs. Project cancellation evidence without mutating stored nodes."""
        scope = _scope(context, app_id)
        workflow_run = self._queries.run(scope, run_id)
        if workflow_run is None:
            return []
        traces = self._queries.traces(scope, run_id, parent_id=None)
        if workflow_run.status == WorkflowExecutionStatus.STOPPED:
            # Remote cancellation is asynchronous. Project current evidence into
            # execution_metadata.agent_log on reads instead of rewriting finalized
            # node executions or exposing internal flags in user-facing process_data.
            sent = self._queries.cancellations(scope, run_id)
            for trace in traces:
                if trace.retry_index is None and (cancellation := sent.get(trace.id)) is not None:
                    if trace.status == WorkflowNodeExecutionStatus.PAUSED:
                        trace.status = WorkflowNodeExecutionStatus.FAILED
                        trace.error = trace.error or workflow_run.error or "User requested stop"
                    metadata = dict(trace.execution_metadata or {})
                    agent_log = dict(metadata["agent_log"]) if isinstance(metadata.get("agent_log"), Mapping) else {}
                    agent_log.update(
                        {
                            "invocation_id": cancellation.invocation_id,
                            "external_task_id": cancellation.external_task_id,
                            "cancellation_state": cancellation.cancellation_state,
                            "cancel_request_sent": True,
                        }
                    )
                    metadata["agent_log"] = agent_log
                    trace.execution_metadata = metadata
        return traces

    def get_workflow_tool_node_executions(
        self, context: RequestContext, *, app_id: str, run_id: str, node_execution_id: str
    ) -> list[WorkflowNodeExecutionTrace] | None:
        """Require the root run and every distinct source separately. Never expose internal correlation keys."""
        scope = _scope(context, app_id)
        if self._queries.run(scope, run_id) is None:
            return None
        traces = self._queries.traces(scope, run_id, parent_id=node_execution_id)
        for source in {trace.app_id for trace in traces}:
            decision = self._source_access(context, source)
            if decision is AdmissionDecision.NO_TARGET:
                raise ToolSourceMissingError()
            if decision is AdmissionDecision.FORBIDDEN:
                raise ToolSourceDeniedError()
        for trace in traces:
            if trace.process_data is not None:
                trace.process_data = {
                    key: value
                    for key, value in trace.process_data.items()
                    if key
                    not in (
                        WORKFLOW_TOOL_INVOCATION_ID_KEY,
                        WORKFLOW_TOOL_ROOT_APP_ID_KEY,
                    )
                }
        return traces

    def get_pause_details(self, context: RequestContext, *, workflow_run_id: str) -> WorkflowRunPauseDetails | None:
        """Build public form links for the admitted workspace only when both URL and token are present."""
        details = self._queries.pause(context.active_workspace_id, workflow_run_id)
        if details is None:
            return None
        return replace(
            details,
            paused_nodes=tuple(
                replace(
                    node,
                    backstage_input_url=f"{self._app_web_url.rstrip('/')}/form/{node.form_token}"
                    if node.form_token and self._app_web_url
                    else None,
                )
                for node in details.paused_nodes
            ),
        )
