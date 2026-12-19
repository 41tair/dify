"""Frozen workflow form and accepted submission values."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import JsonValue, NaiveDatetime

from domain.human_input.enums import HumanInputFormKind, HumanInputFormStatus
from domain.human_input_v2.resolved_form import ResolvedForm
from domain.human_input_v2.values import RecipientId, TenantId
from graphon.variables.segments import Segment


@dataclass(frozen=True, slots=True)
class FormSubmission:
    """Complete accepted submission; absent as a whole before submission."""

    submitted_at: NaiveDatetime
    submitted_by_recipient_id: RecipientId
    submitted_by_delivery_id: str
    selected_action_id: str
    raw_submission_inputs: Mapping[str, JsonValue]
    normalized_submission_data: Mapping[str, Segment]


@dataclass(frozen=True, slots=True)
class Form:
    """Form snapshot independent of ORM lifetime, with decoded submission data."""

    id: str
    tenant_id: TenantId
    app_id: str
    workflow_run_id: str | None
    node_execution_id: str | None
    form_kind: HumanInputFormKind
    resolved_form: ResolvedForm
    created_at: NaiveDatetime
    updated_at: NaiveDatetime
    expiration_time: NaiveDatetime
    global_timeout_deadline: NaiveDatetime
    submission: FormSubmission | None
    # The source of truth for form status. Deadlines govern transitions out of
    # WAITING, but never change an already persisted outcome.
    status: HumanInputFormStatus
