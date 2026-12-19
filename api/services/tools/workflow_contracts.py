"""Detached workspace tool settings, pinned definitions and management results."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypedDict

from pydantic import BaseModel, Field

from core.tools.entities.api_entities import ToolApiEntity
from core.tools.entities.tool_entities import EmojiIconDict, ToolParameter


class WorkflowToolParameterConfiguration(BaseModel):
    """
    Workflow tool configuration
    """

    name: str = Field(..., description="The name of the parameter")
    description: str = Field(..., description="The description of the parameter")
    form: ToolParameter.ToolParameterForm = Field(..., description="The form of the parameter")


class WorkflowToolMissingError(ValueError):
    """No visible workflow provider matches the workspace and identifier."""


@dataclass(frozen=True, slots=True)
class NewWorkflowTool:
    app_id: str
    user_id: str
    import_id: str = ""


@dataclass(frozen=True, slots=True)
class ExistingWorkflowTool:
    tool_id: str


@dataclass(frozen=True, slots=True)
class WorkflowToolSettings:
    name: str
    label: str
    icon: dict[str, Any]
    description: str
    parameters: list[WorkflowToolParameterConfiguration]
    privacy_policy: str
    labels: list[str] | None


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    """The version captured by the provider, independent of the current publication."""

    id: str
    app_id: str
    graph_dict: Mapping[str, Any]
    features_dict: Mapping[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowProviderRecord:
    """A deleted app, publication, or pinned workflow can leave a stale provider in the workspace."""

    id: str
    tenant_id: str
    app_id: str
    name: str
    label: str
    icon: str
    description: str
    parameter_configuration: str
    privacy_policy: str | None
    version: str
    author: str
    labels: tuple[str, ...]
    app_exists: bool
    current_version: str | None
    pinned: WorkflowDefinition | None

    @property
    def parameter_configurations(self) -> list[WorkflowToolParameterConfiguration]:
        """Decode only the selected provider's configuration."""
        return parse_workflow_parameters(self.parameter_configuration)


def parse_workflow_parameters(raw: str) -> list[WorkflowToolParameterConfiguration]:
    """Validate stored parameters in order for both workflow management and package exports."""
    return [WorkflowToolParameterConfiguration.model_validate(config) for config in json.loads(raw)]


class WorkflowToolDetail(TypedDict):
    name: str
    label: str
    workflow_tool_id: str
    workflow_app_id: str
    icon: EmojiIconDict
    description: str
    parameters: list[dict[str, Any]]
    output_schema: Mapping[str, object]
    tool: ToolApiEntity
    synced: bool
    privacy_policy: str | None
