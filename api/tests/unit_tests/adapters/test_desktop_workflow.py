import json
from unittest.mock import patch

import pytest

from adapters.desktop_workflow import desktop_graph, run_model
from graphon.model_runtime.entities.llm_entities import LLMUsage
from graphon.model_runtime.entities.message_entities import AssistantPromptMessage
from models.workflow import Workflow
from services.desktop import Publication


@pytest.mark.parametrize(
    ("mode", "provider_reasoning", "text", "reasoning"),
    [
        ("tagged", "native", "<think>extra</think>42", ""),
        ("separated", "", "42", "extra"),
        ("separated", "native", "42", "native"),
    ],
)
def test_model_honors_published_reasoning_format(mode: str, provider_reasoning: str, text: str, reasoning: str) -> None:
    """A text response must reach downstream variables in the same format as a Studio LLM node."""
    scope = Publication(workspace="workspace", account="account", app="app", workflow="workflow")
    data = {
        "model": {"provider": "provider", "name": "model"},
        "prompt_template": [{"role": "user"}],
        "reasoning_format": mode,
    }
    with patch("adapters.desktop_workflow.ModelManager.for_tenant") as manager:
        result = manager.return_value.get_model_instance.return_value.invoke_llm.return_value
        result.message = AssistantPromptMessage(content="<think>extra</think>42")
        result.reasoning_content = provider_reasoning
        result.usage = LLMUsage.empty_usage()
        outputs = run_model(scope, data, ["6*7"])
    assert outputs["text"] == text
    assert outputs["reasoning_content"] == reasoning


def test_snapshot_keeps_remote_settings_on_server() -> None:
    nodes: list[dict[str, object]] = [
        {"id": "start", "data": {"type": "start", "variables": []}},
        {
            "id": "model",
            "data": {
                "type": "llm",
                "model": {"provider": "private"},
                "prompt_template": [{"role": "user", "text": "{{#start.name#}}"}],
            },
        },
        {
            "id": "format",
            "data": {
                "type": "code",
                "code": "private",
                "code_language": "python3",
                "variables": [{"variable": "text", "value_selector": ["model", "text"]}],
                "outputs": {"result": {"type": "string"}},
            },
        },
        {
            "id": "lookup",
            "data": {
                "type": "tool",
                "provider_id": "example",
                "provider_type": "plugin",
                "provider_name": "example",
                "tool_name": "search",
                "tool_label": "Search",
                "tool_configurations": {},
                "credential_id": "private",
                "tool_parameters": {"query": {"type": "variable", "value": ["model", "text"]}},
            },
        },
    ]
    graph = desktop_graph(Workflow(graph=json.dumps({"nodes": nodes, "edges": []})))
    assert graph["nodes"][1]["data"]["prompt_template"] == [{"text": "{{#start.name#}}"}]
    assert graph["nodes"][2]["data"]["selectors"] == {"format.text": ["model", "text"]}
    assert graph["nodes"][3]["data"]["selectors"] == {"lookup.#model.text#": ["model", "text"]}
    assert "private" not in json.dumps(graph)


def test_only_manual_start_can_be_sent() -> None:
    with pytest.raises(ValueError, match="manual start"):
        desktop_graph(Workflow(graph='{"nodes": [], "edges": []}'))
