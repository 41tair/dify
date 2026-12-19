"""
Unit tests for ToolProviderApiEntity workflow_app_id field.

This test suite covers:
- ToolProviderApiEntity workflow_app_id field creation and default value
- ToolProviderApiEntity.to_dict() method behavior with workflow_app_id
"""

from enums.tool import ToolProviderType
from runtime_contracts.i18n import I18nObject
from runtime_contracts.tools.api import ToolApiEntity
from runtime_contracts.tools.parameters import ToolParameter
from runtime_contracts.tools.providers import ToolProviderApiEntity


class TestToolProviderApiEntityWorkflowAppId:
    """Test suite for ToolProviderApiEntity workflow_app_id field."""

    def test_workflow_app_id_field_default_none(self) -> None:
        """Test that workflow_app_id defaults to None when not provided."""
        entity = ToolProviderApiEntity(
            id="test_id",
            author="test_author",
            name="test_name",
            description=I18nObject(en_US="Test description"),
            icon="test_icon",
            label=I18nObject(en_US="Test label"),
            type=ToolProviderType.WORKFLOW,
        )

        assert entity.workflow_app_id is None

    def test_to_dict_includes_workflow_app_id_when_workflow_type_and_has_value(self) -> None:
        """Test that to_dict() includes workflow_app_id when type is WORKFLOW and value is set."""
        workflow_app_id = "app_123"
        entity = ToolProviderApiEntity(
            id="test_id",
            author="test_author",
            name="test_name",
            description=I18nObject(en_US="Test description"),
            icon="test_icon",
            label=I18nObject(en_US="Test label"),
            type=ToolProviderType.WORKFLOW,
            workflow_app_id=workflow_app_id,
        )

        result = entity.to_dict()

        assert "workflow_app_id" in result
        assert result["workflow_app_id"] == workflow_app_id

    def test_to_dict_excludes_workflow_app_id_when_workflow_type_and_none(self) -> None:
        """Test that to_dict() excludes workflow_app_id when type is WORKFLOW but value is None."""
        entity = ToolProviderApiEntity(
            id="test_id",
            author="test_author",
            name="test_name",
            description=I18nObject(en_US="Test description"),
            icon="test_icon",
            label=I18nObject(en_US="Test label"),
            type=ToolProviderType.WORKFLOW,
            workflow_app_id=None,
        )

        result = entity.to_dict()

        assert "workflow_app_id" not in result

    def test_to_dict_excludes_workflow_app_id_when_not_workflow_type(self) -> None:
        """Test that to_dict() excludes workflow_app_id when type is not WORKFLOW."""
        workflow_app_id = "app_123"
        entity = ToolProviderApiEntity(
            id="test_id",
            author="test_author",
            name="test_name",
            description=I18nObject(en_US="Test description"),
            icon="test_icon",
            label=I18nObject(en_US="Test label"),
            type=ToolProviderType.BUILT_IN,
            workflow_app_id=workflow_app_id,
        )

        result = entity.to_dict()

        assert "workflow_app_id" not in result

    def test_to_dict_includes_workflow_app_id_for_workflow_type_with_empty_string(self) -> None:
        """Test that to_dict() excludes workflow_app_id when value is empty string (falsy)."""
        entity = ToolProviderApiEntity(
            id="test_id",
            author="test_author",
            name="test_name",
            description=I18nObject(en_US="Test description"),
            icon="test_icon",
            label=I18nObject(en_US="Test label"),
            type=ToolProviderType.WORKFLOW,
            workflow_app_id="",
        )

        result = entity.to_dict()

        assert "workflow_app_id" not in result


def test_provider_response_normalizes_system_files_without_changing_tool_declaration() -> None:
    label = I18nObject(en_US="Upload")
    parameter = ToolParameter(
        name="attachments",
        label=label,
        type=ToolParameter.ToolParameterType.SYSTEM_FILES,
        form=ToolParameter.ToolParameterForm.FORM,
    )
    tool = ToolApiEntity(author="owner", name="upload", label=label, description=label, parameters=[parameter])
    provider = ToolProviderApiEntity(
        id="id",
        author="owner",
        name="provider",
        description=label,
        icon="",
        label=label,
        type=ToolProviderType.API,
        tools=[tool],
    )
    wire_tool = provider.to_dict()["tools"][0]
    assert wire_tool["parameters"][0]["type"] == "files"
    assert wire_tool["label"]["ja_JP"] == "Upload"
    assert parameter.type is ToolParameter.ToolParameterType.SYSTEM_FILES
