"""Shared MCP message parsing and JSON-RPC encoding for app and OpenAPI transports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final, get_args

from pydantic import ValidationError

from configs import dify_config
from runtime_contracts.mcp import types as mcp_types

JSONRPC_VERSION: Final = "2.0"
_JSONRPC_KEY: Final = "jsonrpc"
_METHOD_KEY: Final = "method"
_INITIALIZE_METHOD: Final = "initialize"
_ID_KEY: Final = "id"
_RESULT_KEY: Final = "result"
_ERROR_KEY: Final = "error"
_DUMP_OPTIONS: Final = {"mode": "json", "by_alias": True, "exclude_none": True}

_MCP_METHODS: Final = frozenset(
    method
    for message_type in (mcp_types.ClientRequest, mcp_types.ClientNotification)
    for model in get_args(message_type.model_fields["root"].annotation)
    for method in get_args(model.model_fields["method"].annotation)
)


class McpRequestError(Exception):
    """A message that cannot be served, with the JSON-RPC error code that names why."""

    def __init__(self, code: int, message: str) -> None:
        """Postcondition: ``code`` is the JSON-RPC error code and ``message`` its text, both kept."""
        super().__init__(message)
        self.code = code
        self.message = message


def _is_request_id(value: Any) -> bool:
    """Postcondition: True for an integer or a string (a bool is not an id), the types JSON-RPC allows here."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int | str)


def request_id_of(body: Any) -> int | str | None:
    """Postcondition: the message's ``id`` when it is an integer or a string, else None."""
    if not isinstance(body, dict):
        return None
    value = body.get(_ID_KEY)
    if not _is_request_id(value):
        return None
    return value


def has_id(body: Mapping[str, Any]) -> bool:
    """Precondition: ``body`` is a JSON object. Postcondition: True when it carries an ``id`` key."""
    return _ID_KEY in body


def is_initialize(body: Any) -> bool:
    """Postcondition: True when ``body`` is a JSON object whose ``method`` is ``initialize``, parsed or not."""
    return isinstance(body, dict) and body.get(_METHOD_KEY) == _INITIALIZE_METHOD


def parse_message(body: Any) -> mcp_types.ClientRequest | mcp_types.ClientNotification:
    """Read one JSON-RPC message.

    Precondition: ``body`` is the decoded JSON body, or None when it did not decode.
    Postcondition: a request or a notification model; raises ``McpRequestError`` with
    PARSE_ERROR for a body that is not an object (None included), INVALID_REQUEST for a batch
    array, a wrong ``jsonrpc`` or ``method`` or an ``id`` that is not an integer or string,
    METHOD_NOT_FOUND for an unknown method, INVALID_PARAMS for params that do not fit.
    """
    if isinstance(body, list):
        raise McpRequestError(mcp_types.INVALID_REQUEST, "Batch requests are not supported")
    if not isinstance(body, dict):
        raise McpRequestError(mcp_types.PARSE_ERROR, "The body is not a JSON object")
    if body.get(_JSONRPC_KEY) != JSONRPC_VERSION:
        raise McpRequestError(mcp_types.INVALID_REQUEST, "jsonrpc must be 2.0")
    method = body.get(_METHOD_KEY)
    if not isinstance(method, str):
        raise McpRequestError(mcp_types.INVALID_REQUEST, "method must be a string")
    if has_id(body):
        if not _is_request_id(body[_ID_KEY]):
            raise McpRequestError(mcp_types.INVALID_REQUEST, "id must be an integer or a string")
    return parse_method(body)


def parse_method(body: dict[str, Any]) -> mcp_types.ClientRequest | mcp_types.ClientNotification:
    """Try an already validated envelope as a request before treating it as a notification."""
    if body.get(_METHOD_KEY) not in _MCP_METHODS:
        raise McpRequestError(mcp_types.METHOD_NOT_FOUND, "Method not found")
    try:
        return mcp_types.ClientRequest.model_validate(body)
    except ValidationError:
        pass
    try:
        return mcp_types.ClientNotification.model_validate(body)
    except ValidationError as error:
        raise McpRequestError(mcp_types.INVALID_PARAMS, "Invalid MCP request parameters") from error


def success(request_id: int | str, result: mcp_types.Result) -> dict[str, Any]:
    """Postcondition: a JSON-RPC success object holding ``result`` as the wire form of the model."""
    return {
        _JSONRPC_KEY: JSONRPC_VERSION,
        _ID_KEY: request_id,
        _RESULT_KEY: result.model_dump(**_DUMP_OPTIONS),
    }


def failure(
    request_id: int | str | None, code: int, message: str, *, data: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Postcondition: a JSON-RPC error object; ``request_id`` None stays a null id."""
    error = mcp_types.ErrorData(code=code, message=message, data=data)
    return {
        _JSONRPC_KEY: JSONRPC_VERSION,
        _ID_KEY: request_id,
        _ERROR_KEY: error.model_dump(**_DUMP_OPTIONS),
    }


# Structured tool output (outputSchema + structuredContent) was introduced in MCP 2025-06-18.
STRUCTURED_OUTPUT_MIN_VERSION = "2025-06-18"


def supports_structured_output(protocol_version: str) -> bool:
    """Return True when the negotiated protocol version supports structured tool output.

    MCP protocol versions are YYYY-MM-DD strings, so lexical comparison equals chronological.
    """
    return protocol_version >= STRUCTURED_OUTPUT_MIN_VERSION


def handle_ping() -> mcp_types.EmptyResult:
    """Handle ping request"""
    return mcp_types.EmptyResult()


def handle_initialize(description: str, requested_version: str | int) -> mcp_types.InitializeResult:
    """Handle initialize request, negotiating the protocol version with the client.

    Echoes the client's requested version when the server supports it, otherwise returns the
    server's latest supported version (per the MCP lifecycle spec).
    """
    negotiated_version: str = mcp_types.SERVER_LATEST_PROTOCOL_VERSION
    if isinstance(requested_version, str) and requested_version in mcp_types.SERVER_SUPPORTED_PROTOCOL_VERSIONS:
        negotiated_version = requested_version

    capabilities = mcp_types.ServerCapabilities(
        tools=mcp_types.ToolsCapability(listChanged=False),
    )

    return mcp_types.InitializeResult(
        protocolVersion=negotiated_version,
        capabilities=capabilities,
        serverInfo=mcp_types.Implementation(name="Dify", version=dify_config.project.version),
        instructions=description,
    )


def negotiate_protocol_version(header_value: str | None, is_initialize: bool) -> str | None:
    """Resolve the negotiated protocol version for an incoming MCP request.

    The version is taken from the MCP-Protocol-Version header on post-initialize requests.
    Returns the version to use for behavior gating, or None when the client sent an explicit
    but unsupported header (the caller should reply with a JSON-RPC INVALID_REQUEST error).
    Initialize requests negotiate via the request body, so they always receive
    DEFAULT_NEGOTIATED_VERSION and their header is never validated or rejected.
    """
    if is_initialize:
        return mcp_types.DEFAULT_NEGOTIATED_VERSION
    # Treat an absent or empty header as "not specified" -> default version.
    if not header_value:
        return mcp_types.DEFAULT_NEGOTIATED_VERSION
    if header_value not in mcp_types.SERVER_SUPPORTED_PROTOCOL_VERSIONS:
        return None
    return header_value
