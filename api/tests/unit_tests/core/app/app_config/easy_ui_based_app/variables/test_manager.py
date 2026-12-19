from pytest_mock import MockerFixture

from core.app.app_config.easy_ui_based_app.variables.manager import (
    BasicVariablesConfigManager,
)
from graphon.variables.input_entities import VariableEntityType
from models.model import AppModelConfig, AppModelConfigDict


def _default_config() -> AppModelConfigDict:
    """Return an app model config with no variables configured, as the model layer builds it."""
    return AppModelConfig(app_id="app-1", model="{}").to_dict(annotation_reply={"enabled": False})


class TestBasicVariablesConfigManagerConvert:
    def test_convert_config_without_variable_sections(self) -> None:
        config = _default_config()

        variables, external = BasicVariablesConfigManager.convert(config)

        assert variables == []
        assert external == []

    def test_convert_external_data_tools_enabled_and_disabled(self, mocker: MockerFixture) -> None:
        config = _default_config()
        config["external_data_tools"] = [
            {"enabled": False, "variable": "skipped", "type": "none", "config": {}},
            {
                "enabled": True,
                "variable": "ext_var",
                "type": "tool_type",
                "config": {"k": "v"},
            },
        ]

        variables, external = BasicVariablesConfigManager.convert(config)

        assert variables == []
        assert len(external) == 1
        assert external[0].variable == "ext_var"
        assert external[0].type == "tool_type"

    def test_convert_user_input_form_variable_types(self) -> None:
        config = _default_config()
        config["user_input_form"] = [
            {
                VariableEntityType.TEXT_INPUT: {
                    "variable": "name",
                    "label": "Name",
                    "description": "desc",
                    "required": True,
                    "max_length": 50,
                }
            },
            {
                VariableEntityType.SELECT: {
                    "variable": "choice",
                    "label": "Choice",
                    "options": ["a", "b"],
                }
            },
            {
                VariableEntityType.EXTERNAL_DATA_TOOL: {
                    "variable": "ext",
                    "label": "Ext",
                    "type": "tool",
                    "config": {"x": 1},
                }
            },
        ]

        variables, external = BasicVariablesConfigManager.convert(config)

        assert len(variables) == 2
        assert len(external) == 1

    def test_convert_empty_form_item_skipped(self) -> None:
        config = _default_config()
        config["user_input_form"] = [{}]

        variables, external = BasicVariablesConfigManager.convert(config)

        assert variables == []
        assert external == []

    def test_convert_external_data_tool_without_config_skipped(self) -> None:
        config = _default_config()
        config["user_input_form"] = [
            {
                VariableEntityType.EXTERNAL_DATA_TOOL: {
                    "variable": "ext",
                    "label": "Ext",
                    "type": "tool",
                }
            }
        ]

        variables, external = BasicVariablesConfigManager.convert(config)

        assert variables == []
        assert external == []
