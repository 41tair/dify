"""Workflow editor admission, online presence, room leadership and event policy."""

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from threading import Lock

from domain.rbac.permissions import RBACPermission, RBACResourceScope, ResourceIdentity
from machinery.context import RequestContext
from services.rbac.admission import RBACAdmission
from services.rbac.contracts import AdmissionDecision, LocatedCheck
from services.workflow.collaboration_contracts import (
    AppPresence,
    AppVisibility,
    CollaborationApps,
    CollaborationStore,
    ProfileAvatars,
    RoomTransport,
    WorkflowCollaborationNotEntitledError,
    WorkflowEditor,
    WorkflowPageResume,
    WorkflowSessionInfo,
    WorkflowSyncTimeoutError,
)

logger = logging.getLogger(__name__)
SYNC_REQUEST_TIMEOUT_SECONDS = 15


class WorkflowCollaborationService:
    """
    Coordinate workflow collaboration state across Socket.IO workers.

    Socket.IO rooms are process-local unless backed by a message queue, while online users and leader election live in
    Redis. Each websocket worker writes a small heartbeat keyed by `server_id`; session rows store their owner so a
    worker can distinguish a live remote sid from a stale sid left behind by a dead worker. Visibility events are
    ordered per socket, and sync requests wait for the selected saver to acknowledge its draft write.
    """

    def __init__(
        self,
        *,
        repository: CollaborationStore,
        transport: RoomTransport,
        authenticate: Callable[[str, str], WorkflowEditor | None],
        apps: CollaborationApps,
        avatars: ProfileAvatars,
        visibility: Callable[[RequestContext], AppVisibility],
        admission: RBACAdmission,
        entitled: Callable[[str], bool],
    ) -> None:
        self._repository = repository
        self._transport = transport
        self._authenticate = authenticate
        self._apps = apps
        self._avatars = avatars
        self._visibility = visibility
        self._admission = admission
        self._entitled = entitled
        self._heartbeat_owner: str | None = None
        self._heartbeat_lock = Lock()

    def connect(self, sid: str, token: str) -> bool:
        """Bind an authenticated editor without joining a room. Verification or storage errors propagate."""
        editor = self._authenticate(sid, token)
        if editor is None:
            return False
        self._transport.save_editor(sid, editor)
        return True

    def online_users(self, context: RequestContext, app_ids: Sequence[str]) -> list[AppPresence]:
        """List visible rooms in request order, keeping repeated sessions and tolerating avatar failures."""
        if not app_ids:
            return []
        visibility = self._visibility(context)
        owners = self._apps.normal_app_maintainers(context.active_workspace_id, app_ids)
        visible = [
            app_id
            for app_id in app_ids
            if app_id in owners and visibility.is_app_accessible(app_id, owners[app_id], context.account_id)
        ]
        rows = self._repository.online_users(visible)
        account_ids = tuple(dict.fromkeys(user.user_id for app_id in visible for user in rows.get(app_id, ())))
        urls: dict[str, str] = {}
        if account_ids:
            try:
                urls = self._avatars.resolve_current_for_accounts(account_ids=account_ids)
            except Exception:
                logger.warning("Failed to resolve workflow online user avatars", exc_info=True)
        return [
            AppPresence(app_id, [replace(user, avatar=urls.get(user.user_id)) for user in rows.get(app_id, ())])
            for app_id in visible
        ]

    def _refresh_server_sessions(self) -> None:
        """Refresh this worker before extending its owned sessions."""
        self._repository.refresh_server_heartbeat(self._transport.server_id)
        self._repository.refresh_server_sessions(self._transport.server_id)

    def _ensure_server_heartbeat_started(self) -> None:
        """Start one heartbeat per worker after the first authorized join."""
        server_id = self._transport.server_id
        if self._heartbeat_owner == server_id:
            return
        # Let concurrent joins refresh the same key without holding a lock across Redis I/O.
        self._repository.refresh_server_heartbeat(server_id)
        with self._heartbeat_lock:
            if self._heartbeat_owner != server_id:
                self._transport.start_heartbeat(self._refresh_server_sessions)
                self._heartbeat_owner = server_id

    def authorize_and_join_workflow_room(
        self, workflow_id: str, sid: str, *, resume: WorkflowPageResume | None = None
    ) -> tuple[str, bool] | None:
        """
        Join a collaboration room only after validating the socket session, app access, and workspace entitlement.

        The Socket.IO payload still calls the room key `workflow_id`, but the identifier is the workflow app's
        `App.id`. Missing access, an outdated join, or a closed socket returns `None`. An ineligible workspace
        raises `WorkflowCollaborationNotEntitledError`. With no resume credential, the SID joins as an
        independent editor. A resume can replace the prior SID only for this workflow, account, and page.
        """
        editor = self._transport.editor(sid)
        if editor is None or not editor.tenant_id:
            return None
        tenant_id, user_id = editor.tenant_id, editor.user_id
        if not self._can_access_workflow(workflow_id, tenant_id, user_id):
            logger.warning(
                "Workflow collaboration join rejected: workflow_id=%s tenant_id=%s user_id=%s sid=%s",
                workflow_id,
                tenant_id,
                user_id,
                sid,
            )
            return None

        if not self._entitled(tenant_id):
            raise WorkflowCollaborationNotEntitledError

        self._ensure_server_heartbeat_started()

        session_info: WorkflowSessionInfo = {
            "user_id": user_id,
            "username": editor.username,
            "avatar": editor.avatar,
            "sid": sid,
            "connected_at": int(time.time()),
            "server_id": self._transport.server_id,
            # Joins are assumed visible; hidden tabs re-report via a graph_view_state
            # event right after receiving the post-join "status" emit.
            "graph_active": True,
        }

        previous_sid = None
        replaced_sid = None
        with self._repository.room_state_lock(workflow_id):
            if not self._transport.is_connected(sid):
                return None
            if resume is not None:
                previous = self._repository.get_page_session(workflow_id, session_info["user_id"], resume.page_id)
                if previous is not None:
                    if resume.sequence < previous["sequence"]:
                        return None
                    if previous["sid"] != sid:
                        if resume.sequence == previous["sequence"]:
                            return None
                        previous_sid = previous["sid"]
                        mapping = self._repository.get_sid_mapping(previous_sid)
                        if mapping is not None and (
                            mapping["workflow_id"],
                            mapping["user_id"],
                            mapping.get("page_id"),
                        ) == (workflow_id, session_info["user_id"], resume.page_id):
                            replaced_sid = previous_sid

            self._transport.enter_room(sid, workflow_id)
            self._repository.set_session_info(workflow_id, session_info, page_id=resume.page_id if resume else None)
            if resume is not None:
                self._repository.set_page_session(
                    workflow_id, session_info["user_id"], resume.page_id, {"sid": sid, "sequence": resume.sequence}
                )
            if replaced_sid is not None:
                self._repository.delete_session(workflow_id, replaced_sid)
            if previous_sid is not None:
                self.handle_leader_disconnect(workflow_id, previous_sid, joining_sid=sid)

            self.get_or_set_leader(workflow_id, sid)
            is_leader = self.broadcast_online_users(workflow_id, joining_sid=sid) == sid
            status = {"isLeader": is_leader}
            if is_leader and previous_sid is not None:
                status["requiresGraphReload"] = True
            self._transport.emit("status", status, room=sid)

        # Socket.IO can run the disconnect handler synchronously. Room state already fences this SID.
        if replaced_sid is not None:
            try:
                self._transport.disconnect(replaced_sid)
            except Exception:
                logger.exception("Failed to close superseded workflow collaboration session: sid=%s", replaced_sid)

        return user_id, is_leader

    def _can_access_workflow(self, workflow_id: str, tenant_id: str, user_id: str) -> bool:
        """Require a normal tenant app before applying the edit check and maintainer exemption."""
        owners = self._apps.normal_app_maintainers(tenant_id, [workflow_id])
        if not owners:
            return False
        app_id, maintainer = next(iter(owners.items()))
        check = LocatedCheck(
            scene=RBACPermission.APP_EDIT,
            identity=ResourceIdentity(scope=RBACResourceScope.APP, id=app_id),
            owner_id=lambda _tenant, _resource: maintainer,
        )
        return self._admission.decide(tenant_id, user_id, [check]) is AdmissionDecision.ALLOWED

    def disconnect_session(self, sid: str) -> None:
        """Remove an admitted socket and update leadership and presence under the room lock.

        Unknown and superseded SIDs leave room state untouched, including when a replacement
        joins after cleanup reads the SID mapping.
        """
        mapping = self._repository.get_sid_mapping(sid)
        if not mapping:
            return

        workflow_id = mapping["workflow_id"]
        with self._repository.room_state_lock(workflow_id):
            if self._repository.get_sid_mapping(sid) != mapping:
                return
            self._repository.delete_session(workflow_id, sid)
            self.handle_leader_disconnect(workflow_id, sid)
            self.broadcast_online_users(workflow_id)

    def relay_collaboration_event(self, sid: str, data: object) -> tuple[dict[str, object], int]:
        """Require current room admission to route collaboration control events.

        Select leaders for save and graph resync under the same lock that updates room membership.
        """
        mapping = self._repository.get_sid_mapping(sid)
        if not mapping:
            return {"msg": "unauthorized"}, 401

        if (
            not isinstance(data, Mapping)
            or not isinstance(event_type := data.get("type"), str)
            or not event_type.strip()
        ):
            return {"msg": "invalid event type"}, 400

        workflow_id = mapping["workflow_id"]
        user_id = mapping["user_id"]
        self.refresh_session_state(workflow_id, sid)
        event_data = data.get("data")
        timestamp = data.get("timestamp", int(time.time()))

        if event_type == "graph_view_state":
            if not isinstance(event_data, Mapping):
                return {"msg": "invalid graph_view_state"}, 400

            graph_active = event_data.get("graphActive")
            sequence = event_data.get("sequence")
            if not isinstance(graph_active, bool):
                return {"msg": "invalid graph_view_state"}, 400
            if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
                return {"msg": "invalid graph_view_state"}, 400

            # Sequence the visibility write together with its leader side effect. Otherwise a newer
            # visible event can land after the Lua write but before an older hidden handler demotes.
            with self._repository.room_state_lock(workflow_id):
                applied = self._repository.update_session_graph_active(workflow_id, sid, graph_active, sequence)
                if not applied:
                    return {"msg": "graph_view_state_ignored"}, 200

                # Write the flag before re-electing so tier-1 selection already excludes the
                # session that just went hidden (including one _ensure_leader just promoted).
                if not graph_active:
                    self._demote_leader_if_hidden(workflow_id, sid)
            return {"msg": "graph_view_state_updated"}, 200

        if event_type == "sync_request":
            if not isinstance(event_data, Mapping):
                return {"msg": "invalid sync_request"}, 400
            request_id = event_data.get("requestId")
            if not isinstance(request_id, str) or not request_id.strip():
                return {"msg": "invalid sync_request"}, 400

            with self._repository.room_state_lock(workflow_id):
                if self._repository.get_sid_mapping(sid) != mapping:
                    return {"msg": "unauthorized"}, 401
                target_sid = self._select_sync_target(workflow_id, sid, require_visible_leader=True)

            if not target_sid:
                return {"msg": "no_active_leader", "requestId": request_id}, 503

            target_data = dict(event_data)
            target_data["requestId"] = request_id
            try:
                result = self._transport.call(
                    "collaboration_update",
                    {"type": event_type, "userId": user_id, "data": target_data, "timestamp": timestamp},
                    to=target_sid,
                    timeout=SYNC_REQUEST_TIMEOUT_SECONDS,
                )
            except WorkflowSyncTimeoutError:
                logger.warning(
                    "Workflow collaboration sync request timed out: workflow_id=%s requester_sid=%s target_sid=%s",
                    workflow_id,
                    sid,
                    target_sid,
                )
                return {"msg": "sync_request_timeout", "requestId": request_id}, 504

            if not isinstance(result, Mapping) or result.get("success") is not True:
                response: dict[str, object] = {
                    "msg": "workflow_sync_failed",
                    "requestId": request_id,
                    "success": False,
                }
                if isinstance(result, Mapping) and isinstance(result.get("error"), str):
                    response["error"] = result["error"]
                return response, 502

            workflow_hash = result.get("hash")
            updated_at = result.get("updatedAt")
            if not isinstance(workflow_hash, str) or not workflow_hash:
                return {"msg": "invalid_sync_response", "requestId": request_id}, 502
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                return {"msg": "invalid_sync_response", "requestId": request_id}, 502

            return {
                "msg": "workflow_synced",
                "requestId": request_id,
                "success": True,
                "hash": workflow_hash,
                "updatedAt": updated_at,
            }, 200

        if event_type == "graph_resync_request":
            with self._repository.room_state_lock(workflow_id):
                if self._repository.get_sid_mapping(sid) != mapping:
                    return {"msg": "unauthorized"}, 401
                resync_target_sid = self._select_sync_target(workflow_id, sid, require_visible_leader=False)

            if not resync_target_sid:
                return {"msg": "no_active_leader"}, 503

            self._transport.emit(
                "collaboration_update",
                {"type": event_type, "userId": user_id, "data": event_data, "timestamp": timestamp},
                to=resync_target_sid,
            )
            return {"msg": "graph_resync_request_forwarded"}, 200

        self._transport.emit(
            "collaboration_update",
            {"type": event_type, "userId": user_id, "data": event_data, "timestamp": timestamp},
            room=workflow_id,
            skip_sid=sid,
        )

        return {"msg": "event_broadcasted"}, 200

    def _select_sync_target(self, workflow_id: str, sid: str, *, require_visible_leader: bool) -> str | None:
        """Route an admitted request under the room lock; publish any necessary leader change."""
        leader_sid = self._repository.get_current_leader(workflow_id)
        if leader_sid and self.is_session_active(workflow_id, leader_sid):
            if not require_visible_leader or self._is_session_graph_active(workflow_id, leader_sid):
                return leader_sid
            # A hidden tab's canvas may be stale even when its CRDT can serve snapshots.
            # Saves prefer a visible editor, or the requester if all tabs are hidden.
            target_sid = self._select_graph_leader(workflow_id, preferred_sid=sid) or leader_sid
        else:
            target_sid = self._select_graph_leader(workflow_id, preferred_sid=sid)

        if target_sid != leader_sid:
            if target_sid is None:
                self._repository.delete_leader(workflow_id)
            else:
                self._repository.set_leader(workflow_id, target_sid)
                self.broadcast_leader_change(workflow_id, target_sid)
        return target_sid

    def relay_graph_event(self, sid: str, data: object) -> tuple[dict[str, str], int]:
        mapping = self._repository.get_sid_mapping(sid)
        if not mapping:
            return {"msg": "unauthorized"}, 401

        workflow_id = mapping["workflow_id"]
        self.refresh_session_state(workflow_id, sid)

        self._transport.emit("graph_update", data, room=workflow_id, skip_sid=sid)

        return {"msg": "graph_update_broadcasted"}, 200

    def get_or_set_leader(self, workflow_id: str, sid: str) -> str:
        """Keep the current leader or elect the joining SID while the room is locked."""
        current_leader = self._repository.get_current_leader(workflow_id)

        if current_leader:
            if self.is_session_active(workflow_id, current_leader):
                return current_leader
            self._repository.delete_session(workflow_id, current_leader)
            self._repository.delete_leader(workflow_id)

        was_set = self._repository.set_leader_if_absent(workflow_id, sid)

        if was_set:
            if current_leader:
                self.broadcast_leader_change(workflow_id, sid, skip_sid=sid)
            return sid

        current_leader = self._repository.get_current_leader(workflow_id)
        if current_leader:
            return current_leader

        return sid

    def handle_leader_disconnect(
        self, workflow_id: str, disconnected_sid: str, *, joining_sid: str | None = None
    ) -> None:
        """Transfer leadership if the removed SID was leader. A joining SID is chosen later, if needed."""
        current_leader = self._repository.get_current_leader(workflow_id)
        if not current_leader:
            return

        if current_leader != disconnected_sid:
            return

        new_leader_sid = self._select_graph_leader(workflow_id, excluded_sid=joining_sid)
        if new_leader_sid:
            self._repository.set_leader(workflow_id, new_leader_sid)
            self.broadcast_leader_change(workflow_id, new_leader_sid, skip_sid=joining_sid)
        else:
            self._repository.delete_leader(workflow_id)

    def broadcast_leader_change(
        self, workflow_id: str, new_leader_sid: str | None, *, skip_sid: str | None = None
    ) -> None:
        """Notify existing editors. A joining SID receives its own status with recovery instructions."""
        for sid in self._repository.get_session_sids(workflow_id):
            if sid != skip_sid:
                try:
                    is_leader = new_leader_sid is not None and sid == new_leader_sid
                    self._transport.emit("status", {"isLeader": is_leader}, room=sid)
                except Exception:
                    logging.exception("Failed to emit leader status to session %s", sid)

    def _prune_inactive_sessions(self, workflow_id: str) -> list[WorkflowSessionInfo]:
        """Remove inactive sessions from storage and return active sessions only."""
        sessions = self._repository.list_sessions(workflow_id)
        if not sessions:
            return []

        active_sessions: list[WorkflowSessionInfo] = []
        stale_sids: list[str] = []
        for session in sessions:
            sid = session["sid"]
            if self.is_session_active(workflow_id, sid):
                active_sessions.append(session)
            else:
                stale_sids.append(sid)

        for sid in stale_sids:
            self._repository.delete_session(workflow_id, sid)

        return active_sessions

    def broadcast_online_users(self, workflow_id: str, *, joining_sid: str | None = None) -> str | None:
        """Prune and publish the online list under the room lock, returning its final leader."""
        users = self._prune_inactive_sessions(workflow_id)
        users.sort(key=lambda x: x.get("connected_at") or 0)

        leader_sid = self._repository.get_current_leader(workflow_id)
        previous_leader = leader_sid
        active_sids = {user["sid"] for user in users}
        if leader_sid and leader_sid not in active_sids:
            self._repository.delete_leader(workflow_id)
            leader_sid = None

        if not leader_sid and users:
            leader_sid = self._select_graph_leader(workflow_id)
            if leader_sid:
                self._repository.set_leader(workflow_id, leader_sid)

        if leader_sid != previous_leader:
            self.broadcast_leader_change(workflow_id, leader_sid, skip_sid=joining_sid)

        self._transport.emit(
            "online_users",
            {"workflow_id": workflow_id, "users": users, "leader": leader_sid},
            room=workflow_id,
        )
        return leader_sid

    def get_online_user_avatars(self, sid: str) -> dict[str, str]:
        """Resolve current profiles for active room sessions; an unjoined socket receives no URLs.

        The room and account IDs come from server-managed sessions; profile avatars are read in one batch.
        Missing or unowned uploads are omitted so clients can show initials. Redis avatar snapshots are ignored.
        """
        mapping = self._repository.get_sid_mapping(sid)
        if not mapping:
            return {}
        workflow_id = mapping["workflow_id"]
        if not self.is_session_active(workflow_id, sid):
            return {}

        active_users = [
            user
            for user in self._repository.list_sessions(workflow_id)
            if self.is_session_active(workflow_id, user["sid"])
        ]
        urls_by_account = self._avatars.resolve_current_for_accounts(
            account_ids=tuple(dict.fromkeys(user["user_id"] for user in active_users))
        )
        return {user["sid"]: url for user in active_users if (url := urls_by_account.get(user["user_id"])) is not None}

    def refresh_session_state(self, workflow_id: str, sid: str) -> None:
        self._repository.refresh_server_heartbeat(self._transport.server_id)
        self._repository.refresh_session_state(workflow_id, sid)
        self._ensure_leader(workflow_id, sid)

    def _ensure_leader(self, workflow_id: str, sid: str) -> None:
        """Keep a live leader; elect a requester only while its SID is still admitted."""
        current_leader = self._repository.get_current_leader(workflow_id)
        if current_leader and self.is_session_active(workflow_id, current_leader):
            self._repository.expire_leader(workflow_id)
            return

        with self._repository.room_state_lock(workflow_id):
            mapping = self._repository.get_sid_mapping(sid)
            if mapping is None or mapping["workflow_id"] != workflow_id:
                return
            current_leader = self._repository.get_current_leader(workflow_id)
            if current_leader and self.is_session_active(workflow_id, current_leader):
                self._repository.expire_leader(workflow_id)
                return

            self._repository.set_leader(workflow_id, sid)
            self.broadcast_leader_change(workflow_id, sid)

    def _select_graph_leader(
        self,
        workflow_id: str,
        preferred_sid: str | None = None,
        *,
        require_graph_active: bool = False,
        excluded_sid: str | None = None,
    ) -> str | None:
        """Pick a leader, preferring sessions whose canvas tab is visible.

        Hidden tabs freeze rAF-driven CRDT->canvas application, so a visible session is
        always the freshest saver. When every tab is hidden the room must still keep a
        leader (followers drop sync_requests unless they believe they are the leader),
        so tier 2 falls back to any active session unless require_graph_active is set.
        """
        active_sessions = [
            session
            for session in self._repository.list_sessions(workflow_id)
            if session["sid"] != excluded_sid and self.is_session_active(workflow_id, session["sid"])
        ]
        visible_sids = [session["sid"] for session in active_sessions if session.get("graph_active", True)]

        candidate_sids = visible_sids
        if not candidate_sids and not require_graph_active:
            candidate_sids = [session["sid"] for session in active_sessions]

        if not candidate_sids:
            return None
        if preferred_sid and preferred_sid in candidate_sids:
            return preferred_sid
        return candidate_sids[0]

    def _is_session_graph_active(self, workflow_id: str, sid: str) -> bool:
        """Default to True on missing/unreadable session data so read failures never churn leadership."""
        session_info = self._repository.get_session_info(workflow_id, sid)
        if session_info is None:
            return True
        return bool(session_info.get("graph_active", True))

    def _demote_leader_if_hidden(self, workflow_id: str, hidden_sid: str) -> None:
        current_leader = self._repository.get_current_leader(workflow_id)
        if current_leader != hidden_sid:
            return

        new_leader = self._select_graph_leader(workflow_id, require_graph_active=True)
        # No visible session: keep the hidden leader rather than leaving the room leaderless.
        if not new_leader or new_leader == hidden_sid:
            return

        self._repository.set_leader(workflow_id, new_leader)
        self.broadcast_leader_change(workflow_id, new_leader)

    def is_session_active(self, workflow_id: str, sid: str) -> bool:
        """Check that the SID still owns its workflow membership and its worker is live."""
        if not sid:
            return False

        mapping = self._repository.get_sid_mapping(sid)
        if not mapping or mapping["workflow_id"] != workflow_id:
            return False

        if not self._repository.session_exists(workflow_id, sid):
            return False

        server_id = mapping.get("server_id")
        if not server_id or server_id == self._transport.server_id:
            return self._transport.is_connected(sid)

        return self._repository.server_heartbeat_exists(server_id)
