import pytest

from domain.conversation.suggested_questions import SuggestedQuestionsAfterAnswerConfigManager


def test_suggested_questions_after_answer_validate_and_convert() -> None:
    config, keys = SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults({})
    assert config["suggested_questions_after_answer"]["enabled"] is False
    assert keys == ["suggested_questions_after_answer"]

    with pytest.raises(ValueError, match="suggested_questions_after_answer must be of dict type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": "bad"}
        )
    with pytest.raises(ValueError, match="enabled in suggested_questions_after_answer must be of boolean type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": "yes"}}
        )
    with pytest.raises(ValueError, match="prompt in suggested_questions_after_answer must be of string type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": True, "prompt": 123}}
        )
    with pytest.raises(ValueError, match="prompt in suggested_questions_after_answer must be of string type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": False, "prompt": None}}
        )
    with pytest.raises(ValueError, match="must be less than or equal to 1000 characters"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": True, "prompt": "a" * 1001}}
        )
    with pytest.raises(ValueError, match="model in suggested_questions_after_answer must be of object type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": True, "model": "bad"}}
        )
    with pytest.raises(ValueError, match="name in suggested_questions_after_answer\\.model must be of string type"):
        SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
            {"suggested_questions_after_answer": {"enabled": True, "model": {"provider": "openai"}}}
        )

    validated_config, _ = SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults(
        {
            "suggested_questions_after_answer": {
                "enabled": True,
                "prompt": "custom prompt",
                "model": {
                    "provider": "openai",
                    "name": "gpt-4o-mini",
                    "completion_params": {"max_tokens": 1024},
                },
            }
        }
    )
    assert validated_config["suggested_questions_after_answer"]["prompt"] == "custom prompt"
    assert validated_config["suggested_questions_after_answer"]["model"]["name"] == "gpt-4o-mini"

    assert (
        SuggestedQuestionsAfterAnswerConfigManager.convert({"suggested_questions_after_answer": {"enabled": True}})
        is True
    )
    assert (
        SuggestedQuestionsAfterAnswerConfigManager.convert({"suggested_questions_after_answer": {"enabled": False}})
        is False
    )
