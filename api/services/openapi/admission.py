"""Short reads for OpenAPI admission. Authorization runs only against detached records."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from services.app.service_api_contracts import ServiceApiAppRecord
from services.errors.app import AppAbnormalStatusError, ConsoleAppNotFoundError
from services.errors.workspace import WorkspaceNotFoundError
from services.workspace.contracts import WorkspaceSnapshot


class AppQuery(Protocol):
    def get_service_api_record(self, app_id: str, *, tenant_id: str | None = None) -> ServiceApiAppRecord | None:
        """Return lifecycle fields for the selected owner, or None if the app is absent."""
        ...


def require_selected_app(
    app: ServiceApiAppRecord | None,
    *,
    app_id: str,
    tenant_id: str | None,
    require_api: bool,
) -> ServiceApiAppRecord:
    """Accept the exact normal App selected by the route, hiding missing or changed ownership.

    A resource binding additionally requires the API to remain enabled. An account can
    administer a disabled API, so its ownership recheck must not imply a machine grant.
    """
    if app is None or app.app_id != app_id or app.status != "normal":
        raise ConsoleAppNotFoundError()
    if tenant_id is not None and app.tenant_id != tenant_id:
        raise ConsoleAppNotFoundError()
    if require_api and not app.enable_api:
        raise ConsoleAppNotFoundError()
    return app


@dataclass(frozen=True, slots=True)
class OpenApiAdmission:
    apps: AppQuery
    workspaces: Callable[[str], WorkspaceSnapshot | None]

    def app(self, app_id: str, *, tenant_id: str | None = None) -> ServiceApiAppRecord:
        """Read a normal app by path ID, or raise ConsoleAppNotFoundError without exposing its state.

        An unbound route accepts UUID spellings of the same ID. A resource grant supplies the exact
        owner and ID it authorized and additionally requires an enabled Service API.
        """
        try:
            key = str(UUID(app_id)) if tenant_id is None else app_id
        except ValueError as error:
            raise ConsoleAppNotFoundError() from error
        try:
            app = self.apps.get_service_api_record(key, tenant_id=tenant_id)
        except AppAbnormalStatusError as error:
            raise ConsoleAppNotFoundError() from error
        return require_selected_app(app, app_id=key, tenant_id=tenant_id, require_api=tenant_id is not None)

    def requested_workspace(self, workspace_id: str | None) -> WorkspaceSnapshot:
        """Validate a path or query selector. Preserve its spelling and hide missing or malformed IDs."""
        if not workspace_id:
            raise WorkspaceNotFoundError()
        try:
            UUID(workspace_id)
        except ValueError as error:
            raise WorkspaceNotFoundError() from error
        return self.workspace(workspace_id)

    def workspace(self, workspace_id: str) -> WorkspaceSnapshot:
        """Resolve a trusted owner ID. Missing or archived rows raise WorkspaceNotFoundError."""
        workspace = self.workspaces(workspace_id)
        if workspace is None or workspace.status == "archive":
            raise WorkspaceNotFoundError()
        return workspace
