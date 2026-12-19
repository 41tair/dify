import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from services.credentials.query import CredentialQuery

if TYPE_CHECKING:
    from models.account import Account

from core.db.session_factory import session_factory
from core.entities.model_entities import DefaultModelSetting
from core.entities.provider_entities import CredentialConfiguration
from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.provider_manager import ProviderManager
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import (
    ProviderType,
    TenantDefaultModel,
)
from services.errors.app_model_config import ProviderNotFoundError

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

    def _get_provider_configuration(self, tenant_id: str, provider: str):
        """
        Get provider configuration or raise exception if not found.

        Args:
            tenant_id: Workspace identifier
            provider: Provider name

        Returns:
            Provider configuration instance

        Raises:
            ProviderNotFoundError: If provider doesn't exist
        """
        # Get all provider configurations of the current workspace
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)
        provider_configuration = provider_configurations.get(provider)

        if not provider_configuration:
            raise ProviderNotFoundError(f"Provider {provider} does not exist.")

        return provider_configuration

    def get_provider_available_credentials(
        self, tenant_id: str, provider: str, user: "Account | None" = None, *, credential_query: CredentialQuery
    ) -> list[CredentialConfiguration]:
        return [
            CredentialConfiguration(credential_id=record.id, credential_name=record.name)
            for record in credential_query.list_models(
                workspace_id=tenant_id, provider=provider, actor_id=user.id if user else None
            )
        ]

    def get_provider_model_available_credentials(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
    ):
        return self._get_provider_manager(tenant_id).get_provider_model_available_credentials(
            tenant_id=tenant_id,
            provider_name=provider,
            model_type=model_type,
            model_name=model,
        )

    def get_provider_credential(
        self, tenant_id: str, provider: str, credential_id: str | None = None
    ) -> dict[str, Any] | None:
        """
        get provider credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param credential_id: credential id, if not provided, return current used credentials
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        return provider_configuration.get_provider_credential(credential_id=credential_id)

    def validate_provider_credentials(self, tenant_id: str, provider: str, credentials: dict[str, Any]):
        """
        validate provider credentials before saving.

        :param tenant_id: workspace id
        :param provider: provider name
        :param credentials: provider credentials dict
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.validate_provider_credentials(credentials)

    def create_provider_credential(
        self, tenant_id: str, provider: str, credentials: dict[str, Any], credential_name: str | None
    ) -> str:
        """
        Create and save new provider credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param credentials: provider credentials dict
        :param credential_name: credential name
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        return provider_configuration.create_provider_credential(credentials, credential_name)

    def update_provider_credential(
        self,
        tenant_id: str,
        provider: str,
        credentials: dict[str, Any],
        credential_id: str,
        credential_name: str | None,
    ) -> None:
        """
        update a saved provider credential (by credential_id).

        :param tenant_id: workspace id
        :param provider: provider name
        :param credentials: provider credentials dict
        :param credential_id: credential id
        :param credential_name: credential name
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.update_provider_credential(
            credential_id=credential_id,
            credentials=credentials,
            credential_name=credential_name,
        )

    def remove_provider_credential(self, tenant_id: str, provider: str, credential_id: str):
        """
        remove a saved provider credential (by credential_id).
        :param tenant_id: workspace id
        :param provider: provider name
        :param credential_id: credential id
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.delete_provider_credential(credential_id=credential_id)

    def switch_active_provider_credential(self, tenant_id: str, provider: str, credential_id: str):
        """
        :param tenant_id: workspace id
        :param provider: provider name
        :param credential_id: credential id
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.switch_active_provider_credential(credential_id=credential_id)

    def get_model_credential(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str | None
    ) -> dict[str, Any] | None:
        """
        Retrieve model-specific credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credential_id: Optional credential ID, uses current if not provided
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        return provider_configuration.get_custom_model_credential(
            model_type=ModelType(model_type), model=model, credential_id=credential_id
        )

    def validate_model_credentials(
        self, tenant_id: str, provider: str, model_type: str, model: str, credentials: dict[str, Any]
    ):
        """
        validate model credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.validate_custom_model_credentials(
            model_type=ModelType(model_type), model=model, credentials=credentials
        )

    def create_model_credential(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        credentials: dict[str, Any],
        credential_name: str | None,
    ) -> str:
        """
        create and save model credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :param credential_name: credential name
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        return provider_configuration.create_custom_model_credential(
            model_type=ModelType(model_type),
            model=model,
            credentials=credentials,
            credential_name=credential_name,
        )

    def update_model_credential(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        credentials: dict[str, Any],
        credential_id: str,
        credential_name: str | None,
    ) -> None:
        """
        update model credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :param credential_id: credential id
        :param credential_name: credential name
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.update_custom_model_credential(
            model_type=ModelType(model_type),
            model=model,
            credentials=credentials,
            credential_id=credential_id,
            credential_name=credential_name,
        )

    def remove_model_credential(self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str):
        """
        remove model credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credential_id: credential id
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.delete_custom_model_credential(
            model_type=ModelType(model_type), model=model, credential_id=credential_id
        )

    def switch_active_custom_model_credential(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str
    ):
        """
        switch model credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credential_id: credential id
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.switch_custom_model_credential(
            model_type=ModelType(model_type), model=model, credential_id=credential_id
        )

    def add_model_credential_to_model_list(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str
    ):
        """
        add model credentials to model list.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credential_id: credential id
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.add_model_credential_to_model(
            model_type=ModelType(model_type), model=model, credential_id=credential_id
        )

    def remove_model(self, tenant_id: str, provider: str, model_type: str, model: str):
        """
        Remove a custom model from the provider's model list, keeping its saved credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.delete_custom_model(model_type=ModelType(model_type), model=model)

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

    def update_default_model_of_model_type(self, tenant_id: str, model_type: str, provider: str, model: str):
        """
        update default model of model type.

        :param tenant_id: workspace id
        :param model_type: model type
        :param provider: provider name
        :param model: model name
        :return:
        """
        model_type_enum = ModelType(model_type)
        self._get_provider_manager(tenant_id).update_default_model_record(
            tenant_id=tenant_id, model_type=model_type_enum, provider=provider, model=model
        )

    def update_default_models(self, tenant_id: str, model_settings: Sequence[DefaultModelSetting]) -> None:
        """Replace all configured default models for the workspace."""
        self._get_provider_manager(tenant_id).replace_default_model_records(
            tenant_id=tenant_id, model_settings=model_settings
        )

    def switch_preferred_provider(self, tenant_id: str, provider: str, preferred_provider_type: str):
        """
        switch preferred provider.

        :param tenant_id: workspace id
        :param provider: provider name
        :param preferred_provider_type: preferred provider type
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)

        # Convert preferred_provider_type to ProviderType
        preferred_provider_type_enum = ProviderType.value_of(preferred_provider_type)

        # Switch preferred provider type
        provider_configuration.switch_preferred_provider_type(preferred_provider_type_enum)

    def enable_model(self, tenant_id: str, provider: str, model: str, model_type: str):
        """
        enable model.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.enable_model(model=model, model_type=ModelType(model_type))

    def disable_model(self, tenant_id: str, provider: str, model: str, model_type: str):
        """
        disable model.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.disable_model(model=model, model_type=ModelType(model_type))
