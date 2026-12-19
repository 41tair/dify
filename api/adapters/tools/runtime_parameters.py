"""Resolve form values for both Agent and workflow tool runtimes."""

from collections.abc import Mapping
from typing import Any, Literal, cast

from graphon.runtime import VariablePool
from graphon.variables.template_resolution import convert_template
from runtime_contracts.tools.parameters import ToolParameter


def convert_tool_parameters(
    parameters: list[ToolParameter],
    variable_pool: VariablePool | None,
    tool_configurations: Mapping[str, Any],
    typ: Literal["agent", "workflow", "tool"] = "workflow",
    allow_file_parameters: bool = False,
    use_default_for_missing_form_parameters: bool = False,
) -> dict[str, Any]:
    """Resolve form inputs in definition order and reject required files in non-file Agent runtimes."""
    result: dict[str, Any] = {}
    for parameter in parameters:
        if (
            parameter.type
            in {
                ToolParameter.ToolParameterType.SYSTEM_FILES,
                ToolParameter.ToolParameterType.FILE,
                ToolParameter.ToolParameterType.FILES,
            }
            and parameter.required
            and typ == "agent"
            and not allow_file_parameters
        ):
            raise ValueError(f"file type parameter {parameter.name} not supported in agent")
        if parameter.form == ToolParameter.ToolParameterForm.FORM:
            if variable_pool:
                config = tool_configurations.get(parameter.name, {})
                selector = _extract_runtime_selector_value(parameter, config)
                if selector is not None:
                    result[parameter.name] = selector
                elif config and isinstance(config, dict) and config.get("value") is not None:
                    result[parameter.name] = _resolve_input(variable_pool, config)
            else:
                value = tool_configurations.get(parameter.name)
                if not use_default_for_missing_form_parameters or value is not None:
                    result[parameter.name] = parameter.init_frontend_parameter(value)
                elif parameter.default is not None:
                    result[parameter.name] = parameter.init_frontend_parameter(parameter.default)
                elif (
                    parameter.required
                    and parameter.type == ToolParameter.ToolParameterType.SELECT
                    and parameter.options
                ):
                    result[parameter.name] = parameter.init_frontend_parameter(parameter.options[0].value)
    return result


def _resolve_input(pool: VariablePool, config: dict[str, Any]) -> Any:
    """Evaluate a populated tool input or propagate its validation or variable lookup failure."""
    from graphon.nodes.tool.entities import ToolNodeData
    from graphon.nodes.tool.exc import ToolParameterError

    tool_input = ToolNodeData.ToolInput.model_validate(config)
    if tool_input.type == "variable":
        selector = tool_input.value
        if not isinstance(selector, list) or not all(isinstance(part, str) for part in selector):
            raise ToolParameterError("Variable tool input must be a variable selector")
        variable = pool.get(selector)
        if variable is None:
            raise ToolParameterError(f"Variable {tool_input.value} does not exist")
        return variable.value
    if tool_input.type == "constant":
        return tool_input.value
    if tool_input.type == "mixed":
        return convert_template(pool, str(tool_input.value)).text
    raise ToolParameterError(f"Unknown tool input type '{tool_input.type}'")


def _extract_runtime_selector_value(parameter: ToolParameter, config: Any) -> dict[str, Any] | None:
    if parameter.type not in {
        ToolParameter.ToolParameterType.MODEL_SELECTOR,
        ToolParameter.ToolParameterType.APP_SELECTOR,
    }:
        return None
    if not isinstance(config, dict):
        return None

    input_value = config.get("value")
    if isinstance(input_value, dict) and _is_selector_value(parameter, input_value):
        return cast("dict[str, Any]", parameter.init_frontend_parameter(input_value))

    if _is_selector_value(parameter, config):
        selector_value = dict(config)
        selector_value.pop("type", None)
        selector_value.pop("value", None)
        return cast("dict[str, Any]", parameter.init_frontend_parameter(selector_value))

    return None


def _is_selector_value(parameter: ToolParameter, value: Mapping[str, Any]) -> bool:
    if parameter.type == ToolParameter.ToolParameterType.MODEL_SELECTOR:
        return (
            isinstance(value.get("provider"), str)
            and isinstance(value.get("model"), str)
            and isinstance(value.get("model_type"), str)
        )
    if parameter.type == ToolParameter.ToolParameterType.APP_SELECTOR:
        return isinstance(value.get("app_id"), str)
    return False
