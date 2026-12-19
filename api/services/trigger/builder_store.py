"""Persistence contract for temporary trigger subscription builders and logs."""

from contextlib import AbstractContextManager
from typing import Protocol

from services.trigger.builder_entities import RequestLog, SubscriptionBuilder


class TriggerValidationStore(Protocol):
    """Resolve temporary capabilities and retain their latest ten validation logs."""

    def get(self, *, subscription_id: str) -> SubscriptionBuilder | None: ...

    def append_log(self, *, log: RequestLog) -> None: ...


class TriggerSubscriptionBuilderStore(TriggerValidationStore, Protocol):
    """Manage temporary builders and read their validation history."""

    def save(self, *, builder: SubscriptionBuilder) -> None: ...

    def delete(self, *, subscription_id: str) -> None: ...

    def lock(self, *, subscription_id: str) -> AbstractContextManager[None]: ...

    def list_logs(self, *, endpoint_id: str) -> list[RequestLog]: ...


def get_builder_by_endpoint(store: TriggerValidationStore, endpoint_id: str) -> SubscriptionBuilder | None:
    """Resolve a live draft only when its stored endpoint agrees with the lookup key.

    Public challenges need no account. Authenticated operations must also verify ownership.
    Storage and decoding failures propagate without being treated as a missing draft.
    """
    builder = store.get(subscription_id=endpoint_id)
    return builder if builder is not None and builder.endpoint_id == endpoint_id else None
