import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError


class ParentTraceContext(BaseModel):
    """Typed parent trace context propagated from an outer workflow tool node."""

    parent_workflow_run_id: StrictStr
    parent_node_execution_id: StrictStr | None = None

    model_config = ConfigDict(extra="forbid")


def is_valid_trace_id(trace_id: str) -> bool:
    """
    Check if the trace_id is valid.

    Requirements: 1-128 characters, only letters, numbers, '-', and '_'.
    """
    return bool(re.fullmatch(r"[a-zA-Z0-9\-_]{1,128}", trace_id))


def extract_external_trace_id_from_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """
    Extract 'external_trace_id' from args.

    Returns a dict suitable for use in extras. Returns an empty dict if not found.
    """
    trace_id = args.get("external_trace_id")
    if trace_id:
        return {"external_trace_id": trace_id}
    return {}


TRACE_SESSION_ID_ARG = "trace_session_id"


def extract_trace_session_id_from_args(args: Mapping[str, Any]) -> dict[str, str]:
    """
    Extract normalized ``trace_session_id`` from generation args for entity extras.
    """
    trace_session_id = args.get(TRACE_SESSION_ID_ARG)
    if isinstance(trace_session_id, str):
        normalized = trace_session_id.strip()
        if normalized:
            return {TRACE_SESSION_ID_ARG: normalized}
    return {}


def extract_parent_trace_context_from_args(args: Mapping[str, Any]) -> dict[str, ParentTraceContext]:
    """
    Extract 'parent_trace_context' from args.

    Returns a dict suitable for use in extras when both parent identifiers exist.
    Returns an empty dict if the context is missing or incomplete.
    """
    parent_trace_context = args.get("parent_trace_context")
    match parent_trace_context:
        case ParentTraceContext():
            context = parent_trace_context
        case Mapping():
            try:
                context = ParentTraceContext.model_validate(parent_trace_context)
            except ValidationError:
                return {}
        case _:
            return {}

    if context.parent_node_execution_id is None:
        return {}

    return {"parent_trace_context": context}


def get_trace_id_from_otel_context() -> str | None:
    """
    Retrieve the current trace ID from the active OpenTelemetry trace context.
    Returns None if:
    1. OpenTelemetry SDK is not installed or enabled.
    2. There is no active span or trace context.
    """
    try:
        from opentelemetry.trace import SpanContext, get_current_span
        from opentelemetry.trace.span import INVALID_TRACE_ID

        span = get_current_span()
        if not span:
            return None

        span_context: SpanContext = span.get_span_context()

        if not span_context or span_context.trace_id == INVALID_TRACE_ID:
            return None

        trace_id_hex = f"{span_context.trace_id:032x}"
        return trace_id_hex

    except Exception:
        return None


_TRACEPARENT_PATTERN = re.compile(
    r"(?P<version>[0-9a-f]{2})-(?P<trace_id>[0-9a-f]{32})-(?P<parent_id>[0-9a-f]{16})-(?P<flags>[0-9a-f]{2})"
)
_ALL_ZERO_TRACE_ID = "0" * 32
_ALL_ZERO_PARENT_ID = "0" * 16


def parse_traceparent_header(traceparent: str) -> str | None:
    """
    Parse the `traceparent` header to extract the trace_id.

    Expected format:
        'version-trace_id-span_id-flags'

    Reference:
        W3C Trace Context Specification: https://www.w3.org/TR/trace-context/

    Returns None when the header does not follow that format, and when the version is the
    forbidden `ff`, or the trace-id / parent-id is all zeroes. The specification requires
    vendors to ignore such a traceparent instead of propagating its values.
    """
    if not isinstance(traceparent, str):
        return None
    match = _TRACEPARENT_PATTERN.fullmatch(traceparent.strip())
    if match is None or match.group("version") == "ff":
        return None
    if match.group("parent_id") == _ALL_ZERO_PARENT_ID:
        return None
    trace_id = match.group("trace_id")
    return None if trace_id == _ALL_ZERO_TRACE_ID else trace_id


def get_span_id_from_otel_context() -> str | None:
    """
    Retrieve the current span ID from the active OpenTelemetry trace context.

    Returns:
        A 16-character hex string representing the span ID, or None if not available.
    """
    try:
        from opentelemetry.trace import get_current_span
        from opentelemetry.trace.span import INVALID_SPAN_ID

        span = get_current_span()
        if not span:
            return None

        span_context = span.get_span_context()
        if not span_context or span_context.span_id == INVALID_SPAN_ID:
            return None

        return f"{span_context.span_id:016x}"
    except Exception:
        return None


def generate_traceparent_header() -> str | None:
    """
    Generate a W3C traceparent header from the current context.

    Uses OpenTelemetry context if available, otherwise uses the
    ContextVar-based trace_id from the logging context.

    Format: {version}-{trace_id}-{span_id}-{flags}
    Example: 00-5b8aa5a2d2c872e8321cf37308d69df2-051581bf3bb55c45-01

    Returns:
        A valid traceparent header string, or None if generation fails.
    """
    import uuid

    # Try OTEL context first
    trace_id = get_trace_id_from_otel_context()
    span_id = get_span_id_from_otel_context()

    if trace_id and span_id:
        return f"00-{trace_id}-{span_id}-01"

    # Fallback: use ContextVar-based trace_id or generate new one
    from machinery.logging_context import get_trace_id as get_logging_trace_id

    trace_id = get_logging_trace_id() or uuid.uuid4().hex

    # Generate a new span_id (16 hex chars)
    span_id = uuid.uuid4().hex[:16]

    return f"00-{trace_id}-{span_id}-01"
