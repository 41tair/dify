"""Exercise the public callback use case without Flask, Redis, SQL or a broker."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import override

import pytest

from enums.credentials import CredentialType, PermissionEnum
from services.trigger.builder_entities import RequestLog, SubscriptionBuilder
from services.trigger.endpoint_contracts import (
    TriggerEndpointDispatch,
    TriggerEndpointEventNotFoundError,
    TriggerEndpointRequest,
    TriggerEndpointResponse,
)
from services.trigger.endpoint_service import TriggerEndpointService
from services.trigger.subscription_service import TriggerSubscriptionSnapshot
from services.workflow.entities import PluginTriggerDispatchData

_REQUEST = TriggerEndpointRequest(b"POST / HTTP/1.1\r\n\r\nverify", "POST", "https://example.test/", (), b"verify")
_RESPONSE = TriggerEndpointResponse(202, (("X-Trace", "first"), ("X-Trace", "second")), b"accepted")
_FAILURE = TriggerEndpointResponse(500, (), b"failed")
_SUBSCRIPTION = TriggerSubscriptionSnapshot(
    id="subscription",
    tenant_id="tenant",
    user_id="owner",
    name="subscription",
    endpoint_id="endpoint",
    provider_id="org/plugin/provider",
    credential_type=CredentialType.API_KEY,
    credentials={},
    properties={},
    parameters={},
    credential_expires_at=-1,
    expires_at=-1,
    visibility=PermissionEnum.ALL_TEAM,
)


@dataclass
class _Store:
    subscription: TriggerSubscriptionSnapshot | None = None
    draft: SubscriptionBuilder | None = None
    logs: list[RequestLog] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)
    published: list[PluginTriggerDispatchData] = field(default_factory=list)

    def get_by_endpoint(self, *, endpoint_id: str) -> TriggerSubscriptionSnapshot | None:
        assert endpoint_id == "endpoint"
        self.operations.append("subscription")
        return self.subscription

    def get(self, *, subscription_id: str) -> SubscriptionBuilder | None:
        assert subscription_id == "endpoint"
        self.operations.append("draft")
        return self.draft

    def append_log(self, *, log: RequestLog) -> None:
        self.operations.append("log")
        self.logs.append(log)

    def persist_request(self, request_id: str, raw_request: bytes) -> None:
        assert raw_request == _REQUEST.raw
        self.operations.append(f"raw:{request_id}")

    def persist_payload(self, request_id: str, payload: Mapping[str, object]) -> None:
        assert payload == {"count": 0}
        self.operations.append(f"payload:{request_id}")

    def publish(self, data: PluginTriggerDispatchData) -> None:
        self.operations.append("publish")
        self.published.append(data)


@dataclass
class _Plugin:
    events: tuple[str, ...] = ()
    reject: bool = False

    def dispatch(
        self, *, subscription: TriggerSubscriptionSnapshot, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointDispatch:
        assert subscription == _SUBSCRIPTION
        assert read_request() == _REQUEST
        return TriggerEndpointDispatch(_RESPONSE, "plugin-user", self.events, {"count": 0}, frozenset({"push"}))

    def validate(
        self, *, builder: SubscriptionBuilder, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointResponse:
        assert builder.endpoint_id == "endpoint"
        assert read_request() == _REQUEST
        if self.reject:
            raise ValueError("private diagnostic")
        return _RESPONSE


def _service(store: _Store, plugin: _Plugin) -> TriggerEndpointService:
    return TriggerEndpointService(
        subscriptions=store, builders=store, requests=store, provider=plugin, publish=store.publish
    )


def _draft(endpoint: str) -> SubscriptionBuilder:
    return SubscriptionBuilder(
        id="endpoint",
        endpoint_id=endpoint,
        tenant_id="tenant",
        user_id="owner",
        provider_id="org/plugin/provider",
        parameters={},
        properties={},
        credentials={"token": "secret"},
        expires_at=-1,
    )


@pytest.mark.parametrize("draft", [None, _draft("another")])
def test_unresolved_capability_skips_body_and_dispatch(draft: SubscriptionBuilder | None) -> None:
    """Absent or mismatched draft capabilities must not consume the request body."""
    store = _Store(draft=draft)
    result = _service(store, _Plugin()).process("endpoint", lambda: pytest.fail("unexpected read"), _FAILURE)
    assert result is None
    assert store.operations == ["subscription", "draft"]


@pytest.mark.parametrize("reject", [False, True])
# spec: trigger-subscriptions/temporary-endpoint-records-validation-challenges-before-build
def test_validation_logs_the_returned_exchange_without_publication(reject: bool) -> None:
    """A matched draft logs either the provider response or the public failure, never a production event."""
    store = _Store(draft=_draft("endpoint"))
    result = _service(store, _Plugin(reject=reject)).process("endpoint", lambda: _REQUEST, _FAILURE)
    assert result == (_FAILURE if reject else _RESPONSE)
    assert store.operations == ["subscription", "draft", "log"]
    (log,) = store.logs
    assert log.endpoint == "endpoint"
    assert log.request == {"method": "POST", "url": _REQUEST.url, "headers": {}, "data": "verify"}
    assert log.response == {
        "status_code": result.status_code,
        "headers": {} if reject else {"X-Trace": "first"},
        "data": result.body.decode(),
    }


def test_persisted_subscription_wins_and_publishes_duplicate_events_once() -> None:
    """Preserve plugin event order and trusted ownership, storing both inputs before publishing."""
    store = _Store(subscription=_SUBSCRIPTION, draft=_draft("endpoint"))
    service = _service(store, _Plugin(events=("push", "push")))
    assert service.process("endpoint", lambda: _REQUEST, _FAILURE) == _RESPONSE
    (data,) = store.published
    assert store.operations == ["subscription", f"raw:{data.request_id}", f"payload:{data.request_id}", "publish"]
    assert data.events == ["push", "push"]
    assert data.request_id.startswith(f"trigger_request_{data.timestamp}_")
    assert (data.tenant_id, data.user_id, data.subscription_id) == ("tenant", "plugin-user", "subscription")
    assert (data.endpoint_id, data.provider_id) == ("endpoint", "org/plugin/provider")


# spec: trigger-workflow-execution/undeclared-plugin-event-is-rejected-before-queuing
def test_undeclared_event_preserves_inputs_but_never_publishes_or_falls_back() -> None:
    """Reject the entire batch after persisting the request and payload."""
    store = _Store(subscription=_SUBSCRIPTION, draft=_draft("endpoint"))
    service = _service(store, _Plugin(events=("push", "unknown_event")))
    with pytest.raises(TriggerEndpointEventNotFoundError):
        service.process("endpoint", lambda: _REQUEST, _FAILURE)
    assert [operation.partition(":")[0] for operation in store.operations] == ["subscription", "raw", "payload"]


def test_empty_event_list_returns_response_without_storage_or_publication() -> None:
    """A persisted challenge with no events must leave no worker inputs."""
    store = _Store(subscription=_SUBSCRIPTION)
    assert _service(store, _Plugin()).process("endpoint", lambda: _REQUEST, _FAILURE) == _RESPONSE
    assert store.operations == ["subscription"]


# spec: trigger-subscriptions/temporary-endpoint-records-validation-challenges-before-build
def test_binary_challenge_is_logged_without_changing_plugin_response() -> None:
    """Record non-UTF-8 data as escaped text without replacing the challenge or scheduling a workflow."""
    request = replace(_REQUEST, body=b"verify\xff")
    response = replace(_RESPONSE, body=b"accepted\xfe")

    class BinaryPlugin(_Plugin):
        @override
        def validate(
            self, *, builder: SubscriptionBuilder, read_request: Callable[[], TriggerEndpointRequest]
        ) -> TriggerEndpointResponse:
            assert builder.id == "endpoint"
            assert read_request() == request
            return response

    store = _Store(draft=_draft("endpoint"))
    result = _service(store, BinaryPlugin()).process("endpoint", lambda: request, _FAILURE)
    assert result == response
    assert store.operations == ["subscription", "draft", "log"]
    (log,) = store.logs
    assert log.request["data"] == r"verify\xff"
    assert log.response["data"] == r"accepted\xfe"


def test_failed_draft_log_is_not_retried_with_a_fabricated_response() -> None:
    """A write that raises after appending must not create a second, conflicting log entry."""

    class FailingStore(_Store):
        @override
        def append_log(self, *, log: RequestLog) -> None:
            super().append_log(log=log)
            raise RuntimeError("log unavailable")

    store = FailingStore(draft=_draft("endpoint"))
    with pytest.raises(RuntimeError, match="log unavailable"):
        _service(store, _Plugin()).process("endpoint", lambda: _REQUEST, _FAILURE)
    assert store.operations == ["subscription", "draft", "log"]
