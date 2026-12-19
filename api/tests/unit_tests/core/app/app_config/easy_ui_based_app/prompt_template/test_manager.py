from collections.abc import Mapping
from typing import cast

import pytest

from core.app.app_config.easy_ui_based_app.prompt_template.manager import (
    PromptTemplateConfigManager,
)
from core.app.app_config.entities import PromptTemplateEntity
from graphon.model_runtime.entities.message_entities import PromptMessageRole
from models.model import AppModelConfigDict


def _app_model_config(config: Mapping[str, object]) -> AppModelConfigDict:
    """App model configs are JSON loaded from the database; these tests build partial ones."""
    return cast(AppModelConfigDict, config)


class TestPromptTemplateConfigManagerConvert:
    def test_convert_missing_prompt_type_raises(self) -> None:
        with pytest.raises(ValueError, match="prompt_type is required"):
            PromptTemplateConfigManager.convert(_app_model_config({}))

    def test_convert_simple_prompt(self) -> None:
        config = {"prompt_type": "simple", "pre_prompt": "hello"}

        result = PromptTemplateConfigManager.convert(_app_model_config(config))

        assert result == PromptTemplateEntity(
            prompt_type=PromptTemplateEntity.PromptType.SIMPLE, simple_prompt_template="hello"
        )

    def test_convert_advanced_chat_valid(self) -> None:
        config = {
            "prompt_type": "advanced",
            "chat_prompt_config": {"prompt": [{"text": "hi", "role": "user"}]},
        }

        result = PromptTemplateConfigManager.convert(_app_model_config(config))

        assert result.prompt_type == PromptTemplateEntity.PromptType.ADVANCED
        assert result.advanced_chat_prompt_template is not None
        assert len(result.advanced_chat_prompt_template.messages) == 1
        message = result.advanced_chat_prompt_template.messages[0]
        assert message.text == "hi"
        assert message.role == PromptMessageRole.USER

    @pytest.mark.parametrize(
        "message",
        [
            {"text": 123, "role": "user"},
            {"text": "hi", "role": 123},
        ],
    )
    def test_convert_advanced_invalid_message_fields(self, message: dict[str, object]) -> None:
        config = {
            "prompt_type": "advanced",
            "chat_prompt_config": {"prompt": [message]},
        }

        with pytest.raises(ValueError, match="(?:message role must be a string|message text must be a string)"):
            PromptTemplateConfigManager.convert(_app_model_config(config))

    def test_convert_advanced_completion_with_roles(self) -> None:
        config = {
            "prompt_type": "advanced",
            "completion_prompt_config": {
                "prompt": {"text": "complete"},
                "conversation_histories_role": {
                    "user_prefix": "U",
                    "assistant_prefix": "A",
                },
            },
        }

        result = PromptTemplateConfigManager.convert(_app_model_config(config))

        assert result.prompt_type == PromptTemplateEntity.PromptType.ADVANCED
        assert result.advanced_completion_prompt_template is not None
        assert result.advanced_completion_prompt_template.prompt == "complete"
        assert result.advanced_completion_prompt_template.role_prefix is not None
        assert result.advanced_completion_prompt_template.role_prefix.user == "U"
        assert result.advanced_completion_prompt_template.role_prefix.assistant == "A"


# -----------------------------
# validate_and_set_defaults
# -----------------------------
