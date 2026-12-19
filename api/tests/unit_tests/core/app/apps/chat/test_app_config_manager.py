import json
from unittest.mock import patch

import pytest

from core.app.app_config.entities import EasyUIBasedAppModelConfigFrom, ModelConfigEntity, PromptTemplateEntity
from core.app.apps.chat.app_config_manager import ChatAppConfigManager
from models.model import (
    AnnotationReplyDisabledConfig,
    App,
    AppMode,
    AppModelConfig,
    AppModelConfigDict,
)
from tests.helpers.unit.model_factories import make_app


def _app() -> App:
    return make_app(name="Chat App", icon_type=None)


def _app_model_config() -> AppModelConfig:
    config = AppModelConfig(app_id="app-1", model=json.dumps({"model": "m"}))
    config.id = "config-1"
    return config


class TestChatAppConfigManager:
    def test_get_app_config_uses_override_dict(self) -> None:
        app_model = _app()
        app_model_config = _app_model_config()
        override: AppModelConfigDict = app_model_config.to_dict(annotation_reply={"enabled": False})
        override["model"] = {"provider": "override", "name": "m", "mode": "chat"}

        model_entity = ModelConfigEntity(provider="p", model="m")
        prompt_entity = PromptTemplateEntity(
            prompt_type=PromptTemplateEntity.PromptType.SIMPLE,
            simple_prompt_template="hi",
        )

        with (
            patch("core.app.apps.chat.app_config_manager.ModelConfigManager.convert", return_value=model_entity),
            patch(
                "core.app.apps.chat.app_config_manager.PromptTemplateConfigManager.convert", return_value=prompt_entity
            ),
            patch(
                "core.app.apps.chat.app_config_manager.SensitiveWordAvoidanceConfigManager.convert",
                return_value=None,
            ),
            patch("core.app.apps.chat.app_config_manager.DatasetConfigManager.convert", return_value=None),
            patch("core.app.apps.chat.app_config_manager.BasicVariablesConfigManager.convert", return_value=([], [])),
        ):
            app_config = ChatAppConfigManager.get_app_config(
                app_model=app_model,
                app_model_config=app_model_config,
                conversation=None,
                override_config_dict=override,
                annotation_reply=None,
            )

        assert app_config.app_model_config_from == EasyUIBasedAppModelConfigFrom.ARGS
        assert app_config.app_model_config_dict == override
        assert app_config.app_mode == AppMode.CHAT

    def test_get_app_config_uses_injected_annotation_reply(self) -> None:
        app_model = _app()
        app_model_config = _app_model_config()
        annotation_reply: AnnotationReplyDisabledConfig = {"enabled": False}

        model_entity = ModelConfigEntity(provider="p", model="m")
        prompt_entity = PromptTemplateEntity(
            prompt_type=PromptTemplateEntity.PromptType.SIMPLE,
            simple_prompt_template="hi",
        )

        with (
            patch.object(app_model_config, "to_dict", wraps=app_model_config.to_dict) as to_dict,
            patch("core.app.apps.chat.app_config_manager.ModelConfigManager.convert", return_value=model_entity),
            patch(
                "core.app.apps.chat.app_config_manager.PromptTemplateConfigManager.convert", return_value=prompt_entity
            ),
            patch(
                "core.app.apps.chat.app_config_manager.SensitiveWordAvoidanceConfigManager.convert",
                return_value=None,
            ),
            patch("core.app.apps.chat.app_config_manager.DatasetConfigManager.convert", return_value=None),
            patch("core.app.apps.chat.app_config_manager.BasicVariablesConfigManager.convert", return_value=([], [])),
        ):
            ChatAppConfigManager.get_app_config(
                app_model=app_model,
                app_model_config=app_model_config,
                annotation_reply=annotation_reply,
            )

        to_dict.assert_called_once_with(annotation_reply=annotation_reply)

    def test_get_app_config_requires_annotation_reply_without_override(self) -> None:
        with pytest.raises(ValueError, match="Annotation reply config is required"):
            ChatAppConfigManager.get_app_config(
                app_model=_app(),
                app_model_config=_app_model_config(),
                annotation_reply=None,
            )
