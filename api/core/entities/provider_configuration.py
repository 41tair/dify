from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, PrivateAttr, ValidationInfo, model_validator

from configs import dify_config
from core.plugin.impl.model_runtime_factory import create_model_type_instance, create_plugin_model_assembly
from domain.model_runtime.errors import ModelCurrentlyNotSupportError, QuotaExceededError
from enums.credentials import PluginCredentialType
from graphon.model_runtime.entities.model_entities import AIModelEntity, ModelType
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    ProviderEntity,
)
from graphon.model_runtime.model_providers.base.ai_model import AIModel
from graphon.model_runtime.model_providers.model_provider_factory import ModelProviderFactory
from graphon.model_runtime.protocols.runtime import ModelRuntime
from models.provider import (
    ProviderType,
)
from runtime_contracts.model_entities import ModelWithProviderEntity
from runtime_contracts.provider_entities import (
    CustomConfiguration,
    ModelSettings,
    QuotaConfiguration,
    SystemConfiguration,
    SystemConfigurationStatus,
    current_quota_configuration,
)

logger = logging.getLogger(__name__)

original_provider_configurate_methods: dict[str, list[ConfigurateMethod]] = {}


class ProviderConfigurateMethodsRegistry:
    """Keep the first provider configurate-method snapshot for each provider ID.

    Production validation uses the module registry to preserve the existing catalog-level snapshot,
    while callers can supply an isolated registry through Pydantic validation context.
    """

    def __init__(self, methods_by_provider: dict[str, list[ConfigurateMethod]] | None = None) -> None:
        """Use ``methods_by_provider`` as backing storage, or create a fresh isolated mapping.

        Preconditions: supplied entries map provider IDs to their original configurate methods.
        Postconditions: the registry keeps the mapping by reference so production can preserve its
        module-level storage and tests can own a fresh mapping.
        """
        self.methods_by_provider: dict[str, list[ConfigurateMethod]] = (
            methods_by_provider if methods_by_provider is not None else {}
        )

    def register_initial_methods(self, *, provider_id: str, methods: Sequence[ConfigurateMethod]) -> None:
        """Record the first method snapshot for ``provider_id`` without replacing it.

        Preconditions: ``methods`` is the provider's original configure-method sequence.
        Postconditions: the mapping contains a copy of that sequence only if this provider has not
        already been registered; later tenant/request configurations cannot overwrite the snapshot.
        """
        if provider_id not in self.methods_by_provider:
            self.methods_by_provider[provider_id] = list(methods)


def _exhausted_hosted_credit_fallback(configuration: ProviderConfiguration) -> QuotaConfiguration | None:
    """Return the exhausted credit pool when Custom is a fallback, not a workspace choice."""
    if not dify_config.HOSTED_MODEL_CREDIT_CONFIG or configuration.using_provider_type != ProviderType.CUSTOM:
        return None
    custom = configuration.custom_configuration
    if configuration.preferred_provider_type == ProviderType.CUSTOM and (custom.provider or custom.models):
        return None
    system = configuration.system_configuration
    quota = current_quota_configuration(system)
    if system.enabled and quota is not None and quota.uses_metered_hosted_credits and not quota.is_valid:
        return quota
    return None


def configuration_for_model(
    configuration: ProviderConfiguration, model_type: ModelType, model: str
) -> ProviderConfiguration:
    """Bind a concrete model without mutating the provider preference or borrowing another bucket.

    Bucket membership and credit prices use the model ID. The requested type selects a provider
    capability, not another price or allowlist. A missing hosted offer keeps the Custom route;
    a workspace-disabled hosted offer is rejected.
    """
    if not dify_config.HOSTED_MODEL_CREDIT_CONFIG or dify_config.get_model_credits(model) != 0:
        return configuration
    if configuration.using_provider_type == ProviderType.SYSTEM:
        if configuration.require_current_system_quota().uses_metered_hosted_credits:
            configuration.require_enabled_system_model(model_type, model)
        return configuration

    quota = _exhausted_hosted_credit_fallback(configuration)
    if quota is not None and configuration._system_offers_model(quota, model_type, model):
        configuration._require_model_enabled(model_type, model)
        return configuration.model_copy(update={"using_provider_type": ProviderType.SYSTEM})
    return configuration


class ProviderConfiguration(BaseModel):
    """
    Provider configuration entity for managing model provider settings.

    This class handles:
    - Provider credentials CRUD and switch
    - Custom Model credentials CRUD and switch
    - System vs custom provider switching
    - Load balancing configurations
    - Model enablement/disablement

    Request flows can bind a pre-scoped runtime via ``bind_model_runtime()`` so
    nested schema and model lookups reuse the caller scope that was already
    resolved by the composition layer.

    The ``provider`` field already contains the resolved provider schema that
    was used to build this configuration. Reuse that schema for nested model
    lookups instead of refetching the full provider catalog from the runtime on
    every request-scoped lookup.

    Original configurate methods are snapshotted per instance before schema
    normalization. Their first provider-level snapshot is retained in the
    production registry by default; explicit validation context can supply an
    isolated registry without changing the Pydantic fields or schema.

    TODO: lots of logic in a BaseModel entity should be separated, the exceptions should be classified
    """

    tenant_id: str
    provider: ProviderEntity
    preferred_provider_type: ProviderType
    using_provider_type: ProviderType
    system_configuration: SystemConfiguration
    custom_configuration: CustomConfiguration
    model_settings: list[ModelSettings]

    # pydantic configs
    model_config = ConfigDict(protected_namespaces=())
    _bound_model_runtime: ModelRuntime | None = PrivateAttr(default=None)
    _cached_provider_schema: ProviderEntity | None = PrivateAttr(default=None)
    _original_provider_configurate_methods: tuple[ConfigurateMethod, ...] = PrivateAttr(default_factory=tuple)
    _policy_checked_credential_ids: set[str] = PrivateAttr(default_factory=set)

    @classmethod
    def model_validate_with_configurate_methods_registry(
        cls,
        *,
        registry: ProviderConfigurateMethodsRegistry,
        tenant_id: str,
        provider: ProviderEntity,
        preferred_provider_type: ProviderType,
        using_provider_type: ProviderType,
        system_configuration: SystemConfiguration,
        custom_configuration: CustomConfiguration,
        model_settings: list[ModelSettings],
    ) -> Self:
        """Validate the configuration fields with a caller-owned snapshot registry."""
        return cls.model_validate(
            {
                "tenant_id": tenant_id,
                "provider": provider,
                "preferred_provider_type": preferred_provider_type,
                "using_provider_type": using_provider_type,
                "system_configuration": system_configuration,
                "custom_configuration": custom_configuration,
                "model_settings": model_settings,
            },
            context=registry,
        )

    @model_validator(mode="after")
    def _record_original_provider_configurate_methods(self, info: ValidationInfo) -> Self:
        """Snapshot provider methods per instance and register the provider's first global snapshot.

        The configuration's snapshot is taken before normalization. A registry supplied as
        validation context receives the first snapshot for each provider; otherwise the module
        registry retains the existing production behavior.
        """
        self._original_provider_configurate_methods = tuple(self.provider.configurate_methods)

        registry = info.context
        if not isinstance(registry, ProviderConfigurateMethodsRegistry):
            registry = ProviderConfigurateMethodsRegistry(original_provider_configurate_methods)
        registry.register_initial_methods(provider_id=self.provider.provider, methods=self.provider.configurate_methods)

        if list(self._original_provider_configurate_methods) == [ConfigurateMethod.CUSTOMIZABLE_MODEL]:
            if (
                any(
                    len(quota_configuration.restrict_models) > 0
                    for quota_configuration in self.system_configuration.quota_configurations
                )
                and ConfigurateMethod.PREDEFINED_MODEL not in self.provider.configurate_methods
            ):
                self.provider = self.provider.model_copy(
                    update={
                        "configurate_methods": [
                            *self.provider.configurate_methods,
                            ConfigurateMethod.PREDEFINED_MODEL,
                        ]
                    },
                )
        return self

    def bind_model_runtime(self, model_runtime: ModelRuntime) -> None:
        """Attach the already-composed runtime for request-bound call chains."""
        self._bound_model_runtime = model_runtime
        self._cached_provider_schema = self.provider

    def _get_original_provider_configurate_methods(self) -> list[ConfigurateMethod]:
        return list(self._original_provider_configurate_methods)

    def _get_provider_schema(self, *, model_provider_factory: ModelProviderFactory | None = None) -> ProviderEntity:
        """Resolve the provider schema lazily while preserving bound-runtime reuse."""
        if self._cached_provider_schema is None:
            if self.provider.models:
                self._cached_provider_schema = self.provider
            else:
                provider_factory = model_provider_factory or self.get_model_provider_factory()
                self._cached_provider_schema = provider_factory.get_provider_schema(provider=self.provider.provider)

        return self._cached_provider_schema

    def _get_model_runtime(self) -> ModelRuntime:
        """Return the runtime aligned with this request-scoped configuration."""
        if self._bound_model_runtime is not None:
            return self._bound_model_runtime

        model_assembly = create_plugin_model_assembly(tenant_id=self.tenant_id)
        return model_assembly.model_runtime

    def _get_runtime_and_provider_factory(self) -> tuple[ModelRuntime, ModelProviderFactory]:
        """Resolve a provider factory that stays aligned with the runtime used by the caller."""
        if self._bound_model_runtime is not None:
            return self._bound_model_runtime, ModelProviderFactory(runtime=self._bound_model_runtime)

        model_assembly = create_plugin_model_assembly(tenant_id=self.tenant_id)
        return model_assembly.model_runtime, model_assembly.model_provider_factory

    def get_model_provider_factory(self) -> ModelProviderFactory:
        """Return a provider factory that preserves any request-bound runtime."""
        _, model_provider_factory = self._get_runtime_and_provider_factory()
        return model_provider_factory

    def _require_model_enabled(self, model_type: ModelType, model: str) -> None:
        """Reject an administratively disabled model before returning credentials or admitting an invocation."""
        for setting in self.model_settings:
            if setting.model == model and setting.model_type == model_type and not setting.enabled:
                raise ValueError(f"Model {model} is disabled.")

    def get_current_credentials(self, model_type: ModelType, model: str) -> dict[str, Any] | None:
        """
        Get current credentials.

        :param model_type: model type
        :param model: model name
        :return:
        """
        self._require_model_enabled(model_type, model)

        if self.using_provider_type == ProviderType.SYSTEM:
            quota = current_quota_configuration(self.system_configuration)
            restrict_models = quota.restrict_models if quota else []

            copy_credentials = (
                self.system_configuration.credentials.copy() if self.system_configuration.credentials else {}
            )
            if restrict_models:
                for restrict_model in restrict_models:
                    if (
                        restrict_model.model_type == model_type
                        and restrict_model.model == model
                        and restrict_model.base_model_name
                    ):
                        copy_credentials["base_model_name"] = restrict_model.base_model_name
            return copy_credentials
        else:
            credentials = None
            current_credential_id = None

            if self.custom_configuration.models:
                for model_configuration in self.custom_configuration.models:
                    if model_configuration.model_type == model_type and model_configuration.model == model:
                        credentials = model_configuration.credentials
                        current_credential_id = model_configuration.current_credential_id
                        break

            if not credentials and self.custom_configuration.provider:
                credentials = self.custom_configuration.provider.credentials
                current_credential_id = self.custom_configuration.provider.current_credential_id

            if current_credential_id:
                self._check_credential_policy_once(current_credential_id)
            else:
                # no current credential id, check all available credentials
                if self.custom_configuration.provider:
                    for credential_configuration in self.custom_configuration.provider.available_credentials:
                        self._check_credential_policy_once(credential_configuration.credential_id)
            return credentials

    def _check_credential_policy_once(self, credential_id: str) -> None:
        """Check the credential policy the first time this configuration hands a credential out.

        A configuration is the snapshot of a provider's credentials that one request resolved, and a
        request asks it for the same credentials several times: once for every model instance it
        builds. In the enterprise edition each check is a round trip to the plugin manager, so only the
        first one for a credential is made; a credential that fails is checked again every time.
        """
        if credential_id in self._policy_checked_credential_ids:
            return

        from adapters.credential_policy import runtime_check_credential_policy_compliance

        runtime_check_credential_policy_compliance(
            credential_id=credential_id,
            provider=self.provider.provider,
            credential_type=PluginCredentialType.MODEL,
        )
        self._policy_checked_credential_ids.add(credential_id)

    def get_system_configuration_status(self) -> SystemConfigurationStatus | None:
        """
        Get system configuration status.
        :return:
        """
        if self.system_configuration.enabled is False:
            return SystemConfigurationStatus.UNSUPPORTED

        quota = current_quota_configuration(self.system_configuration)
        if quota is None:
            return None
        if not quota:
            return SystemConfigurationStatus.UNSUPPORTED
        return SystemConfigurationStatus.ACTIVE if quota.is_valid else SystemConfigurationStatus.QUOTA_EXCEEDED

    def is_custom_configuration_available(self) -> bool:
        """
        Check custom configuration available.
        :return:
        """
        has_provider_credentials = (
            self.custom_configuration.provider is not None
            and len(self.custom_configuration.provider.available_credentials) > 0
        )

        has_model_configurations = len(self.custom_configuration.models) > 0
        return has_provider_credentials or has_model_configurations

    def get_model_type_instance(self, model_type: ModelType) -> AIModel:
        """
        Get current model type instance.

        :param model_type: model type
        :return:
        """
        if self._bound_model_runtime is not None:
            model_runtime = self._bound_model_runtime
        else:
            model_runtime, _ = self._get_runtime_and_provider_factory()

        provider_schema = self._cached_provider_schema or self.provider

        return create_model_type_instance(
            runtime=model_runtime,
            provider_schema=provider_schema,
            model_type=model_type,
        )

    def get_model_schema(
        self, model_type: ModelType, model: str, credentials: dict[str, Any] | None
    ) -> AIModelEntity | None:
        """Get model schema with the request-bound runtime and canonical provider id."""
        model_runtime = self._get_model_runtime()
        return model_runtime.get_model_schema(
            provider=self.provider.provider,
            model_type=model_type,
            model=model,
            credentials=credentials or {},
        )

    def get_provider_model(
        self, model_type: ModelType, model: str, only_active: bool = False
    ) -> ModelWithProviderEntity | None:
        """
        Get provider model.
        :param model_type: model type
        :param model: model name
        :param only_active: return active model only
        :return:
        """
        from adapters.model_catalog.models import get_provider_models

        provider_models = get_provider_models(self, model_type, only_active, model)

        for provider_model in provider_models:
            if provider_model.model == model:
                return provider_model

        return None

    def require_current_system_quota(self) -> QuotaConfiguration:
        """Return the enabled workspace bucket, regardless of balance, or reject the System route."""
        system = self.system_configuration
        quota = current_quota_configuration(system)
        if not system.enabled or quota is None:
            raise QuotaExceededError(f"Model provider {self.provider.provider} quota exceeded.")
        return quota

    def _system_offers_model(self, quota: QuotaConfiguration, model_type: ModelType, model: str) -> bool:
        """Given the selected bucket, check the exact ID before looking up the requested provider capability."""
        allowed_names = quota.allowed_model_names
        if allowed_names is not None and model not in allowed_names:
            return False
        from adapters.model_catalog.models import system_model_schemas

        schemas = system_model_schemas(self, (model_type,), self._get_provider_schema(), {model}, quota)
        return next(schemas, None) is not None

    def require_enabled_system_model(self, model_type: ModelType, model: str) -> None:
        """Require the selected bucket to offer the requested, workspace-enabled model, regardless of balance."""
        if not self._system_offers_model(self.require_current_system_quota(), model_type, model):
            raise ModelCurrentlyNotSupportError(f"System model {model_type.value}/{model} is not allowed.")
        self._require_model_enabled(model_type, model)


class ProviderModelBundle(BaseModel):
    """
    Provider model bundle.
    """

    configuration: ProviderConfiguration
    model_type_instance: AIModel

    # pydantic configs
    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())


def bind_model_route(bundle: ProviderModelBundle, model: str) -> ProviderModelBundle:
    """Bind the named model's credential route without mutating a shared bundle or its runtime."""
    route = configuration_for_model(bundle.configuration, bundle.model_type_instance.model_type, model)
    if route is bundle.configuration:
        return bundle
    return bundle.model_copy(update={"configuration": route})
