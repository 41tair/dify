from typing import cast

from core.app.app_config.entities import ExternalDataVariableEntity
from graphon.variables.input_entities import VariableEntity, VariableEntityType
from models.model import AppModelConfigDict


class BasicVariablesConfigManager:
    @classmethod
    def convert(cls, config: AppModelConfigDict) -> tuple[list[VariableEntity], list[ExternalDataVariableEntity]]:
        """
        Convert model config to model config

        :param config: model config args
        """
        external_data_variables = []
        variable_entities = []

        # old external_data_tools
        external_data_tools = config.get("external_data_tools", [])
        for external_data_tool in external_data_tools:
            if "enabled" not in external_data_tool or not external_data_tool["enabled"]:
                continue

            external_data_variables.append(
                ExternalDataVariableEntity(
                    variable=external_data_tool["variable"],
                    type=external_data_tool["type"],
                    config=external_data_tool["config"],
                )
            )

        # variables and external_data_tools
        for variables in config.get("user_input_form", []):
            if not variables:
                continue
            variable_type = list(variables.keys())[0]
            if variable_type == VariableEntityType.EXTERNAL_DATA_TOOL:
                variable = variables[variable_type]
                if "config" not in variable:
                    continue

                external_data_variables.append(
                    ExternalDataVariableEntity(
                        variable=variable["variable"],
                        type=variable.get("type", ""),
                        config=variable.get("config", {}),
                    )
                )
            elif variable_type in {
                VariableEntityType.TEXT_INPUT,
                VariableEntityType.PARAGRAPH,
                VariableEntityType.NUMBER,
                VariableEntityType.SELECT,
                VariableEntityType.CHECKBOX,
            }:
                variable = variables[variable_type]
                variable_entities.append(
                    VariableEntity(
                        type=cast(VariableEntityType, variable_type),
                        variable=variable["variable"],
                        description=variable.get("description") or "",
                        label=variable["label"],
                        required=variable.get("required", False),
                        max_length=variable.get("max_length"),
                        options=variable.get("options") or [],
                    )
                )

        return variable_entities, external_data_variables
