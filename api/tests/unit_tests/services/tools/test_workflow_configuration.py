from graphon.variables.input_entities import VariableEntityType
from services.tools.workflow_configuration import WorkflowToolConfigurationUtils


def test_get_workflow_graph_variables_and_outputs() -> None:
    graph = {
        "nodes": [
            {
                "id": "start",
                "data": {
                    "type": "start",
                    "variables": [
                        {
                            "variable": "query",
                            "label": "Query",
                            "type": "text-input",
                            "required": True,
                        }
                    ],
                },
            },
            {
                "id": "end-1",
                "data": {
                    "type": "end",
                    "outputs": [
                        {"variable": "answer", "value_type": "string", "value_selector": ["n1", "answer"]},
                        {"variable": "score", "value_type": "number", "value_selector": ["n1", "score"]},
                    ],
                },
            },
            {
                "id": "end-2",
                "data": {
                    "type": "end",
                    "outputs": [
                        {"variable": "answer", "value_type": "object", "value_selector": ["n2", "answer"]},
                    ],
                },
            },
        ]
    }

    variables = WorkflowToolConfigurationUtils.get_workflow_graph_variables(graph)
    assert len(variables) == 1
    assert variables[0].variable == "query"
    assert variables[0].type == VariableEntityType.TEXT_INPUT

    outputs = WorkflowToolConfigurationUtils.get_workflow_graph_output(graph)
    assert [output.variable for output in outputs] == ["answer", "score"]
    assert outputs[0].value_type == "object"
    assert outputs[1].value_type == "number"

    no_start = WorkflowToolConfigurationUtils.get_workflow_graph_variables({"nodes": []})
    assert no_start == []
