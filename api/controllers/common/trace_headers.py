"""Resolve request trace headers before validated values enter an execution."""

from collections.abc import Mapping
from typing import Any

from werkzeug.exceptions import BadRequest

from libs.trace_context import (
    TRACE_SESSION_ID_ARG,
    get_trace_id_from_otel_context,
    is_valid_trace_id,
    parse_traceparent_header,
)


def get_external_trace_id(request: Any) -> str | None:
    """
    Retrieve the trace_id from the request.

    Priority:
    1. header ('X-Trace-Id')
    2. parameters
    3. JSON body
    4. Current OpenTelemetry context (if enabled)
    5. OpenTelemetry traceparent header (if present and valid)

    Returns None if no valid trace_id is provided.
    """
    trace_id = request.headers.get("X-Trace-Id")

    if not trace_id:
        trace_id = request.args.get("trace_id")

    if not trace_id and getattr(request, "is_json", False):
        json_data = getattr(request, "json", None)
        if isinstance(json_data, Mapping):
            trace_id = json_data.get("trace_id")

    if not trace_id:
        trace_id = get_trace_id_from_otel_context()

    if not trace_id:
        traceparent = request.headers.get("traceparent")
        if traceparent:
            trace_id = parse_traceparent_header(traceparent)

    if isinstance(trace_id, str) and is_valid_trace_id(trace_id):
        return trace_id
    return None


TRACE_SESSION_ID_HEADER = "X-Trace-Session-Id"
TRACE_SESSION_ID_MAX_LENGTH = 200


def _validate_trace_session_id(value: Any) -> str:
    if not isinstance(value, str):
        raise BadRequest("trace_session_id must be a string.")

    normalized = value.strip()
    if not normalized:
        raise BadRequest("trace_session_id must be 1 to 200 characters after trimming.")
    if len(normalized) > TRACE_SESSION_ID_MAX_LENGTH:
        raise BadRequest("trace_session_id must be 1 to 200 characters after trimming.")
    return normalized


def get_trace_session_id(request: Any) -> str | None:
    """
    Resolve the Service API trace session ID from explicit request inputs.

    Priority is ``X-Trace-Session-Id`` header, then ``trace_session_id`` query
    parameter, then ``trace_session_id`` JSON body field. Only the resolved
    highest-priority input is validated; lower-priority values are ignored.
    """
    if TRACE_SESSION_ID_HEADER in request.headers:
        return _validate_trace_session_id(request.headers.get(TRACE_SESSION_ID_HEADER))

    if TRACE_SESSION_ID_ARG in request.args:
        return _validate_trace_session_id(request.args.get(TRACE_SESSION_ID_ARG))

    if getattr(request, "is_json", False):
        json_data = getattr(request, "json", None)
        if isinstance(json_data, Mapping) and TRACE_SESSION_ID_ARG in json_data:
            return _validate_trace_session_id(json_data.get(TRACE_SESSION_ID_ARG))

    return None


def omit_trace_session_id_from_payload(payload: Any) -> Any:
    """
    Return a payload copy without transport-level ``trace_session_id``.

    Controllers validate this field through :func:`get_trace_session_id` so lower-priority
    body values cannot fail DTO validation before header/query priority is applied.
    """
    if isinstance(payload, Mapping) and TRACE_SESSION_ID_ARG in payload:
        return {key: value for key, value in payload.items() if key != TRACE_SESSION_ID_ARG}
    return payload
