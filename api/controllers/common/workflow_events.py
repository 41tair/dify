"""SSE framing shared by all three published workflow reconnect endpoints."""

import json
from collections.abc import Generator, Mapping

from flask import Response, request

from libs.orjson import orjson_dumps
from services.workflow.events import EventOptions, WorkflowEvents


def event_options() -> EventOptions:
    """Read Web and Service API flags before dispatch, accepting only case-insensitive true."""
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
        for event in events:
            if isinstance(event, Mapping):
                yield f"data: {orjson_dumps(event)}\n\n"
            else:
                yield f"event: {event}\n\n"
    finally:
        events.close()


def event_response(events: WorkflowEvents) -> Response:
    """Serve an admitted source with the existing Web and Service API cache and connection headers."""
    return Response(
        event_frames(events),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
