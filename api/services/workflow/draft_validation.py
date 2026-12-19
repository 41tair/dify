"""Shared graph and feature validation for draft writers and version restoration."""

from collections.abc import Mapping
from typing import Any

from constants.trigger import is_trigger_node_type
from core.app.app_config.common.sensitive_word_avoidance.manager import SensitiveWordAvoidanceConfigManager
from core.app.app_config.features.file_upload.manager import FileUploadConfigManager
from core.app.app_config.features.opening_statement.manager import OpeningStatementConfigManager
from core.app.app_config.features.retrieval_resource.manager import RetrievalResourceConfigManager
from core.app.app_config.features.speech_to_text.manager import SpeechToTextConfigManager
from core.app.app_config.features.suggested_questions_after_answer.manager import (
    SuggestedQuestionsAfterAnswerConfigManager,
)
from core.app.app_config.features.text_to_speech.manager import TextToSpeechConfigManager
from core.workflow.human_input_adapter import adapt_human_input_node_data_for_graph
from enums.app import AppMode
from graphon.enums import NodeType
from graphon.nodes import BuiltinNodeTypes
from services.workflow.tool_credential_validation import check_tool_credentials


def validate_features_structure(*, mode: AppMode, tenant_id: str, features: dict[str, Any]) -> dict[str, Any]:
    """Apply the mode's defaults in order and return only recognized fields for callers needing a filtered view."""
    if mode not in (AppMode.WORKFLOW, AppMode.ADVANCED_CHAT):
        raise ValueError(f"Invalid app mode: {mode}")

    validators = [FileUploadConfigManager.validate_and_set_defaults]
    if mode == AppMode.ADVANCED_CHAT:
        validators.extend(
            [
                OpeningStatementConfigManager.validate_and_set_defaults,
                SuggestedQuestionsAfterAnswerConfigManager.validate_and_set_defaults,
                SpeechToTextConfigManager.validate_and_set_defaults,
            ]
        )
    validators.append(TextToSpeechConfigManager.validate_and_set_defaults)
    if mode == AppMode.ADVANCED_CHAT:
        validators.append(RetrievalResourceConfigManager.validate_and_set_defaults)

    keys: set[str] = set()
    for validate in validators:
        features, related = validate(features)
        keys.update(related)
    features, related = SensitiveWordAvoidanceConfigManager.validate_and_set_defaults(
        tenant_id=tenant_id, config=features, only_structure_validate=True
    )
    keys.update(related)
    return {key: features.get(key) for key in keys}


def validate_graph_structure(graph: Mapping[str, Any]) -> None:
    """
    Validate workflow graph structure.

    This performs a lightweight validation on the graph, checking for structural
    inconsistencies such as the coexistence of start and trigger nodes.
    """
    node_configs: list[dict[str, Any]] = graph.get("nodes", [])

    if not node_configs:
        return

    node_types: set[NodeType] = set()
    for node in node_configs:
        node_type = node.get("data", {}).get("type")
        if node_type:
            node_types.add(node_type)

    if BuiltinNodeTypes.START in node_types and any(is_trigger_node_type(nt) for nt in node_types):
        raise ValueError("Start node and trigger nodes cannot coexist in the same workflow")

    for node in node_configs:
        node_data = node.get("data", {})
        node_type = node_data.get("type")

        if node_type == BuiltinNodeTypes.HUMAN_INPUT:
            _validate_human_input_node_data(node_data)

    if issues := check_tool_credentials(graph, complete=False):
        issue = issues[0]
        location = ".".join(str(part) for part in issue.path)
        raise ValueError(f"Node {issue.node_id} ({location}): {issue.message}")


def _validate_human_input_node_data(node_data: dict[str, Any]) -> None:
    """
    Validate HumanInput node data format.

    Args:
        node_data: The node data dictionary

    Raises:
        ValueError: If the node data format is invalid
    """
    from core.workflow.nodes.human_input.entities import HumanInputNodeData

    try:
        HumanInputNodeData.model_validate(adapt_human_input_node_data_for_graph(node_data))
    except Exception as e:
        raise ValueError(f"Invalid HumanInput node data: {str(e)}") from e
