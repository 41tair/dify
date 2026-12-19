"""Transactional draft variable writes shared by editor reads and workflow execution."""

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import NotRequired, TypedDict

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import and_, or_

from graphon.variables.types import SegmentType
from models.utils.file_input_compat import resolve_upload_file_ids_from_serialized_file_value
from models.workflow import Workflow, WorkflowDraftVariable
from repositories.file.upload_file_repository import lock_and_validate_owned_upload_files_in_session


def prefill_conversation_defaults(session: Session, workflow: Workflow, user_id: str) -> None:
    """Insert missing defaults for the admitted owner in the same transaction as its read or run."""
    variables = [
        WorkflowDraftVariable.new_conversation_variable(
            app_id=workflow.app_id, user_id=user_id, name=value.name, value=value, description=value.description
        )
        for value in workflow.conversation_variables
    ]
    batch_upsert_draft_variables(session, variables, tenant_id=workflow.tenant_id, policy=_UpsertPolicy.IGNORE)


class _UpsertPolicy(StrEnum):
    IGNORE = "ignore"
    OVERWRITE = "overwrite"


def batch_upsert_draft_variables(
    session: Session,
    draft_vars: Sequence[WorkflowDraftVariable],
    *,
    tenant_id: str,
    policy: _UpsertPolicy = _UpsertPolicy.OVERWRITE,
) -> None:
    """Stage one owner's variables without committing. Lock replaced rows and newly referenced files in order."""
    if not draft_vars:
        return

    existing_stmt = select(WorkflowDraftVariable).where(
        or_(
            *(
                and_(
                    WorkflowDraftVariable.app_id == draft_var.app_id,
                    WorkflowDraftVariable.user_id == draft_var.user_id,
                    WorkflowDraftVariable.node_id == draft_var.node_id,
                    WorkflowDraftVariable.name == draft_var.name,
                )
                for draft_var in draft_vars
            )
        )
    )
    existing_by_identity = {
        (draft_var.app_id, draft_var.user_id, draft_var.node_id, draft_var.name): draft_var
        for draft_var in session.scalars(
            existing_stmt.order_by(
                WorkflowDraftVariable.app_id,
                WorkflowDraftVariable.user_id,
                WorkflowDraftVariable.node_id,
                WorkflowDraftVariable.name,
            ).with_for_update()
        )
    }
    introduced_upload_file_ids: set[str] = set()
    for draft_var in draft_vars:
        identity = (draft_var.app_id, draft_var.user_id, draft_var.node_id, draft_var.name)
        existing = existing_by_identity.get(identity)
        if existing is None or policy == _UpsertPolicy.OVERWRITE:
            previous_ids = (
                set(
                    resolve_upload_file_ids_from_serialized_file_value(
                        value_type=existing.value_type,
                        value=existing.value,
                    )
                )
                if existing is not None
                else set()
            )
            current_ids = set(
                resolve_upload_file_ids_from_serialized_file_value(
                    value_type=draft_var.value_type,
                    value=draft_var.value,
                )
            )
            introduced_upload_file_ids.update(current_ids - previous_ids)
            introduced_upload_file_ids.update(draft_var.__dict__.get("_pending_upload_file_reference_ids", ()))

    if introduced_upload_file_ids:
        lock_and_validate_owned_upload_files_in_session(
            session,
            tenant_id=tenant_id,
            upload_file_ids=tuple(sorted(introduced_upload_file_ids)),
        )

    # Use different insert statements based on database type
    if session.get_bind().dialect.name in ("postgresql", "sqlite"):
        stmt = pg_insert(WorkflowDraftVariable).values([_model_to_insertion_dict(v) for v in draft_vars])
        if policy == _UpsertPolicy.OVERWRITE:
            stmt = stmt.on_conflict_do_update(
                index_elements=WorkflowDraftVariable.unique_app_id_user_id_node_id_name(),
                set_={
                    # Refresh creation timestamp to ensure updated variables
                    # appear first in chronologically sorted result sets.
                    "created_at": stmt.excluded.created_at,
                    "updated_at": stmt.excluded.updated_at,
                    "last_edited_at": stmt.excluded.last_edited_at,
                    "description": stmt.excluded.description,
                    "value_type": stmt.excluded.value_type,
                    "value": stmt.excluded.value,
                    "visible": stmt.excluded.visible,
                    "editable": stmt.excluded.editable,
                    "node_execution_id": stmt.excluded.node_execution_id,
                    "file_id": stmt.excluded.file_id,
                },
            )
        elif policy == _UpsertPolicy.IGNORE:
            stmt = stmt.on_conflict_do_nothing(
                index_elements=WorkflowDraftVariable.unique_app_id_user_id_node_id_name()
            )
    else:
        stmt = mysql_insert(WorkflowDraftVariable).values([_model_to_insertion_dict(v) for v in draft_vars])  # type: ignore[assignment]
        if policy == _UpsertPolicy.OVERWRITE:
            stmt = stmt.on_duplicate_key_update(  # type: ignore[attr-defined]
                # Refresh creation timestamp to ensure updated variables
                # appear first in chronologically sorted result sets.
                created_at=stmt.inserted.created_at,  # type: ignore[attr-defined]
                updated_at=stmt.inserted.updated_at,  # type: ignore[attr-defined]
                last_edited_at=stmt.inserted.last_edited_at,  # type: ignore[attr-defined]
                description=stmt.inserted.description,  # type: ignore[attr-defined]
                value_type=stmt.inserted.value_type,  # type: ignore[attr-defined]
                value=stmt.inserted.value,  # type: ignore[attr-defined]
                visible=stmt.inserted.visible,  # type: ignore[attr-defined]
                editable=stmt.inserted.editable,  # type: ignore[attr-defined]
                node_execution_id=stmt.inserted.node_execution_id,  # type: ignore[attr-defined]
                file_id=stmt.inserted.file_id,  # type: ignore[attr-defined]
            )
        elif policy == _UpsertPolicy.IGNORE:
            stmt = stmt.prefix_with("IGNORE")

    if policy not in [_UpsertPolicy.OVERWRITE, _UpsertPolicy.IGNORE]:
        raise Exception("Invalid value for update policy.")
    session.execute(stmt)


class _InsertionDict(TypedDict):
    id: str
    app_id: str
    user_id: str | None
    last_edited_at: datetime | None
    node_id: str
    name: str
    selector: str
    value_type: SegmentType
    value: str
    node_execution_id: str | None
    file_id: str | None
    visible: NotRequired[bool]
    editable: NotRequired[bool]
    is_default_value: NotRequired[bool]
    created_at: NotRequired[datetime]
    updated_at: NotRequired[datetime]
    description: NotRequired[str]


def _model_to_insertion_dict(model: WorkflowDraftVariable) -> _InsertionDict:
    """Copy serialized values, omitting unset defaults so the database can fill them."""
    d: _InsertionDict = {
        "id": model.id,
        "app_id": model.app_id,
        "user_id": model.user_id,
        "last_edited_at": None,
        "node_id": model.node_id,
        "name": model.name,
        "selector": model.selector,
        "value_type": model.value_type,
        "value": model.value,
        "node_execution_id": model.node_execution_id,
        "file_id": model.file_id,
    }
    if model.visible is not None:
        d["visible"] = model.visible
    if model.editable is not None:
        d["editable"] = model.editable
    if model.created_at is not None:
        d["created_at"] = model.created_at
    if model.updated_at is not None:
        d["updated_at"] = model.updated_at
    if model.description is not None:
        d["description"] = model.description
    if model.is_default_value is not None:
        d["is_default_value"] = model.is_default_value
    return d
