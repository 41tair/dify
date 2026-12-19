"""Stable Service API admission facts shared with transport and persistence."""

from typing import NamedTuple

from services.auth.api_key_contracts import ServiceApiCredential


class ServiceApiScope(NamedTuple):
    """An older key can lack a tenant. A missing app ID means the key is orphaned."""

    tenant_id: str | None
    app_id: str | None
    credential: ServiceApiCredential


class ServiceApiAppRecord(NamedTuple):
    """App admission state; a null tenant status means the workspace is missing."""

    app_id: str
    tenant_id: str
    mode: str
    status: str
    enable_api: bool
    tenant_status: str | None
    workflow_id: str | None = None
    workflow_graph: str | None = None


class ServiceApiAppNotFoundError(ValueError):
    """The token no longer identifies an app in its scope."""


class ServiceApiEndUserAuthError(ValueError):
    """Service API user identifiers cannot authenticate personal tool access."""
