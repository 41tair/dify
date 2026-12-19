"""Assemble the workspace catalog using the existing credential visibility query."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.model_catalog.agents import AgentProviderClient
from adapters.model_catalog.runtime import PluginCatalog
from repositories.model_catalog_repository import ModelCatalogRepository
from services.model_provider.catalog import ModelCatalogService, ModelListings, VisibleCredentials

# Runtime tools may run outside Flask. Only stateless provider discovery is shared.
model_listings = ModelListings(PluginCatalog())


def build_model_catalog(database: sessionmaker[Session], credentials: VisibleCredentials) -> ModelCatalogService:
    """Bind immutable clients and session factories, leaving tenant resolution to each request."""
    return ModelCatalogService(
        queries=ModelCatalogRepository(database),
        providers=PluginCatalog(),
        agents=AgentProviderClient(),
        credentials=credentials,
    )
