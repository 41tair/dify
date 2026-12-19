"""Submit only through the owning form version and the caller's admitted recipient surface."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from pydantic import JsonValue

from domain.human_input.enums import HumanInputFormKind, HumanInputFormStatus
from domain.human_input.recipients import (
    HumanInputSurface,
    RecipientType,
    allows_public_link,
    is_recipient_type_allowed_for_surface,
)
from domain.human_input_v2.values import AccountId, TenantId
from machinery.context import AppRequestContext, ServiceApiEndUserContext
from services.errors.human_input import FormAlreadyHandledError
from services.human_input_v2.email_otp_service import EmailOtpService
from services.human_input_v2.form_contracts import (
    ForeignConsoleFormError,
    FormSurfaceMismatchError,
    FormV1,
    ServiceAPIFormActor,
    WebAppFormActor,
)
from services.human_input_v2.form_errors import (
    FormStateError,
    HumanInputFormError,
    HumanInputFormErrorCode,
    InvalidRecipientError,
    WebAppDeliveryNotEnabledError,
)
from services.human_input_v2.form_queries import belongs_to_app, require_service_form
from services.human_input_v2.otp_contracts import AccessChallenge
from services.human_input_v2.submission_service import HumanInputSubmissionService

type Inputs = Mapping[str, JsonValue]


class SubmissionTargetV1(FormV1, Protocol):
    @property
    def workflow_run_id(self) -> str | None: ...
    @property
    def recipient_id(self) -> str | None: ...


class SubmittedV1(Protocol):
    @property
    def form_kind(self) -> HumanInputFormKind: ...
    @property
    def workflow_run_id(self) -> str | None: ...


class WriteFormV1(Protocol):
    def mark_submitted(
        self,
        *,
        form_id: str,
        recipient_id: str | None,
        selected_action_id: str,
        form_data: Inputs,
        submission_user_id: str | None,
        submission_end_user_id: str | None,
    ) -> SubmittedV1: ...


@dataclass(frozen=True, slots=True)
class FormSubmissionV1[F: SubmissionTargetV1]:
    get_form_by_token: Callable[[str], F | None]
    ensure_form_active: Callable[[F], None]
    normalize: Callable[[F, str, Inputs], Inputs]
    repository: WriteFormV1
    enqueue_resume: Callable[[str], None]

    def submit_form_by_token(
        self,
        recipient_type: RecipientType,
        form_token: str,
        selected_action_id: str,
        form_data: Inputs,
        submission_end_user_id: str | None = None,
        submission_user_id: str | None = None,
    ) -> None:
        """Recheck the admitted token, normalize outside SQL and resume only a committed runtime winner."""
        form = self.get_form_by_token(form_token)
        if form is None or form.recipient_type != recipient_type:
            raise WebAppDeliveryNotEnabledError()
        self.ensure_form_active(form)
        normalized = self.normalize(form, selected_action_id, form_data)
        try:
            result = self.repository.mark_submitted(
                form_id=form.id,
                recipient_id=form.recipient_id,
                selected_action_id=selected_action_id,
                form_data=normalized,
                submission_user_id=submission_user_id,
                submission_end_user_id=submission_end_user_id,
            )
        except FormAlreadyHandledError as exc:
            code = (
                HumanInputFormErrorCode.ALREADY_SUBMITTED
                if exc.status == HumanInputFormStatus.SUBMITTED
                else HumanInputFormErrorCode.EXPIRED
            )
            raise FormStateError(code, form_id=form.id) from exc
        if result.form_kind == HumanInputFormKind.RUNTIME and result.workflow_run_id is not None:
            self.enqueue_resume(result.workflow_run_id)


@dataclass(frozen=True, slots=True)
class FormCommands[F: SubmissionTargetV1]:
    v1: FormSubmissionV1[F]
    service_v1: FormSubmissionV1[F]
    frozen: HumanInputSubmissionService
    proof: Callable[[str], EmailOtpService]

    def console(self, tenant_id: str, account_id: str, token: str, action: str, inputs: Inputs) -> None:
        """Check tenant before recipient on v1 Console writes and retain distinct missing-token responses."""
        form = self.v1.get_form_by_token(token)
        if form is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if form.tenant_id != tenant_id:
            raise ForeignConsoleFormError()
        if not is_recipient_type_allowed_for_surface(form.recipient_type, HumanInputSurface.CONSOLE):
            raise FormSurfaceMismatchError()
        assert form.recipient_type is not None
        self.v1.submit_form_by_token(
            recipient_type=form.recipient_type,
            form_token=token,
            selected_action_id=action,
            form_data=inputs,
            submission_user_id=account_id,
        )

    def public_recipient(self, token: str) -> RecipientType:
        """Permit public web, email and temporary backstage links while hiding Console tokens."""
        form = self.v1.get_form_by_token(token)
        if form is None or not allows_public_link(form.recipient_type):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        assert form.recipient_type is not None
        return form.recipient_type

    def public_link(self, token: str, action: str, inputs: Inputs) -> None:
        """Submit an admitted public v1 token without attributing it to the browser's user."""
        self.v1.submit_form_by_token(
            recipient_type=self.public_recipient(token),
            form_token=token,
            selected_action_id=action,
            form_data=inputs,
            submission_end_user_id=None,
        )

    def service_api(self, context: ServiceApiEndUserContext, token: str, action: str, inputs: Inputs) -> None:
        """Only an absent v1 token enters v2. Record the app-token EndUser independently of the initiator."""
        form = self.service_v1.get_form_by_token(token)
        if form is None:
            self.frozen.submit_service_api_form(
                actor=ServiceAPIFormActor(tenant_id=TenantId(context.tenant_id), app_id=context.app_id),
                end_user_id=context.end_user_id,
                form_token=token,
                action=action,
                inputs=inputs,
            )
            return
        require_service_form(form, context)
        if form.recipient_type is None:
            raise InvalidRecipientError()
        self.service_v1.submit_form_by_token(
            recipient_type=form.recipient_type,
            form_token=token,
            selected_action_id=action,
            form_data=inputs,
            submission_end_user_id=context.end_user_id,
        )

    def openapi(
        self,
        context: AppRequestContext,
        actor: AccountId | WebAppFormActor,
        token: str,
        action: str,
        prepare_inputs: Callable[[], Inputs],
    ) -> str | None:
        """Run the admitted upload callback only after ownership is proven. Return the committed run for hints."""
        form = self.v1.get_form_by_token(token)
        if form is None:
            snapshot = self.frozen.authorize_openapi_form(actor=actor, form_token=token)
            if not belongs_to_app(snapshot, context):
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            return self.frozen.submit_openapi_form(
                actor=actor, form_token=token, action=action, inputs=prepare_inputs()
            ).workflow_run_id
        if not belongs_to_app(form, context):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if form.recipient_type is None:
            raise InvalidRecipientError()
        self.v1.submit_form_by_token(
            recipient_type=form.recipient_type,
            form_token=token,
            selected_action_id=action,
            form_data=prepare_inputs(),
            submission_user_id=None if isinstance(actor, WebAppFormActor) else actor,
            submission_end_user_id=actor.end_user_id if isinstance(actor, WebAppFormActor) else None,
        )
        return form.workflow_run_id

    def request_access(self, token: str, language: str | None, ip_address: str | None) -> AccessChallenge:
        """Issue localized email proof for a public delivery, defaulting to English."""
        return self.proof(language or "en-US").request_access(token, ip_address=ip_address)

    def public_v2(
        self,
        token: str,
        action: str,
        inputs: Inputs,
        challenge_token: str | None,
        otp_code: str | None,
        ip_address: str | None,
    ) -> None:
        """Verify public proof before the write and remove the challenge only on successful acceptance."""
        self.frozen.submit_public_form(
            email_otp_service=self.proof("en-US"),
            form_token=token,
            action=action,
            inputs=inputs,
            challenge_token=challenge_token,
            otp_code=otp_code,
            ip_address=ip_address,
        )
