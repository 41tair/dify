"""Provider-configuration behavior with persisted SQLite credential records."""

from __future__ import annotations

import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session

from constants import HIDDEN_VALUE
from core.helper.model_provider_cache import ProviderCredentialsCacheType
from core.plugin.impl.model_runtime_factory import PluginModelAssembly
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.entities.provider_entities import (
    CredentialFormSchema,
    FieldModelSchema,
    FormType,
    ModelCredentialSchema,
    ProviderCredentialSchema,
)
from libs.session_factory import get_session_maker
from models.enums import CredentialSourceType
from models.provider import (
    LoadBalancingModelConfig,
    Provider,
    ProviderCredential,
    ProviderModel,
    ProviderModelCredential,
    ProviderModelSetting,
    ProviderType,
    TenantPreferredModelProvider,
)
from repositories.model_provider.configuration import ProviderSettingsRepository
from tests.helpers.unit.model_catalog import (
    build_provider_configuration as _build_provider_configuration,
)


def _build_secret_provider_schema() -> ProviderCredentialSchema:
    return ProviderCredentialSchema(
        credential_form_schemas=[
            CredentialFormSchema(
                variable="openai_api_key",
                label=I18nObject(en_US="API Key"),
                type=FormType.SECRET_INPUT,
            )
        ]
    )


def _build_secret_model_schema() -> ModelCredentialSchema:
    return ModelCredentialSchema(
        model=FieldModelSchema(label=I18nObject(en_US="Model")),
        credential_form_schemas=[
            CredentialFormSchema(
                variable="openai_api_key",
                label=I18nObject(en_US="API Key"),
                type=FormType.SECRET_INPUT,
            )
        ],
    )


def _provider_credential(
    session: Session,
    *,
    name: str = "API KEY 1",
    tenant_id: str = "tenant-1",
    provider_name: str = "openai",
    encrypted_config: str = "{}",
) -> ProviderCredential:
    record = ProviderCredential(
        tenant_id=tenant_id,
        provider_name=provider_name,
        credential_name=name,
        encrypted_config=encrypted_config,
    )
    session.add(record)
    session.commit()
    return record


def _provider_record(
    session: Session,
    *,
    credential_id: str | None = None,
    tenant_id: str = "tenant-1",
    provider_name: str = "openai",
) -> Provider:
    record = Provider(
        tenant_id=tenant_id,
        provider_name=provider_name,
        provider_type=ProviderType.CUSTOM,
        credential_id=credential_id,
        is_valid=True,
    )
    session.add(record)
    session.commit()
    return record


def _model_credential(
    session: Session,
    *,
    name: str = "API KEY 1",
    tenant_id: str = "tenant-1",
    provider_name: str = "openai",
    model: str = "gpt-4o",
    encrypted_config: str = "{}",
) -> ProviderModelCredential:
    record = ProviderModelCredential(
        tenant_id=tenant_id,
        provider_name=provider_name,
        model_name=model,
        model_type=ModelType.LLM,
        credential_name=name,
        encrypted_config=encrypted_config,
    )
    session.add(record)
    session.commit()
    return record


def _provider_model_record(
    session: Session,
    *,
    credential_id: str | None = None,
    tenant_id: str = "tenant-1",
    provider_name: str = "openai",
    model: str = "gpt-4o",
) -> ProviderModel:
    record = ProviderModel(
        tenant_id=tenant_id,
        provider_name=provider_name,
        model_name=model,
        model_type=ModelType.LLM,
        credential_id=credential_id,
        is_valid=True,
    )
    session.add(record)
    session.commit()
    return record


def _load_balancing_config(
    session: Session,
    *,
    credential_id: str,
    source: CredentialSourceType,
    name: str = "Old",
) -> LoadBalancingModelConfig:
    record = LoadBalancingModelConfig(
        tenant_id="tenant-1",
        provider_name="openai",
        model_name="gpt-4o",
        model_type=ModelType.LLM,
        name=name,
        encrypted_config="{}",
        credential_id=credential_id,
        credential_source_type=source,
    )
    session.add(record)
    session.commit()
    return record


@contextmanager
def _raise_on_sql(engine: Engine, table_name: str, operation: str) -> Generator[None]:
    """Fail one table operation while production still owns a real transaction."""

    def fail_target(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        if statement.lstrip().upper().startswith(operation) and table_name in statement:
            raise RuntimeError(f"forced {operation} failure for {table_name}")

    event.listen(engine, "before_cursor_execute", fail_target)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", fail_target)


@contextmanager
def _mock_cache_boundaries() -> Generator[tuple[Mock, Mock]]:
    with (
        patch("repositories.model_provider.configuration.ProviderCredentialsCache") as credentials_cache,
        patch.object(ProviderSettingsRepository, "_invalidate_provider_configuration_cache") as configuration_cache,
    ):
        yield credentials_cache, configuration_cache


class TestProviderSettings:
    @staticmethod
    def test_obfuscated_credentials_masks_only_secret_fields() -> None:
        credential_form_schemas = [
            CredentialFormSchema(
                variable="api_key",
                label=I18nObject(en_US="API Key"),
                type=FormType.SECRET_INPUT,
            ),
            CredentialFormSchema(
                variable="endpoint",
                label=I18nObject(en_US="Endpoint"),
                type=FormType.TEXT_INPUT,
            ),
        ]

        with patch(
            "repositories.model_provider.configuration.encrypter.obfuscated_token",
            side_effect=lambda value: f"masked-{value[-2:]}",
        ):
            obfuscated = ProviderSettingsRepository.obfuscated_credentials(
                credentials={"api_key": "sk-test-1234", "endpoint": "https://api.example.com"},
                credential_form_schemas=credential_form_schemas,
            )

        assert obfuscated["api_key"] == "masked-34"
        assert obfuscated["endpoint"] == "https://api.example.com"

    @staticmethod
    def test_generate_credential_names_from_real_rows_and_tenant_isolation(
        sqlite_session: Session,
    ) -> None:
        configuration = _build_provider_configuration()
        _provider_credential(sqlite_session, name="API KEY 9")
        _provider_credential(sqlite_session, name="legacy")
        _provider_credential(sqlite_session, name="API KEY 50", tenant_id="other-tenant")
        _model_credential(sqlite_session, name="API KEY 4")
        assert (
            ProviderSettingsRepository(configuration, get_session_maker())._generate_provider_credential_name(
                sqlite_session
            )
            == "API KEY 10"
        )
        assert (
            ProviderSettingsRepository(configuration, get_session_maker())._generate_custom_model_credential_name(
                "gpt-4o", ModelType.LLM, sqlite_session
            )
            == "API KEY 5"
        )

    @staticmethod
    def test_validate_provider_credentials_reuses_hidden_secret(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        configuration.provider.provider_credential_schema = _build_secret_provider_schema()
        credential = _provider_credential(sqlite_session, encrypted_config='{"openai_api_key":"enc-old"}')
        assembly = PluginModelAssembly(tenant_id="tenant-1")
        with (
            patch("core.entities.provider_configuration.create_plugin_model_assembly", return_value=assembly),
            patch.object(assembly.model_provider_factory, "get_model_provider", return_value=configuration.provider),
            patch.object(assembly.model_runtime, "validate_provider_credentials", new=lambda **_kwargs: None),
            patch("repositories.model_provider.configuration.encrypter.decrypt_token", return_value="raw"),
            patch("repositories.model_provider.configuration.encrypter.encrypt_token", return_value="enc-new"),
        ):
            result = ProviderSettingsRepository(configuration, get_session_maker()).validate_provider_credentials(
                {"openai_api_key": HIDDEN_VALUE}, credential_id=credential.id
            )
        assert result == {"openai_api_key": "enc-new"}

    @staticmethod
    def test_preferred_provider_state_updates_and_is_tenant_scoped(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        configuration.preferred_provider_type = ProviderType.CUSTOM
        other = TenantPreferredModelProvider(
            tenant_id="other-tenant", provider_name="openai", preferred_provider_type=ProviderType.CUSTOM
        )
        current = TenantPreferredModelProvider(
            tenant_id="tenant-1", provider_name="openai", preferred_provider_type=ProviderType.CUSTOM
        )
        sqlite_session.add_all([other, current])
        sqlite_session.commit()
        assert ProviderSettingsRepository(configuration, get_session_maker()).switch_preferred_provider_type(
            ProviderType.SYSTEM, session=sqlite_session
        )
        sqlite_session.refresh(current)
        sqlite_session.refresh(other)
        assert current.preferred_provider_type == ProviderType.SYSTEM
        assert other.preferred_provider_type == ProviderType.CUSTOM

    @staticmethod
    def test_provider_record_duplicate_and_setting_helpers_use_real_session(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        provider = _provider_record(sqlite_session)
        _provider_record(sqlite_session, tenant_id="other-tenant")
        credential = _provider_credential(sqlite_session, name="Main")
        _provider_credential(sqlite_session, name="Main", tenant_id="other-tenant")
        setting = ProviderModelSetting(
            tenant_id="tenant-1",
            provider_name="openai",
            model_name="gpt-4o",
            model_type=ModelType.LLM,
        )
        sqlite_session.add(setting)
        sqlite_session.commit()
        provider_record = ProviderSettingsRepository(configuration, get_session_maker())._get_provider_record(
            sqlite_session
        )
        assert provider_record is not None
        assert provider_record.id == provider.id
        assert ProviderSettingsRepository(configuration, get_session_maker())._check_provider_credential_name_exists(
            "Main", sqlite_session
        )
        assert not ProviderSettingsRepository(
            configuration, get_session_maker()
        )._check_provider_credential_name_exists("Main", sqlite_session, exclude_id=credential.id)
        model_setting = ProviderSettingsRepository(configuration, get_session_maker())._get_provider_model_setting(
            ModelType.LLM, "gpt-4o", sqlite_session
        )
        assert model_setting is not None
        assert model_setting.id == setting.id

    @staticmethod
    def test_create_provider_credential_persists_provider_and_rejects_duplicate(
        sqlite_session: Session,
    ) -> None:
        configuration = _build_provider_configuration()
        with (
            patch.object(ProviderSettingsRepository, "validate_provider_credentials", return_value={"api_key": "enc"}),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
        ):
            created_id = ProviderSettingsRepository(configuration, get_session_maker()).create_provider_credential(
                {"api_key": "raw"}, "Main"
            )
        credential = sqlite_session.scalar(
            select(ProviderCredential).where(ProviderCredential.credential_name == "Main")
        )
        provider = sqlite_session.scalar(select(Provider).where(Provider.tenant_id == "tenant-1"))
        assert credential is not None
        assert provider is not None
        assert created_id == credential.id
        assert provider.credential_id == credential.id
        credentials_cache.assert_called_once_with(
            tenant_id="tenant-1",
            identity_id=provider.id,
            cache_type=ProviderCredentialsCacheType.PROVIDER,
        )
        credentials_cache.return_value.delete.assert_called_once_with()
        configuration_cache.assert_called_once_with(
            preferred_model_providers=True,
            provider_credentials=True,
        )
        with pytest.raises(ValueError, match="already exists"):
            ProviderSettingsRepository(configuration, get_session_maker()).create_provider_credential(
                {"api_key": "raw"}, "Main"
            )

    @staticmethod
    def test_update_provider_credential_propagates_to_load_balancing(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        credential = _provider_credential(sqlite_session, name="Old")
        provider = _provider_record(sqlite_session, credential_id=credential.id)
        lb_config = _load_balancing_config(
            sqlite_session, credential_id=credential.id, source=CredentialSourceType.PROVIDER
        )
        with (
            patch.object(
                ProviderSettingsRepository, "validate_provider_credentials", return_value={"api_key": "enc-new"}
            ),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).update_provider_credential(
                {"api_key": "raw"}, credential.id, "New"
            )
        sqlite_session.expire_all()
        persisted_credential = sqlite_session.get(ProviderCredential, credential.id)
        persisted_lb = sqlite_session.get(LoadBalancingModelConfig, lb_config.id)
        assert persisted_credential is not None
        assert persisted_credential.credential_name == "New"
        assert persisted_lb is not None
        assert persisted_lb.name == "New"
        assert persisted_lb.encrypted_config is not None
        assert json.loads(persisted_lb.encrypted_config) == {"api_key": "enc-new"}
        assert {cache_call.kwargs["identity_id"] for cache_call in credentials_cache.call_args_list} == {
            provider.id,
            lb_config.id,
        }
        assert {cache_call.kwargs["cache_type"] for cache_call in credentials_cache.call_args_list} == {
            ProviderCredentialsCacheType.PROVIDER,
            ProviderCredentialsCacheType.LOAD_BALANCING_MODEL,
        }
        assert credentials_cache.return_value.delete.call_count == 2
        configuration_cache.assert_called_once_with(
            provider_credentials=True,
            provider_load_balancing_configs=True,
        )

    @staticmethod
    def test_failed_balancing_update_keeps_original_credential_and_cache(
        sqlite_session: Session, sqlite_engine: Engine
    ) -> None:
        repository = ProviderSettingsRepository(_build_provider_configuration(), get_session_maker())
        credential = _provider_credential(sqlite_session, name="Original")
        _provider_record(sqlite_session, credential_id=credential.id)
        config = _load_balancing_config(
            sqlite_session, credential_id=credential.id, source=CredentialSourceType.PROVIDER
        )
        with (
            patch.object(repository, "validate_provider_credentials", return_value={"api_key": "new-secret"}),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "load_balancing_model_configs", "UPDATE"),
            pytest.raises(RuntimeError, match="forced UPDATE"),
        ):
            repository.update_provider_credential({"api_key": "raw"}, credential.id, "Changed")
        sqlite_session.refresh(credential)
        sqlite_session.refresh(config)
        assert credential.credential_name == "Original"
        assert config.name == "Old"
        configuration_cache.assert_not_called()
        credentials_cache.assert_not_called()

    @staticmethod
    def test_concurrent_credential_name_claim_during_validation_is_rechecked(sqlite_session: Session) -> None:
        repository = ProviderSettingsRepository(_build_provider_configuration(), get_session_maker())

        def claim_name(**_kwargs: object) -> dict[str, str]:
            _provider_credential(sqlite_session, name="Taken")
            return {"api_key": "encrypted"}

        with (
            patch.object(repository, "validate_provider_credentials", side_effect=claim_name),
            pytest.raises(ValueError, match="already exists"),
        ):
            repository.create_provider_credential({"api_key": "raw"}, "Taken")
        assert sqlite_session.scalars(select(ProviderCredential.credential_name)).all() == ["Taken"]

    @staticmethod
    def test_switch_active_provider_credential_updates_persisted_state_and_cache(
        sqlite_session: Session,
    ) -> None:
        configuration = _build_provider_configuration()
        configuration.preferred_provider_type = ProviderType.CUSTOM
        first = _provider_credential(sqlite_session, name="First")
        second = _provider_credential(sqlite_session, name="Second")
        provider = _provider_record(sqlite_session, credential_id=first.id)
        provider_id = provider.id

        with _mock_cache_boundaries() as (credentials_cache, configuration_cache):
            ProviderSettingsRepository(configuration, get_session_maker()).switch_active_provider_credential(second.id)

        sqlite_session.expire_all()
        persisted_provider = sqlite_session.get(Provider, provider_id)
        assert persisted_provider is not None
        assert persisted_provider.credential_id == second.id
        credentials_cache.assert_called_once_with(
            tenant_id="tenant-1",
            identity_id=provider_id,
            cache_type=ProviderCredentialsCacheType.PROVIDER,
        )
        credentials_cache.return_value.delete.assert_called_once_with()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_deleting_active_provider_credential_switches_preference_to_system(
        sqlite_session: Session,
    ) -> None:
        configuration = _build_provider_configuration()
        configuration.preferred_provider_type = ProviderType.CUSTOM
        first = _provider_credential(sqlite_session, name="First")
        active = _provider_credential(sqlite_session, name="Active")
        provider = _provider_record(sqlite_session, credential_id=active.id)
        preferred_provider = TenantPreferredModelProvider(
            tenant_id="tenant-1",
            provider_name="openai",
            preferred_provider_type=ProviderType.CUSTOM,
        )
        sqlite_session.add(preferred_provider)
        sqlite_session.commit()
        first_id = first.id
        active_id = active.id
        provider_id = provider.id
        preferred_provider_id = preferred_provider.id

        with _mock_cache_boundaries() as (credentials_cache, configuration_cache):
            ProviderSettingsRepository(configuration, get_session_maker()).delete_provider_credential(active_id)

        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderCredential, active_id) is None
        assert sqlite_session.get(ProviderCredential, first_id) is not None
        persisted_provider = sqlite_session.get(Provider, provider_id)
        persisted_preference = sqlite_session.get(TenantPreferredModelProvider, preferred_provider_id)
        assert persisted_provider is not None
        assert persisted_provider.credential_id is None
        assert persisted_preference is not None
        assert persisted_preference.preferred_provider_type == ProviderType.SYSTEM
        credentials_cache.assert_called_once_with(
            tenant_id="tenant-1",
            identity_id=provider_id,
            cache_type=ProviderCredentialsCacheType.PROVIDER,
        )
        credentials_cache.return_value.delete.assert_called_once_with()
        configuration_cache.assert_called_once_with(
            preferred_model_providers=True,
            provider_credentials=True,
            provider_load_balancing_configs=False,
        )

    @staticmethod
    def test_specific_provider_credential_decrypts_and_obfuscates(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        configuration.provider.provider_credential_schema = _build_secret_provider_schema()
        credential = _provider_credential(sqlite_session, encrypted_config='{"openai_api_key":"enc"}')
        with (
            patch("repositories.model_provider.configuration.encrypter.decrypt_token", return_value="raw"),
            patch("repositories.model_provider.configuration.encrypter.obfuscated_token", return_value="masked"),
        ):
            result = ProviderSettingsRepository(configuration, get_session_maker())._get_specific_provider_credential(
                credential.id
            )
        assert result == {"openai_api_key": "masked"}
        with pytest.raises(ValueError, match="not found"):
            ProviderSettingsRepository(configuration, get_session_maker())._get_specific_provider_credential("missing")

    @staticmethod
    def test_validate_custom_model_credentials_reuses_hidden_secret(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        configuration.provider.model_credential_schema = _build_secret_model_schema()
        credential = _model_credential(sqlite_session, encrypted_config='{"openai_api_key":"enc-old"}')
        assembly = PluginModelAssembly(tenant_id="tenant-1")
        with (
            patch("core.entities.provider_configuration.create_plugin_model_assembly", return_value=assembly),
            patch.object(assembly.model_provider_factory, "get_model_provider", return_value=configuration.provider),
            patch.object(assembly.model_runtime, "validate_model_credentials", new=lambda **_kwargs: None),
            patch("repositories.model_provider.configuration.encrypter.decrypt_token", return_value="raw"),
            patch("repositories.model_provider.configuration.encrypter.encrypt_token", return_value="enc-new"),
        ):
            result = ProviderSettingsRepository(configuration, get_session_maker()).validate_custom_model_credentials(
                ModelType.LLM,
                "gpt-4o",
                {"openai_api_key": HIDDEN_VALUE},
                credential_id=credential.id,
            )
        assert result == {"openai_api_key": "enc-new"}

    @staticmethod
    def test_specific_custom_model_credential_preserves_secret_when_decryption_fails(
        sqlite_session: Session,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        configuration = _build_provider_configuration()
        configuration.provider.model_credential_schema = _build_secret_model_schema()
        credential = _model_credential(
            sqlite_session,
            name="Main",
            encrypted_config='{"openai_api_key":"enc-secret"}',
        )

        with (
            caplog.at_level(logging.ERROR, logger="repositories.model_provider.configuration"),
            patch(
                "repositories.model_provider.configuration.encrypter.decrypt_token", side_effect=RuntimeError("boom")
            ),
            patch.object(
                ProviderSettingsRepository,
                "obfuscated_credentials",
                side_effect=lambda credentials, **_kwargs: credentials,
            ),
        ):
            result = ProviderSettingsRepository(
                configuration, get_session_maker()
            )._get_specific_custom_model_credential(ModelType.LLM, "gpt-4o", credential.id)

        assert result == {
            "current_credential_id": credential.id,
            "current_credential_name": "Main",
            "credentials": {"openai_api_key": "enc-secret"},
        }
        assert caplog.messages.count("Failed to decrypt model credential secret variable openai_api_key") == 1

    @staticmethod
    def test_create_update_and_delete_custom_model_credential(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        with (
            patch.object(
                ProviderSettingsRepository, "validate_custom_model_credentials", return_value={"api_key": "enc"}
            ),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
        ):
            created_id = ProviderSettingsRepository(configuration, get_session_maker()).create_custom_model_credential(
                ModelType.LLM, "gpt-4o", {"api_key": "raw"}, "Main"
            )
        credential = sqlite_session.scalar(select(ProviderModelCredential))
        model = sqlite_session.scalar(select(ProviderModel))
        assert credential is not None
        assert model is not None
        assert created_id == credential.id
        assert model.credential_id == credential.id
        credential_id = credential.id
        model_id = model.id
        lb_config = _load_balancing_config(
            sqlite_session,
            credential_id=credential_id,
            source=CredentialSourceType.CUSTOM_MODEL,
        )
        lb_config_id = lb_config.id
        credentials_cache.assert_called_once_with(
            tenant_id="tenant-1",
            identity_id=model_id,
            cache_type=ProviderCredentialsCacheType.MODEL,
        )
        credentials_cache.return_value.delete.assert_called_once_with()
        configuration_cache.assert_called_once_with(
            provider_models=True,
            provider_model_credentials=True,
        )

        with (
            patch.object(
                ProviderSettingsRepository, "validate_custom_model_credentials", return_value={"api_key": "enc-2"}
            ),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).update_custom_model_credential(
                ModelType.LLM, "gpt-4o", {"api_key": "raw"}, "Renamed", credential_id
            )
        sqlite_session.expire_all()
        persisted_credential = sqlite_session.get(ProviderModelCredential, credential_id)
        persisted_lb = sqlite_session.get(LoadBalancingModelConfig, lb_config_id)
        assert persisted_credential is not None
        assert persisted_credential.credential_name == "Renamed"
        assert json.loads(persisted_credential.encrypted_config) == {"api_key": "enc-2"}
        assert persisted_lb is not None
        assert persisted_lb.name == "Renamed"
        assert persisted_lb.encrypted_config is not None
        assert json.loads(persisted_lb.encrypted_config) == {"api_key": "enc-2"}
        assert {cache_call.kwargs["identity_id"] for cache_call in credentials_cache.call_args_list} == {
            model_id,
            lb_config_id,
        }
        assert {cache_call.kwargs["cache_type"] for cache_call in credentials_cache.call_args_list} == {
            ProviderCredentialsCacheType.MODEL,
            ProviderCredentialsCacheType.LOAD_BALANCING_MODEL,
        }
        assert credentials_cache.return_value.delete.call_count == 2
        configuration_cache.assert_called_once_with(
            provider_models=True,
            provider_model_credentials=True,
            provider_load_balancing_configs=True,
        )

        with _mock_cache_boundaries() as (credentials_cache, configuration_cache):
            ProviderSettingsRepository(configuration, get_session_maker()).delete_custom_model_credential(
                ModelType.LLM, "gpt-4o", credential_id
            )
        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderModelCredential, credential_id) is None
        assert sqlite_session.get(ProviderModel, model_id) is None
        assert sqlite_session.get(LoadBalancingModelConfig, lb_config_id) is None
        assert {cache_call.kwargs["identity_id"] for cache_call in credentials_cache.call_args_list} == {
            model_id,
            lb_config_id,
        }
        assert {cache_call.kwargs["cache_type"] for cache_call in credentials_cache.call_args_list} == {
            ProviderCredentialsCacheType.MODEL,
            ProviderCredentialsCacheType.LOAD_BALANCING_MODEL,
        }
        assert credentials_cache.return_value.delete.call_count == 2
        configuration_cache.assert_called_once_with(
            provider_models=True,
            provider_model_credentials=True,
            provider_load_balancing_configs=True,
        )

    @staticmethod
    def test_delete_custom_model_keeps_its_saved_credentials(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        with (
            patch.object(
                ProviderSettingsRepository, "validate_custom_model_credentials", return_value={"api_key": "enc"}
            ),
            _mock_cache_boundaries(),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).create_custom_model_credential(
                ModelType.LLM, "gpt-4o", {"api_key": "raw"}, "Main"
            )
        credential = sqlite_session.scalar(select(ProviderModelCredential))
        model = sqlite_session.scalar(select(ProviderModel))
        assert credential is not None
        assert model is not None
        credential_id = credential.id
        model_id = model.id

        with _mock_cache_boundaries():
            ProviderSettingsRepository(configuration, get_session_maker()).delete_custom_model(ModelType.LLM, "gpt-4o")

        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderModel, model_id) is None
        assert sqlite_session.get(ProviderModelCredential, credential_id) is not None

    @staticmethod
    def test_add_and_switch_custom_model_credential(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        first = _model_credential(sqlite_session, name="First")
        second = _model_credential(sqlite_session, name="Second")
        with _mock_cache_boundaries() as (credentials_cache, configuration_cache):
            ProviderSettingsRepository(configuration, get_session_maker()).add_model_credential_to_model(
                ModelType.LLM, "gpt-4o", first.id
            )
            ProviderSettingsRepository(configuration, get_session_maker()).switch_custom_model_credential(
                ModelType.LLM, "gpt-4o", second.id
            )
        model = sqlite_session.scalar(select(ProviderModel))
        assert model is not None
        assert model.credential_id == second.id
        credentials_cache.assert_called_once_with(
            tenant_id="tenant-1",
            identity_id=model.id,
            cache_type=ProviderCredentialsCacheType.MODEL,
        )
        credentials_cache.return_value.delete.assert_called_once_with()
        assert configuration_cache.call_count == 2
        for cache_call in configuration_cache.call_args_list:
            assert cache_call.kwargs == {"provider_models": True}
        with pytest.raises(ValueError, match="Can't add same credential"):
            ProviderSettingsRepository(configuration, get_session_maker()).add_model_credential_to_model(
                ModelType.LLM, "gpt-4o", second.id
            )

    @staticmethod
    def test_model_settings_and_load_balancing_persist(sqlite_session: Session) -> None:
        configuration = _build_provider_configuration()
        with patch.object(
            ProviderSettingsRepository, "_invalidate_provider_configuration_cache"
        ) as configuration_cache:
            ProviderSettingsRepository(configuration, get_session_maker()).set_model_flags(
                ModelType.LLM, "gpt-4o", enabled=False
            )
        configuration_cache.assert_called_once_with(provider_model_settings=True)
        persisted_setting = sqlite_session.scalar(select(ProviderModelSetting))
        assert persisted_setting is not None
        assert persisted_setting.enabled is False
        with patch.object(
            ProviderSettingsRepository, "_invalidate_provider_configuration_cache"
        ) as configuration_cache:
            ProviderSettingsRepository(configuration, get_session_maker()).set_model_flags(
                ModelType.LLM, "gpt-4o", enabled=True
            )
        configuration_cache.assert_called_once_with(provider_model_settings=True)
        sqlite_session.expire_all()
        refreshed_setting = sqlite_session.get(ProviderModelSetting, persisted_setting.id)
        assert refreshed_setting is not None
        assert refreshed_setting.enabled is True

        first = _provider_credential(sqlite_session, name="First")
        second = _provider_credential(sqlite_session, name="Second")
        _load_balancing_config(sqlite_session, credential_id=first.id, source=CredentialSourceType.PROVIDER)
        _load_balancing_config(sqlite_session, credential_id=second.id, source=CredentialSourceType.PROVIDER)
        with patch.object(
            ProviderSettingsRepository, "_invalidate_provider_configuration_cache"
        ) as configuration_cache:
            ProviderSettingsRepository(configuration, get_session_maker()).set_model_flags(
                ModelType.LLM, "gpt-4o", load_balancing_enabled=True
            )
        configuration_cache.assert_called_once_with(provider_model_settings=True)
        sqlite_session.expire_all()
        refreshed_setting = sqlite_session.get(ProviderModelSetting, persisted_setting.id)
        assert refreshed_setting is not None
        assert refreshed_setting.load_balancing_enabled is True
        with patch.object(
            ProviderSettingsRepository, "_invalidate_provider_configuration_cache"
        ) as configuration_cache:
            ProviderSettingsRepository(configuration, get_session_maker()).set_model_flags(
                ModelType.LLM, "gpt-4o", load_balancing_enabled=False
            )
        configuration_cache.assert_called_once_with(provider_model_settings=True)
        sqlite_session.expire_all()
        refreshed_setting = sqlite_session.get(ProviderModelSetting, persisted_setting.id)
        assert refreshed_setting is not None
        assert refreshed_setting.load_balancing_enabled is False

    @staticmethod
    def test_provider_create_rolls_back_on_insert_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        with (
            patch.object(ProviderSettingsRepository, "validate_provider_credentials", return_value={"api_key": "enc"}),
            _mock_cache_boundaries(),
            _raise_on_sql(sqlite_engine, "provider_credentials", "INSERT"),
            pytest.raises(RuntimeError, match="forced INSERT"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).create_provider_credential(
                {"api_key": "raw"}, "Main"
            )
        assert sqlite_session.scalar(select(ProviderCredential)) is None
        assert sqlite_session.scalar(select(Provider)) is None

    @staticmethod
    def test_custom_model_create_rolls_back_on_insert_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        with (
            patch.object(
                ProviderSettingsRepository, "validate_custom_model_credentials", return_value={"api_key": "enc"}
            ),
            _mock_cache_boundaries(),
            _raise_on_sql(sqlite_engine, "provider_model_credentials", "INSERT"),
            pytest.raises(RuntimeError, match="forced INSERT"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).create_custom_model_credential(
                ModelType.LLM, "gpt-4o", {"api_key": "raw"}, "Main"
            )
        assert sqlite_session.scalar(select(ProviderModelCredential)) is None
        assert sqlite_session.scalar(select(ProviderModel)) is None

    @staticmethod
    def test_provider_update_rolls_back_on_update_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        credential = _provider_credential(
            sqlite_session,
            name="Old",
            encrypted_config='{"api_key":"enc-old"}',
        )
        _provider_record(sqlite_session, credential_id=credential.id)

        with (
            patch.object(
                ProviderSettingsRepository, "validate_provider_credentials", return_value={"api_key": "enc-new"}
            ),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "provider_credentials", "UPDATE"),
            pytest.raises(RuntimeError, match="forced UPDATE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).update_provider_credential(
                {"api_key": "raw"}, credential.id, "New"
            )

        sqlite_session.expire_all()
        persisted = sqlite_session.get(ProviderCredential, credential.id)
        assert persisted is not None
        assert persisted.credential_name == "Old"
        assert json.loads(persisted.encrypted_config) == {"api_key": "enc-old"}
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_provider_delete_rolls_back_on_delete_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        credential = _provider_credential(sqlite_session)
        provider = _provider_record(sqlite_session, credential_id=credential.id)

        with (
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "provider_credentials", "DELETE"),
            pytest.raises(RuntimeError, match="forced DELETE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).delete_provider_credential(credential.id)

        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderCredential, credential.id) is not None
        persisted_provider = sqlite_session.get(Provider, provider.id)
        assert persisted_provider is not None
        assert persisted_provider.credential_id == credential.id
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_provider_switch_rolls_back_on_update_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        first = _provider_credential(sqlite_session, name="First")
        second = _provider_credential(sqlite_session, name="Second")
        provider = _provider_record(sqlite_session, credential_id=first.id)

        with (
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "providers", "UPDATE"),
            pytest.raises(RuntimeError, match="forced UPDATE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).switch_active_provider_credential(second.id)

        sqlite_session.expire_all()
        persisted_provider = sqlite_session.get(Provider, provider.id)
        assert persisted_provider is not None
        assert persisted_provider.credential_id == first.id
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_custom_model_update_rolls_back_on_update_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        credential = _model_credential(
            sqlite_session,
            name="Old",
            encrypted_config='{"api_key":"enc-old"}',
        )
        _provider_model_record(sqlite_session, credential_id=credential.id)

        with (
            patch.object(
                ProviderSettingsRepository,
                "validate_custom_model_credentials",
                return_value={"api_key": "enc-new"},
            ),
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "provider_model_credentials", "UPDATE"),
            pytest.raises(RuntimeError, match="forced UPDATE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).update_custom_model_credential(
                ModelType.LLM,
                "gpt-4o",
                {"api_key": "raw"},
                "New",
                credential.id,
            )

        sqlite_session.expire_all()
        persisted = sqlite_session.get(ProviderModelCredential, credential.id)
        assert persisted is not None
        assert persisted.credential_name == "Old"
        assert json.loads(persisted.encrypted_config) == {"api_key": "enc-old"}
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_custom_model_delete_rolls_back_on_delete_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        credential = _model_credential(sqlite_session)
        model = _provider_model_record(sqlite_session, credential_id=credential.id)

        with (
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "provider_model_credentials", "DELETE"),
            pytest.raises(RuntimeError, match="forced DELETE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).delete_custom_model_credential(
                ModelType.LLM, "gpt-4o", credential.id
            )

        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderModelCredential, credential.id) is not None
        persisted_model = sqlite_session.get(ProviderModel, model.id)
        assert persisted_model is not None
        assert persisted_model.credential_id == credential.id
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()

    @staticmethod
    def test_custom_model_switch_rolls_back_on_update_failure(
        sqlite_session: Session,
        sqlite_engine: Engine,
    ) -> None:
        configuration = _build_provider_configuration()
        first = _model_credential(sqlite_session, name="First")
        second = _model_credential(sqlite_session, name="Second")
        model = _provider_model_record(sqlite_session, credential_id=first.id)

        with (
            _mock_cache_boundaries() as (credentials_cache, configuration_cache),
            _raise_on_sql(sqlite_engine, "provider_models", "UPDATE"),
            pytest.raises(RuntimeError, match="forced UPDATE"),
        ):
            ProviderSettingsRepository(configuration, get_session_maker()).switch_custom_model_credential(
                ModelType.LLM, "gpt-4o", second.id
            )

        sqlite_session.expire_all()
        persisted_model = sqlite_session.get(ProviderModel, model.id)
        assert persisted_model is not None
        assert persisted_model.credential_id == first.id
        credentials_cache.assert_not_called()
        configuration_cache.assert_not_called()


@pytest.mark.parametrize("source", [CredentialSourceType.PROVIDER, CredentialSourceType.CUSTOM_MODEL])
def test_deleting_credentials_only_removes_balancers_for_the_same_workspace_provider_and_source(
    sqlite_session: Session, source: CredentialSourceType
) -> None:
    """Credential IDs must be resolved together with their owning workspace, provider names and source table."""
    canonical = "langgenius/openai/openai"
    settings = ProviderSettingsRepository(_build_provider_configuration(provider_name=canonical), get_session_maker())
    credential_id = (
        _provider_credential(sqlite_session).id
        if source == CredentialSourceType.PROVIDER
        else _model_credential(sqlite_session).id
    )
    other = (
        CredentialSourceType.CUSTOM_MODEL if source == CredentialSourceType.PROVIDER else CredentialSourceType.PROVIDER
    )
    for name, tenant, provider, kind in (
        ("canonical", "tenant-1", canonical, source),
        ("short", "tenant-1", "openai", source),
        ("other-workspace", "tenant-2", canonical, source),
        ("other-provider", "tenant-1", "vendor/openai/openai", source),
        ("other-source", "tenant-1", canonical, other),
        ("inherit", "tenant-1", canonical, None),
    ):
        sqlite_session.add(
            LoadBalancingModelConfig(
                tenant_id=tenant,
                provider_name=provider,
                model_name="gpt-4o",
                model_type=ModelType.LLM,
                name=name,
                credential_id=credential_id,
                credential_source_type=kind,
            )
        )
    sqlite_session.commit()
    with _mock_cache_boundaries():
        if source == CredentialSourceType.PROVIDER:
            settings.delete_provider_credential(credential_id)
        else:
            settings.delete_custom_model_credential(ModelType.LLM, "gpt-4o", credential_id)
    assert set(sqlite_session.scalars(select(LoadBalancingModelConfig.name))) == {
        "other-workspace",
        "other-provider",
        "other-source",
        "inherit",
    }


def test_unmigrated_model_type_is_readable_and_deletable_but_not_switchable(sqlite_session: Session) -> None:
    """A legacy sibling keeps the model alive when the canonical credential is removed."""
    credential_id = _model_credential(sqlite_session).id
    # The model's enum binder disallows legacy values on new writes.
    sqlite_session.execute(
        text("UPDATE provider_model_credentials SET model_type = 'text-generation' WHERE id = :id"),
        {"id": credential_id},
    )
    sqlite_session.commit()
    settings = ProviderSettingsRepository(_build_provider_configuration(), get_session_maker())
    result = settings.get_custom_model_credential(ModelType.LLM, "gpt-4o", credential_id)
    assert result is not None
    assert result["current_credential_id"] == credential_id
    with pytest.raises(ValueError, match="Credential record not found"):
        settings.switch_custom_model_credential(ModelType.LLM, "gpt-4o", credential_id)
    active_id = _model_credential(sqlite_session, name="Current").id
    model_id = _provider_model_record(sqlite_session, credential_id=active_id).id
    with _mock_cache_boundaries():
        settings.delete_custom_model_credential(ModelType.LLM, "gpt-4o", active_id)
    sqlite_session.expire_all()
    assert sqlite_session.get(ProviderModelCredential, active_id) is None
    model = sqlite_session.get(ProviderModel, model_id)
    assert model is not None
    assert model.credential_id is None
    with _mock_cache_boundaries():
        settings.delete_custom_model_credential(ModelType.LLM, "gpt-4o", credential_id)
    sqlite_session.expire_all()
    assert sqlite_session.get(ProviderModelCredential, credential_id) is None
    assert sqlite_session.get(ProviderModel, model_id) is None


@pytest.mark.parametrize(("model_type", "model"), [(ModelType.LLM, "other-model"), (ModelType.RERANK, "gpt-4o")])
def test_deletion_requires_the_credential_to_belong_to_the_model(
    sqlite_session: Session, model_type: ModelType, model: str
) -> None:
    credential_id = _model_credential(sqlite_session).id
    settings = ProviderSettingsRepository(_build_provider_configuration(), get_session_maker())
    with pytest.raises(ValueError, match="Credential record not found"):
        settings.delete_custom_model_credential(model_type, model, credential_id)
    sqlite_session.expire_all()
    assert sqlite_session.get(ProviderModelCredential, credential_id) is not None
