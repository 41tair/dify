"""Enterprise-only Human Input Contact application capabilities."""

from __future__ import annotations

from collections.abc import Sequence

from domain.human_input_v2.values import AccountId, ContactId, TenantId
from services.human_input_v2.contact_contracts import (
    Contact,
    ContactType,
    ContactWithIMBindings,
    EnterpriseContactRepository,
    OrganizationCandidate,
)
from services.human_input_v2.contact_service import ContactManagementService

_CANDIDATE_PAGE_LIMIT = 500


class EnterpriseContactManagementService:
    """Own EE candidate and Platform mutations outside core Contact flows."""

    def __init__(
        self,
        enterprise_contacts: EnterpriseContactRepository,
        contact_queries: ContactManagementService,
    ) -> None:
        self._enterprise_contacts = enterprise_contacts
        self._contact_queries = contact_queries

    def list_organization_candidates(
        self,
        *,
        page: int,
        limit: int,
        keyword: str,
    ) -> Sequence[OrganizationCandidate]:
        return self._enterprise_contacts.list_organization_candidates(page, limit, keyword)

    def count_organization_candidates(self, keyword: str) -> int:
        return self._enterprise_contacts.count_organization_candidates(keyword)

    def add_platform_contacts(
        self,
        tenant_id: TenantId,
        candidate_ids: Sequence[ContactId],
        added_by_account_id: AccountId,
    ) -> tuple[ContactWithIMBindings, ...]:
        distinct_ids = tuple(dict.fromkeys(candidate_ids))
        for candidate_id in distinct_ids:
            self._enterprise_contacts.create_platform_entry(tenant_id, candidate_id, added_by_account_id)
        return self._contact_queries.get_contacts(tenant_id, distinct_ids)

    def remove_contacts(self, tenant_id: TenantId, contact_ids: Sequence[ContactId]) -> tuple[ContactId, ...]:
        """Apply the common removal rules with the platform visibility capability enabled."""
        return self._contact_queries.remove_contacts(
            tenant_id,
            contact_ids,
            delete_platform=self._enterprise_contacts.delete_platform_entry,
        )


class EnterpriseOrganizationContactReader:
    """Adapt EE Organization candidates for deployment-scoped reconciliation."""

    def __init__(self, contacts: EnterpriseContactRepository) -> None:
        self._contacts = contacts
        self._cached_contacts: tuple[Contact, ...] | None = None

    def list_contacts(self, page: int, limit: int) -> Sequence[Contact]:
        contacts = self._load_contacts()
        offset = (page - 1) * limit
        return contacts[offset : offset + limit]

    def get_contact(self, contact_id: ContactId) -> Contact | None:
        return next((contact for contact in self._load_contacts() if contact.id == contact_id), None)

    def _load_contacts(self) -> tuple[Contact, ...]:
        if self._cached_contacts is not None:
            return self._cached_contacts
        candidates: list[OrganizationCandidate] = []
        page = 1
        while True:
            candidate_page = self._contacts.list_organization_candidates(page, _CANDIDATE_PAGE_LIMIT)
            candidates.extend(candidate_page)
            if len(candidate_page) < _CANDIDATE_PAGE_LIMIT:
                break
            page += 1
        self._cached_contacts = tuple(
            Contact(
                id=candidate.id,
                type=ContactType.WORKSPACE,
                name=candidate.name,
                email=candidate.email,
                avatar_file_id=candidate.avatar_file_id,
                created_at=candidate.created_at,
            )
            for candidate in candidates
        )
        return self._cached_contacts


__all__ = ["EnterpriseContactManagementService", "EnterpriseOrganizationContactReader"]
