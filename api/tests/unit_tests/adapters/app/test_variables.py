import pytest
from pytest_mock import MockerFixture

from adapters.app.variables import InputVariablesValidator
from graphon.variables.input_entities import VariableEntityType
from models.model import UserInputFormItem


class TestValidateVariablesAndSetDefaults:
    def test_validate_sets_empty_user_input_form_if_missing(self) -> None:
        config: dict[str, object] = {}

        updated, keys = InputVariablesValidator.validate_variables_and_set_defaults(config)

        assert updated["user_input_form"] == []
        assert "user_input_form" in keys

    def test_validate_user_input_form_not_list_raises(self) -> None:
        config: dict[str, object] = {"user_input_form": "invalid"}

        with pytest.raises(ValueError, match="user_input_form must be a list of objects"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_invalid_key_raises(self) -> None:
        config: dict[str, object] = {"user_input_form": [{"invalid": dict[str, object]()}]}

        with pytest.raises(
            ValueError,
            match="Keys in user_input_form list can only be",
        ):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_empty_form_item_raises(self) -> None:
        config: dict[str, object] = {"user_input_form": [dict[str, object]()]}

        with pytest.raises(ValueError, match="Each item in user_input_form must be a non-empty object"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_missing_label_raises(self) -> None:
        config: dict[str, object] = {"user_input_form": [{VariableEntityType.TEXT_INPUT: {"variable": "name"}}]}

        with pytest.raises(ValueError, match="label is required in user_input_form"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_label_not_string_raises(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [{VariableEntityType.TEXT_INPUT: {"variable": "name", "label": 123}}]
        }

        with pytest.raises(ValueError, match="label in user_input_form must be of string type"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_missing_variable_raises(self) -> None:
        config: dict[str, object] = {"user_input_form": [{VariableEntityType.TEXT_INPUT: {"label": "Name"}}]}

        with pytest.raises(ValueError, match="variable is required in user_input_form"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_variable_not_string_raises(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [{VariableEntityType.TEXT_INPUT: {"label": "Name", "variable": 123}}]
        }

        with pytest.raises(ValueError, match="variable in user_input_form must be of string type"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    @pytest.mark.parametrize(
        "variable_name",
        ["1invalid", "invalid space", "", None],
    )
    def test_validate_variable_invalid_pattern_raises(self, variable_name: str | None) -> None:
        config: dict[str, object] = {
            "user_input_form": [
                {
                    VariableEntityType.TEXT_INPUT: {
                        "label": "Name",
                        "variable": variable_name,
                    }
                }
            ]
        }

        with pytest.raises(
            ValueError,
            match=(
                "(?:variable in user_input_form must be a string, and cannot start "
                "with a number|variable in user_input_form must be of string type)"
            ),
        ):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_required_default_and_type(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [
                {
                    VariableEntityType.TEXT_INPUT: {
                        "label": "Name",
                        "variable": "valid_name",
                    }
                }
            ]
        }

        updated, _ = InputVariablesValidator.validate_variables_and_set_defaults(config)

        assert updated["user_input_form"][0][VariableEntityType.TEXT_INPUT]["required"] is False

    def test_validate_required_not_bool_raises(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [
                {
                    VariableEntityType.TEXT_INPUT: {
                        "label": "Name",
                        "variable": "valid_name",
                        "required": "yes",
                    }
                }
            ]
        }

        with pytest.raises(ValueError, match="required in user_input_form must be of boolean type"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_select_options_default_not_in_options_raises(self) -> None:
        select_item: UserInputFormItem = {
            VariableEntityType.SELECT: {
                "label": "Choice",
                "variable": "choice",
                "options": ["a", "b"],
                "default": "c",
            }
        }

        with pytest.raises(ValueError, match="default value in user_input_form must be in the options list"):
            InputVariablesValidator.validate_variables_and_set_defaults({"user_input_form": [select_item]})

    def test_validate_select_options_not_list_raises(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [
                {
                    VariableEntityType.SELECT: {
                        "label": "Choice",
                        "variable": "choice",
                        "options": "not_list",
                    }
                }
            ]
        }

        with pytest.raises(ValueError, match="options in user_input_form must be a list of strings"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)


class TestValidateExternalDataToolsAndSetDefaults:
    def test_validate_sets_empty_external_data_tools_if_missing(self) -> None:
        config: dict[str, object] = {}

        updated, keys = InputVariablesValidator.validate_external_data_tools_and_set_defaults("tenant", config)

        assert updated["external_data_tools"] == []
        assert "external_data_tools" in keys

    def test_validate_external_data_tools_not_list_raises(self) -> None:
        config: dict[str, object] = {"external_data_tools": "invalid"}

        with pytest.raises(ValueError, match="external_data_tools must be of list type"):
            InputVariablesValidator.validate_external_data_tools_and_set_defaults("tenant", config)

    def test_validate_disabled_tool_skipped(self, mocker: MockerFixture) -> None:
        config: dict[str, object] = {"external_data_tools": [{"enabled": False}]}

        spy = mocker.patch("adapters.app.variables.ExternalDataToolFactory.validate_config")

        updated, _ = InputVariablesValidator.validate_external_data_tools_and_set_defaults("tenant", config)

        spy.assert_not_called()
        assert updated["external_data_tools"][0]["enabled"] is False

    def test_validate_enabled_tool_missing_type_raises(self) -> None:
        config: dict[str, object] = {"external_data_tools": [{"enabled": True, "config": dict[str, object]()}]}

        with pytest.raises(ValueError, match="external_data_tools\\[\\]\\.type is required"):
            InputVariablesValidator.validate_external_data_tools_and_set_defaults("tenant", config)

    def test_validate_enabled_tool_calls_factory(self, mocker: MockerFixture) -> None:
        config: dict[str, object] = {"external_data_tools": [{"enabled": True, "type": "tool", "config": {"a": 1}}]}

        spy = mocker.patch("adapters.app.variables.ExternalDataToolFactory.validate_config")

        InputVariablesValidator.validate_external_data_tools_and_set_defaults("tenant_id", config)

        spy.assert_called_once_with(name="tool", tenant_id="tenant_id", config={"a": 1})


class TestValidateAndSetDefaultsIntegration:
    def test_validate_and_set_defaults_calls_both(self, mocker: MockerFixture) -> None:
        config: dict[str, object] = {}

        spy_var = mocker.patch.object(
            InputVariablesValidator,
            "validate_variables_and_set_defaults",
            return_value=(config, ["user_input_form"]),
        )
        spy_ext = mocker.patch.object(
            InputVariablesValidator,
            "validate_external_data_tools_and_set_defaults",
            return_value=(config, ["external_data_tools"]),
        )

        updated, keys = InputVariablesValidator.validate_and_set_defaults("tenant", config)

        spy_var.assert_called_once()
        spy_ext.assert_called_once()
        assert "user_input_form" in keys
        assert "external_data_tools" in keys
        assert updated == config


class TestInputVariablesValidatorValidateVariables:
    def test_validate_variables_rejects_trailing_newline(self) -> None:
        # re.match with a "$" anchor still matches just before a trailing
        # newline, so "name\n" used to pass validation even though "\n" is
        # not in the allowed character set. fullmatch rejects it.
        config: dict[str, object] = {
            "user_input_form": [
                {"text-input": {"label": "Name", "variable": "name\n"}},
            ]
        }
        with pytest.raises(ValueError, match="cannot start with a number"):
            InputVariablesValidator.validate_variables_and_set_defaults(config)

    def test_validate_variables_accepts_valid_name(self) -> None:
        config: dict[str, object] = {
            "user_input_form": [
                {"text-input": {"label": "Name", "variable": "name"}},
            ]
        }
        validated, keys = InputVariablesValidator.validate_variables_and_set_defaults(config)
        assert keys == ["user_input_form"]
        assert validated["user_input_form"][0]["text-input"]["required"] is False
