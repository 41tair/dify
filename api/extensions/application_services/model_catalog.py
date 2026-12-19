"""Assemble the workspace catalog using the existing credential visibility query."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.model_catalog.agents import AgentProviderClient
from adapters.model_catalog.bindings import BindingClient
from adapters.model_catalog.runtime import PluginCatalog
from extensions.application_services.plugin import build_remote_model_cache
from extensions.ext_redis import RedisClientWrapper, redis_client
from repositories.model_provider.catalog import ModelCatalogRepository
from services.model_provider.catalog import ModelCatalogService, ModelListings, VisibleCredentials


def build_catalog_providers(redis: RedisClientWrapper) -> PluginCatalog:
    return PluginCatalog(BindingClient(build_remote_model_cache(redis).reconcile))


# Runtime tools may run outside Flask. Only stateless provider discovery is shared.
model_listings = ModelListings(build_catalog_providers(redis_client))


def build_model_catalog(
    database: sessionmaker[Session], credentials: VisibleCredentials, redis: RedisClientWrapper
) -> ModelCatalogService:
    """Bind immutable clients and session factories, leaving tenant resolution to each request."""
    return ModelCatalogService(
        queries=ModelCatalogRepository(database),
        providers=build_catalog_providers(redis),
        agents=AgentProviderClient(),
        credentials=credentials,
    )
