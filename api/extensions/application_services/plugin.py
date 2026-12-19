"""Compose catalog reads shared by workspace, OpenAPI and published app surfaces."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from clients.plugin.debugging import PluginDebuggingClient
from clients.plugin.endpoint import PluginEndpointClient
from clients.plugin.installer import PluginLifecycleClient
from configs import dify_config
from core.helper import marketplace
from core.plugin.plugin_service import PluginService
from extensions.ext_redis import RedisClientWrapper
from repositories.model_provider.catalog import ModelCatalogRepository
from repositories.plugin.upgrade_settings import UpgradeSettingsRepository
from services.plugin import installation
from services.plugin.catalog_gateway import DaemonCatalog
from services.plugin.catalog_marketplace import MarketplaceVersions, search_plugins
from services.plugin.catalog_service import PluginCatalogService
from services.plugin.endpoint_service import EndpointService
from services.plugin.lifecycle import PluginLifecycleService
from services.plugin.plugin_auto_upgrade_service import PluginAutoUpgradeService
from services.plugin.remote_model_cache import RemoteModelCache
from services.plugin.upgrade_settings import UpgradeSettingsService


def build_remote_model_cache(redis: RedisClientWrapper) -> RemoteModelCache:
    """Use the same cache policy for plugin discovery and fresh model bindings."""
    return RemoteModelCache(
        redis, PluginService.cached_model_provider_plugin_ids, PluginService.invalidate_plugin_model_providers_cache
    )


def build_plugin_catalog(redis: RedisClientWrapper, model_cache: RemoteModelCache) -> PluginCatalogService:
    """Bind one stateless catalog and the shared metadata cache without issuing requests."""
    daemon = DaemonCatalog(model_cache)
    return PluginCatalogService(
        source=daemon, content=daemon, preview=daemon, versions=MarketplaceVersions(redis).latest, search=search_plugins
    )


@dataclass(frozen=True, slots=True)
class PluginManagement:
    lifecycle: PluginLifecycleService
    endpoints: EndpointService
    upgrades: UpgradeSettingsService


def build_plugin_management(
    database_client: sessionmaker[Session], catalog: PluginCatalogService, model_queries: ModelCatalogRepository
) -> PluginManagement:
    """Bind daemon operations and local transactions without opening a session or calling the daemon."""
    return PluginManagement(
        endpoints=PluginEndpointClient(),
        upgrades=UpgradeSettingsService(
            UpgradeSettingsRepository(database_client), PluginAutoUpgradeService.default_upgrade_time_of_day
        ),
        lifecycle=PluginLifecycleService(
            daemon=PluginLifecycleClient(),
            installed_by_id=catalog.installed_by_id,
            require_signature=installation.require_signature,
            check_scope=installation.check_scope,
            marketplace_enabled=dify_config.MARKETPLACE_ENABLED,
            download=installation.download_package,
            download_github=installation.download_github,
            record_install=marketplace.record_install_plugin_event,
            retain_version=installation.retain_version,
            invalidate=PluginService.invalidate_plugin_model_providers_cache,
            remove_credentials=model_queries.remove_plugin_credentials,
            invalidate_credentials=installation.invalidate_credentials,
            get_debugging_key=PluginDebuggingClient().get_debugging_key,
            debugging_host=dify_config.PLUGIN_REMOTE_INSTALL_HOST,
            debugging_port=dify_config.PLUGIN_REMOTE_INSTALL_PORT,
            package_limit=dify_config.PLUGIN_MAX_PACKAGE_SIZE,
            bundle_limit=dify_config.PLUGIN_MAX_BUNDLE_SIZE,
        ),
    )
