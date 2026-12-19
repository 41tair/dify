import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from core.db.session_factory import session_factory
from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.provider_manager import ProviderManager
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import TenantDefaultModel
from repositories.model_provider.defaults import default_model_query, saved_default_model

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
        with session_factory() as session:
            saved_model = saved_default_model(session, tenant_id, model_type)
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

    def initialize_default_llm(self, tenant_id: str) -> None:
        """Save the first active LLM during onboarding without replacing a configured default."""
        saved_default = default_model_query(tenant_id, ModelType.LLM).with_only_columns(TenantDefaultModel.id)
        with session_factory.create_session() as session:
            if session.scalar(saved_default) is not None:
                return

        configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)
        available_models = configurations.get_models(model_type=ModelType.LLM, only_active=True)
        if not available_models:
            logger.info("No active LLM available for default model initialization, tenant_id: %s", tenant_id)
            return

        model = available_models[0]
        try:
            with session_factory.create_session() as session, session.begin():
                if session.scalar(saved_default) is not None:
                    return
                session.add(
                    TenantDefaultModel(
                        tenant_id=tenant_id,
                        model_type=ModelType.LLM,
                        provider_name=model.provider.provider,
                        model_name=model.model,
                    )
                )
        except IntegrityError:
            # A concurrent initializer or user selection may have saved the default first.
            with session_factory.create_session() as session:
                if session.scalar(saved_default) is None:
                    raise
            return

        logger.info(
            "Initialized default LLM for tenant %s: provider=%s model=%s",
            tenant_id,
            model.provider.provider,
            model.model,
        )
