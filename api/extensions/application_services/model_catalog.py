"""Assemble the workspace catalog using the existing credential visibility query."""

from adapters.model_catalog.agents import AgentProviderClient
from adapters.model_catalog.bindings import BindingClient
from adapters.model_catalog.runtime import PluginCatalog
from extensions.application_services.plugin import build_remote_model_cache
from extensions.ext_redis import redis_client
from repositories.model_provider.catalog import ModelCatalogRepository
from services.model_provider.catalog import ModelCatalogService, ModelListings, VisibleCredentials
from services.plugin.remote_model_cache import RemoteModelCache


def build_catalog_providers(cache: RemoteModelCache) -> PluginCatalog:
    return PluginCatalog(BindingClient(cache.reconcile))


# Runtime tools may run outside Flask. Only stateless provider discovery is shared.
model_listings = ModelListings(build_catalog_providers(build_remote_model_cache(redis_client)))


def build_model_catalog(
    queries: ModelCatalogRepository, credentials: VisibleCredentials, cache: RemoteModelCache
) -> ModelCatalogService:
    """Bind immutable clients and session factories, leaving tenant resolution to each request."""
    return ModelCatalogService(
        queries=queries,
        providers=build_catalog_providers(cache),
        agents=AgentProviderClient(),
        credentials=credentials,
    )
