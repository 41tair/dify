from typing import Literal

import pytest

from services.app.parameters import AppParameterLimits, get_parameters_from_feature_dict

_LIMITS = AppParameterLimits(
    file_count=99,
    system={
        "image_file_size_limit": 1,
        "video_file_size_limit": 2,
        "audio_file_size_limit": 3,
        "file_size_limit": 4,
        "workflow_file_upload_limit": 5,
    },
)

type _DefaultedFeatureKey = Literal[
    "suggested_questions",
    "suggested_questions_after_answer",
    "speech_to_text",
    "text_to_speech",
    "retriever_resource",
    "annotation_reply",
    "more_like_this",
    "sensitive_word_avoidance",
]


class TestGetParametersFromFeatureDict:
    """Test suite for get_parameters_from_feature_dict"""

    @pytest.mark.parametrize(
        ("features", "enabled"),
        [({}, False), ({"show_thoughts": None}, False), ({"show_thoughts": {"enabled": True}}, True)],
    )
    def test_show_thoughts_parameters(self, features: dict[str, object], enabled: bool) -> None:
        result = get_parameters_from_feature_dict(limits=_LIMITS, features_dict=features, user_input_form=[])

        assert result["show_thoughts"] == {"enabled": enabled}

    @pytest.mark.parametrize(
        ("feature_key", "expected_default"),
        [
            ("suggested_questions", []),
            ("suggested_questions_after_answer", {"enabled": False}),
            ("speech_to_text", {"enabled": False}),
            ("text_to_speech", {"enabled": False}),
            ("retriever_resource", {"enabled": False}),
            ("annotation_reply", {"enabled": False}),
            ("more_like_this", {"enabled": False}),
            (
                "sensitive_word_avoidance",
                {"enabled": False, "type": "", "configs": []},
            ),
        ],
    )
    def test_defaults_when_key_missing(
        self,
        feature_key: _DefaultedFeatureKey,
        expected_default: object,
    ) -> None:
        features = {}
        user_input = []

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=user_input,
        )

        assert result[feature_key] == expected_default

    def test_opening_statement_present(self) -> None:
        features = {"opening_statement": "Hello"}

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=[],
        )

        assert result["opening_statement"] == "Hello"

    def test_opening_statement_missing_returns_none(self) -> None:
        features = {}

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=[],
        )

        assert result["opening_statement"] is None

    def test_all_features_provided(self) -> None:
        features = {
            "opening_statement": "Hi",
            "suggested_questions": ["Q1"],
            "suggested_questions_after_answer": {"enabled": True},
            "speech_to_text": {"enabled": True},
            "text_to_speech": {"enabled": True},
            "retriever_resource": {"enabled": True},
            "annotation_reply": {"enabled": True},
            "more_like_this": {"enabled": True},
            "sensitive_word_avoidance": {
                "enabled": True,
                "type": "strict",
                "configs": ["a"],
            },
            "file_upload": {
                "image": {
                    "enabled": True,
                    "number_limits": 10,
                    "detail": "low",
                    "transfer_methods": ["local_file"],
                }
            },
        }
        user_input = [{"name": "field1"}]

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=user_input,
        )

        result_dict: dict[str, object] = dict(result)
        for key in features:
            assert result_dict[key] == features[key]
        assert result["user_input_form"] == user_input

    def test_file_upload_default_structure(self) -> None:
        features = {}

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=[],
        )

        file_upload = result["file_upload"]
        assert file_upload["image"]["enabled"] is False
        assert file_upload["image"]["number_limits"] == 99
        assert file_upload["image"]["detail"] == "high"
        assert "remote_url" in file_upload["image"]["transfer_methods"]
        assert "local_file" in file_upload["image"]["transfer_methods"]

    def test_response_gets_independent_upload_limits(self) -> None:
        result = get_parameters_from_feature_dict(limits=_LIMITS, features_dict={}, user_input_form=[])
        assert result["system_parameters"] == _LIMITS.system
        assert result["system_parameters"] is not _LIMITS.system

    @pytest.mark.parametrize(
        ("features_dict", "user_input_form"),
        [
            (None, []),
            ([], []),
            ("invalid", []),
        ],
    )
    def test_invalid_features_dict_type_raises(
        self, features_dict: object, user_input_form: list[dict[str, object]]
    ) -> None:
        with pytest.raises(AttributeError):
            get_parameters_from_feature_dict(
                limits=_LIMITS,
                features_dict=features_dict,  # pyrefly: ignore[bad-argument-type]
                user_input_form=user_input_form,
            )

    @pytest.mark.parametrize(
        "user_input_form",
        [None, "invalid", 123],
    )
    def test_user_input_form_invalid_type(self, user_input_form: object) -> None:
        features = {}

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=user_input_form,  # pyrefly: ignore[bad-argument-type]
        )

        assert result["user_input_form"] == user_input_form

    def test_empty_user_input_form(self) -> None:
        features = {}
        user_input = []

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=user_input,
        )

        assert result["user_input_form"] == []

    def test_feature_values_none(self) -> None:
        features: dict[str, object] = {
            "suggested_questions": None,
            "speech_to_text": None,
        }

        result = get_parameters_from_feature_dict(
            limits=_LIMITS,
            features_dict=features,
            user_input_form=[],
        )

        assert result["suggested_questions"] is None
        assert result["speech_to_text"] is None
