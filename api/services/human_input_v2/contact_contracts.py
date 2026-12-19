"""Immutable Contact values and persistence ports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from pydantic import NaiveDatetime

from domain.human_input_v2.entities import HumanInputContactType, IMBindingScope, IMProvider
from domain.human_input_v2.values import AccountId, ContactId, DirectoryScope, IMBindingId, IMIdentityId, TenantId
from services.human_input_v2.binding_contracts import IMBindingRepository
from services.human_input_v2.identity_contracts import IMIdentity, IMIdentityRepository

ContactType = HumanInputContactType


@dataclass(frozen=True, slots=True)
class Contact:
    """Immutable current Contact projection for one tenant."""

    id: ContactId
    type: ContactType
    name: str
    email: str | None
    avatar_file_id: str | None
    created_at: NaiveDatetime


@dataclass(frozen=True, slots=True)
class ExternalContact:
    """Workspace-owned External Contact data accepted by lifecycle writes."""

    id: ContactId
    name: str
    email: str
    avatar_file_id: str | None
    created_at: NaiveDatetime


@dataclass(frozen=True, slots=True)
class Page[T]:
    """Immutable page returned by Contact repository queries."""

    items: tuple[T, ...]
    page: int
    limit: int


@dataclass(frozen=True, slots=True)
class ContactQuery:
    """Optional keyword and current-type filters shared by list and count."""

    keyword: str = ""
    contact_type: ContactType | None = None


_DEFAULT_CONTACT_QUERY = ContactQuery()


class ContactRepository(Protocol):
    """Tenant-scoped current Contact queries and lifecycle writes."""

    def count_contact(self, tenant_id: TenantId, query: ContactQuery = _DEFAULT_CONTACT_QUERY) -> int: ...

    def list_contact(
        self,
        tenant_id: TenantId,
        page: int,
        limit: int,
        query: ContactQuery = _DEFAULT_CONTACT_QUERY,
    ) -> Page[Contact]: ...

    def get_contacts_by_id(self, tenant_id: TenantId, contact_id: ContactId) -> Contact | None: ...

    def get_contact_by_account_id(self, tenant_id: TenantId, account_id: AccountId) -> Contact | None:
        """Read the current Contact of an authenticated Account without provisioning it.

        Missing, disabled, or unavailable Accounts have no current Contact in
        this workspace. Email matching must never substitute for this identity.
        """
        ...

    def get_contacts_by_account_ids(
        self, tenant_id: TenantId, account_ids: Sequence[AccountId]
    ) -> Mapping[AccountId, Contact]:
        """Read available Account-backed Contacts in one workspace snapshot.

        Missing or unavailable Accounts are omitted. This read never provisions
        identities or substitutes a Contact sharing an Account's Email.
        """
        ...

    def get_contacts_by_ids(
        self,
        tenant_id: TenantId,
        contact_ids: Sequence[ContactId],
    ) -> Sequence[Contact]: ...

    def available(
        self,
        tenant_id: TenantId,
        contact_ids: Sequence[ContactId],
    ) -> Mapping[ContactId, bool]: ...

    def save_external_contact(self, tenant_id: TenantId, external_contact: ExternalContact) -> Contact: ...

    def delete_external_contact(self, tenant_id: TenantId, external_contact: ExternalContact) -> None: ...

    def provision_account_backed_contact(self, account_id: AccountId) -> ContactId: ...

    def query_contacts_by_email(
        self,
        tenant_id: TenantId,
        emails: Sequence[str],
    ) -> Sequence[Contact]: ...


class ContactWriteRepository(ContactRepository, Protocol):
    """Add a locked read for partial updates within an open transaction."""

    def lock_external_contact(self, tenant_id: TenantId, contact_id: ContactId) -> Contact | None:
        """Lock the tenant's profile until commit so concurrent patches merge against current values."""
        ...


CandidateId = ContactId


@dataclass(frozen=True, slots=True)
class OrganizationCandidate:
    id: ContactId
    name: str
    email: str | None
    avatar_file_id: str | None
    created_at: NaiveDatetime


class EnterpriseContactRepository(Protocol):
    """EE-only candidate queries and Platform visibility mutations."""

    def list_organization_candidates(
        self,
        page: int,
        limit: int,
        keyword: str = "",
    ) -> Sequence[OrganizationCandidate]: ...

    def count_organization_candidates(self, keyword: str = "") -> int: ...

    def create_platform_entry(
        self,
        tenant_id: TenantId,
        candidate_id: ContactId,
        added_by_account_id: AccountId,
    ) -> None: ...

    def delete_platform_entry(self, tenant_id: TenantId, contact_id: ContactId) -> None: ...


@dataclass(frozen=True, slots=True)
class IMBinding:
    """Contact-facing read value for one current IM binding."""

    id: IMBindingId
    scope: IMBindingScope
    contact_id: ContactId
    identity_id: IMIdentityId
    provider: IMProvider


class ContactIMBindingRepository(Protocol):
    """Tenant-scoped read-only port for Contact IM bindings."""

    def get_im_bindings(
        self,
        tenant_id: TenantId,
        contact_ids: Sequence[ContactId],
    ) -> Sequence[IMBinding]: ...


class ContactErrorCode(StrEnum):
    INVALID_OWNER = "invalid_owner"
    CONFLICT = "contact_conflict"
    NOT_FOUND = "contact_not_found"
    ACCOUNT_NOT_FOUND = "account_not_found"


class ContactError(RuntimeError):
    """Stable expected failure raised by Contact lifecycle operations."""

    def __init__(self, code: ContactErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ContactWithIMBindings:
    contact: Contact
    im_bindings: tuple[IMBinding, ...]


@dataclass(frozen=True, slots=True)
class IMBindingDetail:
    binding: IMBinding
    identity: IMIdentity


@dataclass(frozen=True, slots=True)
class ContactDetails:
    contact: ContactWithIMBindings
    im_binding_details: tuple[IMBindingDetail, ...]


class IMBindingCommandErrorCode(StrEnum):
    """Stable application failures suitable for transport-specific mapping."""

    INTEGRATION_NOT_CONFIGURED = "im_integration_not_configured"
    CONTACT_NOT_FOUND = "contact_not_found"
    IDENTITY_NOT_FOUND = "im_identity_not_found"
    BINDING_NOT_FOUND = "im_binding_not_found"
    BINDING_CONFLICT = "im_binding_conflict"
    INVALID_SCOPE = "invalid_im_binding_scope"


class IMBindingCommandError(RuntimeError):
    """Expected manual-binding rejection without persistence implementation detail."""

    def __init__(self, code: IMBindingCommandErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ChannelBindings:
    """A single resolved channel pins the provider, identities and writes together."""

    provider: IMProvider
    identities: IMIdentityRepository
    bindings: IMBindingRepository


@dataclass(frozen=True, slots=True)
class ContactStores:
    """Transaction-local ports. A missing channel leaves contacts available without IM."""

    contacts: ContactWriteRepository
    projections: ContactIMBindingRepository
    enterprise: EnterpriseContactRepository
    channel: ChannelBindings | None


class ContactTransactions(Protocol):
    """Open one directory snapshot, close it on return and roll back every failed command.

    Each workspace lookup uses its tenant ID even when the IM directory is deployment-wide.
    Writes share a transaction across the complete batch. The contact email and binding
    endpoint constraints reject collisions, and manual replacement locks current identities.
    """

    def open(self, scope: DirectoryScope, *, write: bool) -> AbstractContextManager[ContactStores]:
        """Yield channel-bound ports. Only a successful write commits, and no port may escape."""
        ...


@dataclass(frozen=True, slots=True)
class ContactPage[T]:
    """A page of projected contacts and a count computed with the same filter."""

    items: tuple[T, ...]
    page: int
    limit: int
    total: int


@dataclass(frozen=True, slots=True)
class ExternalContactPatch:
    """None keeps name and email. Only an explicitly supplied avatar can clear the image."""

    name: str | None
    email: str | None
    avatar_supplied: bool
    avatar_file_id: str | None
