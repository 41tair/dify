"""Project published Agent Soul settings and legacy App fields into parameter records."""

from collections.abc import Sequence
from typing import Any

from models.agent_config_entities import AgentSoulConfig, AppVariableConfig
from models.model import AnnotationReplyConfig


def merge_agent_app_features(
    *,
    agent_soul: AgentSoulConfig,
    app_model_config: Any | None,
    annotation_reply: AnnotationReplyConfig | None,
) -> dict[str, Any]:
    """Project public Agent App features from legacy config plus Agent Soul.

    The hidden backing app may still carry legacy presentation fields such as
    opening statements. Agent Soul is the source of truth for Agent-owned
    features like file upload, so Soul fields override same-named legacy keys.
    """
    if app_model_config is None:
        features: dict[str, Any] = {}
    else:
        if annotation_reply is None:
            raise ValueError("Annotation reply config is required")
        features = dict(app_model_config.to_dict(annotation_reply=annotation_reply))
    soul_features = agent_soul.app_features.model_dump(mode="json", exclude_none=True)
    features.update(soul_features)
    return features


def agent_app_variables_to_user_input_form(app_variables: Sequence[AppVariableConfig]) -> list[dict[str, Any]]:
    """Project Agent Soul app variables into the legacy service-API parameter form."""

    user_input_form: list[dict[str, Any]] = []
    for variable in app_variables:
        form_type = _form_type_for_agent_variable(variable.type)
        form_item: dict[str, Any] = {
            "label": variable.name,
            "variable": variable.name,
            "required": variable.required,
        }
        if variable.default is not None:
            form_item["default"] = variable.default
        user_input_form.append({form_type: form_item})
    return user_input_form


def _form_type_for_agent_variable(variable_type: str) -> str:
    normalized = variable_type.strip().lower()
    if normalized in {"number", "integer", "float"}:
        return "number"
    if normalized in {"boolean", "bool"}:
        return "checkbox"
    if normalized in {"paragraph", "long_text", "multiline"}:
        return "paragraph"
    return "text-input"
