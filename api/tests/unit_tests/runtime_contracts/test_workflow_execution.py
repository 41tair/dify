import pytest

from runtime_contracts.workflow_execution import ContainerNodeRun, ContainerNodeRunArgs


@pytest.mark.parametrize("args", [{}, {"inputs": None}])
def test_container_run_requires_inputs_after_node_id(args: ContainerNodeRunArgs) -> None:
    """Both omitted and null inputs fail after the node ID check."""
    with pytest.raises(ValueError, match="^node_id is required$"):
        ContainerNodeRun.from_args("", args)
    with pytest.raises(ValueError, match="^inputs is required$"):
        ContainerNodeRun.from_args("node", args)


@pytest.mark.parametrize("inputs", [{}, {"items": [1, None], "nested": {"ok": False}}])
def test_container_run_preserves_only_node_and_inputs(inputs: dict[str, object]) -> None:
    """A valid container run round-trips without leaking trace metadata into node inputs."""
    run = ContainerNodeRun.from_args("node", {"inputs": inputs, "trace_session_id": "trace"})
    assert run.model_dump() == {"node_id": "node", "inputs": inputs}
    assert ContainerNodeRun.model_validate_json(run.model_dump_json()) == run
