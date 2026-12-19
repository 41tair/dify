"""Resolve hosted and custom model schemas from a tenant-bound runtime configuration."""

import logging
from collections import defaultdict
from collections.abc import Iterator, Sequence
from typing import override

from pydantic import BaseModel, Field

from configs import dify_config
from core.entities.provider_configuration import ProviderConfiguration, _exhausted_hosted_credit_fallback
from domain.plugins.provider_id import InvalidProviderIdError
from graphon.model_runtime.entities.model_entities import AIModelEntity, FetchFrom, ModelType
from graphon.model_runtime.entities.provider_entities import ConfigurateMethod, ProviderEntity
from models.enums import CredentialSourceType
from models.provider import ProviderType
from models.provider_ids import ModelProviderID
from runtime_contracts.model_entities import ModelStatus, ModelWithProviderEntity, SimpleModelProviderEntity
from runtime_contracts.provider_entities import (
    ModelSettings,
    QuotaConfiguration,
    RestrictModel,
    current_quota_configuration,
)

logger = logging.getLogger(__name__)


def get_provider_models(
    configuration: ProviderConfiguration,
    model_type: ModelType | None = None,
    only_active: bool = False,
    model: str | None = None,
) -> list[ModelWithProviderEntity]:
    """
    Get provider models. A catalog listing includes zero-credit hosted models even
    when the rest of the provider has fallen back to Custom. Named lookups use
    the supplied route and honor the same enablement and allowlist rules.
    :param model_type: model type
    :param only_active: only active models
    :param model: model name
    :return:
    """
    provider_schema = configuration._get_provider_schema()

    model_types: list[ModelType] = []
    if model_type:
        model_types.append(model_type)
    else:
        model_types = list(provider_schema.supported_model_types)

    model_setting_map: defaultdict[ModelType, dict[str, ModelSettings]] = defaultdict(dict)
    for setting in configuration.model_settings:
        model_setting_map[setting.model_type][setting.model] = setting

    if configuration.using_provider_type == ProviderType.SYSTEM:
        provider_models = _get_system_provider_models(
            configuration,
            model_types=model_types,
            provider_schema=provider_schema,
            model_setting_map=model_setting_map,
            model_names={model} if model else None,
            quota=current_quota_configuration(configuration.system_configuration),
        )
    else:
        provider_models = _get_custom_provider_models(
            configuration,
            model_types=model_types,
            provider_schema=provider_schema,
            model_setting_map=model_setting_map,
            model=model,
        )
        if model is None and (quota := _exhausted_hosted_credit_fallback(configuration)) is not None:
            candidates = quota.allowed_model_names or {schema.model for schema in provider_schema.models}
            hosted_names = {
                name for name in candidates if quota.hosted_credit_cost(name, dify_config.get_model_credits) == 0
            }
            if hosted_names:
                hosted = {
                    (entry.model_type, entry.model): entry
                    for entry in _get_system_provider_models(
                        configuration, model_types, provider_schema, model_setting_map, hosted_names, quota
                    )
                }
                # Replace in place: an unpositioned catalog's first active model can become the workspace default.
                custom_keys = {(entry.model_type, entry.model) for entry in provider_models}
                provider_models = [hosted.get((entry.model_type, entry.model), entry) for entry in provider_models]
                provider_models.extend(entry for key, entry in hosted.items() if key not in custom_keys)

    if only_active:
        provider_models = [m for m in provider_models if m.status == ModelStatus.ACTIVE]

    # Stable ordering matters because onboarding selects the first active model.
    positions = configuration.provider.position or {}

    def sort_key(entry: ModelWithProviderEntity) -> tuple[str, int]:
        """Rank positioned models before unpositioned peers of the same type."""
        names = positions.get(entry.model_type.value, [])
        return entry.model_type.value, names.index(entry.model) if entry.model in names else len(names)

    unique = {(entry.model, entry.model_type, entry.fetch_from): entry for entry in provider_models}
    return sorted(unique.values(), key=sort_key)


def _get_system_provider_models(
    configuration: ProviderConfiguration,
    model_types: Sequence[ModelType],
    provider_schema: ProviderEntity,
    model_setting_map: dict[ModelType, dict[str, ModelSettings]],
    model_names: set[str] | None,
    quota: QuotaConfiguration | None,
) -> list[ModelWithProviderEntity]:
    """Build the System catalog for the selected bucket, types, and optional exact names.

    Bucket allowlists are name-based. Model identity comes from the provider schema (or an
    explicitly hosted deployment's schema), not from a matching name in workspace credentials.
    """
    if not configuration.system_configuration.enabled or quota is None:
        return []
    allowed_names = quota.allowed_model_names
    entries = []
    for schema in system_model_schemas(configuration, model_types, provider_schema, model_names, quota):
        setting = model_setting_map.get(schema.model_type, {}).get(schema.model)
        status = ModelStatus.DISABLED if setting is not None and not setting.enabled else ModelStatus.ACTIVE
        if allowed_names is not None:
            if schema.model not in allowed_names:
                status = ModelStatus.NO_PERMISSION
            elif not quota.is_valid and quota.hosted_credit_cost(schema.model, dify_config.get_model_credits) != 0:
                status = ModelStatus.QUOTA_EXCEEDED
        entries.append(
            ModelWithProviderEntity(
                model=schema.model,
                label=schema.label,
                model_type=schema.model_type,
                features=schema.features,
                fetch_from=schema.fetch_from,
                model_properties=schema.model_properties,
                deprecated=schema.deprecated,
                provider=SimpleModelProviderEntity(configuration.provider),
                status=status,
            )
        )
    return entries


def system_model_schemas(
    configuration: ProviderConfiguration,
    model_types: Sequence[ModelType],
    provider_schema: ProviderEntity,
    model_names: set[str] | None,
    quota: QuotaConfiguration,
) -> Iterator[AIModelEntity]:
    """Yield matching provider schemas for discovery or invocation, without using workspace credentials."""

    def matches(schema: AIModelEntity) -> bool:
        return schema.model_type in model_types and (model_names is None or schema.model in model_names)

    yield from filter(matches, provider_schema.models)
    if configuration._get_original_provider_configurate_methods() == [ConfigurateMethod.CUSTOMIZABLE_MODEL]:
        for deployment in quota.restrict_models:
            if model_names is None or deployment.model in model_names:
                schema = _get_hosted_deployment_schema(configuration, deployment)
                if schema is not None and matches(schema):
                    yield schema


def _get_hosted_deployment_schema(
    configuration: ProviderConfiguration, deployment: RestrictModel
) -> AIModelEntity | None:
    """Resolve a customizable provider's declared deployment with hosted credentials; omit unavailable schemas."""
    credentials = dict(configuration.system_configuration.credentials or {})
    if deployment.base_model_name:
        credentials["base_model_name"] = deployment.base_model_name
    try:
        schema = configuration.get_model_schema(
            model_type=deployment.model_type, model=deployment.model, credentials=credentials
        )
    except Exception as ex:
        logger.warning("get custom model schema failed, %s", ex)
        return None
    return schema.model_copy(update={"fetch_from": FetchFrom.PREDEFINED_MODEL}) if schema else None


def _get_custom_provider_models(
    configuration: ProviderConfiguration,
    model_types: Sequence[ModelType],
    provider_schema: ProviderEntity,
    model_setting_map: dict[ModelType, dict[str, ModelSettings]],
    model: str | None = None,
) -> list[ModelWithProviderEntity]:
    """
    Return matching predefined models and custom schemas with the saved model's name and type.

    :param model_types: model types
    :param provider_schema: provider schema
    :param model_setting_map: model setting map
    :return:
    """
    credentials = configuration.custom_configuration.provider

    def entry(schema: AIModelEntity, *, custom: bool, removed: bool) -> ModelWithProviderEntity:
        """Apply enablement and balancing only for the matching credential source. A removed key wins."""
        setting = model_setting_map.get(schema.model_type, {}).get(schema.model)
        status = ModelStatus.ACTIVE if custom or (credentials and credentials.credentials) else ModelStatus.NO_CONFIGURE
        if setting and not setting.enabled:
            status = ModelStatus.DISABLED
        balancing = bool(setting and setting.load_balancing_enabled)
        excluded = CredentialSourceType.PROVIDER if custom else CredentialSourceType.CUSTOM_MODEL
        invalid = bool(
            balancing
            and setting
            and sum(row.credential_source_type != excluded for row in setting.load_balancing_configs) < 2
        )
        return ModelWithProviderEntity(
            model=schema.model,
            label=schema.label,
            model_type=schema.model_type,
            features=schema.features,
            fetch_from=FetchFrom.CUSTOMIZABLE_MODEL if custom else schema.fetch_from,
            model_properties=schema.model_properties,
            deprecated=schema.deprecated,
            provider=SimpleModelProviderEntity(configuration.provider),
            status=ModelStatus.CREDENTIAL_REMOVED if removed else status,
            load_balancing_enabled=balancing,
            has_invalid_load_balancing_configs=invalid,
        )

    models = [
        entry(schema, custom=False, removed=False)
        for kind in model_types
        if kind in configuration.provider.supported_model_types
        for schema in provider_schema.models
        if schema.model_type == kind and (model is None or schema.model == model)
    ]
    for saved in configuration.custom_configuration.models:
        if (
            saved.model_type in model_types
            and not saved.unadded_to_model_list
            and (model is None or model == saved.model)
        ):
            try:
                schema = configuration.get_model_schema(
                    model_type=saved.model_type, model=saved.model, credentials=saved.credentials
                )
            except Exception as ex:
                logger.warning("get custom model schema failed, %s", ex)
            else:
                if schema and schema.model_type == saved.model_type and schema.model == saved.model:
                    removed = bool(saved.available_model_credentials) and not saved.credentials
                    models.append(entry(schema, custom=True, removed=removed))
    return models


class ProviderConfigurations(BaseModel):
    """
    Model class for provider configuration dict.
    """

    tenant_id: str
    configurations: dict[str, ProviderConfiguration] = Field(default_factory=dict)

    def __init__(self, tenant_id: str):
        super().__init__(tenant_id=tenant_id)

    def get_models(
        self, provider: str | None = None, model_type: ModelType | None = None, only_active: bool = False
    ) -> list[ModelWithProviderEntity]:
        """
        Get available models.

        If preferred provider type is `system`:
          Get the current **system mode** if provider supported,
          if all system modes are not available (no quota), it is considered to be the **custom credential mode**.
          If there is no model configured in custom mode, it is treated as no_configure.
        system > custom > no_configure

        If preferred provider type is `custom`:
          If custom credentials are configured, it is treated as custom mode.
          Otherwise, get the current **system mode** if supported,
          If all system modes are not available (no quota), it is treated as no_configure.
        custom > system > no_configure

        If real mode is `system`, use system credentials to get models,
          paid quotas > provider free quotas > system free quotas
          include pre-defined models (exclude GPT-4, status marked as `no_permission`).
        If real mode is `custom`, use workspace custom credentials to get models,
          include pre-defined models, custom models(manual append).
        If real mode is `no_configure`, only return pre-defined models from `model runtime`.
          (model status marked as `no_configure` if preferred provider type is `custom` otherwise `quota_exceeded`)
        model status marked as `active` is available.

        :param provider: canonical provider ID or legacy alias, resolved only in this workspace
        :param model_type: model type
        :param only_active: only active models
        :return:
        """
        if provider:
            try:
                selected = self.get(provider)
            except InvalidProviderIdError:
                return []
            return get_provider_models(selected, model_type, only_active) if selected is not None else []
        return [
            entry
            for configuration in self.values()
            for entry in get_provider_models(configuration, model_type, only_active)
        ]

    def to_list(self) -> list[ProviderConfiguration]:
        """
        Convert to list.

        :return:
        """
        return list(self.values())

    def __getitem__(self, key):
        if "/" not in key:
            key = str(ModelProviderID(key))

        return self.configurations[key]

    def __setitem__(self, key, value):
        self.configurations[key] = value

    def __contains__(self, key):
        if "/" not in key:
            key = str(ModelProviderID(key))
        return key in self.configurations

    @override
    def __iter__(self):
        # Return an iterator of (key, value) tuples to match BaseModel's __iter__
        yield from self.configurations.items()

    def values(self) -> Iterator[ProviderConfiguration]:
        return iter(self.configurations.values())

    def get(self, key, default=None) -> ProviderConfiguration | None:
        if "/" not in key:
            key = str(ModelProviderID(key))

        return self.configurations.get(key, default)
