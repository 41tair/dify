"""Separate signed global EndUser lookups from tenant-bound plugin provisioning."""

from collections.abc import Callable
from typing import Protocol

from services.entities.inner_api import InnerEndUser


class _EndUsers(Protocol):
    def find_signed_user(self, user_id: str) -> InnerEndUser | None:
        """Read a verified primary key once. A missing user is never provisioned."""
        ...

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

    def signed_user(self, user_id: str) -> InnerEndUser | None:
        """After HMAC verification, return the stored user or None without creating a user."""
        return self._users.find_signed_user(user_id)

    def require_tenant(self, tenant_id: str) -> str:
        """Return the persisted workspace ID or reject an unknown tenant before any user or file work."""
        resolved = self._tenant_id_for(tenant_id)
        if resolved is None:
            raise ValueError("tenant not found")
        return resolved

    def plugin_user(self, tenant_id: str, user_id: str) -> InnerEndUser:
        """Resolve a validated callback payload before setup and key checks, preserving their order."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        return self._users.resolve(self.require_tenant(tenant_id), user_id)
