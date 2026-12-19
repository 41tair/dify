"""Resolve trusted plugin callbacks within the persisted tenant."""

from collections.abc import Callable
from typing import Protocol

from services.entities.inner_api import InnerEndUser


class _EndUsers(Protocol):
    def resolve(self, tenant_id: str, user_id: str | None) -> InnerEndUser:
        """Resolve only within the given workspace, committing creation before returning.

        Empty or absent IDs select the anonymous session. Concurrent first calls
        retain the existing best-effort session reuse, without a uniqueness guarantee.
        Failures roll back and raise ValueError("user not found").
        """
        ...


class InnerApiAdmission:
    def __init__(self, *, tenant_id_for: Callable[[str], str | None], users: _EndUsers) -> None:
        """Bind the workspace lookup and end-user store without accessing either."""
        self._tenant_id_for = tenant_id_for
        self._users = users

    def require_tenant(self, tenant_id: str) -> str:
        """Return the persisted workspace ID or reject an unknown tenant before any user or file work."""
        resolved = self._tenant_id_for(tenant_id)
        if resolved is None:
            raise ValueError("tenant not found")
        return resolved

    def plugin_user(self, tenant_id: str, user_id: str) -> InnerEndUser:
        """After key, setup and command checks, resolve a committed identity in the verified workspace."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        return self._users.resolve(self.require_tenant(tenant_id), user_id)
