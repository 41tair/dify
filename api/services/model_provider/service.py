import logging

from sqlalchemy.orm import Session, sessionmaker

from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.provider_manager import ProviderManager
from graphon.model_runtime.entities.model_entities import ModelType
from repositories.model_provider.defaults import load_saved_default_model, saved_default_model

logger = logging.getLogger(__name__)


class ModelProviderService:
    """
    Model Provider Service
    """

    def __init__(self, provider_manager: ProviderManager | None = None) -> None:
        self._provider_manager = provider_manager

    def _get_provider_manager(self, tenant_id: str) -> ProviderManager:
        if self._provider_manager is not None:
            return self._provider_manager
        return create_plugin_provider_manager(tenant_id=tenant_id)

    def get_default_model_selection(
        self, tenant_id: str, model_type: ModelType, *, session: Session
    ) -> tuple[str, str] | None:
        """Resolve a workspace default without creating or committing a default-model record."""
        return saved_default_model(session, tenant_id, model_type) or (
            self._discover_default_model_selection(tenant_id, model_type)
        )

    def resolve_default_model_selection(
        self, tenant_id: str, model_type: ModelType, *, session_factory: sessionmaker[Session]
    ) -> tuple[str, str] | None:
        """Read the saved choice in a short session, then discover a model if no choice is saved."""
        saved_model = load_saved_default_model(session_factory, tenant_id, model_type)
        return saved_model or self._discover_default_model_selection(tenant_id, model_type)

    def _discover_default_model_selection(self, tenant_id: str, model_type: ModelType) -> tuple[str, str] | None:
        """Return the first active provider model, or None if discovery fails or finds none."""
        try:
            configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)
            available_models = configurations.get_models(model_type=model_type, only_active=True)
        except Exception:
            logger.warning("Could not resolve available default model, tenant_id: %s", tenant_id, exc_info=True)
            return None
        if not available_models:
            return None

        first_model = available_models[0]
        return first_model.provider.provider, first_model.model
