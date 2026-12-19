"""Socket.IO transport for workflow rooms and their worker heartbeat."""

import logging
import os
import socket
import uuid
from collections.abc import Callable
from dataclasses import asdict

from socketio import Server
from socketio.exceptions import TimeoutError as SocketIOTimeoutError

from libs.passport import PassportService
from services.account.adapters import AccountIdentityGateway
from services.workflow.collaboration_contracts import WorkflowEditor, WorkflowSyncTimeoutError

logger = logging.getLogger(__name__)
SERVER_HEARTBEAT_INTERVAL_SECONDS = 30


def authenticate_editor(sid: str, token: str, *, identity: AccountIdentityGateway) -> WorkflowEditor | None:
    """Verify a Console passport before loading its active account. Return only the admitted editor snapshot."""
    user_id = PassportService().verify(token).get("user_id")
    if not user_id:
        logger.warning("Socket connect rejected: missing user_id (sid=%s)", sid)
        return None
    user = identity.load_user(user_id)
    if not user:
        logger.warning("Socket connect rejected: user not found (user_id=%s, sid=%s)", user_id, sid)
        return None
    if not user.has_edit_permission:
        logger.warning("Socket connect rejected: no edit permission (user_id=%s, sid=%s)", user_id, sid)
        return None
    return WorkflowEditor(user.current_tenant_id, user.id, user.name, user.avatar)


class WorkflowSocketIO:
    def __init__(self, server: Server) -> None:
        self._server = server
        self._pid: int | None = None
        self._server_id = ""

    @property
    def server_id(self) -> str:
        """Mint a distinct worker identity on first use, including after a preload fork."""
        pid = os.getpid()
        if pid != self._pid:
            self._server_id = f"{socket.gethostname()}:{pid}:{uuid.uuid4().hex}"
            self._pid = pid
        return self._server_id

    def start_heartbeat(self, refresh: Callable[[], None]) -> None:
        """Schedule refreshes on the Socket.IO worker, retrying failed ticks after the normal interval."""

        def heartbeat() -> None:
            while True:
                try:
                    refresh()
                except Exception:
                    logger.exception("Failed to refresh workflow collaboration server heartbeat")
                self._server.sleep(SERVER_HEARTBEAT_INTERVAL_SECONDS)

        self._server.start_background_task(heartbeat)

    def save_editor(self, sid: str, editor: WorkflowEditor) -> None:
        """Bind the admitted identity to the server session without retaining a token or account model."""
        self._server.save_session(sid, asdict(editor))

    def editor(self, sid: str) -> WorkflowEditor | None:
        """Read only the authenticated server session. A closed or unbound socket cannot join."""
        try:
            session = self._server.get_session(sid)
        except KeyError:
            return None
        user_id, tenant_id = session.get("user_id"), session.get("tenant_id")
        if not user_id or not tenant_id:
            return None
        return WorkflowEditor(
            str(tenant_id), str(user_id), str(session.get("username", "Unknown")), session.get("avatar")
        )

    def enter_room(self, sid: str, workflow_id: str) -> None:
        self._server.enter_room(sid, workflow_id)

    def disconnect(self, sid: str) -> None:
        self._server.disconnect(sid)

    def is_connected(self, sid: str) -> bool:
        try:
            return bool(self._server.manager.is_connected(sid, "/"))
        except AttributeError:
            return False

    def emit(self, event: str, data: object, **routing: str) -> None:
        self._server.emit(event, data, **routing)

    def call(self, event: str, data: object, *, to: str, timeout: int) -> object:
        """Translate only Socket.IO acknowledgement timeouts, preserving other transport failures."""
        try:
            return self._server.call(event, data, to=to, timeout=timeout)
        except SocketIOTimeoutError as exc:
            raise WorkflowSyncTimeoutError from exc
