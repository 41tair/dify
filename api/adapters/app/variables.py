import re
from typing import Any

from core.external_data_tool.factory import ExternalDataToolFactory
from graphon.variables.input_entities import VariableEntityType

_ALLOWED_VARIABLE_ENTITY_TYPE = frozenset(
    [
        VariableEntityType.TEXT_INPUT,
        VariableEntityType.SELECT,
        VariableEntityType.PARAGRAPH,
        VariableEntityType.NUMBER,
        VariableEntityType.EXTERNAL_DATA_TOOL,
        VariableEntityType.CHECKBOX,
    ]
)


class InputVariablesValidator:
    @classmethod
    def validate_and_set_defaults(cls, tenant_id: str, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for user input form

        :param tenant_id: workspace id
        :param config: app model config args
        """
        related_config_keys = []
        config, current_related_config_keys = cls.validate_variables_and_set_defaults(config)
        related_config_keys.extend(current_related_config_keys)

        config, current_related_config_keys = cls.validate_external_data_tools_and_set_defaults(tenant_id, config)
        related_config_keys.extend(current_related_config_keys)

        return config, related_config_keys

    @classmethod
    def validate_variables_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for user input form

        :param config: app model config args
        """
        if not config.get("user_input_form"):
            config["user_input_form"] = []

        if not isinstance(config["user_input_form"], list):
            raise ValueError("user_input_form must be a list of objects")

        variables = []
        for item in config["user_input_form"]:
            if not item:
                raise ValueError("Each item in user_input_form must be a non-empty object")
            key = list(item.keys())[0]
            # if key not in {"text-input", "select", "paragraph", "number", "external_data_tool"}:
            if key not in {
                VariableEntityType.TEXT_INPUT,
                VariableEntityType.SELECT,
                VariableEntityType.PARAGRAPH,
                VariableEntityType.NUMBER,
                VariableEntityType.EXTERNAL_DATA_TOOL,
                VariableEntityType.CHECKBOX,
            }:
                allowed_keys = ", ".join(i.value for i in _ALLOWED_VARIABLE_ENTITY_TYPE)
                raise ValueError(f"Keys in user_input_form list can only be {allowed_keys}")

            form_item = item[key]
            if "label" not in form_item:
                raise ValueError("label is required in user_input_form")

            if not isinstance(form_item["label"], str):
                raise ValueError("label in user_input_form must be of string type")

            if "variable" not in form_item:
                raise ValueError("variable is required in user_input_form")

            if not isinstance(form_item["variable"], str):
                raise ValueError("variable in user_input_form must be of string type")

            pattern = re.compile(r"^(?!\d)[\u4e00-\u9fa5A-Za-z0-9_\U0001F300-\U0001F64F\U0001F680-\U0001F6FF]{1,100}$")
            if pattern.fullmatch(form_item["variable"]) is None:
                raise ValueError("variable in user_input_form must be a string, and cannot start with a number")

            variables.append(form_item["variable"])

            if "required" not in form_item or not form_item["required"]:
                form_item["required"] = False

            if not isinstance(form_item["required"], bool):
                raise ValueError("required in user_input_form must be of boolean type")

            if key == "select":
                if "options" not in form_item or not form_item["options"]:
                    form_item["options"] = []

                if not isinstance(form_item["options"], list):
                    raise ValueError("options in user_input_form must be a list of strings")

                if "default" in form_item and form_item["default"] and form_item["default"] not in form_item["options"]:
                    raise ValueError("default value in user_input_form must be in the options list")

        return config, ["user_input_form"]

    @classmethod
    def validate_external_data_tools_and_set_defaults(
        cls, tenant_id: str, config: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for external data fetch feature

        :param tenant_id: workspace id
        :param config: app model config args
        """
        if not config.get("external_data_tools"):
            config["external_data_tools"] = []

        if not isinstance(config["external_data_tools"], list):
            raise ValueError("external_data_tools must be of list type")

        for tool in config["external_data_tools"]:
            if "enabled" not in tool or not tool["enabled"]:
                tool["enabled"] = False

            if tool["enabled"]:
                if "type" not in tool or not tool["type"]:
                    raise ValueError("external_data_tools[].type is required")

                typ = tool["type"]
                config = tool["config"]
                ExternalDataToolFactory.validate_config(name=typ, tenant_id=tenant_id, config=config)

        return config, ["external_data_tools"]
