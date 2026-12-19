"""Plugin challenges and workflow publication exercise the real daemon and Celery transports."""

from contextvars import Context

from celery import Celery
from kombu.simple import SimpleQueue

from core.plugin.impl.trigger import PluginTriggerClient
from enums.credentials import CredentialType
from services.trigger.builder_entities import SubscriptionBuilder
from services.trigger.endpoint_contracts import TriggerEndpointRequest, TriggerEndpointResponse
from services.trigger.endpoint_gateway import PluginTriggerEndpointGateway, enqueue_triggered_workflows
from services.trigger.provider_loader import PluginTriggerProviderLoader
from services.workflow.entities import PluginTriggerDispatchData
from tasks.trigger_processing_tasks import TRIGGER_QUEUE, dispatch_triggered_workflows_async
from tests.unit_tests.controllers.console.workspace import test_trigger_oauth_client, test_trigger_subscription_builder
from tests.unit_tests.controllers.console.workspace.test_trigger_oauth_client import _PROVIDER, _Harness
from tests.unit_tests.controllers.console.workspace.test_trigger_subscription_builder import _Daemon

application_redis = test_trigger_oauth_client.application_redis
harness = test_trigger_oauth_client.harness
daemon = test_trigger_subscription_builder.daemon


def test_draft_challenge_never_sends_saved_credentials_or_dispatches_events(harness: _Harness, daemon: _Daemon) -> None:
    """A live draft sends only its public challenge fields to the pinned plugin and returns its response."""
    draft = SubscriptionBuilder(
        id="draft",
        endpoint_id="draft",
        tenant_id=harness.tenant_id,
        user_id=harness.account_id,
        provider_id=_PROVIDER,
        parameters={"event": "push"},
        properties={"repository": "dify"},
        credentials={"token": "private"},
        credential_type=CredentialType.API_KEY,
        expires_at=-1,
    )
    raw = b"GET /challenge HTTP/1.1\r\n\r\n"
    request = TriggerEndpointRequest(raw, "GET", "https://example.test/challenge", (), b"")
    daemon.response_data = {
        "user_id": "plugin-user",
        "events": ["push"],
        "response": b"HTTP/1.1 200 OK\r\nX-Trace: value\r\n\r\nchallenge".hex(),
    }
    gateway = PluginTriggerEndpointGateway(providers=PluginTriggerProviderLoader(client=PluginTriggerClient()))

    response = Context().run(gateway.validate, builder=draft, read_request=lambda: request)

    assert response == TriggerEndpointResponse(200, (("X-Trace", "value"),), b"challenge")
    sent = daemon.requests[-1]
    assert sent.path == f"/plugin/{draft.tenant_id}/dispatch/trigger/dispatch_event"
    assert sent.headers["X-Plugin-Unique-Identifier"] == daemon.provider["plugin_unique_identifier"]
    assert sent.payload["data"] == {
        "provider": "github",
        "subscription": {"endpoint": "draft", "expires_at": -1, "parameters": {}, "properties": draft.properties},
        "credentials": {},
        "credential_type": "unauthorized",
        "raw_http_request": raw.hex(),
    }


def test_enqueue_triggered_workflows_publishes_worker_payload_to_existing_queue() -> None:
    data = PluginTriggerDispatchData(
        user_id="plugin-user",
        tenant_id="tenant-id",
        endpoint_id="endpoint-id",
        provider_id="langgenius/github/github",
        subscription_id="subscription-id",
        timestamp=1234567890,
        events=["push", "push"],
        request_id="trigger_request_1234567890_abcdef012345",
    )
    previous_app = dispatch_triggered_workflows_async.app
    celery_app = Celery("trigger-endpoint-publisher-test", broker="memory://", set_as_current=False)
    celery_app.conf.update(task_always_eager=False, task_serializer="json")
    celery_app.set_current()
    try:
        with celery_app.connection_for_write() as connection:
            with SimpleQueue(connection.channel(), TRIGGER_QUEUE) as queue:
                queue.clear()
                try:
                    enqueue_triggered_workflows(data)

                    message = queue.get(block=False)
                    assert message.headers["task"] == dispatch_triggered_workflows_async.name
                    assert message.delivery_info["routing_key"] == TRIGGER_QUEUE
                    assert message.content_type == "application/json"
                    assert message.payload[0] == [data.model_dump(mode="json")]
                    assert message.payload[1] == {}
                    message.ack()
                    assert queue.qsize() == 0
                finally:
                    queue.clear()
    finally:
        previous_app.set_current()
        celery_app.close()
