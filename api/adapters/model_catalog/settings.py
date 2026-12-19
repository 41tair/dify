"""Resolve the tenant runtime before applying provider-specific changes."""

import logging
from collections.abc import Sequence

from sqlalchemy.orm import Session, sessionmaker

from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.provider_manager import ProviderManager
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import ProviderType
from repositories.model_provider.configuration import ProviderSettingsRepository
from repositories.model_provider.defaults import ModelDefaultsRepository, load_saved_default_model
from runtime_contracts.provider_entities import DefaultModelSetting
from services.errors.app_model_config import ProviderNotFoundError

logger = logging.getLogger(__name__)


class ProviderCommands:
    def __init__(self, sessions: sessionmaker[Session], provider_manager: ProviderManager | None = None) -> None:
        self._sessions = sessions
        self._provider_manager = provider_manager

    def _get_provider_manager(self, tenant_id: str) -> ProviderManager:
        """Resolve a fresh tenant runtime unless the caller supplied a scoped manager."""
        return self._provider_manager or create_plugin_provider_manager(tenant_id=tenant_id)

    def _defaults(self, tenant_id: str) -> ModelDefaultsRepository:
        return ModelDefaultsRepository(self._get_provider_manager(tenant_id), self._sessions)

    def _get_provider_configuration(self, tenant_id: str, provider: str) -> ProviderSettingsRepository:
        """Resolve legacy aliases, failing before opening any write transaction."""
        config = self._get_provider_manager(tenant_id).get_configurations(tenant_id).get(provider)
        if config is None:
            raise ProviderNotFoundError(f"Provider {provider} does not exist.")
        return ProviderSettingsRepository(config, self._sessions)

    def model_enabled(self, tenant_id: str, provider: str, model_type: ModelType, model: str) -> bool:
        """Default to enabled for an installed provider without an explicit setting."""
        setting = self._get_provider_configuration(tenant_id, provider).get_provider_model_setting(model_type, model)
        return setting.enabled if setting else True

    def get_provider_credential(
        self, tenant_id: str, provider: str, credential_id: str | None = None
    ) -> dict[str, object] | None:
        """
        get provider credentials.

        :param tenant_id: workspace id
        :param provider: provider name
        :param credential_id: credential id, if not provided, return current used credentials
        :return:
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        return provider_configuration.get_provider_credential(credential_id=credential_id)

    def validate_provider_credentials(self, tenant_id: str, provider: str, credentials: dict[str, object]):
        """
        validate provider credentials before saving.

        :param tenant_id: workspace id
        :param provider: provider name
        :param credentials: provider credentials dict
        """
        provider_configuration = self._get_provider_configuration(tenant_id, provider)
        provider_configuration.validate_provider_credentials(credentials)

    def create_provider_credential(
        self, tenant_id: str, provider: str, credentials: dict[str, object], credential_name: str | None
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
        credentials: dict[str, object],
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
    ) -> dict[str, object] | None:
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
        self, tenant_id: str, provider: str, model_type: str, model: str, credentials: dict[str, object]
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
        credentials: dict[str, object],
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
        credentials: dict[str, object],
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
        """Discover the first active LLM outside transactions only when onboarding needs a default."""
        if load_saved_default_model(self._sessions, tenant_id, ModelType.LLM) is not None:
            return
        manager = self._get_provider_manager(tenant_id)
        configurations = manager.get_configurations(tenant_id)
        available_models = configurations.get_models(model_type=ModelType.LLM, only_active=True)
        if not available_models:
            logger.info("No active LLM available for default model initialization, tenant_id: %s", tenant_id)
            return

        model = available_models[0]
        store = ModelDefaultsRepository(manager, self._sessions)
        if store.initialize_default_llm(tenant_id, model.provider.provider, model.model):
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
        self._defaults(tenant_id).update_default_model_record(
            tenant_id=tenant_id, model_type=model_type_enum, provider=provider, model=model
        )

    def update_default_models(self, tenant_id: str, model_settings: Sequence[DefaultModelSetting]) -> None:
        """Replace all configured default models for the workspace."""
        self._defaults(tenant_id).replace_default_model_records(tenant_id=tenant_id, model_settings=model_settings)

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
        provider_configuration.set_model_flags(model=model, model_type=ModelType(model_type), enabled=True)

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
        provider_configuration.set_model_flags(model=model, model_type=ModelType(model_type), enabled=False)
