from collections.abc import Mapping
from typing import Any

from adapters.app.features.file_upload import FileUploadConfigManager
from adapters.app.features.more_like_this import MoreLikeThisConfigManager
from adapters.app.features.opening_statement import OpeningStatementConfigManager
from adapters.app.features.retrieval_resource import RetrievalResourceConfigManager
from adapters.app.features.speech_to_text import SpeechToTextConfigManager
from adapters.app.features.suggested_questions_after_answer import (
    SuggestedQuestionsAfterAnswerConfigManager,
)
from adapters.app.features.text_to_speech import TextToSpeechConfigManager
from core.app.app_config.entities import AppAdditionalFeatures
from models.model import AppMode


class BaseAppConfigManager:
    @classmethod
    def convert_features(cls, config_dict: Mapping[str, Any], app_mode: AppMode) -> AppAdditionalFeatures:
        """
        Convert app config to app model config

        :param config_dict: app config
        :param app_mode: app mode
        """
        config_dict = dict(config_dict.items())

        additional_features = AppAdditionalFeatures()
        additional_features.show_retrieve_source = RetrievalResourceConfigManager.convert(config=config_dict)

        additional_features.file_upload = FileUploadConfigManager.convert(
            config=config_dict, is_vision=app_mode in {AppMode.CHAT, AppMode.COMPLETION, AppMode.AGENT_CHAT}
        )

        additional_features.opening_statement, additional_features.suggested_questions = (
            OpeningStatementConfigManager.convert(config=config_dict)
        )

        additional_features.suggested_questions_after_answer = SuggestedQuestionsAfterAnswerConfigManager.convert(
            config=config_dict
        )

        additional_features.more_like_this = MoreLikeThisConfigManager.convert(config=config_dict)

        additional_features.speech_to_text = SpeechToTextConfigManager.convert(config=config_dict)

        additional_features.text_to_speech = TextToSpeechConfigManager.convert(config=config_dict)

        return additional_features
