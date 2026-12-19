"""Materialize legacy form records and perform the original locked submission and timeout transitions."""

import dataclasses
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from core.db.session_factory import session_factory
from core.workflow.nodes.human_input.entities import FormDefinition
from core.workflow.nodes.human_input.enums import HumanInputFormKind, HumanInputFormStatus
from domain.human_input.recipients import RecipientType
from libs.datetime_utils import naive_utc_now
from models.human_input import HumanInputForm, HumanInputFormRecipient
from services.errors.human_input import FormAlreadyHandledError


class FormNotFoundError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class HumanInputFormRecord:
    form_id: str
    workflow_run_id: str | None
    node_id: str
    tenant_id: str
    app_id: str
    form_kind: HumanInputFormKind
    definition: FormDefinition
    rendered_content: str
    created_at: datetime
    expiration_time: datetime
    status: HumanInputFormStatus
    selected_action_id: str | None
    submitted_data: Mapping[str, Any] | None
    submitted_at: datetime | None
    submission_user_id: str | None
    submission_end_user_id: str | None
    completed_by_recipient_id: str | None
    recipient_id: str | None
    recipient_type: RecipientType | None
    access_token: str | None
    # Retain chatflow conversation correlation alongside the workflow run owner.
    conversation_id: str | None = None

    @property
    def submitted(self) -> bool:
        return self.submitted_at is not None

    @classmethod
    def from_models(
        cls, form_model: HumanInputForm, recipient_model: HumanInputFormRecipient | None
    ) -> "HumanInputFormRecord":
        definition_payload = json.loads(form_model.form_definition)
        if "expiration_time" not in definition_payload:
            definition_payload["expiration_time"] = form_model.expiration_time
        return cls(
            form_id=form_model.id,
            workflow_run_id=form_model.workflow_run_id,
            conversation_id=form_model.conversation_id,
            node_id=form_model.node_id,
            tenant_id=form_model.tenant_id,
            app_id=form_model.app_id,
            form_kind=form_model.form_kind,
            definition=FormDefinition.model_validate(definition_payload),
            rendered_content=form_model.rendered_content,
            created_at=form_model.created_at,
            expiration_time=form_model.expiration_time,
            status=form_model.status,
            selected_action_id=form_model.selected_action_id,
            submitted_data=json.loads(form_model.submitted_data) if form_model.submitted_data else None,
            submitted_at=form_model.submitted_at,
            submission_user_id=form_model.submission_user_id,
            submission_end_user_id=form_model.submission_end_user_id,
            completed_by_recipient_id=form_model.completed_by_recipient_id,
            recipient_id=recipient_model.id if recipient_model else None,
            recipient_type=recipient_model.recipient_type if recipient_model else None,
            access_token=recipient_model.access_token if recipient_model else None,
        )


class _InvalidTimeoutStatusError(ValueError):
    pass


class HumanInputFormSubmissionRepository:
    """Repository for fetching and submitting human input forms."""

    def __init__(self, sessions: sessionmaker[Session] | None = None) -> None:
        """Use the injected database for application reads, retaining the configured workflow factory for workers."""
        self._sessions = sessions or session_factory.create_session

    def get_by_token(self, form_token: str) -> HumanInputFormRecord | None:
        """Return a detached record for an existing recipient and form, or None without issuing tokens."""
        query = (
            select(HumanInputFormRecipient)
            .options(selectinload(HumanInputFormRecipient.form))
            .where(HumanInputFormRecipient.access_token == form_token)
        )
        with self._sessions() as session:
            recipient_model = session.scalars(query).first()
            if recipient_model is None or recipient_model.form is None:
                return None
            return HumanInputFormRecord.from_models(recipient_model.form, recipient_model)

    def get_by_form_id(self, form_id: str) -> HumanInputFormRecord | None:
        with self._sessions() as session:
            form_model = session.get(HumanInputForm, form_id)
            if form_model is None:
                return None
            return HumanInputFormRecord.from_models(form_model, None)

    def get_by_form_ids(
        self, form_ids: Sequence[str], *, tenant_id: str, app_id: str, workflow_run_id: str
    ) -> dict[str, HumanInputFormRecord]:
        """Materialize a batch of forms without retaining a database session."""
        if not form_ids:
            return {}
        with self._sessions() as session:
            forms = session.scalars(
                select(HumanInputForm).where(
                    HumanInputForm.id.in_(form_ids),
                    HumanInputForm.tenant_id == tenant_id,
                    HumanInputForm.app_id == app_id,
                    HumanInputForm.workflow_run_id == workflow_run_id,
                )
            )
            return {form.id: HumanInputFormRecord.from_models(form, None) for form in forms}

    def get_by_form_id_and_recipient_type(
        self,
        form_id: str,
        recipient_type: RecipientType,
    ) -> HumanInputFormRecord | None:
        """Return a detached record for an existing recipient and form, or None without issuing tokens."""
        query = (
            select(HumanInputFormRecipient)
            .options(selectinload(HumanInputFormRecipient.form))
            .where(
                HumanInputFormRecipient.form_id == form_id,
                HumanInputFormRecipient.recipient_type == recipient_type,
            )
        )
        with self._sessions() as session:
            recipient_model = session.scalars(query).first()
            if recipient_model is None or recipient_model.form is None:
                return None
            return HumanInputFormRecord.from_models(recipient_model.form, recipient_model)

    def mark_submitted(
        self,
        *,
        form_id: str,
        recipient_id: str | None,
        selected_action_id: str,
        form_data: Mapping[str, Any],
        submission_user_id: str | None,
        submission_end_user_id: str | None,
    ) -> HumanInputFormRecord:
        with self._sessions() as session, session.begin():
            form_model = session.get(HumanInputForm, form_id, with_for_update=True)
            if form_model is None:
                raise FormNotFoundError(f"form not found, id={form_id}")
            if form_model.status != HumanInputFormStatus.WAITING:
                raise FormAlreadyHandledError(form_model.status)

            recipient_model = session.get(HumanInputFormRecipient, recipient_id) if recipient_id else None

            form_model.selected_action_id = selected_action_id
            form_model.submitted_data = json.dumps(form_data)
            form_model.submitted_at = naive_utc_now()
            form_model.status = HumanInputFormStatus.SUBMITTED
            form_model.submission_user_id = submission_user_id
            form_model.submission_end_user_id = submission_end_user_id
            form_model.completed_by_recipient_id = recipient_id

            session.add(form_model)
            session.flush()
            session.refresh(form_model)
            if recipient_model is not None:
                session.refresh(recipient_model)

            return HumanInputFormRecord.from_models(form_model, recipient_model)

    def mark_timeout(
        self,
        *,
        form_id: str,
        timeout_status: HumanInputFormStatus,
        reason: str | None = None,
    ) -> HumanInputFormRecord:
        if timeout_status not in {HumanInputFormStatus.TIMEOUT, HumanInputFormStatus.EXPIRED}:
            raise _InvalidTimeoutStatusError(f"invalid timeout status: {timeout_status}")

        with self._sessions() as session, session.begin():
            form_model = session.get(HumanInputForm, form_id, with_for_update=True)
            if form_model is None:
                raise FormNotFoundError(f"form not found, id={form_id}")

            # Repeating the winning timeout transition is idempotent. Any
            # other terminal state belongs to a concurrent handler.
            if form_model.status in {HumanInputFormStatus.TIMEOUT, HumanInputFormStatus.EXPIRED}:
                return HumanInputFormRecord.from_models(form_model, None)
            if form_model.submitted_at is not None:
                raise FormAlreadyHandledError(HumanInputFormStatus.SUBMITTED)
            if form_model.status != HumanInputFormStatus.WAITING:
                raise FormAlreadyHandledError(form_model.status)

            form_model.status = timeout_status
            form_model.selected_action_id = None
            form_model.submitted_data = None
            form_model.submission_user_id = None
            form_model.submission_end_user_id = None
            form_model.completed_by_recipient_id = None
            # Reason is recorded in status/error downstream; not stored on form.
            session.add(form_model)
            session.flush()
            session.refresh(form_model)

            return HumanInputFormRecord.from_models(form_model, None)
