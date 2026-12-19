"""Render v1 forms on the public and app-token APIs, preserving their original 412 errors."""

from typing import Any

from controllers.common.human_input import stringify_form_default_values
from libs.datetime_utils import to_utc_timestamp
from services.human_input_service import FormExpiredError, FormSubmittedError
from services.human_input_v2.form_contracts import FormDefinitionV1
from services.human_input_v2.form_errors import FormStateError, HumanInputFormErrorCode


def form_state_error(error: FormStateError) -> FormSubmittedError | FormExpiredError:
    """Convert a known v1 terminal state to its historical HTTP error, keeping the form ID."""
    assert error.form_id is not None
    if error.code is HumanInputFormErrorCode.ALREADY_SUBMITTED:
        return FormSubmittedError(error.form_id)
    return FormExpiredError(error.form_id)


def serialize_form_v1(form: FormDefinitionV1) -> dict[str, Any]:
    """Render only public v1 fields. The use case already selected the appropriate input definitions."""
    return {
        "form_content": form.payload["rendered_content"],
        "inputs": form.payload["inputs"],
        "resolved_default_values": stringify_form_default_values(form.payload["default_values"]),
        "user_actions": form.payload["user_actions"],
        "expiration_time": to_utc_timestamp(form.expiration_time),
    }
