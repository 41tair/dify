"""Resolve provider configuration and plugin metadata for a single workspace."""

from collections.abc import Iterator

from adapters.model_catalog.bindings import BindingClient
from configs import dify_config
from core.entities.provider_configuration import ProviderConfiguration, configuration_for_model
from core.helper.position_helper import is_filtered
from core.plugin.impl.model_runtime_factory import create_plugin_model_provider_factory, create_plugin_provider_manager
from core.plugin.plugin_service import PluginService
from core.provider_manager import ProviderManager
from extensions import ext_hosting_provider
from graphon.model_runtime.entities.model_entities import ModelType, ParameterRule
from graphon.model_runtime.entities.provider_entities import ProviderEntity
from models.provider_ids import ModelProviderID
from runtime_contracts.model_entities import ModelWithProviderEntity
from runtime_contracts.provider_entities import CustomModelConfiguration
from services.entities.model_provider_entities import (
    CustomConfigurationResponse,
    CustomConfigurationStatus,
    PluginModelProviderBinding,
    ProviderResponse,
    SimpleProviderEntityResponse,
    SystemConfigurationResponse,
)
from services.errors.app_model_config import ProviderNotFoundError
from services.feature_service import ProviderCatalogBilling


class HostedCatalog:
    def __init__(self, tenant_id: str):
        self.billing = ProviderCatalogBilling(tenant_id)
        self.prefer_hosted = self.billing.prefer_hosted_catalog()

    def enabled(self, provider: str, *, has_free_quota: bool) -> bool:
        """Only consult Billing for an enabled provider that offers hosted quotas."""
        hosting = ext_hosting_provider.hosting_configuration.provider_map.get(provider)
        return bool(
            hosting
            and hosting.enabled
            and hosting.quotas
            and hosting.select_quota_type(self.billing.pool_type, has_free_quota=has_free_quota) is not None
        )


class PluginCatalog:
    def __init__(self, client: BindingClient) -> None:
        self._bindings = client

    def bindings(self, tenant_id: str) -> Iterator[tuple[str, PluginModelProviderBinding]]:
        """Reconcile the remote plugin cache before reading declarations."""
        for binding in self._bindings.list_model_provider_bindings(tenant_id):
            key = binding.provider if binding.provider.count("/") == 2 else f"{binding.plugin_id}/{binding.provider}"
            yield str(ModelProviderID(key)), binding

    @staticmethod
    def declarations(tenant_id: str) -> Iterator[tuple[str, str, ProviderEntity]]:
        """Normalize and filter providers in daemon order."""
        for entity in PluginService.fetch_plugin_model_providers(tenant_id=tenant_id):
            if not is_filtered(
                include_set=dify_config.POSITION_PROVIDER_INCLUDES_SET,
                exclude_set=dify_config.POSITION_PROVIDER_EXCLUDES_SET,
                data=entity,
                name_func=lambda provider: provider.provider,
            ):
                provider_id = ModelProviderID(entity.provider)
                yield str(provider_id), provider_id.plugin_id, entity

    @staticmethod
    def hosting(tenant_id: str) -> HostedCatalog:
        return HostedCatalog(tenant_id)

    @staticmethod
    def _get_provider_manager(tenant_id: str) -> ProviderManager:
        """Bind configuration caches to one lookup, never to the application lifetime."""
        return create_plugin_provider_manager(tenant_id=tenant_id)

    def _get_provider_configuration(self, tenant_id: str, provider: str) -> ProviderConfiguration:
        """Resolve canonical or legacy names within this workspace."""
        provider_configuration = self._get_provider_manager(tenant_id).get_configurations(tenant_id).get(provider)
        if not provider_configuration:
            raise ProviderNotFoundError(f"Provider {provider} does not exist.")

        return provider_configuration

    @staticmethod
    def _response(tenant_id: str, provider_configuration: ProviderConfiguration) -> ProviderResponse:
        """Project only public metadata and credential references. Never expose decrypted keys."""
        provider = provider_configuration.provider
        custom = provider_configuration.custom_configuration
        provider_config = custom.provider
        sanitized_models = [
            CustomModelConfiguration(
                model=model.model,
                model_type=model.model_type,
                credentials=None,
                current_credential_id=model.current_credential_id,
                current_credential_name=model.current_credential_name,
                available_model_credentials=model.available_model_credentials,
                unadded_to_model_list=model.unadded_to_model_list,
            )
            for model in custom.models or []
        ]
        return ProviderResponse(
            tenant_id=tenant_id,
            provider=provider.provider,
            label=provider.label,
            description=provider.description,
            icon_small=provider.icon_small,
            icon_small_dark=provider.icon_small_dark,
            background=provider.background,
            help=provider.help,
            supported_model_types=provider.supported_model_types,
            configurate_methods=provider.configurate_methods,
            provider_credential_schema=provider.provider_credential_schema,
            model_credential_schema=provider.model_credential_schema,
            preferred_provider_type=provider_configuration.preferred_provider_type,
            custom_configuration=CustomConfigurationResponse(
                status=CustomConfigurationStatus.ACTIVE
                if provider_configuration.is_custom_configuration_available()
                else CustomConfigurationStatus.NO_CONFIGURE,
                current_credential_id=getattr(provider_config, "current_credential_id", None),
                current_credential_name=getattr(provider_config, "current_credential_name", None),
                available_credentials=getattr(provider_config, "available_credentials", []),
                custom_models=sanitized_models,
                can_added_models=custom.can_added_models,
            ),
            system_configuration=SystemConfigurationResponse(
                enabled=provider_configuration.system_configuration.enabled,
                current_quota_type=provider_configuration.system_configuration.current_quota_type,
                quota_configurations=provider_configuration.system_configuration.quota_configurations,
            ),
        )

    def get_provider_list(self, tenant_id: str, model_type: str | None = None) -> list[ProviderResponse]:
        """Preserve configuration order and optionally filter by supported model type."""
        configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)
        return [
            self._response(tenant_id, entry)
            for entry in configurations.values()
            if not model_type or ModelType(model_type) in entry.provider.supported_model_types
        ]

    def get_provider(self, tenant_id: str, provider: str) -> ProviderResponse:
        """Apply the list projection to one provider using a single configuration snapshot."""
        return self._response(tenant_id, self._get_provider_configuration(tenant_id, provider))

    def list_models(
        self,
        tenant_id: str,
        *,
        provider: str | None = None,
        model_type: ModelType | None = None,
        only_active: bool = False,
    ) -> list[ModelWithProviderEntity]:
        """Models of every provider in the workspace, optionally narrowed to one provider or model type."""
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)
        return provider_configurations.get_models(provider=provider, model_type=model_type, only_active=only_active)

    def get_model_parameter_rules(self, tenant_id: str, provider: str, model: str) -> list[ParameterRule]:
        """
        Get LLM parameter rules using credentials from the same route as inference.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :return:
        """
        provider_configuration = configuration_for_model(
            self._get_provider_configuration(tenant_id, provider), ModelType.LLM, model
        )

        # fetch credentials
        credentials = provider_configuration.get_current_credentials(model_type=ModelType.LLM, model=model)

        if not credentials:
            return []

        model_schema = provider_configuration.get_model_schema(
            model_type=ModelType.LLM, model=model, credentials=credentials
        )

        return model_schema.parameter_rules if model_schema else []

    def get_model_provider_icon(
        self, tenant_id: str, provider: str, icon_type: str, lang: str
    ) -> tuple[bytes | None, str | None]:
        """
        get model provider icon.

        :param tenant_id: workspace id
        :param provider: provider name
        :param icon_type: icon type (icon_small or icon_small_dark)
        :param lang: language (zh_Hans or en_US)
        :return:
        """
        model_provider_factory = create_plugin_model_provider_factory(tenant_id=tenant_id)
        byte_data, mime_type = model_provider_factory.get_provider_icon(provider, icon_type, lang)

        return byte_data, mime_type

    @staticmethod
    def provider_metadata(tenant_id: str, provider: str) -> SimpleProviderEntityResponse:
        """Read the selected provider schema after the saved-model session closes."""
        factory = create_plugin_model_provider_factory(tenant_id=tenant_id)
        schema = factory.get_provider_schema(provider=provider)
        return SimpleProviderEntityResponse(
            tenant_id=tenant_id,
            provider=schema.provider,
            label=schema.label,
            icon_small=schema.icon_small,
            supported_model_types=schema.supported_model_types,
        )
