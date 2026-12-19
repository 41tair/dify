from collections.abc import Generator
from contextlib import contextmanager
from io import BytesIO

import httpx
import pytest
from flask import Request

from adapters.trigger.client import PluginTriggerClient
from enums.credentials import CredentialType
from models.provider_ids import TriggerProviderID
from runtime_contracts.trigger.entities import Subscription
from runtime_contracts.trigger.responses import TriggerInvokeEventResponse
from tests.unit_tests.services.trigger.provider_test_helpers import make_provider_entity


def _request() -> Request:
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/events",
        "QUERY_STRING": "",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.input": BytesIO(b"payload"),
        "wsgi.url_scheme": "http",
        "CONTENT_LENGTH": "7",
        "HTTP_HOST": "localhost",
    }
    return Request(environ)


def _subscription() -> Subscription:
    return Subscription(expires_at=123, endpoint="https://example.com/hook", parameters={"a": 1}, properties={"p": 1})


@contextmanager
def _client(path: str, payload: object = None) -> Generator[PluginTriggerClient]:
    """Exercise the real daemon envelope, validation and stream decoding without opening sockets."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if payload is None:
            return httpx.Response(200, content=b"")
        return httpx.Response(200, json={"code": 0, "message": "", "data": payload})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        try:
            yield PluginTriggerClient(httpx_client=client)
        finally:
            assert len(requests) == 1
            assert requests[0].url.path.endswith(f"/plugin/tenant-1/{path}")


def _subscription_call_kwargs(method_name: str) -> dict[str, object]:
    if method_name == "subscribe":
        return {
            "tenant_id": "tenant-1",
            "user_id": "user-1",
            "provider": "org/plugin/provider",
            "credentials": {"token": "x"},
            "credential_type": CredentialType.API_KEY,
            "endpoint": "https://example.com/hook",
            "parameters": {"k": "v"},
        }

    return {
        "tenant_id": "tenant-1",
        "user_id": "user-1",
        "provider": "org/plugin/provider",
        "subscription": _subscription(),
        "credentials": {"token": "x"},
        "credential_type": CredentialType.API_KEY,
    }


@pytest.mark.parametrize("listing", [True, False])
def test_fetch_trigger_provider_qualifies_events(listing: bool) -> None:
    declaration = make_provider_entity(name="provider")
    declaration.events[0].identity.provider = "old"
    payload = {
        "provider": "provider",
        "plugin_id": "org/plugin",
        "plugin_unique_identifier": "org/plugin:1.0.0@hash",
        "declaration": declaration.model_dump(mode="json"),
    }
    if listing:
        with _client("management/triggers", [payload]) as client:
            [result] = client.fetch_trigger_providers("tenant-1")
    else:
        with _client("management/trigger", payload) as client:
            result = client.fetch_trigger_provider("tenant-1", TriggerProviderID("org/plugin/provider"))
    assert result.declaration.identity.name == "org/plugin/provider"
    assert result.declaration.events[0].identity.provider == "org/plugin/provider"


def _invoke(client: PluginTriggerClient) -> TriggerInvokeEventResponse:
    return client.invoke_trigger_event(
        tenant_id="tenant-1",
        user_id="user-1",
        provider="org/plugin/provider",
        event_name="created",
        credentials={"token": "x"},
        credential_type=CredentialType.API_KEY,
        request=_request(),
        parameters={"k": "v"},
        subscription=_subscription(),
        payload={"payload": 1},
    )


def test_invoke_trigger_event() -> None:
    with _client("dispatch/trigger/invoke_event", {"variables": {"ok": True}, "cancelled": False}) as client:
        assert _invoke(client).variables == {"ok": True}


def test_invoke_trigger_event_no_response_raises() -> None:
    with (
        _client("dispatch/trigger/invoke_event") as client,
        pytest.raises(ValueError, match="No response received from plugin daemon for invoke trigger"),
    ):
        _invoke(client)


def test_validate_provider_credentials() -> None:
    with _client("dispatch/trigger/validate_credentials", {"result": True}) as client:
        assert client.validate_provider_credentials("tenant-1", "user-1", "org/plugin/provider", {"k": "v"}) is True
    with (
        _client("dispatch/trigger/validate_credentials") as client,
        pytest.raises(ValueError, match="No response received from plugin daemon for validate provider credentials"),
    ):
        client.validate_provider_credentials("tenant-1", "user-1", "org/plugin/provider", {"k": "v"})


@pytest.mark.parametrize("method_name", ["subscribe", "unsubscribe", "refresh"])
def test_subscription_operations_success(method_name: str) -> None:
    with _client(f"dispatch/trigger/{method_name}", {"subscription": {"id": "sub"}}) as client:
        result = getattr(client, method_name)(**_subscription_call_kwargs(method_name))
        assert result.subscription == {"id": "sub"}


@pytest.mark.parametrize("method_name", ["subscribe", "unsubscribe", "refresh"])
def test_subscription_operations_no_response(method_name: str) -> None:
    with (
        _client(f"dispatch/trigger/{method_name}") as client,
        pytest.raises(ValueError, match=f"No response received from plugin daemon for {method_name}"),
    ):
        getattr(client, method_name)(**_subscription_call_kwargs(method_name))


def test_trigger_invoke_event_response_variables_conversion() -> None:
    converted = TriggerInvokeEventResponse.model_validate({"variables": '{"a": 1}', "cancelled": False})
    assert converted.variables == {"a": 1}
    passthrough = TriggerInvokeEventResponse(variables={"b": 2}, cancelled=True)
    assert passthrough.variables == {"b": 2}
