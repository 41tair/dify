"""Trigger capability failures exercise the real HTTP, SQL and daemon boundaries."""

import json
from contextvars import Context
from http import HTTPStatus
from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import Engine

from controllers.trigger.trigger import trigger_endpoint
from models.base import TypeBase
from models.trigger import TriggerSubscription
from tests.unit_tests.controllers.console.workspace import test_trigger_oauth_client, test_trigger_subscription_builder
from tests.unit_tests.controllers.console.workspace.test_trigger_oauth_client import _Harness
from tests.unit_tests.controllers.console.workspace.test_trigger_subscription_builder import _Daemon
from tests.unit_tests.controllers.console.workspace.test_trigger_subscription_query import _add_subscription

application_redis = test_trigger_oauth_client.application_redis
harness = test_trigger_oauth_client.harness
daemon = test_trigger_subscription_builder.daemon


@pytest.fixture
def endpoint_harness(harness: _Harness) -> _Harness:
    harness.app.add_url_rule("/triggers/plugin/<string:endpoint_id>", view_func=trigger_endpoint, methods=["POST"])
    return harness


@pytest.mark.parametrize("endpoint_id", ["not-a-uuid", "123e4567-e89b-12d3-a456-426614174000"])
def test_invalid_endpoint_preserves_json_error_contract(endpoint_id: str) -> None:
    app = Flask(__name__)
    app.add_url_rule("/triggers/plugin/<string:endpoint_id>", view_func=trigger_endpoint, methods=["POST"])

    response = app.test_client().post(f"/triggers/plugin/{endpoint_id}", json={})

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.data == b'{"error":"Endpoint not found"}'
    assert response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "no-store"


def test_subscription_query_failure_preserves_text_error_without_plugin_lookup(
    endpoint_harness: _Harness, daemon: _Daemon, sqlite_engine: Engine
) -> None:
    TypeBase.metadata.tables[TriggerSubscription.__tablename__].drop(sqlite_engine)

    response = endpoint_harness.client.post(f"/triggers/plugin/{uuid4()}", json={})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.data == b"Failed to get subscription by endpoint"
    assert response.content_type == "text/html; charset=utf-8"
    assert daemon.requests == []


def test_provider_load_failure_preserves_text_error_after_subscription_transaction_closes(
    endpoint_harness: _Harness, daemon: _Daemon
) -> None:
    subscription = _add_subscription(endpoint_harness)
    daemon.status = HTTPStatus.SERVICE_UNAVAILABLE

    response = Context().run(endpoint_harness.client.post, f"/triggers/plugin/{subscription.endpoint_id}", json={})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.data == b"Failed to get subscription by endpoint"
    assert response.content_type == "text/html; charset=utf-8"
    assert len(daemon.requests) == 1
    assert daemon.requests[0].method == "GET"
    assert not daemon.requests[0].open_transactions


@pytest.mark.parametrize(
    ("error_type", "expected_status", "expected_body"),
    [
        pytest.param("PluginNotFoundError", HTTPStatus.NOT_FOUND, b"Trigger provider not found", id="plugin-not-found"),
        pytest.param(
            "PluginDaemonInternalServerError",
            HTTPStatus.INTERNAL_SERVER_ERROR,
            b"Failed to get subscription by endpoint",
            id="daemon-failure",
        ),
    ],
)
def test_provider_metadata_daemon_errors_reach_http_mapping_after_subscription_transaction_closes(
    endpoint_harness: _Harness,
    daemon: _Daemon,
    error_type: str,
    expected_status: HTTPStatus,
    expected_body: bytes,
) -> None:
    subscription = _add_subscription(endpoint_harness)
    daemon.get_response_code = -500
    daemon.get_response_message = json.dumps({"error_type": error_type, "message": "provider unavailable"})

    response = Context().run(endpoint_harness.client.post, f"/triggers/plugin/{subscription.endpoint_id}", json={})

    assert response.status_code == expected_status
    assert response.data == expected_body
    assert response.content_type == "text/html; charset=utf-8"
    assert len(daemon.requests) == 1
    assert daemon.requests[0].method == "GET"
    assert not daemon.requests[0].open_transactions


def test_provider_rejection_keeps_redacted_client_error(endpoint_harness: _Harness, daemon: _Daemon) -> None:
    """An explicit provider rejection is a 400 without exposing its diagnostic."""
    subscription = _add_subscription(endpoint_harness)
    daemon.response_code = 1
    daemon.response_message = "private test diagnostic"
    daemon.response_data = None

    response = Context().run(endpoint_harness.client.post, f"/triggers/plugin/{subscription.endpoint_id}", json={})

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.get_json() == {
        "error": "Endpoint processing failed",
        "message": "Invalid webhook request or plugin response.",
    }


def test_invalid_persisted_provider_is_load_failure_not_missing_plugin(
    endpoint_harness: _Harness, daemon: _Daemon
) -> None:
    subscription = _add_subscription(endpoint_harness, provider_id="not/a/valid/provider")

    response = Context().run(endpoint_harness.client.post, f"/triggers/plugin/{subscription.endpoint_id}", json={})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.data == b"Failed to get subscription by endpoint"
    assert response.content_type == "text/html; charset=utf-8"
    assert daemon.requests == []


def test_persisted_dispatch_preserves_raw_request_and_binary_response(
    endpoint_harness: _Harness, daemon: _Daemon
) -> None:
    """A valid subscription must dispatch the original bytes and keep repeated plugin headers."""
    subscription = _add_subscription(endpoint_harness)
    raw_response = b"HTTP/1.1 202 Accepted\r\nSet-Cookie: a=1\r\nSet-Cookie: b=2\r\n\r\n\xffok"
    daemon.response_data = {"user_id": "plugin", "events": [], "response": raw_response.hex()}
    path = f"/triggers/plugin/{subscription.endpoint_id}?challenge=abc?"

    response = Context().run(endpoint_harness.client.post, path, data=b"\x00\xff")

    assert response.status_code == HTTPStatus.ACCEPTED
    assert response.headers.getlist("Set-Cookie") == ["a=1", "b=2"]
    assert "Content-Type" not in response.headers
    assert response.data == b"\xffok"
    assert [sent.method for sent in daemon.requests] == ["GET", "POST"]
    assert all(not sent.open_transactions for sent in daemon.requests)
    sent = daemon.requests[-1]
    assert sent.path == f"/plugin/{endpoint_harness.tenant_id}/dispatch/trigger/dispatch_event"
    assert sent.headers["X-Plugin-Unique-Identifier"] == daemon.provider["plugin_unique_identifier"]
    data = sent.payload["data"]
    assert isinstance(data, dict)
    raw_request = data["raw_http_request"]
    assert isinstance(raw_request, str)
    assert bytes.fromhex(raw_request).startswith(f"POST {path} HTTP/1.1\r\n".encode())
    assert bytes.fromhex(raw_request).endswith(b"\r\n\r\n\x00\xff")


@pytest.mark.parametrize("encoded", ["invalid-hex", b"invalid-http".hex(), b"HTTP/1.1 700 Invalid\r\n\r\n".hex()])
def test_malformed_dispatch_response_preserves_daemon_error(
    endpoint_harness: _Harness, daemon: _Daemon, encoded: str
) -> None:
    """A malformed daemon response fails before event publication and exposes no diagnostics."""
    subscription = _add_subscription(endpoint_harness)
    daemon.response_data = {"user_id": "plugin", "events": ["push"], "response": encoded}

    response = Context().run(endpoint_harness.client.post, f"/triggers/plugin/{subscription.endpoint_id}")

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.get_json() == {"error": "Internal server error"}
