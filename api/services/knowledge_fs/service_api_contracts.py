"""Workspace key admission records and failures shared by the space reader and capability issuer."""

from dataclasses import dataclass
from typing import NamedTuple


@dataclass(frozen=True, slots=True)
class ServiceSpaceAccess:
    api_token_id: str
    in_scope: bool
    active: bool
    service_api_enabled: bool
    knowledge_space_id: str | None
    knowledge_space_revision: int
    membership_epoch: int
    space_acl_epoch: int
    external_access_epoch: int
    content_policy_revision: int


class KnowledgeFSServiceApiAuthorizationError(RuntimeError):
    """A Dataset API key cannot access the requested KnowledgeFS control space."""


class KnowledgeFSServiceApiScopeError(KnowledgeFSServiceApiAuthorizationError):
    """A valid Dataset API key is bound to other knowledge bases than the requested space.

    Distinct from the base error so the Service API can answer 403 (the credential is
    real but out of scope) instead of 401 (unknown credential).
    """


class KnowledgeFSServiceApiProfile(NamedTuple):
    tenant_id: str
    control_space_id: str
    api_token_id: str
    principal_id: str
    knowledge_space_id: str
    knowledge_space_revision: int
    membership_epoch: int
    space_acl_epoch: int
    external_access_epoch: int
    content_policy_revision: int
