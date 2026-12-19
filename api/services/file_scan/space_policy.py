"""Workspace-scoped KnowledgeFS scan settings with per-operation space authorization."""

from collections.abc import Callable
from typing import Protocol

from services.file_scan.entities import SCOPE_KNOWLEDGE_FS_SPACE, ScanPolicy, ScanScope
from services.knowledge_fs.operations import KnowledgeFSProductPermission


class SpaceScanNotFoundError(Exception):
    """The product is disabled or the caller's space does not exist."""


class ScanPolicies(Protocol):
    def get(self, *, tenant_id: str, scope: ScanScope) -> ScanPolicy: ...
    def set(self, *, tenant_id: str, scope: ScanScope, policy: ScanPolicy, account_id: str) -> ScanPolicy: ...


class SpaceScanPolicies:
    def __init__(
        self, *, policies: ScanPolicies, authorize: Callable[[str, str, str, KnowledgeFSProductPermission], None]
    ) -> None:
        """Bind a lazy permission check and the existing shared policy store."""
        self._policies = policies
        self._authorize = authorize

    def get(self, *, tenant_id: str, account_id: str, space_id: str) -> ScanPolicy:
        """Require space read permission before resolving the workspace's stored policy or defaults."""
        self._authorize(tenant_id, account_id, space_id, KnowledgeFSProductPermission.READ)
        return self._policies.get(tenant_id=tenant_id, scope=ScanScope(SCOPE_KNOWLEDGE_FS_SPACE, space_id))

    def set(self, *, tenant_id: str, account_id: str, space_id: str, policy: ScanPolicy) -> ScanPolicy:
        """Require space edit permission before validating and storing a policy for this space only."""
        self._authorize(tenant_id, account_id, space_id, KnowledgeFSProductPermission.EDIT)
        return self._policies.set(
            tenant_id=tenant_id,
            account_id=account_id,
            scope=ScanScope(SCOPE_KNOWLEDGE_FS_SPACE, space_id),
            policy=policy,
        )
