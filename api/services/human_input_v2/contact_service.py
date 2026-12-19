"""Application orchestration for workspace Contact management surfaces."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from domain.human_input_v2.values import ContactId, TenantId
from services.human_input_v2.contact_contracts import (
    Contact,
    ContactDetails,
    ContactError,
    ContactErrorCode,
    ContactIMBindingRepository,
    ContactQuery,
    ContactRepository,
    ContactType,
    ContactWithIMBindings,
    ExternalContact,
    IMBinding,
    IMBindingDetail,
    Page,
)
from services.human_input_v2.identity_contracts import IMIdentityRepository


class ContactManagementService:
    """Compose Contact and optional binding values without persistence details."""

    def __init__(
        self,
        contact_repository: ContactRepository,
        binding_repository: ContactIMBindingRepository,
        identity_repository: IMIdentityRepository | None,
    ) -> None:
        self._contacts = contact_repository
        self._bindings = binding_repository
        self._identities = identity_repository

    def list_contacts(
        self,
        tenant_id: TenantId,
        *,
        page: int,
        limit: int,
        query: ContactQuery,
    ) -> tuple[Page[Contact], tuple[ContactWithIMBindings, ...]]:
        contact_page = self._contacts.list_contact(tenant_id, page, limit, query)
        return contact_page, self._with_bindings(tenant_id, contact_page.items)

    def count_contacts(self, tenant_id: TenantId, query: ContactQuery) -> int:
        return self._contacts.count_contact(tenant_id, query)

    def get_contact(self, tenant_id: TenantId, contact_id: ContactId) -> ContactWithIMBindings | None:
        contact = self._contacts.get_contacts_by_id(tenant_id, contact_id)
        if contact is None:
            return None
        return self._with_bindings(tenant_id, (contact,))[0]

    def get_contacts(
        self,
        tenant_id: TenantId,
        contact_ids: Sequence[ContactId],
    ) -> tuple[ContactWithIMBindings, ...]:
        return self._with_bindings(tenant_id, self._contacts.get_contacts_by_ids(tenant_id, contact_ids))

    def get_contact_details(self, tenant_id: TenantId, contact_id: ContactId) -> ContactDetails | None:
        contact = self.get_contact(tenant_id, contact_id)
        if contact is None:
            return None
        if not contact.im_bindings:
            return ContactDetails(contact, ())
        if self._identities is None:
            raise ValueError("An identity repository is required to resolve effective IM bindings")
        identities = self._identities.get_many(tuple(binding.identity_id for binding in contact.im_bindings))
        identities_by_id = {identity.id: identity for identity in identities}
        details: list[IMBindingDetail] = []
        for binding in contact.im_bindings:
            identity = identities_by_id.get(binding.identity_id)
            if identity is None:
                raise ValueError(
                    f"Effective IM binding {binding.id} references a missing identity {binding.identity_id}"
                )
            details.append(IMBindingDetail(binding, identity))
        return ContactDetails(contact, tuple(details))

    def remove_contacts(
        self,
        tenant_id: TenantId,
        contact_ids: Sequence[ContactId],
        *,
        delete_platform: Callable[[TenantId, ContactId], None] | None = None,
    ) -> tuple[ContactId, ...]:
        """Remove the distinct visible contacts atomically. Only Enterprise can revoke platform visibility."""
        distinct_ids = tuple(dict.fromkeys(contact_ids))
        contacts = self._contacts.get_contacts_by_ids(tenant_id, distinct_ids)
        contacts_by_id = {contact.id: contact for contact in contacts}
        if len(contacts_by_id) != len(distinct_ids):
            raise ContactError(ContactErrorCode.INVALID_OWNER, "one or more Contacts are unavailable")
        for contact_id in distinct_ids:
            contact = contacts_by_id[contact_id]
            if contact.type is ContactType.WORKSPACE:
                raise ContactError(
                    ContactErrorCode.INVALID_OWNER, "workspace Contacts must be removed through membership management"
                )
            if contact.type is ContactType.PLATFORM:
                if delete_platform is None:
                    raise ContactError(
                        ContactErrorCode.INVALID_OWNER, "Platform Contacts require the Enterprise Contact capability"
                    )
                delete_platform(tenant_id, contact.id)
                continue
            if contact.email is None:
                raise RuntimeError("External Contact is missing its required Email")
            self._contacts.delete_external_contact(
                tenant_id,
                ExternalContact(
                    contact.id,
                    contact.name,
                    contact.email,
                    contact.avatar_file_id,
                    contact.created_at,
                ),
            )
        return distinct_ids

    def _with_bindings(
        self,
        tenant_id: TenantId,
        contacts: Sequence[Contact],
    ) -> tuple[ContactWithIMBindings, ...]:
        bindings = self._bindings.get_im_bindings(tenant_id, [contact.id for contact in contacts])
        bindings_by_contact: dict[ContactId, list[IMBinding]] = {}
        for binding in bindings:
            bindings_by_contact.setdefault(binding.contact_id, []).append(binding)
        return tuple(
            ContactWithIMBindings(contact, tuple(bindings_by_contact.get(contact.id, ()))) for contact in contacts
        )


__all__ = ["ContactManagementService"]
