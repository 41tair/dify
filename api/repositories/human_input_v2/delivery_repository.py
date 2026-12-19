"""Persistence contract for frozen form delivery and access information."""

from __future__ import annotations

from typing import Protocol

from domain.human_input_v2.delivery import Delivery, DeliveryCreateParams
from domain.human_input_v2.im_provider import MessageLocator
from domain.human_input_v2.values import TenantId


class DeliveryRepository(Protocol):
    """Delivery creation, frozen access lookup, and accepted IM message identities.

    The caller owns the transaction; implementations never commit or roll it
    back. Callers guarantee that the recipient exists and belongs to the supplied
    tenant and form; creation does not recheck membership. Token lookup establishes
    the candidate delivery's owner context from storage. Targets and authentication
    facts are frozen at creation; an accepted message's locator is added to its IM
    snapshot after sending. This repository does not resolve recipients,
    select endpoints, authenticate actors, generate tokens, or send messages.
    All timestamps are naive UTC.
    """

    def list_deliveries(self, *, tenant_id: TenantId, form_id: str) -> tuple[Delivery, ...]:
        """Read the form's owner-scoped deliveries, ordered by ID."""
        ...

    def get_delivery(self, *, tenant_id: TenantId, form_id: str, delivery_id: str) -> Delivery | None:
        """Read one owner-scoped delivery; missing or foreign-owned returns None."""
        ...

    def set_im_message_locator(
        self, *, tenant_id: TenantId, form_id: str, delivery_id: str, message_locator: MessageLocator
    ) -> Delivery | None:
        """Save the exact accepted IM message identity in the caller's transaction.

        Return None for an absent or foreign-owned delivery. The same locator
        is idempotent. A different locator or a non-IM target raises ValueError.
        Subsequent failed attempts never clear the accepted message identity.
        All other target fields, including unknown extensions, remain unchanged.
        """
        ...

    def create_delivery(self, *, tenant_id: TenantId, form_id: str, params: DeliveryCreateParams) -> Delivery:
        """Create one delivery with generated ID and timestamps.

        The caller guarantees recipient existence and tenant/form membership.
        Each call creates a separate delivery. Different recipients may share an
        endpoint; that does not suppress creation. Callers reuse persisted
        deliveries for subsequent send attempts.
        """
        ...

    def get_delivery_by_token_hash(self, token_hash: str) -> Delivery | None:
        """Locate a candidate delivery by its exact hash without prior owner context.

        Missing hashes return None. Return the persisted tenant and form with
        the candidate so callers can perform subsequent owner-scoped checks.
        Ambiguous hashes, including matches across different owners, must fail
        instead of selecting an arbitrary recipient. Lookup alone does not
        authenticate an actor or check whether the form may still be submitted.
        """
        ...

    def get_initiator_delivery(self, *, tenant_id: TenantId, form_id: str) -> Delivery | None:
        """Read the original interaction entry when a waiting form is revisited.

        Scope by tenant/form and the persisted Initiator target type. Missing
        returns None; multiple entries for the form fail rather than selecting
        a token. The caller establishes app ownership before this lookup.
        This read neither creates another delivery nor authenticates an actor.
        """
        ...
