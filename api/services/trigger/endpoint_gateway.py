"""Adapt persisted endpoint snapshots to the plugin runtime and existing task queue."""

import binascii
from collections.abc import Callable, Mapping
from contextlib import closing
from typing import Any

from pydantic import BaseModel, Field, field_validator

from core.helper.provider_encryption import create_provider_encrypter
from core.plugin.entities.plugin_daemon import PluginDaemonInnerError
from core.plugin.impl.base import BasePluginClient
from core.plugin.impl.exc import PluginNotFoundError
from core.trigger.entities.entities import Subscription
from enums.credentials import CredentialType
from libs.http_parser import deserialize_response
from models.provider_ids import TriggerProviderID
from models.utils.trigger_endpoint import generate_plugin_trigger_endpoint_url
from services.trigger.builder_entities import SubscriptionBuilder
from services.trigger.credential_encryption import TriggerProviderPropertiesCache, create_trigger_provider_encrypter
from services.trigger.endpoint_contracts import (
    TriggerEndpointDispatch,
    TriggerEndpointDispatchError,
    TriggerEndpointLoadError,
    TriggerEndpointProviderNotFoundError,
    TriggerEndpointRequest,
    TriggerEndpointResponse,
)
from services.trigger.plugin_provider import PluginTriggerProvider
from services.trigger.provider_loader import PluginTriggerProviderLoader
from services.trigger.subscription_service import TriggerSubscriptionSnapshot
from services.workflow.entities import PluginTriggerDispatchData


class _DispatchResult(BaseModel):
    """Validate the full daemon envelope before persisting or publishing events."""

    user_id: str
    events: tuple[str, ...]
    response: TriggerEndpointResponse
    payload: Mapping[str, Any] = Field(default_factory=dict)

    @field_validator("response", mode="before")
    @classmethod
    def decode_response(cls, value: str) -> TriggerEndpointResponse:
        """Decode hex within daemon validation so malformed responses remain daemon failures."""
        try:
            status, headers, body = deserialize_response(binascii.unhexlify(value.encode()))
            return TriggerEndpointResponse(status_code=status, headers=headers, body=body)
        except Exception as error:
            raise ValueError("Failed to deserialize response from hex string") from error


class _EndpointClient(BasePluginClient):
    def dispatch(
        self,
        *,
        provider: PluginTriggerProvider,
        subscription: Subscription,
        raw_request: bytes,
        credentials: Mapping[str, object],
        credential_type: CredentialType,
    ) -> _DispatchResult:
        """Require the first valid callback result and close the daemon stream before returning or raising."""
        provider_id = provider.get_provider_id()
        results = self._request_with_plugin_daemon_response_stream(
            method="POST",
            path=f"plugin/{provider.tenant_id}/dispatch/trigger/dispatch_event",
            type_=_DispatchResult,
            data={
                "data": {
                    "provider": provider_id.provider_name,
                    "subscription": subscription.model_dump(),
                    "credentials": credentials,
                    "credential_type": credential_type,
                    "raw_http_request": raw_request.hex(),
                },
            },
            headers={"X-Plugin-ID": provider_id.plugin_id, "Content-Type": "application/json"},
        )
        try:
            with closing(results):
                return next(results)
        except StopIteration as error:
            raise ValueError("No response received from plugin daemon for dispatch event") from error
        except PluginDaemonInnerError as error:
            raise TriggerEndpointDispatchError(error.code) from error


class PluginTriggerEndpointGateway:
    """Use existing credential caches after the subscription query has closed.

    TODO: The shared RSA key provider still owns a scoped DB session; remove that
    dependency when tenant key reads return detached values.
    """

    def __init__(self, *, providers: PluginTriggerProviderLoader) -> None:
        self._providers = providers

    def validate(
        self, *, builder: SubscriptionBuilder, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointResponse:
        """Use the draft owner and package, omitting both saved secrets and draft parameters."""
        provider = self._providers.get_trigger_provider(
            tenant_id=builder.tenant_id, provider_id=TriggerProviderID(builder.provider_id)
        )
        client = _EndpointClient(plugin_unique_identifier=provider.plugin_unique_identifier)
        return client.dispatch(
            provider=provider,
            subscription=builder.to_subscription(),
            raw_request=read_request().raw,
            credentials={},
            credential_type=CredentialType.UNAUTHORIZED,
        ).response

    def dispatch(
        self, *, subscription: TriggerSubscriptionSnapshot, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointDispatch:
        """Prepare a detached subscription before body I/O, distinguishing missing providers from load errors."""
        try:
            provider = self._providers.get_trigger_provider(
                tenant_id=subscription.tenant_id, provider_id=TriggerProviderID(subscription.provider_id)
            )
            credentials_encrypter, _ = create_trigger_provider_encrypter(
                tenant_id=subscription.tenant_id,
                controller=provider,
                credential_id=subscription.id,
                credential_type=subscription.credential_type,
            )
            credentials = credentials_encrypter.decrypt(subscription.credentials)
            properties_encrypter, _ = create_provider_encrypter(
                tenant_id=subscription.tenant_id,
                config=provider.get_properties_schema(),
                cache=TriggerProviderPropertiesCache(
                    tenant_id=subscription.tenant_id,
                    provider_id=str(provider.get_provider_id()),
                    subscription_id=subscription.id,
                ),
            )
            properties = properties_encrypter.decrypt(subscription.properties)
        except Exception as error:
            # PluginTriggerProviderLoader wraps a missing plugin in ValueError, preserving its cause.
            if isinstance(error, PluginNotFoundError) or (
                isinstance(error, ValueError) and isinstance(error.__cause__, PluginNotFoundError)
            ):
                raise TriggerEndpointProviderNotFoundError(
                    f"Trigger provider {subscription.provider_id} not found."
                ) from error
            raise TriggerEndpointLoadError(f"Failed to prepare trigger subscription {subscription.id}.") from error

        try:
            client = _EndpointClient(plugin_unique_identifier=provider.plugin_unique_identifier)
            result = client.dispatch(
                provider=provider,
                subscription=Subscription(
                    expires_at=subscription.expires_at,
                    endpoint=generate_plugin_trigger_endpoint_url(subscription.endpoint_id),
                    parameters=subscription.parameters,
                    properties=properties,
                ),
                raw_request=read_request().raw,
                credentials=credentials,
                credential_type=subscription.credential_type,
            )
        except PluginNotFoundError as error:
            raise TriggerEndpointProviderNotFoundError(
                f"Trigger provider {subscription.provider_id} not found."
            ) from error
        return TriggerEndpointDispatch(
            response=result.response,
            user_id=result.user_id,
            events=result.events,
            payload=result.payload,
            event_names=frozenset(event.identity.name for event in provider.get_events()),
        )


def enqueue_triggered_workflows(data: PluginTriggerDispatchData) -> None:
    from tasks.trigger_processing_tasks import dispatch_triggered_workflows_async

    dispatch_triggered_workflows_async.delay(data.model_dump(mode="json"))
