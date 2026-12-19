import pytest

from core.app.app_config.entities import TextToSpeechEntity
from core.app.app_config.features.opening_statement.manager import OpeningStatementConfigManager
from core.app.app_config.features.retrieval_resource.manager import RetrievalResourceConfigManager
from core.app.app_config.features.speech_to_text.manager import SpeechToTextConfigManager
from core.app.app_config.features.text_to_speech.manager import TextToSpeechConfigManager


class TestAdditionalFeatureManagers:
    def test_opening_statement_validate_defaults(self) -> None:
        config, keys = OpeningStatementConfigManager.validate_and_set_defaults({})
        assert config["opening_statement"] == ""
        assert config["suggested_questions"] == []
        assert set(keys) == {"opening_statement", "suggested_questions"}

    def test_opening_statement_validate_types(self) -> None:
        with pytest.raises(ValueError, match="opening_statement must be of string type"):
            OpeningStatementConfigManager.validate_and_set_defaults({"opening_statement": 123})
        with pytest.raises(ValueError, match="suggested_questions must be of list type"):
            OpeningStatementConfigManager.validate_and_set_defaults(
                {"opening_statement": "hi", "suggested_questions": "bad"}
            )
        with pytest.raises(ValueError, match="Elements in suggested_questions list must be of string type"):
            OpeningStatementConfigManager.validate_and_set_defaults(
                {"opening_statement": "hi", "suggested_questions": [1]}
            )

    def test_opening_statement_convert(self) -> None:
        opening, questions = OpeningStatementConfigManager.convert(
            {"opening_statement": "hello", "suggested_questions": ["q1"]}
        )
        assert opening == "hello"
        assert questions == ["q1"]

    def test_retrieval_resource_validate(self) -> None:
        config, keys = RetrievalResourceConfigManager.validate_and_set_defaults({})
        assert config["retriever_resource"]["enabled"] is False
        assert keys == ["retriever_resource"]

        with pytest.raises(ValueError, match="retriever_resource must be of dict type"):
            RetrievalResourceConfigManager.validate_and_set_defaults({"retriever_resource": "bad"})
        with pytest.raises(ValueError, match="enabled in retriever_resource must be of boolean type"):
            RetrievalResourceConfigManager.validate_and_set_defaults({"retriever_resource": {"enabled": "yes"}})

    def test_retrieval_resource_convert(self) -> None:
        assert RetrievalResourceConfigManager.convert({"retriever_resource": {"enabled": True}}) is True
        assert RetrievalResourceConfigManager.convert({"retriever_resource": {"enabled": False}}) is False

    def test_speech_to_text_validate_and_convert(self) -> None:
        config, keys = SpeechToTextConfigManager.validate_and_set_defaults({})
        assert config["speech_to_text"]["enabled"] is False
        assert keys == ["speech_to_text"]

        with pytest.raises(ValueError, match="speech_to_text must be of dict type"):
            SpeechToTextConfigManager.validate_and_set_defaults({"speech_to_text": "bad"})
        with pytest.raises(ValueError, match="enabled in speech_to_text must be of boolean type"):
            SpeechToTextConfigManager.validate_and_set_defaults({"speech_to_text": {"enabled": "yes"}})

        assert SpeechToTextConfigManager.convert({"speech_to_text": {"enabled": True}}) is True
        assert SpeechToTextConfigManager.convert({"speech_to_text": {"enabled": False}}) is False

    def test_text_to_speech_validate_and_convert(self) -> None:
        config, keys = TextToSpeechConfigManager.validate_and_set_defaults({})
        assert config["text_to_speech"]["enabled"] is False
        assert keys == ["text_to_speech"]

        with pytest.raises(ValueError, match="text_to_speech must be of dict type"):
            TextToSpeechConfigManager.validate_and_set_defaults({"text_to_speech": "bad"})
        with pytest.raises(ValueError, match="enabled in text_to_speech must be of boolean type"):
            TextToSpeechConfigManager.validate_and_set_defaults({"text_to_speech": {"enabled": "yes"}})
        for field, value in (("voice", None), ("language", 42), ("autoPlay", "auto"), ("autoPlay", None)):
            with pytest.raises(ValueError, match=f"{field} in text_to_speech"):
                TextToSpeechConfigManager.validate_and_set_defaults(
                    {"text_to_speech": {"enabled": False, field: value}}
                )

        valid, _ = TextToSpeechConfigManager.validate_and_set_defaults(
            {"text_to_speech": {"enabled": True, "voice": "v", "language": "en", "autoPlay": "enabled"}}
        )
        assert valid["text_to_speech"]["autoPlay"] == "enabled"

        result = TextToSpeechConfigManager.convert(
            {"text_to_speech": {"enabled": True, "voice": "v", "language": "en"}}
        )
        assert isinstance(result, TextToSpeechEntity)
        assert result.voice == "v"
        assert result.language == "en"
