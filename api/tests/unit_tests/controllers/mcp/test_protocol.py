import json

import jsonschema
import pytest

from adapters.mcp_generation import extract_answer_from_response, extract_structured_output, process_mapping_response
from controllers.mcp.app_protocol import build_parameter_schema, convert_input_form_to_parameters, handle_list_tools
from controllers.mcp.protocol import handle_initialize, handle_ping, negotiate_protocol_version
from core.app.features.rate_limiting.rate_limit import RateLimit, RateLimitGenerator
from enums.app import AppMode
from graphon.variables.input_entities import VariableEntity, VariableEntityType
from runtime_contracts.mcp import types
from services.app.mcp_runtime import prepare_tool_arguments


class _Slots:
    def __init__(self) -> None:
        self.released: list[str] = []

    def exit(self, request_id: str) -> None:
        self.released.append(request_id)


class TestIndividualHandlers:
    """Test individual handler functions"""

    def test_handle_ping(self) -> None:
        """Test ping handler"""
        result = handle_ping()
        assert isinstance(result, types.EmptyResult)

    def test_handle_initialize_echoes_supported_version(self) -> None:
        """A supported requested version is echoed back unchanged."""
        result = handle_initialize("Test server", "2024-11-05")

        assert isinstance(result, types.InitializeResult)
        assert result.protocolVersion == "2024-11-05"
        assert result.instructions == "Test server"

    def test_handle_initialize_echoes_intermediate_version(self) -> None:
        """The intermediate supported version (2025-03-26) is echoed back."""
        result = handle_initialize("Test server", "2025-03-26")

        assert result.protocolVersion == "2025-03-26"

    def test_handle_initialize_negotiates_latest_for_modern_client(self) -> None:
        """A 2025-06-18 client gets 2025-06-18 back."""
        result = handle_initialize("Test server", "2025-06-18")

        assert result.protocolVersion == "2025-06-18"

    def test_handle_initialize_falls_back_for_unknown_version(self) -> None:
        """An unsupported requested version falls back to the server latest."""
        result = handle_initialize("Test server", "1999-01-01")

        assert result.protocolVersion == types.SERVER_LATEST_PROTOCOL_VERSION
        assert result.protocolVersion == "2025-06-18"

    def test_handle_initialize_non_string_version_falls_back(self) -> None:
        """A malformed (non-string) requested version falls back to the server latest."""
        result = handle_initialize("Test server", 20250618)

        assert result.protocolVersion == types.SERVER_LATEST_PROTOCOL_VERSION

    def test_handle_list_tools(self) -> None:
        """Test list tools handler"""
        app_name = "test_app"
        app_mode = AppMode.CHAT
        description = "Test server"
        parameters_dict: dict[str, str] = {}
        user_input_form: list[VariableEntity] = []

        result = handle_list_tools(app_name, app_mode, user_input_form, description, parameters_dict)

        assert isinstance(result, types.ListToolsResult)
        assert len(result.tools) == 1
        assert result.tools[0].name == "test_app"
        assert result.tools[0].description == "Test server"

    def test_handle_list_tools_adds_structured_output_for_modern_client(self) -> None:
        """Tool advertises outputSchema and title when negotiated >= 2025-06-18."""
        result = handle_list_tools("test_app", AppMode.CHAT, [], "Test server", {}, "2025-06-18")

        tool = result.tools[0]
        assert tool.outputSchema == {"type": "object"}
        assert tool.title == "test_app"

    def test_handle_list_tools_omits_structured_output_for_legacy_client(self) -> None:
        """Tool stays unchanged (no outputSchema/title) for 2024-11-05 clients."""
        result = handle_list_tools("test_app", AppMode.CHAT, [], "Test server", {}, "2024-11-05")

        tool = result.tools[0]
        assert tool.outputSchema is None
        assert tool.title is None

    def test_handle_list_tools_omits_structured_output_for_intermediate_client(self) -> None:
        """The 2025-03-26 negotiated version is below the structured-output threshold."""
        result = handle_list_tools("test_app", AppMode.CHAT, [], "Test server", {}, "2025-03-26")

        tool = result.tools[0]
        assert tool.outputSchema is None
        assert tool.title is None


class TestUtilityFunctions:
    """Test utility functions"""

    def test_build_parameter_schema_chat_mode(self) -> None:
        """Test building parameter schema for chat mode"""
        app_mode = AppMode.CHAT
        parameters_dict: dict[str, str] = {"name": "Enter your name"}

        user_input_form = [
            VariableEntity(
                type=VariableEntityType.TEXT_INPUT,
                variable="name",
                description="User name",
                label="Name",
                required=True,
            )
        ]

        schema = build_parameter_schema(app_mode, user_input_form, parameters_dict)

        assert schema["type"] == "object"
        assert "query" in schema["properties"]
        assert "name" in schema["properties"]
        assert "query" in schema["required"]
        assert "name" in schema["required"]

    def test_build_parameter_schema_workflow_mode(self) -> None:
        """Test building parameter schema for workflow mode"""
        app_mode = AppMode.WORKFLOW
        parameters_dict: dict[str, str] = {"input_text": "Enter text"}

        user_input_form = [
            VariableEntity(
                type=VariableEntityType.TEXT_INPUT,
                variable="input_text",
                description="Input text",
                label="Input",
                required=True,
            )
        ]

        schema = build_parameter_schema(app_mode, user_input_form, parameters_dict)

        assert schema["type"] == "object"
        assert "query" not in schema["properties"]
        assert "input_text" in schema["properties"]
        assert "input_text" in schema["required"]

    def test_prepare_tool_arguments_chat_mode(self) -> None:
        """Test preparing tool arguments for chat mode"""
        app_mode = AppMode.CHAT

        arguments = {"query": "test question", "name": "John"}

        result = prepare_tool_arguments(app_mode, arguments)

        assert result["query"] == "test question"
        assert result["inputs"]["name"] == "John"
        # Original arguments should not be modified
        assert arguments["query"] == "test question"

    def test_prepare_tool_arguments_workflow_mode(self) -> None:
        """Test preparing tool arguments for workflow mode"""
        app_mode = AppMode.WORKFLOW

        arguments = {"input_text": "test input"}

        result = prepare_tool_arguments(app_mode, arguments)

        assert "inputs" in result
        assert result["inputs"]["input_text"] == "test input"

    def test_prepare_tool_arguments_completion_mode(self) -> None:
        """Test preparing tool arguments for completion mode"""
        app_mode = AppMode.COMPLETION

        arguments = {"name": "John"}

        result = prepare_tool_arguments(app_mode, arguments)

        assert result["query"] == ""
        assert result["inputs"]["name"] == "John"

    def test_extract_answer_from_mapping_response_chat(self) -> None:
        """Test extracting answer from mapping response for chat mode"""
        app_mode = AppMode.CHAT

        response = {"answer": "test answer", "other": "data"}

        result = extract_answer_from_response(app_mode, response)

        assert result == "test answer"

    def test_extract_answer_from_mapping_response_workflow(self) -> None:
        """Test extracting answer from mapping response for workflow mode"""
        app_mode = AppMode.WORKFLOW

        response = {"data": {"outputs": {"result": "test result"}}}

        result = extract_answer_from_response(app_mode, response)

        expected = json.dumps({"result": "test result"}, ensure_ascii=False)
        assert result == expected

    def test_extract_answer_from_streaming_response(self) -> None:
        """Test extracting answer from streaming response"""
        app_mode = AppMode.AGENT_CHAT

        events = [
            'data: {"event": "agent_message", "answer": "thinking..."}',
            'data: {"event": "agent_message", "answer": "more thinking"}',
            'data: {"event": "other", "content": "ignore this"}',
            "not data format",
        ]

        slots = _Slots()
        response = RateLimitGenerator(slots, iter(events), "stream")
        assert extract_answer_from_response(app_mode, response) == "thinking...more thinking"
        assert slots.released == ["stream"]

    def test_stream_closes_on_consumer_failure(self) -> None:
        """An invalid answer must not strand an agent slot while the source still has data."""
        slots = _Slots()
        events = ['data: {"event":"agent_message","answer":null}', "more"]
        response = RateLimitGenerator(slots, iter(events), "stream")
        with pytest.raises(TypeError):
            extract_answer_from_response(AppMode.AGENT_CHAT, response)
        assert slots.released == ["stream"]

    def test_extract_structured_output_workflow(self) -> None:
        """Workflow mode exposes the raw outputs mapping as structured content."""
        app_mode = AppMode.WORKFLOW

        response = {"data": {"outputs": {"result": "test result"}}}

        assert extract_structured_output(app_mode, response, "ignored") == {"result": "test result"}

    def test_extract_structured_output_chat(self) -> None:
        """Chat mode wraps the answer string under an 'answer' key."""
        app_mode = AppMode.CHAT

        assert extract_structured_output(app_mode, {"answer": "hi"}, "hi") == {"answer": "hi"}

    def test_extract_structured_output_workflow_missing_outputs(self) -> None:
        """Missing or malformed outputs fall back to None."""
        app_mode = AppMode.WORKFLOW

        assert extract_structured_output(app_mode, {"data": {}}, "ignored") is None

    def test_extract_structured_output_workflow_non_mapping_response(self) -> None:
        """A non-mapping workflow response yields no structured output."""
        app_mode = AppMode.WORKFLOW

        assert extract_structured_output(app_mode, None, "ignored") is None

    def test_extract_structured_output_workflow_non_mapping_data(self) -> None:
        """A non-mapping 'data' entry yields no structured output."""
        app_mode = AppMode.WORKFLOW

        assert extract_structured_output(app_mode, {"data": "not a mapping"}, "ignored") is None

    def test_extract_structured_output_workflow_non_mapping_outputs(self) -> None:
        """A non-mapping 'outputs' entry yields no structured output."""
        app_mode = AppMode.WORKFLOW

        assert extract_structured_output(app_mode, {"data": {"outputs": ["not", "a", "mapping"]}}, "ignored") is None

    @pytest.mark.parametrize("mode", [AppMode.ADVANCED_CHAT, AppMode.AGENT_CHAT, AppMode.COMPLETION])
    def test_extract_structured_output_other_answer_modes(self, mode: AppMode) -> None:
        """Every chat-style mode wraps the answer string under an 'answer' key."""
        app_mode = mode

        assert extract_structured_output(app_mode, {"answer": "hi"}, "hi") == {"answer": "hi"}

    def test_extract_structured_output_unknown_mode(self) -> None:
        """Modes outside the MCP surface produce no structured output."""
        app_mode = AppMode.CHANNEL

        assert extract_structured_output(app_mode, {"answer": "hi"}, "hi") is None

    def test_process_mapping_response_invalid_mode(self) -> None:
        """Test processing mapping response with invalid app mode"""
        app_mode = AppMode.CHANNEL
        response = {"answer": "test"}

        with pytest.raises(ValueError, match="Invalid app mode"):
            process_mapping_response(app_mode, response)

    def test_convert_input_form_to_parameters(self) -> None:
        """Test converting input form to parameters"""
        user_input_form = [
            VariableEntity(
                type=VariableEntityType.TEXT_INPUT,
                variable="name",
                description="User name",
                label="Name",
                required=True,
            ),
            VariableEntity(
                type=VariableEntityType.SELECT,
                variable="category",
                description="Category",
                label="Category",
                required=False,
                options=["A", "B", "C"],
            ),
            VariableEntity(
                type=VariableEntityType.NUMBER,
                variable="count",
                description="Count",
                label="Count",
                required=True,
            ),
            VariableEntity(
                type=VariableEntityType.FILE,
                variable="upload",
                description="File upload",
                label="Upload",
                required=False,
            ),
            VariableEntity(
                type=VariableEntityType.CHECKBOX,
                variable="enabled",
                description="Enable flag",
                label="Enabled",
                required=False,
            ),
            VariableEntity(
                type=VariableEntityType.JSON_OBJECT,
                variable="config",
                description="Config object",
                label="Config",
                required=True,
            ),
            VariableEntity(
                type=VariableEntityType.JSON_OBJECT,
                variable="schema_config",
                description="Config with schema",
                label="Schema Config",
                required=False,
                json_schema={
                    "properties": {
                        "host": {"type": "string"},
                        "port": {"type": "number"},
                    },
                    "required": ["host"],
                    "additionalProperties": False,
                },
            ),
        ]

        parameters_dict: dict[str, str] = {
            "name": "Enter your name",
            "category": "Select category",
            "count": "Enter count",
            "enabled": "Enable flag",
            "config": "Config object",
            "schema_config": "Config with schema",
        }

        parameters, required = convert_input_form_to_parameters(user_input_form, parameters_dict)

        # Check parameters
        assert "name" in parameters
        assert parameters["name"]["type"] == "string"
        assert parameters["name"]["description"] == "Enter your name"

        assert "category" in parameters
        assert parameters["category"]["type"] == "string"
        assert parameters["category"]["enum"] == ["A", "B", "C"]

        assert "count" in parameters
        assert parameters["count"]["type"] == "number"

        # FILE type is skipped entirely via `continue` — key should not exist
        assert "upload" not in parameters

        # CHECKBOX maps to boolean
        assert parameters["enabled"]["type"] == "boolean"

        # JSON_OBJECT without json_schema maps to object
        assert parameters["config"]["type"] == "object"
        assert "properties" not in parameters["config"]

        # JSON_OBJECT with json_schema forwards schema keys
        assert parameters["schema_config"]["type"] == "object"
        assert parameters["schema_config"]["properties"] == {
            "host": {"type": "string"},
            "port": {"type": "number"},
        }
        assert parameters["schema_config"]["required"] == ["host"]
        assert parameters["schema_config"]["additionalProperties"] is False

        # Check required fields
        assert "name" in required
        assert "count" in required
        assert "config" in required
        assert "category" not in required

    def test_convert_input_form_to_parameters_jsonschema_validation_ok(self) -> None:
        """Generated schema with all supported types should be valid JSON Schema."""
        user_input_form = [
            VariableEntity(
                type=VariableEntityType.NUMBER,
                variable="count",
                description="Count",
                label="Count",
                required=True,
            ),
            VariableEntity(
                type=VariableEntityType.TEXT_INPUT,
                variable="name",
                description="User name",
                label="Name",
                required=False,
            ),
            VariableEntity(
                type=VariableEntityType.CHECKBOX,
                variable="enabled",
                description="Toggle",
                label="Enabled",
                required=False,
            ),
            VariableEntity(
                type=VariableEntityType.JSON_OBJECT,
                variable="metadata",
                description="Metadata",
                label="Metadata",
                required=False,
            ),
        ]

        parameters_dict = {
            "count": "Enter count",
            "name": "Enter your name",
            "enabled": "Toggle flag",
            "metadata": "Metadata object",
        }

        parameters, required = convert_input_form_to_parameters(user_input_form, parameters_dict)

        # Build a complete JSON Schema
        schema = {
            "type": "object",
            "properties": parameters,
            "required": required,
        }

        # 1) The schema itself must be valid
        jsonschema.Draft202012Validator.check_schema(schema)

        # 2) Validate instances with all types
        jsonschema.validate(instance={"count": float("3.14"), "name": "alice"}, schema=schema)
        jsonschema.validate(
            instance={"count": 2, "enabled": True, "metadata": {"key": "val"}},
            schema=schema,
        )


class TestNegotiateProtocolVersion:
    """Test the MCP-Protocol-Version header resolver."""

    def test_initialize_ignores_header(self) -> None:
        """Initialize negotiates via the request body, so its header is ignored."""
        assert negotiate_protocol_version("anything", True) == types.DEFAULT_NEGOTIATED_VERSION

    def test_absent_header_defaults(self) -> None:
        """An absent header defaults to 2025-03-26 per the spec back-compat rule."""
        assert negotiate_protocol_version(None, False) == types.DEFAULT_NEGOTIATED_VERSION

    def test_empty_header_treated_as_absent(self) -> None:
        """An empty header value is treated as absent and defaults to 2025-03-26."""
        assert negotiate_protocol_version("", False) == types.DEFAULT_NEGOTIATED_VERSION

    def test_supported_header_passes_through(self) -> None:
        """All supported header values are used as the negotiated version."""
        assert negotiate_protocol_version("2025-06-18", False) == "2025-06-18"
        assert negotiate_protocol_version("2025-03-26", False) == "2025-03-26"
        assert negotiate_protocol_version("2024-11-05", False) == "2024-11-05"

    def test_unsupported_header_returns_none(self) -> None:
        """An explicit but unsupported header signals an error (None)."""
        assert negotiate_protocol_version("1999-01-01", False) is None
