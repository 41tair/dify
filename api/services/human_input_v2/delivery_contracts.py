"""Detached notification targets and transaction boundaries for one delivery round."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from domain.human_input_v2.delivery import (
    Delivery,
    DeliveryAttempt,
    DeliveryAttemptCreateParams,
    DeliveryCreateParams,
    IMUserTargetSnapshot,
)
from domain.human_input_v2.directory import ProviderUserId
from domain.human_input_v2.form import Form
from domain.human_input_v2.im_provider import (
    MessageLocator,
)
from domain.human_input_v2.recipients import (
    Recipient,
)
from domain.human_input_v2.values import ContactId, IMBindingId, TenantId
from services.human_input_v2.contact_contracts import Contact
from services.human_input_v2.im_channel_contracts import IMChannel


@dataclass(frozen=True, slots=True)
class IMTarget:
    channel: IMChannel
    binding_id: IMBindingId
    user_id: ProviderUserId


@dataclass(frozen=True, slots=True)
class DeliveryFacts:
    recipients: tuple[Recipient, ...]
    contacts: Mapping[ContactId, Contact]
    im_targets: Mapping[ContactId, IMTarget]
    available_end_users: set[str]


class DeliveryTransactions(Protocol):
    def load(self, form: Form, recipients: Sequence[Recipient]) -> DeliveryFacts: ...
    def create(self, form: Form, params: DeliveryCreateParams) -> Delivery: ...
    def record(
        self, delivery: Delivery, outcome: DeliveryAttemptCreateParams, *, message_locator: MessageLocator | None
    ) -> DeliveryAttempt: ...


class CardReads(Protocol):
    def list_deliveries(self, form: Form) -> tuple[Delivery, ...]: ...
    def submitted_card(
        self, tenant_id: TenantId, form_id: str, delivery_id: str
    ) -> tuple[Form, IMUserTargetSnapshot, IMChannel | None] | None: ...
