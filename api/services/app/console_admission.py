"""Console App visibility and mode checks following account and route authorization."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol

from enums.app import AppMode
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError


class ConsoleAppVisibility(Protocol):
    def find_console_mode(self, *, workspace_id: str, app_id: str) -> AppMode | None:
        """Read one normal, visible App in the workspace and close the session.

        Missing, foreign and workflow-only Apps (including archived bindings) return None.
        """
        ...


def require_app_mode(mode: AppMode, modes: Collection[AppMode] | None) -> None:
    """Accept any visible mode when unrestricted. Hide mismatches with the Console mode diagnostic."""
    if modes is not None and mode not in modes:
        supported = {item.value for item in modes}
        raise ConsoleAppNotFoundError(f"App mode is not in the supported list: {supported}")


@dataclass(frozen=True, slots=True)
class ConsoleAppAdmission:
    apps: ConsoleAppVisibility

    def require_app(
        self, context: RequestContext, app_id: str, *, modes: Collection[AppMode] | None = None
    ) -> AppRequestContext:
        """After account admission, bind the path ID to the active workspace or raise ConsoleAppNotFoundError.

        Visibility precedes mode restrictions. No request transaction or mutable model escapes the lookup.
        """
        self.require_mode(context, app_id, modes=modes)
        return AppRequestContext(tenant_id=context.active_workspace_id, app_id=app_id)

    def require_mode(self, context: RequestContext, app_id: str, *, modes: Collection[AppMode] | None) -> AppMode:
        """Return the admitted mode for mode-sensitive operations without loading the App twice."""
        workspace = context.active_workspace_id
        mode = self.apps.find_console_mode(workspace_id=workspace, app_id=app_id)
        if mode is None:
            raise ConsoleAppNotFoundError("App not found.")
        require_app_mode(mode, modes)
        return mode
