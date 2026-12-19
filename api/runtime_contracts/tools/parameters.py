"""Tool declarations share plugin value rules and specialize the supported forms and options."""

from __future__ import annotations

from enum import StrEnum, auto
from typing import Any

from pydantic import BaseModel, Field, model_validator

from runtime_contracts.i18n import I18nObject
from runtime_contracts.plugin.parameters import (
    MCPServerParameterType,
    PluginParameter,
    PluginParameterOption,
    PluginParameterType,
    as_normal_type,
    cast_parameter_value,
    init_frontend_parameter,
)


class ToolParameter(PluginParameter):
    """Tool-specific parameter declaration and invocation-value normalization."""

    class ToolParameterType(StrEnum):
        """
        removes TOOLS_SELECTOR from PluginParameterType
        """

        STRING = PluginParameterType.STRING
        NUMBER = PluginParameterType.NUMBER
        BOOLEAN = PluginParameterType.BOOLEAN
        SELECT = PluginParameterType.SELECT
        SECRET_INPUT = PluginParameterType.SECRET_INPUT
        FILE = PluginParameterType.FILE
        FILES = PluginParameterType.FILES
        CHECKBOX = PluginParameterType.CHECKBOX
        APP_SELECTOR = PluginParameterType.APP_SELECTOR
        MODEL_SELECTOR = PluginParameterType.MODEL_SELECTOR
        ANY = PluginParameterType.ANY
        DYNAMIC_SELECT = PluginParameterType.DYNAMIC_SELECT
        DATE = PluginParameterType.DATE
        DATE_RANGE = PluginParameterType.DATE_RANGE

        # MCP object and array type parameters
        ARRAY = MCPServerParameterType.ARRAY
        OBJECT = MCPServerParameterType.OBJECT

        # deprecated, should not use.
        SYSTEM_FILES = PluginParameterType.SYSTEM_FILES

        def as_normal_type(self):
            return as_normal_type(self)

        def cast_value(self, value: Any):
            return cast_parameter_value(self, value)

    class ToolParameterForm(StrEnum):
        SCHEMA = auto()  # should be set while adding tool
        FORM = auto()  # should be set before invoking tool
        LLM = auto()  # will be set by LLM

    type: ToolParameterType = Field(..., description="The type of the parameter")
    multiple: bool = Field(
        default=False,
        description="Whether the parameter is multiple select, only valid for select or dynamic-select type",
    )
    human_description: I18nObject | None = Field(default=None, description="The description presented to the user")
    form: ToolParameterForm = Field(..., description="The form of the parameter, schema/form/llm")
    llm_description: str | None = None
    # MCP object and array type parameters use this field to store the schema
    input_schema: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_multiple(self) -> ToolParameter:
        supports_multiple = self.type in {
            self.ToolParameterType.SELECT,
            self.ToolParameterType.DYNAMIC_SELECT,
        }
        if self.multiple and not supports_multiple:
            raise ValueError("multiple is only valid for select and dynamic-select parameters")
        if supports_multiple and self.default is not None and (isinstance(self.default, list) != self.multiple):
            raise ValueError("default must be a list exactly when multiple is true")
        return self

    @classmethod
    def get_simple_instance(
        cls,
        name: str,
        llm_description: str,
        typ: ToolParameterType,
        required: bool,
        options: list[str] | None = None,
    ) -> ToolParameter:
        """
        get a simple tool parameter

        :param name: the name of the parameter
        :param llm_description: the description presented to the LLM
        :param typ: the type of the parameter
        :param required: if the parameter is required
        :param options: the options of the parameter
        """
        # convert options to ToolParameterOption
        if options:
            option_objs = [
                PluginParameterOption(value=option, label=I18nObject(en_US=option, zh_Hans=option))
                for option in options
            ]
        else:
            option_objs = []

        return cls(
            name=name,
            label=I18nObject(en_US="", zh_Hans=""),
            placeholder=None,
            human_description=I18nObject(en_US="", zh_Hans=""),
            type=typ,
            form=cls.ToolParameterForm.LLM,
            llm_description=llm_description,
            required=required,
            options=option_objs,
        )

    def init_frontend_parameter(self, value: Any) -> Any:
        """Normalize a value against this tool parameter's full declaration."""
        if not self.multiple:
            return init_frontend_parameter(self, self.type, value)

        parameter_value = self.default if value is None else value
        if parameter_value is None:
            parameter_value = []
        if isinstance(parameter_value, str):
            # Historical workflows and older frontends stored a multiple-select
            # value as a comma-separated string; normalize it before the checks.
            parameter_value = [item.strip() for item in parameter_value.split(",") if item.strip()]
        if not isinstance(parameter_value, list):
            raise ValueError(f"tool parameter {self.name} must be a list when multiple is true")
        if not all(isinstance(item, str) for item in parameter_value):
            raise ValueError(f"tool parameter {self.name} must contain only strings")
        if self.required and not parameter_value:
            raise ValueError(f"tool parameter {self.name} not found in tool config")
        if self.type == self.ToolParameterType.SELECT:
            options = [option.value for option in self.options]
            if any(item not in options for item in parameter_value):
                raise ValueError(f"tool parameter {self.name} value {parameter_value} not in options {options}")
        return parameter_value


class WorkflowToolParameterConfiguration(BaseModel):
    """
    Workflow tool configuration
    """

    name: str = Field(..., description="The name of the parameter")
    description: str = Field(..., description="The description of the parameter")
    form: ToolParameter.ToolParameterForm = Field(..., description="The form of the parameter")
