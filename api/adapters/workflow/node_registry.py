"""Bootstrap production workflow nodes and resolve persisted versions."""

import importlib
import pkgutil
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from domain.workflow.agent_node import is_dify_agent_node_data
from graphon.entities.base_node_data import BaseNodeData
from graphon.enums import BuiltinNodeTypes, NodeType
from graphon.nodes.base.node import Node

LATEST_VERSION = "latest"


def _import_node_package(package_name: str) -> None:
    package = importlib.import_module(package_name)
    for _, module_name, _ in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
        importlib.import_module(module_name)


@lru_cache(maxsize=1)
def register_nodes() -> None:
    """Import production node modules so they self-register with ``Node``."""
    _import_node_package("graphon.nodes")
    _import_node_package("core.workflow.nodes")
    importlib.import_module("adapters.trigger.webhook_node")
    _import_node_package("services.knowledge_fs.knowledge_retrieval_v2")


def get_node_type_classes_mapping() -> Mapping[NodeType, Mapping[str, type[Node]]]:
    """Return a read-only snapshot of the current production node registry.

    The workflow layer owns node bootstrap because it must compose built-in
    `graphon.nodes.*` implementations with workflow-local nodes under
    `core.workflow.nodes.*`. Keeping this import side effect here avoids
    reintroducing registry bootstrapping into lower-level graph primitives.
    """
    register_nodes()
    return Node.get_node_type_classes_mapping()


def resolve_workflow_node_class(
    *,
    node_type: NodeType,
    node_version: str,
    node_data: Mapping[str, Any] | BaseNodeData | None = None,
) -> type[Node]:
    """Resolve the production node class for the requested type/version."""
    if node_type == BuiltinNodeTypes.AGENT and node_data is not None:
        kind = node_data.get("agent_node_kind")
        if kind == "external_a2a":
            from adapters.external_agents.workflow_node import ExternalAgentNode

            if node_version != "2":
                raise ValueError("External Agent nodes require version=2.")
            return ExternalAgentNode
        from core.workflow.nodes.agent_v2 import DifyAgentNode

        if kind == "dify_agent" and node_version == DifyAgentNode.version():
            # The native and External Agent share a Graphon registry slot.
            return DifyAgentNode
        if kind not in {None, "dify_agent"}:
            raise ValueError(f"Unsupported Agent node kind: {kind}")
    node_mapping = get_node_type_classes_mapping().get(node_type)
    if not node_mapping:
        raise ValueError(f"No class mapping found for node type: {node_type}")

    # Historical Agent nodes used version=2 for their tool-parameter format.
    # Only the explicit kind marker identifies the newer Dify Agent node.
    if (
        node_data is not None
        and node_type == BuiltinNodeTypes.AGENT
        and node_version == "2"
        and not is_dify_agent_node_data(node_data)
    ):
        node_version = "1"

    latest_node_class = node_mapping.get(LATEST_VERSION)
    matched_node_class = node_mapping.get(node_version)
    node_class = matched_node_class or latest_node_class
    if not node_class:
        raise ValueError(f"No latest version class found for node type: {node_type}")
    return node_class
