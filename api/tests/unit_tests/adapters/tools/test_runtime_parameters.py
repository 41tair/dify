from types import SimpleNamespace
from unittest.mock import patch

import pytest

from adapters.tools.runtime_parameters import convert_tool_parameters
from graphon.runtime import VariablePool
from runtime_contracts.tools.parameters import ToolParameter


def test_convert_tool_parameters_type_agent_and_workflow_branches() -> None:
    file_param = ToolParameter.get_simple_instance(
        name="file",
        llm_description="file",
        typ=ToolParameter.ToolParameterType.FILE,
        required=True,
    )
    file_param.form = ToolParameter.ToolParameterForm.FORM

    with pytest.raises(ValueError, match="file type parameter file not supported in agent"):
        convert_tool_parameters(
            parameters=[file_param],
            variable_pool=None,
            tool_configurations={"file": "x"},
            typ="agent",
        )

    text_param = ToolParameter.get_simple_instance(
        name="text",
        llm_description="text",
        typ=ToolParameter.ToolParameterType.STRING,
        required=False,
    )
    text_param.form = ToolParameter.ToolParameterForm.FORM
    plain = convert_tool_parameters(
        parameters=[text_param],
        variable_pool=None,
        tool_configurations={"text": "hello"},
        typ="workflow",
    )
    assert plain == {"text": "hello"}

    variable_pool = VariablePool()
    variable_pool.add(["sys", "query"], "from-variable")

    with patch(
        "adapters.tools.runtime_parameters.convert_template", return_value=SimpleNamespace(text="from-template")
    ):
        mixed = convert_tool_parameters(
            parameters=[text_param],
            variable_pool=variable_pool,
            tool_configurations={"text": {"type": "mixed", "value": "Hello {{name}}"}},
            typ="workflow",
        )
    assert mixed == {"text": "from-template"}

    variable = convert_tool_parameters(
        parameters=[text_param],
        variable_pool=variable_pool,
        tool_configurations={"text": {"type": "variable", "value": ["sys", "query"]}},
        typ="workflow",
    )
    assert variable == {"text": "from-variable"}


def test_convert_tool_parameters_type_constant_branch() -> None:
    text_param = ToolParameter.get_simple_instance(
        name="text",
        llm_description="text",
        typ=ToolParameter.ToolParameterType.STRING,
        required=False,
    )
    text_param.form = ToolParameter.ToolParameterForm.FORM
    variable_pool = VariablePool()

    constant = convert_tool_parameters(
        parameters=[text_param],
        variable_pool=variable_pool,
        tool_configurations={"text": {"type": "constant", "value": "fixed"}},
        typ="workflow",
    )

    assert constant == {"text": "fixed"}


def test_convert_tool_parameters_type_model_selector_from_legacy_top_level_config() -> None:
    model_param = ToolParameter.get_simple_instance(
        name="vision_llm_model",
        llm_description="vision model",
        typ=ToolParameter.ToolParameterType.MODEL_SELECTOR,
        required=True,
    )
    model_param.form = ToolParameter.ToolParameterForm.FORM
    variable_pool = VariablePool()

    runtime_parameters = convert_tool_parameters(
        parameters=[model_param],
        variable_pool=variable_pool,
        tool_configurations={
            "vision_llm_model": {
                "type": "constant",
                "value": "",
                "provider": "langgenius/tongyi/tongyi",
                "model": "qwen3-vl-plus",
                "model_type": "llm",
                "mode": "chat",
            }
        },
        typ="workflow",
    )

    assert runtime_parameters == {
        "vision_llm_model": {
            "provider": "langgenius/tongyi/tongyi",
            "model": "qwen3-vl-plus",
            "model_type": "llm",
            "mode": "chat",
        }
    }


def test_convert_tool_parameters_type_model_selector_from_constant_value_config() -> None:
    model_param = ToolParameter.get_simple_instance(
        name="tts_model",
        llm_description="tts model",
        typ=ToolParameter.ToolParameterType.MODEL_SELECTOR,
        required=True,
    )
    model_param.form = ToolParameter.ToolParameterForm.FORM
    variable_pool = VariablePool()

    runtime_parameters = convert_tool_parameters(
        parameters=[model_param],
        variable_pool=variable_pool,
        tool_configurations={
            "tts_model": {
                "type": "constant",
                "value": {
                    "provider": "langgenius/tongyi/tongyi",
                    "model": "qwen3-tts-flash",
                    "model_type": "tts",
                    "language": "Chinese",
                    "voice": "Cherry",
                },
            }
        },
        typ="workflow",
    )

    assert runtime_parameters == {
        "tts_model": {
            "provider": "langgenius/tongyi/tongyi",
            "model": "qwen3-tts-flash",
            "model_type": "tts",
            "language": "Chinese",
            "voice": "Cherry",
        }
    }
