"""Persistence contract for tool provider OAuth client settings."""

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True, slots=True)
class WorkspaceClient:
    id: str
    enabled: bool
    encrypted: str = field(repr=False)


class ToolOAuthClients(Protocol):
    def workspace(self, tenant_id: str, provider: str) -> WorkspaceClient | None: ...
    def system(self, provider: str) -> str | None: ...
    def delete(self, tenant_id: str, provider: str) -> None: ...
    def save(
        self,
        tenant_id: str,
        provider: str,
        expected: WorkspaceClient | None,
        encrypted: str | None,
        enabled: bool | None,
    ) -> None: ...
