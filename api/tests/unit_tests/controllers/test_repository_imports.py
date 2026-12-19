"""Keep direct repository dependencies out of HTTP controllers, including new entry points."""

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

import pytest

_CONTROLLERS = Path(__file__).resolve().parents[3] / "controllers"

# Dataset APIs migrate separately. Match complete module names so KnowledgeFS
# and other controllers sharing a name prefix remain covered.
_DATASET_MODULES = (
    "common.hit_testing",
    "console.datasets",
    "console.evaluation_dataset",
    "console.file_upload_source",
    "inner_api.knowledge",
    "openapi.datasets",
    "openapi.knowledge_bases",
    "service_api.dataset",
)


def _is_dataset_module(module: str) -> bool:
    """Exclude only dataset-owned modules and their subpackages."""
    return any(module == root or module.startswith(root + ".") for root in _DATASET_MODULES)


def _repository_imports(source: str, *, package: str) -> Iterator[tuple[int, str]]:
    """Report direct imports at any nesting level, including aliases and type-only references."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            prefix = ""
            if isinstance(node, ast.ImportFrom):
                prefix = resolve_name("." * node.level + (node.module or ""), package) + "."
            for alias in node.names:
                name = prefix + alias.name
                module = name.removeprefix("api.")
                if (module + ".").startswith(("repositories.", "core.repositories.")):
                    yield node.lineno, name


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import os, repositories as stores", [(1, "repositories")]),
        ("from repositories.workflow import factory as f", [(1, "repositories.workflow.factory")]),
        ("if TYPE_CHECKING:\n    from repositories import Record", [(2, "repositories.Record")]),
        ("def handler():\n    import core.repositories.foo", [(2, "core.repositories.foo")]),
        ("from ... import repositories", [(1, "api.repositories")]),
        ("from api import repositories", [(1, "api.repositories")]),
        ("from services.app import repositories", []),
        ("from . import repositories", []),
        ("import repositories_helpers", []),
    ],
)
def test_repository_import_detection(source: str, expected: list[tuple[int, str]]) -> None:
    assert list(_repository_imports(source, package="api.controllers.console")) == expected


def test_dataset_scope_keeps_adjacent_controllers_in_the_guard() -> None:
    """Restrict exclusions to the dataset modules, without matching similarly named applications."""
    assert _is_dataset_module("inner_api.knowledge.retrieval")
    assert _is_dataset_module("console.datasets.rag_pipeline.workflow")
    assert not _is_dataset_module("inner_api.knowledge_fs.retrieval")
    assert not _is_dataset_module("console.evaluation")
    assert not _is_dataset_module("console.app.workflow")


def test_controllers_do_not_import_repositories() -> None:
    """Check the entire controller tree without importing handlers or allowing a migration baseline."""
    assert _CONTROLLERS.is_dir(), f"Missing controller tree: {_CONTROLLERS}"
    violations: list[str] = []
    for path in sorted(_CONTROLLERS.rglob("*.py*")):
        relative = path.relative_to(_CONTROLLERS)
        if path.suffix in {".py", ".pyi"} and not _is_dataset_module(".".join(relative.with_suffix("").parts)):
            package = ".".join(("api", "controllers", *relative.parent.parts))
            for line, name in _repository_imports(path.read_text(encoding="utf-8"), package=package):
                violations.append(f"controllers/{relative}:{line}: {name}")

    assert not violations, "Use the composed application services instead of importing repositories:\n" + "\n".join(
        violations
    )
