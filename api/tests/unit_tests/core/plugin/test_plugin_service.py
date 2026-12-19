import datetime
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import zstandard
from pydantic import TypeAdapter
from redis import RedisError
from sqlalchemy.orm import Session, sessionmaker

from core.plugin.entities.plugin_daemon import PluginModelProviderDeclaration, PluginModelProviderEntity
from core.plugin.impl.plugin import PluginInstaller
from core.provider_manager import ProviderManager
from enums import DeploymentEdition
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.provider_entities import ConfigurateMethod, ProviderEntity
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from services.feature_service import ProviderCatalogBilling

MODULE = "core.plugin.plugin_service"
TENANT_ID = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT_ID = "22222222-2222-2222-2222-222222222222"
USER_ID = "33333333-3333-3333-3333-333333333333"


@pytest.fixture(autouse=True)
def _plugin_config(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        MARKETPLACE_ENABLED=True,
        PLUGIN_MODEL_PROVIDERS_CACHE_TTL=86400,
        PLUGIN_MODEL_PROVIDERS_CACHE_ENABLED=True,
        DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY,
    )


@pytest.fixture(autouse=True)
def _clear_parsed_provider_cache() -> Iterator[None]:
    """Keep the process-local provider cache isolated between tests."""
    from core.plugin.plugin_service import PluginService

    with PluginService._parsed_plugin_model_providers_cache_lock:
        PluginService._parsed_plugin_model_providers_cache.clear()
    yield
    with PluginService._parsed_plugin_model_providers_cache_lock:
        PluginService._parsed_plugin_model_providers_cache.clear()


def _build_provider_entity(
    provider: str = "openai",
    installation_source: PluginInstallationSource | None = PluginInstallationSource.Marketplace,
) -> PluginModelProviderDeclaration:
    return PluginModelProviderDeclaration(
        provider=f"langgenius/{provider}/{provider}",
        plugin_unique_identifier=f"langgenius/{provider}:1.0.0@checksum",
        installation_source=installation_source,
        label=I18nObject(en_US=provider.title()),
        supported_model_types=[],
        configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
    )


def _build_plugin_model_provider(
    *,
    tenant_id: str = "tenant-1",
    provider: str = "openai",
    installation_source: PluginInstallationSource | None = PluginInstallationSource.Marketplace,
) -> PluginModelProviderEntity:
    return PluginModelProviderEntity(
        id=uuid.uuid4().hex,
        created_at=datetime.datetime.now(),
        updated_at=datetime.datetime.now(),
        provider=provider,
        tenant_id=tenant_id,
        plugin_unique_identifier=f"langgenius/{provider}:1.0.0@checksum",
        plugin_id=f"langgenius/{provider}",
        installation_source=installation_source,
        declaration=ProviderEntity(
            provider=provider,
            label=I18nObject(en_US=provider.title()),
            supported_model_types=[],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
        ),
    )


def _build_remote_model_plugin(
    *, plugin_id: str = "langgenius/debug-model", plugin_unique_identifier: str = "langgenius/debug-model:1.0.0"
) -> SimpleNamespace:
    return SimpleNamespace(
        plugin_id=plugin_id,
        plugin_unique_identifier=plugin_unique_identifier,
        source=PluginInstallationSource.Remote,
    )


def _provider_cache_key(tenant_id: str, generation: int | None = None) -> str:
    if generation is None:
        return f"plugin_model_providers:tenant_id:{tenant_id}"

    return f"plugin_model_providers:tenant_id:{tenant_id}:generation:{generation}"


def _provider_generation_key(tenant_id: str) -> str:
    return f"plugin_model_providers_generation:tenant_id:{tenant_id}"


class TestPluginModelProviderCache:
    def test_reuses_parsed_provider_payload_without_revalidating_json(self) -> None:
        """An unchanged Redis payload should pay Pydantic validation only once per process."""
        from core.plugin.plugin_service import PluginService, _provider_entities_adapter

        payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([_build_provider_entity()])
        with patch.object(
            _provider_entities_adapter,
            "validate_json",
            wraps=_provider_entities_adapter.validate_json,
        ) as validate_json:
            first = PluginService._get_or_parse_plugin_model_providers_cache_payload(payload)
            second = PluginService._get_or_parse_plugin_model_providers_cache_payload(payload)

        assert second is first
        assert validate_json.call_count == 1

    def test_changed_provider_payload_is_parsed_separately(self) -> None:
        """Content-addressing must not return stale declarations after a Redis payload change."""
        from core.plugin.plugin_service import PluginService, _provider_entities_adapter

        first_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([_build_provider_entity()])
        second_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json(
            [_build_provider_entity(provider="anthropic")]
        )
        with patch.object(
            _provider_entities_adapter,
            "validate_json",
            wraps=_provider_entities_adapter.validate_json,
        ) as validate_json:
            first = PluginService._get_or_parse_plugin_model_providers_cache_payload(first_payload)
            second = PluginService._get_or_parse_plugin_model_providers_cache_payload(second_payload)

        assert first[0].provider == "langgenius/openai/openai"
        assert second[0].provider == "langgenius/anthropic/anthropic"
        assert validate_json.call_count == 2

    def test_parsed_provider_cache_is_bounded(self) -> None:
        """Distinct provider payloads should evict least-recently-used entries."""
        from core.plugin.plugin_service import PluginService

        for index in range(PluginService.PLUGIN_MODEL_PROVIDERS_PARSED_CACHE_MAX_ENTRIES + 1):
            payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json(
                [_build_provider_entity(provider=f"provider-{index}")]
            )
            PluginService._get_or_parse_plugin_model_providers_cache_payload(payload)

        assert (
            len(PluginService._parsed_plugin_model_providers_cache)
            == PluginService.PLUGIN_MODEL_PROVIDERS_PARSED_CACHE_MAX_ENTRIES
        )

    def test_store_cached_plugin_model_providers_compresses_large_payload(self) -> None:
        """Large provider metadata payloads are compressed before being stored in Redis."""
        large_provider = _build_provider_entity()
        large_provider.label = I18nObject(en_US="OpenAI " * 10000)
        raw_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([large_provider])
        cache_key = _provider_cache_key("tenant-1", 0)

        with patch(f"{MODULE}.redis_client") as redis_client:
            from core.plugin.plugin_service import PluginService

            PluginService._store_cached_plugin_model_providers("tenant-1", 0, [large_provider])

        redis_client.setex.assert_called_once()
        stored_key, ttl, stored_payload = redis_client.setex.call_args.args
        assert stored_key == cache_key
        assert ttl == 86400
        assert isinstance(stored_payload, bytes)
        prefix = PluginService.PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_PREFIX
        assert stored_payload.startswith(prefix)
        assert len(stored_payload) < len(raw_payload)
        assert zstandard.decompress(stored_payload[len(prefix) :]) == raw_payload

    def test_fetch_plugin_model_providers_reads_compressed_cached_provider_without_calling_daemon(self) -> None:
        """Compressed tenant cache entries are decoded before provider schema validation."""
        cached_provider = _build_provider_entity()
        cached_provider.label = I18nObject(en_US="OpenAI " * 10000)
        cached_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([cached_provider])
        generation_key = _provider_generation_key("tenant-1")
        cache_key = _provider_cache_key("tenant-1", 0)

        from core.plugin.plugin_service import PluginService

        compressed_payload = PluginService.PLUGIN_MODEL_PROVIDERS_CACHE_COMPRESSION_PREFIX + zstandard.compress(
            cached_payload, level=1
        )

        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.return_value = [compressed_payload]
            client = Mock()

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]
        assert result[0].plugin_unique_identifier == "langgenius/openai:1.0.0@checksum"
        assert result[0].label.en_us == "OpenAI " * 10000
        client.fetch_model_providers.assert_not_called()
        redis_client.setex.assert_not_called()
        redis_client.get.assert_called_once_with(generation_key)
        redis_client.mget.assert_called_once_with([cache_key])

    def test_fetch_plugin_model_providers_returns_cached_provider_without_calling_daemon(
        self, sqlite_session_factory: sessionmaker[Session]
    ) -> None:
        """A cached package source remains available to the system configuration guard."""
        cached_provider = _build_provider_entity(installation_source=PluginInstallationSource.Package)
        cached_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([cached_provider])
        generation_key = _provider_generation_key("tenant-1")
        cache_key = _provider_cache_key("tenant-1", 0)

        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.return_value = [cached_payload]

            from core.plugin.plugin_service import PluginService

            client = Mock()
            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]
        assert result[0].installation_source == PluginInstallationSource.Package
        provider_manager = ProviderManager(model_runtime=Mock(), session_maker=sqlite_session_factory)
        with (
            patch(
                "core.provider_manager.ext_hosting_provider.hosting_configuration.provider_map",
                {result[0].provider: SimpleNamespace(enabled=True)},
            ),
            patch("core.plugin.plugin_service.PluginService.is_plugin_verified") as is_plugin_verified,
        ):
            system_configuration = provider_manager._to_system_configuration(
                ProviderCatalogBilling("tenant-1"), result[0], []
            )

        assert system_configuration.enabled is False
        is_plugin_verified.assert_not_called()
        client.fetch_model_providers.assert_not_called()
        redis_client.setex.assert_not_called()
        redis_client.get.assert_called_once_with(generation_key)
        redis_client.mget.assert_called_once_with([cache_key])

    def test_fetch_plugin_model_providers_invalidates_legacy_cache_without_plugin_identity(self) -> None:
        """Legacy provider cache entries are refreshed before they can reach system configuration."""
        legacy_provider = ProviderEntity(
            provider="langgenius/openai/openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
        )
        legacy_payload = TypeAdapter(list[ProviderEntity]).dump_json([legacy_provider])
        generation_key = _provider_generation_key("tenant-1")
        cache_key = _provider_cache_key("tenant-1", 0)
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
        ):
            redis_client.get.side_effect = [None, None, None]
            redis_client.mget.side_effect = [[legacy_payload], [None]]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        redis_client.delete.assert_called_once_with(cache_key)
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == cache_key
        assert redis_client.setex.call_args.args[1] == 86400
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]
        redis_client.get.assert_has_calls([call(generation_key), call(generation_key), call(generation_key)])
        assert redis_client.mget.call_args_list == [
            call([cache_key]),
            call([cache_key]),
        ]

    def test_fetch_plugin_model_providers_bypasses_redis_when_cache_disabled(
        self, config_overrides: Callable[..., None]
    ) -> None:
        """With the cache disabled the daemon is the only source, and Redis is never touched."""
        config_overrides(PLUGIN_MODEL_PROVIDERS_CACHE_ENABLED=False)
        with patch(f"{MODULE}.redis_client") as redis_client:
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            first = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)
            second = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert [provider.provider for provider in first] == ["langgenius/openai/openai"]
        assert [provider.provider for provider in second] == ["langgenius/openai/openai"]
        assert first[0].plugin_unique_identifier == "langgenius/openai:1.0.0@checksum"
        assert client.fetch_model_providers.call_count == 2
        redis_client.get.assert_not_called()
        redis_client.mget.assert_not_called()
        redis_client.setex.assert_not_called()
        redis_client.lock.assert_not_called()

    def test_fetch_plugin_model_providers_resolves_missing_installation_source(
        self, config_overrides: Callable[..., None]
    ) -> None:
        config_overrides(PLUGIN_MODEL_PROVIDERS_CACHE_ENABLED=False)
        provider = _build_plugin_model_provider(installation_source=None)
        installation = SimpleNamespace(
            plugin_unique_identifier=provider.plugin_unique_identifier,
            source=PluginInstallationSource.Package,
        )

        from core.plugin.plugin_service import PluginService

        with (
            patch.object(
                PluginInstaller, "fetch_plugin_installation_by_ids", return_value=[installation]
            ) as list_installations,
        ):
            client = Mock()
            client.fetch_model_providers.return_value = [provider]

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        list_installations.assert_called_once_with("tenant-1", [provider.plugin_id])
        assert result[0].installation_source == PluginInstallationSource.Package

    def test_fetch_plugin_model_providers_refetches_when_cache_read_fails(self) -> None:
        """Redis read failures do not block provider discovery for the tenant."""
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.side_effect = RedisError("redis unavailable")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_refetches_when_cached_payload_batch_read_fails(self) -> None:
        """Redis mget failures do not block provider discovery for the tenant."""
        cache_key = _provider_cache_key("tenant-1", 0)
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.side_effect = RedisError("redis unavailable")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.mget.assert_called_once_with([cache_key])
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_returns_fresh_result_when_cache_write_fails(self) -> None:
        """Redis write failures are non-fatal after fresh provider data has been fetched."""
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.setex.side_effect = RedisError("redis unavailable")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_waits_for_concurrent_refresh_cache_fill(self) -> None:
        """A cache miss waits for the active tenant refresh instead of stampeding the daemon."""
        cached_provider = _build_provider_entity()
        cached_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([cached_provider])
        cache_key = _provider_cache_key("tenant-1", 0)

        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.side_effect = [[None], [cached_payload]]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider(provider="anthropic")]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        redis_client.lock.assert_called_once_with(
            PluginService._get_plugin_model_providers_lock_key("tenant-1", 0),
            timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
            sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
        )
        redis_client.lock.return_value.acquire.assert_called_once_with(
            blocking=True,
            blocking_timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_TIMEOUT,
        )
        assert redis_client.mget.call_args_list == [
            call([cache_key]),
            call([cache_key]),
        ]
        redis_client.lock.return_value.release.assert_called_once()
        client.fetch_model_providers.assert_not_called()
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_falls_back_when_refresh_lock_wait_times_out(self) -> None:
        """A request should stop waiting and fetch directly instead of surfacing lock contention."""
        cache_key = _provider_cache_key("tenant-1", 0)
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_TIMEOUT", 0),
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.lock.return_value.acquire.return_value = False
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        redis_client.lock.assert_called_once_with(
            PluginService._get_plugin_model_providers_lock_key("tenant-1", 0),
            timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
            sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
        )
        redis_client.lock.return_value.acquire.assert_called_once_with(blocking=True, blocking_timeout=0)
        redis_client.lock.return_value.release.assert_not_called()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == cache_key
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_restarts_lock_path_after_generation_changes(self) -> None:
        """Waiters re-read provider generation before trying to become the next refresh owner."""
        generation_key = _provider_generation_key("tenant-1")
        stale_cache_key = _provider_cache_key("tenant-1", 0)
        new_cache_key = _provider_cache_key("tenant-1", 1)
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", side_effect=[100.0, 100.0, 100.5, 101.0]),
        ):
            redis_client.get.side_effect = [None, b"1", b"1", b"1", b"1"]
            redis_client.mget.side_effect = [[None], [None], [None], [None]]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider(provider="anthropic")]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert redis_client.get.call_args_list == [
            call(generation_key),
            call(generation_key),
            call(generation_key),
            call(generation_key),
            call(generation_key),
        ]
        assert redis_client.mget.call_args_list == [
            call([stale_cache_key]),
            call([new_cache_key]),
            call([new_cache_key]),
            call([new_cache_key]),
        ]
        assert redis_client.lock.call_args_list == [
            call(
                PluginService._get_plugin_model_providers_lock_key("tenant-1", 0),
                timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
                sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
            ),
            call(
                PluginService._get_plugin_model_providers_lock_key("tenant-1", 1),
                timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
                sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
            ),
        ]
        assert redis_client.lock.return_value.acquire.call_args_list == [
            call(blocking=True, blocking_timeout=2.0),
            call(blocking=True, blocking_timeout=1.5),
        ]
        assert redis_client.lock.return_value.release.call_count == 2
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == new_cache_key
        assert [provider.provider for provider in result] == ["langgenius/anthropic/anthropic"]

    def test_fetch_plugin_model_providers_falls_back_when_generation_retries_exhaust_wait_budget(self) -> None:
        """Generation retry loops share one request-local lock wait deadline before direct fetch fallback."""
        generation_key = _provider_generation_key("tenant-1")
        stale_cache_key = _provider_cache_key("tenant-1", 0)
        new_cache_key = _provider_cache_key("tenant-1", 1)

        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", side_effect=[100.0, 100.0, 102.1]),
        ):
            redis_client.get.side_effect = [None, b"1", b"1", b"1"]
            redis_client.mget.side_effect = [[None], [None], [None]]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider(provider="anthropic")]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert redis_client.get.call_args_list == [
            call(generation_key),
            call(generation_key),
            call(generation_key),
            call(generation_key),
        ]
        assert redis_client.mget.call_args_list == [
            call([stale_cache_key]),
            call([new_cache_key]),
            call([new_cache_key]),
        ]
        redis_client.lock.assert_called_once_with(
            PluginService._get_plugin_model_providers_lock_key("tenant-1", 0),
            timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
            sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
        )
        redis_client.lock.return_value.acquire.assert_called_once_with(blocking=True, blocking_timeout=2.0)
        redis_client.lock.return_value.release.assert_called_once()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == new_cache_key
        assert [provider.provider for provider in result] == ["langgenius/anthropic/anthropic"]

    def test_fetch_plugin_model_providers_releases_owned_refresh_lock_after_store(self) -> None:
        """The refresh owner releases only its token after storing provider metadata."""
        cache_key = _provider_cache_key("tenant-1", 0)

        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        redis_client.lock.assert_called_once_with(
            PluginService._get_plugin_model_providers_lock_key("tenant-1", 0),
            timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_TTL,
            sleep=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_INTERVAL,
        )
        redis_client.lock.return_value.acquire.assert_called_once_with(
            blocking=True,
            blocking_timeout=PluginService.PLUGIN_MODEL_PROVIDERS_LOCK_WAIT_TIMEOUT,
        )
        assert redis_client.mget.call_args_list == [
            call([cache_key]),
            call([cache_key]),
        ]
        redis_client.lock.return_value.release.assert_called_once()
        redis_client.eval.assert_not_called()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_returns_fresh_result_when_refresh_lock_release_fails(self) -> None:
        """Release failures are logged, not allowed to hide a successful daemon refresh."""
        cache_key = _provider_cache_key("tenant-1", 0)

        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.lock.return_value.release.side_effect = RedisError("release failed")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert redis_client.mget.call_args_list == [
            call([cache_key]),
            call([cache_key]),
        ]
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_called_once()
        redis_client.lock.return_value.release.assert_called_once()
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_releases_owned_refresh_lock_when_fetch_fails(self) -> None:
        """Release failures must not hide the daemon failure that happened while owning the lock."""
        cache_key = _provider_cache_key("tenant-1", 0)

        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.lock.return_value.release.side_effect = RedisError("release failed")
            client = Mock()
            client.fetch_model_providers.side_effect = RuntimeError("daemon failed")

            from core.plugin.plugin_service import PluginService

            with pytest.raises(RuntimeError, match="daemon failed"):
                PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert redis_client.mget.call_args_list == [
            call([cache_key]),
            call([cache_key]),
        ]
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_not_called()
        redis_client.lock.return_value.release.assert_called_once()

    def test_fetch_plugin_model_providers_falls_back_when_refresh_lock_acquire_fails(self) -> None:
        """Redis acquire failures degrade to a direct daemon fetch instead of hiding provider data."""
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.monotonic", return_value=100.0),
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.lock.return_value.acquire.side_effect = RedisError("redis unavailable")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        redis_client.lock.return_value.acquire.assert_called_once()
        redis_client.lock.return_value.release.assert_not_called()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_skips_wait_when_refresh_lock_fails(self) -> None:
        """Lock API failures should fall back directly instead of adding timeout latency."""
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.time.sleep") as sleep,
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            redis_client.lock.side_effect = RedisError("redis unavailable")
            redis_client.set.side_effect = AssertionError("raw redis set must not be used for refresh locks")
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        sleep.assert_not_called()
        redis_client.lock.assert_called_once()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_fetch_plugin_model_providers_caches_empty_provider_list(self) -> None:
        """An empty provider list is still a valid refresh result for single-flight waiters."""
        cache_key = _provider_cache_key("tenant-1", 0)
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            client = Mock()
            client.fetch_model_providers.return_value = list[object]()

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert result == ()
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == cache_key
        redis_client.lock.return_value.release.assert_called_once()

    def test_fetch_plugin_model_providers_skips_cache_write_when_generation_changes_during_refresh(self) -> None:
        """A refresh that started before invalidation must not populate the newer generation cache."""
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.side_effect = [None, None, "1"]
            redis_client.mget.return_value = [None]
            client = Mock()
            client.fetch_model_providers.return_value = list[object]()

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert result == ()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.setex.assert_not_called()
        redis_client.lock.return_value.release.assert_called_once()

    def test_fetch_plugin_model_providers_reuses_cached_empty_provider_list(self) -> None:
        """A cached empty list should prevent repeated daemon fetches for tenants without plugin models."""
        empty_payload = TypeAdapter(list[PluginModelProviderDeclaration]).dump_json([])
        cache_key = _provider_cache_key("tenant-1", 0)

        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.return_value = None
            redis_client.mget.return_value = [empty_payload]
            client = Mock()

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        assert result == ()
        redis_client.mget.assert_called_once_with([cache_key])
        client.fetch_model_providers.assert_not_called()

    def test_fetch_plugin_model_providers_creates_default_client_on_cache_miss(self) -> None:
        """The service owns plugin daemon access when no runtime-provided client is injected."""
        with (
            patch(f"{MODULE}.redis_client") as redis_client,
            patch(f"{MODULE}.PluginModelClient") as client_cls,
        ):
            redis_client.get.return_value = None
            redis_client.mget.return_value = [None]
            client = client_cls.return_value
            client.fetch_model_providers.return_value = [_build_plugin_model_provider()]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1")

        client_cls.assert_called_once_with()
        client.fetch_model_providers.assert_called_once_with("tenant-1")
        assert [provider.provider for provider in result] == ["langgenius/openai/openai"]

    def test_invalidate_plugin_model_providers_cache_uses_redis_pipeline(self) -> None:
        with patch(f"{MODULE}.redis_client") as redis_client:
            pipe = redis_client.pipeline.return_value

            from core.plugin.plugin_service import PluginService

            PluginService.invalidate_plugin_model_providers_cache("tenant-1")

        redis_client.pipeline.assert_called_once_with(transaction=False)
        pipe.delete.assert_called_once_with(_provider_cache_key("tenant-1"))
        pipe.incr.assert_called_once_with(_provider_generation_key("tenant-1"))
        pipe.execute.assert_called_once_with()

    def test_invalidate_plugin_model_providers_cache_ignores_redis_pipeline_failure(self) -> None:
        with patch(f"{MODULE}.redis_client") as redis_client:
            pipe = redis_client.pipeline.return_value
            pipe.execute.side_effect = RedisError("redis unavailable")

            from core.plugin.plugin_service import PluginService

            PluginService.invalidate_plugin_model_providers_cache("tenant-1")

        redis_client.pipeline.assert_called_once_with(transaction=False)
        pipe.delete.assert_called_once_with(_provider_cache_key("tenant-1"))
        pipe.incr.assert_called_once_with(_provider_generation_key("tenant-1"))
        pipe.execute.assert_called_once_with()

    def test_fetch_plugin_model_providers_uses_new_generation_cache_after_generation_bump(self) -> None:
        generation_key = _provider_generation_key("tenant-1")
        new_cache_key = _provider_cache_key("tenant-1", 1)
        with patch(f"{MODULE}.redis_client") as redis_client:
            redis_client.get.side_effect = [b"1", b"1", b"1"]
            redis_client.mget.return_value = [None]
            client = Mock()
            client.fetch_model_providers.return_value = [_build_plugin_model_provider(provider="anthropic")]

            from core.plugin.plugin_service import PluginService

            result = PluginService.fetch_plugin_model_providers(tenant_id="tenant-1", client=client)

        client.fetch_model_providers.assert_called_once_with("tenant-1")
        redis_client.get.assert_has_calls([call(generation_key), call(generation_key), call(generation_key)])
        assert redis_client.mget.call_args_list == [
            call([new_cache_key]),
            call([new_cache_key]),
        ]
        redis_client.setex.assert_called_once()
        assert redis_client.setex.call_args.args[0] == new_cache_key
        redis_client.lock.return_value.acquire.assert_called_once()
        redis_client.lock.return_value.release.assert_called_once()
        assert [provider.provider for provider in result] == ["langgenius/anthropic/anthropic"]
