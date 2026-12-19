"""Compose catalog reads shared by workspace, OpenAPI and published app surfaces."""

from core.plugin.plugin_service import PluginService
from extensions.ext_redis import RedisClientWrapper
from services.plugin.catalog_gateway import DaemonCatalog
from services.plugin.catalog_marketplace import MarketplaceVersions, search_plugins
from services.plugin.catalog_service import PluginCatalogService
from services.plugin.remote_model_cache import RemoteModelCache


def build_remote_model_cache(redis: RedisClientWrapper) -> RemoteModelCache:
    """Use the same cache policy for plugin discovery and fresh model bindings."""
    return RemoteModelCache(
        redis, PluginService.cached_model_provider_plugin_ids, PluginService.invalidate_plugin_model_providers_cache
    )


def build_plugin_catalog(redis: RedisClientWrapper) -> PluginCatalogService:
    """Bind one stateless catalog and the shared metadata cache without issuing requests."""
    daemon = DaemonCatalog(build_remote_model_cache(redis))
    return PluginCatalogService(
        source=daemon, content=daemon, preview=daemon, versions=MarketplaceVersions(redis).latest, search=search_plugins
    )
