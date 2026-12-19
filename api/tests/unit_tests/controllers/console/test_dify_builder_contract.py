"""Builder Console request, response and event schemas."""

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pydantic import BaseModel


def test_create_request_requires_edit_goal_and_one_fix_input() -> None:
    from pydantic import ValidationError

    from controllers.console.dify_builder_fields import (
        DifyBuilderCreateChecklistFixSessionPayload,
        DifyBuilderCreateFixSessionPayload,
        DifyBuilderCreateSessionPayload,
    )

    edit = DifyBuilderCreateSessionPayload.model_validate(
        {"app_id": "app-1", "scenario": "edit", "goal_text": "Tighten risk handling"}
    ).root
    assert edit.scenario == "edit"
    assert edit.goal_text == "Tighten risk handling"

    failed_run_fix = DifyBuilderCreateSessionPayload.model_validate(
        {"app_id": "app-1", "scenario": "fix", "failed_run_id": "run-1"}
    ).root
    assert isinstance(failed_run_fix, DifyBuilderCreateFixSessionPayload)
    assert failed_run_fix.failed_run_id == "run-1"

    checklist_fix = DifyBuilderCreateSessionPayload.model_validate(
        {
            "app_id": "app-1",
            "scenario": "fix",
            "checklist_errors": [
                {
                    "node_id": "n1",
                    "node_type": "llm",
                    "title": "Missing prompt",
                    "messages": ["prompt is required"],
                    "unconnected": False,
                    "plugin_missing": False,
                }
            ],
        }
    ).root
    assert isinstance(checklist_fix, DifyBuilderCreateChecklistFixSessionPayload)
    assert checklist_fix.checklist_errors[0].node_id == "n1"

    invalid_payloads: tuple[dict[str, object], ...] = (
        {"app_id": "app-1", "scenario": "edit"},
        {"app_id": "app-1", "scenario": "fix"},
        {"app_id": "app-1", "scenario": "fix", "checklist_errors": []},
    )
    for invalid in invalid_payloads:
        with pytest.raises(ValidationError):
            DifyBuilderCreateSessionPayload.model_validate(invalid)


def test_request_models_reject_legacy_response_mode() -> None:
    from pydantic import ValidationError

    from controllers.console.dify_builder_fields import (
        DifyBuilderCreateSessionPayload,
        DifyBuilderSubmitActionPayload,
        DifyBuilderSubmitMessagePayload,
    )

    cases: tuple[tuple[type[BaseModel], dict[str, object]], ...] = (
        (
            DifyBuilderCreateSessionPayload,
            {
                "app_id": "app-1",
                "scenario": "build",
                "goal_text": "Build it",
                "response_mode": "streaming",
            },
        ),
        (
            DifyBuilderSubmitActionPayload,
            {
                "action_id": "run_verify",
                "payload": {},
                "base_version": 1,
                "base_app_revision": "hash-1",
                "response_mode": "streaming",
            },
        ),
        (
            DifyBuilderSubmitMessagePayload,
            {
                "text": "Continue",
                "base_version": 1,
                "client_turn_id": "turn-1",
                "response_mode": "streaming",
            },
        ),
    )

    for model, payload in cases:
        with pytest.raises(ValidationError):
            model.model_validate(payload)


def test_transport_json_schema_contains_request_and_sse_unions() -> None:
    from controllers.console.dify_builder_fields import (
        DifyBuilderCreateSessionPayload,
        DifyBuilderStreamEventResponse,
    )

    create_schema = DifyBuilderCreateSessionPayload.model_json_schema()
    stream_schema = DifyBuilderStreamEventResponse.model_json_schema()

    assert len(create_schema["anyOf"]) == 4
    assert "response_mode" not in str(create_schema)
    assert stream_schema["discriminator"]["propertyName"] == "event"
    assert set(stream_schema["discriminator"]["mapping"]) == {
        "agent_message",
        "canvas",
        "command_finished",
        "command_started",
        "conversation_item_appended",
        "error",
        "progress",
        "progress_snapshot",
        "reasoning",
        "session_ready",
        "session_state",
        "workflow",
    }


def test_sse_union_accepts_current_payloads() -> None:
    from controllers.console.dify_builder_fields import DifyBuilderStreamEventResponse

    view: dict[str, object] = {
        "session_id": "s1",
        "reply_language": "",
        "version": 2,
        "canvas_read_only": False,
        "run_status": "waiting_input",
        "interrupted": False,
        "conversation_last_seq": -1,
        "phase": "clarify",
        "actions": [],
    }
    events: list[dict[str, object]] = [
        {
            "event": "command_started",
            "data": {
                "session_id": "s1",
                "command_id": "command-1",
                "version": 2,
                "phase": "clarify",
                "run_status": "processing",
            },
        },
        {
            "event": "workflow",
            "data": {
                "session_id": "s1",
                "operation_id": "operation-1",
                "at_version": 3,
                "revision": 2,
                "payload": {
                    "event": "node_started",
                    "task_id": "task-1",
                    "workflow_run_id": "run-1",
                    "data": {
                        "id": "exec-1",
                        "node_id": "n1",
                        "node_type": "llm",
                        "title": "LLM",
                        "index": 1,
                        "created_at": 1,
                        "inputs": {"query": "hello"},
                    },
                },
            },
        },
        {
            "event": "canvas",
            "data": {
                "session_id": "s1",
                "operation_id": "operation-1",
                "at_version": 3,
                "revision": 3,
                "event": "edit_targets_changed",
                "node_ids": ["n1"],
            },
        },
        {
            "event": "agent_message",
            "data": {
                "session_id": "s1",
                "command_id": "command-1",
                "operation_id": "operation-1",
                "turn_id": "message-1",
                "delta": "Working",
                "seq": 1,
                "at_version": 2,
                "revision": 1,
                "done": False,
                "text_bytes": 7,
            },
        },
        {
            "event": "conversation_item_appended",
            "data": {
                "session_id": "s1",
                "command_id": "command-1",
                "item": {
                    "seq": 2,
                    "at_version": 2,
                    "kind": "notice",
                    "payload": {"text": "Plan ready"},
                },
            },
        },
        {
            "event": "reasoning",
            "data": {
                "session_id": "s1",
                "operation_id": "operation-1",
                "at_version": 3,
                "revision": 4,
                "delta": "The requested change touches the LLM node.",
            },
        },
        {
            "event": "progress",
            "data": {
                "session_id": "s1",
                "operation_id": "operation-1",
                "at_version": 3,
                "revision": 1,
                "status": "running",
                "activity": {
                    "id": "edit-analyze-impact",
                    "label": "Analyze the requested change",
                    "state": "active",
                },
            },
        },
        {
            "event": "progress_snapshot",
            "data": {
                "session_id": "s1",
                "operation_id": "operation-1",
                "at_version": 3,
                "revision": 2,
                "reply_language": "zh-Hans",
                "execution": {
                    "status": "running",
                    "activities": [
                        {"id": "edit-inspect-workflow", "label": "检查工作流", "state": "done"},
                        {"id": "edit-analyze-impact", "label": "分析修改影响", "state": "active"},
                    ],
                },
            },
        },
        {
            "event": "command_finished",
            "data": {"command_id": "command-1", **view},
        },
        {
            "event": "error",
            "data": {
                "message": "step failed",
                "session_id": "s1",
                "command_id": "command-1",
            },
        },
    ]

    for event in events:
        decoded = DifyBuilderStreamEventResponse.model_validate(event).root
        assert decoded.event == event["event"]
        if decoded.event == "progress_snapshot":
            assert decoded.data.model_dump(mode="json", exclude_unset=True) == event["data"]


def test_sse_union_rejects_unknown_event() -> None:
    from pydantic import ValidationError

    from controllers.console.dify_builder_fields import DifyBuilderStreamEventResponse

    with pytest.raises(ValidationError):
        DifyBuilderStreamEventResponse.model_validate({"event": "message", "data": {}})


def test_conversation_item_event_rejects_assistant_text() -> None:
    from pydantic import ValidationError

    from controllers.console.dify_builder_fields import DifyBuilderStreamEventResponse

    with pytest.raises(ValidationError):
        DifyBuilderStreamEventResponse.model_validate(
            {
                "event": "conversation_item_appended",
                "data": {
                    "session_id": "s1",
                    "command_id": "command-1",
                    "item": {
                        "seq": 1,
                        "at_version": 2,
                        "kind": "assistant_turn",
                        "payload": {
                            "turn_id": "turn-1",
                            "stage_id": "build.plan_approval",
                            "execution": {"status": "completed"},
                            "reply_text": "This text belongs to agent_message.",
                        },
                    },
                },
            }
        )
