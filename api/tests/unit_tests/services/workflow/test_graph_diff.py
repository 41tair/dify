from collections.abc import Mapping, Sequence

from graphon.variables import SecretVariable, StringVariable
from services.workflow.graph_contracts import WorkflowSnapshot
from services.workflow.graph_diff import diff_workflows, draft_content_hash
from services.workflow.node_defaults import fill_graph


def _snap(
    nodes: Sequence[Mapping[str, object]],
    edges: Sequence[Mapping[str, object]] = (),
    *,
    features: Mapping[str, object] | None = None,
    env: frozenset[str] = frozenset(),
) -> WorkflowSnapshot:
    return WorkflowSnapshot(
        graph={"nodes": list(nodes), "edges": list(edges)},
        features=features or {},
        environment_variable_names=env,
    )


A: dict[str, object] = {"id": "a", "position": {"x": 0}, "data": {"type": "llm", "title": "A", "prompt": "x"}}
B: dict[str, object] = {"id": "b", "data": {"type": "end", "title": "B"}}


def test_diff_without_published() -> None:
    diff = diff_workflows(None, _snap([A]))
    assert diff.published is False
    assert [n.id for n in diff.nodes_added] == ["a"]


def test_layout_changes_are_ignored() -> None:
    moved = {**A, "position": {"x": 99}, "width": 10, "selected": True}
    assert diff_workflows(_snap([A]), _snap([moved])) == diff_workflows(_snap([A]), _snap([A]))


def test_added_removed_changed() -> None:
    changed = {**A, "data": {"type": "llm", "title": "A", "prompt": "y"}}
    diff = diff_workflows(_snap([A, B]), _snap([changed]))
    assert [n.id for n in diff.nodes_removed] == ["b"]
    assert [(n.id, n.fields) for n in diff.nodes_changed] == [("a", ["prompt"])]


def test_edges_features_and_env() -> None:
    edge = {"id": "e", "source": "a", "target": "b", "sourceHandle": "source"}
    diff = diff_workflows(
        _snap([A, B], features={"x": 1}, env=frozenset({"K"})),
        _snap([A, B], [edge], env=frozenset({"K", "J"})),
    )
    assert diff.edges_added == ["a → b (source)"]
    assert diff.features_changed is True
    assert diff.env_added == ["J"]


def test_defaults_filled_by_import_are_not_changes() -> None:
    start = {"id": "s", "data": {"type": "start", "title": "Start"}}
    http = {"id": "h", "data": {"type": "http-request", "title": "H", "method": "get", "url": "https://x"}}
    published = _snap([start, http])
    draft = WorkflowSnapshot(graph=fill_graph(published.graph), features={}, environment_variable_names=frozenset())
    assert diff_workflows(published, draft) == diff_workflows(published, published)
    assert diff_workflows(draft, published) == diff_workflows(draft, draft)


def test_draft_revision_ignores_secret_rotation_but_preserves_variable_identity_and_plain_values() -> None:
    """Exports can round-trip a redacted secret without losing edits to other variables."""

    def revision(*, key: str = "s-1", secret: str = "hidden", value: str = "original") -> str:
        return draft_content_hash(
            graph={"nodes": [], "edges": []},
            features={},
            environment=[
                SecretVariable(id=key, name="TOKEN", value=secret, selector=["env", "TOKEN"]),
                StringVariable(id="v-1", name="NAME", value=value, selector=["env", "NAME"]),
            ],
            conversation=[],
        )

    assert revision() == revision(secret="rotated")
    assert revision() != revision(key="s-2")
    assert revision() != revision(value="edited")
