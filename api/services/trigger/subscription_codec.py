"""Adapt existing provider encryption to the subscription service's codec port."""

from collections.abc import Mapping
from dataclasses import dataclass

from core.helper.provider_cache import NoOpProviderCredentialCache
from core.helper.provider_encryption import create_provider_encrypter
from core.tools.utils.system_encryption import EncryptionError, decrypt_system_params
from extensions.ext_redis import RedisClientWrapper
from runtime_contracts.provider_entities import BasicProviderConfig
from services.trigger.credential_contracts import TriggerSubscriptionCipher
from services.trigger.credential_encryption import TriggerProviderCredentialsCache, TriggerProviderPropertiesCache


class ProviderTriggerSubscriptionCodec:
    """Use the existing workspace key provider for schema-defined secret fields."""

    def for_schema(self, *, tenant_id: str, schema: list[BasicProviderConfig]) -> TriggerSubscriptionCipher:
        """Create an uncached provider cipher scoped to the workspace and schema."""
        encrypter, _ = create_provider_encrypter(
            tenant_id=tenant_id, config=schema, cache=NoOpProviderCredentialCache()
        )
        return encrypter

    def decrypt_system(self, encrypted: str) -> Mapping[str, object]:
        """Normalize system decryption failures without exposing their payload."""
        try:
            return decrypt_system_params(encrypted)
        except EncryptionError as error:
            raise ValueError("Invalid system OAuth configuration") from error


@dataclass(frozen=True, slots=True)
class CachedTriggerSubscriptionCodec:
    """Read and invalidate the same workspace, provider and subscription cache entries."""

    redis: RedisClientWrapper

    def _credentials(self, tenant_id: str, provider_id: str, subscription_id: str) -> TriggerProviderCredentialsCache:
        return TriggerProviderCredentialsCache(tenant_id, provider_id, subscription_id, redis=self.redis)

    def _properties(self, tenant_id: str, provider_id: str, subscription_id: str) -> TriggerProviderPropertiesCache:
        return TriggerProviderPropertiesCache(tenant_id, provider_id, subscription_id, redis=self.redis)

    def invalidate(self, *, tenant_id: str, provider_id: str, subscription_id: str) -> None:
        """Discard credentials and properties after a committed change."""
        self._credentials(tenant_id, provider_id, subscription_id).delete()
        self._properties(tenant_id, provider_id, subscription_id).delete()

    def invalidate_properties(self, *, tenant_id: str, provider_id: str, subscription_id: str) -> None:
        """A property-only renewal leaves the credential cache intact."""
        self._properties(tenant_id, provider_id, subscription_id).delete()

    def for_credentials(
        self, *, tenant_id: str, provider_id: str, subscription_id: str, schema: list[BasicProviderConfig]
    ) -> TriggerSubscriptionCipher:
        """Use the subscription credential cache for reads only."""
        cache = self._credentials(tenant_id, provider_id, subscription_id)
        return create_provider_encrypter(tenant_id=tenant_id, config=schema, cache=cache)[0]

    def for_properties(
        self, *, tenant_id: str, provider_id: str, subscription_id: str, schema: list[BasicProviderConfig]
    ) -> TriggerSubscriptionCipher:
        """Keep property cache entries separate from credentials for the same subscription."""
        cache = self._properties(tenant_id, provider_id, subscription_id)
        return create_provider_encrypter(tenant_id=tenant_id, config=schema, cache=cache)[0]
