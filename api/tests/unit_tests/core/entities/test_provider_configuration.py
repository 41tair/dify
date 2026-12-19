from __future__ import annotations

from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy.orm import Session

from core.db.session_factory import get_session_maker
from core.entities.provider_configuration import ProviderConfiguration
from core.entities.provider_configuration import (
    SystemConfigurationStatus as _provider_configuration_SystemConfigurationStatus,
)
from core.plugin.impl.model_runtime_factory import PluginModelAssembly, create_model_type_instance
from enums.provider import ProviderQuotaType
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    CredentialFormSchema,
    FormType,
    ProviderEntity,
)
from graphon.model_runtime.model_providers.base.large_language_model import LargeLanguageModel
from models.provider import (
    Provider,
    ProviderCredential,
    ProviderType,
)
from repositories.model_provider.configuration import ProviderSettingsRepository
from runtime_contracts.provider_entities import (
    CredentialConfiguration,
    CustomConfiguration,
    CustomModelConfiguration,
    CustomProviderConfiguration,
    ModelSettings,
    QuotaConfiguration,
    QuotaUnit,
    RestrictModel,
    SystemConfiguration,
)
from runtime_contracts.provider_entities import (
    SystemConfigurationStatus as _entities_provider_configuration_SystemConfigurationStatus,
)
from tests.helpers.unit.model_catalog import (
    build_ai_model as _build_ai_model,
)
from tests.helpers.unit.model_catalog import (
    build_provider_configuration as _build_provider_configuration,
)


class TestEntitiesProviderConfigurationCases:
    @staticmethod
    def test_get_current_credentials_custom_provider_checks_current_credential() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"},
            current_credential_id="credential-1",
            current_credential_name="Primary",
            available_credentials=[],
        )

        with patch("core.helper.credential_utils.check_credential_policy_compliance") as mock_check:
            credentials = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")

        assert credentials == {"api_key": "provider-key"}
        assert mock_check.call_count == 1
        assert mock_check.call_args.kwargs["credential_id"] == "credential-1"
        assert mock_check.call_args.kwargs["provider"] == "openai"

    @staticmethod
    def test_get_current_credentials_custom_provider_checks_all_available_credentials() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"},
            available_credentials=[
                CredentialConfiguration(credential_id="cred-1", credential_name="First"),
                CredentialConfiguration(credential_id="cred-2", credential_name="Second"),
            ],
        )

        with patch("core.helper.credential_utils.check_credential_policy_compliance") as mock_check:
            credentials = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")

        assert credentials == {"api_key": "provider-key"}
        assert [c.kwargs["credential_id"] for c in mock_check.call_args_list] == ["cred-1", "cred-2"]
        assert all(c.kwargs["provider"] == "openai" for c in mock_check.call_args_list)

    @staticmethod
    def test_get_current_credentials_checks_the_policy_of_a_credential_once_per_configuration() -> None:
        def configuration_with_current_credential() -> ProviderConfiguration:
            configuration = _build_provider_configuration()
            configuration.using_provider_type = ProviderType.CUSTOM
            configuration.custom_configuration.provider = CustomProviderConfiguration(
                credentials={"api_key": "provider-key"},
                current_credential_id="credential-1",
                current_credential_name="Primary",
                available_credentials=[],
            )
            return configuration

        configuration = configuration_with_current_credential()
        with patch("core.helper.credential_utils.check_credential_policy_compliance") as mock_check:
            first = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
            second = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
            # Another configuration is another request's snapshot and checks for itself.
            configuration_with_current_credential().get_current_credentials(ModelType.LLM, "gpt-4o")

        assert first == second == {"api_key": "provider-key"}
        assert [c.kwargs["credential_id"] for c in mock_check.call_args_list] == ["credential-1", "credential-1"]

    @staticmethod
    def test_get_current_credentials_checks_each_available_credential_once_per_configuration() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"},
            available_credentials=[
                CredentialConfiguration(credential_id="cred-1", credential_name="First"),
                CredentialConfiguration(credential_id="cred-2", credential_name="Second"),
            ],
        )

        with patch("core.helper.credential_utils.check_credential_policy_compliance") as mock_check:
            configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
            configuration.get_current_credentials(ModelType.LLM, "gpt-4o")

        assert [c.kwargs["credential_id"] for c in mock_check.call_args_list] == ["cred-1", "cred-2"]

    @staticmethod
    def test_get_current_credentials_checks_a_credential_again_after_its_policy_check_failed() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"},
            current_credential_id="credential-1",
            current_credential_name="Primary",
            available_credentials=[],
        )

        with patch(
            "core.helper.credential_utils.check_credential_policy_compliance",
            side_effect=[ValueError("not allowed"), None],
        ) as mock_check:
            with pytest.raises(ValueError, match="not allowed"):
                configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
            credentials = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
            configuration.get_current_credentials(ModelType.LLM, "gpt-4o")

        assert credentials == {"api_key": "provider-key"}
        assert mock_check.call_count == 2

    @staticmethod
    def test_get_system_configuration_status_returns_none_when_current_quota_missing() -> None:
        configuration = _build_provider_configuration()
        configuration.system_configuration.current_quota_type = ProviderQuotaType.FREE

        status = configuration.get_system_configuration_status()
        assert status is None

    @staticmethod
    def test_get_model_type_instance_and_schema_delegate_to_factory() -> None:
        configuration = _build_provider_configuration()
        assembly = PluginModelAssembly(tenant_id="tenant-1")
        schema = _build_ai_model("gpt-4o")

        with (
            patch(
                "core.entities.provider_configuration.create_plugin_model_assembly", return_value=assembly
            ) as builder,
            patch(
                "core.entities.provider_configuration.create_model_type_instance", wraps=create_model_type_instance
            ) as model_builder,
            patch.object(assembly.model_runtime, "get_model_schema", return_value=schema) as get_schema,
        ):
            model_type_instance = configuration.get_model_type_instance(ModelType.LLM)
            model_schema = configuration.get_model_schema(ModelType.LLM, "gpt-4o", {"api_key": "x"})

        assert isinstance(model_type_instance, LargeLanguageModel)
        assert model_schema is schema
        assert builder.call_count == 2
        model_builder.assert_called_once_with(
            runtime=assembly.model_runtime,
            provider_schema=configuration.provider,
            model_type=ModelType.LLM,
        )
        get_schema.assert_called_once_with(
            provider="openai", model_type=ModelType.LLM, model="gpt-4o", credentials={"api_key": "x"}
        )

    @staticmethod
    def test_get_model_type_instance_and_schema_reuse_bound_runtime_factory() -> None:
        configuration = _build_provider_configuration()
        bound_runtime = PluginModelAssembly(tenant_id="tenant-1").model_runtime
        schema = _build_ai_model("gpt-4o")
        configuration.bind_model_runtime(bound_runtime)

        with (
            patch("core.entities.provider_configuration.ModelProviderFactory") as factory_cls,
            patch("core.entities.provider_configuration.create_plugin_model_assembly") as assembly_builder,
            patch(
                "core.entities.provider_configuration.create_model_type_instance", wraps=create_model_type_instance
            ) as model_builder,
            patch.object(bound_runtime, "get_model_schema", return_value=schema) as get_schema,
        ):
            model_type_instance = configuration.get_model_type_instance(ModelType.LLM)
            model_schema = configuration.get_model_schema(ModelType.LLM, "gpt-4o", {"api_key": "x"})

        assert isinstance(model_type_instance, LargeLanguageModel)
        assert model_schema is schema
        factory_cls.assert_not_called()
        assembly_builder.assert_not_called()
        model_builder.assert_called_once_with(
            runtime=bound_runtime,
            provider_schema=configuration.provider,
            model_type=ModelType.LLM,
        )
        get_schema.assert_called_once_with(
            provider="openai", model_type=ModelType.LLM, model="gpt-4o", credentials={"api_key": "x"}
        )

    @staticmethod
    def test_get_provider_model_returns_none_when_model_not_found() -> None:
        configuration = _build_provider_configuration()
        configuration.provider.models = [_build_ai_model("other-model")]
        selected = configuration.get_provider_model(ModelType.LLM, "gpt-4o")
        assert selected is None

    @staticmethod
    def test_validator_adds_predefined_model_for_customizable_provider_with_restrictions() -> None:
        provider = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI"),
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.CUSTOMIZABLE_MODEL],
        )
        system_configuration = SystemConfiguration(
            enabled=True,
            credentials={"api_key": "test-key"},
            current_quota_type=ProviderQuotaType.TRIAL,
            quota_configurations=[
                QuotaConfiguration(
                    quota_type=ProviderQuotaType.TRIAL,
                    quota_unit=QuotaUnit.TOKENS,
                    quota_limit=100,
                    quota_used=0,
                    is_valid=True,
                    restrict_models=[
                        RestrictModel(model="restricted", base_model_name="base-model", model_type=ModelType.LLM)
                    ],
                )
            ],
        )
        with patch("core.entities.provider_configuration.original_provider_configurate_methods", dict[str, object]()):
            configuration = ProviderConfiguration(
                tenant_id="tenant-1",
                provider=provider,
                preferred_provider_type=ProviderType.SYSTEM,
                using_provider_type=ProviderType.SYSTEM,
                system_configuration=system_configuration,
                custom_configuration=CustomConfiguration(provider=None, models=[]),
                model_settings=[],
            )

        assert ConfigurateMethod.PREDEFINED_MODEL in configuration.provider.configurate_methods

    @staticmethod
    def test_get_current_credentials_system_handles_disable_and_restricted_base_model() -> None:
        configuration = _build_provider_configuration()
        configuration.model_settings = [
            ModelSettings(model="gpt-4o", model_type=ModelType.LLM, enabled=False, load_balancing_configs=[])
        ]

        with pytest.raises(ValueError, match="Model gpt-4o is disabled"):
            configuration.get_current_credentials(ModelType.LLM, "gpt-4o")

        configuration.model_settings = []
        configuration.system_configuration.quota_configurations[0].restrict_models = [
            RestrictModel(model="gpt-4o", base_model_name="base-model", model_type=ModelType.LLM)
        ]
        credentials = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
        assert credentials is not None
        assert credentials["base_model_name"] == "base-model"

    @staticmethod
    def test_get_current_credentials_prefers_model_specific_custom_credentials() -> None:
        configuration = _build_provider_configuration()
        configuration.using_provider_type = ProviderType.CUSTOM
        configuration.custom_configuration.models = [
            CustomModelConfiguration(
                model="gpt-4o",
                model_type=ModelType.LLM,
                credentials={"api_key": "model-key"},
            )
        ]
        configuration.custom_configuration.provider = CustomProviderConfiguration(
            credentials={"api_key": "provider-key"}
        )

        credentials = configuration.get_current_credentials(ModelType.LLM, "gpt-4o")
        assert credentials == {"api_key": "model-key"}

    @staticmethod
    def test_get_system_configuration_status_falsey_quota_returns_unsupported() -> None:
        class _FalseyQuota:
            quota_type = ProviderQuotaType.TRIAL
            is_valid = True

            def __bool__(self) -> bool:
                return False

        configuration = _build_provider_configuration()
        configuration.system_configuration.quota_configurations = [_FalseyQuota()]  # type: ignore[list-item]
        assert (
            configuration.get_system_configuration_status()
            == _entities_provider_configuration_SystemConfigurationStatus.UNSUPPORTED
        )


class TestProviderConfigurationCases:
    @staticmethod
    @pytest.fixture
    def mock_provider_entity() -> ProviderEntity:
        """Mock provider entity with basic configuration"""
        provider_entity = ProviderEntity(
            provider="openai",
            label=I18nObject(en_US="OpenAI", zh_Hans="OpenAI"),
            description=I18nObject(en_US="OpenAI provider", zh_Hans="OpenAI 提供商"),
            icon_small=I18nObject(en_US="icon.png", zh_Hans="icon.png"),
            background="background.png",
            help=None,
            supported_model_types=[ModelType.LLM],
            configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
            provider_credential_schema=None,
            model_credential_schema=None,
        )

        return provider_entity

    @staticmethod
    @pytest.fixture
    def mock_system_configuration() -> SystemConfiguration:
        """Mock system configuration"""
        quota_config = QuotaConfiguration(
            quota_type=ProviderQuotaType.TRIAL,
            quota_unit=QuotaUnit.TOKENS,
            quota_limit=1000,
            quota_used=0,
            is_valid=True,
            restrict_models=[RestrictModel(model="gpt-4", reason="Experimental", model_type=ModelType.LLM)],
        )

        system_config = SystemConfiguration(
            enabled=True,
            credentials={"openai_api_key": "test_key"},
            quota_configurations=[quota_config],
            current_quota_type=ProviderQuotaType.TRIAL,
        )

        return system_config

    @staticmethod
    @pytest.fixture
    def mock_custom_configuration() -> CustomConfiguration:
        """Mock custom configuration"""
        custom_config = CustomConfiguration(provider=None, models=[])
        return custom_config

    @staticmethod
    @pytest.fixture
    def provider_configuration(
        mock_provider_entity: ProviderEntity,
        mock_system_configuration: SystemConfiguration,
        mock_custom_configuration: CustomConfiguration,
    ) -> ProviderConfiguration:
        """Create a test provider configuration instance"""
        with patch(
            "core.entities.provider_configuration.original_provider_configurate_methods",
            dict[str, list[ConfigurateMethod]](),
        ):
            return ProviderConfiguration(
                tenant_id="test_tenant",
                provider=mock_provider_entity,
                preferred_provider_type=ProviderType.SYSTEM,
                using_provider_type=ProviderType.SYSTEM,
                system_configuration=mock_system_configuration,
                custom_configuration=mock_custom_configuration,
                model_settings=[],
            )

    class TestProviderConfiguration:
        """Test cases for ProviderConfiguration class"""

        def test_get_current_credentials_system_provider_success(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test successfully getting credentials from system provider"""
            # Arrange
            provider_configuration.using_provider_type = ProviderType.SYSTEM

            # Act
            credentials = provider_configuration.get_current_credentials(ModelType.LLM, "gpt-4")

            # Assert
            assert credentials == {"openai_api_key": "test_key"}

        def test_get_current_credentials_model_disabled(self, provider_configuration: ProviderConfiguration) -> None:
            """Test getting credentials when model is disabled"""
            # Arrange
            model_setting = ModelSettings(
                model="gpt-4",
                model_type=ModelType.LLM,
                enabled=False,
                load_balancing_configs=[],
                has_invalid_load_balancing_configs=False,
            )
            provider_configuration.model_settings = [model_setting]

            # Act & Assert
            with pytest.raises(ValueError, match="Model gpt-4 is disabled"):
                provider_configuration.get_current_credentials(ModelType.LLM, "gpt-4")

        def test_get_current_credentials_custom_provider_with_models(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test getting credentials from custom provider with model configurations"""
            # Arrange
            provider_configuration.using_provider_type = ProviderType.CUSTOM

            mock_model_config = Mock()
            mock_model_config.model_type = ModelType.LLM
            mock_model_config.model = "gpt-4"
            mock_model_config.credentials = {"openai_api_key": "custom_key"}
            provider_configuration.custom_configuration.models = [mock_model_config]

            # Act
            credentials = provider_configuration.get_current_credentials(ModelType.LLM, "gpt-4")

            # Assert
            assert credentials == {"openai_api_key": "custom_key"}

        def test_get_system_configuration_status_active(self, provider_configuration: ProviderConfiguration) -> None:
            """Test getting active system configuration status"""
            # Arrange
            provider_configuration.system_configuration.enabled = True

            # Act
            status = provider_configuration.get_system_configuration_status()

            # Assert
            assert status == _provider_configuration_SystemConfigurationStatus.ACTIVE

        def test_get_system_configuration_status_unsupported(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test getting unsupported system configuration status"""
            # Arrange
            provider_configuration.system_configuration.enabled = False

            # Act
            status = provider_configuration.get_system_configuration_status()

            # Assert
            assert status == _provider_configuration_SystemConfigurationStatus.UNSUPPORTED

        def test_get_system_configuration_status_quota_exceeded(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test getting quota exceeded system configuration status"""
            # Arrange
            provider_configuration.system_configuration.enabled = True
            quota_config = provider_configuration.system_configuration.quota_configurations[0]
            quota_config.is_valid = False

            # Act
            status = provider_configuration.get_system_configuration_status()

            # Assert
            assert status == _provider_configuration_SystemConfigurationStatus.QUOTA_EXCEEDED

        def test_is_custom_configuration_available_with_provider(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test custom configuration availability with provider credentials"""
            # Arrange
            mock_provider = Mock()
            mock_provider.available_credentials = ["openai_api_key"]
            provider_configuration.custom_configuration.provider = mock_provider
            provider_configuration.custom_configuration.models = []

            # Act
            result = provider_configuration.is_custom_configuration_available()

            # Assert
            assert result is True

        def test_is_custom_configuration_available_with_models(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test custom configuration availability with model configurations"""
            # Arrange
            provider_configuration.custom_configuration.provider = None
            provider_configuration.custom_configuration.models = [Mock()]

            # Act
            result = provider_configuration.is_custom_configuration_available()

            # Assert
            assert result is True

        def test_is_custom_configuration_available_false(self, provider_configuration: ProviderConfiguration) -> None:
            """Test custom configuration not available"""
            # Arrange
            provider_configuration.custom_configuration.provider = None
            provider_configuration.custom_configuration.models = []

            # Act
            result = provider_configuration.is_custom_configuration_available()

            # Assert
            assert result is False

        @pytest.mark.parametrize("sqlite_session", [(Provider,)], indirect=True)
        def test_get_provider_record_found(
            self, provider_configuration: ProviderConfiguration, sqlite_session: Session
        ) -> None:
            """Test getting provider record successfully"""
            provider = Provider(tenant_id="test_tenant", provider_name="openai")
            sqlite_session.add(provider)
            sqlite_session.commit()

            result = ProviderSettingsRepository(provider_configuration, get_session_maker())._get_provider_record(
                sqlite_session
            )

            assert result is provider

        @pytest.mark.parametrize("sqlite_session", [(Provider,)], indirect=True)
        def test_get_provider_record_not_found(
            self, provider_configuration: ProviderConfiguration, sqlite_session: Session
        ) -> None:
            """Test getting provider record when not found"""
            sqlite_session.add(Provider(tenant_id="other_tenant", provider_name="openai"))
            sqlite_session.commit()

            result = ProviderSettingsRepository(provider_configuration, get_session_maker())._get_provider_record(
                sqlite_session
            )

            assert result is None

        def test_init_with_customizable_model_only(
            self,
            mock_provider_entity: ProviderEntity,
            mock_system_configuration: SystemConfiguration,
            mock_custom_configuration: CustomConfiguration,
        ) -> None:
            """Test initialization with customizable model only configuration"""
            # Arrange
            mock_provider_entity.configurate_methods = [ConfigurateMethod.CUSTOMIZABLE_MODEL]

            # Act
            with patch(
                "core.entities.provider_configuration.original_provider_configurate_methods",
                dict[str, list[ConfigurateMethod]](),
            ):
                config = ProviderConfiguration(
                    tenant_id="test_tenant",
                    provider=mock_provider_entity,
                    preferred_provider_type=ProviderType.SYSTEM,
                    using_provider_type=ProviderType.SYSTEM,
                    system_configuration=mock_system_configuration,
                    custom_configuration=mock_custom_configuration,
                    model_settings=[],
                )

            # Assert
            assert ConfigurateMethod.PREDEFINED_MODEL in config.provider.configurate_methods
            assert config.provider is not mock_provider_entity
            assert mock_provider_entity.configurate_methods == [ConfigurateMethod.CUSTOMIZABLE_MODEL]

        def test_get_current_credentials_with_restricted_models(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test getting credentials with model restrictions"""
            # Arrange
            provider_configuration.using_provider_type = ProviderType.SYSTEM

            # Act
            credentials = provider_configuration.get_current_credentials(ModelType.LLM, "gpt-3.5-turbo")

            # Assert
            assert credentials is not None
            assert "openai_api_key" in credentials

        @pytest.mark.parametrize("sqlite_session", [(Provider, ProviderCredential)], indirect=True)
        def test_get_specific_provider_credential_success(
            self,
            provider_configuration: ProviderConfiguration,
            sqlite_session: Session,
        ) -> None:
            """Test getting specific provider credential successfully"""
            credential_id = "test_credential_id"
            credential = ProviderCredential(
                tenant_id="test_tenant",
                provider_name="openai",
                credential_name="primary",
                encrypted_config='{"openai_api_key": "encrypted_key"}',
            )
            credential.id = credential_id
            sqlite_session.add_all((Provider(tenant_id="test_tenant", provider_name="openai"), credential))
            sqlite_session.commit()

            result = ProviderSettingsRepository(
                provider_configuration, get_session_maker()
            )._get_specific_provider_credential(credential_id)

            assert result == {"openai_api_key": "encrypted_key"}

        @pytest.mark.parametrize("sqlite_session", [(Provider, ProviderCredential)], indirect=True)
        def test_get_specific_provider_credential_with_mixed_provider_names(
            self,
            provider_configuration: ProviderConfiguration,
            sqlite_session: Session,
        ) -> None:
            provider_configuration.provider.provider = "langgenius/deepseek/deepseek"
            credential = ProviderCredential(
                tenant_id="test_tenant",
                provider_name="langgenius/deepseek/deepseek",
                credential_name="primary",
                encrypted_config='{"api_key": "encrypted_key"}',
            )
            sqlite_session.add_all((Provider(tenant_id="test_tenant", provider_name="deepseek"), credential))
            sqlite_session.commit()

            result = ProviderSettingsRepository(
                provider_configuration, get_session_maker()
            )._get_specific_provider_credential(credential.id)

            assert result == {"api_key": "encrypted_key"}

        @pytest.mark.parametrize("sqlite_session", [(Provider, ProviderCredential)], indirect=True)
        def test_get_specific_provider_credential_not_found(
            self,
            provider_configuration: ProviderConfiguration,
            sqlite_session: Session,
        ) -> None:
            """Test getting specific provider credential when not found"""
            credential_id = "nonexistent_credential_id"
            sqlite_session.add(Provider(tenant_id="other_tenant", provider_name="openai"))
            sqlite_session.commit()

            with pytest.raises(ValueError, match=credential_id):
                ProviderSettingsRepository(
                    provider_configuration, get_session_maker()
                )._get_specific_provider_credential(credential_id)

        @patch("repositories.model_provider.configuration.encrypter")
        def test_obfuscated_credentials_with_secret_variables(
            self, mock_encrypter: MagicMock, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test obfuscating credentials with secret variables"""
            # Arrange
            credentials = {
                "api_key": "sk-1234567890abcdef",
                "model_name": "gpt-4",
                "secret_token": "secret_value_123",
                "temperature": "0.7",
            }

            credential_form_schemas = [
                CredentialFormSchema(
                    variable="api_key",
                    label=I18nObject(en_US="API Key", zh_Hans="API 密钥"),
                    type=FormType.SECRET_INPUT,
                    required=True,
                ),
                CredentialFormSchema(
                    variable="model_name",
                    label=I18nObject(en_US="Model Name", zh_Hans="模型名称"),
                    type=FormType.TEXT_INPUT,
                    required=True,
                ),
                CredentialFormSchema(
                    variable="secret_token",
                    label=I18nObject(en_US="Secret Token", zh_Hans="密钥令牌"),
                    type=FormType.SECRET_INPUT,
                    required=False,
                ),
                CredentialFormSchema(
                    variable="temperature",
                    label=I18nObject(en_US="Temperature", zh_Hans="温度"),
                    type=FormType.TEXT_INPUT,
                    required=True,
                ),
            ]

            mock_encrypter.obfuscated_token.side_effect = lambda x: f"***{x[-4:]}"

            # Act
            obfuscated = ProviderSettingsRepository(provider_configuration, get_session_maker()).obfuscated_credentials(
                credentials, credential_form_schemas
            )

            # Assert
            assert obfuscated["api_key"] == "***cdef"
            assert obfuscated["model_name"] == "gpt-4"  # Not obfuscated
            assert obfuscated["secret_token"] == "***_123"
            assert obfuscated["temperature"] == "0.7"  # Not obfuscated

            # Verify encrypter was called for secret fields only
            assert mock_encrypter.obfuscated_token.call_count == 2
            mock_encrypter.obfuscated_token.assert_any_call("sk-1234567890abcdef")
            mock_encrypter.obfuscated_token.assert_any_call("secret_value_123")

        def test_obfuscated_credentials_no_secret_variables(
            self, provider_configuration: ProviderConfiguration
        ) -> None:
            """Test obfuscating credentials when no secret variables exist"""
            # Arrange
            credentials = {
                "model_name": "gpt-4",
                "temperature": "0.7",
                "max_tokens": "1000",
            }

            credential_form_schemas = [
                CredentialFormSchema(
                    variable="model_name",
                    label=I18nObject(en_US="Model Name", zh_Hans="模型名称"),
                    type=FormType.TEXT_INPUT,
                    required=True,
                ),
                CredentialFormSchema(
                    variable="temperature",
                    label=I18nObject(en_US="Temperature", zh_Hans="温度"),
                    type=FormType.TEXT_INPUT,
                    required=True,
                ),
                CredentialFormSchema(
                    variable="max_tokens",
                    label=I18nObject(en_US="Max Tokens", zh_Hans="最大令牌数"),
                    type=FormType.TEXT_INPUT,
                    required=True,
                ),
            ]

            # Act
            obfuscated = ProviderSettingsRepository(provider_configuration, get_session_maker()).obfuscated_credentials(
                credentials, credential_form_schemas
            )

            # Assert
            assert obfuscated == credentials  # No changes expected

        def test_obfuscated_credentials_empty_credentials(self, provider_configuration: ProviderConfiguration) -> None:
            """Test obfuscating empty credentials"""
            # Arrange
            credentials = {}
            credential_form_schemas = []

            # Act
            obfuscated = ProviderSettingsRepository(provider_configuration, get_session_maker()).obfuscated_credentials(
                credentials, credential_form_schemas
            )

            # Assert
            assert obfuscated == {}
