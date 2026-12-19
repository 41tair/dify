"""Workspace Dataset API key authorization for KnowledgeFS Service API calls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from services.knowledge_fs.service_api_contracts import (
    KnowledgeFSServiceApiAuthorizationError,
    KnowledgeFSServiceApiProfile,
    KnowledgeFSServiceApiScopeError,
    ServiceSpaceAccess,
)


class ServiceSpaceRecords(Protocol):
    def lookup(self, *, api_token_id: str, tenant_id: str, control_space_id: str) -> ServiceSpaceAccess | None: ...


@dataclass(frozen=True, slots=True)
class KnowledgeFSServiceApiAuthorizationService:
    spaces: ServiceSpaceRecords

    def authorize(
        self,
        *,
        api_token_id: str,
        tenant_id: str,
        control_space_id: str,
    ) -> KnowledgeFSServiceApiProfile:
        """Check binding before availability, yielding the exact revisions needed for capability issuance.

        Unknown workspace keys or spaces produce an authentication failure. A known key outside its
        scope or a disabled space produces an authorization failure. No capability is issued here.
        """
        access = self.spaces.lookup(api_token_id=api_token_id, tenant_id=tenant_id, control_space_id=control_space_id)
        if access is None:
            raise KnowledgeFSServiceApiAuthorizationError("Invalid Dataset API key or KnowledgeFS space")
        if not access.in_scope:
            raise KnowledgeFSServiceApiScopeError("Dataset API key is not authorized for this KnowledgeFS space")
        if not access.active or access.knowledge_space_id is None or not access.service_api_enabled:
            raise KnowledgeFSServiceApiScopeError("KnowledgeFS Service API access is not enabled")
        return KnowledgeFSServiceApiProfile(
            tenant_id=tenant_id,
            control_space_id=control_space_id,
            api_token_id=access.api_token_id,
            principal_id=access.api_token_id,
            knowledge_space_id=access.knowledge_space_id,
            knowledge_space_revision=access.knowledge_space_revision,
            membership_epoch=access.membership_epoch,
            space_acl_epoch=access.space_acl_epoch,
            external_access_epoch=access.external_access_epoch,
            content_policy_revision=access.content_policy_revision,
        )
