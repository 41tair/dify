"""Workspace model discovery and provider summary policies."""

import logging
from collections.abc import Iterable, Sequence
from typing import Protocol

from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import ModelType, ParameterRule
from graphon.model_runtime.entities.provider_entities import ProviderEntity
from services.credentials.query import ModelCredentialRecord
from services.entities import model_provider_entities as dto
from services.entities.agent_provider import PluginAgentProviderEntity
from services.entities.model_provider_entities import (
    CustomConfigurationStatus,
    DefaultModelResponse,
    ModelProviderCustomConfigurationSummaryResponse,
    ModelProviderPluginSummaryResponse,
    ModelProviderSummaryResponse,
    ModelProviderSystemConfigurationSummaryResponse,
    ModelWithProviderEntityResponse,
    PluginModelProviderBinding,
    ProviderResponse,
    ProviderSummaryState,
    ProviderWithModelsResponse,
    SimpleProviderEntityResponse,
)

logger = logging.getLogger(__name__)


class CatalogQueries(Protocol):
    def load_provider_summary_states(self, tenant_id: str) -> dict[str, ProviderSummaryState]: ...
    def saved_default(self, tenant_id: str, model_type: ModelType) -> tuple[str, str] | None: ...


class VisibleCredentials(Protocol):
    def list_models(
        self, *, workspace_id: str, provider: str, actor_id: str | None
    ) -> Sequence[ModelCredentialRecord]: ...


class AgentProviders(Protocol):
    def fetch_agent_strategy_providers(self, tenant_id: str) -> list[PluginAgentProviderEntity]: ...
    def get_agent_provider(self, tenant_id: str, provider_name: str) -> PluginAgentProviderEntity: ...


class Hosting(Protocol):
    @property
    def prefer_hosted(self) -> bool: ...
    def enabled(self, provider: str, *, has_free_quota: bool) -> bool: ...


class ModelSource(Protocol):
    def list_models(
        self,
        tenant_id: str,
        *,
        provider: str | None = None,
        model_type: ModelType | None = None,
        only_active: bool = False,
    ) -> list[dto.ModelWithProviderEntity]: ...


class ProviderCatalog(ModelSource, Protocol):
    def bindings(self, tenant_id: str) -> Iterable[tuple[str, PluginModelProviderBinding]]: ...
    def declarations(self, tenant_id: str) -> Iterable[tuple[str, str, ProviderEntity]]: ...
    def hosting(self, tenant_id: str) -> Hosting: ...
    def get_provider_list(self, tenant_id: str, model_type: str | None = None) -> list[ProviderResponse]: ...
    def get_provider(self, tenant_id: str, provider: str) -> ProviderResponse: ...
    def get_model_parameter_rules(self, tenant_id: str, provider: str, model: str) -> list[ParameterRule]: ...
    def provider_metadata(self, tenant_id: str, provider: str) -> SimpleProviderEntityResponse: ...
    def get_model_provider_icon(
        self, tenant_id: str, provider: str, icon_type: str, lang: str
    ) -> tuple[bytes | None, str | None]: ...


class ModelListings:
    """Model queries shared by HTTP resources, Builder and runtime tools without request context."""

    def __init__(self, source: ModelSource) -> None:
        self.source = source

    def by_provider(self, tenant_id: str, provider: str) -> list[ModelWithProviderEntityResponse]:
        """Return all models belonging to the selected provider, including disabled models."""
        return [
            ModelWithProviderEntityResponse(tenant_id=tenant_id, model=model)
            for model in self.source.list_models(tenant_id, provider=provider)
        ]

    def by_type(self, tenant_id: str, model_type: str) -> list[ProviderWithModelsResponse]:
        """Group active models by the first occurrence of their provider, omitting deprecated entries."""
        models = self.source.list_models(tenant_id, model_type=ModelType(model_type), only_active=True)

        provider_models: dict[str, list[dto.ModelWithProviderEntity]] = {}
        for model in models:
            group = provider_models.setdefault(model.provider.provider, [])
            if not model.deprecated:
                group.append(model)

        # convert to ProviderWithModelsResponse list
        providers_with_models: list[ProviderWithModelsResponse] = []
        for provider, models in provider_models.items():
            if not models:
                continue

            first_model = models[0]

            providers_with_models.append(
                ProviderWithModelsResponse(
                    tenant_id=tenant_id,
                    provider=provider,
                    label=first_model.provider.label,
                    icon_small=first_model.provider.icon_small,
                    icon_small_dark=first_model.provider.icon_small_dark,
                    status=CustomConfigurationStatus.ACTIVE,
                    models=[
                        dto.ProviderModelWithStatusEntity(
                            model=model.model,
                            label=model.label,
                            model_type=model.model_type,
                            features=model.features,
                            fetch_from=model.fetch_from,
                            model_properties=model.model_properties,
                            status=model.status,
                            load_balancing_enabled=model.load_balancing_enabled,
                        )
                        for model in models
                    ],
                )
            )

        return providers_with_models


class ModelCatalogService:
    def __init__(
        self,
        *,
        queries: CatalogQueries,
        providers: ProviderCatalog,
        agents: AgentProviders,
        credentials: VisibleCredentials,
    ):
        self.queries = queries
        self.providers = providers
        self.models = ModelListings(providers)
        self.agents = agents
        self.credentials = credentials

    def describe_provider(
        self, workspace_id: str, provider: str, actor_id: str
    ) -> tuple[ProviderResponse, Sequence[ModelCredentialRecord]]:
        """Validate the provider first, then return only names visible to this actor."""
        response = self.providers.get_provider(workspace_id, provider)
        return response, self.credentials.list_models(workspace_id=workspace_id, provider=provider, actor_id=actor_id)

    @staticmethod
    def _select_binding(
        current_binding: PluginModelProviderBinding | None,
        candidate_binding: PluginModelProviderBinding,
    ) -> PluginModelProviderBinding:
        """Prefer a remote-debug runtime when one shadows an installed plugin."""
        if current_binding is None:
            return candidate_binding
        if (
            candidate_binding.source == dto.PluginInstallationSource.Remote
            and current_binding.source != dto.PluginInstallationSource.Remote
        ):
            return candidate_binding
        return current_binding

    @staticmethod
    def _get_preferred_provider_type(
        state: ProviderSummaryState,
        *,
        prefer_hosted: bool,
        custom_present: bool,
        system_enabled: bool,
    ) -> dto.ProviderType:
        if state.preferred_provider_type is not None:
            return state.preferred_provider_type
        if prefer_hosted and system_enabled:
            return dto.ProviderType.SYSTEM
        if custom_present:
            return dto.ProviderType.CUSTOM
        if system_enabled:
            return dto.ProviderType.SYSTEM
        return dto.ProviderType.CUSTOM

    def get_provider_summary_list(
        self, tenant_id: str
    ) -> tuple[list[ModelProviderSummaryResponse], dict[str, ModelProviderPluginSummaryResponse]]:
        """List workspace providers without reading credit balances or decrypting credentials.

        A provider is configured if the workspace has custom configuration or is eligible for
        hosting. If Billing is unavailable, report only workspace-owned configuration.
        """
        # Read bindings first: remote-debug identity changes invalidate provider metadata
        # before the provider cache is consulted.
        bindings_by_provider: dict[str, PluginModelProviderBinding] = {}
        for provider_name, binding in self.providers.bindings(tenant_id):
            bindings_by_provider[provider_name] = self._select_binding(
                bindings_by_provider.get(provider_name),
                binding,
            )

        provider_entities = list(self.providers.declarations(tenant_id))
        states = self.queries.load_provider_summary_states(tenant_id)
        hosting = self.providers.hosting(tenant_id)
        provider_summaries: list[ModelProviderSummaryResponse] = []
        emitted_provider_names: set[str] = set()
        for provider_name, plugin_id, provider_entity in provider_entities:
            if provider_name in emitted_provider_names:
                continue
            emitted_provider_names.add(provider_name)

            state = states.get(provider_name, ProviderSummaryState())
            custom_configured = (
                state.has_custom_provider and bool(state.available_credentials)
            ) or state.has_custom_models
            custom_present = state.has_custom_provider or state.has_custom_models
            provider_binding = bindings_by_provider.get(provider_name)
            system_enabled = bool(
                provider_binding
                and provider_binding.source == dto.PluginInstallationSource.Marketplace
                and provider_binding.verified
                and hosting.enabled(provider_name, has_free_quota=state.has_free_quota)
            )
            preferred_provider_type = self._get_preferred_provider_type(
                state,
                prefer_hosted=hosting.prefer_hosted,
                custom_present=custom_present,
                system_enabled=system_enabled,
            )

            provider_summaries.append(
                ModelProviderSummaryResponse(
                    tenant_id=tenant_id,
                    provider=provider_name,
                    plugin_id=plugin_id,
                    label=provider_entity.label,
                    description=provider_entity.description,
                    icon_small=provider_entity.icon_small,
                    icon_small_dark=provider_entity.icon_small_dark,
                    supported_model_types=provider_entity.supported_model_types,
                    configurate_methods=provider_entity.configurate_methods,
                    preferred_provider_type=preferred_provider_type,
                    is_configured=custom_configured or system_enabled,
                    custom_configuration=ModelProviderCustomConfigurationSummaryResponse(
                        status=CustomConfigurationStatus.ACTIVE
                        if custom_configured
                        else CustomConfigurationStatus.NO_CONFIGURE,
                        has_custom_models=state.has_custom_models,
                        available_credentials=state.available_credentials,
                        current_credential_id=state.current_credential_id,
                        current_credential_name=state.current_credential_name,
                        current_credential_usable=state.current_credential_usable,
                    ),
                    system_configuration=ModelProviderSystemConfigurationSummaryResponse(
                        enabled=system_enabled,
                    ),
                )
            )

        plugin_bindings: dict[str, PluginModelProviderBinding] = {}
        for binding in bindings_by_provider.values():
            plugin_bindings[binding.plugin_id] = self._select_binding(
                plugin_bindings.get(binding.plugin_id),
                binding,
            )

        plugin_summaries = {
            plugin_id: ModelProviderPluginSummaryResponse(
                installation_id=binding.installation_id,
                plugin_id=binding.plugin_id,
                plugin_unique_identifier=binding.plugin_unique_identifier,
                runtime_type=binding.runtime_type,
                source=binding.source,
                version=binding.version,
            )
            for plugin_id, binding in plugin_bindings.items()
        }
        return provider_summaries, plugin_summaries

    def get_default_model_of_model_type(self, tenant_id: str, model_type: str) -> DefaultModelResponse | None:
        """
        Get the default model, preserving saved configuration when provider resolution fails.

        :param tenant_id: workspace id
        :param model_type: model type
        :return:
        """
        kind = ModelType(model_type)
        try:
            selection = self.queries.saved_default(tenant_id, kind)
            if selection is None:
                return None
            provider, model = selection
            metadata = self.providers.provider_metadata(tenant_id, provider)
        except Exception as exc:
            logger.debug("Default provider unavailable: %s", exc)
            # Re-read in case the selection changed while the plugin was being resolved.
            selection = self.queries.saved_default(tenant_id, kind)
            if selection is None:
                return None
            provider, model = selection
            metadata = SimpleProviderEntityResponse(
                tenant_id=tenant_id,
                provider=provider,
                label=I18nObject(en_US=provider, zh_Hans=provider),
                supported_model_types=[],
            )
        return DefaultModelResponse(model=model, model_type=kind, provider=metadata)
