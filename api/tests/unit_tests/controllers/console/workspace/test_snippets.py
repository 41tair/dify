"""Console snippets through the actual scoped application and SQLite adapters."""

from inspect import unwrap
from uuid import UUID

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest, NotFound

from controllers.common.errors import InvalidArgumentError
from controllers.console.snippets.payloads import CreateSnippetPayload, SnippetImportPayload, UpdateSnippetPayload
from controllers.console.workspace import snippets as snippets_module
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.snippet import CustomizedSnippet
from models.workflow import WorkflowKind
from repositories.snippet.store import SnippetRepository
from tests.helpers.unit.model_factories import make_account, make_workflow

CONTEXT = RequestContext("request", None, "account-1", "tenant-1")
FOREIGN = CONTEXT._replace(active_workspace_id="other")
ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def services(application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snippets_module, "application_services", lambda: application_service_graph)


@pytest.fixture
def saved(sqlite_session: Session) -> str:
    row = CustomizedSnippet(id=ID, tenant_id="tenant-1", name="My snippet", type="node", created_by=CONTEXT.account_id)
    sqlite_session.add_all([make_account(), row])
    sqlite_session.commit()
    sqlite_session.expunge_all()
    return ID


def test_snippet_list_query_reads_repeated_values(app: Flask) -> None:
    tag_id = "11111111-1111-1111-1111-111111111111"
    other_tag_id = "22222222-2222-2222-2222-222222222222"

    with app.test_request_context(
        f"/workspaces/current/customized-snippets?tag_ids={tag_id}&tag_ids={other_tag_id}"
        "&creators=account-a&creators=account-b&keyword=search"
    ):
        query = snippets_module._snippet_list_query_from_request()

    assert query.tag_ids == [tag_id, other_tag_id]
    assert query.creators == ["account-a", "account-b"]
    assert query.keyword == "search"


def test_snippet_list_query_reads_creator_ids_alias(app: Flask) -> None:
    with app.test_request_context(
        "/workspaces/current/customized-snippets?creator_ids=account-a&creator_ids=account-b"
    ):
        query = snippets_module._snippet_list_query_from_request()

    assert query.creators == ["account-a", "account-b"]


def test_snippet_list_query_ignores_indexed_values(app: Flask) -> None:
    tag_id = "11111111-1111-1111-1111-111111111111"
    with app.test_request_context(f"/workspaces/current/customized-snippets?tag_ids[0]={tag_id}&creators[0]=account-a"):
        query = snippets_module._snippet_list_query_from_request()

    assert query.tag_ids is None
    assert query.creators is None


def test_list_and_detail_resolve_creator_and_filters(app: Flask, saved: str) -> None:
    api = snippets_module.CustomizedSnippetsApi()
    with app.test_request_context("/?creators=account-1&limit=1"):
        page, code = unwrap(api.get)(api, CONTEXT)
    assert code == 200
    assert page["total"] == 1
    assert page["has_more"] is False
    assert page["data"][0]["author_name"] == "Test User"
    assert page["data"][0]["created_by"] == CONTEXT.account_id
    detail = snippets_module.CustomizedSnippetDetailApi()
    item, code = unwrap(detail.get)(detail, CONTEXT, UUID(saved))
    assert code == 200
    assert item["created_by"]["name"] == "Test User"


def test_create_defaults_unknown_type_and_commits(sqlite_session: Session) -> None:
    api = snippets_module.CustomizedSnippetsApi()
    command = CreateSnippetPayload(name="Created").model_copy(update={"type": "unknown"})
    item, code = unwrap(api.post)(api, command, CONTEXT)
    assert code == 201
    assert item["type"] == "node"
    assert item["use_count"] == 0
    assert item["created_at"] > 0
    assert sqlite_session.get(CustomizedSnippet, item["id"]) is not None


def test_forbidden_graph_never_creates_snippet(sqlite_session: Session) -> None:
    api = snippets_module.CustomizedSnippetsApi()
    command = CreateSnippetPayload(name="No", graph={"nodes": [{"id": "node", "data": {"type": "start"}}]})
    with pytest.raises(InvalidArgumentError):
        unwrap(api.post)(api, command, CONTEXT)
    assert sqlite_session.scalar(select(CustomizedSnippet.id)) is None


def test_patch_rejects_missing_before_empty_update(saved: str) -> None:
    api = snippets_module.CustomizedSnippetDetailApi()
    with pytest.raises(NotFound, match="Snippet not found"):
        unwrap(api.patch)(api, UpdateSnippetPayload(), FOREIGN, saved)
    with pytest.raises(InvalidArgumentError):
        unwrap(api.patch)(api, UpdateSnippetPayload(), CONTEXT, saved)


def test_patch_commits_metadata_and_explicit_null(saved: str, sqlite_session: Session) -> None:
    api = snippets_module.CustomizedSnippetDetailApi()
    item, code = unwrap(api.patch)(api, UpdateSnippetPayload(name="Updated", icon_info=None), CONTEXT, saved)
    assert code == 200
    assert item["name"] == "Updated"
    assert item["icon_info"] is None
    row = sqlite_session.get(CustomizedSnippet, saved)
    assert row is not None
    assert row.name == "Updated"


def test_patch_rolls_back_rejected_write(saved: str, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    api = snippets_module.CustomizedSnippetDetailApi()

    def reject(*, session: Session, snippet: CustomizedSnippet, **_kwargs: object) -> None:
        snippet.name = "Rejected"
        session.flush()
        raise ValueError("invalid change")

    monkeypatch.setattr(SnippetRepository, "update_snippet", staticmethod(reject))
    with pytest.raises(BadRequest, match="invalid change"):
        unwrap(api.patch)(api, UpdateSnippetPayload(name="Rejected"), CONTEXT, saved)
    row = sqlite_session.get(CustomizedSnippet, saved)
    assert row is not None
    assert row.name == "My snippet"


def test_response_error_does_not_turn_committed_write_into_bad_request(
    saved: str,
    sqlite_session: Session,
) -> None:
    api = snippets_module.CustomizedSnippetDetailApi()
    original = sqlite_session.get(CustomizedSnippet, saved)
    assert original is not None
    original.input_fields = '["malformed"]'
    sqlite_session.commit()
    sqlite_session.expunge_all()
    with pytest.raises(ValidationError):
        unwrap(api.patch)(api, UpdateSnippetPayload(name="Persisted"), CONTEXT, saved)
    row = sqlite_session.get(CustomizedSnippet, saved)
    assert row is not None
    assert row.name == "Persisted"


def test_use_count_and_delete_are_scoped(saved: str, sqlite_session: Session) -> None:
    api = snippets_module.CustomizedSnippetUseCountIncrementApi()
    with pytest.raises(NotFound):
        unwrap(api.post)(api, FOREIGN, saved)
    for count in (1, 2):
        assert unwrap(api.post)(api, CONTEXT, saved) == ({"result": "success", "use_count": count}, 200)
    detail = snippets_module.CustomizedSnippetDetailApi()
    with pytest.raises(NotFound):
        unwrap(detail.delete)(detail, FOREIGN, saved)
    assert unwrap(detail.delete)(detail, CONTEXT, saved) == ("", 204)
    assert sqlite_session.get(CustomizedSnippet, saved) is None


def test_dependencies_and_export_with_missing_draft(app: Flask, saved: str) -> None:
    deps = snippets_module.CustomizedSnippetCheckDependenciesApi()
    assert unwrap(deps.get)(deps, CONTEXT, saved) == ({"leaked_dependencies": []}, 200)
    with pytest.raises(NotFound):
        unwrap(deps.get)(deps, FOREIGN, saved)
    export = snippets_module.CustomizedSnippetExportApi()
    with app.test_request_context("/"), pytest.raises(NotFound, match="Missing draft workflow"):
        unwrap(export.get)(export, CONTEXT, saved)


@pytest.mark.parametrize("include_secret", [True, False])
def test_export_filters_credentials_and_names_attachment(
    app: Flask,
    saved: str,
    sqlite_session: Session,
    include_secret: bool,
) -> None:
    workflow = make_workflow(
        app_id=saved,
        kind=WorkflowKind.SNIPPET,
        graph={
            "nodes": [{"id": "tool", "data": {"type": "tool", "credential_id": "tool-secret"}}],
            "edges": [],
        },
    )
    sqlite_session.add(workflow)
    sqlite_session.commit()
    api = snippets_module.CustomizedSnippetExportApi()
    with app.test_request_context("/?include_secret=" + str(include_secret).lower()):
        response = unwrap(api.get)(api, CONTEXT, saved)
    assert response.headers["Content-Type"] == "application/x-yaml"
    assert response.headers["Content-Disposition"].endswith("My%20snippet.snippet")
    assert ("tool-secret" in response.get_data(as_text=True)) == include_secret


@pytest.mark.parametrize(("status", "code"), [("pending", 202), ("failed", 400), ("completed", 200)])
def test_import_and_confirmation_status(status: str, code: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from adapters.snippet.console import ConsoleTransfers

    def result(*_args: object, **_kwargs: object) -> dict[str, str]:
        return {"status": status}

    monkeypatch.setattr(ConsoleTransfers, "load", result)
    monkeypatch.setattr(ConsoleTransfers, "confirm", result)
    api = snippets_module.CustomizedSnippetImportApi()
    assert unwrap(api.post)(api, SnippetImportPayload(mode="yaml-content"), CONTEXT) == ({"status": status}, code)
    confirm = snippets_module.CustomizedSnippetImportConfirmApi()
    assert unwrap(confirm.post)(confirm, CONTEXT, "import-1") == (
        {"status": status},
        400 if status == "failed" else 200,
    )


def test_storage_cleanup_runs_after_commit_only(
    saved: str, sqlite_session: Session, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event

    from adapters.snippet.cleanup import SnippetCleanup
    from services.snippet.application import SnippetScope

    calls: list[str] = []

    def cleanup(_self: SnippetCleanup, scope: SnippetScope, keys: tuple[str, ...]) -> None:
        assert keys == ()
        assert sqlite_session.get(CustomizedSnippet, scope.id) is None
        calls.append(scope.id)

    def fail_commit(_session: Session) -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(SnippetCleanup, "__call__", cleanup)
    event.listen(Session, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="commit failed"):
            application_service_graph.snippet_console.delete(SnippetScope(CONTEXT, saved))
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert calls == []
    application_service_graph.snippet_console.delete(SnippetScope(CONTEXT, saved))
    assert calls == [saved]
