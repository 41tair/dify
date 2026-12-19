from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest

from core.plugin.entities.marketplace import MarketplacePluginDeclaration
from core.plugin.entities.plugin import PluginResourceRequirements
from core.tools.entities.common_entities import I18nObject
from extensions.ext_redis import RedisClientWrapper
from services.plugin.catalog_contracts import LatestPluginCache
from services.plugin.catalog_marketplace import MarketplaceVersions

CACHED = LatestPluginCache(
    plugin_id="org/cache",
    version="1",
    unique_identifier="org/cache:1",
    status="active",
    deprecated_reason="",
    alternative_plugin_id="",
)


@pytest.mark.parametrize("enabled", [True, False])
def test_latest_keeps_cached_metadata_when_offline_and_only_fetches_misses(
    redis_transport: tuple[RedisClientWrapper, MagicMock], config_overrides: Callable[..., None], enabled: bool
) -> None:
    config_overrides(MARKETPLACE_ENABLED=enabled)
    redis, commands = redis_transport
    commands.side_effect = [CACHED.model_dump_json().encode(), None, None, True]
    manifest = MarketplacePluginDeclaration(
        name="new",
        org="org",
        icon="new.svg",
        label=I18nObject(en_US="New"),
        brief=I18nObject(en_US="Description"),
        resource=PluginResourceRequirements(memory=1024),
        plugin_id="org/new",
        latest_version="2",
        latest_package_identifier="org/new:2",
        status="deleted",
        deprecated_reason="retired",
        alternative_plugin_id="org/other",
    )
    unrelated = manifest.model_copy(update={"plugin_id": "org/unrelated"})
    with patch(
        "services.plugin.catalog_marketplace.batch_fetch_plugin_manifests", return_value=[unrelated, manifest]
    ) as fetch:
        result = MarketplaceVersions(redis).latest(["org/cache", "org/new", "org/missing", "org/new"])
    assert set(result) == {"org/cache", "org/new", "org/missing"}
    assert result["org/cache"] == CACHED
    assert result["org/missing"] is None
    if enabled:
        fetch.assert_called_once_with(["org/new", "org/missing"])
        assert commands.call_count == 4
        latest = result["org/new"]
        assert latest is not None
        assert latest.status == "deleted"
        assert latest.alternative_plugin_id == "org/other"
        commands.assert_called_with("SETEX", "plugin_service:latest_plugin:org/new", 300, latest.model_dump_json())
    else:
        fetch.assert_not_called()
        assert result["org/new"] is None
        assert commands.call_count == 3


def test_cache_failure_returns_previous_hits(redis_transport: tuple[RedisClientWrapper, MagicMock]) -> None:
    redis, commands = redis_transport
    commands.side_effect = [CACHED.model_dump_json(), ConnectionError()]
    assert MarketplaceVersions(redis).latest(["org/cache", "org/missing"]) == {"org/cache": CACHED}
