"""SSE framing shared by Console and published workflow reconnect endpoints."""

import json
from collections.abc import Generator, Mapping

from flask import Response, request, stream_with_context

from libs.stream import live_event_frames
from services.workflow.events import EventOptions, WorkflowEvents


def event_options() -> EventOptions:
    """Read Console, Web and Service API flags before dispatch, accepting only case-insensitive true."""
    return EventOptions(
        include_state_snapshot=request.args.get("include_state_snapshot", "false").lower() == "true",
        continue_on_pause=request.args.get("continue_on_pause", "false").lower() == "true",
    )


def event_frames(events: WorkflowEvents) -> Generator[str]:
    """Frame an authorized finish or live source and close an active subscription on disconnect."""
    if isinstance(events, Mapping):
        yield f"data: {json.dumps(events)}\n\n"
        return
    try:
        yield from live_event_frames(events)
    finally:
        events.close()


def event_response(events: WorkflowEvents, *, keep_request_context: bool = False) -> Response:
    """Serve an authorized source with common SSE headers, preserving request lifetime for Console only."""
    frames = event_frames(events)
    return Response(
        stream_with_context(frames) if keep_request_context else frames,
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
