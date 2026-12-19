"""Use tenant-bound provider credentials for plugin endpoint encryption and cache invalidation."""

from collections.abc import Mapping

from core.helper.provider_cache import SingletonProviderCredentialsCache
from core.helper.provider_encryption import create_provider_encrypter
from services.plugin.invocation_contracts import RequestInvokeEncrypt


def invoke_encrypt(tenant_id: str, payload: RequestInvokeEncrypt) -> Mapping[str, object]:
    """Apply the requested operation only to the admitted workspace and named endpoint cache."""
    encrypter, cache = create_provider_encrypter(
        tenant_id=tenant_id,
        config=payload.config,
        cache=SingletonProviderCredentialsCache(
            tenant_id=tenant_id,
            provider_type=payload.namespace,
            provider_identity=payload.identity,
        ),
    )

    if payload.opt == "encrypt":
        return {
            "data": encrypter.encrypt(payload.data),
        }
    elif payload.opt == "decrypt":
        return {
            "data": encrypter.decrypt(payload.data),
        }
    elif payload.opt == "clear":
        cache.delete()
        return {
            "data": {},
        }
    else:
        raise ValueError(f"Invalid opt: {payload.opt}")
