"""Short-lived workflow run reads over the existing SQL and configurable node repositories."""

import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import contexts
from core.workflow.nodes.human_input.pause_reason import HumanInputRequired
from enums.creator import CreatorUserRole
from enums.invocation import WorkflowRunTriggeredFrom
from graphon.enums import WorkflowExecutionStatus
from machinery.context import AppRequestContext
from models.account import Account
from models.model import EndUser
from models.workflow import WorkflowNodeExecutionTriggeredFrom, WorkflowRun
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from repositories.conversation_access import may_read_conversation_run, original_run_creator
from repositories.sqlalchemy_api_workflow_node_execution_repository import (
    DifyAPISQLAlchemyWorkflowNodeExecutionRepository,
)
from repositories.sqlalchemy_api_workflow_run_repository import DifyAPISQLAlchemyWorkflowRunRepository
from repositories.workflow.scoped_executions import scoped_workflow_run
from services.entities.passport_entities import WebPassportEndUser
from services.workflow.run_queries import (
    NodeOutputRecord,
    RunPage,
    SentExternalCancellation,
    WorkflowNodeExecutionSnapshot,
    WorkflowNodeExecutionTrace,
    WorkflowRunPauseDetails,
    WorkflowRunPausedNode,
    WorkflowRunSnapshot,
)
from services.workflow_node_execution_trace_service import assemble_workflow_node_execution_traces
from services.workflow_pause_service import load_workflow_pause_snapshot


def _snapshot(row: WorkflowRun) -> WorkflowRunSnapshot:
    """Copy only stored fields without resolving model accessors, credentials or the current draft."""
    return WorkflowRunSnapshot(
        id=row.id,
        tenant_id=row.tenant_id,
        app_id=row.app_id,
        workflow_id=row.workflow_id,
        type=row.type,
        created_by_role=row.created_by_role,
        created_by=row.created_by,
        status=row.status,
        created_at=row.created_at,
        version=row.version,
        triggered_from=row.triggered_from,
        task_id=row.task_id,
        graph=row.graph,
        inputs=row.inputs,
        outputs=row.outputs,
        error=row.error,
        elapsed_time=row.elapsed_time,
        total_tokens=row.total_tokens,
        total_steps=row.total_steps,
        finished_at=row.finished_at,
        exceptions_count=row.exceptions_count,
        retry_index=getattr(row, "retry_index", None),
    )


def _account(account: Account | None) -> dict[str, Any] | None:
    """Expose only the creator fields used by public run and trace responses."""
    return {"id": account.id, "name": account.name, "email": account.email} if account is not None else None


def _user(user: EndUser | None) -> dict[str, Any] | None:
    """Copy a resolved end user without retaining a database row."""
    return (
        {"id": user.id, "type": user.type, "is_anonymous": user.is_anonymous, "session_id": user.session_id}
        if user is not None
        else None
    )


def detach_trace_creator(trace: WorkflowNodeExecutionTrace) -> WorkflowNodeExecutionTrace:
    """Replace the resolved account or end user with only public creator fields before the read closes."""
    trace.created_by_account = _account(trace.created_by_account)
    trace.created_by_end_user = _user(trace.created_by_end_user)
    return trace


def read_replay_nodes(
    nodes: DifyAPIWorkflowNodeExecutionRepository, run: WorkflowRun | WorkflowRunSnapshot
) -> Sequence[WorkflowNodeExecutionSnapshot]:
    """Read workflow-run executions only, scoped by persisted tenant, app, workflow and run IDs."""
    return nodes.get_execution_snapshots_by_workflow_run(
        tenant_id=run.tenant_id,
        app_id=run.app_id,
        workflow_id=run.workflow_id,
        workflow_run_id=run.id,
        triggered_from=WorkflowNodeExecutionTriggeredFrom.WORKFLOW_RUN,
    )


class WorkflowRunQueries:
    """Run reads are scoped to the admitted app. Pauses use their existing workspace-only scope."""

    def __init__(
        self,
        *,
        workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository,
        node_executions: DifyAPIWorkflowNodeExecutionRepository,
        session_factory: sessionmaker[Session],
    ) -> None:
        """Bind the same database and configured node store used by history and replay."""
        self._workflow_runs = workflow_runs
        self._node_executions = node_executions
        self._session_factory = session_factory

    def run(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None:
        """Return a detached run or hide missing, cross-app and cross-tenant IDs."""
        row = scoped_workflow_run(self._workflow_runs, scope, run_id)
        return _snapshot(row) if row is not None else None

    def web_owns_run(self, run: WorkflowRunSnapshot, actor: WebPassportEndUser) -> bool:
        """Check live conversation ownership and guest provenance within an admitted Web app."""
        if actor.tenant_id != run.tenant_id:
            return False
        with self._session_factory() as session:
            return may_read_conversation_run(
                session, app_id=run.app_id, user=actor, run_id=run.id, original_end_user_id=run.created_by
            )

    def event_creator(self, run: WorkflowRunSnapshot) -> Mapping[str, object]:
        """For an authorized finish event, return only original creator fields, even after a conversation transfer."""
        with self._session_factory() as session:
            if run.created_by_role == CreatorUserRole.ACCOUNT:
                return _account(session.get(Account, run.created_by)) or {"id": run.created_by}
            creator = original_run_creator(
                session, tenant_id=run.tenant_id, app_id=run.app_id, end_user_id=run.created_by
            )
            if creator is None:
                return {"id": run.created_by}
            return {"id": creator.id, "user": creator.session_id}

    def replay_nodes(self, run: WorkflowRunSnapshot) -> Sequence[WorkflowNodeExecutionSnapshot]:
        """Use the authorized run's persisted workflow and source to select replayable executions."""
        return read_replay_nodes(self._node_executions, run)

    def detail(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot | None:
        """Resolve the stored creator only after a scoped hit. A missing creator stays absent."""
        run = self.run(scope, run_id)
        if run is None:
            return None
        with self._session_factory() as session:
            if run.created_by_role == CreatorUserRole.ACCOUNT:
                return replace(run, created_by_account=_account(session.get(Account, run.created_by)))
            if run.created_by_role == CreatorUserRole.END_USER:
                return replace(run, created_by_end_user=_user(session.get(EndUser, run.created_by)))
            return run

    def page(
        self,
        scope: AppRequestContext,
        *,
        triggered_from: WorkflowRunTriggeredFrom,
        limit: int,
        last_id: str | None,
        status: str | None,
        with_messages: bool,
    ) -> RunPage:
        """Preserve cursor ordering and batch creator and optional conversation lookups after scoped pagination."""
        page = self._workflow_runs.get_paginated_workflow_runs(
            tenant_id=scope.tenant_id,
            app_id=scope.app_id,
            triggered_from=triggered_from,
            limit=limit,
            last_id=last_id,
            status=status,
        )
        rows = [_snapshot(row) for row in page.data]
        account_ids = {row.created_by for row in rows if row.created_by_role == CreatorUserRole.ACCOUNT}
        accounts = {}
        if account_ids:
            with self._session_factory() as session:
                accounts = {
                    account.id: _account(account)
                    for account in session.scalars(select(Account).where(Account.id.in_(account_ids)))
                }
        messages = (
            self._workflow_runs.get_message_refs(app_id=scope.app_id, workflow_run_ids=[row.id for row in rows])
            if with_messages
            else {}
        )
        result = []
        for row in rows:
            message = messages.get(row.id)
            result.append(
                replace(
                    row,
                    created_by_account=accounts.get(row.created_by)
                    if row.created_by_role == CreatorUserRole.ACCOUNT
                    else None,
                    message_id=message.message_id if message else None,
                    conversation_id=message.conversation_id if message else None,
                )
            )
        return RunPage(tuple(result), page.limit, page.has_more)

    def counts(
        self,
        scope: AppRequestContext,
        *,
        triggered_from: WorkflowRunTriggeredFrom,
        status: str | None,
        time_range: str | None,
    ) -> dict[str, int]:
        """Count admitted runs using the same filter and time parser as the existing history repository."""
        return self._workflow_runs.get_workflow_runs_count(
            tenant_id=scope.tenant_id,
            app_id=scope.app_id,
            triggered_from=triggered_from,
            status=status,
            time_range=time_range,
        )

    def outputs(self, scope: AppRequestContext, run_id: str) -> Sequence[NodeOutputRecord]:
        """Copy visible inline node payloads without resolving attachments or agent declarations under SQL."""
        with self._session_factory() as session:
            return DifyAPISQLAlchemyWorkflowNodeExecutionRepository.inspector_outputs(
                session, tenant_id=scope.tenant_id, app_id=scope.app_id, run_id=run_id
            )

    def traces(
        self, scope: AppRequestContext, run_id: str, *, parent_id: str | None
    ) -> list[WorkflowNodeExecutionTrace]:
        """Read an admitted root run or one of its tool invocations and detach all public creator facts."""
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
                detach_trace_creator(trace)
        return traces

    def cancellations(self, scope: AppRequestContext, run_id: str) -> Mapping[str, SentExternalCancellation]:
        """Read cancellation evidence only for the visible stopped run."""
        return self._workflow_runs.get_sent_external_cancellations(
            tenant_id=scope.tenant_id, app_id=scope.app_id, run_id=run_id
        )

    def pause(self, workspace_id: str, run_id: str) -> WorkflowRunPauseDetails | None:
        """Resolve an active checkpoint outside the run lookup transaction, preserving v1 and v2 form ownership."""
        with self._session_factory() as session:
            pause_record = self._workflow_runs.get_pause_record(
                session,
                workspace_id=workspace_id,
                workflow_run_id=run_id,
            )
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
        form_tokens: dict[str, str] = {}
        if legacy_form_ids:
            with self._session_factory() as session:
                form_tokens = self._workflow_runs.get_legacy_form_tokens(session, form_ids=legacy_form_ids)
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
