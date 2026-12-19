"""Console reconnects authorize the original account before inspecting the application or opening a stream."""

import json
from collections.abc import Generator

import pytest
from flask import Flask, has_request_context
from pytest_mock import MockerFixture
from sqlalchemy.orm import Session

from adapters import workflow_replay
from controllers.common.errors import InvalidArgumentError, NotFoundError
from controllers.console.human_input_form import ConsoleWorkflowEventsApi
from domain.human_input.recipients import HumanInputSurface
from domain.rbac.permissions import AppAgentBinding, RBACPermission, RBACResourceScope
from enums.app import AppMode
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from models import Account
from services.enterprise.rbac_service import RBACService
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account, make_app
from tests.helpers.unit.workflow_events import RUN_ID, persist_run

pytestmark = pytest.mark.usefixtures("workflow_event_services")


@pytest.fixture(autouse=True)
def owner(monkeypatch: pytest.MonkeyPatch) -> Account:
    """Exercise workspace admission without connecting to an authentication backend."""
    account = make_account(account_id="user-1", name="Console User", email="owner@example.com")
    apply_config_overrides(monkeypatch, LOGIN_DISABLED=True)
    for module in ("wraps", "flask_admission"):
        monkeypatch.setattr(f"controllers.console.{module}.current_account_with_tenant", lambda: (account, "tenant-1"))
    return account


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("missing", "not found"),
        ("tenant", "not found"),
        ("role", "not created by account"),
        ("creator", "not created by the current account"),
    ],
)
def test_owner_required_before_app_lookup(app: Flask, sqlite_session: Session, case: str, message: str) -> None:
    if case != "missing":
        persist_run(
            sqlite_session,
            tenant_id="foreign" if case == "tenant" else "tenant-1",
            role=CreatorUserRole.END_USER if case == "role" else CreatorUserRole.ACCOUNT,
            creator="other" if case == "creator" else "user-1",
        )
    with app.test_request_context("/?include_state_snapshot=true"), pytest.raises(NotFoundError) as denied:
        ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)
    assert denied.value.description == f"WorkflowRun {message}, id={RUN_ID}"


@pytest.mark.parametrize("foreign", [True, False])
def test_missing_or_foreign_app_fails_even_for_finished_run(app: Flask, sqlite_session: Session, foreign: bool) -> None:
    if foreign:
        sqlite_session.add(make_app(tenant_id="other"))
    persist_run(sqlite_session, role=CreatorUserRole.ACCOUNT, creator="user-1", finished=True)
    with (
        app.test_request_context("/"),
        pytest.raises(
            AssertionError,
            match=f"App not found for WorkflowRun, workflow_run_id={RUN_ID}, app_id=app-1, tenant_id=tenant-1",
        ),
    ):
        ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)


@pytest.mark.parametrize("finished", [True, False])
def test_only_live_runs_require_graph_mode(app: Flask, sqlite_session: Session, owner: Account, finished: bool) -> None:
    sqlite_session.add_all([make_app(mode=AppMode.CHAT), owner])
    persist_run(sqlite_session, role=CreatorUserRole.ACCOUNT, creator=owner.id, finished=finished)
    with app.test_request_context("/?include_state_snapshot=true"):
        if not finished:
            with pytest.raises(InvalidArgumentError) as error:
                ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)
            assert error.value.description == f"cannot subscribe to workflow run, workflow_run_id={RUN_ID}"
            return
        response = ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)
    assert response.mimetype == "text/event-stream"
    assert response.headers["Cache-Control"] == "no-cache"
    assert response.headers["Connection"] == "keep-alive"
    (frame,) = response.get_data(as_text=True).strip().split("\n\n")
    event = json.loads(frame.removeprefix("data: "))
    assert event["event"] == "workflow_finished"
    assert event["workflow_run_id"] == event["task_id"] == RUN_ID
    assert event["data"]["outputs"] == {"answer": "done"}
    assert event["data"]["created_by"] == {"id": owner.id, "name": owner.name, "email": owner.email}


def test_live_topic_keeps_default_pause_terminators_and_closes(
    app: Flask, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sqlite_session.add(make_app(mode=AppMode.ADVANCED_CHAT))
    persist_run(sqlite_session, role=CreatorUserRole.ACCOUNT, creator="user-1")
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    monkeypatch.setattr(
        RBACService.CheckAccess, "check", lambda *_args, **_kwargs: pytest.fail("Live topics skip RBAC")
    )
    closed = []

    def live(mode: AppMode, run_id: str, *, terminal_events: object = None) -> Generator[str]:
        assert (mode, run_id, terminal_events) == (AppMode.ADVANCED_CHAT, RUN_ID, None)
        assert has_request_context()
        try:
            yield "ping"
            pytest.fail("Client disconnected")
        finally:
            closed.append(True)

    monkeypatch.setattr(workflow_replay.WorkflowTopics, "retrieve_events", staticmethod(live))
    with app.test_request_context("/?continue_on_pause=true&include_state_snapshot=1&include_node_details=true"):
        response = ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)
    assert next(iter(response.response)) == "event: ping\n\n"
    response.close()
    assert closed == [True]


@pytest.mark.parametrize(
    ("rbac_enabled", "has_permission", "is_maintainer", "agent_backed", "include_node_details"),
    [
        (True, False, False, False, False),
        (True, True, False, False, True),
        (True, False, True, False, True),
        (True, True, False, True, False),
        (False, False, False, False, True),
    ],
    ids=["run-only", "app-manager", "maintainer", "agent-app", "rbac-disabled"],
)
@pytest.mark.parametrize("keep_open", [True, False])
def test_snapshot_limits_node_details_and_honors_pause_policy(
    keep_open: bool,
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    application_service_graph: ApplicationServices,
    rbac_enabled: bool,
    has_permission: bool,
    is_maintainer: bool,
    agent_backed: bool,
    include_node_details: bool,
    mocker: MockerFixture,
) -> None:
    sqlite_session.add(make_app(mode=AppMode.WORKFLOW))
    persist_run(sqlite_session, role=CreatorUserRole.ACCOUNT, creator="user-1")
    apply_config_overrides(monkeypatch, RBAC_ENABLED=rbac_enabled)
    check_access = mocker.patch.object(RBACService.CheckAccess, "check", return_value=has_permission)
    queries = application_service_graph.rbac.queries
    monkeypatch.setattr(
        queries,
        "get_app_agent_binding",
        lambda *_args: AppAgentBinding(id="agent-1", workflow_only=False) if agent_backed else None,
    )
    monkeypatch.setattr(queries, "get_app_maintainer", lambda *_args: "user-1" if is_maintainer else None)

    def replay(**kwargs: object) -> Generator[dict[str, str]]:
        assert has_request_context()
        assert kwargs["human_input_surface"] == HumanInputSurface.CONSOLE
        assert kwargs["include_node_details"] is include_node_details
        assert kwargs["close_on_pause"] is not keep_open
        assert kwargs["app_mode"] == AppMode.WORKFLOW
        assert (kwargs["tenant_id"], kwargs["app_id"]) == ("tenant-1", "app-1")
        yield {"event": "snapshot"}

    monkeypatch.setattr(workflow_replay, "build_workflow_event_stream", replay)
    query = "/?include_state_snapshot=TrUe&include_node_details=true"
    if keep_open:
        query += "&continue_on_pause=true"
    with app.test_request_context(query):
        response = ConsoleWorkflowEventsApi().get(workflow_run_id=RUN_ID)
    assert response.get_data(as_text=True) == 'data: {"event":"snapshot"}\n\n'
    if rbac_enabled and not is_maintainer and not agent_backed:
        check_access.assert_called_once_with(
            "tenant-1",
            "user-1",
            scene=RBACPermission.APP_CREATE_AND_MANAGEMENT,
            resource_type=RBACResourceScope.APP,
            resource_id="app-1",
        )
    else:
        check_access.assert_not_called()
