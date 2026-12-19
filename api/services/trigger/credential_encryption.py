from typing import override

from core.helper.provider_cache import ProviderCredentialsCache
from core.helper.provider_encryption import ProviderConfigCache, ProviderConfigEncrypter, create_provider_encrypter
from enums.credentials import CredentialType
from extensions.ext_redis import RedisClientWrapper
from services.trigger.plugin_provider import PluginTriggerProvider


class TriggerProviderCredentialsCache(ProviderCredentialsCache):
    """Cache for trigger provider credentials"""

    def __init__(
        self, tenant_id: str, provider_id: str, credential_id: str, *, redis: RedisClientWrapper | None = None
    ) -> None:
        super().__init__(redis=redis, tenant_id=tenant_id, provider_id=provider_id, credential_id=credential_id)

    @override
    def _generate_cache_key(self, **kwargs: str) -> str:
        tenant_id = kwargs["tenant_id"]
        provider_id = kwargs["provider_id"]
        credential_id = kwargs["credential_id"]
        return f"trigger_credentials:tenant_id:{tenant_id}:provider_id:{provider_id}:credential_id:{credential_id}"


class TriggerProviderPropertiesCache(ProviderCredentialsCache):
    """Cache for trigger provider properties"""

    def __init__(
        self, tenant_id: str, provider_id: str, subscription_id: str, *, redis: RedisClientWrapper | None = None
    ) -> None:
        super().__init__(redis=redis, tenant_id=tenant_id, provider_id=provider_id, subscription_id=subscription_id)

    @override
    def _generate_cache_key(self, **kwargs: str) -> str:
        tenant_id = kwargs["tenant_id"]
        provider_id = kwargs["provider_id"]
        subscription_id = kwargs["subscription_id"]
        return f"trigger_properties:tenant_id:{tenant_id}:provider_id:{provider_id}:subscription_id:{subscription_id}"


def create_trigger_provider_encrypter(
    tenant_id: str, controller: PluginTriggerProvider, credential_id: str, credential_type: CredentialType
) -> tuple[ProviderConfigEncrypter, ProviderConfigCache]:
    cache = TriggerProviderCredentialsCache(
        tenant_id=tenant_id,
        provider_id=str(controller.get_provider_id()),
        credential_id=credential_id,
    )
    encrypter, _ = create_provider_encrypter(
        tenant_id=tenant_id,
        config=controller.get_credential_schema_config(credential_type),
        cache=cache,
    )
    return encrypter, cache
