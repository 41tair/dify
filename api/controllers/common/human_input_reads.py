"""Translate shared form failures and render public v1 forms without changing transport-specific status codes."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from werkzeug.exceptions import BadRequest

from controllers.common.human_input import stringify_form_default_values
from domain.human_input.submission import HumanInputSubmissionValidationError
from libs.datetime_utils import to_utc_timestamp
from libs.exception import BaseHTTPException
from services.human_input_v2.form_contracts import FormDefinitionV1
from services.human_input_v2.form_errors import (
    FormStateError,
    HumanInputFormError,
    HumanInputFormErrorCode,
    InvalidRecipientError,
)


class FormSubmittedError(BaseHTTPException):
    error_code = "human_input_form_submitted"
    description = "This form has already been submitted by another user, form_id={form_id}"
    code = 412

    def __init__(self, form_id: str):
        """Identify an already submitted form using the historical 412 message."""
        template = self.description or "This form has already been submitted by another user, form_id={form_id}"
        description = template.format(form_id=form_id)
        super().__init__(description=description)


class InvalidFormDataError(BaseHTTPException):
    error_code = "invalid_form_data"
    code = 400

    def __init__(self, description: str):
        """Expose the form validation failure as a 400 response."""
        super().__init__(description=description)


class FormExpiredError(BaseHTTPException):
    error_code = "human_input_form_expired"
    code = 412

    def __init__(self, form_id: str):
        """Identify an expired form using the historical 412 message."""
        super().__init__(
            description=f"This form has expired, form_id={form_id}",
        )


def form_state_error(error: HumanInputFormError) -> FormSubmittedError | FormExpiredError:
    """Convert a submitted or expired form to its historical HTTP error, keeping the form ID."""
    assert error.form_id is not None
    if error.code is HumanInputFormErrorCode.ALREADY_SUBMITTED:
        return FormSubmittedError(error.form_id)
    assert error.code is HumanInputFormErrorCode.EXPIRED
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


@contextmanager
def submission_errors() -> Generator[None]:
    """Translate shared v1 submission failures without changing each surface's token and v2 errors."""
    try:
        yield
    except FormStateError as error:
        raise form_state_error(error) from error
    except HumanInputSubmissionValidationError as error:
        raise InvalidFormDataError(str(error)) from error
    except InvalidRecipientError as error:
        raise BadRequest("Form recipient type is invalid") from error
