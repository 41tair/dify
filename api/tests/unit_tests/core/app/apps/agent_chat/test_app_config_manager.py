import json

import pytest

from core.app.app_config.entities import EasyUIBasedAppModelConfigFrom
from core.app.apps.agent_chat.app_config_manager import (
    AgentChatAppConfig,
    AgentChatAppConfigManager,
)
from models.enums import ConversationFromSource
from models.model import App, AppMode, AppModelConfig, Conversation


def _app() -> App:
    return App(
        id="app1",
        tenant_id="tenant",
        name="Agent chat app",
        description="",
        mode=AppMode.AGENT_CHAT,
        enable_site=False,
        enable_api=False,
    )


def _config() -> AppModelConfig:
    model = AppModelConfig(app_id="app1")
    config = model.to_dict(annotation_reply={"enabled": False})
    config["model"] = {"provider": "langgenius/openai/openai", "name": "m", "mode": "chat"}
    config["pre_prompt"] = "Help {{name}}."
    config["user_input_form"] = [{"text-input": {"variable": "name", "label": "Name", "required": True}}]
    config["external_data_tools"] = [{"enabled": True, "variable": "weather", "type": "api", "config": {}}]
    config["agent_mode"] = {"enabled": True, "strategy": "function_call", "tools": [], "prompt": None}
    return model.from_model_config_dict(config)


def _conversation() -> Conversation:
    return Conversation(
        id="conv",
        app_id="app1",
        mode=AppMode.AGENT_CHAT,
        name="Conversation",
        _inputs={},
        from_source=ConversationFromSource.CONSOLE,
    )


class TestAgentChatAppConfigManagerGetAppConfig:
    def test_get_app_config_override_config(self) -> None:
        app_model_config = _config()
        override_config = app_model_config.to_dict(annotation_reply={"enabled": False})
        override_config["pre_prompt"] = "Override {{name}}."

        result = AgentChatAppConfigManager.get_app_config(
            app_model=_app(),
            app_model_config=app_model_config,
            conversation=None,
            override_config_dict=override_config,
            annotation_reply=None,
        )

        assert isinstance(result, AgentChatAppConfig)
        assert result.app_model_config_dict == override_config
        assert result.app_model_config_from == EasyUIBasedAppModelConfigFrom.ARGS
        assert result.model.provider == "langgenius/openai/openai"
        assert result.model.model == "m"
        assert result.prompt_template.simple_prompt_template == "Override {{name}}."
        assert app_model_config.pre_prompt == "Help {{name}}."
        assert len(result.variables) == 1
        assert result.variables[0].variable == "name"
        assert result.variables[0].required is True
        assert len(result.external_data_variables) == 1
        assert result.external_data_variables[0].variable == "weather"
        assert result.external_data_variables[0].type == "api"
        assert result.agent is not None
        assert result.agent.strategy.value == "function-calling"

    @pytest.mark.parametrize("tools", [[], [{}]], ids=["no-tools", "legacy-empty-tool"])
    @pytest.mark.parametrize(
        ("conversation", "expected_from"),
        [
            (_conversation(), EasyUIBasedAppModelConfigFrom.CONVERSATION_SPECIFIC_CONFIG),
            (None, EasyUIBasedAppModelConfigFrom.APP_LATEST_CONFIG),
        ],
    )
    def test_get_app_config_stored_config(
        self,
        tools: list[dict[str, object]],
        conversation: Conversation | None,
        expected_from: EasyUIBasedAppModelConfigFrom,
    ) -> None:
        """None selects the latest app config; a conversation selects its supplied config."""
        app_model_config = _config()
        app_model_config.agent_mode = json.dumps({**app_model_config.agent_mode_dict, "tools": tools})
        result = AgentChatAppConfigManager.get_app_config(
            app_model=_app(),
            app_model_config=app_model_config,
            conversation=conversation,
            override_config_dict=None,
            annotation_reply={"enabled": False},
        )

        assert isinstance(result, AgentChatAppConfig)
        assert result.app_model_config_from == expected_from
        assert result.app_model_config_id == app_model_config.id
        assert result.app_model_config_dict == app_model_config.to_dict(annotation_reply={"enabled": False})
        assert result.prompt_template.simple_prompt_template == "Help {{name}}."
        assert result.model.model == "m"
        assert result.agent is not None
        assert result.agent.strategy.value == "function-calling"
        assert result.agent.tools == []

    def test_get_app_config_requires_annotation_reply_without_override(self) -> None:
        with pytest.raises(ValueError, match="Annotation reply config is required"):
            AgentChatAppConfigManager.get_app_config(
                app_model=_app(),
                app_model_config=_config(),
                conversation=None,
                annotation_reply=None,
            )
