from unittest.mock import MagicMock, call, patch

import pytest

from clients.plugin.catalog import PluginListWithoutTotalResponse
from core.plugin.impl.asset import PluginAssetManager
from domain.plugins.catalog import CategoryFilter
from extensions.ext_redis import RedisClientWrapper
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from services.entities.model_provider_entities import PluginModelProviderBinding
from services.plugin.catalog_gateway import DaemonCatalog
from services.plugin.remote_model_cache import RemoteModelCache


@pytest.mark.parametrize(
    ("page", "more", "query", "tags", "complete"),
    [
        (1, False, "", [], True),
        (2, False, "", [], False),
        (1, True, "", [], False),
        (1, False, "openai", [], False),
        (1, False, "", ["tag"], False),
    ],
)
def test_only_a_complete_page_reconciles_remote_disconnect(
    redis_transport: tuple[RedisClientWrapper, MagicMock],
    page: int,
    more: bool,
    query: str,
    tags: list[str],
    complete: bool,
) -> None:
    redis, commands = redis_transport
    commands.return_value = b"previous"
    invalidated: list[str] = []
    catalog = DaemonCatalog(RemoteModelCache(redis, lambda _: None, invalidated.append))
    with patch.object(
        DaemonCatalog,
        "list_plugins_by_category",
        return_value=PluginListWithoutTotalResponse(list=[], has_more=more),
    ):
        catalog.category("tenant", "model", page, 10, CategoryFilter(query, tags, "en_US"))
    if complete:
        assert invalidated == ["tenant"]
        key = "plugin_model_providers_remote_debug:tenant_id:tenant"
        assert commands.call_args_list == [call("GET", key, keys=[key]), call("DEL", key)]
    else:
        assert not invalidated
        commands.assert_not_called()


@pytest.mark.parametrize(("filename", "mime"), [("tool.svg", "image/svg+xml"), ("unknown", "application/octet-stream")])
def test_public_icons_keep_the_requested_tenant_and_mime(
    redis_transport: tuple[RedisClientWrapper, MagicMock], filename: str, mime: str
) -> None:
    with patch.object(PluginAssetManager, "fetch_asset", return_value=b"icon") as fetch:
        catalog = DaemonCatalog(RemoteModelCache(redis_transport[0], lambda _: None, lambda _: None))
        assert catalog.get_asset("tenant", filename) == (b"icon", mime)
    fetch.assert_called_once_with("tenant", filename)


@pytest.mark.parametrize("cached_ids", [None, {"org/example"}, {"org/old"}])
def test_same_remote_marker_only_refreshes_an_incomplete_provider_cache(
    redis_transport: tuple[RedisClientWrapper, MagicMock], cached_ids: set[str] | None
) -> None:
    redis, commands = redis_transport
    marker = "org/example:org/example:1"
    commands.return_value = marker.encode()
    invalidated: list[str] = []
    cache = RemoteModelCache(redis, lambda _: cached_ids, invalidated.append)
    binding = PluginModelProviderBinding(
        provider="model",
        installation_id="installed",
        plugin_id="org/example",
        plugin_unique_identifier="org/example:1",
        runtime_type="debug",
        source=PluginInstallationSource.Remote,
        version="1",
    )
    cache.reconcile("tenant", [binding])
    assert invalidated == (["tenant"] if cached_ids == {"org/old"} else [])
    assert commands.call_args.args[0] == "SETEX"
    assert commands.call_args.args[-1] == marker
