from __future__ import annotations

import logging
from collections.abc import Callable
from unittest.mock import patch

import pytest

from adapters.model_catalog.models import ProviderConfigurations, _get_custom_provider_models, get_provider_models
from core.entities.provider_configuration import ProviderConfiguration
from core.plugin.impl.model_runtime_factory import PluginModelAssembly
from enums.provider import ProviderQuotaType
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import AIModelEntity, ModelType
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    ProviderEntity,
)
from models.enums import CredentialSourceType
from models.provider import (
    ProviderType,
)
from models.provider_ids import ModelProviderID
from runtime_contracts.model_entities import ModelStatus
from runtime_contracts.provider_entities import (
    CredentialConfiguration,
    CustomConfiguration,
    CustomModelConfiguration,
    CustomProviderConfiguration,
    ModelLoadBalancingConfiguration,
    ModelSettings,
    QuotaConfiguration,
    QuotaUnit,
    RestrictModel,
    SystemConfiguration,
)
from tests.helpers.unit.model_catalog import (
    build_ai_model as _build_ai_model,
)
from tests.helpers.unit.model_catalog import (
    build_provider_configuration as _build_provider_configuration,
)


class TestModelDiscovery:
    @staticmethod
    def test_provider_configurations_behave_like_keyed_container() -> None:
        configuration = _build_provider_configuration()
        provider_key = str(ModelProviderID("openai"))
        configurations = ProviderConfigurations(tenant_id="tenant-1")

        configurations[provider_key] = configuration

        assert "openai" in configurations
        assert configurations["openai"] is configuration
        assert configurations.get("openai") is configuration
        assert configurations.to_list() == [configuration]
        assert list(configurations) == [(provider_key, configuration)]

    @staticmethod
    def test_provider_configurations_get_models_forwards_filters() -> None:
        configuration = _build_provider_configuration()
        provider_key = str(ModelProviderID("openai"))
        configurations = ProviderConfigurations(tenant_id="tenant-1")
        configurations[provider_key] = configuration
        configuration.provider.models = [_build_ai_model("gpt-4o")]
        models = configurations.get_models(provider="openai", model_type=ModelType.LLM, only_active=True)
        assert [model.model for model in models] == ["gpt-4o"]

    @staticmethod
    def test_provider_configurations_get_models_skips_non_matching_provider_filter() -> None:
        configuration = _build_provider_configuration()
        provider_key = str(ModelProviderID("openai"))
        configurations = ProviderConfigurations(tenant_id="tenant-1")
        configurations[provider_key] = configuration

        configuration.provider.models = [_build_ai_model("gpt-4o")]
        assert configurations.get_models(provider="anthropic", model_type=ModelType.LLM, only_active=True) == []
        assert configurations.get_models(provider="not a provider") == []

    @staticmethod
    def test_get_provider_models_system_deduplicates_sorts_and_filters_active() -> None:
        configuration = _build_provider_configuration()
        configuration.provider.position = {"llm": ["b-model", "a-model"]}
        configuration.model_settings = [
            ModelSettings(model="a-model", model_type=ModelType.LLM, enabled=False, load_balancing_configs=[])
        ]
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[_build_ai_model("a-model"), _build_ai_model("b-model"), _build_ai_model("a-model")],
        )
        assembly = PluginModelAssembly(tenant_id="tenant-1")

        with (
            patch("core.entities.provider_configuration.create_plugin_model_assembly", return_value=assembly),
            patch.object(assembly.model_provider_factory, "get_model_provider", return_value=provider_schema),
        ):
            all_models = get_provider_models(configuration, model_type=ModelType.LLM, only_active=False)
            active_models = get_provider_models(configuration, model_type=ModelType.LLM, only_active=True)

        assert [model.model for model in all_models] == ["b-model", "a-model"]
        assert [model.status for model in all_models] == [ModelStatus.ACTIVE, ModelStatus.DISABLED]
        assert [model.model for model in active_models] == ["b-model"]

    @staticmethod
    @pytest.mark.parametrize("restricted", [False, True])
    def test_zero_credit_catalog_keeps_model_restrictions_with_an_exhausted_pool(
        config_overrides: Callable[..., None], restricted: bool
    ) -> None:
        """Even without a usable custom key, list free hosted models but never grant disabled or unoffered ones."""
        config_overrides(HOSTED_MODEL_CREDIT_CONFIG="free:0,disabled:0,other:0")
        configuration = _build_provider_configuration()
        configuration.preferred_provider_type = configuration.using_provider_type = ProviderType.CUSTOM
        configuration.provider.models = [_build_ai_model(name) for name in ("free", "paid", "disabled", "other")]
        configuration.model_settings = [ModelSettings(model="disabled", model_type=ModelType.LLM, enabled=False)]
        quota = configuration.system_configuration.quota_configurations[0]
        quota.quota_unit = QuotaUnit.CREDITS
        quota.quota_used = quota.quota_limit
        quota.is_valid = False
        if restricted:
            quota.restrict_models = [
                RestrictModel(model=name, model_type=ModelType.LLM) for name in ("free", "disabled")
            ]

        active = {model.model for model in get_provider_models(configuration, only_active=True)}
        assert active == ({"free"} if restricted else {"free", "other"})

    @staticmethod
    def test_hosted_overlay_preserves_the_default_model_order(config_overrides: Callable[..., None]) -> None:
        """Replacing the route must not move an unpositioned model behind a billable fallback."""
        config_overrides(HOSTED_MODEL_CREDIT_CONFIG="free:0")
        config = _build_provider_configuration()
        config.using_provider_type = ProviderType.CUSTOM
        config.custom_configuration.provider = CustomProviderConfiguration(credentials={"api_key": "workspace"})
        config.provider.models = [_build_ai_model("free"), _build_ai_model("metered")]
        quota = config.system_configuration.quota_configurations[0]
        quota.quota_unit = QuotaUnit.CREDITS
        quota.quota_used = quota.quota_limit
        quota.is_valid = False

        assert [entry.model for entry in get_provider_models(config, only_active=True)] == ["free", "metered"]

    @staticmethod
    def test_get_provider_models_system_filters_requested_model() -> None:
        configuration = _build_provider_configuration()
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[_build_ai_model("a-model"), _build_ai_model("target-model"), _build_ai_model("b-model")],
        )
        assembly = PluginModelAssembly(tenant_id="tenant-1")

        with (
            patch("core.entities.provider_configuration.create_plugin_model_assembly", return_value=assembly),
            patch.object(assembly.model_provider_factory, "get_model_provider", return_value=provider_schema),
        ):
            models = get_provider_models(
                configuration,
                model_type=ModelType.LLM,
                only_active=False,
                model="target-model",
            )

        assert [model.model for model in models] == ["target-model"]

    @staticmethod
    @pytest.mark.parametrize(
        ("schema_reply", "expected_models"),
        [
            pytest.param(_build_ai_model("target-model"), ["target-model"], id="available"),
            pytest.param(None, [], id="missing-deployment"),
            pytest.param(RuntimeError("plugin unavailable"), [], id="schema-lookup-failed"),
            pytest.param(_build_ai_model("target-model", model_type=ModelType.TEXT_EMBEDDING), [], id="wrong-type"),
        ],
    )
    def test_system_catalog_requires_a_matching_hosted_deployment_schema(
        config_overrides: Callable[..., None],
        schema_reply: AIModelEntity | RuntimeError | None,
        expected_models: list[str],
    ) -> None:
        """A bucket can name a deployment, but its hosted schema must actually provide the requested model type."""
        config_overrides(HOSTED_MODEL_CREDIT_CONFIG="target-model:0")
        configuration = ProviderConfiguration(
            tenant_id="tenant-1",
            provider=ProviderEntity(
                provider="langgenius/example/example",
                label=I18nObject(en_US="Example"),
                supported_model_types=[ModelType.LLM, ModelType.TEXT_EMBEDDING],
                configurate_methods=[ConfigurateMethod.CUSTOMIZABLE_MODEL],
            ),
            preferred_provider_type=ProviderType.SYSTEM,
            using_provider_type=ProviderType.SYSTEM,
            system_configuration=SystemConfiguration(
                enabled=True,
                credentials={"api_key": "hosted"},
                current_quota_type=ProviderQuotaType.TRIAL,
                quota_configurations=[
                    QuotaConfiguration(
                        quota_type=ProviderQuotaType.TRIAL,
                        quota_unit=QuotaUnit.CREDITS,
                        quota_limit=1,
                        quota_used=1,
                        is_valid=False,
                        restrict_models=[
                            RestrictModel(model="target-model", base_model_name="base-model", model_type=ModelType.LLM),
                            RestrictModel(model="other-model", model_type=ModelType.LLM),
                        ],
                    )
                ],
            ),
            custom_configuration=CustomConfiguration(provider=None),
            model_settings=[],
        )
        runtime = PluginModelAssembly(tenant_id=configuration.tenant_id).model_runtime
        configuration.bind_model_runtime(runtime)
        with patch.object(runtime, "get_model_schema", side_effect=[schema_reply]) as resolve:
            models = get_provider_models(configuration, ModelType.LLM, only_active=True, model="target-model")

        assert [entry.model for entry in models] == expected_models
        resolve.assert_called_once_with(
            provider=configuration.provider.provider,
            model_type=ModelType.LLM,
            model="target-model",
            credentials={"api_key": "hosted", "base_model_name": "base-model"},
        )

    @staticmethod
    def test_get_custom_provider_models_sets_status_for_removed_credentials_and_invalid_lb_configs() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"}
        )
        configuration.custom_configuration.models = [
            CustomModelConfiguration(
                model="custom-model",
                model_type=ModelType.LLM,
                credentials=None,
                available_model_credentials=[CredentialConfiguration(credential_id="c-1", credential_name="first")],
            )
        ]
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[_build_ai_model("base-model")],
        )
        model_setting_map = {
            ModelType.LLM: {
                "base-model": ModelSettings(
                    model="base-model",
                    model_type=ModelType.LLM,
                    enabled=True,
                    load_balancing_enabled=True,
                    load_balancing_configs=[
                        ModelLoadBalancingConfiguration(
                            id="lb-base",
                            name="LB Base",
                            credentials={},
                            credential_source_type=CredentialSourceType.PROVIDER,
                        )
                    ],
                ),
                "custom-model": ModelSettings(
                    model="custom-model",
                    model_type=ModelType.LLM,
                    enabled=True,
                    load_balancing_enabled=True,
                    load_balancing_configs=[
                        ModelLoadBalancingConfiguration(
                            id="lb-custom",
                            name="LB Custom",
                            credentials={},
                            credential_source_type=CredentialSourceType.CUSTOM_MODEL,
                        )
                    ],
                ),
            }
        }

        with patch.object(ProviderConfiguration, "get_model_schema", return_value=_build_ai_model("custom-model")):
            models = _get_custom_provider_models(
                configuration,
                model_types=[ModelType.LLM],
                provider_schema=provider_schema,
                model_setting_map=model_setting_map,
            )

        status_map = {model.model: model.status for model in models}
        invalid_lb_map = {model.model: model.has_invalid_load_balancing_configs for model in models}
        assert status_map["base-model"] == ModelStatus.ACTIVE
        assert status_map["custom-model"] == ModelStatus.CREDENTIAL_REMOVED
        assert invalid_lb_map["base-model"] is True
        assert invalid_lb_map["custom-model"] is True

    @staticmethod
    def test_get_custom_provider_models_filters_requested_base_model() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"}
        )
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[_build_ai_model("base-model"), _build_ai_model("target-model")],
        )

        models = _get_custom_provider_models(
            configuration,
            model_types=[ModelType.LLM],
            provider_schema=provider_schema,
            model_setting_map={},
            model="target-model",
        )

        assert [model.model for model in models] == ["target-model"]

    @staticmethod
    @pytest.mark.parametrize(("name", "kind"), [("target", ModelType.TEXT_EMBEDDING), ("unrelated", ModelType.LLM)])
    def test_custom_route_never_returns_unrequested_models_or_another_schema_type(name: str, kind: ModelType) -> None:
        """An absent or mismatched custom schema cannot fall through to a different predefined model."""
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.provider.models = [_build_ai_model("other")]
        configuration.custom_configuration.models = [
            CustomModelConfiguration(model="target", model_type=ModelType.LLM, credentials={"k": "v"})
        ]
        mismatched = _build_ai_model(name, model_type=kind)
        with patch.object(ProviderConfiguration, "get_model_schema", return_value=mismatched):
            assert get_provider_models(configuration, ModelType.LLM, model="target") == []
            assert configuration.get_provider_model(ModelType.LLM, "target") is None
            assert [item.model for item in get_provider_models(configuration, ModelType.LLM)] == ["other"]

    @staticmethod
    def test_get_provider_models_reuses_cached_provider_schema() -> None:
        configuration = _build_provider_configuration()
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[_build_ai_model("a-model"), _build_ai_model("b-model")],
        )
        configuration.provider = provider_schema

        with patch(
            "core.entities.provider_configuration.create_plugin_model_assembly",
        ) as mock_assembly_builder:
            get_provider_models(configuration, model_type=ModelType.LLM, model="a-model")
            get_provider_models(configuration, model_type=ModelType.LLM, model="b-model")

        mock_assembly_builder.assert_not_called()

    @staticmethod
    def test_get_custom_provider_models_skips_schema_models_with_mismatched_type() -> None:
        configuration = _build_provider_configuration()
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM, ModelType.TEXT_EMBEDDING],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[
                _build_ai_model("llm-model", model_type=ModelType.LLM),
                _build_ai_model("embed-model", model_type=ModelType.TEXT_EMBEDDING),
            ],
        )

        models = _get_custom_provider_models(
            configuration,
            model_types=[ModelType.LLM],
            provider_schema=provider_schema,
            model_setting_map={},
        )

        assert any(model.model == "llm-model" for model in models)
        assert all(model.model != "embed-model" for model in models)

    @staticmethod
    def test_get_custom_provider_models_skips_custom_models_on_schema_error_or_none(
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        configuration = _build_provider_configuration()
        configuration.custom_configuration.models = [
            CustomModelConfiguration(model="error-custom", model_type=ModelType.LLM, credentials={"k": "v"}),
            CustomModelConfiguration(model="none-custom", model_type=ModelType.LLM, credentials={"k": "v"}),
            CustomModelConfiguration(model="ok-custom", model_type=ModelType.LLM, credentials={"k": "v"}),
        ]
        provider_schema = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            models=[],
        )

        def _schema(
            *, model_type: ModelType, model: str, credentials: dict[str, object] | None
        ) -> AIModelEntity | None:
            assert model_type == ModelType.LLM
            assert credentials == {"k": "v"}
            if model == "error-custom":
                raise RuntimeError("boom")
            if model == "none-custom":
                return None
            return _build_ai_model(model)

        with caplog.at_level(logging.WARNING, logger="adapters.model_catalog.models"):
            with patch.object(ProviderConfiguration, "get_model_schema", side_effect=_schema):
                models = _get_custom_provider_models(
                    configuration,
                    model_types=[ModelType.LLM],
                    provider_schema=provider_schema,
                    model_setting_map={},
                )

        assert "get custom model schema failed, boom" in caplog.messages
        assert any(model.model == "ok-custom" for model in models)
        assert all(model.model != "none-custom" for model in models)
