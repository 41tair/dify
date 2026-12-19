"""Exercise collaboration metrics through Socket.IO's real lifecycle dispatch."""

from collections.abc import Callable, Iterator
from contextlib import closing
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
import socketio
from engineio.socket import Socket
from flask import Flask
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Gauge, Histogram, InMemoryMetricReader, Metric, Sum
from socketio.packet import ACK, CONNECT_ERROR, Packet
from werkzeug.test import EnvironBuilder

from controllers.console.socketio import workflow
from enums.account import TenantAccountRole
from extensions.ext_application_services import ApplicationServices
from extensions.ext_redis import RedisClientWrapper
from extensions.otel import workflow_collaboration
from extensions.otel.workflow_collaboration import WorkflowCollaborationMetrics
from libs.passport import PassportService
from repositories.workflow_collaboration_repository import WorkflowCollaborationRepository
from services.errors.billing import BillingUpstreamUnavailableError
from services.workflow.collaboration_contracts import WorkflowCollaborationNotEntitledError, WorkflowPageResume
from tests.helpers.unit.model_factories import make_account, make_tenant

PAGE_ID = "97b8e908-8f47-4ad8-95d9-f8ebe3da8218"


@pytest.fixture
def collaboration_server(
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
    config_overrides: Callable[..., None],
) -> Iterator[tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader]]:
    """Initialize app-owned metrics for registered handlers while replacing only transports and metric export."""
    config_overrides(ENABLE_OTEL=True)
    app = Flask(__name__)
    server = workflow.sio
    manager = socketio.Manager()
    manager.set_server(server)
    monkeypatch.setattr(server, "manager", manager)
    monkeypatch.setattr(server, "environ", {})
    monkeypatch.setattr(server, "app", app, raising=False)
    monkeypatch.setattr(server.eio, "sockets", {})
    app.extensions["application_services"] = application_service_graph

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(workflow_collaboration, "get_meter", provider.get_meter)
    workflow_collaboration.init_workflow_collaboration_metrics(app)
    metrics = app.extensions["workflow_collaboration_metrics"]
    assert isinstance(metrics, WorkflowCollaborationMetrics)
    try:
        yield server, metrics, reader
    finally:
        provider.shutdown()


def _read_metrics(reader: InMemoryMetricReader) -> dict[str, Metric]:
    """Collect the real SDK instruments and return their exported values by metric name."""
    data = reader.get_metrics_data()
    assert data is not None
    return {
        metric.name: metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def _assert_single_event(metrics: dict[str, Metric], event: str, outcome: str) -> None:
    """Require exactly one completed handler observation and no compatibility-retry error series."""
    attributes = {"event": event, "event_type": "none", "outcome": outcome}
    events = metrics["dify.collaboration.events"].data
    assert isinstance(events, Sum)
    assert len(events.data_points) == 1
    assert events.data_points[0].attributes == attributes
    assert events.data_points[0].value == 1

    duration = metrics["dify.collaboration.event_duration"].data
    assert isinstance(duration, Histogram)
    assert len(duration.data_points) == 1
    assert duration.data_points[0].attributes == attributes
    assert duration.data_points[0].count == 1

    connections = metrics["dify.collaboration.connections"].data
    assert isinstance(connections, Gauge)
    assert connections.data_points[0].value == 0


def test_connect_without_auth_payload_records_one_rejection(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
) -> None:
    """A tokenless client omitting auth is rejected once without an argument-compatibility error."""
    server, _, reader = collaboration_server
    eio_sid = "connect-without-auth"
    transport = Socket(server.eio, eio_sid)
    server.eio.sockets[eio_sid] = transport
    builder = EnvironBuilder(path="/socket.io")
    try:
        server.environ[eio_sid] = builder.get_environ()
    finally:
        builder.close()

    assert server.handlers["/"]["connect"] is workflow.socket_connect
    server._handle_connect(eio_sid, "/", None)

    response = Packet(encoded_packet=transport.queue.get_nowait().data)
    assert response.packet_type == CONNECT_ERROR
    assert server.manager.sid_from_eio_sid(eio_sid, "/") is None
    _assert_single_event(_read_metrics(reader), "connect", "rejected")


@pytest.mark.parametrize("can_edit", [True, False])
def test_connect_saves_only_authenticated_editor_fields(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
    can_edit: bool,
    config_overrides: Callable[..., None],
) -> None:
    server, _, _ = collaboration_server
    config_overrides(RBAC_ENABLED=False)
    user = make_account(
        account_id="u-1",
        name="Jane",
        tenant=make_tenant(tenant_id="t-1"),
        role=TenantAccountRole.EDITOR if can_edit else TenantAccountRole.NORMAL,
    )
    user.avatar = "avatar.png"
    services = workflow.application_services_for(workflow.sio.app)
    monkeypatch.setattr(workflow, "extract_access_token", lambda _request: "token")
    monkeypatch.setattr(PassportService, "verify", lambda _self, _token: {"user_id": "u-1"})
    monkeypatch.setattr(services.accounts.identity, "load_user", lambda _id: user)
    save = Mock()
    monkeypatch.setattr(server, "save_session", save)
    with closing(EnvironBuilder(path="/socket.io")) as builder:
        assert workflow.socket_connect("sid-1", builder.get_environ()) is can_edit
    if can_edit:
        save.assert_called_once_with(
            "sid-1", {"user_id": "u-1", "username": "Jane", "avatar": "avatar.png", "tenant_id": "t-1"}
        )
    else:
        save.assert_not_called()


def test_user_connect_returns_ack_when_billing_is_unavailable(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Billing failures return a 503 ACK to the client."""
    server, _, reader = collaboration_server
    eio_sid = "billing-unavailable"
    transport = Socket(server.eio, eio_sid)
    server.eio.sockets[eio_sid] = transport
    sid = server.manager.connect(eio_sid, "/")

    def billing_unavailable(*_args: object, **_kwargs: object) -> None:
        raise BillingUpstreamUnavailableError("billing unavailable")

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        billing_unavailable,
    )

    server._handle_event_internal(server, sid, eio_sid, ["user_connect", {"workflow_id": "wf-1"}], "/", 42)

    response = Packet(encoded_packet=transport.queue.get_nowait().data)
    assert response.packet_type == ACK
    assert response.id == 42
    assert response.data == [{"msg": "collaboration_unavailable"}, 503]
    _assert_single_event(_read_metrics(reader), "user_connect", "error")


def test_user_connect_distinguishes_plan_rejection_from_missing_access(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _, _ = collaboration_server

    def not_entitled(*_args: object, **_kwargs: object) -> None:
        raise WorkflowCollaborationNotEntitledError

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        not_entitled,
    )
    assert server.handlers["/"]["user_connect"]("sid-1", {"workflow_id": "wf-1"}) == ({"msg": "not_entitled"}, 403)

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        lambda *_args, **_kw: None,
    )
    assert server.handlers["/"]["user_connect"]("sid-1", {"workflow_id": "wf-1"}) == ({"msg": "unauthorized"}, 401)


@pytest.mark.parametrize("with_resume", [False, True])
def test_user_connect_accepts_legacy_and_page_resume_payloads(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
    with_resume: bool,
) -> None:
    server, _, _ = collaboration_server
    page_id = uuid4()
    payload: dict[str, object] = {"workflow_id": "wf-1"}
    if with_resume:
        payload["resume"] = {"page_id": str(page_id), "sequence": 2}
    expected_resume = WorkflowPageResume(page_id.hex, 2) if with_resume else None

    def admit(workflow_id: str, sid: str, *, resume: WorkflowPageResume | None) -> tuple[str, bool]:
        assert (workflow_id, sid, resume) == ("wf-1", "sid-1", expected_resume)
        return "u-1", True

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        admit,
    )

    assert server.handlers["/"]["user_connect"]("sid-1", payload) == {
        "msg": "connected",
        "user_id": "u-1",
        "sid": "sid-1",
        "isLeader": True,
    }


@pytest.mark.parametrize(
    ("page_id", "sequence"),
    [
        pytest.param("invalid", 1, id="invalid-page-id"),
        pytest.param(PAGE_ID, 0, id="zero-sequence"),
        pytest.param(PAGE_ID, "1", id="string-sequence"),
        pytest.param(PAGE_ID, True, id="boolean-sequence"),
    ],
)
def test_user_connect_rejects_invalid_page_resume_before_admission(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
    page_id: str,
    sequence: object,
) -> None:
    server, _, _ = collaboration_server

    def unexpected_join(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Malformed page resume reached admission")

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        unexpected_join,
    )
    payload = {"workflow_id": "wf-1", "resume": {"page_id": page_id, "sequence": sequence}}

    assert server.handlers["/"]["user_connect"]("sid-1", payload) == ({"msg": "invalid resume"}, 400)


def test_user_connect_does_not_hide_unrelated_errors(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _, _ = collaboration_server

    def unexpected_error(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unexpected error")

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration,
        "authorize_and_join_workflow_room",
        unexpected_error,
    )

    with pytest.raises(RuntimeError, match="unexpected error"):
        server.handlers["/"]["user_connect"]("sid-1", {"workflow_id": "wf-1"})


def test_disconnect_with_reason_records_one_success(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    redis_transport: tuple[RedisClientWrapper, MagicMock],
) -> None:
    """A reason-bearing disconnect executes real cleanup once and removes the worker's live connection."""
    server, metrics, reader = collaboration_server
    eio_sid = "disconnect-with-reason"
    sid = server.manager.connect(eio_sid, "/")
    assert isinstance(sid, str)
    metrics.connected(sid)

    assert server.handlers["/"]["disconnect"] is workflow.handle_disconnect
    server._handle_disconnect(eio_sid, "/", server.reason.PING_TIMEOUT)

    redis_transport[1].assert_called_once_with(
        "GET", WorkflowCollaborationRepository.sid_key(sid), keys=[WorkflowCollaborationRepository.sid_key(sid)]
    )
    assert not server.manager.is_connected(sid, "/")
    _assert_single_event(_read_metrics(reader), "disconnect", "success")


@pytest.mark.parametrize("otel_enabled", [True, False])
def test_disconnect_type_error_is_not_retried(
    collaboration_server: tuple[socketio.Server, WorkflowCollaborationMetrics, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    otel_enabled: bool,
) -> None:
    """A cleanup TypeError propagates after one call, regardless of instrumentation."""
    server, metrics, reader = collaboration_server
    config_overrides(ENABLE_OTEL=otel_enabled)
    eio_sid = "disconnect-cleanup-error"
    sid = server.manager.connect(eio_sid, "/")
    assert isinstance(sid, str)
    metrics.connected(sid)
    failure = TypeError("cleanup failed after partial work")
    calls: list[str] = []

    def cleanup(disconnected_sid: str) -> None:
        calls.append(disconnected_sid)
        if len(calls) == 1:
            raise failure

    monkeypatch.setattr(
        workflow.application_services_for(workflow.sio.app).workflow_collaboration, "disconnect_session", cleanup
    )

    with pytest.raises(TypeError) as caught:
        server._handle_disconnect(eio_sid, "/", server.reason.CLIENT_DISCONNECT)

    assert caught.value is failure
    assert calls == [sid]
    if otel_enabled:
        _assert_single_event(_read_metrics(reader), "disconnect", "error")
