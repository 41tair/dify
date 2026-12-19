"""Resolve persisted plugin callbacks before temporary challenges, outside storage transactions."""

import logging
import secrets
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Protocol
from uuid import uuid4

from services.trigger.builder_entities import RequestLog, SubscriptionBuilder
from services.trigger.builder_store import TriggerValidationStore, get_builder_by_endpoint
from services.trigger.endpoint_contracts import (
    TriggerEndpointDispatch,
    TriggerEndpointEventNotFoundError,
    TriggerEndpointLoadError,
    TriggerEndpointRequest,
    TriggerEndpointResponse,
)
from services.trigger.subscription_service import TriggerSubscriptionSnapshot
from services.workflow.entities import PluginTriggerDispatchData

logger = logging.getLogger(__name__)


class TriggerEndpointQuery(Protocol):
    def get_by_endpoint(self, *, endpoint_id: str) -> TriggerSubscriptionSnapshot | None:
        """Return the capability's detached owner/configuration, or None when absent."""
        ...


class TriggerEndpointGateway(Protocol):
    def dispatch(
        self, *, subscription: TriggerSubscriptionSnapshot, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointDispatch:
        """Prepare the stored owner and plugin before reading bytes. Failures never select a draft."""
        ...

    def validate(
        self, *, builder: SubscriptionBuilder, read_request: Callable[[], TriggerEndpointRequest]
    ) -> TriggerEndpointResponse:
        """Dispatch a draft without credentials and discard all emitted events."""
        ...


class TriggerEndpointRequestStore(Protocol):
    def persist_request(self, request_id: str, raw_request: bytes) -> None: ...

    def persist_payload(self, request_id: str, payload: Mapping[str, Any]) -> None: ...


class TriggerEndpointService:
    def __init__(
        self,
        *,
        subscriptions: TriggerEndpointQuery,
        builders: TriggerValidationStore,
        provider: TriggerEndpointGateway,
        requests: TriggerEndpointRequestStore,
        publish: Callable[[PluginTriggerDispatchData], None],
    ) -> None:
        """Bind the shared subscription and draft stores without retaining request state."""
        self._builders = builders
        self._subscriptions = subscriptions
        self._provider = provider
        self._requests = requests
        self._publish = publish

    def process(
        self,
        endpoint_id: str,
        read_request: Callable[[], TriggerEndpointRequest],
        validation_failure: TriggerEndpointResponse,
    ) -> TriggerEndpointResponse | None:
        """Resolve a validated public capability before reading its request through a repeatable reader.

        Only a missing subscription permits draft validation. Return None for a missing draft.
        Persist event inputs before checking declarations and publish once only if all events are declared.
        """
        timestamp = int(time.time())
        try:
            subscription = self._subscriptions.get_by_endpoint(endpoint_id=endpoint_id)
        except Exception as error:
            raise TriggerEndpointLoadError(f"Failed to load trigger endpoint {endpoint_id}.") from error
        if subscription is None:
            return self._validate_draft(endpoint_id, read_request, validation_failure)

        result = self._provider.dispatch(subscription=subscription, read_request=read_request)
        if result.events:
            request_id = f"trigger_request_{timestamp}_{secrets.token_hex(6)}"
            self._requests.persist_request(request_id, read_request().raw)
            self._requests.persist_payload(request_id, result.payload)
            for event_name in result.events:
                if event_name not in result.event_names:
                    logger.error(
                        "Event name %s not found in provider %s for endpoint %s",
                        event_name,
                        subscription.provider_id,
                        endpoint_id,
                    )
                    raise TriggerEndpointEventNotFoundError(
                        f"Event name {event_name} not found in provider {subscription.provider_id}"
                    )
            self._publish(
                PluginTriggerDispatchData(
                    user_id=result.user_id,
                    tenant_id=subscription.tenant_id,
                    endpoint_id=subscription.endpoint_id,
                    provider_id=subscription.provider_id,
                    subscription_id=subscription.id,
                    timestamp=timestamp,
                    events=list(result.events),
                    request_id=request_id,
                )
            )
            logger.info(
                "Queued async dispatching for %d triggers on endpoint %s with request_id %s",
                len(result.events),
                endpoint_id,
                request_id,
            )
        return result.response

    def _validate_draft(
        self,
        endpoint_id: str,
        read_request: Callable[[], TriggerEndpointRequest],
        validation_failure: TriggerEndpointResponse,
    ) -> TriggerEndpointResponse | None:
        """Log a matched draft challenge without queueing. Lookup and final log failures propagate."""
        builder = get_builder_by_endpoint(self._builders, endpoint_id)
        if builder is None:
            return None

        try:
            response = self._provider.validate(builder=builder, read_request=read_request)
            self._append_log(endpoint_id, read_request(), response)
            return response
        except Exception:
            logger.exception("Error during validation endpoint dispatch for endpoint_id=%s", endpoint_id)
            self._append_log(endpoint_id, read_request(), validation_failure)
            return validation_failure

    def _append_log(self, endpoint_id: str, request: TriggerEndpointRequest, response: TriggerEndpointResponse) -> None:
        """Log text with replacement for binary bytes, leaving the provider exchange untouched."""
        headers: dict[str, str] = {}
        for name, value in response.headers:
            headers.setdefault(name, value)
        self._builders.append_log(
            log=RequestLog(
                id=str(uuid4()),
                endpoint=endpoint_id,
                request={
                    "method": request.method,
                    "url": request.url,
                    "headers": dict(request.headers),
                    "data": request.body.decode(errors="replace"),
                },
                response={
                    "status_code": response.status_code,
                    "headers": headers,
                    "data": response.body.decode(errors="replace"),
                },
                created_at=datetime.now(),
            )
        )
