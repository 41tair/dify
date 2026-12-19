from __future__ import annotations

from collections.abc import Mapping
from typing import override

from adapters.tools.workflow_tool import WorkflowTool
from core.app.apps.workflow.app_config_manager import WorkflowAppConfigManager
from core.tools.__base.tool_provider import ToolProviderController
from core.tools.__base.tool_runtime import ToolRuntime
from core.tools.entities.tool_entities import (
    ToolDescription,
    ToolEntity,
    ToolIdentity,
    ToolProviderEntity,
    ToolProviderIdentity,
)
from enums.app import AppMode
from enums.tool import ToolProviderType
from graphon.variables.input_entities import VariableEntity, VariableEntityType
from runtime_contracts.i18n import I18nObject
from runtime_contracts.plugin.parameters import PluginParameterOption
from runtime_contracts.tools.parameters import ToolParameter
from services.tools.workflow_configuration import WorkflowToolConfigurationUtils
from services.tools.workflow_contracts import WorkflowDefinition, WorkflowProviderRecord

VARIABLE_TO_PARAMETER_TYPE_MAPPING = {
    VariableEntityType.TEXT_INPUT: ToolParameter.ToolParameterType.STRING,
    VariableEntityType.PARAGRAPH: ToolParameter.ToolParameterType.STRING,
    VariableEntityType.SELECT: ToolParameter.ToolParameterType.SELECT,
    VariableEntityType.NUMBER: ToolParameter.ToolParameterType.NUMBER,
    VariableEntityType.CHECKBOX: ToolParameter.ToolParameterType.BOOLEAN,
    VariableEntityType.FILE: ToolParameter.ToolParameterType.FILE,
    VariableEntityType.FILE_LIST: ToolParameter.ToolParameterType.FILES,
    VariableEntityType.JSON_OBJECT: ToolParameter.ToolParameterType.OBJECT,
}


class WorkflowToolProviderController(ToolProviderController[ToolProviderEntity, WorkflowTool | None]):
    provider_id: str
    tools: list[WorkflowTool] | None

    def __init__(self, entity: ToolProviderEntity, provider_id: str):
        super().__init__(entity=entity)
        self.provider_id = provider_id
        self.tools = None

    @classmethod
    def from_record(cls, provider: WorkflowProviderRecord) -> WorkflowToolProviderController:
        """Construct the provider from its pinned version without opening a database session."""
        if not provider.app_exists:
            raise ValueError("app not found")
        if provider.pinned is None:
            raise ValueError("workflow not found")
        controller = cls(
            entity=ToolProviderEntity(
                identity=ToolProviderIdentity(
                    author=provider.author,
                    name=provider.label,
                    label=I18nObject(en_US=provider.label, zh_Hans=provider.label),
                    description=I18nObject(en_US=provider.description, zh_Hans=provider.description),
                    icon=provider.icon,
                ),
                credentials_schema=[],
                plugin_id=None,
            ),
            provider_id=provider.id,
        )
        controller.tools = [cls.build_tool(provider, provider.pinned, author=provider.author)]
        return controller

    @property
    @override
    def provider_type(self) -> ToolProviderType:
        return ToolProviderType.WORKFLOW

    @staticmethod
    def build_tool(db_provider: WorkflowProviderRecord, workflow: WorkflowDefinition, *, author: str) -> WorkflowTool:
        """Build a tool from an already-loaded provider and its pinned definition."""
        # fetch start node
        graph: Mapping = workflow.graph_dict
        features_dict: Mapping = workflow.features_dict
        features = WorkflowAppConfigManager.convert_features(config_dict=features_dict, app_mode=AppMode.WORKFLOW)

        parameters = db_provider.parameter_configurations
        variables = WorkflowToolConfigurationUtils.get_workflow_graph_variables(graph)

        def fetch_workflow_variable(variable_name: str) -> VariableEntity | None:
            return next(filter(lambda x: x.variable == variable_name, variables), None)

        workflow_tool_parameters = []
        for parameter in parameters:
            variable = fetch_workflow_variable(parameter.name)
            if variable:
                parameter_type = None
                options = []
                if variable.type not in VARIABLE_TO_PARAMETER_TYPE_MAPPING:
                    raise ValueError(f"unsupported variable type {variable.type}")
                parameter_type = VARIABLE_TO_PARAMETER_TYPE_MAPPING[variable.type]

                if variable.type == VariableEntityType.SELECT and variable.options:
                    options = [
                        PluginParameterOption(value=option, label=I18nObject(en_US=option, zh_Hans=option))
                        for option in variable.options
                    ]

                workflow_tool_parameters.append(
                    ToolParameter(
                        name=parameter.name,
                        label=I18nObject(en_US=variable.label, zh_Hans=variable.label),
                        human_description=I18nObject(en_US=parameter.description, zh_Hans=parameter.description),
                        type=parameter_type,
                        form=parameter.form,
                        llm_description=parameter.description,
                        required=variable.required,
                        default=variable.default,
                        options=options,
                        placeholder=I18nObject(en_US="", zh_Hans=""),
                    )
                )
            elif features.file_upload:
                workflow_tool_parameters.append(
                    ToolParameter(
                        name=parameter.name,
                        label=I18nObject(en_US=parameter.name, zh_Hans=parameter.name),
                        human_description=I18nObject(en_US=parameter.description, zh_Hans=parameter.description),
                        type=ToolParameter.ToolParameterType.SYSTEM_FILES,
                        llm_description=parameter.description,
                        required=False,
                        form=parameter.form,
                        placeholder=I18nObject(en_US="", zh_Hans=""),
                    )
                )
            else:
                raise ValueError("variable not found")

        # get output schema from workflow
        outputs = WorkflowToolConfigurationUtils.get_workflow_graph_output(graph)

        reserved_keys = {"json", "text", "files"}

        properties = {}
        for output in outputs:
            if output.variable not in reserved_keys:
                properties[output.variable] = {
                    "type": output.value_type,
                    "description": "",
                }
        output_schema = {"type": "object", "properties": properties}

        return WorkflowTool(
            workflow_as_tool_id=db_provider.id,
            entity=ToolEntity(
                identity=ToolIdentity(
                    author=author,
                    name=db_provider.name,
                    label=I18nObject(en_US=db_provider.label, zh_Hans=db_provider.label),
                    provider=db_provider.id,
                    icon=db_provider.icon,
                ),
                description=ToolDescription(
                    human=I18nObject(en_US=db_provider.description, zh_Hans=db_provider.description),
                    llm=db_provider.description,
                ),
                parameters=workflow_tool_parameters,
                output_schema=output_schema,
            ),
            runtime=ToolRuntime(
                tenant_id=db_provider.tenant_id,
            ),
            workflow_app_id=workflow.app_id,
            workflow_id=workflow.id,
            version=db_provider.version,
            workflow_call_depth=0,
            knowledge_retrieval=None,
            label=db_provider.label,
        )

    def get_tools(self, tenant_id: str) -> list[WorkflowTool]:
        """Return this tenant's already materialized tool without a lazy fallback."""
        return [tool for tool in self.tools or [] if tool.runtime.tenant_id == tenant_id]

    @override
    def get_tool(self, tool_name: str) -> WorkflowTool | None:
        """
        get tool by name

        :param tool_name: the name of the tool
        :return: the tool
        """
        if self.tools is None:
            return None

        for tool in self.tools:
            if tool.entity.identity.name == tool_name:
                return tool

        return None
