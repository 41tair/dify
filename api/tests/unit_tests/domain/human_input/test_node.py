"""
Human Input node contracts.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue, TypeAdapter, ValidationError

from domain.human_input.delivery import (
    DeliveryChannelConfig,
    EmailDeliveryConfig,
    EmailDeliveryMethod,
    EmailRecipients,
    WebAppDeliveryMethod,
    _WebAppDeliveryConfig,
)
from domain.human_input.enums import (
    ButtonStyle,
    FormInputType,
    TimeoutUnit,
    ValueSourceType,
)
from domain.human_input.errors import ExtensionsNotSetErrorValueError
from domain.human_input.node import (
    FileInputConfig,
    FormDefinition,
    HumanInputNodeData,
    HumanInputNodeDataFull,
    ParagraphInputConfig,
    SelectInputConfig,
    StringSource,
    UserActionConfig,
)
from graphon.file import FileType


def test_human_input_node_contracts_accept_legacy_json_payload() -> None:
    payload: dict[str, JsonValue] = {
        "form_content": "Please confirm",
        "inputs": [
            {
                "type": "paragraph",
                "output_variable_name": "name",
                "default": {
                    "type": "constant",
                    "selector": [],
                    "value": "Alice",
                },
            },
            {
                "type": "select",
                "output_variable_name": "decision",
                "option_source": {
                    "type": "constant",
                    "selector": [],
                    "value": ["approve", "reject"],
                },
            },
        ],
        "user_actions": [
            {
                "id": "approve",
                "title": "Approve",
                "button_style": "primary",
            }
        ],
        "rendered_content": "Please confirm",
        "expiration_time": "2024-01-01T00:00:00Z",
        "default_values": {"name": "Alice"},
        "node_title": "Human Input",
        "display_in_ui": True,
    }

    restored = TypeAdapter(FormDefinition).validate_json(json.dumps(payload))

    assert isinstance(restored.inputs[0], ParagraphInputConfig)
    assert isinstance(restored.inputs[1], SelectInputConfig)
    assert restored.inputs[0].default is not None
    assert restored.inputs[0].default.type == ValueSourceType.CONSTANT
    assert restored.inputs[0].default.value == "Alice"
    assert restored.inputs[1].option_source.type == ValueSourceType.CONSTANT
    assert restored.inputs[1].option_source.value == ["approve", "reject"]
    assert restored.user_actions == [UserActionConfig(id="approve", title="Approve", button_style=ButtonStyle.PRIMARY)]


def test_form_definition_dump_keeps_public_json_shape() -> None:
    definition = FormDefinition(
        form_content="Please confirm",
        inputs=[ParagraphInputConfig(type=FormInputType.PARAGRAPH, output_variable_name="name")],
        user_actions=[UserActionConfig(id="approve", title="Approve")],
        rendered_content="rendered",
        expiration_time=datetime(2024, 1, 1, tzinfo=UTC),
        default_values={"name": "Alice"},
        node_title="Ask Name",
        display_in_ui=True,
    )

    payload = definition.model_dump(mode="json")

    assert payload["expiration_time"] == "2024-01-01T00:00:00Z"
    assert payload["user_actions"][0]["id"] == "approve"
    assert payload["inputs"][0]["type"] == "paragraph"


def test_custom_file_input_requires_extensions() -> None:
    with pytest.raises(ExtensionsNotSetErrorValueError):
        FileInputConfig(
            output_variable_name="attachment",
            allowed_file_types=[FileType.CUSTOM],
            allowed_file_extensions=[],
        )


class TestParagraphInputConfig:
    """Test ParagraphInputConfig entity."""

    def test_paragraph_input_with_constant_default(self) -> None:
        """Test paragraph input with constant default value."""
        default = StringSource(type=ValueSourceType.CONSTANT, value="Enter your response here...")

        form_input = ParagraphInputConfig(output_variable_name="user_input", default=default)

        assert form_input.type == FormInputType.PARAGRAPH
        assert form_input.output_variable_name == "user_input"
        assert form_input.default is not None
        assert form_input.default.type == ValueSourceType.CONSTANT
        assert form_input.default.value == "Enter your response here..."

    def test_paragraph_input_with_variable_default(self) -> None:
        """Test paragraph input with variable default value."""
        default = StringSource(type=ValueSourceType.VARIABLE, selector=["node_123", "output_var"])

        form_input = ParagraphInputConfig(output_variable_name="user_input", default=default)

        assert form_input.default is not None
        assert form_input.default.type == ValueSourceType.VARIABLE
        assert form_input.default.selector == ["node_123", "output_var"]

    def test_form_input_without_default(self) -> None:
        """Test form input without default value."""
        form_input = ParagraphInputConfig(output_variable_name="description")

        assert form_input.type == FormInputType.PARAGRAPH
        assert form_input.output_variable_name == "description"
        assert form_input.default is None


class TestUserAction:
    """Test UserActionConfig entity."""

    def test_user_action_creation(self) -> None:
        """Test user action creation."""
        action = UserActionConfig(id="approve", title="Approve", button_style=ButtonStyle.PRIMARY)

        assert action.id == "approve"
        assert action.title == "Approve"
        assert action.button_style == ButtonStyle.PRIMARY

    def test_user_action_default_button_style(self) -> None:
        """Test user action with default button style."""
        action = UserActionConfig(id="cancel", title="Cancel")

        assert action.button_style == ButtonStyle.DEFAULT

    def test_user_action_length_boundaries(self) -> None:
        """Test user action id and title length boundaries."""
        action = UserActionConfig(id="a" * 20, title="b" * 100)

        assert action.id == "a" * 20
        assert action.title == "b" * 100

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("id", "a" * 21),
            ("title", "b" * 101),
        ],
    )
    def test_user_action_length_limits(self, field_name: str, value: str) -> None:
        """User action fields should enforce max length."""
        data = {"id": "approve", "title": "Approve"}
        data[field_name] = value

        with pytest.raises(ValidationError) as exc_info:
            UserActionConfig.model_validate(data)

        errors = exc_info.value.errors()
        assert any(error["loc"] == (field_name,) and error["type"] == "string_too_long" for error in errors)


class TestHumanInputNodeData:
    """Test HumanInputNodeData entity."""

    def test_valid_node_data_creation(self) -> None:
        """Test creating valid human input node data."""
        delivery_methods: list[DeliveryChannelConfig] = [
            WebAppDeliveryMethod(enabled=True, config=_WebAppDeliveryConfig())
        ]

        inputs = [
            ParagraphInputConfig(
                output_variable_name="content",
                default=StringSource(type=ValueSourceType.CONSTANT, value="Enter content..."),
            )
        ]

        user_actions = [UserActionConfig(id="submit", title="Submit", button_style=ButtonStyle.PRIMARY)]

        node_data = HumanInputNodeDataFull(
            title="Human Input Test",
            desc="Test node description",
            delivery_methods=delivery_methods,
            form_content="# Test Form\n\nPlease provide input:\n\n{{#$output.content#}}",
            inputs=inputs,
            user_actions=user_actions,
            timeout=24,
            timeout_unit=TimeoutUnit.HOUR,
        )

        assert node_data.title == "Human Input Test"
        assert node_data.desc == "Test node description"
        assert len(node_data.delivery_methods) == 1
        assert node_data.form_content.startswith("# Test Form")
        assert len(node_data.inputs) == 1
        assert len(node_data.user_actions) == 1
        assert node_data.timeout == 24
        assert node_data.timeout_unit == TimeoutUnit.HOUR

    def test_node_data_with_multiple_delivery_methods(self) -> None:
        """Test node data with multiple delivery methods."""
        delivery_methods: list[DeliveryChannelConfig] = [
            WebAppDeliveryMethod(enabled=True, config=_WebAppDeliveryConfig()),
            EmailDeliveryMethod(
                enabled=False,  # Disabled method should be fine
                config=EmailDeliveryConfig(
                    subject="Hi there", body="", recipients=EmailRecipients(include_bound_group=True)
                ),
            ),
        ]

        node_data = HumanInputNodeDataFull(
            title="Test Node", delivery_methods=delivery_methods, timeout=1, timeout_unit=TimeoutUnit.DAY
        )

        assert len(node_data.delivery_methods) == 2
        assert node_data.timeout == 1
        assert node_data.timeout_unit == TimeoutUnit.DAY

    def test_node_data_defaults(self) -> None:
        """Test node data with default values."""
        node_data = HumanInputNodeData(title="Test Node")

        assert node_data.title == "Test Node"
        assert node_data.desc is None
        assert node_data.model_dump().get("delivery_methods") is None
        assert node_data.form_content == ""
        assert node_data.inputs == []
        assert node_data.user_actions == []
        assert node_data.timeout == 36
        assert node_data.timeout_unit == TimeoutUnit.HOUR

    def test_duplicate_input_output_variable_name_raises_validation_error(self) -> None:
        """Duplicate form input output_variable_name should raise validation error."""
        duplicate_inputs = [
            ParagraphInputConfig(output_variable_name="content"),
            ParagraphInputConfig(output_variable_name="content"),
        ]

        with pytest.raises(ValidationError, match="duplicated output_variable_name 'content'"):
            HumanInputNodeData(title="Test Node", inputs=duplicate_inputs)

    def test_duplicate_user_action_ids_raise_validation_error(self) -> None:
        """Duplicate user action ids should raise validation error."""
        duplicate_actions = [
            UserActionConfig(id="submit", title="Submit"),
            UserActionConfig(id="submit", title="Submit Again"),
        ]

        with pytest.raises(ValidationError, match="duplicated user action id 'submit'"):
            HumanInputNodeData(title="Test Node", user_actions=duplicate_actions)

    def test_extract_outputs_field_names(self) -> None:
        content = r"""This is titile {{#start.title#}}

        A content is required:

        {{#$output.content#}}

        A ending is required:

        {{#$output.ending#}}
        """

        node_data = HumanInputNodeData(title="Human Input", form_content=content)
        field_names = node_data.outputs_field_names()
        assert field_names == ["content", "ending"]


class TestValidation:
    """Test validation scenarios."""

    def test_invalid_form_input_type(self) -> None:
        """Test validation with invalid form input type."""
        with pytest.raises(ValidationError):
            ParagraphInputConfig.model_validate(
                {
                    "type": "invalid-type",
                    "output_variable_name": "test",
                }
            )

    def test_invalid_button_style(self) -> None:
        """Test validation with invalid button style."""
        with pytest.raises(ValidationError):
            UserActionConfig(
                id="test",
                title="Test",
                button_style="invalid-style",  # Invalid style
            )

    def test_invalid_timeout_unit(self) -> None:
        """Test validation with invalid timeout unit."""
        with pytest.raises(ValidationError):
            HumanInputNodeData(
                title="Test",
                timeout_unit="invalid-unit",  # Invalid unit
            )
