import time
from pathlib import Path

import pytest

from core.workflow.node_factory import resolve_workflow_node_class
from graphon.engine_events import NodeRunSucceededEvent
from graphon.runtime import InitParams, RuntimeState
from graphon.runtime.variable_pool import VariablePool


@pytest.mark.parametrize("operation", ["read", "write"])
def test_preview_never_touches_real_files(tmp_path: Path, operation: str) -> None:
    path = tmp_path / "example.txt"
    path.write_text("original")
    cls = resolve_workflow_node_class(node_type="local-file", node_version="1")
    data = cls.validate_node_data(
        {"type": "local-file", "operation": operation, "path": str(path), "mock_content": "preview"}
    )
    node = cls(
        node_id="demo",
        data=data,
        init_params=InitParams(workflow_id="demo", graph_config={}, run_context={}, call_depth=0),
        runtime_state=RuntimeState(variable_pool=VariablePool.empty(), start_at=time.time(), workflow_id="demo"),
    )
    node.bind_execution_id("preview")
    results = [event.node_run_result.outputs for event in node.run() if isinstance(event, NodeRunSucceededEvent)]
    assert results == [{"output": "preview" if operation == "read" else str(path)}]
    assert path.read_text() == "original"
