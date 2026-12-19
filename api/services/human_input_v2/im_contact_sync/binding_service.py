"""Transport-neutral manual IM binding commands."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import NaiveDatetime

from domain.human_input_v2.entities import IMBindingScope
from domain.human_input_v2.values import AccountId, ContactId, DirectoryScope, IMIdentityId, TenantId, WorkspaceScope
from libs.datetime_utils import naive_utc_now
from services.human_input_v2.binding_contracts import (
    IMBindingAssignment,
    IMBindingConflictError,
    IMBindingIdentityNotFoundError,
    IMBindingKind,
    IMBindingRepository,
)
from services.human_input_v2.contact_contracts import (
    ChannelBindings,
    Contact,
    ContactStores,
    ContactTransactions,
    ContactWithIMBindings,
    IMBindingCommandError,
    IMBindingCommandErrorCode,
)
from services.human_input_v2.contact_contracts import IMBinding as ContactIMBinding


class ContactIMBindingService:
    """Own transactions while repositories remain bound to one trusted Channel."""

    def __init__(
        self,
        transactions: ContactTransactions,
        *,
        clock: Callable[[], NaiveDatetime] = naive_utc_now,
    ) -> None:
        """Use one atomic transaction per admitted binding command and timestamp new assignments."""
        self._transactions = transactions
        self._clock = clock

    def set_organization_binding(
        self,
        *,
        organization_scope: DirectoryScope,
        tenant_id: TenantId,
        contact_id: ContactId,
        identity_id: IMIdentityId,
        bound_by_account_id: AccountId | None,
    ) -> ContactWithIMBindings:
        """Atomically replace either occupied default endpoint for a manual edit.

        Identical assignments preserve the Binding ID and metadata. A changed
        assignment creates a new ID, invalidating cards for replaced defaults.
        Controller authorization determines whether default bindings are editable.
        """
        return self._mutate(
            organization_scope,
            tenant_id,
            contact_id,
            lambda repository: repository.replace(
                IMBindingAssignment(contact_id, identity_id, self._clock()),
                bound_by_account_id=bound_by_account_id,
            ),
        )

    def delete_organization_binding(
        self,
        *,
        organization_scope: DirectoryScope,
        contact_id: ContactId,
    ) -> None:
        """Delete the Contact's current default Binding without changing workspace overrides."""
        tenant_id = _tenant_id(organization_scope)
        with self._transactions.open(organization_scope, write=True) as stores:
            repository = self._require_channel(stores).bindings
            binding = repository.get_default_for_contact(contact_id)
            if binding is None:
                raise IMBindingCommandError(
                    IMBindingCommandErrorCode.BINDING_NOT_FOUND,
                    "IM Binding was not found",
                )
            repository.delete(binding.id, expected_identity_id=binding.identity_id)
            self._require_contact(stores, tenant_id, contact_id)

    def set_workspace_override(
        self,
        *,
        organization_scope: DirectoryScope,
        tenant_id: TenantId,
        contact_id: ContactId,
        identity_id: IMIdentityId,
        bound_by_account_id: AccountId | None,
    ) -> ContactWithIMBindings:
        return self._mutate(
            organization_scope,
            tenant_id,
            contact_id,
            lambda repository: repository.set_workspace_override(
                tenant_id,
                IMBindingAssignment(contact_id, identity_id, self._clock()),
                bound_by_account_id=bound_by_account_id,
            ),
        )

    def reset_workspace_override(
        self,
        *,
        organization_scope: DirectoryScope,
        tenant_id: TenantId,
        contact_id: ContactId,
    ) -> ContactWithIMBindings:
        return self._mutate(
            organization_scope,
            tenant_id,
            contact_id,
            lambda repository: repository.reset_workspace_override(tenant_id, contact_id),
        )

    def _mutate[T](
        self,
        owner_scope: DirectoryScope,
        tenant_id: TenantId,
        contact_id: ContactId,
        mutation: Callable[[IMBindingRepository], T],
    ) -> ContactWithIMBindings:
        """Apply a scoped mutation and read its effective projection, translating conflicts after rollback."""
        try:
            with self._transactions.open(owner_scope, write=True) as stores:
                channel = self._require_channel(stores)
                contact = self._require_contact(stores, tenant_id, contact_id)
                repository = channel.bindings
                mutation(repository)
                effective = repository.get_effective(tenant_id, contact_id)
                bindings = (
                    (
                        ContactIMBinding(
                            id=effective.id,
                            scope=(
                                IMBindingScope.WORKSPACE
                                if effective.kind is IMBindingKind.WORKSPACE_OVERRIDE
                                else IMBindingScope.ORGANIZATION
                            ),
                            contact_id=effective.contact_id,
                            identity_id=effective.identity_id,
                            provider=channel.provider,
                        ),
                    )
                    if effective is not None
                    else ()
                )
                return ContactWithIMBindings(contact, bindings)
        except IMBindingIdentityNotFoundError:
            raise IMBindingCommandError(
                IMBindingCommandErrorCode.IDENTITY_NOT_FOUND, "IM Identity was not found"
            ) from None
        except IMBindingConflictError:
            raise IMBindingCommandError(IMBindingCommandErrorCode.BINDING_CONFLICT, "IM Binding conflicts") from None

    @staticmethod
    def _require_channel(stores: ContactStores) -> ChannelBindings:
        """Require a configured directory before touching the contact or any binding."""
        channel = stores.channel
        if channel is None:
            raise IMBindingCommandError(
                IMBindingCommandErrorCode.INTEGRATION_NOT_CONFIGURED,
                "IM Channel is not configured",
            )
        return channel

    @staticmethod
    def _require_contact(stores: ContactStores, tenant_id: TenantId, contact_id: ContactId) -> Contact:
        """Reject an unavailable contact in the transaction, rolling back any tentative deletion."""
        contact = stores.contacts.get_contacts_by_id(tenant_id, contact_id)
        if contact is None:
            raise IMBindingCommandError(IMBindingCommandErrorCode.CONTACT_NOT_FOUND, "Contact was not found")
        return contact


def _tenant_id(scope: DirectoryScope) -> TenantId:
    if isinstance(scope, WorkspaceScope):
        return scope.id
    raise IMBindingCommandError(IMBindingCommandErrorCode.INVALID_SCOPE, "Workspace tenant is required")


__all__ = ["ContactIMBindingService"]
