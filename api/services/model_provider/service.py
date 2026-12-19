import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from core.db.session_factory import session_factory
from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.provider_manager import ProviderManager
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import (
    TenantDefaultModel,
)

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
        return self._get_saved_default_model_selection(tenant_id, model_type, session=session) or (
            self._discover_default_model_selection(tenant_id, model_type)
        )

    def resolve_default_model_selection(
        self, tenant_id: str, model_type: ModelType, *, session_factory: sessionmaker[Session]
    ) -> tuple[str, str] | None:
        """Read the saved choice in a short session, then discover a model if no choice is saved."""
        with session_factory() as session:
            saved_model = self._get_saved_default_model_selection(tenant_id, model_type, session=session)
        return saved_model or self._discover_default_model_selection(tenant_id, model_type)

    @staticmethod
    def _get_saved_default_model_selection(
        tenant_id: str, model_type: ModelType, *, session: Session
    ) -> tuple[str, str] | None:
        """Return the saved provider and model names, or None when there is no selection."""
        saved_model = session.execute(
            select(TenantDefaultModel.provider_name, TenantDefaultModel.model_name).where(
                TenantDefaultModel.tenant_id == tenant_id,
                TenantDefaultModel.model_type == model_type,
            )
        ).one_or_none()
        return (saved_model.provider_name, saved_model.model_name) if saved_model is not None else None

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
        saved_default = select(TenantDefaultModel.id).where(
            TenantDefaultModel.tenant_id == tenant_id,
            TenantDefaultModel.model_type == ModelType.LLM,
        )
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
