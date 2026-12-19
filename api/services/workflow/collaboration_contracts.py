"""Detached room state and application ports for workflow collaboration."""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import NamedTuple, NotRequired, Protocol, TypedDict


class WorkflowCollaborationNotEntitledError(Exception):
    """The workspace cannot use workflow collaboration."""


class WorkflowPageResume(NamedTuple):
    """Browser page UUID and positive join sequence, validated at the transport boundary."""

    page_id: str
    sequence: int


class WorkflowSessionInfo(TypedDict):
    user_id: str
    username: str
    avatar: str | None
    sid: str
    connected_at: int
    server_id: NotRequired[str]
    graph_active: NotRequired[bool]


class SidMapping(TypedDict):
    workflow_id: str
    user_id: str
    server_id: NotRequired[str]
    page_id: NotRequired[str]


class WorkflowPageSession(TypedDict):
    sid: str
    sequence: int


class WorkflowSyncTimeoutError(Exception):
    """The selected editor failed to acknowledge a save before the deadline."""


@dataclass(frozen=True, slots=True)
class WorkflowEditor:
    tenant_id: str | None
    user_id: str
    username: str
    avatar: str | None


@dataclass(frozen=True, slots=True)
class OnlineUser:
    user_id: str
    username: str
    avatar: str | None = None


@dataclass(frozen=True, slots=True)
class AppPresence:
    app_id: str
    users: list[OnlineUser]


class CollaborationApps(Protocol):
    def normal_app_maintainers(self, tenant_id: str, app_ids: Sequence[str]) -> dict[str, str | None]:
        """Return only the requested normal apps in this tenant, including apps without a maintainer."""
        ...


class AppVisibility(Protocol):
    def is_app_accessible(self, app_id: str, maintainer: str | None, account_id: str) -> bool: ...


class ProfileAvatars(Protocol):
    def resolve_current_for_accounts(self, *, account_ids: Sequence[str]) -> dict[str, str]: ...


class RoomTransport(Protocol):
    @property
    def server_id(self) -> str: ...
    def start_heartbeat(self, refresh: Callable[[], None]) -> None: ...
    def save_editor(self, sid: str, editor: WorkflowEditor) -> None: ...
    def editor(self, sid: str) -> WorkflowEditor | None: ...
    def enter_room(self, sid: str, workflow_id: str) -> None: ...
    def disconnect(self, sid: str) -> None: ...
    def is_connected(self, sid: str) -> bool: ...
    def emit(self, event: str, data: object, **routing: str) -> None: ...
    def call(self, event: str, data: object, *, to: str, timeout: int) -> object:
        """Return the editor acknowledgement or raise WorkflowSyncTimeoutError on expiry."""
        ...


class CollaborationStore(Protocol):
    def online_users(self, app_ids: Sequence[str]) -> dict[str, list[OnlineUser]]: ...
    def refresh_session_state(self, workflow_id: str, sid: str) -> None: ...
    def set_session_info(
        self, workflow_id: str, session_info: WorkflowSessionInfo, *, page_id: str | None = None
    ) -> None: ...
    def get_sid_mapping(self, sid: str) -> SidMapping | None: ...
    def get_page_session(self, workflow_id: str, user_id: str, page_id: str) -> WorkflowPageSession | None: ...
    def set_page_session(self, workflow_id: str, user_id: str, page_id: str, page: WorkflowPageSession) -> None: ...
    def delete_session(self, workflow_id: str, sid: str) -> None: ...
    def session_exists(self, workflow_id: str, sid: str) -> bool: ...
    def get_session_sids(self, workflow_id: str) -> list[str]: ...
    def list_sessions(self, workflow_id: str) -> list[WorkflowSessionInfo]: ...
    def get_session_info(self, workflow_id: str, sid: str) -> WorkflowSessionInfo | None: ...
    def update_session_graph_active(self, workflow_id: str, sid: str, active: bool, sequence: int) -> bool: ...
    def room_state_lock(self, workflow_id: str) -> AbstractContextManager[object]: ...
    def refresh_server_heartbeat(self, server_id: str) -> None: ...
    def server_heartbeat_exists(self, server_id: str) -> bool: ...
    def refresh_server_sessions(self, server_id: str) -> None: ...
    def get_current_leader(self, workflow_id: str) -> str | None: ...
    def set_leader_if_absent(self, workflow_id: str, sid: str) -> bool: ...
    def set_leader(self, workflow_id: str, sid: str) -> None: ...
    def delete_leader(self, workflow_id: str) -> None: ...
    def expire_leader(self, workflow_id: str) -> None: ...
