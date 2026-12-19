import types
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from adapters.model_catalog import runtime as service_module
from adapters.model_catalog.bindings import BindingClient
from adapters.model_catalog.models import ProviderConfigurations
from adapters.model_catalog.runtime import PluginCatalog
from core.db.session_factory import session_factory
from core.hosting_configuration import FreeHostingQuota, HostingConfiguration, HostingProvider, TrialHostingQuota
from enums import CloudPlan, DeploymentEdition
from extensions.application_services.model_catalog import build_catalog_providers, build_model_catalog
from extensions.application_services.plugin import build_remote_model_cache
from extensions.ext_redis import redis_client
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import (
    FetchFrom,
    ModelType,
    ParameterRule,
    ParameterType,
)
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    ProviderEntity,
)
from models.enums import ProviderQuotaType
from models.provider import (
    Provider,
    ProviderCredential,
    ProviderModel,
    ProviderType,
    TenantDefaultModel,
    TenantPreferredModelProvider,
)
from repositories.credentials.query_repository import CredentialQueryRepository
from repositories.model_provider.catalog import ModelCatalogRepository
from runtime_contracts.model_entities import ModelStatus, ModelWithProviderEntity
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from runtime_contracts.provider_entities import (
    CredentialConfiguration,
    CustomModelConfiguration,
)
from services.billing_client import billing
from services.billing_service import BillingService
from services.entities.model_provider_entities import PluginModelProviderBinding, ProviderSummaryState
from services.model_provider.catalog import ModelCatalogService
from tests.helpers.billing_builders import subscription_info


def _catalog() -> ModelCatalogService:
    factory = session_factory.get_session_maker()
    return build_model_catalog(
        ModelCatalogRepository(factory),
        CredentialQueryRepository(session_factory=factory),
        build_remote_model_cache(redis_client),
    )


def _create_catalog_with_fake_manager(monkeypatch: pytest.MonkeyPatch) -> tuple[ModelCatalogService, SimpleNamespace]:
    service = _catalog()
    manager = SimpleNamespace(get_configurations=lambda _tenant_id: manager.configurations)
    monkeypatch.setattr(service.providers, "_get_provider_manager", lambda _tenant_id: manager)
    return service, manager


def _build_provider_configuration(
    *,
    provider_name: str = "openai",
    supported_model_types: list[ModelType] | None = None,
    custom_models: list[object] | None = None,
    custom_config_available: bool = True,
) -> SimpleNamespace:
    if supported_model_types is None:
        supported_model_types = [ModelType.LLM]

    return SimpleNamespace(
        provider=SimpleNamespace(
            provider=provider_name,
            label=I18nObject(en_US=provider_name),
            description=None,
            icon_small=None,
            icon_small_dark=None,
            background=None,
            help=None,
            supported_model_types=supported_model_types,
            configurate_methods=[],
            provider_credential_schema=None,
            model_credential_schema=None,
        ),
        preferred_provider_type=ProviderType.CUSTOM,
        custom_configuration=SimpleNamespace(
            provider=SimpleNamespace(
                current_credential_id="cred-1",
                current_credential_name="Credential 1",
                available_credentials=[],
            ),
            models=custom_models,
            can_added_models=[],
        ),
        system_configuration=SimpleNamespace(enabled=False, current_quota_type=None, quota_configurations=[]),
        is_custom_configuration_available=lambda: custom_config_available,
    )


def _build_model_provider_binding(
    source: PluginInstallationSource,
    *,
    installation_id: str = "installation-1",
    plugin_id: str = "langgenius/openai",
    plugin_unique_identifier: str = "langgenius/openai:1.0.0@checksum",
    verified: bool = True,
) -> PluginModelProviderBinding:
    return PluginModelProviderBinding(
        provider="openai",
        installation_id=installation_id,
        plugin_id=plugin_id,
        plugin_unique_identifier=plugin_unique_identifier,
        runtime_type="remote" if source == PluginInstallationSource.Remote else "local",
        source=source,
        version="1.0.0",
        verified=verified,
    )


class TestModelCatalog:
    def test_get_provider_list_should_filter_by_model_type_and_build_no_configure_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, manager = _create_catalog_with_fake_manager(monkeypatch)
        allowed = _build_provider_configuration(
            provider_name="openai",
            supported_model_types=[ModelType.LLM],
            custom_config_available=False,
        )
        filtered = _build_provider_configuration(
            provider_name="embedding",
            supported_model_types=[ModelType.TEXT_EMBEDDING],
            custom_config_available=True,
        )
        manager.configurations = {"openai": allowed, "embedding": filtered}

        result = service.providers.get_provider_list(tenant_id="tenant-1", model_type=ModelType.LLM)

        assert len(result) == 1
        assert result[0].provider == "openai"
        assert result[0].custom_configuration.status.value == "no-configure"

    @pytest.mark.parametrize(
        ("plan", "key_owner", "expected_hosted", "expected_configured"),
        [
            pytest.param(CloudPlan.SANDBOX, None, False, False, id="sandbox-without-key"),
            pytest.param(CloudPlan.SANDBOX, "tenant-1", False, True, id="sandbox-with-own-key"),
            pytest.param(CloudPlan.SANDBOX, "tenant-2", False, False, id="sandbox-with-foreign-key-reference"),
            pytest.param(CloudPlan.TEAM, None, True, True, id="paid-without-key"),
            pytest.param(None, "tenant-1", False, True, id="billing-outage-with-own-key"),
            pytest.param(None, None, False, False, id="billing-outage-without-key"),
        ],
    )
    def test_paid_only_provider_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sqlite_session: Session,
        config_overrides: Callable[..., None],
        plan: CloudPlan | None,
        key_owner: str | None,
        expected_hosted: bool,
        expected_configured: bool,
    ) -> None:
        """A paid-only provider counts as configured in Sandbox only with workspace credentials."""
        config_overrides(
            DEPLOYMENT_EDITION=DeploymentEdition.CLOUD,
            HOSTED_OPENAI_TRIAL_ENABLED=False,
            HOSTED_OPENAI_PAID_ENABLED=True,
        )
        provider = ProviderEntity(
            provider="langgenius/openai/openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
        )
        binding = _build_model_provider_binding(PluginInstallationSource.Marketplace)
        monkeypatch.setattr(BindingClient, "list_model_provider_bindings", lambda *_: [binding])
        monkeypatch.setattr(service_module.PluginService, "fetch_plugin_model_providers", lambda **_: [provider])
        monkeypatch.setitem(
            service_module.ext_hosting_provider.hosting_configuration.provider_map,
            provider.provider,
            HostingConfiguration().init_openai(),
        )

        def read_subscription(**_kwargs: object) -> billing.GetSubscriptionInfoReply:
            if plan is None:
                raise billing.BillingSubscriptionUpstreamUnavailableError()
            return subscription_info(plan)

        monkeypatch.setattr(billing, "subscription_get_subscription_info", read_subscription)
        if key_owner is not None:
            credential = ProviderCredential(
                tenant_id=key_owner, provider_name="openai", credential_name="Workspace", encrypted_config="opaque"
            )
            sqlite_session.add_all(
                [
                    credential,
                    Provider(tenant_id="tenant-1", provider_name="openai", credential_id=credential.id, is_valid=True),
                ]
            )
            sqlite_session.commit()

        [summary], _ = _catalog().get_provider_summary_list("tenant-1")

        assert summary.is_configured is expected_configured
        assert summary.system_configuration.enabled is expected_hosted
        assert summary.custom_configuration.current_credential_usable is (key_owner == "tenant-1")

    def test_get_provider_summary_list_uses_lightweight_state_and_plugin_bindings(
        self, monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
    ) -> None:
        """An eligible hosted provider needs neither decryption nor a full provider graph."""
        config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
        monkeypatch.setattr(BillingService, "get_info", lambda *_, **__: subscription_info("sandbox"))
        service = _catalog()
        provider = SimpleNamespace(
            provider="langgenius/openai/openai",
            label=I18nObject(en_US="OpenAI"),
            description=I18nObject(en_US="OpenAI models"),
            icon_small=I18nObject(en_US="icon.svg"),
            icon_small_dark=I18nObject(en_US="icon-dark.svg"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
        )
        binding = SimpleNamespace(
            provider="openai",
            plugin_id="langgenius/openai",
            installation_id="installation-1",
            plugin_unique_identifier="langgenius/openai:1.2.3@checksum",
            runtime_type="local",
            source=PluginInstallationSource.Marketplace,
            version="1.2.3",
            verified=True,
        )
        state = ProviderSummaryState(
            has_custom_provider=True,
            available_credentials=[
                CredentialConfiguration(
                    credential_id="credential-1",
                    credential_name="Production",
                ),
                CredentialConfiguration(
                    credential_id="credential-2",
                    credential_name="Backup",
                ),
            ],
            has_custom_models=True,
            current_credential_id="credential-1",
            current_credential_name="Production",
            current_credential_usable=True,
            preferred_provider_type=ProviderType.CUSTOM,
        )
        call_order: list[str] = []
        manager_constructor = MagicMock(side_effect=AssertionError("summary must not construct ProviderManager"))
        monkeypatch.setattr(service.providers, "_get_provider_manager", manager_constructor)
        monkeypatch.setattr(
            BindingClient,
            "list_model_provider_bindings",
            MagicMock(side_effect=lambda *_args, **_kwargs: call_order.append("bindings") or [binding]),
        )
        monkeypatch.setattr(
            service_module.PluginService,
            "fetch_plugin_model_providers",
            MagicMock(side_effect=lambda *_args, **_kwargs: call_order.append("providers") or [provider]),
        )
        monkeypatch.setattr(
            service.queries,
            "load_provider_summary_states",
            MagicMock(return_value={provider.provider: state}),
        )
        monkeypatch.setattr(
            service_module.ext_hosting_provider.hosting_configuration,
            "provider_map",
            {provider.provider: HostingProvider(enabled=True, quotas=[TrialHostingQuota()])},
        )

        providers, plugins = service.get_provider_summary_list(tenant_id="tenant-1")

        assert len(providers) == 1
        assert providers[0].provider == provider.provider
        assert providers[0].plugin_id == "langgenius/openai"
        assert providers[0].is_configured is True
        assert providers[0].custom_configuration.available_credentials == [
            CredentialConfiguration(
                credential_id="credential-1",
                credential_name="Production",
            ),
            CredentialConfiguration(
                credential_id="credential-2",
                credential_name="Backup",
            ),
        ]
        assert providers[0].custom_configuration.has_custom_models is True
        assert providers[0].custom_configuration.current_credential_name == "Production"
        assert providers[0].custom_configuration.current_credential_usable is True
        assert providers[0].system_configuration.enabled is True
        assert plugins["langgenius/openai"].installation_id == "installation-1"
        assert plugins["langgenius/openai"].version == "1.2.3"
        assert call_order == ["bindings", "providers"]
        manager_constructor.assert_not_called()

    @pytest.mark.parametrize(("tenant_id", "has_free_quota"), [("tenant-1", False), ("tenant-2", True)])
    def test_get_provider_summary_list_only_enables_eligible_hosting(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_overrides: Callable[..., None],
        sqlite_session: Session,
        tenant_id: str,
        has_free_quota: bool,
    ) -> None:
        """Check bindings and free quota ownership without a billing round trip per provider."""
        config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
        plan_lookups: list[tuple[str, bool]] = []

        def read_subscription(*, tenant_id: str, exclude_vector_space: bool) -> billing.GetSubscriptionInfoReply:
            plan_lookups.append((tenant_id, exclude_vector_space))
            return subscription_info("sandbox")

        monkeypatch.setattr(billing, "subscription_get_subscription_info", read_subscription)
        marketplace_binding = _build_model_provider_binding(PluginInstallationSource.Marketplace)
        package_binding = _build_model_provider_binding(
            PluginInstallationSource.Package,
            installation_id="installation-package",
            plugin_id="langgenius/package",
            plugin_unique_identifier="langgenius/package:1.0.0@checksum",
        )
        unhosted_binding = _build_model_provider_binding(
            PluginInstallationSource.Marketplace,
            installation_id="installation-unhosted",
            plugin_id="langgenius/unhosted",
            plugin_unique_identifier="langgenius/unhosted:1.0.0@checksum",
        )
        remote_binding = _build_model_provider_binding(
            PluginInstallationSource.Remote,
            installation_id="installation-remote",
            plugin_id="langgenius/remote",
            plugin_unique_identifier="langgenius/remote:1.0.0@checksum",
        )
        unverified_binding = _build_model_provider_binding(
            PluginInstallationSource.Marketplace,
            installation_id="installation-unverified",
            plugin_id="langgenius/unverified",
            plugin_unique_identifier="langgenius/unverified:1.0.0@checksum",
            verified=False,
        )
        free_binding = _build_model_provider_binding(
            PluginInstallationSource.Marketplace,
            plugin_id="langgenius/free",
            plugin_unique_identifier="langgenius/free:1.0.0@checksum",
        )
        free_provider_name = f"{free_binding.plugin_id}/openai"
        sqlite_session.add(
            Provider(
                tenant_id="tenant-2",
                provider_name=free_provider_name,
                provider_type=ProviderType.SYSTEM,
                quota_type=ProviderQuotaType.FREE,
                is_valid=True,
                quota_limit=10,
                quota_used=10,
            )
        )
        sqlite_session.commit()
        bindings = [
            marketplace_binding,
            free_binding,
            package_binding,
            unhosted_binding,
            remote_binding,
            unverified_binding,
        ]
        provider_entities = [
            SimpleNamespace(
                provider=f"{binding.plugin_id}/openai",
                label=I18nObject(en_US=binding.plugin_id),
                description=None,
                icon_small=None,
                icon_small_dark=None,
                supported_model_types=[ModelType.LLM],
                configurate_methods=[],
            )
            for binding in bindings
        ]
        monkeypatch.setattr(
            service_module.ext_hosting_provider.hosting_configuration,
            "provider_map",
            {
                f"{binding.plugin_id}/openai": HostingProvider(enabled=True, quotas=[TrialHostingQuota()])
                for binding in (marketplace_binding, package_binding, remote_binding, unverified_binding)
            }
            | {free_provider_name: HostingProvider(enabled=True, quotas=[FreeHostingQuota()])},
        )
        monkeypatch.setattr(
            BindingClient,
            "list_model_provider_bindings",
            MagicMock(return_value=bindings),
        )
        monkeypatch.setattr(
            service_module.PluginService,
            "fetch_plugin_model_providers",
            MagicMock(return_value=provider_entities),
        )
        monkeypatch.setattr(service_module, "is_filtered", MagicMock(return_value=False))

        providers, _ = _catalog().get_provider_summary_list(tenant_id)

        assert plan_lookups == [(tenant_id, True)]
        assert {provider.provider: provider.system_configuration.enabled for provider in providers} == {
            free_provider_name: has_free_quota,
            "langgenius/openai/openai": True,
            "langgenius/package/openai": False,
            "langgenius/unhosted/openai": False,
            "langgenius/remote/openai": False,
            "langgenius/unverified/openai": False,
        }

    def test_model_provider_binding_without_verified_field_fails_closed(
        self,
    ) -> None:
        binding = PluginModelProviderBinding.model_validate(
            {
                "provider": "openai",
                "installation_id": "installation-1",
                "plugin_id": "langgenius/openai",
                "plugin_unique_identifier": "langgenius/openai:1.0.0@checksum",
                "runtime_type": "local",
                "source": "marketplace",
                "version": "1.0.0",
            }
        )

        assert binding.verified is False

    def test_get_provider_summary_list_returns_all_unique_provider_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = _catalog()
        llm_provider = SimpleNamespace(
            provider="langgenius/openai/openai",
            label=I18nObject(en_US="OpenAI"),
            description=None,
            icon_small=None,
            icon_small_dark=None,
            supported_model_types=[ModelType.LLM],
            configurate_methods=[],
        )
        embedding_provider = SimpleNamespace(
            provider="langgenius/embedding/embedding",
            label=I18nObject(en_US="Embedding"),
            description=None,
            icon_small=None,
            icon_small_dark=None,
            supported_model_types=[ModelType.TEXT_EMBEDDING],
            configurate_methods=[],
        )
        llm_binding = SimpleNamespace(
            provider="openai",
            plugin_id="langgenius/openai",
            installation_id="installation-openai",
            plugin_unique_identifier="langgenius/openai:1.0.0@checksum",
            runtime_type="local",
            source=PluginInstallationSource.Marketplace,
            version="1.0.0",
            verified=False,
        )
        embedding_binding = SimpleNamespace(
            provider="embedding",
            plugin_id="langgenius/embedding",
            installation_id="installation-embedding",
            plugin_unique_identifier="langgenius/embedding:1.0.0@checksum",
            runtime_type="local",
            source=PluginInstallationSource.Marketplace,
            version="1.0.0",
            verified=False,
        )
        monkeypatch.setattr(
            BindingClient,
            "list_model_provider_bindings",
            MagicMock(return_value=[llm_binding, embedding_binding]),
        )
        monkeypatch.setattr(
            service_module.PluginService,
            "fetch_plugin_model_providers",
            MagicMock(return_value=[llm_provider, llm_provider, embedding_provider]),
        )
        monkeypatch.setattr(service.queries, "load_provider_summary_states", MagicMock(return_value={}))
        monkeypatch.setattr(service_module, "is_filtered", MagicMock(return_value=False))

        providers, plugins = service.get_provider_summary_list(tenant_id="tenant-1")

        assert [provider.provider for provider in providers] == [
            "langgenius/openai/openai",
            "langgenius/embedding/embedding",
        ]
        assert providers[0].is_configured is False
        assert providers[0].custom_configuration.status.value == "no-configure"
        assert providers[0].custom_configuration.has_custom_models is False
        assert providers[0].custom_configuration.available_credentials == []
        assert set(plugins) == {"langgenius/openai", "langgenius/embedding"}

    def test_preferred_provider_fallback_uses_custom_presence_not_configuration_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.helpers.unit.config_override import apply_config_overrides

        apply_config_overrides(monkeypatch, DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY)
        state = ProviderSummaryState(has_custom_provider=True)

        preferred_provider_type = ModelCatalogService._get_preferred_provider_type(
            state,
            custom_present=True,
            prefer_hosted=False,
            system_enabled=True,
        )

        assert preferred_provider_type == ProviderType.CUSTOM

    def test_load_provider_summary_states_reads_only_lightweight_columns(
        self,
        sqlite_engine: Engine,
        sqlite_session: Session,
    ) -> None:
        canonical_provider = "langgenius/openai/openai"
        legacy_credential = ProviderCredential(
            tenant_id="tenant-1",
            provider_name="openai",
            credential_name="Legacy",
            encrypted_config="legacy-secret",
        )
        legacy_credential.id = "credential-legacy"
        current_credential = ProviderCredential(
            tenant_id="tenant-1",
            provider_name=canonical_provider,
            credential_name="Production",
            encrypted_config="production-secret",
        )
        current_credential.id = "credential-current"
        foreign_credential = ProviderCredential(
            tenant_id="tenant-2",
            provider_name=canonical_provider,
            credential_name="Foreign",
            encrypted_config="foreign-secret",
        )
        foreign_credential.id = "credential-foreign"
        sqlite_session.add_all(
            [
                legacy_credential,
                current_credential,
                foreign_credential,
                Provider(
                    tenant_id="tenant-1",
                    provider_name="openai",
                    provider_type=ProviderType.CUSTOM,
                    is_valid=True,
                    credential_id=legacy_credential.id,
                ),
                Provider(
                    tenant_id="tenant-1",
                    provider_name=canonical_provider,
                    provider_type=ProviderType.CUSTOM,
                    is_valid=True,
                    credential_id=current_credential.id,
                ),
                Provider(
                    tenant_id="tenant-2",
                    provider_name=canonical_provider,
                    provider_type=ProviderType.CUSTOM,
                    is_valid=True,
                    credential_id=foreign_credential.id,
                ),
                ProviderModel(
                    tenant_id="tenant-1",
                    provider_name="openai",
                    model_name="gpt-4o",
                    model_type=ModelType.LLM,
                    is_valid=True,
                ),
                ProviderModel(
                    tenant_id="tenant-2",
                    provider_name="langgenius/foreign/foreign",
                    model_name="foreign-model",
                    model_type=ModelType.LLM,
                    is_valid=True,
                ),
                TenantPreferredModelProvider(
                    tenant_id="tenant-1",
                    provider_name=canonical_provider,
                    preferred_provider_type=ProviderType.SYSTEM,
                ),
                TenantPreferredModelProvider(
                    tenant_id="tenant-2",
                    provider_name=canonical_provider,
                    preferred_provider_type=ProviderType.CUSTOM,
                ),
            ]
        )
        sqlite_session.commit()
        statements: list[str] = []

        def capture_statement(
            _connection,
            _cursor,
            statement: str,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            statements.append(statement)

        event.listen(sqlite_engine, "before_cursor_execute", capture_statement)
        try:
            states = _catalog().queries.load_provider_summary_states("tenant-1")
        finally:
            event.remove(sqlite_engine, "before_cursor_execute", capture_statement)

        state = states[canonical_provider]
        assert state.has_custom_provider is True
        assert state.available_credentials == [
            CredentialConfiguration(
                credential_id="credential-legacy",
                credential_name="Legacy",
            ),
            CredentialConfiguration(
                credential_id="credential-current",
                credential_name="Production",
            ),
        ]
        assert state.has_custom_models is True
        assert state.current_credential_id == "credential-current"
        assert state.current_credential_name == "Production"
        assert state.current_credential_usable is True
        assert state.preferred_provider_type == ProviderType.SYSTEM

        assert len(statements) == 4
        assert all("encrypted_config" not in statement for statement in statements)
        assert "count(" not in statements[1].lower()
        assert "provider_credentials.id" in statements[1]
        assert "provider_credentials.credential_name" in statements[1]
        assert "ORDER BY provider_credentials.created_at DESC, provider_credentials.id DESC" in statements[1]
        assert "provider_model_credentials" in statements[2]

    def test_list_models_should_pass_filters_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service, manager = _create_catalog_with_fake_manager(monkeypatch)
        filters: list[dict[str, object]] = []

        def get_models(_self: ProviderConfigurations, **kwargs: object) -> list[ModelWithProviderEntity]:
            filters.append(kwargs)
            return []

        monkeypatch.setattr(ProviderConfigurations, "get_models", get_models)
        manager.configurations = ProviderConfigurations(tenant_id="tenant-1")

        assert service.providers.list_models("tenant-1", provider=None, model_type=ModelType.LLM) == []
        assert filters == [{"provider": None, "model_type": ModelType.LLM, "only_active": False}]

    def test_get_models_by_provider_should_wrap_model_entities_with_tenant_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, manager = _create_catalog_with_fake_manager(monkeypatch)

        class _Model:
            def __init__(self, model_name: str) -> None:
                self.model_name = model_name

            def model_dump(self) -> dict[str, object]:
                return {
                    "model": self.model_name,
                    "label": {"en_US": self.model_name},
                    "model_type": ModelType.LLM,
                    "features": [],
                    "fetch_from": FetchFrom.PREDEFINED_MODEL,
                    "model_properties": {},
                    "deprecated": False,
                    "status": ModelStatus.ACTIVE,
                    "load_balancing_enabled": False,
                    "has_invalid_load_balancing_configs": False,
                    "provider": {
                        "provider": "openai",
                        "label": {"en_US": "OpenAI"},
                        "icon_small": None,
                        "icon_small_dark": None,
                        "supported_model_types": [ModelType.LLM],
                    },
                }

        provider_configurations = SimpleNamespace(
            get_models=MagicMock(return_value=[_Model("gpt-4o"), _Model("gpt-4o-mini")])
        )
        manager.configurations = provider_configurations

        result = service.models.by_provider(tenant_id="tenant-1", provider="openai")

        assert len(result) == 2
        assert result[0].model == "gpt-4o"
        assert result[1].provider.provider == "openai"
        provider_configurations.get_models.assert_called_once_with(
            provider="openai", model_type=None, only_active=False
        )

    def test_get_models_by_model_type_should_group_active_non_deprecated_models(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, manager = _create_catalog_with_fake_manager(monkeypatch)
        openai_provider = SimpleNamespace(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            icon_small=None,
            icon_small_dark=None,
        )
        anthropic_provider = SimpleNamespace(
            provider="anthropic",
            label=I18nObject(en_US="Anthropic"),
            icon_small=None,
            icon_small_dark=None,
        )
        models = [
            SimpleNamespace(
                provider=openai_provider,
                model="gpt-4o",
                label=I18nObject(en_US="GPT-4o"),
                model_type=ModelType.LLM,
                features=[],
                fetch_from=FetchFrom.PREDEFINED_MODEL,
                model_properties={},
                status=ModelStatus.ACTIVE,
                load_balancing_enabled=False,
                deprecated=False,
            ),
            SimpleNamespace(
                provider=openai_provider,
                model="old-openai",
                label=I18nObject(en_US="Old OpenAI"),
                model_type=ModelType.LLM,
                features=[],
                fetch_from=FetchFrom.PREDEFINED_MODEL,
                model_properties={},
                status=ModelStatus.ACTIVE,
                load_balancing_enabled=False,
                deprecated=True,
            ),
            SimpleNamespace(
                provider=anthropic_provider,
                model="old-anthropic",
                label=I18nObject(en_US="Old Anthropic"),
                model_type=ModelType.LLM,
                features=[],
                fetch_from=FetchFrom.PREDEFINED_MODEL,
                model_properties={},
                status=ModelStatus.ACTIVE,
                load_balancing_enabled=False,
                deprecated=True,
            ),
        ]
        provider_configurations = SimpleNamespace(get_models=MagicMock(return_value=models))
        manager.configurations = provider_configurations

        result = service.models.by_type(tenant_id="tenant-1", model_type=ModelType.LLM)

        provider_configurations.get_models.assert_called_once_with(
            provider=None, model_type=ModelType.LLM, only_active=True
        )
        assert len(result) == 1
        assert result[0].provider == "openai"
        assert len(result[0].models) == 1
        assert result[0].models[0].model == "gpt-4o"

    @pytest.mark.parametrize(
        ("credentials", "schema", "expected_count"),
        [
            (None, None, 0),
            ({"api_key": "x"}, None, 0),
            (
                {"api_key": "x"},
                SimpleNamespace(
                    parameter_rules=[
                        ParameterRule(
                            name="temperature",
                            label=I18nObject(en_US="Temperature"),
                            type=ParameterType.FLOAT,
                        )
                    ]
                ),
                1,
            ),
        ],
    )
    def test_get_model_parameter_rules_should_handle_missing_credentials_and_schema(
        self,
        credentials: dict[str, object] | None,
        schema: object,
        expected_count: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = build_catalog_providers(build_remote_model_cache(redis_client))
        provider_configuration = MagicMock()
        provider_configuration.get_current_credentials.return_value = credentials
        provider_configuration.get_model_schema.return_value = schema
        monkeypatch.setattr(
            service,
            "_get_provider_configuration",
            MagicMock(return_value=provider_configuration),
        )

        result = service.get_model_parameter_rules(tenant_id="tenant-1", provider="openai", model="gpt-4o")

        assert len(result) == expected_count
        provider_configuration.get_current_credentials.assert_called_once_with(
            model_type=ModelType.LLM,
            model="gpt-4o",
        )
        if credentials:
            provider_configuration.get_model_schema.assert_called_once_with(
                model_type=ModelType.LLM,
                model="gpt-4o",
                credentials=credentials,
            )
        else:
            provider_configuration.get_model_schema.assert_not_called()

    def test_default_model_releases_connection_before_provider_lookup(
        self, sqlite_session: Session, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sqlite_session.add(
            TenantDefaultModel(
                tenant_id="tenant-1", model_type=ModelType.LLM, provider_name="openai", model_name="gpt-4o"
            )
        )
        sqlite_session.commit()
        service = _catalog()

        class Factory:
            def get_provider_schema(self, provider: str) -> ProviderEntity:
                assert provider == "openai"
                assert isinstance(sqlite_engine.pool, QueuePool)
                assert sqlite_engine.pool.checkedout() == 0
                return ProviderEntity(
                    provider="openai",
                    label=I18nObject(en_US="OpenAI"),
                    supported_model_types=[ModelType.LLM],
                    configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
                )

        monkeypatch.setattr(service_module, "create_plugin_model_provider_factory", lambda **_kwargs: Factory())
        result = service.get_default_model_of_model_type("tenant-1", "llm")
        assert result is not None
        assert (result.model, result.provider.label.en_us) == ("gpt-4o", "OpenAI")

    def test_unset_default_skips_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _catalog()
        monkeypatch.setattr(service.providers, "provider_metadata", lambda *_: pytest.fail("unexpected lookup"))
        assert service.get_default_model_of_model_type("tenant-1", "llm") is None

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("Invalid provider: langgenius/openai/openai"),
            RuntimeError("Plugin daemon unavailable"),
        ],
    )
    def test_get_default_model_of_model_type_should_preserve_saved_configuration_on_provider_failure(
        self,
        sqlite_session: Session,
        error: Exception,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved_model = TenantDefaultModel(
            tenant_id="tenant-1",
            model_type=ModelType.LLM,
            provider_name="langgenius/openai/openai",
            model_name="gpt-4o",
        )
        sqlite_session.add(saved_model)
        sqlite_session.commit()
        service = _catalog()
        monkeypatch.setattr(service.providers, "provider_metadata", MagicMock(side_effect=error))

        result = service.get_default_model_of_model_type(tenant_id="tenant-1", model_type=ModelType.LLM)

        assert result is not None
        assert result.model == "gpt-4o"
        assert result.model_type == ModelType.LLM
        assert result.provider.provider == "langgenius/openai/openai"
        assert result.provider.tenant_id == "tenant-1"
        assert result.provider.label.en_us == "langgenius/openai/openai"
        assert result.provider.label.zh_hans == "langgenius/openai/openai"
        assert result.provider.icon_small is None
        assert result.provider.supported_model_types == []
        assert result.model_dump(mode="json")["model_type"] == "llm"
        sqlite_session.refresh(saved_model)
        assert saved_model.model_name == "gpt-4o"
        assert saved_model.provider_name == "langgenius/openai/openai"

    @pytest.mark.parametrize(
        ("tenant_id", "model_type"),
        [("other-tenant", ModelType.LLM), ("tenant-1", ModelType.TEXT_EMBEDDING)],
    )
    def test_get_default_model_of_model_type_should_not_fall_back_to_another_tenant_or_model_type(
        self,
        sqlite_session: Session,
        tenant_id: str,
        model_type: ModelType,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sqlite_session.add(
            TenantDefaultModel(
                tenant_id=tenant_id,
                model_type=model_type,
                provider_name="langgenius/openai/openai",
                model_name="configured-model",
            )
        )
        sqlite_session.commit()
        service = _catalog()
        monkeypatch.setattr(service.providers, "provider_metadata", lambda *_: pytest.fail("unexpected lookup"))

        result = service.get_default_model_of_model_type(tenant_id="tenant-1", model_type=ModelType.LLM)

        assert result is None

    def test_get_model_provider_icon_should_fetch_icon_bytes_from_factory(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = build_catalog_providers(build_remote_model_cache(redis_client))
        factory_instance = MagicMock()
        factory_instance.get_provider_icon.return_value = (
            b"icon-bytes",
            "image/png",
        )
        factory_constructor = MagicMock(return_value=factory_instance)
        monkeypatch.setattr(
            service_module,
            "create_plugin_model_provider_factory",
            factory_constructor,
        )

        result = service.get_model_provider_icon(
            tenant_id="tenant-1",
            provider="openai",
            icon_type="icon_small",
            lang="en_US",
        )

        factory_constructor.assert_called_once_with(tenant_id="tenant-1")
        factory_instance.get_provider_icon.assert_called_once_with("openai", "icon_small", "en_US")
        assert result == (b"icon-bytes", "image/png")


class _FakeConfigurations:
    def __init__(self, provider_configuration: types.SimpleNamespace) -> None:
        self._provider_configuration = provider_configuration

    def values(self) -> list[types.SimpleNamespace]:
        return [self._provider_configuration]


class TestModelProviderServiceSanitizationCases:
    @staticmethod
    @pytest.fixture
    def service_with_fake_configurations(
        monkeypatch: pytest.MonkeyPatch,
    ) -> PluginCatalog:
        # Build a fake provider schema with minimal fields used by ProviderResponse
        fake_provider = types.SimpleNamespace(
            provider="langgenius/openai_api_compatible/openai_api_compatible",
            label=I18nObject(en_US="OpenAI API Compatible", zh_Hans="OpenAI API Compatible"),
            description=None,
            icon_small=None,
            icon_small_dark=None,
            background=None,
            help=None,
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.CUSTOMIZABLE_MODEL],
            provider_credential_schema=None,
            model_credential_schema=None,
        )

        # Include decrypted credentials to simulate the leak source
        custom_model = CustomModelConfiguration(
            model="gpt-4o-mini",
            model_type=ModelType.LLM,
            credentials={"api_key": "sk-plain-text", "endpoint": "https://example.com"},
            current_credential_id="cred-1",
            current_credential_name="API KEY 1",
            available_model_credentials=[],
            unadded_to_model_list=False,
        )

        fake_custom_provider = types.SimpleNamespace(
            current_credential_id="cred-1",
            current_credential_name="API KEY 1",
            available_credentials=[CredentialConfiguration(credential_id="cred-1", credential_name="API KEY 1")],
        )

        fake_custom_configuration = types.SimpleNamespace(
            provider=fake_custom_provider, models=[custom_model], can_added_models=[]
        )

        fake_system_configuration = types.SimpleNamespace(
            enabled=False, current_quota_type=None, quota_configurations=[]
        )

        fake_provider_configuration = types.SimpleNamespace(
            provider=fake_provider,
            preferred_provider_type=ProviderType.CUSTOM,
            custom_configuration=fake_custom_configuration,
            system_configuration=fake_system_configuration,
            is_custom_configuration_available=lambda: True,
        )

        class _FakeProviderManager:
            def get_configurations(self, _tenant_id: str) -> _FakeConfigurations:
                return _FakeConfigurations(fake_provider_configuration)

        svc = build_catalog_providers(build_remote_model_cache(redis_client))
        monkeypatch.setattr(svc, "_get_provider_manager", lambda _tenant_id: _FakeProviderManager())
        return svc

    @staticmethod
    def test_get_provider_list_strips_credentials(
        service_with_fake_configurations: PluginCatalog,
    ) -> None:
        providers = service_with_fake_configurations.get_provider_list(tenant_id="tenant-1", model_type=None)

        assert len(providers) == 1
        custom_models = providers[0].custom_configuration.custom_models

        assert custom_models is not None
        assert len(custom_models) == 1
        # The sanitizer should drop credentials in list response
        assert custom_models[0].credentials is None
