import pytest

from adapters.human_input_runtime import resolve_variable_select_input_options
from core.workflow.nodes.human_input.entities import SelectInputConfig, StringListSource
from core.workflow.nodes.human_input.enums import ValueSourceType
from graphon.runtime import VariablePool
from graphon.variables import ArrayStringSegment


@pytest.mark.parametrize("child_options", [["approve", "reject"], []])
def test_resolve_variable_select_input_options_uses_runtime_values(child_options: list[str]) -> None:
    variable_pool = VariablePool()
    variable_pool.add(("start", "options"), ArrayStringSegment(value=child_options))
    inputs: list[SelectInputConfig] = [
        SelectInputConfig(
            output_variable_name="decision",
            option_source=StringListSource(
                type=ValueSourceType.VARIABLE,
                selector=["start", "options"],
                value=[],
            ),
        )
    ]

    resolved = resolve_variable_select_input_options(inputs, variable_pool=variable_pool)
    assert isinstance(resolved[0], SelectInputConfig)
    assert resolved[0].option_source.type == ValueSourceType.CONSTANT
    assert resolved[0].option_source.selector == ()
    assert resolved[0].option_source.value == child_options


def test_resolve_variable_select_input_options_keeps_original_when_value_not_string_list() -> None:
    variable_pool = VariablePool()
    variable_pool.add(("start", "options"), [1, 2, 3])
    inputs = [
        SelectInputConfig(
            output_variable_name="decision",
            option_source=StringListSource(
                type=ValueSourceType.VARIABLE,
                selector=["start", "options"],
                value=[],
            ),
        )
    ]

    with pytest.raises(TypeError):
        resolve_variable_select_input_options(inputs, variable_pool=variable_pool)
