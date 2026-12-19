"""Shared presentation configuration for agents, chat, completion and workflow apps."""

from typing import Any

from pydantic import BaseModel


class TextToSpeechEntity(BaseModel):
    """
    Text to speech settings used by the published app.
    """

    enabled: bool
    voice: str | None = None
    language: str | None = None


class OpeningStatementConfigManager:
    @classmethod
    def convert(cls, config: dict[str, Any]) -> tuple[str, list[str]]:
        """
        Convert model config to model config

        :param config: model config args
        """
        # opening statement
        opening_statement = config.get("opening_statement", "")

        # suggested questions
        suggested_questions_list = config.get("suggested_questions", [])

        return opening_statement, suggested_questions_list

    @classmethod
    def validate_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for opening statement feature

        :param config: app model config args
        """
        if not config.get("opening_statement"):
            config["opening_statement"] = ""

        if not isinstance(config["opening_statement"], str):
            raise ValueError("opening_statement must be of string type")

        # suggested_questions
        if not config.get("suggested_questions"):
            config["suggested_questions"] = []

        if not isinstance(config["suggested_questions"], list):
            raise ValueError("suggested_questions must be of list type")

        for question in config["suggested_questions"]:
            if not isinstance(question, str):
                raise ValueError("Elements in suggested_questions list must be of string type")

        return config, ["opening_statement", "suggested_questions"]


class RetrievalResourceConfigManager:
    @classmethod
    def convert(cls, config: dict[str, Any]) -> bool:
        show_retrieve_source = False
        retriever_resource_dict = config.get("retriever_resource")
        if retriever_resource_dict:
            if retriever_resource_dict.get("enabled"):
                show_retrieve_source = True

        return show_retrieve_source

    @classmethod
    def validate_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for retriever resource feature

        :param config: app model config args
        """
        if not config.get("retriever_resource"):
            config["retriever_resource"] = {"enabled": False}

        if not isinstance(config["retriever_resource"], dict):
            raise ValueError("retriever_resource must be of dict type")

        if "enabled" not in config["retriever_resource"] or not config["retriever_resource"]["enabled"]:
            config["retriever_resource"]["enabled"] = False

        if not isinstance(config["retriever_resource"]["enabled"], bool):
            raise ValueError("enabled in retriever_resource must be of boolean type")

        return config, ["retriever_resource"]


class SpeechToTextConfigManager:
    @classmethod
    def convert(cls, config: dict[str, Any]) -> bool:
        """
        Convert model config to model config

        :param config: model config args
        """
        speech_to_text = False
        speech_to_text_dict = config.get("speech_to_text")
        if speech_to_text_dict:
            if speech_to_text_dict.get("enabled"):
                speech_to_text = True

        return speech_to_text

    @classmethod
    def validate_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for speech to text feature

        :param config: app model config args
        """
        if not config.get("speech_to_text"):
            config["speech_to_text"] = {"enabled": False}

        if not isinstance(config["speech_to_text"], dict):
            raise ValueError("speech_to_text must be of dict type")

        if "enabled" not in config["speech_to_text"] or not config["speech_to_text"]["enabled"]:
            config["speech_to_text"]["enabled"] = False

        if not isinstance(config["speech_to_text"]["enabled"], bool):
            raise ValueError("enabled in speech_to_text must be of boolean type")

        return config, ["speech_to_text"]


class TextToSpeechConfigManager:
    @staticmethod
    def validate_optional_fields(config: dict[str, Any]) -> None:
        feature = config.get("text_to_speech")
        if feature is None:
            return
        if not isinstance(feature, dict):
            raise ValueError("text_to_speech must be of dict type")
        for key in ("voice", "language"):
            if key in feature and not isinstance(feature[key], str):
                raise ValueError(f"{key} in text_to_speech must be of string type")
        if "autoPlay" in feature and feature["autoPlay"] not in ("enabled", "disabled"):
            raise ValueError("autoPlay in text_to_speech must be enabled or disabled")

    @classmethod
    def convert(cls, config: dict[str, Any]):
        """
        Convert model config to model config

        :param config: model config args
        """
        text_to_speech = None
        text_to_speech_dict = config.get("text_to_speech")
        if text_to_speech_dict:
            if text_to_speech_dict.get("enabled"):
                text_to_speech = TextToSpeechEntity(
                    enabled=text_to_speech_dict.get("enabled"),
                    voice=text_to_speech_dict.get("voice"),
                    language=text_to_speech_dict.get("language"),
                )

        return text_to_speech

    @classmethod
    def validate_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """
        Validate and set defaults for text to speech feature

        :param config: app model config args
        """
        if not config.get("text_to_speech"):
            config["text_to_speech"] = {"enabled": False, "voice": "", "language": ""}

        if not isinstance(config["text_to_speech"], dict):
            raise ValueError("text_to_speech must be of dict type")

        cls.validate_optional_fields(config)

        if "enabled" not in config["text_to_speech"] or not config["text_to_speech"]["enabled"]:
            config["text_to_speech"]["enabled"] = False
            config["text_to_speech"]["voice"] = ""
            config["text_to_speech"]["language"] = ""

        if not isinstance(config["text_to_speech"]["enabled"], bool):
            raise ValueError("enabled in text_to_speech must be of boolean type")

        return config, ["text_to_speech"]
