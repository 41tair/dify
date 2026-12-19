"""Authorize recipients and atomically commit Human Input v2 approvals."""

import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum, auto

from pydantic import JsonValue, TypeAdapter

from domain.human_input_v2.form import Form
from domain.human_input_v2.resolved_form import (
    FileInput,
    FileListInput,
    MarkdownFragment,
    ParagraphInput,
    ResolvedForm,
    SelectInput,
)
from domain.human_input_v2.values import AccountId
from graphon.file import File, FileUploadConfig
from graphon.variables.factory import build_segment
from graphon.variables.segments import ArrayFileSegment, FileSegment, Segment, StringSegment
from libs.datetime_utils import naive_utc_now
from machinery.context import AppRequestContext
from services.human_input_v2.email_otp_service import EmailOtpService
from services.human_input_v2.form_contracts import ServiceAPIFormActor, WebAppFormActor
from services.human_input_v2.form_errors import HumanInputFormError, HumanInputFormErrorCode
from services.human_input_v2.submission_contracts import (
    EmailSubmission,
    FormTransactions,
    Grant,
    IMFormActor,
    OpenAPIInitiator,
    ServiceSubmission,
)

_STRING = TypeAdapter(str)
_FILE = TypeAdapter(dict[str, JsonValue])
_FILES = TypeAdapter(list[dict[str, JsonValue]])
logger = logging.getLogger(__name__)


class _InputValidationMode(Enum):
    STRICT = auto()
    SERVICE_API = auto()


@dataclass(frozen=True, slots=True)
class HumanInputSubmissionService:
    transactions: FormTransactions
    refresh: Callable[[ResolvedForm], ResolvedForm]
    build_file: Callable[[str, dict[str, JsonValue], FileUploadConfig], File]
    enqueue_updates: Callable[[Form], None]
    resume: Callable[[Form], None]
    broker_error: type[Exception]

    def get_openapi_form(
        self,
        *,
        context: AppRequestContext,
        actor: AccountId | WebAppFormActor,
        form_token: str,
        ip_address: str | None = None,
    ) -> Form:
        """Read an admitted caller's active initiator form using existing recipient rules.

        Reject unknown tokens, other owners, and terminal forms before recording
        a view. Successful reads retain the frozen presentation and refresh URLs.
        """
        form = self.authorize_openapi_form(context=context, actor=actor, form_token=form_token)
        self.transactions.record_form_view(form, ip_address=ip_address)
        return replace(form, resolved_form=self.refresh(form.resolved_form))

    def authorize_openapi_form(
        self, *, context: AppRequestContext, actor: AccountId | WebAppFormActor, form_token: str
    ) -> Form:
        """Authorize an active initiator form before OpenAPI stores uploaded files.

        Return its authorized snapshot without audit writes or resume. Unknown,
        unauthorized, terminal, and expired forms fail without external effects.
        """
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()
        form = self.transactions.resolve(OpenAPIInitiator(context, actor), token_hash)
        if naive_utc_now() >= min(form.expiration_time, form.global_timeout_deadline):
            raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED)
        return form

    def submit_openapi_form(
        self,
        *,
        context: AppRequestContext,
        actor: AccountId | WebAppFormActor,
        form_token: str,
        action: str,
        inputs: Mapping[str, JsonValue],
    ) -> Form:
        """Accept an authorized initiator decision and return its committed form.

        Recheck recipient authorization in the first-success transaction;
        rejected submissions leave the form intact and never enqueue resume.
        """
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()

        form = self._submit_form(OpenAPIInitiator(context, actor), token_hash, action, inputs)
        self.resume(form)
        return form

    def get_service_api_form(
        self, *, actor: ServiceAPIFormActor, form_token: str, ip_address: str | None = None
    ) -> Form:
        """Read an authorized waiting form unless its owning run has stopped.

        Denied reads return no definition and record no form-view audit. Recheck
        the run in case it stopped after authorization read the form snapshot.
        """
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()
        form = self.transactions.resolve(actor, token_hash)
        self.transactions.ensure_run_not_stopped(form)
        self.transactions.record_form_view(form, ip_address=ip_address)
        return form

    def submit_service_api_form(
        self,
        *,
        actor: ServiceAPIFormActor,
        end_user_id: str,
        form_token: str,
        action: str,
        inputs: Mapping[str, JsonValue],
    ) -> None:
        """Commit one app-token decision with EndUser attribution and tolerate a post-commit broker outage."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()

        form = self._submit_form(ServiceSubmission(actor, end_user_id), token_hash, action, inputs)
        try:
            self.resume(form)
        except self.broker_error:
            # The legacy Service API acknowledges the committed submission even
            # when the broker is unavailable; a retry cannot undo that acceptance.
            logger.exception(
                "Failed to enqueue resume task after Service API form submission, form_id=%s, workflow_run_id=%s",
                form.id,
                form.workflow_run_id,
            )

    def get_console_form(self, *, account_id: AccountId, form_token: str, ip_address: str | None = None) -> Form:
        """Read the current workspace contact grant before recording a view or refreshing signed URLs."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()
        form = self.transactions.resolve(account_id, token_hash)
        if naive_utc_now() >= min(form.expiration_time, form.global_timeout_deadline):
            raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED)
        self.transactions.record_form_view(form, ip_address=ip_address)
        return replace(form, resolved_form=self.refresh(form.resolved_form))

    def submit_console_form(
        self, *, account_id: AccountId, form_token: str, action: str, inputs: Mapping[str, JsonValue]
    ) -> None:
        """Require the current delivery contact before accepting and scheduling workflow resume."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()

        form = self._submit_form(account_id, token_hash, action, inputs)
        self.resume(form)

    def get_web_app_form(self, *, actor: WebAppFormActor, form_token: str, ip_address: str | None = None) -> Form:
        """Authorize the original passport user before recording a view."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()
        form = self.transactions.resolve(actor, token_hash)
        if naive_utc_now() >= min(form.expiration_time, form.global_timeout_deadline):
            raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED)
        self.transactions.record_form_view(form, ip_address=ip_address)
        return form

    def get_public_form(self, *, form_token: str, ip_address: str | None = None) -> Form:
        """Read an active email-proof form before any OTP is requested or verified."""
        form = self.transactions.authorize_public_form(form_token=form_token)
        self.transactions.record_form_view(form, ip_address=ip_address)
        return replace(form, resolved_form=self.refresh(form.resolved_form))

    def submit_web_app_form(
        self, *, actor: WebAppFormActor, form_token: str, action: str, inputs: Mapping[str, JsonValue]
    ) -> None:
        """Accept the original passport user's decision and publish after commit."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()

        form = self._submit_form(actor, token_hash, action, inputs)
        self.resume(form)

    def submit_public_form(
        self,
        *,
        email_otp_service: EmailOtpService,
        form_token: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        challenge_token: str | None,
        otp_code: str | None,
        ip_address: str | None,
    ) -> None:
        """Verify proof before writing. Only a committed approval consumes it and publishes resume."""
        # OTP verification accesses Redis and owns failure audits. Complete it
        # outside the submission transaction and retain proof on rejected writes.
        verified = email_otp_service.verify(
            form_token, challenge_token=challenge_token, otp_code=otp_code, ip_address=ip_address
        )

        form = self._submit_form(EmailSubmission(verified, ip_address), verified.delivery.token_hash, action, inputs)
        email_otp_service.cleanup(verified.delivery.id, verified.challenge_token)
        self.resume(form)

    def submit_im_form(
        self,
        *,
        actor: IMFormActor,
        form_token: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        ip_address: str | None = None,
    ) -> None:
        """Audit authenticated callbacks and permit only matching redelivery to repair publication."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()

        self.transactions.verify_im_callback(actor=actor, token_hash=token_hash, ip_address=ip_address)
        try:
            form = self._submit_form(actor, token_hash, action, inputs)
            self.resume(form)
        except HumanInputFormError as error:
            if error.code is not HumanInputFormErrorCode.ALREADY_SUBMITTED:
                raise
            form, should_resume = self.transactions.submitted_im_form(
                actor=actor, token_hash=token_hash, action=action, inputs=inputs
            )
            self.enqueue_updates(form)
            if should_resume:
                self.resume(form)

    def _submit_form(self, grant: Grant, token_hash: str, action: str, inputs: Mapping[str, JsonValue]) -> Form:
        """Validate outside the lock and notify only after the checked decision and its audit commit."""
        form = self.transactions.resolve(grant, token_hash)
        self.transactions.ensure_run_not_stopped(form)
        mode = _InputValidationMode.SERVICE_API if isinstance(grant, ServiceSubmission) else _InputValidationMode.STRICT
        try:
            normalized = _normalize_inputs(form, action, inputs, mode=mode, build_file=self.build_file)
        except ValueError as exc:
            raise HumanInputFormError(HumanInputFormErrorCode.INVALID_INPUT, form_id=form.id) from exc
        accepted = self.transactions.accept(grant, token_hash, action, inputs, normalized)
        self.enqueue_updates(accepted)
        return accepted


def _normalize_inputs(
    form: Form,
    action: str,
    inputs: Mapping[str, JsonValue],
    *,
    mode: _InputValidationMode,
    build_file: Callable[[str, dict[str, JsonValue], FileUploadConfig], File],
) -> dict[str, Segment]:
    if action not in {item.id for item in form.resolved_form.actions}:
        raise ValueError("Unknown form action")
    fields = {
        part.output_variable_name: part for part in form.resolved_form.parts if not isinstance(part, MarkdownFragment)
    }
    # Service API submissions retain extra raw fields but only declared fields become
    # node outputs. Paragraphs preserve their JSON values rather than coercing them.
    missing_inputs = fields.keys() - inputs.keys()
    extra_inputs = inputs.keys() - fields.keys()
    if missing_inputs or (mode is _InputValidationMode.STRICT and extra_inputs):
        raise ValueError("Submitted fields must match the resolved form")
    normalized: dict[str, Segment] = {}
    for name, part in fields.items():
        value = inputs[name]
        match part:
            case ParagraphInput():
                if mode is _InputValidationMode.SERVICE_API:
                    normalized[name] = build_segment(value)
                else:
                    normalized[name] = StringSegment(value=_STRING.validate_python(value, strict=True))
            case SelectInput():
                text = _STRING.validate_python(value, strict=True)
                if text not in part.options:
                    raise ValueError("Unknown select option")
                normalized[name] = StringSegment(value=text)
            case FileInput() | FileListInput():
                config = FileUploadConfig(
                    allowed_file_types=list(part.allowed_file_types),
                    allowed_file_extensions=list(part.allowed_file_extensions),
                    allowed_file_upload_methods=list(part.allowed_file_upload_methods),
                    number_limits=part.number_limits if isinstance(part, FileListInput) else 1,
                )
                mappings = (
                    _FILES.validate_python(value, strict=True)
                    if isinstance(part, FileListInput)
                    else [_FILE.validate_python(value, strict=True)]
                )
                if isinstance(part, FileListInput) and len(mappings) > part.number_limits:
                    raise ValueError("Too many files")
                files = [build_file(str(form.tenant_id), mapping, config) for mapping in mappings]
                normalized[name] = (
                    ArrayFileSegment(value=files) if isinstance(part, FileListInput) else FileSegment(value=files[0])
                )
    return normalized
