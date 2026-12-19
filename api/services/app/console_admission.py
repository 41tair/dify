"""Console App visibility and mode checks following account and route authorization."""

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from enums.app import AppMode
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError

CHAT_MODES = (AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.ADVANCED_CHAT, AppMode.AGENT)


class ChatOperation(StrEnum):
    MESSAGES = "chat messages"
    SUGGESTIONS = "suggested questions"


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsoleMessageApp(AppRequestContext):
    """The mode must come from the same visibility read as the app identity."""

    mode: AppMode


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

    def require_message_app(
        self, context: RequestContext, app_id: str, *, chat: ChatOperation | None
    ) -> ConsoleMessageApp:
        """Bind a visible message target after validation. Detail and feedback accept all modes.

        Chat lists and suggestions retain their distinct mode errors. Missing and hidden apps share the same 404.
        """
        mode = self._visible_mode(context, app_id)
        if chat is not None and mode not in CHAT_MODES:
            raise ConsoleAppNotFoundError(f"App mode does not support {chat.value}")
        return ConsoleMessageApp(tenant_id=context.active_workspace_id, app_id=app_id, mode=mode)

    def require_mode(self, context: RequestContext, app_id: str, *, modes: Collection[AppMode] | None) -> AppMode:
        """Resolve visibility before enforcing mode constraints for generation."""
        mode = self._visible_mode(context, app_id)
        require_app_mode(mode, modes)
        return mode

    def _visible_mode(self, context: RequestContext, app_id: str) -> AppMode:
        """Read the active workspace's visible mode or fail without revealing foreign and hidden apps."""
        mode = self.apps.find_console_mode(workspace_id=context.active_workspace_id, app_id=app_id)
        if mode is None:
            raise ConsoleAppNotFoundError("App not found.")
        return mode
