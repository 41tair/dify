"""Expand persisted node executions into public terminal and retry trace records."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from domain.workflow.retry_history import (
    RETRY_HISTORY_PROCESS_DATA_KEY,
    WorkflowNodeRetryAttempt,
    parse_process_data,
)
from libs.helper import to_timestamp
from models.workflow import WorkflowNodeExecutionModel
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from services.variable_truncator import VariableTruncator
from services.workflow.run_queries import WorkflowNodeExecutionTrace

logger = logging.getLogger(__name__)


def assemble_workflow_node_execution_traces(
    executions: Sequence[WorkflowNodeExecutionModel],
    repository: DifyAPIWorkflowNodeExecutionRepository,
    *,
    session: Session,
) -> list[WorkflowNodeExecutionTrace]:
    """Expand valid persisted retry attempts before each terminal execution."""
    # Read offloaded histories before the first creator lookup starts a SQL transaction.
    histories = [
        _parse_retry_attempts(execution, _load_full_process_data(execution, repository)) for execution in executions
    ]
    traces: list[WorkflowNodeExecutionTrace] = []
    for execution, attempts in zip(executions, histories, strict=True):
        traces.extend(_expand_execution(execution, attempts, session=session))
    return traces


def _expand_execution(
    execution: WorkflowNodeExecutionModel,
    retry_attempts: Sequence[WorkflowNodeRetryAttempt],
    *,
    session: Session,
) -> list[WorkflowNodeExecutionTrace]:
    terminal_metadata = execution.execution_metadata_dict
    traces = [_retry_trace(execution, attempt, terminal_metadata, session=session) for attempt in retry_attempts]
    traces.append(terminal_trace(execution, session=session))
    return traces


def _load_full_process_data(
    execution: WorkflowNodeExecutionModel,
    repository: DifyAPIWorkflowNodeExecutionRepository,
) -> Mapping[str, Any] | None:
    try:
        return repository.load_full_process_data(execution)
    except Exception:
        logger.warning(
            "Failed to load full Process Data for workflow run %s node execution %s; using inline preview",
            execution.workflow_run_id,
            execution.id,
            exc_info=True,
        )
        return execution.process_data_dict


def _parse_retry_attempts(
    execution: WorkflowNodeExecutionModel,
    process_data: Mapping[str, Any] | None,
) -> list[WorkflowNodeRetryAttempt]:
    """Parse the persisted retry history, dropping entries that no longer fit."""
    # Process Data arrives as untrusted JSON from storage, so the boundary parse
    # is what proves the history key holds a list at all.
    try:
        payload = parse_process_data(process_data)
    except ValidationError:
        logger.warning(
            "Skipping retry history with a malformed history key for workflow run %s node execution %s",
            execution.workflow_run_id,
            execution.id,
            exc_info=True,
        )
        return []
    raw_history = payload.get(RETRY_HISTORY_PROCESS_DATA_KEY) or []

    attempts: list[WorkflowNodeRetryAttempt] = []
    seen_indices: set[int] = set()
    for raw_attempt in raw_history:
        try:
            attempt = WorkflowNodeRetryAttempt.model_validate(raw_attempt)
        except ValidationError:
            logger.warning(
                "Skipping malformed retry history for workflow run %s node execution %s",
                execution.workflow_run_id,
                execution.id,
                exc_info=True,
            )
            continue
        if attempt.retry_index in seen_indices:
            logger.warning(
                "Skipping duplicate retry index %s for workflow run %s node execution %s",
                attempt.retry_index,
                execution.workflow_run_id,
                execution.id,
            )
            continue
        seen_indices.add(attempt.retry_index)
        attempts.append(attempt)

    return sorted(attempts, key=lambda attempt: attempt.retry_index)


def _retry_trace(
    execution: WorkflowNodeExecutionModel,
    attempt: WorkflowNodeRetryAttempt,
    terminal_metadata: Mapping[str, Any],
    *,
    session: Session,
) -> WorkflowNodeExecutionTrace:
    truncator = VariableTruncator.default()
    inputs, inputs_truncated = truncator.truncate_variable_mapping(attempt.inputs)
    process_data, process_data_truncated = truncator.truncate_variable_mapping(attempt.process_data)
    outputs, outputs_truncated = truncator.truncate_variable_mapping(attempt.outputs)
    execution_metadata = {**terminal_metadata, **attempt.execution_metadata}
    return WorkflowNodeExecutionTrace(
        id=f"{execution.id}:retry:{attempt.retry_index}",
        tenant_id=execution.tenant_id,
        app_id=execution.app_id,
        workflow_id=execution.workflow_id,
        triggered_from=_enum_value(execution.triggered_from) or "",
        workflow_run_id=execution.workflow_run_id,
        index=execution.index,
        predecessor_node_id=execution.predecessor_node_id,
        node_execution_id=execution.node_execution_id,
        node_id=execution.node_id,
        node_type=execution.node_type,
        title=execution.title,
        inputs=inputs,
        process_data=process_data,
        outputs=outputs,
        status="retry",
        error=attempt.error,
        elapsed_time=attempt.elapsed_time,
        execution_metadata=execution_metadata,
        extras=execution.extras,
        created_at=attempt.created_at,
        created_by_role=_enum_value(execution.created_by_role),
        created_by=execution.created_by,
        created_by_account=execution.created_by_account(session),
        created_by_end_user=execution.created_by_end_user(session),
        finished_at=attempt.finished_at,
        inputs_truncated=inputs_truncated,
        outputs_truncated=outputs_truncated,
        process_data_truncated=process_data_truncated,
        retry_index=attempt.retry_index,
    )


def terminal_trace(
    execution: WorkflowNodeExecutionModel, *, session: Session, keep_retry_history: bool = False
) -> WorkflowNodeExecutionTrace:
    """Resolve one execution's actor and values. Single-node debug responses retain the original process data."""
    process_data = execution.process_data_dict
    if not keep_retry_history and process_data is not None and RETRY_HISTORY_PROCESS_DATA_KEY in process_data:
        process_data = dict(process_data)
        process_data.pop(RETRY_HISTORY_PROCESS_DATA_KEY, None)
    return node_execution_trace(execution, session=session, process_data=process_data)


def node_execution_trace(
    execution: WorkflowNodeExecutionModel, *, session: Session, process_data: Mapping[str, Any] | None
) -> WorkflowNodeExecutionTrace:
    """Capture a scoped node and creator while the session is open. Debugger reads retain raw retry history."""
    return WorkflowNodeExecutionTrace(
        id=execution.id,
        tenant_id=execution.tenant_id,
        app_id=execution.app_id,
        workflow_id=execution.workflow_id,
        triggered_from=_enum_value(execution.triggered_from) or "",
        workflow_run_id=execution.workflow_run_id,
        index=execution.index,
        predecessor_node_id=execution.predecessor_node_id,
        node_execution_id=execution.node_execution_id,
        node_id=execution.node_id,
        node_type=execution.node_type,
        title=execution.title,
        inputs=execution.inputs_dict,
        process_data=process_data,
        outputs=execution.outputs_dict,
        status=_enum_value(execution.status),
        error=execution.error,
        elapsed_time=execution.elapsed_time,
        execution_metadata=execution.execution_metadata_dict,
        extras=execution.extras,
        created_at=to_timestamp(execution.created_at),
        created_by_role=_enum_value(execution.created_by_role),
        created_by=execution.created_by,
        created_by_account=execution.created_by_account(session),
        created_by_end_user=execution.created_by_end_user(session),
        finished_at=to_timestamp(execution.finished_at),
        inputs_truncated=execution.inputs_truncated,
        outputs_truncated=execution.outputs_truncated,
        process_data_truncated=execution.process_data_truncated,
    )


def _enum_value(value: Enum | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return str(value.value)
