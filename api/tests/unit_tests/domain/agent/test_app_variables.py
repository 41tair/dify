"""Public input forms preserve variable order, required flags and falsey defaults."""

from domain.agent.app_variables import agent_app_variables_to_user_input_form
from models.agent_config_entities import AppVariableConfig


def test_agent_input_form_preserves_defaults_and_normalizes_controls() -> None:
    variables = [
        AppVariableConfig(name="count", type=" Integer ", required=True, default=0),
        AppVariableConfig(name="notify", type="bool", default=False),
        AppVariableConfig(name="notes", type="long_text", default=""),
        AppVariableConfig(name="title", type="unknown"),
    ]

    assert agent_app_variables_to_user_input_form(variables) == [
        {"number": {"label": "count", "variable": "count", "required": True, "default": 0}},
        {"checkbox": {"label": "notify", "variable": "notify", "required": False, "default": False}},
        {"paragraph": {"label": "notes", "variable": "notes", "required": False, "default": ""}},
        {"text-input": {"label": "title", "variable": "title", "required": False}},
    ]
