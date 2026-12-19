"""Close the scoped recipient read before any channel I/O and commit each attempt independently."""

from __future__ import annotations

from collections.abc import Callable, Sequence

import sqlalchemy as sa
from sqlalchemy.orm import Session

from domain.human_input.enums import HumanInputFormStatus
from domain.human_input_v2.delivery import (
    Delivery,
    DeliveryAttempt,
    DeliveryAttemptCreateParams,
    DeliveryCreateParams,
    HumanInputDeliveryError,
    IMMessageType,
    IMUserTargetSnapshot,
)
from domain.human_input_v2.directory import ProviderUserId
from domain.human_input_v2.form import Form
from domain.human_input_v2.im_provider import (
    MessageLocator,
)
from domain.human_input_v2.recipients import (
    ContactRecipientSubject,
    EndUserRecipientSubject,
    Recipient,
)
from domain.human_input_v2.values import ContactId, TenantId
from models.model import EndUser
from repositories.human_input_v2.sqlalchemy_contact_repository import SQLAlchemyContactRepository
from repositories.human_input_v2.sqlalchemy_delivery_attempt_repository import SQLAlchemyDeliveryAttemptRepository
from repositories.human_input_v2.sqlalchemy_delivery_repository import SQLAlchemyDeliveryRepository
from repositories.human_input_v2.sqlalchemy_form_repository import SQLAlchemyFormRepository
from repositories.human_input_v2.sqlalchemy_im_binding_repository import SQLAlchemyIMBindingRepository
from repositories.human_input_v2.sqlalchemy_im_channel_repository import (
    DeploymentIMChannelReader,
    WorkspaceIMChannelReader,
)
from repositories.human_input_v2.sqlalchemy_im_identity_repository import SQLAlchemyIMIdentityRepository
from repositories.human_input_v2.sqlalchemy_recipient_repository import SQLAlchemyRecipientRepository
from services.human_input_v2.contact_contracts import ContactType
from services.human_input_v2.delivery_contracts import DeliveryFacts, IMTarget
from services.human_input_v2.im_channel_contracts import IMChannel, IMChannelStatus


class SQLAlchemyDeliveryTransactions:
    def __init__(self, sessions: Callable[[], Session], centrally_managed: Callable[[], bool]) -> None:
        self._session_factory = sessions
        self._centrally_managed = centrally_managed

    def load(self, form: Form, recipients: Sequence[Recipient]) -> DeliveryFacts:
        with self._session_factory() as session, session.begin():
            current_recipients = {
                recipient.id: recipient
                for recipient in SQLAlchemyRecipientRepository(session, form.tenant_id, form.id).list_recipients()
            }
            if any(recipient.id not in current_recipients for recipient in recipients):
                raise HumanInputDeliveryError("Recipient does not belong to this form")
            recipients = tuple(current_recipients[recipient.id] for recipient in recipients)
            contact_ids = tuple(
                recipient.subject.contact_id
                for recipient in recipients
                if isinstance(recipient.subject, ContactRecipientSubject)
            )
            contacts = {
                contact.id: contact
                for contact in SQLAlchemyContactRepository(session).get_contacts_by_ids(form.tenant_id, contact_ids)
            }
            im_targets = self._load_im_targets(
                session,
                form,
                tuple(contact.id for contact in contacts.values() if contact.type != ContactType.EXTERNAL),
            )
            end_user_ids = tuple(
                recipient.subject.end_user_id
                for recipient in recipients
                if isinstance(recipient.subject, EndUserRecipientSubject)
            )
            available_end_users = (
                set(
                    session.scalars(
                        sa.select(EndUser.id).where(
                            EndUser.id.in_(end_user_ids),
                            EndUser.tenant_id == form.tenant_id,
                            EndUser.app_id == form.app_id,
                        )
                    )
                )
                if end_user_ids
                else set()
            )

            return DeliveryFacts(recipients, contacts, im_targets, available_end_users)

    def _load_im_targets(
        self, session: Session, form: Form, contact_ids: Sequence[ContactId]
    ) -> dict[ContactId, IMTarget]:
        """Read one owner Channel and batch its effective targets in the caller's transaction.

        Require visible internal Contacts. Disconnected/missing Channels and
        missing Bindings or Identities yield no IM target; no external I/O occurs.
        """
        if not contact_ids:
            return {}
        channel = (
            DeploymentIMChannelReader(session).get()
            if self._centrally_managed()
            else WorkspaceIMChannelReader(session, form.tenant_id).get()
        )
        if channel is None or channel.status != IMChannelStatus.CONNECTED:
            return {}
        bindings = SQLAlchemyIMBindingRepository(session, channel.id).get_effective_many(form.tenant_id, contact_ids)
        identities = {
            identity.id: identity
            for identity in SQLAlchemyIMIdentityRepository(session, channel.id).get_many(
                tuple(binding.identity_id for binding in bindings)
            )
        }
        return {
            binding.contact_id: IMTarget(
                channel, binding.id, ProviderUserId(identities[binding.identity_id].provider_user_id)
            )
            for binding in bindings
            if binding.identity_id in identities
        }

    def create(self, form: Form, params: DeliveryCreateParams) -> Delivery:
        with self._session_factory() as session, session.begin():
            return SQLAlchemyDeliveryRepository(session).create_delivery(
                tenant_id=form.tenant_id, form_id=form.id, params=params
            )

    def record(
        self, delivery: Delivery, outcome: DeliveryAttemptCreateParams, *, message_locator: MessageLocator | None
    ) -> DeliveryAttempt:
        with self._session_factory() as session, session.begin():
            if message_locator is not None:
                updated = SQLAlchemyDeliveryRepository(session).set_im_message_locator(
                    tenant_id=delivery.tenant_id,
                    form_id=delivery.form_id,
                    delivery_id=delivery.id,
                    message_locator=message_locator,
                )
                if updated is None:
                    raise ValueError("The original delivery is missing while recording its message identity")
            # The accepted message identity and send outcome must commit together.
            attempt = SQLAlchemyDeliveryAttemptRepository(session, delivery.tenant_id, delivery.form_id).record_attempt(
                delivery.id, outcome
            )
            if attempt is None:
                raise ValueError("The original delivery is missing while recording its result")
        return attempt

    def list_deliveries(self, form: Form) -> tuple[Delivery, ...]:
        with self._session_factory() as session:
            return SQLAlchemyDeliveryRepository(session).list_deliveries(tenant_id=form.tenant_id, form_id=form.id)

    def submitted_card(
        self, tenant_id: TenantId, form_id: str, delivery_id: str
    ) -> tuple[Form, IMUserTargetSnapshot, IMChannel | None] | None:
        with self._session_factory() as session:
            repository = SQLAlchemyFormRepository.for_existing_form(session, tenant_id=tenant_id, form_id=form_id)
            if repository is None:
                return None
            form = repository.get_form_by_id(form_id)
            if form is None or form.status != HumanInputFormStatus.SUBMITTED:
                return None
            delivery = SQLAlchemyDeliveryRepository(session).get_delivery(
                tenant_id=tenant_id, form_id=form_id, delivery_id=delivery_id
            )
            if delivery is None:
                return None
            target = delivery.target_snapshot
            if (
                not isinstance(target, IMUserTargetSnapshot)
                or target.message_type != IMMessageType.CARD
                or target.message_locator is None
            ):
                return None
            channel = (
                DeploymentIMChannelReader(session).get()
                if self._centrally_managed()
                else WorkspaceIMChannelReader(session, tenant_id).get()
            )

            return form, target, channel
