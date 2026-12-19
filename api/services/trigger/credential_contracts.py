"""Workspace-scoped credential transformations shared by trigger use cases."""

from collections.abc import Mapping
from typing import Protocol, overload

from runtime_contracts.provider_entities import BasicProviderConfig


class TriggerSubscriptionCipher(Protocol):
    """Transform values according to a provider schema without changing their shape."""

    @overload
    def encrypt(self, data: Mapping[str, str]) -> Mapping[str, str]: ...

    @overload
    def encrypt(self, data: Mapping[str, object]) -> Mapping[str, object]: ...

    @overload
    def decrypt(self, data: Mapping[str, str]) -> Mapping[str, str]: ...

    @overload
    def decrypt(self, data: Mapping[str, object]) -> Mapping[str, object]: ...

    def mask_credentials(self, data: Mapping[str, object]) -> Mapping[str, object]: ...


class TriggerSubscriptionCodec(Protocol):
    def for_schema(self, *, tenant_id: str, schema: list[BasicProviderConfig]) -> TriggerSubscriptionCipher:
        """Create a cipher scoped to the workspace and provider schema."""
        ...


class TriggerOAuthCodec(TriggerSubscriptionCodec, Protocol):
    def decrypt_system(self, encrypted: str) -> Mapping[str, object]:
        """Read a system client or raise ValueError for invalid ciphertext."""
        ...


class TriggerSubscriptionReadCodec(Protocol):
    def for_credentials(
        self, *, tenant_id: str, provider_id: str, subscription_id: str, schema: list[BasicProviderConfig]
    ) -> TriggerSubscriptionCipher: ...

    def for_properties(
        self, *, tenant_id: str, provider_id: str, subscription_id: str, schema: list[BasicProviderConfig]
    ) -> TriggerSubscriptionCipher: ...
