"""Frozen recipient sources and their resolved delivery identities."""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, NaiveDatetime

from domain.human_input_v2.values import ContactId, NormalizedEmail, RecipientId, TenantId


class RecipientType(enum.StrEnum):
    CONTACT = enum.auto()
    DYNAMIC_EMAIL = enum.auto()
    ONETIME_EMAIL = enum.auto()
    INITIATOR = enum.auto()
    ALL_WORKSPACE_CONTACTS = enum.auto()


class Contact(BaseModel):
    type: Literal[RecipientType.CONTACT] = RecipientType.CONTACT

    contact_id: str


class DynamicEmail(BaseModel):
    type: Literal[RecipientType.DYNAMIC_EMAIL] = RecipientType.DYNAMIC_EMAIL

    selector: Sequence[str]


class OnetimeEmail(BaseModel):
    type: Literal[RecipientType.ONETIME_EMAIL] = RecipientType.ONETIME_EMAIL

    email: str


class Initiator(BaseModel):
    type: Literal[RecipientType.INITIATOR] = RecipientType.INITIATOR


class AllWorkspaceContacts(BaseModel):
    """Migration marker preserving legacy whole-workspace recipient intent.

    Runtime expansion is deliberately owned by the recipient resolver rather
    than the node-data migration helper.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    type: Literal[RecipientType.ALL_WORKSPACE_CONTACTS] = RecipientType.ALL_WORKSPACE_CONTACTS


RecipientConfig = Annotated[
    Contact | DynamicEmail | OnetimeEmail | Initiator | AllWorkspaceContacts,
    Discriminator("type"),
]


@dataclass(frozen=True, slots=True)
class ContactRecipientSubject:
    """A resolved Contact identity, independent of its delivery endpoints."""

    contact_id: ContactId


@dataclass(frozen=True, slots=True)
class EmailRecipientSubject:
    """A direct email recipient without a Contact identity."""

    email: NormalizedEmail


@dataclass(frozen=True, slots=True)
class EndUserRecipientSubject:
    """An EndUser whose app ownership has already been verified by the caller."""

    end_user_id: str


type RecipientSubject = ContactRecipientSubject | EmailRecipientSubject | EndUserRecipientSubject


@dataclass(frozen=True, slots=True)
class Recipient:
    """Persisted recipient independent of ORM lifetime and delivery channel.

    subject identifies a Contact, a direct email recipient, or an EndUser.
    name is captured at creation and is None for subjects without a name;
    it is never refreshed from a directory.
    sources preserves the original configurations for provenance only. Reading
    them does not resolve or refresh this recipient's identity.
    """

    id: RecipientId
    tenant_id: TenantId
    form_id: str
    subject: RecipientSubject
    sources: tuple[RecipientConfig, ...]
    name: str | None
    created_at: NaiveDatetime
    updated_at: NaiveDatetime


@dataclass(frozen=True, slots=True)
class RecipientCreateParams:
    """One concrete subject produced by the caller's recipient resolution.

    subject and name are supplied explicitly; the repository must not derive
    them from sources. sources is an already-collected history
    of configurations that selected this subject, stored without interpretation.

    Selector evaluation, initiator resolution, Contact expansion, and source
    merging belong to the caller. Values are already validated and normalized
    at their ingress boundaries; this value object performs no normalization.
    """

    subject: RecipientSubject
    sources: tuple[RecipientConfig, ...]
    name: str | None
