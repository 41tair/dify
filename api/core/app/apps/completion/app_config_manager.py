from typing import Any, cast

from adapters.app.features.sensitive_word_avoidance import SensitiveWordAvoidanceConfigManager
from core.app.app_config.base_app_config_manager import BaseAppConfigManager
from core.app.app_config.easy_ui_based_app.dataset.manager import DatasetConfigManager
from core.app.app_config.easy_ui_based_app.model_config.manager import ModelConfigManager
from core.app.app_config.easy_ui_based_app.prompt_template.manager import PromptTemplateConfigManager
from core.app.app_config.easy_ui_based_app.variables.manager import BasicVariablesConfigManager
from core.app.app_config.entities import EasyUIBasedAppConfig, EasyUIBasedAppModelConfigFrom
from models.model import AnnotationReplyConfig, App, AppMode, AppModelConfig, AppModelConfigDict


class CompletionAppConfig(EasyUIBasedAppConfig):
    """
    Completion App Config Entity.
    """

    pass


class CompletionAppConfigManager(BaseAppConfigManager):
    @classmethod
    def get_app_config(
        cls,
        app_model: App,
        app_model_config: AppModelConfig,
        override_config_dict: AppModelConfigDict | None = None,
        *,
        annotation_reply: AnnotationReplyConfig | None,
    ) -> CompletionAppConfig:
        """
        Convert app model config to completion app config
        :param app_model: app model
        :param app_model_config: app model config
        :param override_config_dict: app model config dict
        :return:
        """
        if override_config_dict:
            config_from = EasyUIBasedAppModelConfigFrom.ARGS
        else:
            config_from = EasyUIBasedAppModelConfigFrom.APP_LATEST_CONFIG

        if config_from != EasyUIBasedAppModelConfigFrom.ARGS:
            if annotation_reply is None:
                raise ValueError("Annotation reply config is required")
            app_model_config_dict = app_model_config.to_dict(annotation_reply=annotation_reply)
            config_dict = app_model_config_dict.copy()
        else:
            if not override_config_dict:
                raise Exception("override_config_dict is required when config_from is ARGS")
            config_dict = override_config_dict

        return cls.get_app_config_from_dict(
            tenant_id=app_model.tenant_id,
            app_id=app_model.id,
            app_model_config_id=app_model_config.id,
            app_mode=AppMode.value_of(app_model.mode),
            config_dict=config_dict,
            config_from=config_from,
        )

    @classmethod
    def get_app_config_from_dict(
        cls,
        *,
        tenant_id: str,
        app_id: str,
        app_model_config_id: str,
        app_mode: AppMode,
        config_dict: AppModelConfigDict,
        config_from: EasyUIBasedAppModelConfigFrom,
    ) -> CompletionAppConfig:
        """Convert materialized configuration without requiring ORM records."""
        app_config = CompletionAppConfig(
            tenant_id=tenant_id,
            app_id=app_id,
            app_mode=app_mode,
            app_model_config_from=config_from,
            app_model_config_id=app_model_config_id,
            app_model_config_dict=cast(dict[str, Any], config_dict),
            model=ModelConfigManager.convert(config=config_dict),
            prompt_template=PromptTemplateConfigManager.convert(config=config_dict),
            sensitive_word_avoidance=SensitiveWordAvoidanceConfigManager.convert(config=config_dict),
            dataset=DatasetConfigManager.convert(config=config_dict),
            additional_features=cls.convert_features(config_dict, app_mode),
        )

        app_config.variables, app_config.external_data_variables = BasicVariablesConfigManager.convert(
            config=config_dict
        )

        return app_config
