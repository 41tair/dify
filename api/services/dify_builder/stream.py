"""Builder session projections and bounded oRPC event-stream encoding."""

import dataclasses
import json
import logging
import re
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from typing import Any

from pydantic import TypeAdapter, ValidationError

from configs import dify_config
from domain.dify_builder.contract import SessionView
from domain.dify_builder.errors import NotFoundError
from domain.dify_builder.models import ConversationItem
from domain.dify_builder.progress import ProgressSnapshot
from fields.workflow_stream_fields import WorkflowStreamPayload
from libs.broadcast_channel.exc import SubscriptionClosedError
from runtime_contracts.builder.execution import BuilderExecutionPolicyError
from services.dify_builder.application.access import BuilderAccessDeniedError
from services.dify_builder.application.commands import SessionSubscription

logger = logging.getLogger(__name__)

_HEARTBEAT_SECONDS = 15
_MAX_STREAM_SECONDS = dify_config.DIFY_BUILDER_MAX_ADVANCE_SECONDS + _HEARTBEAT_SECONDS
_TERMINAL_KINDS = ("command_finished", "error")
_PROGRESS_KINDS = frozenset(
    {
        "workflow",
        "canvas",
        "agent_message",
        "conversation_item_appended",
        "reasoning",
        "progress",
        "command_started",
        "native_state_changed",
        "session_state_changed",
        *_TERMINAL_KINDS,
    }
)
_IGNORED_WORKFLOW_EVENTS = frozenset({"message_end", "message_file", "tts_message", "tts_message_end"})
_WORKFLOW_PAYLOAD_ADAPTER = TypeAdapter(WorkflowStreamPayload)


def _public_actions(actions: object) -> list[dict[str, object]]:
    if not isinstance(actions, list):
        return []
    return [
        {
            "id": action.get("id", ""),
            "label": action.get("label", ""),
            "kind": action.get("kind", "secondary"),
            **({"payload": action["payload"]} if action.get("payload") else {}),
        }
        for action in actions
        if isinstance(action, dict)
    ]


def _public_active_interaction(interaction: object) -> dict[str, object] | None:
    if not isinstance(interaction, dict):
        return None
    card = interaction.get("card")
    if not isinstance(card, dict) or not isinstance(card.get("seq"), int):
        return None
    return {
        "action_id": interaction.get("action_id", ""),
        "card_seq": card["seq"],
        "valid_at_version": interaction.get("valid_at_version", 0),
    }


def _public_app_revision(revision: object) -> dict[str, object] | None:
    if not isinstance(revision, dict):
        return None
    return {
        "current": revision.get("current", ""),
        "conflicted": revision.get("conflicted", False),
    }


def _public_session_view(view: dict[str, Any], *, include_last_command_id: bool) -> dict[str, object]:
    """Project the internal engine view onto the browser-owned UI contract."""
    projected: dict[str, object] = {
        "session_id": view.get("session_id", ""),
        "version": view.get("version", 0),
        "reply_language": view.get("reply_language", ""),
        "canvas_read_only": view.get("canvas_read_only", False),
        "run_status": view.get("run_status", "failed"),
        "command_pending": view.get("command_pending", False),
        "interrupted": view.get("interrupted", False),
        "conversation_last_seq": view.get("conversation_last_seq", -1),
        "phase": view.get("phase", "understand"),
        "actions": _public_actions(view.get("actions")),
    }
    for key in (
        "task_id",
        "task_status",
        "task_summaries",
        "conversation_cleared",
        "lifecycle_settlement",
        "pending_fix_context",
    ):
        if key in view:
            projected[key] = view[key]
    if view.get("diagnostics"):
        projected["diagnostics"] = view["diagnostics"]
    if view.get("attachments"):
        projected["attachments"] = view["attachments"]
    if view.get("decision") is not None:
        projected["decision"] = view["decision"]
    active_interaction = _public_active_interaction(view.get("active_interaction"))
    if active_interaction is not None:
        projected["active_interaction"] = active_interaction
    for key in ("recovery", "model"):
        if view.get(key) is not None:
            projected[key] = view[key]
    app_revision = _public_app_revision(view.get("app_revision"))
    if app_revision is not None:
        projected["app_revision"] = app_revision
    if include_last_command_id:
        projected["last_command_id"] = view.get("last_command_id", "")
    return projected


def session_view_to_dict(view: SessionView) -> dict[str, object]:
    """Serialize only the session fields consumed by the browser."""
    return _public_session_view(dataclasses.asdict(view), include_last_command_id=True)


# Public refusal category of each consent/dispatch reason code. Only these
# fixed codes are disclosed; any other refusal collapses to one fixed answer.
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}\Z")


def _event_frame(event: str, data: object) -> str:
    """Encode one oRPC-compatible SSE message.

    The SSE protocol-level event is always ``message``. oRPC's event-iterator
    decoder consumes that explicit event name; the Builder discriminant belongs
    in the JSON data envelope so even Builder ``error`` events remain typed
    values instead of becoming transport exceptions.
    """
    return f"event: message\ndata: {json.dumps({'event': event, 'data': data})}\n\n"


def _error_event(data: dict[str, Any], fallback: str) -> dict[str, object]:
    message = data.get("message") or data.get("error") or fallback
    event: dict[str, object] = {"message": str(message)}
    for field in ("session_id", "command_id", "code"):
        value = data.get(field)
        if value is not None:
            event[field] = value
    reason = data.get("reason_code")
    if isinstance(reason, str) and _REASON_CODE.fullmatch(reason):
        event["reason_code"] = reason
    if isinstance(data.get("recoverable"), bool):
        event["recoverable"] = data["recoverable"]
    return event


def _public_activity(activity: object) -> dict[str, object] | None:
    if not isinstance(activity, dict):
        return None
    public_activity: dict[str, object] = {
        "id": activity.get("id", ""),
        "label": activity.get("label", ""),
        "state": activity.get("state", "active"),
    }
    if activity.get("parent_id") is not None:
        public_activity["parent_id"] = activity["parent_id"]
    return public_activity


def _public_execution(execution: object) -> dict[str, object] | None:
    if not isinstance(execution, dict):
        return None
    activities = execution.get("activities")
    public_activities: list[dict[str, object]] = []
    if isinstance(activities, list):
        for activity in activities:
            public_activity = _public_activity(activity)
            if public_activity is not None:
                public_activities.append(public_activity)
    return {
        "status": execution.get("status", "running"),
        "activities": public_activities,
    }


def _progress_event(raw: bytes) -> tuple[str, object] | None:
    """Project a broadcast into a public event, skipping ignored events and reporting invalid kinds in-band."""
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError, TypeError):
        return "error", _error_event({}, "invalid Builder progress event")
    if not isinstance(data, dict) or not isinstance(data.get("kind"), str) or data["kind"] not in _PROGRESS_KINDS:
        return "error", _error_event({}, "invalid Builder progress event")

    kind = data["kind"]
    if kind in {"native_state_changed", "session_state_changed"}:
        # Internal invalidation only: receipt data is reread through the
        # authenticated owner, never accepted from a broadcast payload.
        return kind, {"session_id": data.get("session_id", "")}
    if kind == "command_started":
        return kind, {
            "session_id": data.get("session_id", ""),
            "command_id": data.get("command_id", ""),
            "version": data.get("version", 0),
            "phase": data.get("phase", "understand"),
            "run_status": "processing",
        }
    if kind == "workflow":
        payload = data.get("payload")
        event_name = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(event_name, str):
            return "error", _error_event(data, "invalid Builder workflow event")
        if event_name in _IGNORED_WORKFLOW_EVENTS:
            return None
        try:
            public_payload = _WORKFLOW_PAYLOAD_ADAPTER.validate_python(payload).model_dump(
                mode="json", exclude_none=True, exclude_unset=True
            )
        except ValidationError:
            return "error", _error_event(data, "invalid Builder workflow event")
        return kind, {
            "session_id": data.get("session_id", ""),
            "operation_id": data.get("operation_id", ""),
            "at_version": data.get("at_version", 0),
            "revision": data.get("revision", 0),
            "payload": public_payload,
        }
    if kind == "canvas":
        event = {
            "session_id": data.get("session_id", ""),
            "operation_id": data.get("operation_id", ""),
            "at_version": data.get("at_version", 0),
            "revision": data.get("revision", 0),
            "event": data.get("event"),
        }
        for field in ("cause", "node_ids"):
            if data.get(field) is not None:
                event[field] = data[field]
        return kind, event
    if kind == "agent_message":
        event = {
            "session_id": data.get("session_id", ""),
            "command_id": data.get("command_id", ""),
            "operation_id": data.get("operation_id", ""),
            "turn_id": data.get("turn_id", ""),
            "delta": data.get("delta", ""),
            "seq": data.get("seq", 0),
            "at_version": data.get("at_version", 0),
            "revision": data.get("revision", 0),
            "done": data.get("done", False),
            "text_bytes": data.get("text_bytes", 0),
        }
        execution = _public_execution(data.get("execution"))
        if execution is not None:
            event["execution"] = execution
        cards = data.get("cards")
        if cards:
            event["cards"] = cards
        return kind, event
    if kind == "conversation_item_appended":
        return kind, {
            "session_id": data.get("session_id", ""),
            "command_id": data.get("command_id", ""),
            "item": data.get("item"),
        }
    if kind == "reasoning":
        return kind, {
            "session_id": data.get("session_id", ""),
            "operation_id": data.get("operation_id", ""),
            "at_version": data.get("at_version", 0),
            "revision": data.get("revision", 0),
            "delta": data.get("delta", ""),
        }
    if kind == "progress":
        return kind, {
            "session_id": data.get("session_id", ""),
            "operation_id": data.get("operation_id", ""),
            "reply_language": data.get("reply_language", ""),
            "at_version": data.get("at_version", 0),
            "revision": data.get("revision", 0),
            "status": data.get("status", "running"),
            "activity": _public_activity(data.get("activity")),
        }
    if kind == "command_finished":
        event = {
            **_public_session_view(data, include_last_command_id=False),
            "command_id": data.get("command_id", ""),
        }
        if data.get("post_canvas_action_id") is not None:
            event["post_canvas_action_id"] = data["post_canvas_action_id"]
        return kind, event
    return "error", _error_event(data, "Builder command failed")


class _ClosingFrameStream:
    """Iterator over SSE frames that guarantees ``subscription`` is closed when the
    WSGI server closes the response body -- INCLUDING when the body is never
    iterated. A bare generator cannot: its ``finally`` (which closes the
    subscription) does not run if the generator was never started, so a response
    dropped before its first frame (client aborted, or an after_request/teardown
    error on the streaming response) would leak the eagerly-activated pub/sub
    connection + listener thread. ``close()`` here closes the subscription
    directly (idempotent), so it fires regardless of iteration -- and the WSGI
    spec requires the server to call ``close()`` on the response iterable even on
    an early disconnect."""

    def __init__(self, frames: Generator[str], subscription) -> None:
        self._frames = frames
        self._subscription = subscription

    def __iter__(self) -> Iterator[str]:
        return self

    def __next__(self) -> str:
        return next(self._frames)

    def close(self) -> None:
        try:
            self._frames.close()  # runs the inner generator's finally when it started
        finally:
            if self._subscription is not None:
                self._subscription.close()  # idempotent; covers the never-started case


def stream_session_frames(
    view: dict[str, object],
    subscription: SessionSubscription,
    *,
    read_session_view: Callable[[], dict[str, object] | None],
    initial_progress: ProgressSnapshot | None,
    conversation_cleared: Callable[[], bool],
) -> Iterator[str]:
    """Relay one authorized session after the caller establishes the live boundary.

    The initial view and subsequent invalidations are bounded durable snapshots.
    A command ending, including with an error, leaves the session observable.
    Closing the response releases the subscription even before the first frame.
    """
    session_id = view["session_id"]

    def frames() -> Generator[str]:
        try:
            current = view
            if conversation_cleared():
                cleared_view = read_session_view()
                if cleared_view is None:
                    return
                current = cleared_view
            yield _event_frame("session_ready", current)
            if initial_progress is not None and not current.get("conversation_cleared"):
                yield _event_frame(
                    "progress_snapshot",
                    {
                        "session_id": initial_progress.session_id,
                        "operation_id": initial_progress.operation_id,
                        "at_version": initial_progress.at_version,
                        "revision": initial_progress.revision,
                        "reply_language": initial_progress.reply_language,
                        "execution": _public_execution(dataclasses.asdict(initial_progress.execution)),
                    },
                )
            refresh_on_idle = bool(current.get("command_pending"))
            deadline = time.monotonic() + _MAX_STREAM_SECONDS
            while not current.get("conversation_cleared") and time.monotonic() < deadline:
                raw = subscription.receive(timeout=_HEARTBEAT_SECONDS)
                cleared = conversation_cleared()
                event = _progress_event(raw) if raw is not None and not cleared else None
                if (
                    cleared
                    or (raw is None and refresh_on_idle)
                    or (event and event[0] in {"native_state_changed", "session_state_changed"})
                ):
                    latest = read_session_view()
                    if latest is not None:
                        refresh_on_idle = bool(latest.get("command_pending"))
                        if latest != current:
                            current = latest
                            yield _event_frame("session_state", current)
                elif event:
                    kind, data = event
                    refresh_on_idle = refresh_on_idle or kind in {"command_started", *_TERMINAL_KINDS}
                    yield _event_frame(kind, data)
                if raw is None:
                    yield ": keep-alive\n\n"
        except (SubscriptionClosedError, BuilderAccessDeniedError, NotFoundError):
            return
        except BuilderExecutionPolicyError as error:
            yield _event_frame(
                "error",
                {"code": error.reason_code, "message": "Builder observation unavailable", "session_id": session_id},
            )
        finally:
            subscription.close()

    return _ClosingFrameStream(frames(), subscription)


def stream_advance_frames(
    view_dict: dict,
    subscription,
    expect_advance: bool,
    *,
    emit_command_finished_when_settled: bool = False,
    emit_command_started: bool = True,
    command_id: str = "",
    initial_items: Sequence[ConversationItem] = (),
    read_session_view: Callable[[], dict[str, object] | None] | None = None,
    initial_progress: ProgressSnapshot | None = None,
    conversation_cleared: Callable[[], bool] | None = None,
) -> Iterator[str]:
    """Emit a bounded command handshake, then relay incremental progress.

    The handshake and terminal projection intentionally exclude conversation
    history. Durable items are relayed one at a time; ``initial_items`` covers
    rows created synchronously before the subscription/worker starts. Clients
    use the JSON conversation endpoint only when the terminal sequence
    watermark exposes a missing event. Settle-only calls yield just the
    handshake unless ``emit_command_finished_when_settled`` is requested. The
    stream is bounded by ``_MAX_STREAM_SECONDS``. Reconnect calls supply
    ``read_session_view`` to recover a settled or interrupted command on an
    idle heartbeat when its terminal broadcast was missed. A callback returning
    None defers only an uninitialized admission projection without supplying
    a public receipt; the existing notification/heartbeat drives the next read.
    ``initial_progress`` restores the current worker's ordered activity state
    before consuming the already-established live subscription.

    Returns a ``_ClosingFrameStream`` (not a bare generator) so the eagerly
    activated ``subscription`` is closed even when the WSGI server closes the
    response body without ever iterating it -- see _ClosingFrameStream."""

    def cleared_frame() -> str | None:
        if not view_dict.get("conversation_cleared") and not (conversation_cleared and conversation_cleared()):
            return None
        latest = read_session_view() if read_session_view is not None else view_dict
        return _event_frame(
            "command_finished",
            {
                "session_id": view_dict.get("session_id", ""),
                "version": (latest or {}).get("version", view_dict.get("version", 0)),
                "conversation_cleared": True,
                "task_status": "abandoned",
                "conversation_last_seq": -1,
                "run_status": "complete",
                "canvas_read_only": False,
                "actions": [],
            },
        )

    def _frames() -> Generator[str]:
        try:
            if cleared := cleared_frame():
                yield cleared
                return

            if emit_command_started:
                yield _event_frame(
                    "command_started",
                    {
                        "session_id": view_dict.get("session_id", ""),
                        "command_id": command_id,
                        "version": view_dict.get("version", 0),
                        "phase": view_dict.get("phase", "understand"),
                        "run_status": "processing" if expect_advance else view_dict.get("run_status", "processing"),
                    },
                )
            for item in initial_items:
                if cleared := cleared_frame():
                    yield cleared
                    return
                if item.kind == "assistant_turn":
                    continue
                yield _event_frame(
                    "conversation_item_appended",
                    {
                        "session_id": view_dict.get("session_id", ""),
                        "command_id": command_id,
                        "item": dataclasses.asdict(item),
                    },
                )
            if not expect_advance:
                if emit_command_finished_when_settled:
                    yield _event_frame(
                        "command_finished",
                        {
                            **_public_session_view(view_dict, include_last_command_id=False),
                            "command_id": command_id,
                        },
                    )
                return
            if subscription is None:
                return
            if initial_progress is not None and initial_progress.at_version > view_dict["version"]:
                yield _event_frame(
                    "progress_snapshot",
                    {
                        "session_id": initial_progress.session_id,
                        "operation_id": initial_progress.operation_id,
                        "at_version": initial_progress.at_version,
                        "revision": initial_progress.revision,
                        "reply_language": initial_progress.reply_language,
                        "execution": _public_execution(dataclasses.asdict(initial_progress.execution)),
                    },
                )
            deadline = time.monotonic() + _MAX_STREAM_SECONDS
            while time.monotonic() < deadline:
                try:
                    raw = subscription.receive(timeout=_HEARTBEAT_SECONDS)
                except SubscriptionClosedError:
                    return
                if cleared := cleared_frame():
                    yield cleared
                    return
                if raw is None:
                    if read_session_view is not None:
                        latest = read_session_view()
                        if latest is None:
                            yield ": keep-alive\n\n"
                            continue
                        if latest.get("_task_paused") or latest["run_status"] != "processing" or latest["interrupted"]:
                            yield _event_frame(
                                "command_finished",
                                {
                                    **_public_session_view(latest, include_last_command_id=False),
                                    "command_id": command_id
                                    if latest.get("_task_paused") and command_id
                                    else latest.get("last_command_id", ""),
                                },
                            )
                            return
                    yield ": keep-alive\n\n"
                    continue
                progress_event = _progress_event(raw)
                if progress_event is None:
                    continue
                kind, data = progress_event
                if kind == "native_state_changed":
                    if not isinstance(data, dict) or data.get("session_id") != view_dict.get("session_id"):
                        continue
                    if read_session_view is not None:
                        latest = read_session_view()
                        if latest is None:
                            yield ": keep-alive\n\n"
                            continue
                        if latest.get("_task_paused") or latest["run_status"] != "processing" or latest["interrupted"]:
                            yield _event_frame(
                                "command_finished",
                                {
                                    **_public_session_view(latest, include_last_command_id=False),
                                    "command_id": command_id
                                    if latest.get("_task_paused") and command_id
                                    else latest.get("last_command_id", ""),
                                },
                            )
                            return
                    continue
                yield _event_frame(kind, data)
                if kind in _TERMINAL_KINDS:
                    return
            yield _event_frame(
                "error",
                {
                    "code": "timeout",
                    "message": "Builder operation timed out",
                    "session_id": view_dict.get("session_id"),
                    "command_id": command_id,
                },
            )
        except BuilderExecutionPolicyError as error:
            yield _event_frame(
                "error",
                {
                    "code": error.reason_code,
                    "message": "Builder observation unavailable",
                    "session_id": view_dict.get("session_id", ""),
                    "command_id": command_id,
                },
            )
        finally:
            if subscription is not None:
                subscription.close()

    return _ClosingFrameStream(_frames(), subscription)
