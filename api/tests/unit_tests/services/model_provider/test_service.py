from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from core.entities.model_entities import (
    ModelStatus,
    ModelWithProviderEntity,
    SimpleModelProviderEntity,
)
from core.entities.provider_entities import (
    CredentialConfiguration,
)
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import (
    FetchFrom,
    ModelType,
)
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    ProviderEntity,
)
from models.account import Account, TenantAccountRole
from models.provider import (
    ProviderType,
    TenantDefaultModel,
)
from services.credentials.query import CredentialQuery, ModelCredentialRecord
from services.errors.app_model_config import ProviderNotFoundError
from services.model_provider.service import ModelProviderService


class _RecordingConfigurations:
    """Test double for ProviderConfigurations that records get_models calls."""

    def __init__(self) -> None:
        self.models: Sequence[object] = []
        self.get_models_impl: Callable[..., Sequence[object]] | None = None
        self.get_models_calls: list[dict[str, object]] = []

    def get_models(self, **kwargs: object) -> Sequence[object]:
        self.get_models_calls.append(kwargs)
        if self.get_models_impl is not None:
            return self.get_models_impl(**kwargs)
        return self.models


class _RecordingProviderManager:
    """Test double for ProviderManager that records calls instead of using mocks."""

    def __init__(self, configurations: object | None = None) -> None:
        self.configurations: object = configurations if configurations is not None else _RecordingConfigurations()
        self.get_configurations_error: Exception | None = None
        self.get_configurations_calls: list[str] = []
        self.update_default_model_record_calls: list[dict[str, object]] = []

    def get_configurations(self, tenant_id: str) -> object:
        self.get_configurations_calls.append(tenant_id)
        if self.get_configurations_error is not None:
            raise self.get_configurations_error
        return self.configurations

    def update_default_model_record(self, *, tenant_id: str, model_type: ModelType, provider: str, model: str) -> None:
        self.update_default_model_record_calls.append(
            {
                "tenant_id": tenant_id,
                "model_type": model_type,
                "provider": provider,
                "model": model,
            }
        )


def _create_service_with_fake_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ModelProviderService, _RecordingProviderManager, _RecordingConfigurations]:
    configurations = _RecordingConfigurations()
    manager = _RecordingProviderManager(configurations)
    service = ModelProviderService()
    monkeypatch.setattr(service, "_get_provider_manager", lambda _tenant_id: manager)
    return service, manager, configurations


def _build_available_llm(model: str) -> ModelWithProviderEntity:
    provider = ProviderEntity(
        provider="langgenius/openai/openai",
        label=I18nObject(en_US="OpenAI"),
        supported_model_types=[ModelType.LLM],
        configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
    )
    return ModelWithProviderEntity(
        model=model,
        label=I18nObject(en_US=model),
        model_type=ModelType.LLM,
        fetch_from=FetchFrom.PREDEFINED_MODEL,
        model_properties={},
        status=ModelStatus.ACTIVE,
        provider=SimpleModelProviderEntity(provider),
    )


class TestModelProviderServiceCases:
    @staticmethod
    @pytest.mark.parametrize("has_active_models", [True, False])
    def test_initialize_default_llm_selects_first_active_model_once(
        sqlite_session: Session,
        has_active_models: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sqlite_session.add_all(
            [
                TenantDefaultModel(
                    tenant_id="other-tenant",
                    model_type=ModelType.LLM,
                    provider_name="other",
                    model_name="other-model",
                ),
                TenantDefaultModel(
                    tenant_id="tenant-1",
                    model_type=ModelType.TEXT_EMBEDDING,
                    provider_name="embedding",
                    model_name="embedding-model",
                ),
            ]
        )
        sqlite_session.commit()
        service, _manager, configurations = _create_service_with_fake_manager(monkeypatch)
        models = [_build_available_llm("gpt-4o-mini"), _build_available_llm("gpt-4o")] if has_active_models else []
        configurations.models = models

        service.initialize_default_llm("tenant-1")
        service.initialize_default_llm("tenant-1")

        expected_defaults = {
            ("other-tenant", ModelType.LLM, "other", "other-model"),
            ("tenant-1", ModelType.TEXT_EMBEDDING, "embedding", "embedding-model"),
        }
        if has_active_models:
            expected_defaults.add(("tenant-1", ModelType.LLM, "langgenius/openai/openai", "gpt-4o-mini"))
        assert {
            (
                record.tenant_id,
                record.model_type,
                record.provider_name,
                record.model_name,
            )
            for record in sqlite_session.query(TenantDefaultModel).all()
        } == expected_defaults
        assert len(configurations.get_models_calls) == (1 if has_active_models else 2)
        assert configurations.get_models_calls[-1] == {
            "model_type": ModelType.LLM,
            "only_active": True,
        }

    @staticmethod
    def test_initialize_default_llm_preserves_existing_selection(
        sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        saved_default = TenantDefaultModel(
            tenant_id="tenant-1",
            model_type=ModelType.LLM,
            provider_name="chosen-provider",
            model_name="chosen-model",
        )
        sqlite_session.add(saved_default)
        sqlite_session.commit()
        service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)

        service.initialize_default_llm("tenant-1")

        assert manager.get_configurations_calls == []
        sqlite_session.refresh(saved_default)
        assert (saved_default.provider_name, saved_default.model_name) == (
            "chosen-provider",
            "chosen-model",
        )

    @staticmethod
    @pytest.mark.parametrize("selection_time", ["discovery", "insert"])
    def test_initialize_default_llm_preserves_concurrent_selection(
        sqlite_session: Session,
        sqlite_engine: Engine,
        selection_time: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service, _manager, configurations = _create_service_with_fake_manager(monkeypatch)
        selected = False

        def save_selection() -> None:
            nonlocal selected
            selected = True
            sqlite_session.add(
                TenantDefaultModel(
                    tenant_id="tenant-1",
                    model_type=ModelType.LLM,
                    provider_name="chosen-provider",
                    model_name="chosen-model",
                )
            )
            sqlite_session.commit()

        def discover_models(*, model_type: ModelType, only_active: bool) -> list[ModelWithProviderEntity]:
            assert model_type == ModelType.LLM
            assert only_active
            if selection_time == "discovery":
                save_selection()
            return [_build_available_llm("gpt-4o-mini")]

        configurations.get_models_impl = discover_models

        def select_before_insert(
            _connection: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if (
                selection_time == "insert"
                and not selected
                and statement.startswith("INSERT INTO tenant_default_models")
            ):
                save_selection()

        event.listen(sqlite_engine, "before_cursor_execute", select_before_insert)
        try:
            service.initialize_default_llm("tenant-1")
        finally:
            event.remove(sqlite_engine, "before_cursor_execute", select_before_insert)

        defaults = sqlite_session.query(TenantDefaultModel).all()
        assert selected
        assert len(defaults) == 1
        assert (defaults[0].provider_name, defaults[0].model_name) == (
            "chosen-provider",
            "chosen-model",
        )

    @staticmethod
    def test_initialize_default_llm_propagates_database_failure(
        sqlite_session: Session, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _manager, configurations = _create_service_with_fake_manager(monkeypatch)
        configurations.models = [_build_available_llm("gpt-4o-mini")]
        with sqlite_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_default_model BEFORE INSERT ON tenant_default_models "
                "BEGIN SELECT RAISE(ABORT, 'default model write rejected'); END"
            )

        with pytest.raises(IntegrityError, match="default model write rejected"):
            service.initialize_default_llm("tenant-1")

        assert sqlite_session.query(TenantDefaultModel).count() == 0

    @staticmethod
    def test_available_credentials_use_injected_query_for_admin_viewer(
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)
        user = Account(name="Admin", email="admin@example.com")
        user.id = "actor"
        user.role = TenantAccountRole.ADMIN
        query = create_autospec(CredentialQuery, instance=True, spec_set=True)
        query.list_models.return_value = [ModelCredentialRecord(id="credential", name="Shared credential")]

        result = service.get_provider_available_credentials("tenant", "openai", user=user, credential_query=query)

        query.list_models.assert_called_once_with(workspace_id="tenant", provider="openai", actor_id="actor")
        assert result == [CredentialConfiguration(credential_id="credential", credential_name="Shared credential")]
        assert manager.get_configurations_calls == []

    class TestModelProviderServiceConfiguration:
        def test__get_provider_configuration_should_return_configuration_when_provider_exists(
            self, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)
            provider_configuration = SimpleNamespace(name="provider-config")
            manager.configurations = {"openai": provider_configuration}

            result = service._get_provider_configuration(tenant_id="tenant-1", provider="openai")

            assert result is provider_configuration

        def test__get_provider_configuration_should_raise_error_when_provider_is_missing(
            self, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)
            manager.configurations = dict[str, Any]()

            with pytest.raises(ProviderNotFoundError, match="does not exist"):
                service._get_provider_configuration(tenant_id="tenant-1", provider="missing")

    class TestModelProviderServiceDelegation:
        @pytest.mark.parametrize(
            (
                "method_name",
                "method_kwargs",
                "provider_method_name",
                "provider_call_kwargs",
                "provider_return",
            ),
            [
                (
                    "get_provider_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credential_id": "cred-1",
                    },
                    "get_provider_credential",
                    {"credential_id": "cred-1"},
                    {"token": "abc"},
                ),
                (
                    "validate_provider_credentials",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credentials": {"token": "abc"},
                    },
                    "validate_provider_credentials",
                    ({"token": "abc"},),
                    None,
                ),
                (
                    "create_provider_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credentials": {"token": "abc"},
                        "credential_name": "A",
                    },
                    "create_provider_credential",
                    ({"token": "abc"}, "A"),
                    "new-credential-id",
                ),
                (
                    "update_provider_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credentials": {"token": "abc"},
                        "credential_id": "cred-1",
                        "credential_name": "B",
                    },
                    "update_provider_credential",
                    {
                        "credential_id": "cred-1",
                        "credentials": {"token": "abc"},
                        "credential_name": "B",
                    },
                    None,
                ),
                (
                    "remove_provider_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credential_id": "cred-1",
                    },
                    "delete_provider_credential",
                    {"credential_id": "cred-1"},
                    None,
                ),
                (
                    "switch_active_provider_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "credential_id": "cred-1",
                    },
                    "switch_active_provider_credential",
                    {"credential_id": "cred-1"},
                    None,
                ),
            ],
        )
        def test_provider_credential_methods_should_delegate_to_provider_configuration(
            self,
            method_name: str,
            method_kwargs: dict[str, Any],
            provider_method_name: str,
            provider_call_kwargs: Any,
            provider_return: Any,
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            service = ModelProviderService()
            provider_configuration = MagicMock()
            getattr(provider_configuration, provider_method_name).return_value = provider_return
            get_provider_config_mock = MagicMock(return_value=provider_configuration)
            monkeypatch.setattr(service, "_get_provider_configuration", get_provider_config_mock)

            result = getattr(service, method_name)(**method_kwargs)

            get_provider_config_mock.assert_called_once_with("tenant-1", "openai")
            provider_method = getattr(provider_configuration, provider_method_name)
            match provider_call_kwargs:
                case tuple():
                    provider_method.assert_called_once_with(*provider_call_kwargs)
                case dict():
                    provider_method.assert_called_once_with(**provider_call_kwargs)
                case _:
                    provider_method.assert_called_once_with(provider_call_kwargs)
            if method_name == "get_provider_credential":
                assert result == {"token": "abc"}
            if method_name == "create_provider_credential":
                assert result == "new-credential-id"

        @pytest.mark.parametrize(
            (
                "method_name",
                "method_kwargs",
                "provider_method_name",
                "expected_kwargs",
                "provider_return",
            ),
            [
                (
                    "get_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    "get_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    {"api_key": "x"},
                ),
                (
                    "validate_model_credentials",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                    },
                    "validate_custom_model_credentials",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                    },
                    None,
                ),
                (
                    "create_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_name": "cred-a",
                    },
                    "create_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_name": "cred-a",
                    },
                    "new-credential-id",
                ),
                (
                    "update_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_id": "cred-1",
                        "credential_name": "cred-b",
                    },
                    "update_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_id": "cred-1",
                        "credential_name": "cred-b",
                    },
                    None,
                ),
                (
                    "remove_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    "delete_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    None,
                ),
                (
                    "switch_active_custom_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    "switch_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    None,
                ),
                (
                    "add_model_credential_to_model_list",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    "add_model_credential_to_model",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    None,
                ),
                (
                    "remove_model",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                    },
                    "delete_custom_model",
                    {"model_type": ModelType.LLM, "model": "gpt-4o"},
                    None,
                ),
            ],
        )
        def test_custom_model_methods_should_convert_model_type_and_delegate(
            self,
            method_name: str,
            method_kwargs: dict[str, Any],
            provider_method_name: str,
            expected_kwargs: dict[str, Any],
            provider_return: Any,
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            service = ModelProviderService()
            provider_configuration = MagicMock()
            getattr(provider_configuration, provider_method_name).return_value = provider_return
            get_provider_config_mock = MagicMock(return_value=provider_configuration)
            monkeypatch.setattr(service, "_get_provider_configuration", get_provider_config_mock)

            result = getattr(service, method_name)(**method_kwargs)

            get_provider_config_mock.assert_called_once_with("tenant-1", "openai")
            getattr(provider_configuration, provider_method_name).assert_called_once_with(**expected_kwargs)
            if method_name == "get_model_credential":
                assert result == {"api_key": "x"}
            if method_name == "create_model_credential":
                assert result == "new-credential-id"

        @pytest.mark.parametrize(
            ("method_name", "method_kwargs", "provider_method_name", "expected_kwargs"),
            [
                (
                    "get_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": "llm",
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                    "get_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credential_id": "cred-1",
                    },
                ),
                (
                    "create_model_credential",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": "llm",
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_name": "cred-a",
                    },
                    "create_custom_model_credential",
                    {
                        "model_type": ModelType.LLM,
                        "model": "gpt-4o",
                        "credentials": {"api_key": "x"},
                        "credential_name": "cred-a",
                    },
                ),
                (
                    "remove_model",
                    {
                        "tenant_id": "tenant-1",
                        "provider": "openai",
                        "model_type": "llm",
                        "model": "gpt-4o",
                    },
                    "delete_custom_model",
                    {"model_type": ModelType.LLM, "model": "gpt-4o"},
                ),
            ],
        )
        def test_custom_model_methods_use_model_type_constructor_directly(
            self,
            method_name: str,
            method_kwargs: dict[str, Any],
            provider_method_name: str,
            expected_kwargs: dict[str, Any],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            service = ModelProviderService()
            provider_configuration = MagicMock()
            get_provider_config_mock = MagicMock(return_value=provider_configuration)
            monkeypatch.setattr(service, "_get_provider_configuration", get_provider_config_mock)

            getattr(service, method_name)(**method_kwargs)

            get_provider_config_mock.assert_called_once_with("tenant-1", "openai")
            getattr(provider_configuration, provider_method_name).assert_called_once_with(**expected_kwargs)

    class TestModelProviderServiceListingsAndDefaults:
        def test_get_default_model_selection_uses_saved_workspace_choice(
            self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            sqlite_session.add(
                TenantDefaultModel(
                    tenant_id="tenant-1",
                    model_type=ModelType.LLM,
                    provider_name="langgenius/openai/openai",
                    model_name="gpt-4o",
                )
            )
            sqlite_session.commit()
            service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)

            result = service.get_default_model_selection("tenant-1", ModelType.LLM, session=sqlite_session)

            assert result == ("langgenius/openai/openai", "gpt-4o")
            assert manager.get_configurations_calls == []

        def test_get_default_model_selection_uses_first_active_model_without_writing(
            self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, _manager, configurations = _create_service_with_fake_manager(monkeypatch)
            configurations.models = [
                SimpleNamespace(
                    model="gpt-4o",
                    provider=SimpleNamespace(provider="langgenius/openai/openai"),
                )
            ]

            result = service.get_default_model_selection("tenant-1", ModelType.LLM, session=sqlite_session)

            assert result == ("langgenius/openai/openai", "gpt-4o")
            assert configurations.get_models_calls == [{"model_type": ModelType.LLM, "only_active": True}]
            assert sqlite_session.query(TenantDefaultModel).filter_by(tenant_id="tenant-1").first() is None

        def test_resolve_default_model_selection_releases_connection_before_fallback(
            self,
            sqlite_engine: Engine,
            sqlite_session_factory: sessionmaker[Session],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            """With no saved choice, release the read connection before discovering the first active model."""
            tenant_id = "tenant-1"
            service, manager, configurations = _create_service_with_fake_manager(monkeypatch)
            configurations.models = [_build_available_llm("gpt-4o-mini"), _build_available_llm("gpt-4o")]
            provider_calls_at_checkin: list[tuple[str, ...]] = []

            def record_checkin(_connection: object, _connection_record: object) -> None:
                """Capture whether discovery has already started when the read connection is returned."""
                provider_calls_at_checkin.append(tuple(manager.get_configurations_calls))

            event.listen(sqlite_engine, "checkin", record_checkin)
            try:
                result = service.resolve_default_model_selection(
                    tenant_id, ModelType.LLM, session_factory=sqlite_session_factory
                )
            finally:
                event.remove(sqlite_engine, "checkin", record_checkin)

            assert provider_calls_at_checkin == [()]
            assert manager.get_configurations_calls == [tenant_id]
            assert configurations.get_models_calls == [{"model_type": ModelType.LLM, "only_active": True}]
            assert result == ("langgenius/openai/openai", "gpt-4o-mini")
            statement = select(TenantDefaultModel).where(TenantDefaultModel.tenant_id == tenant_id)
            with sqlite_session_factory() as session:
                assert session.scalar(statement) is None

        def test_get_default_model_selection_returns_none_when_provider_discovery_fails(
            self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)
            manager.get_configurations_error = RuntimeError("provider unavailable")

            result = service.get_default_model_selection("tenant-1", ModelType.LLM, session=sqlite_session)

            assert result is None

        def test_get_default_model_selection_returns_none_when_no_active_models(
            self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, _manager, configurations = _create_service_with_fake_manager(monkeypatch)
            configurations.models = []

            result = service.get_default_model_selection("tenant-1", ModelType.LLM, session=sqlite_session)

            assert result is None
            assert configurations.get_models_calls == [{"model_type": ModelType.LLM, "only_active": True}]

        def test_update_default_model_of_model_type_should_delegate_to_provider_manager(
            self, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            service, manager, _configurations = _create_service_with_fake_manager(monkeypatch)

            service.update_default_model_of_model_type(
                tenant_id="tenant-1",
                model_type=ModelType.LLM,
                provider="openai",
                model="gpt-4o",
            )

            assert manager.update_default_model_record_calls == [
                {
                    "tenant_id": "tenant-1",
                    "model_type": ModelType.LLM,
                    "provider": "openai",
                    "model": "gpt-4o",
                }
            ]

        def test_switch_preferred_provider_should_convert_enum_and_delegate(
            self,
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            service = ModelProviderService()
            provider_configuration = MagicMock()
            monkeypatch.setattr(
                service,
                "_get_provider_configuration",
                MagicMock(return_value=provider_configuration),
            )

            service.switch_preferred_provider(
                tenant_id="tenant-1",
                provider="openai",
                preferred_provider_type=ProviderType.SYSTEM.value,
            )

            provider_configuration.switch_preferred_provider_type.assert_called_once_with(ProviderType.SYSTEM)

        @pytest.mark.parametrize(
            ("method_name", "provider_method_name"),
            [
                ("enable_model", "enable_model"),
                ("disable_model", "disable_model"),
            ],
        )
        def test_model_enablement_methods_should_convert_model_type_and_delegate(
            self,
            method_name: str,
            provider_method_name: str,
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            service = ModelProviderService()
            provider_configuration = MagicMock()
            monkeypatch.setattr(
                service,
                "_get_provider_configuration",
                MagicMock(return_value=provider_configuration),
            )

            getattr(service, method_name)(
                tenant_id="tenant-1",
                provider="openai",
                model="gpt-4o",
                model_type=ModelType.LLM,
            )

            getattr(provider_configuration, provider_method_name).assert_called_once_with(
                model="gpt-4o",
                model_type=ModelType.LLM,
            )
