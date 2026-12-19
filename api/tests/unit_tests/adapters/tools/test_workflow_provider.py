"""Build workflow tool schemas directly from the version pinned by a workspace."""

import json
from dataclasses import replace

import pytest

from adapters.tools.workflow_provider import WorkflowToolProviderController
from enums.tool import ToolProviderType
from runtime_contracts.tools.parameters import ToolParameter
from services.tools.workflow_contracts import WorkflowDefinition, WorkflowProviderRecord


def _record(
    variables: list[dict[str, object]], parameters: list[str], *, file_upload: bool = False
) -> WorkflowProviderRecord:
    outputs = [
        {"variable": name, "value_type": "string", "value_selector": ["n1", name]}
        for name in ("answer", "json", "text", "files")
    ]
    graph = {
        "nodes": [{"data": {"type": "start", "variables": variables}}, {"data": {"type": "end", "outputs": outputs}}]
    }
    return WorkflowProviderRecord(
        id="tool",
        tenant_id="workspace",
        app_id="app",
        name="workflow_tool",
        label="Tool",
        icon="{}",
        description="Test",
        parameter_configuration=json.dumps(
            [{"name": name, "form": "form", "description": name} for name in parameters]
        ),
        privacy_policy="",
        version="v1",
        author="Author",
        labels=(),
        app_exists=True,
        current_version="v2",
        pinned=WorkflowDefinition("w1", "app", graph, {"file_upload": {"enabled": file_upload}}),
    )


def test_build_pinned_definition_with_select_and_system_files() -> None:
    record = _record(
        [{"variable": "country", "label": "Country", "type": "select", "required": True, "options": ["US", "IN"]}],
        ["country", "files"],
        file_upload=True,
    )
    controller = WorkflowToolProviderController.from_record(record)
    assert controller.provider_type == ToolProviderType.WORKFLOW
    assert controller.get_tools("foreign") == []
    assert controller.get_tool("other") is None
    tool = controller.get_tool("workflow_tool")
    assert tool is not None
    assert controller.get_tools("workspace") == [tool]
    assert tool.entity.output_schema["properties"] == {"answer": {"type": "string", "description": ""}}
    country, files = tool.entity.parameters
    assert country.type == ToolParameter.ToolParameterType.SELECT
    assert [option.value for option in country.options or []] == ["US", "IN"]
    assert files.type == ToolParameter.ToolParameterType.SYSTEM_FILES


@pytest.mark.parametrize("kind", ["file", "file-list"])
def test_file_parameter_defaults(kind: str) -> None:
    item = {"id": "file-1", "base64Url": ""}
    default = item if kind == "file" else [item]
    record = _record(
        [{"variable": "upload", "label": "Upload", "type": kind, "required": False, "default": default}], ["upload"]
    )
    tool = WorkflowToolProviderController.from_record(record).get_tools("workspace")[0]
    assert tool.entity.parameters[0].default == default


def test_reject_stale_provider_or_unmatched_input() -> None:
    record = _record([], ["missing"])
    with pytest.raises(ValueError, match="app not found"):
        WorkflowToolProviderController.from_record(replace(record, app_exists=False))
    with pytest.raises(ValueError, match="workflow not found"):
        WorkflowToolProviderController.from_record(replace(record, pinned=None))
    with pytest.raises(ValueError, match="variable not found"):
        WorkflowToolProviderController.from_record(record)
