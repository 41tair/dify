"""Shared ownership check for trusted Agent tool and model calls."""

from services.entities.app_runtime_identity import AppRuntimeIdentity
from services.errors.agent_inner import AgentInnerAppNotFoundError, AgentInnerAppTenantMismatchError


def require_agent_app(app: AppRuntimeIdentity | None, *, tenant_id: str) -> AppRuntimeIdentity:
    """Return the caller's detached App or reject a missing or foreign App before runtime work."""
    if app is None:
        raise AgentInnerAppNotFoundError("App not found.")
    if app.tenant_id != tenant_id:
        raise AgentInnerAppTenantMismatchError("App does not belong to the caller tenant.")
    return app
