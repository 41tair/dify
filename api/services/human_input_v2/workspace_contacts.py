"""Workspace Contact use cases after Console role and edition admission."""

from collections.abc import Callable, Sequence

from domain.human_input_v2.values import (
    AccountId,
    ContactId,
    DeploymentScope,
    DirectoryScope,
    TenantId,
    directory_scope,
)
from libs.datetime_utils import naive_utc_now
from libs.uuid_utils import uuidv7
from services.enterprise.human_input_contact_service import EnterpriseContactManagementService
from services.human_input_v2.contact_contracts import (
    ContactDetails,
    ContactError,
    ContactErrorCode,
    ContactPage,
    ContactQuery,
    ContactStores,
    ContactTransactions,
    ContactType,
    ContactWithIMBindings,
    ExternalContact,
    ExternalContactPatch,
    OrganizationCandidate,
)
from services.human_input_v2.contact_service import ContactManagementService


def _directory(stores: ContactStores) -> ContactManagementService:
    """Bind the projection to the current transaction, omitting IM when no channel exists."""
    return ContactManagementService(
        stores.contacts, stores.projections, stores.channel.identities if stores.channel else None
    )


def _enterprise(stores: ContactStores) -> EnterpriseContactManagementService:
    """Share the same transaction for platform visibility and the resulting contact view."""
    return EnterpriseContactManagementService(stores.enterprise, _directory(stores))


class WorkspaceContacts:
    """Use deployment IM bindings only for centrally managed workspaces. Contacts stay tenant-scoped."""

    def __init__(self, transactions: ContactTransactions, centrally_managed: Callable[[], bool]) -> None:
        """Retain the directory transaction port and deployment policy without opening a session."""
        self._transactions = transactions
        self._centrally_managed = centrally_managed

    def _directory_scope(self, tenant_id: TenantId) -> DirectoryScope:
        """Resolve the admitted workspace's IM directory without changing contact ownership."""
        return directory_scope(tenant_id, centrally_managed=self._centrally_managed())

    def list_contacts(
        self, tenant_id: TenantId, *, page: int, limit: int, query: ContactQuery
    ) -> ContactPage[ContactWithIMBindings]:
        """Return one page and its total for the same tenant, directory and validated filter."""
        with self._transactions.open(self._directory_scope(tenant_id), write=False) as stores:
            directory = _directory(stores)
            current, views = directory.list_contacts(tenant_id, page=page, limit=limit, query=query)
            return ContactPage(views, current.page, current.limit, directory.count_contacts(tenant_id, query))

    def get_contact_details(self, tenant_id: TenantId, contact_id: ContactId) -> ContactDetails | None:
        """Return current binding details for an administrator or None outside the workspace."""
        with self._transactions.open(self._directory_scope(tenant_id), write=False) as stores:
            return _directory(stores).get_contact_details(tenant_id, contact_id)

    def get_contacts(self, tenant_id: TenantId, contact_ids: Sequence[ContactId]) -> tuple[ContactWithIMBindings, ...]:
        """Resolve the admitted batch in request order, omitting unavailable contacts."""
        with self._transactions.open(self._directory_scope(tenant_id), write=False) as stores:
            return _directory(stores).get_contacts(tenant_id, contact_ids)

    def list_organization_candidates(
        self, *, page: int, limit: int, keyword: str
    ) -> ContactPage[OrganizationCandidate]:
        """Return the deployment-wide page and matching count after Enterprise administrator admission."""
        with self._transactions.open(DeploymentScope(), write=False) as stores:
            contacts = _enterprise(stores)
            items = contacts.list_organization_candidates(page=page, limit=limit, keyword=keyword)
            return ContactPage(tuple(items), page, limit, contacts.count_organization_candidates(keyword))

    def add_platform_contacts(
        self, tenant_id: TenantId, candidate_ids: Sequence[ContactId], account_id: AccountId
    ) -> tuple[ContactWithIMBindings, ...]:
        """Grant visibility for an admitted Enterprise administrator, rolling back the full batch on error."""
        with self._transactions.open(DeploymentScope(), write=True) as stores:
            return _enterprise(stores).add_platform_contacts(tenant_id, candidate_ids, account_id)

    def create_external_contact(
        self, tenant_id: TenantId, *, name: str, email: str, avatar_file_id: str | None
    ) -> ContactWithIMBindings:
        """Persist an admitted profile with a fresh ID and creation time or roll back on conflict."""
        with self._transactions.open(self._directory_scope(tenant_id), write=True) as stores:
            external = ExternalContact(ContactId(str(uuidv7())), name, email, avatar_file_id, naive_utc_now())
            return ContactWithIMBindings(stores.contacts.save_external_contact(tenant_id, external), ())

    def update_external_contact(
        self, tenant_id: TenantId, contact_id: ContactId, patch: ExternalContactPatch
    ) -> ContactWithIMBindings:
        """Patch a locked, tenant-owned profile. Never create a missing or foreign contact."""
        with self._transactions.open(self._directory_scope(tenant_id), write=True) as stores:
            current = stores.contacts.lock_external_contact(tenant_id, contact_id)
            if current is None or current.type is not ContactType.EXTERNAL:
                raise ContactError(ContactErrorCode.NOT_FOUND, "External Contact not found")
            if current.email is None:
                raise RuntimeError("External Contact is missing its required Email")
            external = ExternalContact(
                current.id,
                patch.name or current.name,
                patch.email if patch.email is not None else current.email,
                patch.avatar_file_id if patch.avatar_supplied else current.avatar_file_id,
                current.created_at,
            )
            return ContactWithIMBindings(stores.contacts.save_external_contact(tenant_id, external), ())

    def remove_contacts(self, tenant_id: TenantId, contact_ids: Sequence[ContactId]) -> tuple[ContactId, ...]:
        """Remove available entries atomically, preserving the distinct ID order and membership restrictions."""
        scope = self._directory_scope(tenant_id)
        with self._transactions.open(scope, write=True) as stores:
            directory = _enterprise(stores) if isinstance(scope, DeploymentScope) else _directory(stores)
            return directory.remove_contacts(tenant_id, contact_ids)
