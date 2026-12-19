import pytest

from domain.human_input.delivery import DeliveryMethodType
from domain.workflow.node_payload import adapt_node_config_for_graph, adapt_node_data_for_graph
from graphon.enums import BuiltinNodeTypes


def test_adapt_legacy_variable_aggregator_without_changing_saved_data() -> None:
    data = {"type": "variable-assigner", "output_type": "string", "variables": [["source", "value"]]}

    normalized = adapt_node_data_for_graph(data)

    assert normalized == {**data, "type": "variable-aggregator"}
    assert data["type"] == "variable-assigner"


def test_adapt_node_data_for_graph_only_rewrites_human_input_nodes() -> None:
    human_input = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.HUMAN_INPUT,
            "delivery_methods": [
                {
                    "type": DeliveryMethodType.EMAIL,
                    "config": {
                        "recipients": {"whole_workspace": True, "items": [{"type": "member", "user_id": "user-1"}]},
                        "subject": "Subject",
                        "body": "Body",
                    },
                }
            ],
        }
    )
    other_node = adapt_node_data_for_graph({"type": "answer", "delivery_methods": "unchanged"})

    assert human_input["delivery_methods"][0]["config"]["recipients"]["include_bound_group"] is True
    assert other_node == {"type": "answer", "delivery_methods": "unchanged"}


def test_adapt_node_data_for_graph_migrates_legacy_tool_configurations() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "format": {"type": "mixed", "value": "%Y-%m-%d %H:%M:%S"},
                "timezone": {"type": "constant", "value": "UTC"},
                "query": {"type": "variable", "value": ["sys", "query"]},
            },
            "tool_parameters": {},
        }
    )

    assert normalized["tool_configurations"] == {
        "format": "%Y-%m-%d %H:%M:%S",
        "timezone": "UTC",
        "query": "{{#sys.query#}}",
    }
    assert normalized["tool_parameters"] == {
        "format": {"type": "mixed", "value": "%Y-%m-%d %H:%M:%S"},
        "timezone": {"type": "constant", "value": "UTC"},
        "query": {"type": "variable", "value": ["sys", "query"]},
    }


def test_adapt_node_data_for_graph_preserves_model_selector_top_level_configurations() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "vision_llm_model": {
                    "type": "constant",
                    "value": "",
                    "provider": "langgenius/tongyi/tongyi",
                    "model": "qwen3-vl-plus",
                    "model_type": "llm",
                    "mode": "chat",
                },
            },
        }
    )

    assert normalized["tool_configurations"] == {}
    assert normalized["tool_parameters"] == {
        "vision_llm_model": {
            "type": "constant",
            "value": {
                "provider": "langgenius/tongyi/tongyi",
                "model": "qwen3-vl-plus",
                "model_type": "llm",
                "mode": "chat",
            },
        }
    }


def test_adapt_node_data_for_graph_flattens_constant_model_selector_value() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "tts_model": {
                    "type": "constant",
                    "value": {
                        "provider": "langgenius/tongyi/tongyi",
                        "model": "qwen3-tts-flash",
                        "model_type": "tts",
                        "language": "Chinese",
                        "voice": "Cherry",
                    },
                },
            },
        }
    )

    assert normalized["tool_configurations"] == {}
    assert normalized["tool_parameters"] == {
        "tts_model": {
            "type": "constant",
            "value": {
                "provider": "langgenius/tongyi/tongyi",
                "model": "qwen3-tts-flash",
                "model_type": "tts",
                "language": "Chinese",
                "voice": "Cherry",
            },
        }
    }


def test_adapt_node_config_for_graph_rewrites_nested_node_data() -> None:
    normalized = adapt_node_config_for_graph(
        {
            "data": {
                "type": BuiltinNodeTypes.HUMAN_INPUT,
                "delivery_methods": [
                    {
                        "type": DeliveryMethodType.EMAIL,
                        "config": {
                            "recipients": {"whole_workspace": True, "items": [{"type": "member", "user_id": "user-1"}]},
                            "subject": "Subject",
                            "body": "Body",
                        },
                    }
                ],
            }
        }
    )

    recipients = normalized["data"]["delivery_methods"][0]["config"]["recipients"]
    assert recipients["include_bound_group"] is True
    assert recipients["items"][0]["reference_id"] == "user-1"


def test_adapt_node_config_for_graph_preserves_raw_data() -> None:
    assert adapt_node_config_for_graph({"data": "raw"}) == {"data": "raw"}


def test_adapt_node_data_for_graph_preserves_non_legacy_tool_configurations() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "raw": 1,
                "unsupported": {"type": "expression", "value": "{{#sys.query#}}"},
            },
        }
    )

    assert normalized["tool_configurations"] == {
        "raw": 1,
        "unsupported": {"type": "expression", "value": "{{#sys.query#}}"},
    }
    assert "tool_parameters" not in normalized


def test_adapt_node_data_for_graph_keeps_unflattenable_legacy_tool_values_in_parameters() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "query": {"type": "variable", "value": ["sys", 1]},
            },
        }
    )

    assert normalized["tool_parameters"] == {"query": {"type": "variable", "value": ["sys", 1]}}
    assert normalized["tool_configurations"] == {}


def test_adapt_node_data_for_graph_preserves_nodes_without_mapping_tool_configurations() -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": "raw-tool-configurations",
        }
    )

    assert normalized["tool_configurations"] == "raw-tool-configurations"


@pytest.mark.parametrize("empty_selector", ["", []])
def test_adapt_node_data_for_graph_drops_variable_tool_inputs_without_a_variable(
    empty_selector: str | list[str],
) -> None:
    normalized = adapt_node_data_for_graph(
        {
            "type": BuiltinNodeTypes.TOOL,
            "tool_configurations": {
                "top_k": {"type": "variable", "value": empty_selector},
                "timezone": {"type": "constant", "value": "UTC"},
            },
            "tool_parameters": {
                "filters": {"type": "variable", "value": empty_selector},
                "query": {"type": "variable", "value": ["sys", "query"]},
                "note": {"type": "mixed", "value": ""},
            },
        }
    )

    assert normalized["tool_configurations"] == {"timezone": "UTC"}
    assert normalized["tool_parameters"] == {
        "query": {"type": "variable", "value": ["sys", "query"]},
        "note": {"type": "mixed", "value": ""},
        "timezone": {"type": "constant", "value": "UTC"},
    }
