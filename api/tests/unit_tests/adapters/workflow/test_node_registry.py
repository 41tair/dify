"""The same registration snapshot supports node authoring and execution."""

import pytest

from adapters.workflow import node_registry
from graphon.enums import BuiltinNodeTypes
from graphon.nodes.variable_assigner.v1.node import VariableAssignerNode as VariableAssignerV1
from graphon.nodes.variable_assigner.v2.node import VariableAssignerNode as VariableAssignerV2


def test_latest_and_pinned_versions_agree_with_the_production_registry() -> None:
    node_type = BuiltinNodeTypes.VARIABLE_ASSIGNER
    versions = node_registry.get_node_type_classes_mapping()[node_type]
    assert versions["1"] is VariableAssignerV1
    assert versions["2"] is versions[node_registry.LATEST_VERSION] is VariableAssignerV2
    assert node_registry.resolve_workflow_node_class(node_type=node_type, node_version="1") is VariableAssignerV1
    assert node_registry.resolve_workflow_node_class(node_type=node_type, node_version="latest") is VariableAssignerV2


def test_unknown_version_follows_the_current_registry_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    node_type = BuiltinNodeTypes.VARIABLE_ASSIGNER
    versions: dict[str, type[VariableAssignerV1] | type[VariableAssignerV2]] = {
        "1": VariableAssignerV1,
        "latest": VariableAssignerV1,
    }
    monkeypatch.setattr(node_registry, "get_node_type_classes_mapping", lambda: {node_type: versions.copy()})
    assert node_registry.resolve_workflow_node_class(node_type=node_type, node_version="unknown") is VariableAssignerV1
    versions["latest"] = VariableAssignerV2
    assert node_registry.resolve_workflow_node_class(node_type=node_type, node_version="unknown") is VariableAssignerV2
    assert node_registry.resolve_workflow_node_class(node_type=node_type, node_version="1") is VariableAssignerV1
