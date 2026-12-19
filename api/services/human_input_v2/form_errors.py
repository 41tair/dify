"""Shared form and email verification failures for Human Input transports."""

from enum import StrEnum


class HumanInputFormErrorCode(StrEnum):
    NOT_FOUND = "not_found"
    ALREADY_SUBMITTED = "already_submitted"
    EXPIRED = "expired"
    WORKFLOW_NOT_ACTIVE = "workflow_not_active"
    INVALID_INPUT = "invalid_input"


class HumanInputFormError(Exception):
    """A rejection translated to an HTTP response by the owning transport."""

    def __init__(self, code: HumanInputFormErrorCode, *, form_id: str | None = None):
        self.code = code
        # Unknown or unauthorized tokens have no form identity to expose.
        self.form_id = form_id
        super().__init__(code.value)


class FormStateError(HumanInputFormError):
    """Mark v1 terminal states for transports where v2 uses different status codes."""


class OtpFailure(StrEnum):
    NOT_FOUND = "human_input_form_not_found"
    EXPIRED = "human_input_form_expired"
    SUBMITTED = "human_input_form_submitted"
    RATE_LIMIT = "human_input_access_rate_limit_exceeded"
    DELIVERY = "human_input_access_delivery_failed"
    UNAVAILABLE = "human_input_v2_unavailable"
    INVALID = "human_input_invalid_otp"
    STALE = "human_input_challenge_stale"
    CHALLENGE_EXPIRED = "human_input_challenge_expired"


class EmailOtpError(Exception):
    def __init__(self, reason: OtpFailure, retry_after: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.retry_after = retry_after


class WebAppDeliveryNotEnabledError(Exception):
    """A v1 token disappeared or changed delivery type between checks."""


class InvalidRecipientError(Exception):
    """A v1 recipient record lacks a usable type."""
