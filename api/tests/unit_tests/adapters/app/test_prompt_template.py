import pytest

from adapters.app.prompt_template import PromptTemplateValidator
from models.model import AppMode


class TestValidateAndSetDefaults:
    def setup_method(self) -> None:
        self.valid_model = {"mode": "chat"}

    def test_default_prompt_type_set(self) -> None:
        config = {"model": self.valid_model}

        result, keys = PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

        assert result["prompt_type"] == "simple"
        assert isinstance(keys, list)

    def test_invalid_prompt_type_raises(self) -> None:
        config = {"prompt_type": "invalid", "model": self.valid_model}

        with pytest.raises(
            ValueError,
            match=("prompt_type must be in \\[<PromptType\\.SIMPLE: 'simple'>, <PromptType\\.ADVANCED: 'advanced'>\\]"),
        ):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_invalid_chat_prompt_config_type(self) -> None:
        config = {
            "prompt_type": "simple",
            "chat_prompt_config": "invalid",
            "model": self.valid_model,
        }

        with pytest.raises(ValueError, match="chat_prompt_config must be of object type"):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_simple_mode_invalid_pre_prompt_type(self) -> None:
        config = {
            "prompt_type": "simple",
            "pre_prompt": 123,
            "model": self.valid_model,
        }

        with pytest.raises(ValueError, match="pre_prompt must be of string type"):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_advanced_requires_one_config(self) -> None:
        config = {
            "prompt_type": "advanced",
            "chat_prompt_config": dict[str, object](),
            "completion_prompt_config": dict[str, object](),
            "model": {"mode": "chat"},
        }

        with pytest.raises(
            ValueError,
            match=("chat_prompt_config or completion_prompt_config is required when prompt_type is advanced"),
        ):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_advanced_invalid_model_mode(self) -> None:
        config = {
            "prompt_type": "advanced",
            "chat_prompt_config": {"prompt": list[object]()},
            "model": {"mode": "invalid"},
        }

        with pytest.raises(
            ValueError, match="model\\.mode must be in \\['completion', 'chat'\\] when prompt_type is advanced"
        ):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_advanced_chat_prompt_length_exceeds(self) -> None:
        config = {
            "prompt_type": "advanced",
            "chat_prompt_config": {"prompt": [dict[str, object]()] * 11},
            "model": {"mode": "chat"},
        }

        with pytest.raises(ValueError, match="prompt messages must be less than 10"):
            PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

    def test_completion_prefix_defaults_set_when_empty(self) -> None:
        config = {
            "prompt_type": "advanced",
            "completion_prompt_config": {
                "prompt": {"text": "hi"},
                "conversation_histories_role": {
                    "user_prefix": "",
                    "assistant_prefix": "",
                },
            },
            "model": {"mode": "completion"},
        }

        updated, _ = PromptTemplateValidator.validate_and_set_defaults(AppMode.CHAT, config)

        roles = updated["completion_prompt_config"]["conversation_histories_role"]
        assert roles["user_prefix"] == "Human"
        assert roles["assistant_prefix"] == "Assistant"


# -----------------------------
# validate_post_prompt
# -----------------------------


class TestValidatePostPrompt:
    @pytest.mark.parametrize("value", [None, ""])
    def test_post_prompt_defaults(self, value: str | None) -> None:
        config = {"post_prompt": value}
        result = PromptTemplateValidator.validate_post_prompt_and_set_defaults(config)
        assert result["post_prompt"] == ""

    def test_post_prompt_invalid_type(self) -> None:
        config = {"post_prompt": 123}
        with pytest.raises(ValueError, match="post_prompt must be of string type"):
            PromptTemplateValidator.validate_post_prompt_and_set_defaults(config)
