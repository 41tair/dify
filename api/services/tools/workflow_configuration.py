from collections.abc import Mapping, Sequence
from typing import Any

from graphon.nodes.base.entities import OutputVariableEntity
from graphon.variables.input_entities import VariableEntity


class WorkflowToolConfigurationUtils:
    @classmethod
    def get_workflow_graph_variables(cls, graph: Mapping[str, Any]) -> Sequence[VariableEntity]:
        """
        get workflow graph variables
        """
        nodes = graph.get("nodes", [])
        start_node = next(filter(lambda x: x.get("data", {}).get("type") == "start", nodes), None)
        if not start_node:
            return []
        return [VariableEntity.model_validate(variable) for variable in start_node.get("data", {}).get("variables", [])]

    @classmethod
    def get_workflow_graph_output(cls, graph: Mapping[str, Any]) -> Sequence[OutputVariableEntity]:
        """
        get workflow graph output
        """
        nodes = graph.get("nodes", [])
        outputs_by_variable: dict[str, OutputVariableEntity] = {}

        for node in nodes:
            if node.get("data", {}).get("type") == "end":
                for output in node.get("data", {}).get("outputs", []):
                    entity = OutputVariableEntity.model_validate(output)
                    # A later end node replaces a duplicate without changing the first occurrence's position.
                    outputs_by_variable[entity.variable] = entity
        return list(outputs_by_variable.values())
