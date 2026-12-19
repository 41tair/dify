"""Present historical executions and checkpoints after their scoped database reads have finished."""

import threading
from contextvars import copy_context

import contexts
from core.workflow.nodes.human_input.pause_reason import HumanInputRequired
from graphon.enums import WorkflowExecutionStatus
from machinery.context import AppRequestContext
from repositories.workflow.run_queries import WorkflowRunQueries, creator_record, end_user_record
from services.workflow.run_queries import WorkflowNodeExecutionTrace, WorkflowRunPauseDetails, WorkflowRunPausedNode
from services.workflow_node_execution_trace_service import assemble_workflow_node_execution_traces
from services.workflow_pause_service import load_workflow_pause_snapshot


class WorkflowRunHistory(WorkflowRunQueries):
    """Extend scoped reads for the history port with retry, plugin and Human Input presentation."""

    def traces(
        self, scope: AppRequestContext, run_id: str, *, parent_id: str | None
    ) -> list[WorkflowNodeExecutionTrace]:
        """Read an admitted root run or one of its tool invocations and detach all public creator facts."""
        return copy_context().run(self._assemble_traces, scope, run_id, parent_id)

    def _assemble_traces(
        self, scope: AppRequestContext, run_id: str, parent_id: str | None
    ) -> list[WorkflowNodeExecutionTrace]:
        """Give provider lookups a private cache that is discarded on both success and failure."""
        contexts.plugin_tool_providers.set({})
        contexts.plugin_tool_providers_lock.set(threading.Lock())
        if parent_id is None:
            rows = self._node_executions.get_executions_by_workflow_run(
                tenant_id=scope.tenant_id, app_id=scope.app_id, workflow_run_id=run_id
            )
        else:
            rows = self._node_executions.get_workflow_tool_executions(
                tenant_id=scope.tenant_id, workflow_run_id=run_id, parent_node_execution_id=parent_id
            )
        with self._session_factory() as session:
            traces = assemble_workflow_node_execution_traces(rows, self._node_executions, session=session)
            for trace in traces:
                trace.created_by_account = creator_record(trace.created_by_account)
                trace.created_by_end_user = end_user_record(trace.created_by_end_user)
        return traces

    def pause(self, workspace_id: str, run_id: str) -> WorkflowRunPauseDetails | None:
        """Resolve an active checkpoint outside the run lookup transaction, preserving v1 and v2 form ownership."""
        pause_record = self.pause_record(workspace_id, run_id)
        if pause_record is None:
            return None
        if pause_record.status != WorkflowExecutionStatus.PAUSED or pause_record.pause is None:
            return WorkflowRunPauseDetails(paused_at=None, paused_nodes=())

        snapshot = load_workflow_pause_snapshot(pause_record.pause, session_factory=self._session_factory)
        human_input_reasons: list[HumanInputRequired] = []
        for reason in snapshot.reasons:
            if not isinstance(reason, HumanInputRequired):
                raise NotImplementedError(f"Pause details do not support {type(reason).__name__}")
            human_input_reasons.append(reason)

        legacy_form_ids = [reason.form_id for reason in human_input_reasons if reason.form_version == "1"]
        form_tokens = self.legacy_form_tokens(legacy_form_ids)
        form_tokens.update(
            {
                form_id: prepared.form_token.get_secret_value()
                for form_id, prepared in snapshot.v2_forms.items()
                if prepared.form_token is not None
            }
        )

        return WorkflowRunPauseDetails(
            paused_at=pause_record.pause.paused_at,
            paused_nodes=tuple(
                WorkflowRunPausedNode(
                    node_id=reason.node_id,
                    node_title=reason.node_title,
                    form_id=reason.form_id,
                    form_version=reason.form_version,
                    form_token=form_tokens.get(reason.form_id),
                )
                for reason in human_input_reasons
            ),
        )
