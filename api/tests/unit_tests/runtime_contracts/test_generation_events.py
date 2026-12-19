from typing import Literal

import pytest

from graphon.entities.pause_reason import PauseReasonType
from graphon.enums import WorkflowNodeExecutionStatus
from runtime_contracts.generation_events import (
    HumanInputRequiredPauseReasonPayload,
    HumanInputRequiredResponse,
    NodeFinishStreamResponse,
    NodeRetryStreamResponse,
    NodeStartStreamResponse,
    ReasoningChunkStreamResponse,
    StreamEvent,
)


class TestGenerationEvents:
    def test_node_start_to_ignore_detail_dict(self) -> None:
        data = NodeStartStreamResponse.Data(
            id="exec-1",
            node_id="node-1",
            node_type="answer",
            title="Answer",
            index=1,
            predecessor_node_id=None,
            inputs={"foo": "bar"},
            created_at=1,
        )
        response = NodeStartStreamResponse(task_id="task-1", workflow_run_id="run-1", data=data)

        payload = response.to_ignore_detail_dict()

        assert payload["event"] == StreamEvent.NODE_STARTED.value
        detail = payload["data"]
        assert isinstance(detail, dict)
        assert detail["inputs"] is None
        assert detail["extras"] == {}

    def test_node_finish_to_ignore_detail_dict(self) -> None:
        data = NodeFinishStreamResponse.Data(
            id="exec-1",
            node_id="node-1",
            node_type="answer",
            title="Answer",
            index=1,
            predecessor_node_id=None,
            inputs={"foo": "bar"},
            process_data={"step": 1},
            outputs={"answer": "ok"},
            status=WorkflowNodeExecutionStatus.SUCCEEDED,
            elapsed_time=0.1,
            created_at=1,
            finished_at=2,
        )
        response = NodeFinishStreamResponse(task_id="task-1", workflow_run_id="run-1", data=data)

        payload = response.to_ignore_detail_dict()

        assert payload["event"] == StreamEvent.NODE_FINISHED.value
        detail = payload["data"]
        assert isinstance(detail, dict)
        assert detail["inputs"] is None
        assert detail["outputs"] is None
        assert detail["files"] == []

    def test_node_retry_to_ignore_detail_dict(self) -> None:
        data = NodeRetryStreamResponse.Data(
            id="exec-1",
            node_id="node-1",
            node_type="answer",
            title="Answer",
            index=1,
            predecessor_node_id=None,
            inputs={"foo": "bar"},
            process_data={"step": 1},
            outputs={"answer": "ok"},
            status=WorkflowNodeExecutionStatus.RETRY,
            elapsed_time=0.1,
            created_at=1,
            finished_at=2,
            retry_index=2,
        )
        response = NodeRetryStreamResponse(task_id="task-1", workflow_run_id="run-1", data=data)

        payload = response.to_ignore_detail_dict()

        assert payload["event"] == StreamEvent.NODE_RETRY.value
        assert payload["data"]["retry_index"] == 2
        assert payload["data"]["outputs"] is None

    def test_reasoning_chunk_stream_response_shape(self) -> None:
        response = ReasoningChunkStreamResponse(
            task_id="task-1",
            data=ReasoningChunkStreamResponse.Data(
                message_id="msg-1",
                reasoning="let me think",
                node_id="llm",
                is_final=False,
            ),
        )

        payload = response.model_dump()

        assert payload["event"] == StreamEvent.REASONING_CHUNK
        assert payload["task_id"] == "task-1"
        assert payload["data"]["message_id"] == "msg-1"
        assert payload["data"]["reasoning"] == "let me think"
        assert payload["data"]["node_id"] == "llm"
        assert payload["data"]["is_final"] is False


@pytest.mark.parametrize(("version", "execution_id"), [("1", None), ("2", "execution")])
def test_blocking_pause_preserves_streamed_form_data(version: Literal["1", "2"], execution_id: str | None) -> None:
    data = HumanInputRequiredResponse.Data(
        form_version=version,
        form_id="form",
        node_id="node",
        node_title="Review",
        node_execution_id=execution_id,
        form_content="Approve?",
        expiration_time=1234,
        approval_channels=["webapp"],
        resolved_default_values={"answer": "yes"},
    )
    response = HumanInputRequiredResponse(task_id="task", workflow_run_id="run", data=data)
    wire = response.model_dump(mode="json")
    assert wire["event"] == "human_input_required"
    assert ("node_execution_id" in wire["data"]) == (execution_id is not None)
    pause = HumanInputRequiredPauseReasonPayload.from_response_data(response.data)
    assert pause.model_dump(mode="json") == {"TYPE": PauseReasonType.LEGACY_HUMAN_INPUT_REQUIRED.value, **wire["data"]}
