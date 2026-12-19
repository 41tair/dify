"""OpenAPI workflow reconnects consume a detached caller before SSE iteration."""

import json
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import replace

import pytest
from flask import Flask
from sqlalchemy.orm import Session
from werkzeug.exceptions import NotFound, UnprocessableEntity

from adapters.workflow_topics import WorkflowTopics
from controllers.openapi._errors import RunNotFound
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.workflow_events import OpenApiWorkflowEventsApi, WorkflowEventsQuery
from enums.app import AppMode
from enums.creator import CreatorUserRole
from libs.broadcast_channel.exc import SubscriptionClosedError
from tests.helpers.unit.model_factories import make_account
from tests.helpers.unit.workflow_events import RUN_ID, persist_run

pytestmark = pytest.mark.usefixtures("workflow_event_services")

CALLER = AppCallerContext(
    tenant_id="tenant-1",
    app_id="app-1",
    app_mode=AppMode.WORKFLOW,
    caller_id="acct-1",
    caller_role=CreatorUserRole.ACCOUNT,
)


def _handler(api: OpenApiWorkflowEventsApi) -> Callable[..., Iterable[str]]:
    """Return the bare view the contract decorator attaches as ``__handler__``.

    ``__handler__`` is injected at decoration time, so it is absent from the
    static type of the decorated view; narrow it once here instead of at every
    call site.
    """
    handler = vars(api.get).get("__handler__")
    assert callable(handler)
    return handler


def _events(
    ctx: AppCallerContext = CALLER, *, run_id: str = RUN_ID, snapshot: bool = False, keep_open: bool = False
) -> Iterable[str]:
    api = OpenApiWorkflowEventsApi()
    return _handler(api)(
        api,
        ctx,
        ctx.app_id,
        run_id,
        query=WorkflowEventsQuery(include_state_snapshot=snapshot, continue_on_pause=keep_open),
    )


def test_mode_checked_before_uuid(app: Flask) -> None:
    with app.test_request_context("/"):
        with pytest.raises(UnprocessableEntity, match="mode_not_supported_for_event_reconnect"):
            _events(replace(CALLER, app_mode=AppMode.CHAT), run_id="invalid")
        with pytest.raises(RunNotFound):
            _events(run_id="invalid")


@pytest.mark.parametrize("case", ["missing", "tenant", "app", "role", "actor"])
def test_only_original_caller_may_reconnect(app: Flask, sqlite_session: Session, case: str) -> None:
    if case != "missing":
        persist_run(
            sqlite_session,
            app_id="other" if case == "app" else CALLER.app_id,
            tenant_id="other" if case == "tenant" else CALLER.tenant_id,
            creator="other" if case == "actor" else CALLER.caller_id,
            role=CreatorUserRole.END_USER if case == "role" else CALLER.caller_role,
            finished=True,
        )
    with app.test_request_context("/"), pytest.raises(NotFound, match="Workflow run not found"):
        _events()


def test_finished_account_event_is_detached(app: Flask, sqlite_session: Session) -> None:
    sqlite_session.add(make_account(account_id=CALLER.caller_id))
    persist_run(sqlite_session, creator=CALLER.caller_id, role=CALLER.caller_role, finished=True)
    with app.test_request_context("/"):
        stream = _events(snapshot=True)
    (frame,) = stream
    payload = json.loads(frame.removeprefix("data: "))
    assert payload["event"] == "workflow_finished"
    assert payload["data"]["created_by"] == {"id": "acct-1", "email": "test@example.com", "name": "Test User"}


@pytest.mark.parametrize("keep_open", [True, False])
def test_end_user_live_stream_closes_on_disconnect(
    app: Flask, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, keep_open: bool
) -> None:
    persist_run(sqlite_session)
    closed = []

    def live(mode: AppMode, run_id: str, *, terminal_events: object) -> Generator[str]:
        assert (mode, run_id, terminal_events) == (AppMode.WORKFLOW, RUN_ID, [] if keep_open else None)
        try:
            yield "ping"
            pytest.fail("Unexpected read after disconnect")
        finally:
            closed.append(True)

    monkeypatch.setattr(WorkflowTopics, "retrieve_events", live)
    with app.test_request_context("/"):
        stream = _events(replace(CALLER, caller_id="eu-1", caller_role=CreatorUserRole.END_USER), keep_open=keep_open)
    assert isinstance(stream, Generator)
    assert next(stream) == "event: ping\n\n"
    stream.close()
    assert closed == [True]


def test_snapshot_replays_before_buffered_events_and_closes_topic(
    app: Flask, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    persist_run(sqlite_session, creator=CALLER.caller_id, role=CALLER.caller_role)
    closed = []

    class Topic:
        sent = False

        @contextmanager
        def subscribe(self) -> Generator["Topic"]:
            try:
                yield self
            finally:
                closed.append(True)

        def receive(self, *, timeout: int) -> bytes:
            assert timeout > 0
            if self.sent:
                raise SubscriptionClosedError()
            self.sent = True
            return b'{"event":"workflow_finished","task_id":"task"}'

    monkeypatch.setattr(WorkflowTopics, "get_response_topic", lambda *_args: Topic())
    with app.test_request_context("/"):
        stream = _events(snapshot=True)
    ping, start, finish = stream
    assert ping == "event: ping\n\n"
    assert json.loads(start.removeprefix("data: "))["event"] == "workflow_started"
    assert json.loads(finish.removeprefix("data: "))["event"] == "workflow_finished"
    assert closed == [True]
