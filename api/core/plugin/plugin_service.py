"""Core plugin service and tenant-scoped plugin metadata cache ownership.

This module owns plugin daemon management calls that are shared by API services
and core runtimes. Plugin model provider discovery is cached here, alongside
plugin install, uninstall, and upgrade invalidation, so all cache mutations for
plugin-owned provider metadata stay tenant-scoped and in one place.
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
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session
from yarl import URL

from clients.plugin.catalog import resolve_model_provider_installation_sources
from configs import dify_config
from core.helper import marketplace
from core.helper.download import download_with_size_limit
from core.helper.model_provider_cache import ProviderCredentialsCache, ProviderCredentialsCacheType
from core.plugin.entities.bundle import PluginBundleDependency
from core.plugin.entities.plugin import (
    PluginInstallationSource,
)
from core.plugin.entities.plugin_daemon import (
    PluginDecodeResponse,
    PluginInstallTask,
    PluginInstallTaskStatus,
    PluginModelProviderBinding,
    PluginModelProviderDeclaration,
    PluginModelProviderEntity,
)
from core.plugin.impl.debugging import PluginDebuggingClient
from core.plugin.impl.exc import PluginDaemonClientSideError
from core.plugin.impl.model import PluginModelClient
from core.plugin.impl.plugin import PluginInstaller
from enums import DeploymentEdition
from extensions.ext_database import db
from extensions.ext_redis import redis_client
from models.provider import Provider, ProviderCredential, TenantPreferredModelProvider
from models.provider_ids import GenericProviderID, ModelProviderID
from services.enterprise.plugin_manager_service import (
    PluginManagerService,
    PreUninstallPluginRequest,
)
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin import installation
from services.plugin.remote_model_cache import RemoteModelCache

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
    PLUGIN_INSTALL_TASK_TERMINAL_STATUSES = (PluginInstallTaskStatus.Success, PluginInstallTaskStatus.Failed)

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

    @staticmethod
    def _check_marketplace_only_permission() -> None:
        """
        Check if the marketplace only permission is enabled
        """
        permission = installation.require_permission()
        if permission.restrict_to_marketplace_only:
            raise PluginInstallationForbiddenError("Plugin installation is restricted to marketplace only")

    @staticmethod
    def get_debugging_key(tenant_id: str) -> str:
        """
        get the debugging key of the tenant
        """
        manager = PluginDebuggingClient()
        return manager.get_debugging_key(tenant_id)

    @staticmethod
    def list_model_provider_bindings(
        tenant_id: str, *, client: PluginModelClient | None = None
    ) -> Sequence[PluginModelProviderBinding]:
        """Return fresh model bindings and reconcile remote-debug provider metadata before it is read."""
        model_client = client or PluginModelClient()
        bindings = model_client.fetch_model_provider_bindings(tenant_id)
        RemoteModelCache(
            redis_client,
            PluginService.cached_model_provider_plugin_ids,
            PluginService.invalidate_plugin_model_providers_cache,
        ).reconcile(tenant_id, bindings)
        return bindings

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
    def fetch_install_tasks(tenant_id: str, page: int, page_size: int) -> Sequence[PluginInstallTask]:
        """
        Fetch plugin installation tasks
        """
        manager = PluginInstaller()
        tasks = manager.fetch_plugin_installation_tasks(tenant_id, page, page_size)
        if any(task.status in PluginService.PLUGIN_INSTALL_TASK_TERMINAL_STATUSES for task in tasks):
            PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return tasks

    @staticmethod
    def fetch_install_task(tenant_id: str, task_id: str) -> PluginInstallTask:
        manager = PluginInstaller()
        task = manager.fetch_plugin_installation_task(tenant_id, task_id)
        if task.status in PluginService.PLUGIN_INSTALL_TASK_TERMINAL_STATUSES:
            PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return task

    @staticmethod
    def delete_install_task(tenant_id: str, task_id: str) -> bool:
        """
        Delete a plugin installation task
        """
        manager = PluginInstaller()
        return manager.delete_plugin_installation_task(tenant_id, task_id)

    @staticmethod
    def delete_all_install_task_items(
        tenant_id: str,
    ) -> bool:
        """
        Delete all plugin installation task items
        """
        manager = PluginInstaller()
        return manager.delete_all_plugin_installation_task_items(tenant_id)

    @staticmethod
    def delete_install_task_item(tenant_id: str, task_id: str, identifier: str) -> bool:
        """
        Delete a plugin installation task item
        """
        manager = PluginInstaller()
        return manager.delete_plugin_installation_task_item(tenant_id, task_id, identifier)

    @staticmethod
    def _retain_plugin_version_for_enterprise(tenant_id: str, plugin_unique_identifier: str) -> None:
        """Tell the enterprise plugin manager before a tenant drops a plugin version.

        Uninstalling and upgrading both remove a version from the tenant. When no tenant uses
        the version any more, the plugin daemon deletes its records, but nothing deletes the
        version's runtime (on Kubernetes: its DifyPlugin, Deployment and pods). The enterprise
        plugin manager therefore keeps the version referenced, so it stays listed in the
        enterprise console and its runtime is removed when an admin uninstalls it there.
        The call is synchronous and never raises: a failure is logged and the caller goes on.
        """
        if dify_config.DEPLOYMENT_EDITION != DeploymentEdition.ENTERPRISE:
            return
        PluginManagerService.try_pre_uninstall_plugin(
            PreUninstallPluginRequest(
                tenant_id=tenant_id,
                plugin_unique_identifier=plugin_unique_identifier,
            )
        )

    @staticmethod
    def upgrade_plugin_with_marketplace(
        tenant_id: str, original_plugin_unique_identifier: str, new_plugin_unique_identifier: str
    ):
        """
        Upgrade plugin with marketplace
        """
        if not dify_config.MARKETPLACE_ENABLED:
            raise ValueError("marketplace is not enabled")

        if original_plugin_unique_identifier == new_plugin_unique_identifier:
            raise ValueError("you should not upgrade plugin with the same plugin")

        # check if plugin pkg is already downloaded
        manager = PluginInstaller()

        permission = installation.require_permission()

        try:
            manager.fetch_plugin_manifest(tenant_id, new_plugin_unique_identifier)
        except Exception:
            # plugin not downloaded yet, download and upload pkg
            pkg = installation.download_package(new_plugin_unique_identifier)
            response = manager.upload_pkg(
                tenant_id,
                pkg,
                verify_signature=permission.restrict_to_marketplace_only,
            )

            # check if the plugin is available to install
            installation.check_scope(response.verification)
        else:
            # already downloaded, the cached pkg still has to satisfy the installation scope
            decode_response = manager.decode_plugin_from_identifier(tenant_id, new_plugin_unique_identifier)
            installation.check_scope(decode_response.verification)
            marketplace.record_install_plugin_event(new_plugin_unique_identifier)

        PluginService._retain_plugin_version_for_enterprise(tenant_id, original_plugin_unique_identifier)
        result = manager.upgrade_plugin(
            tenant_id,
            original_plugin_unique_identifier,
            new_plugin_unique_identifier,
            PluginInstallationSource.Marketplace,
            {
                "plugin_unique_identifier": new_plugin_unique_identifier,
            },
        )
        PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return result

    @staticmethod
    def upgrade_plugin_with_github(
        tenant_id: str,
        original_plugin_unique_identifier: str,
        new_plugin_unique_identifier: str,
        repo: str,
        version: str,
        package: str,
    ):
        """
        Upgrade plugin with github
        """
        PluginService._check_marketplace_only_permission()
        manager = PluginInstaller()
        PluginService._retain_plugin_version_for_enterprise(tenant_id, original_plugin_unique_identifier)
        result = manager.upgrade_plugin(
            tenant_id,
            original_plugin_unique_identifier,
            new_plugin_unique_identifier,
            PluginInstallationSource.Github,
            {
                "repo": repo,
                "version": version,
                "package": package,
            },
        )
        PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return result

    @staticmethod
    def upload_pkg(tenant_id: str, pkg: bytes, verify_signature: bool = False) -> PluginDecodeResponse:
        """
        Upload plugin package files

        returns: plugin_unique_identifier
        """
        PluginService._check_marketplace_only_permission()
        manager = PluginInstaller()
        permission = installation.require_permission()
        response = manager.upload_pkg(
            tenant_id,
            pkg,
            verify_signature=permission.restrict_to_marketplace_only,
        )
        installation.check_scope(response.verification)

        return response

    @staticmethod
    def upload_pkg_from_github(
        tenant_id: str, repo: str, version: str, package: str, verify_signature: bool = False
    ) -> PluginDecodeResponse:
        """
        Install plugin from github release package files,
        returns plugin_unique_identifier
        """
        PluginService._check_marketplace_only_permission()
        try:
            pkg = download_with_size_limit(
                f"https://github.com/{repo}/releases/download/{version}/{package}",
                dify_config.PLUGIN_MAX_PACKAGE_SIZE,
            )
        except ValueError as e:
            raise PluginDaemonClientSideError(str(e)) from e
        permission = installation.require_permission()

        manager = PluginInstaller()
        response = manager.upload_pkg(
            tenant_id,
            pkg,
            verify_signature=permission.restrict_to_marketplace_only,
        )
        installation.check_scope(response.verification)

        return response

    @staticmethod
    def upload_bundle(
        tenant_id: str, bundle: bytes, verify_signature: bool = False
    ) -> Sequence[PluginBundleDependency]:
        """
        Upload a plugin bundle and return the dependencies.
        """
        manager = PluginInstaller()
        PluginService._check_marketplace_only_permission()
        return manager.upload_bundle(tenant_id, bundle, verify_signature)

    @staticmethod
    def install_from_local_pkg(tenant_id: str, plugin_unique_identifiers: Sequence[str]):
        PluginService._check_marketplace_only_permission()

        manager = PluginInstaller()

        for plugin_unique_identifier in plugin_unique_identifiers:
            resp = manager.decode_plugin_from_identifier(tenant_id, plugin_unique_identifier)
            installation.check_scope(resp.verification)

        result = manager.install_from_identifiers(
            tenant_id,
            plugin_unique_identifiers,
            PluginInstallationSource.Package,
            [
                {"plugin_unique_identifier": plugin_unique_identifier}
                for plugin_unique_identifier in plugin_unique_identifiers
            ],
        )
        PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return result

    @staticmethod
    def install_from_github(tenant_id: str, plugin_unique_identifier: str, repo: str, version: str, package: str):
        """
        Install plugin from github release package files,
        returns plugin_unique_identifier
        """
        PluginService._check_marketplace_only_permission()

        manager = PluginInstaller()
        plugin_decode_response = manager.decode_plugin_from_identifier(tenant_id, plugin_unique_identifier)
        installation.check_scope(plugin_decode_response.verification)

        result = manager.install_from_identifiers(
            tenant_id,
            [plugin_unique_identifier],
            PluginInstallationSource.Github,
            [
                {
                    "repo": repo,
                    "version": version,
                    "package": package,
                }
            ],
        )
        PluginService.invalidate_plugin_model_providers_cache(tenant_id)
        return result

    @staticmethod
    def install_from_marketplace_pkg(tenant_id: str, plugin_unique_identifiers: Sequence[str]):
        """
        Install plugin from marketplace package files,
        returns installation task id
        """
        if not dify_config.MARKETPLACE_ENABLED:
            raise ValueError("marketplace is not enabled")

        manager = PluginInstaller()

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
    def uninstall(tenant_id: str, plugin_installation_id: str, *, preserve_credentials: bool = False) -> bool:
        """Uninstall a plugin and optionally retain model-provider credentials for replacement."""
        manager = PluginInstaller()

        # Resolve the trusted plugin ID before the daemon removes the installation record.
        plugins = manager.list_plugins(tenant_id)
        plugin = next((p for p in plugins if p.installation_id == plugin_installation_id), None)

        if not plugin:
            result = manager.uninstall(tenant_id, plugin_installation_id)
            if result:
                PluginService.invalidate_plugin_model_providers_cache(tenant_id)
            return result

        PluginService._retain_plugin_version_for_enterprise(tenant_id, plugin.plugin_unique_identifier)

        result = manager.uninstall(tenant_id, plugin_installation_id)
        if not result:
            return False

        if preserve_credentials:
            logger.info("Preserving credentials while replacing plugin: %s", plugin.plugin_id)
        else:
            plugin_id = plugin.plugin_id
            logger.info("Deleting credentials after uninstalling plugin: %s", plugin_id)
            provider_ids: Sequence[str] = []

            with Session(db.engine) as session, session.begin():
                session.execute(
                    delete(TenantPreferredModelProvider).where(
                        TenantPreferredModelProvider.tenant_id == tenant_id,
                        TenantPreferredModelProvider.provider_name.like(f"{plugin_id}/%"),
                    )
                )

                credential_ids = session.scalars(
                    select(ProviderCredential.id).where(
                        ProviderCredential.tenant_id == tenant_id,
                        ProviderCredential.provider_name.like(f"{plugin_id}/%"),
                    )
                ).all()

                if not credential_ids:
                    logger.info("No credentials found for plugin: %s", plugin_id)
                else:
                    provider_ids = session.scalars(
                        select(Provider.id).where(
                            Provider.tenant_id == tenant_id,
                            Provider.provider_name.like(f"{plugin_id}/%"),
                            Provider.credential_id.in_(credential_ids),
                        )
                    ).all()

                    session.execute(update(Provider).where(Provider.id.in_(provider_ids)).values(credential_id=None))
                    session.execute(
                        delete(ProviderCredential).where(
                            ProviderCredential.id.in_(credential_ids),
                        )
                    )

                    logger.info(
                        "Completed deleting credentials and cleaning provider associations for plugin: %s",
                        plugin_id,
                    )

            for provider_id in provider_ids:
                ProviderCredentialsCache(
                    tenant_id=tenant_id,
                    identity_id=provider_id,
                    cache_type=ProviderCredentialsCacheType.PROVIDER,
                ).delete()

            from core.provider_manager import ProviderConfigurationCacheSource, ProviderManager

            ProviderManager.invalidate_configurations_cache(
                tenant_id,
                sources=(
                    ProviderConfigurationCacheSource.PREFERRED_MODEL_PROVIDERS,
                    ProviderConfigurationCacheSource.PROVIDER_CREDENTIALS,
                ),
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
