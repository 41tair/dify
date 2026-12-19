"""Application ownership and durable proof audits for public approvals."""

from collections.abc import Callable
from hashlib import sha256

import sqlalchemy as sa
from sqlalchemy.orm import Session

from domain.human_input.enums import HumanInputFormStatus
from domain.human_input_v2.delivery import Delivery, EmailTargetSnapshot, SubmissionAuthType
from domain.human_input_v2.values import TenantId
from graphon.enums import WorkflowExecutionStatus
from libs.datetime_utils import naive_utc_now
from models.human_input_v2 import HumanInputAuditEvent, HumanInputForm, OtpVerificationEvent
from models.model import App
from models.workflow import WorkflowRun
from repositories.human_input_v2.recipient_repository import ContactRecipientSubject, EmailRecipientSubject
from repositories.human_input_v2.sqlalchemy_audit_repository import SQLAlchemyAuditRepository
from repositories.human_input_v2.sqlalchemy_contact_repository import SQLAlchemyContactRepository
from repositories.human_input_v2.sqlalchemy_delivery_repository import SQLAlchemyDeliveryRepository
from repositories.human_input_v2.sqlalchemy_recipient_repository import SQLAlchemyRecipientRepository
from services.human_input_v2.contact_contracts import ContactType
from services.human_input_v2.form_errors import EmailOtpError, OtpFailure
from services.human_input_v2.otp_contracts import EmailOtpSubject, EmailSubject, ExternalContactSubject, VerifiedEmail


def _add_audit(
    session: Session, delivery: Delivery, email: str, ip_address: str | None, *, succeeded: bool, reason: str
) -> None:
    session.add(
        HumanInputAuditEvent(
            tenant_id=delivery.tenant_id,
            form_id=delivery.form_id,
            payload=OtpVerificationEvent(
                recipient_id=delivery.recipient_id,
                recipient_email=email,
                submitter_ip_address=ip_address,
                succeeded=succeeded,
                reason=reason,
            ),
        )
    )


def record_verified_submission(session: Session, verified: VerifiedEmail, *, ip_address: str | None) -> None:
    """Append successful proof only to the caller's accepted submission transaction."""
    _add_audit(session, verified.delivery, verified.subject.email, ip_address, succeeded=True, reason="submitted")


class EmailProofRecords:
    """Resolve app-scoped proof recipients and commit independent send or failure audits."""

    def __init__(self, sessions: Callable[[], Session]) -> None:
        self._sessions = sessions

    def sent(self, delivery: Delivery, email: str, ip_address: str | None) -> None:
        """After a successful send, persist the audit even if the challenge has since expired."""
        with self._sessions() as session, session.begin():
            SQLAlchemyAuditRepository(session, delivery.tenant_id, delivery.form_id).record_otp_send(
                recipient_id=delivery.recipient_id, recipient_email=email, sender_ip_address=ip_address
            )

    def rejected(self, delivery: Delivery, email: str, ip_address: str | None, reason: OtpFailure) -> None:
        """Record a failed verification independently of the approval transaction."""
        with self._sessions() as session, session.begin():
            _add_audit(session, delivery, email, ip_address, succeeded=False, reason=reason.value)

    def authorize(
        self, form_token: str, *, submitting: bool = False, ip_address: str | None = None
    ) -> tuple[Delivery, EmailOtpSubject, str]:
        """Return the delivery, email subject, and resolved app ID."""
        with self._sessions() as session:
            delivery = SQLAlchemyDeliveryRepository(session).get_delivery_by_token_hash(
                sha256(form_token.encode()).hexdigest()
            )
            if delivery is None or delivery.auth_type != SubmissionAuthType.EMAIL_OTP:
                raise EmailOtpError(OtpFailure.NOT_FOUND)
            if not isinstance(delivery.target_snapshot, EmailTargetSnapshot):
                raise EmailOtpError(OtpFailure.NOT_FOUND)
            form = session.scalar(
                sa.select(HumanInputForm)
                .join(App, App.id == HumanInputForm.app_id)
                .where(
                    HumanInputForm.id == delivery.form_id,
                    HumanInputForm.tenant_id == delivery.tenant_id,
                    App.tenant_id == delivery.tenant_id,
                )
            )
            if form is None:
                raise EmailOtpError(OtpFailure.NOT_FOUND)
            if form.status == HumanInputFormStatus.SUBMITTED:
                raise EmailOtpError(OtpFailure.SUBMITTED)
            now = naive_utc_now()
            if (
                form.status != HumanInputFormStatus.WAITING
                or form.expiration_time <= now
                or form.global_timeout_deadline <= now
            ):
                raise EmailOtpError(OtpFailure.EXPIRED)
            if form.workflow_run_id is not None:
                run = session.scalar(
                    sa.select(WorkflowRun).where(
                        WorkflowRun.id == form.workflow_run_id,
                        WorkflowRun.tenant_id == delivery.tenant_id,
                        WorkflowRun.app_id == form.app_id,
                    )
                )
                if run is None or run.status not in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.PAUSED):
                    raise EmailOtpError(OtpFailure.EXPIRED)
            recipient = SQLAlchemyRecipientRepository(session, TenantId(delivery.tenant_id), form.id).get_recipient(
                delivery.recipient_id
            )
            if recipient is None:
                raise EmailOtpError(OtpFailure.NOT_FOUND)
            address = delivery.target_snapshot.email_address
            match recipient.subject:
                case EmailRecipientSubject(email):
                    if email.value != address:
                        if submitting:
                            _add_audit(
                                session, delivery, address, ip_address, succeeded=False, reason=OtpFailure.STALE.value
                            )
                            session.commit()
                        raise EmailOtpError(OtpFailure.STALE if submitting else OtpFailure.NOT_FOUND)
                    return delivery, EmailSubject(email=address), form.app_id
                case ContactRecipientSubject(contact_id):
                    contact = SQLAlchemyContactRepository(session).get_contacts_by_id(delivery.tenant_id, contact_id)
                    if contact is None or contact.type != ContactType.EXTERNAL:
                        raise EmailOtpError(OtpFailure.NOT_FOUND)
                    if contact.email != address:
                        if submitting:
                            _add_audit(
                                session, delivery, address, ip_address, succeeded=False, reason=OtpFailure.STALE.value
                            )
                            session.commit()
                        raise EmailOtpError(OtpFailure.STALE if submitting else OtpFailure.NOT_FOUND)
                    return delivery, ExternalContactSubject(contact_id=contact_id, email=address), form.app_id
                case _:
                    raise EmailOtpError(OtpFailure.NOT_FOUND)
