"""Core plugin service and tenant-scoped plugin metadata cache ownership.

This module retains model discovery, shared SDK reads and the dataset conversion
installer. Workspace management commands live in services.plugin.lifecycle.
Provider cache payloads may be stored as prefixed zstd bytes; readers also
accept legacy plain JSON payloads for rolling upgrades and existing Redis keys.

"""

import logging
import time
from collections import OrderedDict
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock
from typing import Protocol

import zstandard
from pydantic import TypeAdapter
from redis import RedisError
from redis.exceptions import LockError
from yarl import URL

from clients.plugin.catalog import resolve_model_provider_installation_sources
from clients.plugin.installer import PluginLifecycleClient
from configs import dify_config
from core.plugin.entities.plugin_daemon import PluginModelProviderDeclaration, PluginModelProviderEntity
from core.plugin.impl.model import PluginModelClient
from core.plugin.impl.plugin import PluginInstaller
from extensions.ext_redis import redis_client
from models.provider_ids import GenericProviderID, ModelProviderID
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from services.plugin import installation

logger = logging.getLogger(__name__)
_provider_entities_adapter: TypeAdapter[list[PluginModelProviderDeclaration]] = TypeAdapter(
    list[PluginModelProviderDeclaration]
)


class _RedisLock(Protocol):
    def acquire(self, *, blocking: bool = True, blocking_timeout: float | None = None) -> bool: ...

    def release(self) -> None: ...


class PluginService:
    PLUGIN_MODEL_PROVIDERS_REDIS_KEY_PREFIX = "plugin_model_providers:tenant_id:"
    PLUGIN_MODEL_PROVIDERS_GENERATION_REDIS_KEY_PREFIX = "plugin_model_providers_generation:tenant_id:"
    PLUGIN_MODEL_PROVIDERS_LOCK_REDIS_KEY_PREFIX = "plugin_model_providers_refresh_lock:tenant_id:"
    PLUGIN_MODEL_PROVIDERS_LOCK_TTL = 30
    PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_TIMEOUT = 2.0
    PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL = 0.05
    PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_PREFIX = b"\x00dify-plugin-model-providers-zstd-v1:"
    PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_MIN_BYTES = 64 * 1024
    # Provider declarations are tenant-scoped but contain no tenant credentials. Cache the parsed tuple by payload
    # content so unchanged Redis data does not pay the Pydantic validation cost on every retrieval request. The cached
    # declarations are shared and consumers must treat them as read-only. A changed payload always has a different key,
    # while the small LRU bounds per-process memory usage.
    PLUGIN_MODEL_PROVIDERS_PARSED_CACHE_MAX_ENTRIES = 8
    _parsed_plugin_model_providers_cache: OrderedDict[tuple[int, bytes], tuple[PluginModelProviderDeclaration, ...]] = (
        OrderedDict()
    )
    _parsed_plugin_model_providers_cache_lock = Lock()

    @classmethod
    def _get_plugin_model_providers_cache_key(cls, tenant_id: str, generation: int | None = None) -> str:
        if generation is None:
            return f"{cls.PLUGIN_MODEL_PROVIDERS_REDIS_KEY_PREFIX}{tenant_id}"

        return f"{cls.PLUGIN_MODEL_PROVIDERS_REDIS_KEY_PREFIX}{tenant_id}:generation:{generation}"

    @classmethod
    def _get_plugin_model_providers_generation_cache_key(cls, tenant_id: str) -> str:
        return f"{cls.PLUGIN_MODEL_PROVIDERS_GENERATION_REDIS_KEY_PREFIX}{tenant_id}"

    @classmethod
    def _get_plugin_model_providers_lock_key(cls, tenant_id: str, generation: int) -> str:
        return f"{cls.PLUGIN_MODEL_PROVIDERS_LOCK_REDIS_KEY_PREFIX}{tenant_id}:generation:{generation}"

    @staticmethod
    def _get_provider_short_name_alias(provider: PluginModelProviderEntity) -> str:
        """
        Expose a bare provider alias only for the canonical provider mapping.

        Multiple plugins can publish the same short provider slug. If every
        provider entity keeps that slug in ``provider_name``, callers that still
        resolve by short name become order-dependent. Restrict the alias to the
        provider selected by ``ModelProviderID`` so legacy short-name lookups
        remain deterministic while the runtime surface stays canonical.
        """
        try:
            canonical_provider_id = ModelProviderID(provider.provider)
        except ValueError:
            return ""

        if canonical_provider_id.plugin_id != provider.plugin_id:
            return ""
        if canonical_provider_id.provider_name != provider.provider:
            return ""

        return provider.provider

    @classmethod
    def _to_provider_entity(
        cls,
        provider: PluginModelProviderEntity,
        installation_source: PluginInstallationSource | None,
    ) -> PluginModelProviderDeclaration:
        return PluginModelProviderDeclaration.model_validate(
            {
                **provider.declaration.model_dump(),
                "provider": f"{provider.plugin_id}/{provider.provider}",
                "provider_name": cls._get_provider_short_name_alias(provider),
                "plugin_unique_identifier": provider.plugin_unique_identifier,
                "installation_source": installation_source,
            }
        )

    @classmethod
    def _encode_plugin_model_providers_cache_payload(cls, payload: bytes) -> bytes:
        if len(payload) < cls.PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_MIN_BYTES:
            return payload

        return cls.PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_PREFIX + zstandard.compress(payload, level=1)

    @classmethod
    def _decode_plugin_model_providers_cache_payload(cls, payload: bytes | bytearray | str) -> bytes | bytearray | str:
        if isinstance(payload, str):
            return payload

        prefix = cls.PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_PREFIX
        if not payload.startswith(prefix):
            return payload

        try:
            return zstandard.decompress(payload[len(prefix) :])
        except zstandard.ZstdError as exc:
            raise ValueError("Invalid compressed plugin model providers cache payload.") from exc

    @staticmethod
    def _plugin_model_providers_payload_cache_key(payload: bytes | bytearray | str) -> tuple[int, bytes]:
        payload_bytes = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        return len(payload_bytes), sha256(payload_bytes).digest()

    @classmethod
    def _get_parsed_plugin_model_providers_from_local_cache(
        cls, payload: bytes | bytearray | str
    ) -> tuple[PluginModelProviderDeclaration, ...] | None:
        cache_key = cls._plugin_model_providers_payload_cache_key(payload)
        with cls._parsed_plugin_model_providers_cache_lock:
            providers = cls._parsed_plugin_model_providers_cache.pop(cache_key, None)
            if providers is not None:
                cls._parsed_plugin_model_providers_cache[cache_key] = providers
        return providers

    @classmethod
    def _store_parsed_plugin_model_providers_in_local_cache(
        cls,
        payload: bytes | bytearray | str,
        providers: tuple[PluginModelProviderDeclaration, ...],
    ) -> None:
        cache_key = cls._plugin_model_providers_payload_cache_key(payload)
        with cls._parsed_plugin_model_providers_cache_lock:
            cls._parsed_plugin_model_providers_cache.pop(cache_key, None)
            cls._parsed_plugin_model_providers_cache[cache_key] = providers
            while len(cls._parsed_plugin_model_providers_cache) > cls.PLUGIN_MODEL_PROVIDERS_PARSED_CACHE_MAX_ENTRIES:
                cls._parsed_plugin_model_providers_cache.popitem(last=False)

    @classmethod
    def _parse_plugin_model_providers_cache_payload(
        cls, payload: bytes | bytearray | str
    ) -> tuple[PluginModelProviderDeclaration, ...]:
        decoded_payload = cls._decode_plugin_model_providers_cache_payload(payload)
        return tuple(_provider_entities_adapter.validate_json(decoded_payload))

    @classmethod
    def _get_or_parse_plugin_model_providers_cache_payload(
        cls, payload: bytes | bytearray | str
    ) -> tuple[PluginModelProviderDeclaration, ...]:
        providers = cls._get_parsed_plugin_model_providers_from_local_cache(payload)
        if providers is not None:
            return providers

        providers = cls._parse_plugin_model_providers_cache_payload(payload)
        cls._store_parsed_plugin_model_providers_in_local_cache(payload, providers)
        return providers

    @classmethod
    def _load_plugin_model_providers_generation(cls, tenant_id: str) -> int | None:
        cache_key = cls._get_plugin_model_providers_generation_cache_key(tenant_id)
        try:
            cached_generation = redis_client.get(cache_key)
        except (RedisError, RuntimeError):
            logger.warning("Failed to read plugin model provider generation for tenant %s.", tenant_id, exc_info=True)
            return None

        if cached_generation is None:
            return 0

        try:
            return int(cached_generation)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid plugin model provider generation for tenant %s; deleting cache marker.",
                tenant_id,
                exc_info=True,
            )
            try:
                redis_client.delete(cache_key)
            except (RedisError, RuntimeError):
                logger.warning(
                    "Failed to delete invalid plugin model provider generation for tenant %s.",
                    tenant_id,
                    exc_info=True,
                )
            return None

    @classmethod
    def _load_cached_plugin_model_providers_for_generation(
        cls, tenant_id: str, generation: int | None
    ) -> tuple[tuple[PluginModelProviderDeclaration, ...] | None, bool]:
        if generation is None:
            return None, False

        cache_keys = [cls._get_plugin_model_providers_cache_key(tenant_id, generation)]

        try:
            cached_provider_entries = redis_client.mget(cache_keys)
        except (LockError, RedisError, RuntimeError):
            logger.warning("Failed to read cached plugin model providers for tenant %s.", tenant_id, exc_info=True)
            return None, False

        if len(cached_provider_entries) != len(cache_keys):
            logger.warning(
                "Unexpected cached plugin model providers response size for tenant %s.",
                tenant_id,
            )
            return None, False

        for cache_key, cached_providers in zip(cache_keys, cached_provider_entries, strict=False):
            if not cached_providers:
                continue

            try:
                providers = cls._get_or_parse_plugin_model_providers_cache_payload(cached_providers)
                return providers, True
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid cached plugin model providers for tenant %s; deleting cache key %s.",
                    tenant_id,
                    cache_key,
                    exc_info=True,
                )
                try:
                    redis_client.delete(cache_key)
                except (RedisError, RuntimeError):
                    logger.warning(
                        "Failed to delete invalid cached plugin model providers for tenant %s.",
                        tenant_id,
                        exc_info=True,
                    )

        return None, True

    @classmethod
    def _store_cached_plugin_model_providers(
        cls, tenant_id: str, generation: int, providers: Sequence[PluginModelProviderDeclaration]
    ) -> None:
        cache_key = cls._get_plugin_model_providers_cache_key(tenant_id, generation)
        try:
            payload = cls._encode_plugin_model_providers_cache_payload(
                _provider_entities_adapter.dump_json(list(providers))
            )
            redis_client.setex(cache_key, dify_config.PLUGIN_MODEL_PROVIDERS_CACHE_TTL, payload)
            cls._store_parsed_plugin_model_providers_in_local_cache(payload, tuple(providers))
        except (RedisError, RuntimeError):
            logger.warning("Failed to cache plugin model providers for tenant %s.", tenant_id, exc_info=True)

    @classmethod
    def cached_model_provider_plugin_ids(cls, tenant_id: str) -> set[str] | None:
        """Return plugin ids represented by the current provider cache, or None when no usable cache exists."""
        generation = cls._load_plugin_model_providers_generation(tenant_id)
        cached_providers, _ = cls._load_cached_plugin_model_providers_for_generation(tenant_id, generation)
        if cached_providers is None:
            return None

        plugin_ids: set[str] = set()
        for provider in cached_providers:
            last_slash = provider.provider.rfind("/")
            if last_slash > 0:
                plugin_ids.add(provider.provider[:last_slash])

        return plugin_ids

    @classmethod
    @contextmanager
    def _plugin_model_providers_refresh_lock(
        cls, tenant_id: str, generation: int, *, wait_timeout: float
    ) -> Generator[bool]:
        lock_key = cls._get_plugin_model_providers_lock_key(tenant_id, generation)
        try:
            refresh_lock: _RedisLock = redis_client.lock(
                lock_key,
                timeout=cls.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
                sleep=cls.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
            )
        except (RedisError, RuntimeError):
            logger.warning(
                "Failed to create plugin model providers refresh lock for tenant %s.",
                tenant_id,
                exc_info=True,
            )
            yield False
            return

        try:
            lock_acquired = refresh_lock.acquire(blocking=True, blocking_timeout=wait_timeout)
        except LockError:
            logger.warning(
                "Provider refresh lock timed out; direct daemon fallback. tenant_id=%s generation=%s",
                tenant_id,
                generation,
                exc_info=True,
            )
            yield False
            return
        except (RedisError, RuntimeError):
            # Redis failures should not block provider discovery; callers fetch directly from the daemon.
            logger.warning(
                "Failed to acquire plugin model providers refresh lock for tenant %s.",
                tenant_id,
                exc_info=True,
            )
            yield False
            return

        if not lock_acquired:
            logger.warning(
                "Provider refresh lock timed out; direct daemon fallback. tenant_id=%s generation=%s",
                tenant_id,
                generation,
            )
            yield False
            return

        try:
            yield True
        finally:
            try:
                refresh_lock.release()
            except (LockError, RedisError, RuntimeError):
                # Release failures must not hide the daemon result or the original exception.
                logger.warning(
                    "Failed to release plugin model providers refresh lock for tenant %s generation %s.",
                    tenant_id,
                    generation,
                    exc_info=True,
                )

    @classmethod
    def _fetch_plugin_model_providers_uncached(
        cls, tenant_id: str, client: PluginModelClient | None
    ) -> tuple[PluginModelProviderDeclaration, ...]:
        model_client = client or PluginModelClient()
        providers = model_client.fetch_model_providers(tenant_id)
        installation_sources = resolve_model_provider_installation_sources(tenant_id, providers)
        return tuple(
            cls._to_provider_entity(
                provider,
                provider.installation_source or installation_sources.get(provider.plugin_unique_identifier),
            )
            for provider in providers
        )

    @classmethod
    def _fetch_and_cache_plugin_model_providers(
        cls, tenant_id: str, client: PluginModelClient | None, *, refresh_generation: int | None
    ) -> tuple[PluginModelProviderDeclaration, ...]:
        providers = cls._fetch_plugin_model_providers_uncached(tenant_id, client)
        generation = cls._load_plugin_model_providers_generation(tenant_id)
        if generation is not None and generation == refresh_generation:
            cls._store_cached_plugin_model_providers(tenant_id, generation, providers)
        return providers

    @classmethod
    def invalidate_plugin_model_providers_cache(cls, tenant_id: str) -> None:
        """Invalidate tenant-scoped provider metadata stored in Redis."""
        cache_key = cls._get_plugin_model_providers_cache_key(tenant_id)
        generation_key = cls._get_plugin_model_providers_generation_cache_key(tenant_id)
        try:
            pipe = redis_client.pipeline(transaction=False)
            pipe.delete(cache_key)
            pipe.incr(generation_key)
            pipe.execute()
        except (RedisError, RuntimeError):
            logger.warning("Failed to invalidate plugin model providers cache for tenant %s.", tenant_id, exc_info=True)

    @classmethod
    def fetch_plugin_model_providers(
        cls, *, tenant_id: str, client: PluginModelClient | None = None
    ) -> Sequence[PluginModelProviderDeclaration]:
        """
        Fetch plugin model providers through the tenant-scoped plugin cache.

        Plugin daemon provider discovery and plugin lifecycle cache invalidation
        are intentionally owned by this service so tenant isolation and cache
        expiry are handled in one place.
        """
        if not dify_config.PLUGIN_MODEL_PROVIDERS_CACHE_ENABLED:
            return cls._fetch_plugin_model_providers_uncached(tenant_id, client)

        deadline = time.monotonic() + cls.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_TIMEOUT

        while True:
            generation = cls._load_plugin_model_providers_generation(tenant_id)
            cached_providers, cache_available = cls._load_cached_plugin_model_providers_for_generation(
                tenant_id, generation
            )
            if cached_providers is not None:
                return cached_providers

            if generation is None or not cache_available:
                return cls._fetch_and_cache_plugin_model_providers(
                    tenant_id,
                    client,
                    refresh_generation=generation,
                )

            wait_timeout = deadline - time.monotonic()
            if wait_timeout < 0:
                logger.warning(
                    "Provider refresh lock timed out; direct daemon fallback. tenant_id=%s generation=%s",
                    tenant_id,
                    generation,
                )
                return cls._fetch_and_cache_plugin_model_providers(
                    tenant_id,
                    client,
                    refresh_generation=generation,
                )

            with cls._plugin_model_providers_refresh_lock(
                tenant_id,
                generation,
                wait_timeout=wait_timeout,
            ) as lock_acquired:
                if not lock_acquired:
                    return cls._fetch_and_cache_plugin_model_providers(
                        tenant_id,
                        client,
                        refresh_generation=generation,
                    )

                latest_generation = cls._load_plugin_model_providers_generation(tenant_id)
                cached_providers, cache_available = cls._load_cached_plugin_model_providers_for_generation(
                    tenant_id, latest_generation
                )
                if cached_providers is not None:
                    return cached_providers
                if latest_generation is None or not cache_available:
                    return cls._fetch_and_cache_plugin_model_providers(
                        tenant_id,
                        client,
                        refresh_generation=latest_generation,
                    )
                if latest_generation != generation:
                    continue

                return cls._fetch_and_cache_plugin_model_providers(
                    tenant_id,
                    client,
                    refresh_generation=generation,
                )

    @classmethod
    def get_plugin_icon_url(cls, tenant_id: str, filename: str) -> str:
        url_prefix = (
            URL(dify_config.CONSOLE_API_URL or "/") / "console" / "api" / "workspaces" / "current" / "plugin" / "icon"
        )
        return str(url_prefix % {"tenant_id": tenant_id, "filename": filename})

    @staticmethod
    def check_plugin_unique_identifier(tenant_id: str, plugin_unique_identifier: str) -> bool:
        """
        check if the plugin unique identifier is already installed by other tenant
        """
        manager = PluginInstaller()
        return manager.fetch_plugin_by_identifier(tenant_id, plugin_unique_identifier)

    @staticmethod
    def is_plugin_verified(tenant_id: str, plugin_unique_identifier: str) -> bool:
        """
        Check if the plugin is verified
        """
        manager = PluginInstaller()
        try:
            return manager.fetch_plugin_manifest(tenant_id, plugin_unique_identifier).verified
        except Exception:
            return False

    @staticmethod
    def install_from_marketplace_pkg(tenant_id: str, plugin_unique_identifiers: Sequence[str]):
        """
        Install plugin from marketplace package files,
        returns installation task id
        """
        if not dify_config.MARKETPLACE_ENABLED:
            raise ValueError("marketplace is not enabled")

        manager = PluginLifecycleClient()

        # collect actual plugin_unique_identifiers
        actual_plugin_unique_identifiers = []
        metas = []
        permission = installation.require_permission()

        # check if already downloaded
        for plugin_unique_identifier in plugin_unique_identifiers:
            try:
                manager.fetch_plugin_manifest(tenant_id, plugin_unique_identifier)
            except Exception:
                # plugin not downloaded yet, download and upload pkg
                pkg = installation.download_package(plugin_unique_identifier)
                response = manager.upload_pkg(
                    tenant_id,
                    pkg,
                    verify_signature=permission.restrict_to_marketplace_only,
                )
                # check if the plugin is available to install
                installation.check_scope(response.verification)
                # use response plugin_unique_identifier
                actual_plugin_unique_identifiers.append(response.unique_identifier)
                metas.append({"plugin_unique_identifier": response.unique_identifier})
            else:
                # already downloaded, the cached pkg still has to satisfy the installation scope
                plugin_decode_response = manager.decode_plugin_from_identifier(tenant_id, plugin_unique_identifier)
                installation.check_scope(plugin_decode_response.verification)
                actual_plugin_unique_identifiers.append(plugin_unique_identifier)
                metas.append({"plugin_unique_identifier": plugin_unique_identifier})

        result = manager.install_from_identifiers(
            tenant_id,
            actual_plugin_unique_identifiers,
            PluginInstallationSource.Marketplace,
            metas,
        )
        PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return result

    @staticmethod
    def check_tools_existence(tenant_id: str, provider_ids: Sequence[GenericProviderID]) -> Sequence[bool]:
        """
        Check if the tools exist
        """
        manager = PluginInstaller()
        return manager.check_tools_existence(tenant_id, provider_ids)
