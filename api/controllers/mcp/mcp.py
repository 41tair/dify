"""App MCP HTTP transport. Resolve identity before Flask touches the request body."""

from typing import Any, Literal

from flask import Response, request
from flask_restx import Resource
from pydantic import BaseModel, Field, RootModel

from controllers.common.access_response import mcp_server_not_found_response
from controllers.common.schema import register_response_schema_models, register_schema_model
from controllers.mcp import mcp_ns
from controllers.mcp.app_protocol import execute_message
from controllers.mcp.protocol import McpRequestError, failure, negotiate_protocol_version, parse_method
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs import helper
from runtime_contracts.mcp import types as mcp_types
from runtime_contracts.mcp.types import FORWARDED_IDENTITY_HEADER
from services.app.mcp_runtime import ServerUnavailableError


class MCPRequestPayload(BaseModel):
    jsonrpc: str = Field(description="JSON-RPC version (should be '2.0')")
    method: str = Field(description="The method to invoke")
    params: dict[str, Any] | None = Field(default=None, description="Parameters for the method")
    id: int | str | None = Field(default=None, description="Request ID for tracking responses")


class MCPJSONRPCErrorResponse(ResponseModel):
    jsonrpc: Literal["2.0"]
    id: int | float | str | None
    error: mcp_types.ErrorData


class MCPJSONRPCResponse(RootModel[mcp_types.JSONRPCResponse | MCPJSONRPCErrorResponse]):
    pass


register_schema_model(mcp_ns, MCPRequestPayload)
register_response_schema_models(mcp_ns, MCPJSONRPCResponse)


@mcp_ns.route("/server/<string:server_code>/mcp")
class MCPAppApi(Resource):
    @mcp_ns.expect(mcp_ns.models[MCPRequestPayload.__name__], validate=False)
    @mcp_ns.doc("handle_mcp_request")
    @mcp_ns.doc(description="Handle Model Context Protocol (MCP) requests for a specific server")
    @mcp_ns.doc(params={"server_code": "Unique identifier for the MCP server"})
    @mcp_ns.response(200, "MCP JSON-RPC response", mcp_ns.models[MCPJSONRPCResponse.__name__])
    @mcp_ns.response(202, "MCP notification accepted")
    @mcp_ns.response(400, "Invalid MCP request or parameters", mcp_ns.models[MCPJSONRPCErrorResponse.__name__])
    @mcp_ns.response(404, "Server or app not found", mcp_ns.models[MCPJSONRPCErrorResponse.__name__])
    def post(self, server_code: str) -> Response:
        """Preflight the code before parsing. Rejected identities receive one bounded opaque response.

        Valid messages use the full body. The runtime rechecks the same binding before any side effects.
        """
        # response-contract:ignore MCP route returns Flask Response from JSON-RPC handler
        runtime = application_services().app_mcp_runtime
        try:
            identity = runtime.servers.identify(server_code)
        except ServerUnavailableError:
            return mcp_server_not_found_response()

        # The 64 KiB limit applies only to opaque identity errors. Read authorized payloads in full.
        args = MCPRequestPayload.model_validate(mcp_ns.payload or {})
        try:
            message = parse_method(args.model_dump(exclude_none=True))
            header = request.headers.get("MCP-Protocol-Version")
            version = negotiate_protocol_version(header, isinstance(message.root, mcp_types.InitializeRequest))
            if version is None:
                if not isinstance(message, mcp_types.ClientNotification):
                    return helper.compact_generate_response(
                        failure(args.id, mcp_types.INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {header}")
                    )
                version = mcp_types.DEFAULT_NEGOTIATED_VERSION
            result = execute_message(
                runtime, identity, message, args.id, version, request.headers.get(FORWARDED_IDENTITY_HEADER)
            )
        except McpRequestError as error:
            if "id" not in args.model_fields_set:
                return Response("", status=202)
            response = helper.compact_generate_response(failure(args.id, error.code, error.message))
            response.status_code = 400
            return response
        except ServerUnavailableError:
            return mcp_server_not_found_response()
        if result is None:
            return Response("", status=202, content_type="application/json")
        return helper.compact_generate_response(result)
