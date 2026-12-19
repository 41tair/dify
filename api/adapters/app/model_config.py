"""Shared EasyUI validation for Console publication and generation overrides.

Only dataset references require a session. Console supplies a short read factory and
generators reuse their existing caller-owned session without closing it here.
"""

import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any, cast

from sqlalchemy.orm import Session

from adapters.app.features.file_upload import FileUploadConfigManager
from adapters.app.features.more_like_this import MoreLikeThisConfigManager
from adapters.app.features.opening_statement import OpeningStatementConfigManager
from adapters.app.features.retrieval_resource import RetrievalResourceConfigManager
from adapters.app.features.sensitive_word_avoidance import SensitiveWordAvoidanceConfigManager
from adapters.app.features.speech_to_text import SpeechToTextConfigManager
from adapters.app.features.suggested_questions_after_answer import (
    SuggestedQuestionsAfterAnswerConfigManager,
)
from adapters.app.features.text_to_speech import TextToSpeechConfigManager
from adapters.app.model_selection import ModelSelectionValidator
from adapters.app.prompt_template import PromptTemplateValidator
from adapters.app.variables import InputVariablesValidator
from core.app.app_config.easy_ui_based_app.dataset.manager import DatasetConfigManager
from enums.agent import PlanningStrategy
from enums.app import AppMode
from models.model import AppModelConfigDict

OLD_TOOLS = ["dataset", "google_search", "web_reader", "wikipedia", "current_datetime"]


def validate_model_config(
    *,
    tenant_id: str,
    app_mode: AppMode,
    config: Mapping[str, Any],
    session_scope: Callable[[], AbstractContextManager[Session]],
) -> AppModelConfigDict:
    """Validate a submitted or generated override in mode-specific order and retain only owned keys.

    Invalid choices fail at their first validator. No tool resolution or configuration write occurs here.
    """
    if app_mode not in (AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.COMPLETION):
        raise ValueError(f"Invalid app mode: {app_mode}")

    current, keys = ModelSelectionValidator.validate_and_set_defaults(tenant_id, config)
    current, fields = InputVariablesValidator.validate_and_set_defaults(tenant_id, current)
    keys.extend(fields)
    current, fields = FileUploadConfigManager.validate_and_set_defaults(current)
    keys.extend(fields)
    current, fields = PromptTemplateValidator.validate_and_set_defaults(app_mode, current)
    keys.extend(fields)
    with session_scope() as session:
        if app_mode == AppMode.AGENT_CHAT:
            current, fields = validate_agent_mode_and_set_defaults(tenant_id, current, session)
        else:
            current, fields = DatasetConfigManager.validate_and_set_defaults(tenant_id, app_mode, current, session)
        keys.extend(fields)

    if app_mode == AppMode.COMPLETION:
        validators = (TextToSpeechConfigManager, MoreLikeThisConfigManager)
    else:
        validators = (
            OpeningStatementConfigManager,
            SuggestedQuestionsAfterAnswerConfigManager,
            SpeechToTextConfigManager,
            TextToSpeechConfigManager,
            RetrievalResourceConfigManager,
        )
    for validator in validators:
        current, fields = validator.validate_and_set_defaults(current)
        keys.extend(fields)

    if app_mode == AppMode.AGENT_CHAT:
        with session_scope() as session:
            current, fields = DatasetConfigManager.validate_and_set_defaults(tenant_id, app_mode, current, session)
        keys.extend(fields)
    current, fields = SensitiveWordAvoidanceConfigManager.validate_and_set_defaults(tenant_id, current)
    keys.extend(fields)
    return cast(AppModelConfigDict, {key: current.get(key) for key in set(keys)})


def validate_agent_mode_and_set_defaults(
    tenant_id: str, config: dict[str, Any], session: Session
) -> tuple[dict[str, Any], list[str]]:
    """Validate agent settings and populate defaults in place.

    The caller supplies untrusted config and a session for tenant-scoped
    dataset checks. On success, every tool entry is a non-empty object.
    Empty or non-object entries raise ValueError rather than being ignored.

    :param tenant_id: tenant ID
    :param config: app model config args, updated with defaults
    :param session: session used to validate dataset references
    """
    if not config.get("agent_mode"):
        config["agent_mode"] = {"enabled": False, "tools": []}

    agent_mode = config["agent_mode"]
    if not isinstance(agent_mode, dict):
        raise ValueError("agent_mode must be of object type")

    # FIXME(-LAN-): Cast needed because static checkers do not narrow this dict value.
    agent_mode = cast(dict[str, Any], agent_mode)

    if "enabled" not in agent_mode or not agent_mode["enabled"]:
        agent_mode["enabled"] = False

    if not isinstance(agent_mode["enabled"], bool):
        raise ValueError("enabled in agent_mode must be of boolean type")

    if not agent_mode.get("strategy"):
        agent_mode["strategy"] = PlanningStrategy.ROUTER

    if agent_mode["strategy"] not in [member.value for member in list(PlanningStrategy.__members__.values())]:
        raise ValueError("strategy in agent_mode must be in the specified strategy list")

    if not agent_mode.get("tools"):
        agent_mode["tools"] = []

    if not isinstance(agent_mode["tools"], list):
        raise ValueError("tools in agent_mode must be a list of objects")

    for tool in agent_mode["tools"]:
        if not isinstance(tool, dict) or not tool:
            raise ValueError("Each item in agent_mode.tools must be a non-empty object")
        key = list(tool.keys())[0]
        if key in OLD_TOOLS:
            # old style, use tool name as key
            tool_item = tool[key]

            if "enabled" not in tool_item or not tool_item["enabled"]:
                tool_item["enabled"] = False

            if not isinstance(tool_item["enabled"], bool):
                raise ValueError("enabled in agent_mode.tools must be of boolean type")

            if key == "dataset":
                if "id" not in tool_item:
                    raise ValueError("id is required in dataset")

                try:
                    uuid.UUID(tool_item["id"])
                except ValueError as caught_error:
                    raise ValueError("id in dataset must be of UUID type") from caught_error

                if not DatasetConfigManager.is_dataset_exists(tenant_id, tool_item["id"], session):
                    raise ValueError("Dataset ID does not exist, please check your permission.")
        else:
            # latest style, use key-value pair
            if "enabled" not in tool or not tool["enabled"]:
                tool["enabled"] = False
            if "provider_type" not in tool:
                raise ValueError("provider_type is required in agent_mode.tools")
            if "provider_id" not in tool:
                raise ValueError("provider_id is required in agent_mode.tools")
            if "tool_name" not in tool:
                raise ValueError("tool_name is required in agent_mode.tools")
            if "tool_parameters" not in tool:
                raise ValueError("tool_parameters is required in agent_mode.tools")

    return config, ["agent_mode"]
