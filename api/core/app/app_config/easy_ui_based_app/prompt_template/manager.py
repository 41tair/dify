from typing import Any

from core.app.app_config.entities import (
    AdvancedChatMessageEntity,
    AdvancedChatPromptTemplateEntity,
    AdvancedCompletionPromptTemplateEntity,
    PromptTemplateEntity,
)
from graphon.model_runtime.entities.message_entities import PromptMessageRole
from models.model import AppModelConfigDict


class PromptTemplateConfigManager:
    @classmethod
    def convert(cls, config: AppModelConfigDict) -> PromptTemplateEntity:
        if not config.get("prompt_type"):
            raise ValueError("prompt_type is required")

        prompt_type = PromptTemplateEntity.PromptType.value_of(config["prompt_type"])
        if prompt_type == PromptTemplateEntity.PromptType.SIMPLE:
            simple_prompt_template = config.get("pre_prompt", "")
            return PromptTemplateEntity(prompt_type=prompt_type, simple_prompt_template=simple_prompt_template)
        else:
            advanced_chat_prompt_template = None
            chat_prompt_config = config.get("chat_prompt_config", {})
            if chat_prompt_config:
                chat_prompt_messages = []
                for message in chat_prompt_config.get("prompt", []):
                    text = message.get("text")
                    if not isinstance(text, str):
                        raise ValueError("message text must be a string")
                    role = message.get("role")
                    if not isinstance(role, str):
                        raise ValueError("message role must be a string")
                    chat_prompt_messages.append(
                        AdvancedChatMessageEntity(text=text, role=PromptMessageRole.value_of(role))
                    )

                advanced_chat_prompt_template = AdvancedChatPromptTemplateEntity(messages=chat_prompt_messages)

            advanced_completion_prompt_template = None
            completion_prompt_config = config.get("completion_prompt_config", {})
            if completion_prompt_config:
                completion_prompt_template_params: dict[str, Any] = {
                    "prompt": completion_prompt_config["prompt"]["text"],
                }

                conv_role = completion_prompt_config.get("conversation_histories_role")
                if conv_role:
                    completion_prompt_template_params["role_prefix"] = {
                        "user": conv_role["user_prefix"],
                        "assistant": conv_role["assistant_prefix"],
                    }

                advanced_completion_prompt_template = AdvancedCompletionPromptTemplateEntity(
                    **completion_prompt_template_params
                )

            return PromptTemplateEntity(
                prompt_type=prompt_type,
                advanced_chat_prompt_template=advanced_chat_prompt_template,
                advanced_completion_prompt_template=advanced_completion_prompt_template,
            )
