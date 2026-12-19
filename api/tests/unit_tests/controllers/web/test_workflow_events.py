"""Published Web run access, migration provenance and SSE behavior."""

import json
from collections.abc import Generator
from dataclasses import replace

import pytest
from flask import Flask
from sqlalchemy.orm import Session

from adapters import workflow_replay
from controllers.common.errors import InvalidArgumentError, NotFoundError
from controllers.web.workflow_events import WorkflowEventsApi
from domain.human_input.recipients import HumanInputSurface
from enums.app import AppMode
from enums.creator import CreatorUserRole
from models.enums import ConversationFromSource, EndUserType
from models.model import Conversation, EndUser, Message
from tests.helpers.unit.web_passport import passport_app, passport_user
from tests.helpers.unit.workflow_events import RUN_ID, persist_run

pytestmark = pytest.mark.usefixtures("workflow_event_services")


@pytest.mark.parametrize("case", ["missing", "tenant", "app", "account", "stranger"])
def test_hidden_run(app: Flask, sqlite_session: Session, case: str) -> None:
    if case != "missing":
        persist_run(
            sqlite_session,
            tenant_id="foreign" if case == "tenant" else "tenant-1",
            app_id="foreign" if case == "app" else "app-1",
            role=CreatorUserRole.ACCOUNT if case == "account" else CreatorUserRole.END_USER,
            creator="foreign" if case == "stranger" else "eu-1",
        )
    with app.test_request_context("/"), pytest.raises(NotFoundError) as denied:
        WorkflowEventsApi().get(passport_app(AppMode.WORKFLOW), passport_user(), RUN_ID)
    reason = {"account": "not created by end user", "stranger": "not owned by the current end user"}.get(
        case, "not found"
    )
    assert denied.value.description == f"WorkflowRun {reason}, id={RUN_ID}"


def test_migrated_conversation_replays_original_creator_only_to_current_owner(
    app: Flask, sqlite_session: Session
) -> None:
    guest = EndUser(
        id="guest", app_id="app-1", tenant_id="tenant-1", type=EndUserType.BROWSER, session_id="guest-session"
    )
    owner = EndUser(
        id="eu-1",
        app_id="app-1",
        tenant_id="tenant-1",
        type=EndUserType.BROWSER,
        session_id="new-session",
        account_id="account",
    )
    conversation = Conversation(
        id="conversation",
        app_id="app-1",
        mode=AppMode.ADVANCED_CHAT,
        name="Transferred",
        from_source=ConversationFromSource.API,
        from_end_user_id=owner.id,
    )
    message = Message(
        app_id="app-1",
        conversation_id=conversation.id,
        workflow_run_id=RUN_ID,
        query="Question",
        message={},
        answer="Answer",
        currency="USD",
        from_source=ConversationFromSource.API,
        from_end_user_id=guest.id,
    )
    sqlite_session.add_all([guest, owner, conversation, message])
    persist_run(sqlite_session, creator="guest", finished=True)
    with app.test_request_context("/?include_state_snapshot=true"):
        api = WorkflowEventsApi()
        web = passport_app(AppMode.ADVANCED_CHAT)
        with pytest.raises(NotFoundError):
            api.get(web, replace(passport_user(), id="guest"), RUN_ID)
        response = api.get(web, passport_user(), RUN_ID)
    assert response.mimetype == "text/event-stream"
    assert response.headers["Cache-Control"] == "no-cache"
    assert response.headers["Connection"] == "keep-alive"
    (frame,) = response.get_data(as_text=True).strip().split("\n\n")
    event = json.loads(frame.removeprefix("data: "))
    assert event["event"] == "workflow_finished"
    assert event["data"]["created_by"] == {"id": "guest", "user": "guest-session"}


@pytest.mark.parametrize("finished", [True, False])
def test_web_checks_mode_only_for_active_runs(app: Flask, sqlite_session: Session, finished: bool) -> None:
    persist_run(sqlite_session, finished=finished)
    with app.test_request_context("/"):
        if finished:
            response = WorkflowEventsApi().get(passport_app(AppMode.CHAT), passport_user(), RUN_ID)
            event = json.loads(response.get_data(as_text=True).removeprefix("data: "))
            assert event["data"]["created_by"] == {"id": "eu-1"}
        else:
            with pytest.raises(InvalidArgumentError):
                WorkflowEventsApi().get(passport_app(AppMode.CHAT), passport_user(), RUN_ID)


@pytest.mark.parametrize("keep_open", [True, False])
def test_snapshot_receives_web_surface_and_pause_policy(
    app: Flask, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, keep_open: bool
) -> None:
    persist_run(sqlite_session)

    def replay(**kwargs: object) -> Generator[str]:
        assert kwargs["human_input_surface"] == HumanInputSurface.WEB_APP
        assert kwargs["close_on_pause"] is not keep_open
        yield "ping"

    monkeypatch.setattr(workflow_replay, "build_workflow_event_stream", replay)
    with app.test_request_context(f"/?include_state_snapshot=TRUE&continue_on_pause={keep_open}"):
        response = WorkflowEventsApi().get(passport_app(AppMode.WORKFLOW), passport_user(), RUN_ID)
    assert response.get_data(as_text=True) == "event: ping\n\n"


@pytest.mark.parametrize("keep_open", [False, True])
def test_live_web_disconnect_closes_subscription(
    keep_open: bool, app: Flask, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    persist_run(sqlite_session)
    closed = []

    def live(mode: AppMode, run_id: str, *, terminal_events: object) -> Generator[str]:
        assert (mode, run_id, terminal_events) == (
            AppMode.WORKFLOW,
            RUN_ID,
            ["workflow_finished"] if keep_open else None,
        )
        try:
            yield "ping"
            pytest.fail("Disconnected client consumed another frame")
        finally:
            closed.append(True)

    monkeypatch.setattr(workflow_replay.WorkflowTopics, "retrieve_events", live)
    with app.test_request_context(f"/?continue_on_pause={keep_open}"):
        response = WorkflowEventsApi().get(passport_app(AppMode.WORKFLOW), passport_user(), RUN_ID)
    assert next(response.iter_encoded()) == b"event: ping\n\n"
    response.close()
    assert closed == [True]
