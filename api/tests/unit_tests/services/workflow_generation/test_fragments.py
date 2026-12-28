"""Exercise the real streaming model boundary, compiler and per-task timing."""

import json
from collections.abc import Generator, Iterable, Mapping
from threading import Barrier
from typing import override

import pytest
from pydantic import ValidationError

from core.entities.provider_configuration import ProviderModelBundle
from core.model_manager import ModelInstance
from core.workflow.generator.types import GraphDict
from graphon.model_runtime.entities.llm_entities import LLMResultChunk, LLMResultChunkDelta, LLMUsage
from graphon.model_runtime.entities.message_entities import AssistantPromptMessage
from services.workflow_generation.fragments import FILES, Plan, _workflow_tools, generate
from tests.helpers.unit.core.model_moderation_fixtures import RecordingLLM, make_moderated_model


class Replies(RecordingLLM):
    """Only release the two recorded fragment streams once both calls are running."""

    def __init__(self, provider: RecordingLLM, invalid: bool):
        super().__init__(provider, [])
        self.invalid = invalid
        self.barrier = Barrier(2, timeout=5)

    @override
    def _stream(self, model: str) -> Generator[LLMResultChunk]:
        if self.invocations == 1:
            answer = {
                "name": "Review",
                "input": "file",
                "tasks": [
                    {"id": "read", "goal": "Extract and summarize", "sources": ["input"]},
                    {"id": "review", "goal": "Review document", "sources": ["input"]},
                ],
            }
        else:
            self.barrier.wait()
            nodes = [{"type": "llm", "title": "Summarize", "prompt": "Summarize the supplied information"}]
            if not self.invalid:
                nodes.insert(0, {"type": "document-extractor", "title": "Read"})
            answer = {"nodes": nodes}
        yield LLMResultChunk(
            model=model,
            delta=LLMResultChunkDelta(
                index=0, message=AssistantPromptMessage(content=json.dumps(answer)), usage=LLMUsage.empty_usage()
            ),
        )


@pytest.mark.parametrize("invalid", [True, False])
def test_parallel_generation_is_atomic_and_records_every_call(invalid: bool) -> None:
    instance, provider = make_moderated_model(quota=False, parts=[])
    replies = Replies(provider, invalid)
    bundle = ProviderModelBundle(
        configuration=instance.provider_model_bundle.configuration, model_type_instance=replies
    )
    model = ModelInstance(provider_model_bundle=bundle, model="test-model", credentials={})
    frames = list(generate("Review a file", lambda: model, 2))
    terminal = frames[-1]
    assert terminal["event"] == "result"
    spans = {(f["stage"], f["task"]): f for f in frames if f["duration_ms"] is not None}
    for task in ("read", "review"):
        for stage in (
            "queue",
            "plugins",
            "prompt",
            "model",
            "first_token",
            "parse",
            "validate",
            "fragment",
        ):
            assert spans[stage, task]["duration_ms"] >= 0
        assert spans["model", task]["detail"]["first_token_ms"] >= 0
    assert replies.invocations == (7 if invalid else 3)
    if invalid:
        assert terminal["error"]
        assert spans["fragment", "read"]["error"]
        assert "graph" not in terminal
    else:
        assert not terminal["error"], frames
        graph = terminal["graph"]
        assert len(graph["edges"]) == 6
        start, extract, summary, second, review, end = graph["nodes"]
        assert extract["data"]["variable_selector"] == [start["id"], "input"]
        assert second["id"] in review["data"]["prompt_template"][1]["text"]
        assert [v["value_selector"] for v in end["data"]["outputs"]] == [
            [summary["id"], "text"],
            [review["id"], "text"],
        ]


class ScriptedReplies(RecordingLLM):
    """Supply one JSON answer per sequential invocation through the real streaming boundary."""

    def __init__(self, provider: RecordingLLM, answers: Iterable[Mapping[str, object]]) -> None:
        """Consume one supplied answer per call in invocation order."""
        super().__init__(provider, [])
        self.answers = iter(answers)

    @override
    def _stream(self, model: str) -> Generator[LLMResultChunk]:
        """Stream the next candidate, failing if generation requests an unexpected call."""
        self.parts = [json.dumps(next(self.answers))]
        yield from super()._stream(model)


def test_corrects_rejected_plan_and_fragment_without_rebuilding_valid_work() -> None:
    """A rejected partial decision and two faulty fragment answers must still produce one complete graph."""
    instance, provider = make_moderated_model(quota=False, parts=[])
    task = {"id": "read", "goal": "Read the document", "sources": ["input"]}
    plan = {
        "name": "Review",
        "input": "file",
        "tasks": [task, {"id": "summary", "goal": "Summarize", "sources": ["read"]}],
    }
    replies = ScriptedReplies(
        provider,
        [
            {**plan, "input": "document", "question": "Which team?", "options": ["A", "B", "C"]},
            {**plan, "tasks": [{**task, "kind": "classification"}]},
            plan,
            {"nodes": [{"type": "document-extractor", "title": "Extract"}]},
            {"nodes": [{"type": "llm", "title": "Summarize"}]},
            {"nodes": [{"type": "document-extractor", "title": "Extract again"}]},
            {"nodes": [{"type": "llm", "title": "Summary", "prompt": "Summarize the text."}]},
        ],
    )
    bundle = ProviderModelBundle(
        configuration=instance.provider_model_bundle.configuration, model_type_instance=replies
    )
    model = ModelInstance(provider_model_bundle=bundle, model="test-model", credentials={})
    frames = list(generate("Review a file", lambda: model, 1))
    assert [f["event"] for f in frames].count("result") == 1
    assert not frames[-1]["error"], frames[-1]
    assert not any("question" in f["detail"] for f in frames if f["stage"] == "planner")
    assert [n["data"]["type"] for n in frames[-1]["graph"]["nodes"]] == ["start", "document-extractor", "llm", "end"]
    calls = [f for f in frames if f["stage"] == "model" and f["duration_ms"] is not None]
    assert [f["task"] for f in calls] == ["", "", "", "read", "summary", "summary", "summary"]
    assert "input: Input should be" in calls[1]["detail"]["user"]
    assert "separate transform" in calls[2]["detail"]["user"]
    assert "nodes.0.llm.prompt" in calls[5]["detail"]["user"]
    assert "must take exactly one file" in calls[6]["detail"]["user"]
    assert "Extract again" in calls[6]["detail"]["user"]
    repairs = [f["detail"]["attempt"] for f in frames if f["stage"] == "repair" and f["duration_ms"] is None]
    assert repairs == [1, 2, 1, 2]


def test_invalid_clarification_stops_after_bounded_corrections_without_a_graph() -> None:
    """Invalid choices cannot dispatch tasks, publish a question, or produce an empty draft."""
    model, provider = make_moderated_model(quota=False, parts=['{"question":"Which team?","options":["A","B"]}'])
    frames = list(generate("Notify", lambda: model, 1))
    assert provider.invocations == 3
    assert frames[-1]["error"] == "ValidationError"
    assert "question" not in frames[-1]
    assert "graph" not in frames[-1]
    assert not any(f["stage"] == "parallel" for f in frames)


def test_clarification_does_not_dispatch_work() -> None:
    response = {"question": "Which team?", "options": ["Sales", "Billing", "Support"]}
    model, provider = make_moderated_model(quota=False, parts=[json.dumps(response)])
    frames = list(generate("Notify", lambda: model, 2))
    assert frames[-1]["question"] == "Which team?"
    assert frames[-1]["options"] == response["options"]
    assert provider.invocations == 1


def test_reject_forward_dependency() -> None:
    with pytest.raises(ValidationError, match="Invalid task"):
        Plan.model_validate({"name": "Cycle", "input": "none", "tasks": [{"id": "x", "goal": "x", "sources": ["x"]}]})


def test_join_binds_only_the_tails_of_parallel_fragments() -> None:
    from services.workflow_generation.fragments import Fragment, Join, Prompt, Trace, assemble

    plan = Plan.model_validate(
        {
            "name": "Briefing",
            "input": "paragraph",
            "tasks": [
                {"id": "a", "goal": "Summarize", "sources": ["input"]},
                {"id": "b", "goal": "Translate", "sources": ["input"]},
                {"id": "join", "goal": "Combine", "sources": ["a", "b"]},
            ],
        }
    )
    step = Prompt(type="llm", title="Task", prompt="Summarize")
    graph = assemble(
        Trace(),
        plan,
        {
            "b": Fragment(nodes=[step]),
            "a": Fragment(nodes=[step, step]),
            "join": Fragment(nodes=[Join(type="template-transform", title="Combine")]),
        },
        {"provider": "test", "name": "test", "mode": "chat"},
        {},
    )
    _, _, a, b, join, end = graph["nodes"]
    assert [v["value_selector"] for v in join["data"]["variables"]] == [[a["id"], "text"], [b["id"], "text"]]
    assert end["data"]["outputs"][0]["value_selector"] == [join["id"], "output"]
    assert {edge["source"] for edge in graph["edges"] if edge["target"] == join["id"]} == {a["id"], b["id"]}


def test_marketplace_snapshot_matches_workflow_bindings_and_stays_out_of_prompts() -> None:
    from services.workflow_generation.fragments import _tool_prompt

    snapshot = json.loads((FILES / "plugins.json").read_bytes())["_marketplace"]
    catalog = snapshot["plugins"]
    assert len(catalog) == snapshot["plugin_count"]
    assert sum(len(p.get("tools", [])) for p in catalog.values()) == snapshot["tool_count"]
    bindings = _workflow_tools()
    assert "_marketplace" not in bindings
    assert json.loads(_tool_prompt(bindings)) == {name: spec["description"] for name, spec in bindings.items()}
    for name, spec in bindings.items():
        if "plugin_id" in spec:
            plugin = catalog[spec["plugin_id"]]
            assert spec["plugin_unique_identifier"] == plugin["plugin_unique_identifier"]
            assert spec["provider_id"] == plugin["provider_id"]
            (tool,) = [item for item in plugin["tools"] if item["name"] == name]
            params = {param["name"]: param for param in tool["parameters"]}
            assert params[spec["parameter"]]["type"] == spec.get("input", "string")
            assert {key for key, param in params.items() if param["required"]} <= {
                spec["parameter"],
                *spec["tool_configurations"],
            }


def test_corrects_invented_bindings_for_an_automatically_wired_tool() -> None:
    """A short tool key has no provider parameter schema. Repair invalid bindings locally."""
    instance, provider = make_moderated_model(quota=False, parts=[])
    task = {"id": "search", "kind": "action", "goal": "Search", "capability": "tavily_search", "sources": ["input"]}
    node = {"type": "tool", "title": "Search", "tool_name": "tavily_search"}
    replies = ScriptedReplies(
        provider,
        [
            {"name": "Search", "input": "paragraph", "tasks": [task]},
            {"nodes": [{**node, "bindings": {"unknown": {"source": 0}}}]},
            {"nodes": [node]},
        ],
    )
    bundle = ProviderModelBundle(
        configuration=instance.provider_model_bundle.configuration, model_type_instance=replies
    )
    model = ModelInstance(provider_model_bundle=bundle, model="test-model", credentials={})
    frames = list(generate("Search", lambda: model, 1))
    (repair,) = [f for f in frames if f["stage"] == "repair" and f["duration_ms"] is None]
    assert repair["task"] == "search"
    assert "Omit bindings" in repair["detail"]["issue"]
    assert not frames[-1]["error"], frames[-1]
    start, tool, _ = frames[-1]["graph"]["nodes"]
    assert tool["data"]["tool_parameters"]["query"] == {"type": "variable", "value": [start["id"], "input"]}


def test_tool_chain_uses_local_descriptions_and_binds_the_query() -> None:
    from services.workflow_generation.fragments import Fragment, Prompt, Tool, Trace, assemble

    plan = Plan.model_validate(
        {
            "name": "Search",
            "input": "paragraph",
            "tasks": [{"id": "research", "goal": "Search then summarize", "sources": ["input"]}],
        }
    )
    fragment = Fragment(
        nodes=[
            Tool(type="tool", title="Search", tool_name="tavily_search"),
            Prompt(type="llm", title="Summarize", prompt="Summarize results"),
        ]
    )
    graph = assemble(
        Trace(),
        plan,
        {"research": fragment},
        {"provider": "test", "name": "test", "mode": "chat"},
        _workflow_tools(),
    )
    start, tool, summary, _ = graph["nodes"]
    assert tool["data"]["tool_parameters"]["query"]["value"] == [start["id"], "input"]
    assert tool["id"] in summary["data"]["prompt_template"][1]["text"]


def test_resolution_failure_does_not_leak_provider_details() -> None:
    def unavailable() -> ModelInstance:
        raise ValueError("private configuration")

    frames = list(generate("Test", unavailable, 2))
    assert frames[-1]["error"] == "ValueError"
    assert frames[-2]["stage"] == "resolve"
    assert "private configuration" not in json.dumps(frames)


@pytest.mark.parametrize("options", [[], ["A", "B"], ["Billing", "Sales", " "], ["Sales", "sales ", "Support"]])
def test_reject_unusable_choices(options: list[str]) -> None:
    from services.workflow_generation.fragments import Question

    with pytest.raises(ValidationError):
        Question(question="Which team?", options=options)


def test_excel_to_drive_connects_native_plugin_nodes_with_file_variables() -> None:
    from services.workflow_generation.fragments import Fragment, Tool, Trace, assemble

    plan = Plan.model_validate(
        {
            "name": "Excel export",
            "input": "file",
            "tasks": [
                {"id": "convert", "goal": "Excel to PDF", "sources": ["input"]},
                {"id": "upload", "goal": "Upload PDF", "sources": ["convert"]},
            ],
        }
    )
    fragments = {
        "convert": Fragment(nodes=[Tool(type="tool", title="Excel 转 PDF", tool_name="office_to_pdf")]),
        "upload": Fragment(
            nodes=[Tool(type="tool", title="上传到 Google Drive", tool_name="google_drive_upload_file")]
        ),
    }
    graph = assemble(Trace(), plan, fragments, {}, _workflow_tools())
    start, convert, pick, upload, end = graph["nodes"]
    assert start["data"]["variables"][0]["type"] == "file"
    assert convert["data"]["type"] == upload["data"]["type"] == "tool"
    assert convert["data"]["provider_id"] == "convertapi/convertapi/convertapi"
    assert convert["data"]["tool_name"] == "office_to_pdf"
    assert convert["data"]["tool_parameters"]["input_file"] == {"type": "variable", "value": [start["id"], "input"]}
    assert pick["data"]["type"] == "list-operator"
    assert pick["data"]["variable"] == [convert["id"], "files"]
    assert pick["data"]["item_var_type"] == "file"
    assert upload["data"]["provider_id"] == "langgenius/google_drive_tool/google_drive_tool"
    assert upload["data"]["tool_name"] == "google_drive_upload_file"
    assert upload["data"]["tool_parameters"]["file"] == {"type": "variable", "value": [pick["id"], "first_record"]}
    assert end["data"]["outputs"][0]["value_selector"] == [upload["id"], "url"]
    for node in (convert, upload):
        assert node["data"]["plugin_unique_identifier"].startswith(node["data"]["plugin_id"] + ":")
    assert [(e["source"], e["target"]) for e in graph["edges"]] == [
        (start["id"], convert["id"]),
        (convert["id"], pick["id"]),
        (pick["id"], upload["id"]),
        (upload["id"], end["id"]),
    ]


def test_drive_rejects_a_filename_in_place_of_the_file() -> None:
    from services.workflow_generation.fragments import (
        Fragment,
        InvalidFragmentError,
        Prompt,
        Tool,
        Trace,
        assemble,
    )

    plan = Plan.model_validate(
        {
            "name": "Drive upload",
            "input": "paragraph",
            "tasks": [
                {"id": "name", "goal": "Name", "sources": ["input"]},
                {"id": "upload", "goal": "Upload", "sources": ["name"]},
            ],
        }
    )
    fragments = {
        "name": Fragment(nodes=[Prompt(type="llm", title="Name", prompt="Write a filename")]),
        "upload": Fragment(nodes=[Tool(type="tool", title="Upload", tool_name="google_drive_upload_file")]),
    }
    with pytest.raises(InvalidFragmentError, match="Incompatible input"):
        assemble(Trace(), plan, fragments, {}, _workflow_tools())


def test_question_streams_before_independent_work_and_reuses_only_matching_fragments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.workflow_generation import fragments

    task = {"id": "summarize", "goal": "Summarize receipts", "sources": ["input"]}
    plan = {"name": "Spending", "input": "paragraph", "tasks": [task]}
    question = {"question": "Which currency?", "options": ["USD", "EUR", "GBP"]}
    model, _provider = make_moderated_model(quota=False, parts=[])
    current = {**plan, **question}
    calls: list[str] = []

    def infer(_trace: fragments.Trace, _model: ModelInstance, task: str, _system: str, _user: str) -> fragments.Record:
        if not task:
            return current
        calls.append(task)
        return {"nodes": [{"type": "llm", "title": "Summary", "prompt": "Summarize receipts"}]}

    monkeypatch.setattr(fragments, "_infer", infer)
    scope = ("workspace", "author")
    frames = list(generate("Spending", lambda: model, 2, scope))
    announcement = next(i for i, f in enumerate(frames) if f["stage"] == "planner" and f["detail"].get("question"))
    assert announcement < next(i for i, f in enumerate(frames) if f["stage"] == "fragment")
    assert frames[-1]["question"] == question["question"]
    assert "graph" not in frames[-1]
    current = plan
    followup = "Spending\nWhich currency?\nUSD"
    completed = list(generate(followup, lambda: model, 2, scope))
    assert completed[-1].get("graph"), completed[-1]
    assert calls == ["summarize"]
    assert any(frame["detail"].get("reused") is True for frame in completed)
    list(generate(followup, lambda: model, 2, ("workspace", "other")))
    assert len(calls) == 2
    current = {**plan, "tasks": [{**task, "goal": "Summarize in USD"}]}
    list(generate(followup, lambda: model, 2, scope))
    assert len(calls) == 3


def test_business_journey_can_group_tasks_and_describe_decisions_without_changing_the_dsl() -> None:
    from services.workflow_generation.fragments import _business_flow

    plan = Plan.model_validate(
        {
            "name": "Returns",
            "input": "paragraph",
            "tasks": [
                {"id": "date", "goal": "Check return window", "sources": ["input"]},
                {"id": "seal", "goal": "Check packaging", "sources": ["input"]},
                {"id": "recommend", "goal": "Report a recommendation", "sources": ["seal", "date"]},
            ],
        }
    )
    checks = {"title": "Check eligibility", "tasks": ["date", "seal"]}
    decision = {
        "title": "Recommend next step",
        "tasks": ["recommend"],
        "paths": [
            {"when": "Both conditions met", "action": "Recommend refund"},
            {"when": "Otherwise", "action": "Request review"},
        ],
    }
    flow = {"start": "Return requested", "stages": [checks, decision], "outcome": "Recommendation ready"}
    presentation = _business_flow(flow, plan)
    assert presentation
    assert presentation["stages"][1]["paths"] == decision["paths"]
    assert "business_flow" not in plan.model_dump()
    for bad in ([checks], [checks, checks, decision], [decision, checks], [checks, dict(decision, tasks=["unknown"])]):
        assert _business_flow({**flow, "stages": bad}, plan) is None


MAIL = "langgenius/gmail_trigger/gmail_trigger:gmail_message_added"
SEND = "langgenius/slack/slack:send_message"
REQUEST = "收到特定邮件的时候去帮我分类，然后通过 Slack 找我确认。只看发票。"


def test_mail_filters_compile_independent_slack_messages_after_plan_repair() -> None:
    """Replay the two-channel request and verify each message uses its own matching records and destination."""
    instance, provider = make_moderated_model(quota=False, parts=[])
    tasks = [
        {"id": "organize", "goal": "整理邮件", "sources": ["input"]},
        {"id": "classify", "goal": "邮件分类", "kind": "classification", "sources": ["organize"]},
    ]
    nodes: list[dict[str, object]] = [
        {"type": "llm", "title": "整理邮件", "prompt": "逐封整理邮件"},
        {"type": "llm", "title": "邮件分类", "prompt": "按重要、游戏促销和其他分类"},
    ]
    for prefix, category, channel in [("imp", "重要", "channel1"), ("promo", "游戏促销", "channel2")]:
        filter_id = f"{prefix}_filter"
        tasks.extend(
            (
                {"id": filter_id, "goal": category, "kind": "filter", "sources": ["classify"]},
                {"id": f"{prefix}_send", "goal": channel, "kind": "action", "capability": SEND, "sources": [filter_id]},
            )
        )
        nodes.extend(
            (
                {"type": "filter", "title": category, "condition": f"只保留分类为「{category}」的邮件。"},
                {
                    "type": "tool",
                    "title": channel,
                    "tool_name": SEND,
                    "bindings": {"channel": {"constant": channel}, "text": {"source": 0}},
                },
            )
        )
    plan = {"name": "整理邮件并分类通知", "input": "paragraph", "tasks": tasks}
    webhook = {**tasks[-1], "capability": "langgenius/slack/slack:slack_webhook"}
    replies = ScriptedReplies(
        provider, [{**plan, "tasks": [*tasks[:-1], webhook]}, plan, *[{"nodes": [node]} for node in nodes]]
    )
    bundle = ProviderModelBundle(
        configuration=instance.provider_model_bundle.configuration, model_type_instance=replies
    )
    model = ModelInstance(provider_model_bundle=bundle, model="test-model", credentials={})
    frames = list(
        generate("整理一下邮件，分类后重要的用 slack channel1 发我，游戏促销用 channel2 发我", lambda: model, 1)
    )
    repairs = [f for f in frames if f["stage"] == "repair" and f["duration_ms"] is None]
    assert len(repairs) == 1
    assert repairs[0]["task"] == ""
    assert "webhook_url" in repairs[0]["detail"]["issue"]
    assert not frames[-1]["error"], frames[-1]
    graph = frames[-1]["graph"]
    by_id = {node["id"]: node["data"] for node in graph["nodes"]}
    sends = [node for node in graph["nodes"] if node["data"]["type"] == "tool"]
    assert len(sends) == 2
    for send, expected, category in zip(sends, ["channel1", "channel2"], ["重要", "游戏促销"], strict=True):
        params = send["data"]["tool_parameters"]
        assert params["channel"] == {"type": "constant", "value": expected}
        source, output = params["text"]["value"]
        assert output == "text"
        assert by_id[source]["title"] == category
        (edge,) = [e for e in graph["edges"] if e["target"] == send["id"]]
        assert edge["sourceHandle"] == "true"
        assert by_id[edge["source"]]["type"] == "if-else"
        assert by_id[edge["source"]]["cases"][0]["conditions"][0]["variable_selector"] == [source, "text"]


@pytest.mark.parametrize("connected", [True, False])
def test_mail_approval_compiles_real_branches_and_only_binds_the_current_author(
    monkeypatch: pytest.MonkeyPatch, connected: bool
) -> None:
    from services.workflow_generation import fragments
    from services.workflow_generation.fragment_capabilities import Workspace

    plan: fragments.Record = {
        "name": "Mail",
        "input": "none",
        "required_capabilities": [MAIL, "classification", "filter", "human_approval:slack"],
        "tasks": [
            {"id": "mail", "kind": "event", "capability": MAIL, "goal": "New email", "sources": []},
            {"id": "keep", "kind": "filter", "goal": "Invoices", "sources": ["mail"]},
            {"id": "category", "kind": "classification", "goal": "Classify invoices", "sources": ["keep"]},
            {"id": "confirm", "kind": "human_approval", "channel": "slack", "goal": "Confirm", "sources": ["category"]},
        ],
    }
    steps = {
        "mail": {"type": "trigger-plugin", "title": "Gmail", "outputs": ["messages"]},
        "keep": {"type": "filter", "title": "Invoices", "condition": "Invoice emails"},
        "category": {"type": "llm", "title": "Classify", "prompt": "Classify each invoice by topic."},
        "confirm": {"type": "human-input", "title": "Confirm", "approve": "Accept", "reject": "Reject"},
    }
    calls: list[str] = []

    def infer(_trace: fragments.Trace, _model: ModelInstance, task: str, system: str, user: str) -> fragments.Record:
        assert "private-contact" not in user + system
        if not task:
            assert MAIL in system
            assert SEND in system
            assert "outlook_trigger:email_received" in system
            return plan
        calls.append(task)
        if task == "confirm" and calls.count("confirm") == 1:
            return {"nodes": [steps["category"]]}
        if task == "mail":
            assert "messages" in json.loads(user)["schema"]["output_schema"]["properties"]
        return {"nodes": [steps[task]]}

    monkeypatch.setattr(fragments, "_infer", infer)
    model, _ = make_moderated_model(quota=False, parts=[])
    workspace = Workspace(im_provider="slack" if connected else "feishu", contact_id="private-contact")
    frames = list(generate(REQUEST, lambda: model, 3, load_workspace=lambda: workspace))
    assert not frames[-1]["error"], [f for f in frames if f["error"]]
    assert sorted(calls) == ["category", "confirm", "confirm", "keep", "mail"]
    graph = frames[-1]["graph"]
    by_type = {n["data"]["type"]: n for n in graph["nodes"]}
    assert "start" not in by_type
    trigger = by_type["trigger-plugin"]
    assert trigger["data"]["subscription_id"] == ""
    assert trigger["data"]["event_name"] == "gmail_message_added"
    assert by_type["template-transform"]["data"]["variables"][0]["value_selector"] == [trigger["id"], "messages"]
    approval = by_type["human-input"]["data"]
    assert approval["version"] == "2"
    assert approval["debug_mode"]["channels"] == ["slack"]
    assert approval["recipients_spec"] == ([{"type": "contact", "contact_id": "private-contact"}] if connected else [])
    assert bool(approval["desc"]) != connected
    assert by_type["llm"]["id"] in approval["form_content"]
    for kind, expected in [("if-else", {"true", "false"}), ("human-input", {"approve", "reject", "__timeout"})]:
        assert {e["sourceHandle"] for e in graph["edges"] if e["source"] == by_type[kind]["id"]} == expected
    assert any(e["sourceHandle"] == "true" and e["target"] == by_type["llm"]["id"] for e in graph["edges"])
    coverage = next(f["detail"] for f in frames if f["stage"] == "coverage" and f["duration_ms"] is not None)
    assert set(coverage["covered"]) == set(plan["required_capabilities"])
    assert coverage["setup"]


def test_text_only_plan_cannot_drop_automation_even_if_planner_omits_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.workflow_generation import fragments

    model, _ = make_moderated_model(quota=False, parts=[])
    monkeypatch.setattr(
        fragments,
        "_infer",
        lambda *_: {
            "name": "Text",
            "input": "paragraph",
            "tasks": [{"id": "draft", "goal": "Write a confirmation", "sources": ["input"]}],
        },
    )
    frames = list(generate(REQUEST, lambda: model, 1))
    assert "graph" not in frames[-1]
    assert "human_approval:slack" in frames[-1]["detail"]["issue"]
    assert "incoming email event" in frames[-1]["detail"]["issue"]
    assert not any(f["stage"] == "fragment" for f in frames)


def test_slack_binds_named_parameters_and_rejects_unknown_or_missing_values() -> None:
    from services.workflow_generation.fragment_capabilities import Workspace, discover
    from services.workflow_generation.fragments import Fragment, InvalidFragmentError, Trace, assemble

    plugins = discover("Send Slack message", Workspace())
    plan = Plan.model_validate(
        {
            "name": "Notify",
            "input": "paragraph",
            "tasks": [{"id": "notify", "kind": "action", "capability": SEND, "goal": "Notify", "sources": ["input"]}],
        }
    )
    bindings = {"channel": {"constant": "C42"}, "text": {"source": 0}, "thread_ts": {"constant": "1.234"}}

    def compile_action(values: Mapping[str, object]) -> GraphDict:
        """Exercise the compiler with one snapshot operation and supplied bindings."""
        fragment = Fragment.model_validate(
            {"nodes": [{"type": "tool", "title": "Send", "tool_name": SEND, "bindings": values}]}
        )
        return assemble(Trace(), plan, {"notify": fragment}, {}, plugins)

    node = compile_action(bindings)["nodes"][1]["data"]
    assert node["provider_id"] == "langgenius/slack/slack"
    assert node["tool_name"] == "send_message"
    assert node["tool_parameters"] == {
        "channel": {"type": "constant", "value": "C42"},
        "text": {"type": "variable", "value": ["1000", "input"]},
        "thread_ts": {"type": "constant", "value": "1.234"},
    }
    for bad in (
        {"text": {"source": 0}},
        {**bindings, "alien": {"constant": "x"}},
        {**bindings, "channel": {"constant": "{{#other.token#}}"}},
        {**bindings, "text": {"source": 1}},
    ):
        with pytest.raises(InvalidFragmentError):
            compile_action(bad)
