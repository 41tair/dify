"""Short message and human input reads for an authorized workflow replay."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from domain.human_input.enums import HumanInputFormStatus
from domain.human_input.recipients import FormDisposition, HumanInputSurface
from libs.datetime_utils import to_utc_timestamp
from models.human_input import HumanInputForm
from models.model import Message
from repositories.workflow.human_input.dispositions import load_form_dispositions_by_form_id


@dataclass(frozen=True)
class MessageContext:
    conversation_id: str
    message_id: str
    created_at: int
    answer: str | None = None


@dataclass(frozen=True)
class V1FormSnapshot:
    dispositions_by_form_id: Mapping[str, FormDisposition]
    expiration_times_by_form_id: Mapping[str, int]
    display_in_ui_by_form_id: Mapping[str, bool]


def message_context_for_run(
    sessions: sessionmaker[Session], *, app_id: str, workflow_run_id: str, conversation_id: str | None
) -> MessageContext | None:
    """Return the newest scoped message, requiring the saved conversation for paused chatflows."""
    stmt = select(Message.conversation_id, Message.id, Message.created_at, Message.answer).where(
        Message.app_id == app_id, Message.workflow_run_id == workflow_run_id
    )
    if conversation_id is not None:
        stmt = stmt.where(Message.conversation_id == conversation_id)
    with sessions() as session:
        message = session.execute(stmt.order_by(Message.created_at.desc()).limit(1)).one_or_none()
        if message is None:
            return None
        return MessageContext(
            conversation_id=message.conversation_id,
            message_id=message.id,
            created_at=int(message.created_at.timestamp()) if message.created_at else 0,
            answer=message.answer,
        )


def waiting_forms(
    sessions: sessionmaker[Session],
    *,
    tenant_id: str,
    app_id: str,
    run_id: str,
    form_ids: Sequence[str],
    surface: HumanInputSurface,
) -> V1FormSnapshot:
    """Read only waiting V1 forms of this run and their surface-specific recipients in one short session."""
    if not form_ids:
        return V1FormSnapshot({}, {}, {})
    stmt = select(HumanInputForm.id, HumanInputForm.expiration_time, HumanInputForm.form_definition).where(
        HumanInputForm.tenant_id == tenant_id,
        HumanInputForm.app_id == app_id,
        HumanInputForm.workflow_run_id == run_id,
        HumanInputForm.id.in_(form_ids),
        HumanInputForm.status == HumanInputFormStatus.WAITING,
    )
    expiration_times: dict[str, int] = {}
    display: dict[str, bool] = {}
    with sessions() as session:
        for form_id, expiration_time, definition in session.execute(stmt):
            expiration_times[str(form_id)] = to_utc_timestamp(expiration_time)
            try:
                payload = json.loads(definition) if definition else {}
            except (TypeError, json.JSONDecodeError):
                payload = {}
            display[str(form_id)] = bool(payload.get("display_in_ui"))
        dispositions = (
            load_form_dispositions_by_form_id(list(expiration_times), session=session, surface=surface)
            if expiration_times
            else {}
        )
    return V1FormSnapshot(dispositions, expiration_times, display)
