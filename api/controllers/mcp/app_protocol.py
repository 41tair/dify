"""App-specific tool schema, request translation and JSON-RPC results."""

import json
import logging
from typing import Any, TypedDict, cast

from controllers.mcp.protocol import (
    McpRequestError,
    failure,
    handle_initialize,
    handle_ping,
    success,
    supports_structured_output,
)
from enums.app import AppMode
from graphon.variables.input_entities import VariableEntity, VariableEntityType
from runtime_contracts.mcp import types as mcp_types
from services.app.mcp_runtime import (
    AppMCPRuntime,
    AppUnavailableError,
    Call,
    ForwardedIdentityError,
    Initialize,
    InvalidFormError,
    InvalidToolCallError,
    MCPIdentity,
    ToolAnswer,
    ToolExecutionError,
)
from services.errors.app import TriggerWorkflowServiceModeUnavailableError

logger = logging.getLogger(__name__)


def _operation(
    message: mcp_types.ClientRequest | mcp_types.ClientNotification, request_id: int | str | None, token: str | None
) -> Initialize | Call | None:
    """Only identified initialize and tool calls may create or invoke an end user."""
    if request_id is not None:
        match message.root:
            case mcp_types.InitializeRequest(params=params):
                return Initialize(f"{params.clientInfo.name}@{params.clientInfo.version}")
            case mcp_types.CallToolRequest(params=params):
                return Call(params.arguments or {}, token)
    return None


def execute_message(
    runtime: AppMCPRuntime,
    identity: MCPIdentity,
    message: mcp_types.ClientRequest | mcp_types.ClientNotification,
    request_id: int | str | None,
    version: str,
    token: str | None,
) -> dict[str, Any] | None:
    """Dispatch one parsed message. None acknowledges a notification. Identity failures stay opaque."""
    try:
        result = runtime.execute(identity, _operation(message, request_id, token))
    except AppUnavailableError as error:
        raise McpRequestError(mcp_types.INVALID_REQUEST, str(error)) from error
    except InvalidFormError as error:
        raise McpRequestError(mcp_types.INVALID_PARAMS, "Invalid user_input_form") from error
    except ForwardedIdentityError as error:
        return failure(request_id, mcp_types.INVALID_REQUEST, str(error))
    except TriggerWorkflowServiceModeUnavailableError as error:
        return failure(request_id, mcp_types.INVALID_REQUEST, str(error), data={"code": error.error_code})
    except InvalidToolCallError as error:
        logger.exception("Invalid params")
        return failure(request_id, mcp_types.INVALID_PARAMS, str(error))
    except ToolExecutionError as error:
        logger.exception("Internal server error")
        return failure(request_id, mcp_types.INTERNAL_ERROR, "Internal server error: " + str(error))

    # Only rendering errors are translated below. Unexpected admission and storage failures
    # must reach the normal HTTP error handler without echoing sensitive exception details.
    try:
        if isinstance(message, mcp_types.ClientNotification):
            if message.root.method != "notifications/initialized":
                raise McpRequestError(mcp_types.INVALID_REQUEST, "Invalid notification method")
            return None
        if request_id is None:
            raise McpRequestError(mcp_types.INVALID_REQUEST, "Request ID is required")
        if isinstance(result, ToolAnswer):
            return success(
                request_id,
                mcp_types.CallToolResult(
                    content=[mcp_types.TextContent(text=result.text, type="text")],
                    structuredContent=result.structured if supports_structured_output(version) else None,
                ),
            )
        app = result.app
        match message.root:
            case mcp_types.InitializeRequest(params=params):
                return success(request_id, handle_initialize(app.description, params.protocolVersion))
            case mcp_types.ListToolsRequest():
                return success(
                    request_id,
                    handle_list_tools(
                        app.name, app.mode, result.inputs, app.description, json.loads(app.parameters), version
                    ),
                )
            case mcp_types.PingRequest():
                return success(request_id, handle_ping())
            case _:
                return failure(
                    request_id, mcp_types.METHOD_NOT_FOUND, f"Method not found: {type(message.root).__name__}"
                )
    except McpRequestError:
        raise
    except ValueError as error:
        logger.exception("Invalid params")
        return failure(request_id, mcp_types.INVALID_PARAMS, str(error))
    except Exception as error:
        logger.exception("Internal server error")
        return failure(request_id, mcp_types.INTERNAL_ERROR, "Internal server error: " + str(error))


class ToolParameterSchemaDict(TypedDict):
    type: str
    properties: dict[str, Any]
    required: list[str]


def handle_list_tools(
    app_name: str,
    app_mode: str,
    user_input_form: list[VariableEntity],
    description: str,
    parameters_dict: dict[str, str],
    protocol_version: str = mcp_types.DEFAULT_NEGOTIATED_VERSION,
) -> mcp_types.ListToolsResult:
    """Handle list tools request"""
    parameter_schema = build_parameter_schema(app_mode, user_input_form, parameters_dict)
    supports_structured = supports_structured_output(protocol_version)

    # For 2025-06-18+ clients, expose an explicit display title and a permissive output
    # schema. Both stay None (and are stripped by exclude_none serialization) for older
    # clients, so their tool definition is unchanged.
    tool = mcp_types.Tool(
        name=app_name,
        title=app_name if supports_structured else None,
        description=description,
        inputSchema=cast(dict[str, Any], parameter_schema),
        outputSchema={"type": "object"} if supports_structured else None,
    )
    return mcp_types.ListToolsResult(tools=[tool])


def build_parameter_schema(
    app_mode: str,
    user_input_form: list[VariableEntity],
    parameters_dict: dict[str, str],
) -> ToolParameterSchemaDict:
    """Build parameter schema for the tool"""
    parameters, required = convert_input_form_to_parameters(user_input_form, parameters_dict)

    if app_mode in {AppMode.COMPLETION, AppMode.WORKFLOW}:
        return {
            "type": "object",
            "properties": parameters,
            "required": required,
        }
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "User Input/Question content"},
            **parameters,
        },
        "required": ["query", *required],
    }


def convert_input_form_to_parameters(
    user_input_form: list[VariableEntity],
    parameters_dict: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Convert user input form to parameter schema"""
    parameters: dict[str, dict[str, Any]] = {}
    required = []

    omitted = {VariableEntityType.FILE, VariableEntityType.FILE_LIST, VariableEntityType.EXTERNAL_DATA_TOOL}
    for item in (entry for entry in user_input_form if entry.type not in omitted):
        parameters[item.variable] = {}
        if item.required:
            required.append(item.variable)
        # if the workflow republished, the parameters not changed
        # we should not raise error here
        description = parameters_dict.get(item.variable, "")
        parameters[item.variable]["description"] = description
        if item.type in (VariableEntityType.TEXT_INPUT, VariableEntityType.PARAGRAPH):
            parameters[item.variable]["type"] = "string"
        elif item.type == VariableEntityType.SELECT:
            parameters[item.variable]["type"] = "string"
            parameters[item.variable]["enum"] = item.options
        elif item.type == VariableEntityType.NUMBER:
            parameters[item.variable]["type"] = "number"
        elif item.type == VariableEntityType.CHECKBOX:
            parameters[item.variable]["type"] = "boolean"
        elif item.type == VariableEntityType.JSON_OBJECT:
            parameters[item.variable]["type"] = "object"
            if item.json_schema:
                for key in ("properties", "required", "additionalProperties"):
                    if key in item.json_schema:
                        parameters[item.variable][key] = item.json_schema[key]
    return parameters, required
