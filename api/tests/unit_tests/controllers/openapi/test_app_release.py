"""Check the release endpoint with stored workflow versions and real run ordering."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol, cast

import pytest
from sqlalchemy.orm import Session

from controllers.openapi import app_release
from controllers.openapi._errors import DraftNotFound
from controllers.openapi._models import ReleaseCheckResponse
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from graphon.enums import WorkflowExecutionStatus
from machinery.context import AppRequestContext
from models import App, AppMode, WorkflowRunTriggeredFrom
from models.workflow import Workflow, WorkflowRun, WorkflowType

_GRAPH = (
    '{"nodes": [{"id": "start", "data": {"type": "start","title":"Start","variables":[]}},'
    '{"id":"end","data":{"type":"end","title":"End","outputs":[]}}], '
    '"edges": [{"source":"start","target":"end"}]}'
)
_RUN_STARTED = datetime(2026, 10, 15, 12, 0, 0)
_SCOPE = AppRequestContext(tenant_id="workspace-1", app_id="app-1")


class _Endpoint(Protocol):
    __handler__: Callable[..., ReleaseCheckResponse]


@pytest.fixture
def check_release(
    sqlite_session: Session, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], ReleaseCheckResponse]:
    monkeypatch.setattr(app_release, "application_services", lambda: application_service_graph)
    sqlite_session.add(
        App(
            id=_SCOPE.app_id,
            tenant_id=_SCOPE.tenant_id,
            name="test",
            mode=AppMode.WORKFLOW,
            enable_api=True,
            enable_site=False,
        )
    )
    sqlite_session.commit()
    api = app_release.ReleaseCheckApi()
    return lambda: cast(_Endpoint, api.get).__handler__(api, _SCOPE, _SCOPE.app_id)


def _draft() -> Workflow:
    return Workflow(
        tenant_id=_SCOPE.tenant_id,
        app_id=_SCOPE.app_id,
        type=WorkflowType.WORKFLOW,
        version=Workflow.VERSION_DRAFT,
        graph=_GRAPH,
        _features="{}",
        created_by="account-1",
    )


def _run() -> WorkflowRun:
    run = WorkflowRun(
        tenant_id=_SCOPE.tenant_id,
        app_id=_SCOPE.app_id,
        workflow_id="draft",
        type=WorkflowType.WORKFLOW,
        triggered_from=WorkflowRunTriggeredFrom.DEBUGGING,
        version=Workflow.VERSION_DRAFT,
        created_by_role=CreatorUserRole.ACCOUNT,
        created_by="other-account",
        status=WorkflowExecutionStatus.SUCCEEDED,
        graph=_GRAPH,
    )
    run.created_at = _RUN_STARTED
    return run


def test_missing_draft(check_release: Callable[[], ReleaseCheckResponse]) -> None:
    with pytest.raises(DraftNotFound):
        check_release()


@pytest.mark.parametrize(
    "scenario", ["unchanged", "saved-after", "failed", "other-graph", "no-run", "production", "other-tenant"]
)
def test_release_requires_latest_debugging_success_on_this_draft(
    sqlite_session: Session, scenario: str, check_release: Callable[[], ReleaseCheckResponse]
) -> None:
    draft = _draft()
    draft.updated_at = _RUN_STARTED + timedelta(seconds=int(scenario == "saved-after"))
    sqlite_session.add(draft)
    if scenario != "no-run":
        run = _run()
        if scenario == "failed":
            run.status = WorkflowExecutionStatus.FAILED
            older = _run()
            older.created_at = _RUN_STARTED - timedelta(seconds=1)
            sqlite_session.add(older)
        elif scenario == "other-graph":
            run.graph = "{}"
        elif scenario == "production":
            run.triggered_from = WorkflowRunTriggeredFrom.APP_RUN
        elif scenario == "other-tenant":
            run.tenant_id = "unrelated"
        sqlite_session.add(run)
    sqlite_session.commit()
    response = check_release()
    assert response.state.service_api_enabled
    assert not response.state.webapp_enabled
    assert not response.changes.published
    assert response.checks[1].passed is (scenario == "unchanged")
    assert response.ready is (scenario == "unchanged")
    assert bool(response.hints) is (scenario != "unchanged")


def test_issues_block_release_even_after_passing_test(
    sqlite_session: Session, check_release: Callable[[], ReleaseCheckResponse]
) -> None:
    draft = _draft()
    draft.graph = '{"nodes":[{"id":"unknown","data":{"type":"unknown-node"}}],"edges":[]}'
    draft.updated_at = _RUN_STARTED
    published = _draft()
    published.version = "v1"
    published.id = "live"
    app = sqlite_session.get(App, _SCOPE.app_id)
    assert app is not None
    app.workflow_id = published.id
    run = _run()
    run.graph = draft.graph
    sqlite_session.add_all([draft, published, run])
    sqlite_session.commit()
    response = check_release()
    assert response.checks[1].passed
    assert not response.ready
    assert response.changes.published
    assert response.issues
    assert len(response.hints) == 1
