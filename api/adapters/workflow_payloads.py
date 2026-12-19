"""Share workflow payload projections between generation, reconnect and failed resume."""

from collections.abc import Mapping, Sequence
from typing import Any

from core.workflow.nodes.human_input_v2.presentation import build_human_input_v2_pause_reason
from core.workflow.nodes.human_input_v2.runtime import PreparedForm
from graphon.file import FILE_MODEL_IDENTITY, File
from graphon.variables.segments import ArrayFileSegment, FileSegment
from libs.datetime_utils import to_utc_timestamp
from models.account import Account
from models.model import EndUser
from models.workflow import WorkflowRun
from runtime_contracts.generation_events import HumanInputRequiredResponse, WorkflowFinishStreamResponse
from services.workflow.run_queries import WorkflowRunSnapshot


def workflow_finish_response(
    *,
    task_id: str,
    workflow_run: WorkflowRun | WorkflowRunSnapshot,
    creator_user: Account | EndUser | Mapping[str, object] | None,
) -> WorkflowFinishStreamResponse:
    """Serialize a finished run without reading relationships or looking up the reconnecting caller."""
    finished_at = workflow_run.finished_at
    assert finished_at is not None
    outputs = workflow_run.outputs_dict
    created_by: Mapping[str, object]
    match creator_user:
        case None:
            created_by = {"id": workflow_run.created_by}
        case Account():
            created_by = {"id": creator_user.id, "name": creator_user.name, "email": creator_user.email}
        case EndUser():
            created_by = {"id": creator_user.id, "user": creator_user.session_id}
        case _:
            created_by = creator_user
    return WorkflowFinishStreamResponse(
        task_id=task_id,
        workflow_run_id=workflow_run.id,
        data=WorkflowFinishStreamResponse.Data(
            id=workflow_run.id,
            workflow_id=workflow_run.workflow_id,
            status=workflow_run.status,
            outputs=outputs,
            error=workflow_run.error,
            elapsed_time=workflow_run.elapsed_time,
            total_tokens=workflow_run.total_tokens,
            total_steps=workflow_run.total_steps or 0,
            created_by=created_by,
            created_at=int(workflow_run.created_at.timestamp()),
            finished_at=int(finished_at.timestamp()),
            files=fetch_files_from_node_outputs(outputs),
            exceptions_count=workflow_run.exceptions_count or 0,
        ),
    )


def human_input_v2_required_data(prepared: PreparedForm, *, node_id: str) -> HumanInputRequiredResponse.Data:
    """Project an admitted runtime form into the HITL stream payload.

    Live execution supplies the node's snapshot; reconnect loads the form
    from its run-owned v2 records. The payload identifies the execution
    that is waiting for the form.
    """
    reason = build_human_input_v2_pause_reason(prepared.form.resolved_form, form_id=prepared.form.id, node_id=node_id)
    return HumanInputRequiredResponse.Data(
        form_version=reason.form_version,
        form_id=reason.form_id,
        node_execution_id=prepared.form.node_execution_id,
        node_id=node_id,
        node_title=reason.node_title,
        form_content=reason.form_content,
        inputs=reason.inputs,
        actions=reason.actions,
        resolved_default_values=reason.resolved_default_values,
        expiration_time=to_utc_timestamp(prepared.form.expiration_time),
        display_in_ui=prepared.form_token is not None,
        form_token=prepared.form_token.get_secret_value() if prepared.form_token is not None else None,
    )


def fetch_files_from_node_outputs(outputs: Mapping[str, Any] | None) -> Sequence[Mapping[str, Any]]:
    """Project file values in output order, ignoring nested structures and unmarked dictionaries."""
    if not outputs:
        return []
    files: list[Mapping[str, Any]] = []
    for value in outputs.values():
        if isinstance(value, FileSegment):
            files.append(value.value.to_dict())
        elif isinstance(value, ArrayFileSegment):
            files.extend(file.to_dict() for file in value.value)
        else:
            for item in value if isinstance(value, list) else (value,):
                if isinstance(item, File):
                    files.append(item.to_dict())
                elif isinstance(item, dict) and item.get("dify_model_identity") == FILE_MODEL_IDENTITY:
                    files.append(item)
    return tuple(files)
