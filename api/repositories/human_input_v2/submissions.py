"""Verify the delivery chain and commit the first authorized decision in a short transaction."""

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import JsonValue
from sqlalchemy.orm import Session, sessionmaker

from domain.human_input.enums import HumanInputFormStatus
from domain.human_input_v2.delivery import (
    Delivery,
    EmailTargetSnapshot,
    IMUserTargetSnapshot,
    InitiatorSnapshot,
    SubmissionAuthType,
)
from domain.human_input_v2.form import Form
from domain.human_input_v2.values import AccountId, WorkspaceScope
from graphon.enums import WorkflowExecutionStatus
from graphon.variables.segments import Segment
from libs.datetime_utils import naive_utc_now
from repositories.human_input_v2.email_proof import record_verified_submission
from repositories.human_input_v2.form_repository import FormSubmissionFailure
from repositories.human_input_v2.recipient_repository import (
    ContactRecipientSubject,
    EmailRecipientSubject,
    EndUserRecipientSubject,
    Recipient,
)
from repositories.human_input_v2.sqlalchemy_audit_repository import SQLAlchemyAuditRepository
from repositories.human_input_v2.sqlalchemy_contact_repository import SQLAlchemyContactRepository
from repositories.human_input_v2.sqlalchemy_delivery_repository import SQLAlchemyDeliveryRepository
from repositories.human_input_v2.sqlalchemy_form_repository import SQLAlchemyFormRepository
from repositories.human_input_v2.sqlalchemy_im_binding_repository import SQLAlchemyIMBindingRepository
from repositories.human_input_v2.sqlalchemy_im_channel_repository import SQLAlchemyIMWebhookChannelRepository
from repositories.human_input_v2.sqlalchemy_im_identity_repository import SQLAlchemyIMIdentityRepository
from repositories.human_input_v2.sqlalchemy_recipient_repository import SQLAlchemyRecipientRepository
from repositories.workflow.factory import WorkflowRepositoryFactory
from services.human_input_v2.contact_contracts import ContactType
from services.human_input_v2.form_contracts import ServiceAPIFormActor, WebAppFormActor
from services.human_input_v2.form_errors import EmailOtpError, HumanInputFormError, HumanInputFormErrorCode, OtpFailure
from services.human_input_v2.otp_contracts import EmailSubject, ExternalContactSubject, VerifiedEmail
from services.human_input_v2.submission_contracts import (
    EmailSubmission,
    Grant,
    IMFormActor,
    OpenAPIInitiator,
    ServiceSubmission,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _AuthorizedForm:
    """The exact delivery and recipient authenticated for one form."""

    form: Form
    recipient: Recipient
    delivery: Delivery


@dataclass(frozen=True, slots=True)
class _IMFormContext:
    form: Form
    delivery: Delivery
    target: IMUserTargetSnapshot


@dataclass(frozen=True, slots=True)
class _IMCallbackRejection:
    """Expected rejection with safe diagnostic text and the transport error code."""

    code: HumanInputFormErrorCode
    reason: str


class SQLAlchemyFormTransactions:
    """Resolve scoped grants and recheck them under the run lock before accepting at most one decision."""

    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def ensure_run_not_stopped(self, form: Form) -> None:
        """Reject an already-authorized form's stopped run without changing state."""
        if form.workflow_run_id is not None:
            repository = WorkflowRepositoryFactory.create_api_workflow_run_repository(self._session_factory)
            run = repository.get_workflow_run_by_id(
                tenant_id=form.tenant_id, app_id=form.app_id, run_id=form.workflow_run_id
            )
            if run is not None and run.status == WorkflowExecutionStatus.STOPPED:
                raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)

    def record_form_view(self, form: Form, *, ip_address: str | None) -> None:
        with self._session_factory() as session, session.begin():
            SQLAlchemyAuditRepository(session, form.tenant_id, form.id).record_form_view(viewer_ip_address=ip_address)

    def authorize_public_form(self, *, form_token: str) -> Form:
        """Authorize public access, including file uploads, without recording a page view."""
        token_hash = hashlib.sha256(form_token.encode()).hexdigest()
        with self._session_factory() as session:
            delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
            if (
                delivery is None
                or delivery.auth_type != SubmissionAuthType.EMAIL_OTP
                or not isinstance(delivery.target_snapshot, EmailTargetSnapshot)
            ):
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            repository = SQLAlchemyFormRepository.for_existing_form(
                session, tenant_id=delivery.tenant_id, form_id=delivery.form_id
            )
            if repository is None:
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            form = repository.get_form_by_id(delivery.form_id)
            if form is None:
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            recipient = SQLAlchemyRecipientRepository(session, form.tenant_id, form.id).get_recipient(
                delivery.recipient_id
            )
            if recipient is None:
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            match recipient.subject:
                case EmailRecipientSubject(email):
                    if email.value != delivery.target_snapshot.email_address:
                        raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                case ContactRecipientSubject(contact_id):
                    contact = SQLAlchemyContactRepository(session).get_contacts_by_id(form.tenant_id, contact_id)
                    if (
                        contact is None
                        or contact.type != ContactType.EXTERNAL
                        or contact.email != delivery.target_snapshot.email_address
                    ):
                        raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                case EndUserRecipientSubject():
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            _ensure_form_waiting(form)
            if naive_utc_now() >= min(form.expiration_time, form.global_timeout_deadline):
                raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED)
            return form

    def _resolve(self, session: Session, grant: Grant | ServiceAPIFormActor, token_hash: str) -> _AuthorizedForm:
        """Verify the current recipient using the caller's specific authority inside the supplied transaction."""
        if isinstance(grant, OpenAPIInitiator):
            return self._authorize_openapi(session, actor=grant.actor, token_hash=token_hash)
        if isinstance(grant, ServiceSubmission | ServiceAPIFormActor):
            actor = grant.actor if isinstance(grant, ServiceSubmission) else grant
            return self._authorize_service_api(session, actor=actor, token_hash=token_hash)
        if isinstance(grant, EmailSubmission):
            return self._authorize_public(session, verified=grant.verified)
        if isinstance(grant, WebAppFormActor):
            return self._authorize_web_app(session, actor=grant, token_hash=token_hash)
        if isinstance(grant, IMFormActor):
            authorized = self._authorize_im_form(session, actor=grant, token_hash=token_hash)
            _ensure_form_waiting(authorized.form)
            return authorized
        return self._authorize_console(session, account_id=grant, token_hash=token_hash)

    def resolve(self, grant: Grant | ServiceAPIFormActor, token_hash: str) -> Form:
        """Read the current frozen form without holding a transaction across input reconstruction."""
        with self._session_factory() as session:
            return self._resolve(session, grant, token_hash).form

    def accept(
        self,
        grant: Grant,
        token_hash: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        normalized: Mapping[str, Segment],
    ) -> Form:
        """Lock the run before the form, recheck the grant, and commit the decision and audit together."""
        with self._session_factory() as session, session.begin():
            authorized = self._resolve(session, grant, token_hash)
            form = authorized.form
            if form.workflow_run_id is not None:
                # Keep the run-before-form lock order shared with expiration.
                workflow_run_repository = WorkflowRepositoryFactory.create_api_workflow_run_repository(
                    self._session_factory
                )
                run = workflow_run_repository.get_workflow_run_by_id_for_update(
                    session,
                    tenant_id=form.tenant_id,
                    app_id=form.app_id,
                    run_id=form.workflow_run_id,
                )
                if run is None:
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                if run.status == WorkflowExecutionStatus.STOPPED:
                    raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)
                if run.status != WorkflowExecutionStatus.PAUSED:
                    raise HumanInputFormError(HumanInputFormErrorCode.WORKFLOW_NOT_ACTIVE)
                # PAUSED can be persisted before the checkpoint. Accept only
                # after its active pause is committed so resume has state to load.
                if not workflow_run_repository.has_active_workflow_pause(
                    session,
                    tenant_id=form.tenant_id,
                    app_id=form.app_id,
                    run_id=run.id,
                ):
                    raise HumanInputFormError(HumanInputFormErrorCode.WORKFLOW_NOT_ACTIVE)
                # The run lock may have waited for another transaction. Recheck
                # current recipient authorization before accepting the form.
                authorized = self._resolve(session, grant, token_hash)
            form, recipient = authorized.form, authorized.recipient
            result = SQLAlchemyFormRepository(session, form.tenant_id, form.app_id).submit_form(
                form.id,
                submitted_by_recipient_id=recipient.id,
                submitted_by_delivery_id=authorized.delivery.id,
                selected_action_id=action,
                raw_submission_inputs=inputs,
                normalized_submission_data=normalized,
            )
            match result:
                case FormSubmissionFailure.NOT_FOUND:
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                case FormSubmissionFailure.ALREADY_SUBMITTED:
                    raise HumanInputFormError(HumanInputFormErrorCode.ALREADY_SUBMITTED, form_id=form.id)
                case FormSubmissionFailure.FORM_EXPIRED | FormSubmissionFailure.GLOBAL_TIMEOUT:
                    raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)
                case Form():
                    form = result

            if isinstance(grant, ServiceSubmission):
                SQLAlchemyAuditRepository(session, form.tenant_id, form.id).record_service_api_submission(
                    recipient_id=recipient.id, end_user_id=grant.end_user_id
                )
            elif isinstance(grant, EmailSubmission):
                record_verified_submission(session, grant.verified, ip_address=grant.ip_address)
        return form

    def verify_im_callback(self, *, actor: IMFormActor, token_hash: str, ip_address: str | None) -> None:
        """Commit verification evidence before surfacing a rejection to the IM consumer."""
        verification = self._verify_im_callback(actor=actor, token_hash=token_hash, ip_address=ip_address)
        if isinstance(verification, _IMCallbackRejection):
            raise HumanInputFormError(verification.code)

    @staticmethod
    def _authorize_openapi(session: Session, *, actor: AccountId | WebAppFormActor, token_hash: str) -> _AuthorizedForm:
        """Authorize initiator entries using the existing Console or EndUser rules.

        Notification and Email-proof tokens are not OpenAPI approval authority.
        Account identity is global; the Console rule resolves its current Contact
        in the delivery's workspace. EndUsers retain their app-owned context.
        """
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
        if delivery is None or not isinstance(delivery.target_snapshot, InitiatorSnapshot):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if isinstance(actor, WebAppFormActor):
            return SQLAlchemyFormTransactions._authorize_web_app(session, actor=actor, token_hash=token_hash)
        return SQLAlchemyFormTransactions._authorize_console(session, account_id=actor, token_hash=token_hash)

    @staticmethod
    def _authorize_service_api(
        session: Session,
        *,
        actor: ServiceAPIFormActor,
        token_hash: str,
    ) -> _AuthorizedForm:
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
        if (
            delivery is None
            or delivery.tenant_id != actor.tenant_id
            or delivery.auth_type != SubmissionAuthType.WEB_APP
            or not isinstance(delivery.target_snapshot, InitiatorSnapshot)
        ):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        repository = SQLAlchemyFormRepository.for_existing_form(
            session,
            tenant_id=actor.tenant_id,
            form_id=delivery.form_id,
        )
        if repository is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        form = repository.get_form_by_id(delivery.form_id)
        if form is None or form.app_id != actor.app_id:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        recipient = SQLAlchemyRecipientRepository(session, actor.tenant_id, form.id).get_recipient(
            delivery.recipient_id
        )
        if recipient is None or not isinstance(recipient.subject, EndUserRecipientSubject):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        # Service API authorizes the application, not a browser passport.
        # Do not require the submitted user to equal the original recipient.
        _ensure_form_waiting(form)
        if naive_utc_now() >= min(form.expiration_time, form.global_timeout_deadline):
            raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)
        return _AuthorizedForm(form, recipient, delivery)

    @staticmethod
    def _authorize_console(session: Session, *, account_id: AccountId, token_hash: str) -> _AuthorizedForm:
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
        if delivery is None or delivery.auth_type != SubmissionAuthType.CONSOLE:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        app_id = SQLAlchemyFormRepository.find_app_id(session, tenant_id=delivery.tenant_id, form_id=delivery.form_id)
        if app_id is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        form = SQLAlchemyFormRepository(session, delivery.tenant_id, app_id).get_form_by_id(delivery.form_id)
        if form is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        recipient = SQLAlchemyRecipientRepository(session, form.tenant_id, form.id).get_recipient(delivery.recipient_id)
        if recipient is None or not isinstance(recipient.subject, ContactRecipientSubject):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        # Resolve the current Account in the delivery's workspace, not the
        # browser's active workspace, and never authenticate by email equality.
        contact = SQLAlchemyContactRepository(session).get_contact_by_account_id(form.tenant_id, account_id)
        if contact is None or contact.id != recipient.subject.contact_id:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        _ensure_form_waiting(form)
        return _AuthorizedForm(form, recipient, delivery)

    @staticmethod
    def _authorize_web_app(session: Session, *, actor: WebAppFormActor, token_hash: str) -> _AuthorizedForm:
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
        if (
            delivery is None
            or delivery.auth_type != SubmissionAuthType.WEB_APP
            or delivery.tenant_id != actor.tenant_id
        ):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        form = SQLAlchemyFormRepository(session, actor.tenant_id, actor.app_id).get_form_by_id(delivery.form_id)
        if form is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        recipient = SQLAlchemyRecipientRepository(session, actor.tenant_id, form.id).get_recipient(
            delivery.recipient_id
        )
        if recipient is None or not isinstance(recipient.subject, EndUserRecipientSubject):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if recipient.subject.end_user_id != actor.end_user_id:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        _ensure_form_waiting(form)
        return _AuthorizedForm(form, recipient, delivery)

    @staticmethod
    def _authorize_public(session: Session, *, verified: VerifiedEmail) -> _AuthorizedForm:
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(verified.delivery.token_hash)
        if delivery is None or delivery.auth_type != SubmissionAuthType.EMAIL_OTP:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if delivery.id != verified.delivery.id or not isinstance(delivery.target_snapshot, EmailTargetSnapshot):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        form = SQLAlchemyFormRepository(session, delivery.tenant_id, verified.app_id).get_form_by_id(delivery.form_id)
        if form is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        recipient = SQLAlchemyRecipientRepository(session, form.tenant_id, form.id).get_recipient(delivery.recipient_id)
        if recipient is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        match verified.subject:
            case EmailSubject():
                if not isinstance(recipient.subject, EmailRecipientSubject):
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                if recipient.subject.email.value != verified.subject.email:
                    raise EmailOtpError(OtpFailure.STALE)
            case ExternalContactSubject():
                if not isinstance(recipient.subject, ContactRecipientSubject):
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                if recipient.subject.contact_id != verified.subject.contact_id:
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                contact = SQLAlchemyContactRepository(session).get_contacts_by_id(
                    form.tenant_id, recipient.subject.contact_id
                )
                if contact is None or contact.type != ContactType.EXTERNAL:
                    raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
                if contact.email != verified.subject.email:
                    raise EmailOtpError(OtpFailure.STALE)
        _ensure_form_waiting(form)
        return _AuthorizedForm(form, recipient, delivery)

    def _verify_im_callback(
        self, *, actor: IMFormActor, token_hash: str, ip_address: str | None
    ) -> Recipient | _IMCallbackRejection:
        with self._session_factory() as session, session.begin():
            # No audit attribution until the authenticated route and stored
            # delivery resolve a form in the same Provider tenant/workspace.
            context = self._resolve_im_form_context(session, actor=actor, token_hash=token_hash)
            if isinstance(context, _IMCallbackRejection):
                self._log_im_callback_rejection(actor=actor, rejection=context, context=None)
                return context
            verification = self._check_im_recipient(session, actor=actor, context=context)
            if isinstance(verification, _IMCallbackRejection):
                succeeded = False
                reason = verification.reason
            else:
                succeeded = True
                reason = "verified"
            SQLAlchemyAuditRepository(session, context.form.tenant_id, context.form.id).record_im_callback_verification(
                succeeded=succeeded,
                request_ip_address=ip_address,
                reason=reason,
            )
        # Verification audits commit before the caller translates a rejection
        # or attempts form submission.
        if isinstance(verification, _IMCallbackRejection):
            self._log_im_callback_rejection(actor=actor, rejection=verification, context=context)
        return verification

    @staticmethod
    def _log_im_callback_rejection(
        *, actor: IMFormActor, rejection: _IMCallbackRejection, context: _IMFormContext | None
    ) -> None:
        tenant_id = context.form.tenant_id if context is not None else None
        form_id = context.form.id if context is not None else None
        logger.warning(
            "Rejected IM callback channel_id=%s tenant_id=%s form_id=%s code=%s reason=%s",
            actor.channel_id,
            tenant_id,
            form_id,
            rejection.code.value,
            rejection.reason,
            extra={
                "channel_id": actor.channel_id,
                "tenant_id": tenant_id,
                "form_id": form_id,
                "delivery_id": context.delivery.id if context is not None else None,
                "recipient_id": context.delivery.recipient_id if context is not None else None,
                "im_provider": actor.provider.value,
                "provider_tenant_id": actor.provider_tenant_id,
                "callback_provider_user_id": actor.provider_user_id,
                "target_provider_user_id": context.target.im_provider_user_id if context is not None else None,
                "error_code": rejection.code.value,
                "rejection_reason": rejection.reason,
            },
        )

    @classmethod
    def _authorize_im_form(cls, session: Session, *, actor: IMFormActor, token_hash: str) -> _AuthorizedForm:
        """Require current IM recipient authorization for submission and resume repair.

        Rejections raise here; callback verification retains them to commit its audit.
        """
        context = cls._resolve_im_form_context(session, actor=actor, token_hash=token_hash)
        if isinstance(context, _IMCallbackRejection):
            cls._log_im_callback_rejection(actor=actor, rejection=context, context=None)
            raise HumanInputFormError(context.code)
        recipient = cls._check_im_recipient(session, actor=actor, context=context)
        if isinstance(recipient, _IMCallbackRejection):
            cls._log_im_callback_rejection(actor=actor, rejection=recipient, context=context)
            raise HumanInputFormError(recipient.code)
        return _AuthorizedForm(context.form, recipient, context.delivery)

    @staticmethod
    def _resolve_im_form_context(
        session: Session, *, actor: IMFormActor, token_hash: str
    ) -> _IMFormContext | _IMCallbackRejection:
        """Resolve trusted form ownership without granting the callback user access.

        This context lets recipient verification failures be audited against the form.
        """
        route = SQLAlchemyIMWebhookChannelRepository(session).find_by_channel_id(actor.channel_id)
        if route is None:
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Callback channel was not found.")
        if route.channel.provider is not actor.provider:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback provider does not match the channel provider."
            )
        if route.channel.provider_tenant_id != actor.provider_tenant_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback provider tenant does not match the channel tenant."
            )
        delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(token_hash)
        if delivery is None:
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Callback delivery was not found.")
        if delivery.auth_type is not SubmissionAuthType.IM:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback delivery does not use IM authentication."
            )
        if isinstance(route.scope, WorkspaceScope) and route.scope.id != delivery.tenant_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Channel and delivery belong to different workspaces."
            )
        target = delivery.target_snapshot
        if not isinstance(target, IMUserTargetSnapshot):
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Delivery target is not an IM user.")
        if target.im_provider is not actor.provider:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback provider does not match the delivery target provider."
            )
        if target.im_tenant_id != actor.provider_tenant_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback provider tenant does not match the delivery target tenant."
            )
        app_id = SQLAlchemyFormRepository.find_app_id(session, tenant_id=delivery.tenant_id, form_id=delivery.form_id)
        if app_id is None:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Form ownership could not be resolved for the delivery."
            )
        form = SQLAlchemyFormRepository(session, delivery.tenant_id, app_id).get_form_by_id(delivery.form_id)
        if form is None:
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Callback form was not found.")
        return _IMFormContext(form=form, delivery=delivery, target=target)

    @staticmethod
    def _check_im_recipient(
        session: Session, *, actor: IMFormActor, context: _IMFormContext
    ) -> Recipient | _IMCallbackRejection:
        form, delivery, target = context.form, context.delivery, context.target
        if target.im_provider_user_id != actor.provider_user_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback user does not match the delivery target user."
            )
        recipient = SQLAlchemyRecipientRepository(session, form.tenant_id, form.id).get_recipient(delivery.recipient_id)
        if recipient is None:
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Callback recipient was not found.")
        if not isinstance(recipient.subject, ContactRecipientSubject):
            return _IMCallbackRejection(HumanInputFormErrorCode.NOT_FOUND, "Callback recipient is not a contact.")
        # Matching a Provider user must not revive a card after rebinding.
        # The delivered Binding must still be effective for this Contact.
        contact = SQLAlchemyContactRepository(session).get_contacts_by_id(form.tenant_id, recipient.subject.contact_id)
        if contact is None:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback contact is no longer available in the workspace."
            )
        if contact.type is ContactType.EXTERNAL:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "External contacts cannot authenticate IM callbacks."
            )
        binding = SQLAlchemyIMBindingRepository(session, actor.channel_id).get_effective(form.tenant_id, contact.id)
        if binding is None:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback contact has no effective IM binding for the channel."
            )
        if binding.id != target.im_binding_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback contact binding has changed since delivery."
            )
        identity = SQLAlchemyIMIdentityRepository(session, actor.channel_id).get(binding.identity_id)
        if identity is None:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback binding identity was not found in the channel."
            )
        if identity.provider_user_id != actor.provider_user_id:
            return _IMCallbackRejection(
                HumanInputFormErrorCode.NOT_FOUND, "Callback user does not match the bound identity user."
            )
        return recipient

    def submitted_im_form(
        self, *, actor: IMFormActor, token_hash: str, action: str, inputs: Mapping[str, JsonValue]
    ) -> tuple[Form, bool]:
        # Approval commit and broker publication are separate. A redelivery can
        # repair a failed resume publication without changing the saved approval.
        with self._session_factory() as session, session.begin():
            authorized = self._authorize_im_form(session, actor=actor, token_hash=token_hash)
            form, recipient = authorized.form, authorized.recipient
            submission = form.submission
            if (
                submission is None
                or submission.submitted_by_recipient_id != recipient.id
                or submission.selected_action_id != action
                or submission.raw_submission_inputs != inputs
            ):
                raise HumanInputFormError(HumanInputFormErrorCode.ALREADY_SUBMITTED)
            should_resume = False
            if form.workflow_run_id is not None:
                repository = WorkflowRepositoryFactory.create_api_workflow_run_repository(self._session_factory)
                run = repository.get_workflow_run_by_id_for_update(
                    session, tenant_id=form.tenant_id, app_id=form.app_id, run_id=form.workflow_run_id
                )
                should_resume = run is not None and run.status == WorkflowExecutionStatus.PAUSED
        return form, should_resume


def _ensure_form_waiting(form: Form) -> None:
    if form.status == HumanInputFormStatus.SUBMITTED:
        raise HumanInputFormError(HumanInputFormErrorCode.ALREADY_SUBMITTED, form_id=form.id)
    if form.status in (HumanInputFormStatus.TIMEOUT, HumanInputFormStatus.EXPIRED):
        raise HumanInputFormError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)
