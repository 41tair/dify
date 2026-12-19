from __future__ import annotations

import json
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from inspect import unwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, MagicMock

import pytest
import yaml
from flask import Flask
from flask.testing import FlaskClient
from flask_restx import Resource
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from adapters.app import model_selection as model_config_manager_module
from adapters.app.model_config import validate_model_config
from adapters.tools import agent_runtime
from controllers.console.app import model_config as model_config_module
from controllers.console.app.model_config_payload import AppAgentToolPayload
from core.app.app_config.easy_ui_based_app.dataset.manager import DatasetConfigManager
from events.app_event import app_model_config_was_updated
from extensions.ext_application_services import ApplicationServices
from fields.app_model_config_response import AppModelConfigResponse
from libs.external_api import ExternalApi
from machinery.context import AppRequestContext, RequestContext
from models.model import App, AppMode, AppModelConfig
from models.provider_ids import ModelProviderID
from tests.helpers.unit.model_factories import make_app


def _model_config_payload(**fields: object) -> dict[str, object]:
    return {
        "model": {
            "provider": "langgenius/openai/openai",
            "name": "gpt-4o-mini",
            "completion_params": {},
        },
        **fields,
    }


def _existing_publish_configs() -> list[tuple[str, AppMode, dict[str, object]]]:
    recommended_apps_path = Path(__file__).resolve().parents[5] / "constants" / "recommended_apps.json"
    recommended_apps = json.loads(recommended_apps_path.read_text())["app_details"]
    cases = []
    for app_detail in recommended_apps.values():
        payload = yaml.safe_load(app_detail["export_data"]).get("model_config")
        if payload is not None:
            cases.append((app_detail["name"], AppMode.value_of(app_detail["mode"]), payload))

    # Mirrors the publish body's advanced-prompt, dataset-selection, and feature fields.
    cases.append(
        (
            "configuration-editor-publish",
            AppMode.CHAT,
            _model_config_payload(
                model={
                    "provider": "langgenius/openai/openai",
                    "name": "gpt-4o",
                    "mode": "chat",
                    "completion_params": {"temperature": 0.7},
                },
                pre_prompt="",
                prompt_type="advanced",
                chat_prompt_config={"prompt": [{"role": "system", "text": "hi"}]},
                completion_prompt_config={
                    "prompt": {"text": "completion"},
                    "conversation_histories_role": {"assistant_prefix": "assistant", "user_prefix": "user"},
                },
                user_input_form=[{"text-input": {"label": "Name", "variable": "name", "required": True}}],
                dataset_query_variable="context",
                dataset_configs={
                    "retrieval_model": "multiple",
                    "datasets": {"datasets": [{"dataset": {"enabled": True, "id": "dataset-1"}}]},
                },
                agent_mode={"enabled": True, "max_iteration": 3, "strategy": "function_call", "tools": []},
                external_data_tools=[],
                more_like_this={"enabled": True},
                opening_statement="hello",
                suggested_questions=["how are you?"],
                suggested_questions_after_answer={"enabled": False},
                speech_to_text={"enabled": False},
                text_to_speech={"enabled": False, "voice": "", "language": ""},
                retriever_resource={"enabled": True},
                sensitive_word_avoidance={"enabled": False},
                file_upload={
                    "enabled": True,
                    "image": {
                        "enabled": True,
                        "detail": "high",
                        "number_limits": 2,
                        "transfer_methods": ["local_file"],
                    },
                },
                system_parameters={
                    "audio_file_size_limit": 1,
                    "file_size_limit": 1,
                    "image_file_size_limit": 1,
                    "video_file_size_limit": 1,
                    "workflow_file_upload_limit": 1,
                },
            ),
        )
    )
    return cases


@dataclass
class _ModelConfigHttp:
    client: FlaskClient
    app_model: App
    session: Session
    validate_configuration: MagicMock
    signal: MagicMock


@pytest.fixture
def model_config_http(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, application_service_graph: ApplicationServices
) -> _ModelConfigHttp:
    """Bind real short-session publication to the HTTP parser and record its validation and signal boundaries."""
    app_model = make_app(app_id="app-1", tenant_id="t1", mode=AppMode.CHAT, app_model_config_id="config-0")
    original_config = AppModelConfig(app_id=app_model.id, created_by="u1", updated_by="u1")
    original_config.id = "config-0"
    sqlite_session.add_all([app_model, original_config])
    sqlite_session.commit()
    service = application_service_graph.apps.model_config
    validate_configuration = MagicMock(wraps=service.validate, return_value={"pre_prompt": "Validated prompt"})
    apps = replace(application_service_graph.apps, model_config=replace(service, validate=validate_configuration))
    graph = replace(application_service_graph, apps=apps)
    monkeypatch.setattr(model_config_module, "application_services", lambda: graph)
    signal = MagicMock()
    monkeypatch.setattr(app_model_config_was_updated, "send", signal)

    class ModelConfigHttpResource(Resource):
        def post(self) -> dict[str, str]:
            """Model route admission with a stable identity, exercising real HTTP errors and version persistence."""
            sqlite_session.commit()
            result = unwrap(model_config_module.ModelConfigResource.post)(
                model_config_module.ModelConfigResource(),
                RequestContext("request", None, "u1", "t1"),
                AppRequestContext(tenant_id="t1", app_id=app_model.id),
            )
            sqlite_session.refresh(app_model)
            return result

    http_app = Flask(__name__)
    http_app.config.update(TESTING=True)
    ExternalApi(http_app).add_resource(ModelConfigHttpResource, "/apps/app-1/model-config")
    return _ModelConfigHttp(http_app.test_client(), app_model, sqlite_session, validate_configuration, signal)


@pytest.fixture
def real_model_config_validation(model_config_http: _ModelConfigHttp, monkeypatch: pytest.MonkeyPatch) -> None:
    assembly = MagicMock()
    assembly.model_provider_factory.get_providers.return_value = [SimpleNamespace(provider="langgenius/openai/openai")]
    assembly.provider_manager.get_configurations.return_value.get_models.return_value = [
        SimpleNamespace(model="gpt-4o-mini", model_properties={"mode": "chat"})
    ]
    monkeypatch.setattr(model_config_manager_module, "create_plugin_model_assembly", lambda **_kwargs: assembly)
    monkeypatch.setattr(DatasetConfigManager, "is_dataset_exists", lambda *_args: True)
    monkeypatch.setattr(
        agent_runtime,
        "get_agent_tool_runtime",
        MagicMock(side_effect=ValueError("Tool provider is unavailable in this test")),
    )
    model_config_http.validate_configuration.return_value = DEFAULT


def test_post_preserves_configuration_wire_for_business_validation(model_config_http: _ModelConfigHttp) -> None:
    payload = _model_config_payload(
        model={
            "provider": "langgenius/openai/openai",
            "name": "gpt-4o-mini",
            "mode": "chat",
            "completion_params": {
                "temperature": 0,
                "stop": [],
                "provider_options": {"cache": False, "routing": {"fallback": None}},
            },
        },
        pre_prompt="Answer {{topic}}",
        prompt_type="advanced",
        chat_prompt_config={"prompt": [{"role": "system", "text": "Answer {{topic}}"}]},
        completion_prompt_config={
            "prompt": {"text": "{{topic}}"},
            "conversation_histories_role": {"user_prefix": "Human", "assistant_prefix": "Assistant"},
        },
        user_input_form=[
            {"text-input": {"label": "Topic", "variable": "topic", "required": False, "default": ""}},
            {"select": {"label": "Style", "variable": "style", "options": ["brief", "detailed"], "required": True}},
        ],
        dataset_query_variable="topic",
        dataset_configs={
            "retrieval_model": "multiple",
            "top_k": 3,
            "score_threshold": 0,
            "score_threshold_enabled": False,
            "datasets": {"datasets": [{"dataset": {"id": "dataset-1", "enabled": True}}]},
            "weights": {
                "vector_setting": {
                    "vector_weight": 0.7,
                    "embedding_provider_name": "provider",
                    "embedding_model_name": "model",
                },
                "keyword_setting": {"keyword_weight": 0.3},
            },
        },
        agent_mode={
            "enabled": True,
            "strategy": "function_call",
            "max_iteration": 5,
            "tools": [
                {
                    "provider_id": "provider",
                    "provider_type": "builtin",
                    "tool_name": "search",
                    "tool_parameters": {
                        "query": "{{topic}}",
                        "limit": 0,
                        "filters": {"archived": False, "tags": ["docs", None, {"score": 0.5}]},
                    },
                }
            ],
        },
        file_upload={
            "enabled": True,
            "number_limits": 3,
            "allowed_file_types": ["image", "document"],
            "allowed_file_extensions": [".pdf"],
            "allowed_file_upload_methods": ["local_file", "remote_url"],
            "image": {"enabled": True, "number_limits": 3, "transfer_methods": ["remote_url"]},
        },
        external_data_tools=[
            {
                "enabled": True,
                "type": "api",
                "label": "Context",
                "variable": "context",
                "config": {"api_based_extension_id": "extension-1", "options": {"limit": 0, "enabled": False}},
            }
        ],
        opening_statement="Hello",
        suggested_questions=["What can you do?"],
        suggested_questions_after_answer={"enabled": True},
        more_like_this={"enabled": False},
        speech_to_text={"enabled": True},
        text_to_speech={"enabled": True, "voice": "alloy", "language": "en-US"},
        retriever_resource={"enabled": True},
        sensitive_word_avoidance={
            "enabled": True,
            "type": "keywords",
            "config": {"keywords": "blocked", "inputs_config": {"enabled": True, "preset_response": ""}},
        },
    )

    response = model_config_http.client.post("/apps/app-1/model-config", json=payload)

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"result": "success"}
    model_config_http.validate_configuration.assert_called_once_with(
        tenant_id="t1", config=payload, app_mode=AppMode.CHAT
    )
    stored_config = model_config_http.session.get(AppModelConfig, model_config_http.app_model.app_model_config_id)
    assert stored_config is not None
    assert stored_config.pre_prompt == "Validated prompt"
    assert model_config_http.signal.call_args.kwargs["app_model_config"].id == stored_config.id


@pytest.mark.parametrize(
    "optional_fields",
    [
        {},
        {
            "pre_prompt": "",
            "opening_statement": "",
            "suggested_questions": [],
            "chat_prompt_config": None,
            "completion_prompt_config": None,
            "file_upload": None,
            "dataset_configs": {"score_threshold": 0, "score_threshold_enabled": False},
            "agent_mode": {"enabled": False, "tools": []},
            "speech_to_text": {"enabled": False},
            "text_to_speech": {"enabled": False, "voice": ""},
            "external_data_tools": [],
        },
    ],
    ids=["omitted", "explicit-empty-disabled-and-null"],
)
def test_post_keeps_optional_values_for_domain_defaults(
    model_config_http: _ModelConfigHttp, optional_fields: dict[str, object]
) -> None:
    payload = _model_config_payload(**optional_fields)

    response = model_config_http.client.post("/apps/app-1/model-config", json=payload)

    assert response.status_code == 200, response.get_json()
    assert model_config_http.validate_configuration.call_args.kwargs["config"] == payload


@pytest.mark.parametrize(("case_name", "app_mode", "payload"), _existing_publish_configs())
def test_post_preserves_existing_publish_results(
    model_config_http: _ModelConfigHttp,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    app_mode: AppMode,
    payload: dict[str, object],
) -> None:
    selected_model = payload["model"]
    assert isinstance(selected_model, dict)
    assembly = MagicMock()
    assembly.model_provider_factory.get_providers.return_value = [
        SimpleNamespace(provider=str(ModelProviderID(selected_model["provider"])))
    ]
    assembly.provider_manager.get_configurations.return_value.get_models.return_value = [
        SimpleNamespace(model=selected_model["name"], model_properties={"mode": selected_model.get("mode", "chat")})
    ]
    monkeypatch.setattr(model_config_manager_module, "create_plugin_model_assembly", lambda **_kwargs: assembly)
    monkeypatch.setattr(
        agent_runtime,
        "get_agent_tool_runtime",
        MagicMock(side_effect=ValueError("Tool provider is unavailable in this test")),
    )
    expected_config = validate_model_config(
        tenant_id="t1",
        app_mode=app_mode,
        config=deepcopy(payload),
        session_scope=lambda: nullcontext(model_config_http.session),
    )
    expected_record = AppModelConfig(app_id="app-1", created_by="u1", updated_by="u1").from_model_config_dict(
        expected_config
    )
    assert "system_parameters" not in expected_config
    assert "annotation_reply" not in expected_config
    model_config_http.app_model.mode = app_mode
    model_config_http.validate_configuration.return_value = DEFAULT

    response = model_config_http.client.post("/apps/app-1/model-config", json=payload)

    assert response.status_code == 200, (case_name, response.get_json())
    assert response.get_json() == {"result": "success"}
    stored_config = model_config_http.session.get(AppModelConfig, model_config_http.app_model.app_model_config_id)
    assert stored_config is not None
    assert stored_config.to_dict(annotation_reply={"enabled": False}) == expected_record.to_dict(
        annotation_reply={"enabled": False}
    ), case_name
    assert model_config_http.signal.call_args.kwargs["app_model_config"].id == stored_config.id


@pytest.mark.parametrize("app_mode", [AppMode.CHAT, AppMode.COMPLETION, AppMode.AGENT_CHAT])
@pytest.mark.usefixtures("real_model_config_validation")
@pytest.mark.parametrize(
    ("fields", "stored_path", "expected_value"),
    [
        (
            {
                "chat_prompt_config": {"prompt": [{"text": "Chat", "role": "system"}]},
                "completion_prompt_config": {"prompt": {"text": "Completion"}},
            },
            ("completion_prompt_config", "prompt"),
            {"text": "Completion"},
        ),
        (
            {"text_to_speech": {}, "suggested_questions_after_answer": {}},
            ("text_to_speech",),
            {"enabled": False, "voice": "", "language": ""},
        ),
        (
            {
                "user_input_form": [
                    {
                        "text-input": {
                            "label": "Topic",
                            "variable": "topic",
                            "max_length": None,
                            "json_schema": None,
                            "icon": None,
                            "extension": {"values": [None, False, 0]},
                        }
                    }
                ]
            },
            ("user_input_form",),
            [
                {
                    "text-input": {
                        "label": "Topic",
                        "variable": "topic",
                        "max_length": None,
                        "json_schema": None,
                        "icon": None,
                        "required": False,
                        "extension": {"values": [None, False, 0]},
                    }
                }
            ],
        ),
        (
            {"user_input_form": [{"select": {"label": "Topic", "variable": "topic", "options": None}}]},
            ("user_input_form",),
            [{"select": {"label": "Topic", "variable": "topic", "options": [], "required": False}}],
        ),
        (
            {"dataset_configs": {"datasets": {}}},
            ("dataset_configs", "datasets"),
            {"strategy": "router", "datasets": []},
        ),
        (
            {"file_upload": {"image_config": {"enabled": None}}},
            ("file_upload",),
            {"image_config": {"enabled": None}},
        ),
        (
            {
                "agent_mode": {
                    "strategy": "react",
                    "tools": [
                        {
                            "enabled": None,
                            "provider_type": "builtin",
                            "provider_id": "time",
                            "tool_name": "time",
                            "tool_parameters": {},
                            "credential_id": None,
                            "plugin_unique_identifier": None,
                        }
                    ],
                    "prompt": None,
                }
            },
            ("agent_mode", "tools"),
            [
                {
                    "provider_type": "builtin",
                    "provider_id": "time",
                    "tool_name": "time",
                    "tool_parameters": {},
                    "credential_id": None,
                    "plugin_unique_identifier": None,
                    "enabled": False,
                }
            ],
        ),
    ],
    ids=[
        "completion-prompt-without-role",
        "omitted-feature-options",
        "nullable-input-values-and-json-extensions",
        "select-null-options",
        "empty-dataset-collection",
        "image-config-null-extension",
        "nullable-agent-credentials-and-prompt",
    ],
)
def test_post_persists_readable_configuration_variants(
    model_config_http: _ModelConfigHttp,
    app_mode: AppMode,
    fields: dict[str, object],
    stored_path: tuple[str, ...],
    expected_value: object,
) -> None:
    model_config_http.app_model.mode = app_mode

    response = model_config_http.client.post("/apps/app-1/model-config", json=_model_config_payload(**deepcopy(fields)))

    assert response.status_code == 200, response.get_json()
    stored_config = model_config_http.session.get(AppModelConfig, model_config_http.app_model.app_model_config_id)
    assert stored_config is not None
    wire = stored_config.to_dict(annotation_reply={"enabled": False})
    AppModelConfigResponse.model_validate(
        {
            **wire,
            "created_by": stored_config.created_by,
            "created_at": stored_config.created_at,
            "updated_by": stored_config.updated_by,
            "updated_at": stored_config.updated_at,
        }
    )
    actual: object = wire
    for key in stored_path:
        assert isinstance(actual, dict)
        actual = actual[key]
    assert actual == expected_value


@pytest.mark.parametrize("app_mode", [AppMode.CHAT, AppMode.COMPLETION])
@pytest.mark.parametrize("strategy", ["router", "react"])
@pytest.mark.usefixtures("real_model_config_validation")
def test_post_keeps_legacy_tools_readable_across_planning_strategies(
    model_config_http: _ModelConfigHttp, app_mode: AppMode, strategy: str
) -> None:
    model_config_http.app_model.mode = app_mode
    tools: list[AppAgentToolPayload] = [
        {
            "extension": {"values": [None, False]},
            "dataset": {"id": "00000000-0000-0000-0000-000000000001", "enabled": None},
        },
        {"google_search": {"enabled": None}},
        {"web_reader": {}},
        {"wikipedia": {"enabled": False}},
        {"current_datetime": {"enabled": True}},
        {"sensitive-word-avoidance": {"enabled": False, "words": [], "canned_response": ""}},
    ]

    response = model_config_http.client.post(
        "/apps/app-1/model-config", json=_model_config_payload(agent_mode={"strategy": strategy, "tools": tools})
    )

    assert response.status_code == 200, response.get_json()
    stored_config = model_config_http.session.get(AppModelConfig, model_config_http.app_model.app_model_config_id)
    assert stored_config is not None
    AppModelConfigResponse.model_validate(
        {
            **stored_config.to_dict(annotation_reply={"enabled": False}),
            "created_by": stored_config.created_by,
            "created_at": stored_config.created_at,
            "updated_by": stored_config.updated_by,
            "updated_at": stored_config.updated_at,
        }
    )
    assert stored_config.agent_mode_dict["tools"] == [
        {
            "dataset": {"id": "00000000-0000-0000-0000-000000000001", "enabled": False},
            "extension": {"values": [None, False]},
        },
        {"google_search": {"enabled": False}},
        {"web_reader": {"enabled": False}},
        {"wikipedia": {"enabled": False}},
        {"current_datetime": {"enabled": True}},
        {"sensitive-word-avoidance": {"enabled": False, "words": [], "canned_response": ""}},
    ]


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"model": "gpt-4o-mini"},
        {"model": {"provider": "langgenius/openai/openai", "name": "gpt-4o-mini", "completion_params": []}},
        {"user_input_form": {"text-input": {"variable": "topic"}}},
        {"file_upload": []},
        {"chat_prompt_config": {"prompt": [{"role": "system", "text": {"invalid": "prompt"}}]}},
        {"completion_prompt_config": {"conversation_histories_role": {"user_prefix": []}}},
        {"user_input_form": [{"select": {"label": "Style", "variable": "style", "options": {"brief": True}}}]},
        {"dataset_configs": {"weights": {"vector_setting": {"vector_weight": {"invalid": 0.7}}}}},
        {
            "agent_mode": {
                "tools": [
                    {
                        "provider_id": "provider",
                        "provider_type": "builtin",
                        "tool_name": "search",
                        "tool_parameters": [],
                    }
                ]
            }
        },
        {"file_upload": {"image": {"transfer_methods": "remote_url"}}},
        {"speech_to_text": {"enabled": {"invalid": True}}},
        {"external_data_tools": [{"enabled": True, "type": "api", "config": []}]},
        {"chat_prompt_config": {"prompt": [{"text": "Missing role"}]}},
        {"chat_prompt_config": {"prompt": None}},
        {"completion_prompt_config": {"conversation_histories_role": {"user_prefix": "Human"}}},
        {"text_to_speech": {"voice": None}},
        {"suggested_questions_after_answer": {"model": None}},
        {
            "suggested_questions_after_answer": {
                "model": {"provider": "provider", "name": "model", "completion_params": None}
            }
        },
        {"file_upload": {"allowed_file_types": None}},
        {"user_input_form": [{"text-input": {"label": "Topic", "variable": "topic", "options": None}}]},
        {"dataset_configs": {"datasets": {"datasets": [{"dataset": {"enabled": None}}]}}},
        {"file_upload": {"image": {"enabled": None}}},
        {"dataset_configs": {"datasets": {"strategy": "router"}}},
        {"dataset_configs": {"weights": {"vector_setting": {"vector_weight": 0.7}}}},
        {"dataset_configs": {"metadata_filtering_conditions": {"conditions": [{"comparison_operator": "is"}]}}},
        {"dataset_configs": {"retrieval_model": "unsupported"}},
        {
            "dataset_configs": {
                "metadata_filtering_conditions": {
                    "conditions": [{"name": "topic", "comparison_operator": "unsupported"}]
                }
            }
        },
        {"suggested_questions_after_answer": {"model": {"provider": "p", "name": "m", "mode": "unsupported"}}},
        {"agent_mode": {"tools": [{}]}},
        {"agent_mode": {"tools": [{"enabled": False}]}},
        {"agent_mode": {"tools": [{"provider_type": "builtin", "provider_id": "time", "tool_name": "time"}]}},
        {"agent_mode": {"tools": [{"dataset": None}]}},
    ],
    ids=[
        "model-string",
        "completion-params-list",
        "form-object",
        "file-upload-list",
        "chat-prompt-text-object",
        "completion-prefix-list",
        "form-options-object",
        "dataset-weight-object",
        "agent-tool-parameters-list",
        "image-transfer-methods-string",
        "feature-enabled-object",
        "external-tool-config-list",
        "chat-prompt-role-missing",
        "chat-prompt-null",
        "completion-assistant-prefix-missing",
        "text-to-speech-voice-null",
        "suggested-model-null",
        "suggested-completion-params-null",
        "allowed-file-types-null",
        "text-input-options-null",
        "modern-dataset-enabled-null",
        "legacy-image-enabled-null",
        "dataset-list-missing",
        "retrieval-weights-incomplete",
        "metadata-condition-name-missing",
        "retrieval-mode-unsupported",
        "metadata-comparison-unsupported",
        "suggested-model-mode-unsupported",
        "empty-agent-tool",
        "agent-tool-only-enabled",
        "provider-tool-parameters-missing",
        "legacy-dataset-null",
    ],
)
def test_post_rejects_invalid_wire_before_business_validation(
    model_config_http: _ModelConfigHttp, invalid_fields: dict[str, object]
) -> None:
    response = model_config_http.client.post("/apps/app-1/model-config", json=_model_config_payload(**invalid_fields))

    assert response.status_code == 400, response.get_json()
    assert response.get_json()["code"] == "invalid_param"
    model_config_http.validate_configuration.assert_not_called()
    model_config_http.signal.assert_not_called()
    assert model_config_http.app_model.app_model_config_id == "config-0"
    assert model_config_http.session.scalar(select(func.count()).select_from(AppModelConfig)) == 1


def test_post_keeps_business_validation_as_the_configuration_policy_owner(model_config_http: _ModelConfigHttp) -> None:
    model_config_http.validate_configuration.side_effect = ValueError("model.name must be in the specified model list")

    response = model_config_http.client.post("/apps/app-1/model-config", json=_model_config_payload())

    assert response.status_code == 400, response.get_json()
    assert response.get_json()["message"] == "model.name must be in the specified model list"
    model_config_http.signal.assert_not_called()
    assert model_config_http.app_model.app_model_config_id == "config-0"
    assert model_config_http.session.scalar(select(func.count()).select_from(AppModelConfig)) == 1
