from collections.abc import Callable, Sequence
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from adapters.model_catalog.settings import ProviderCommands
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import (
    FetchFrom,
    ModelType,
)
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    ProviderEntity,
)
from models.provider import (
    TenantDefaultModel,
)
from runtime_contracts.model_entities import (
    ModelStatus,
    ModelWithProviderEntity,
    SimpleModelProviderEntity,
)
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

    def get_configurations(self, tenant_id: str) -> object:
        self.get_configurations_calls.append(tenant_id)
        if self.get_configurations_error is not None:
            raise self.get_configurations_error
        return self.configurations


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


@pytest.fixture
def onboarding(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> tuple[ProviderCommands, _RecordingProviderManager, _RecordingConfigurations]:
    """Use the injected database for onboarding and keep model discovery local."""
    commands = ProviderCommands(sqlite_session_factory)
    configurations = _RecordingConfigurations()
    manager = _RecordingProviderManager(configurations)
    monkeypatch.setattr(commands, "_get_provider_manager", lambda _tenant_id: manager)
    return commands, manager, configurations


class TestModelProviderServiceCases:
    @staticmethod
    @pytest.mark.parametrize("has_active_models", [True, False])
    def test_initialize_default_llm_selects_first_active_model_once(
        sqlite_session: Session,
        has_active_models: bool,
        onboarding: tuple[ProviderCommands, _RecordingProviderManager, _RecordingConfigurations],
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
        commands, _manager, configurations = onboarding
        models = [_build_available_llm("gpt-4o-mini"), _build_available_llm("gpt-4o")] if has_active_models else []
        configurations.models = models

        commands.initialize_default_llm("tenant-1")
        commands.initialize_default_llm("tenant-1")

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
        sqlite_session: Session,
        onboarding: tuple[ProviderCommands, _RecordingProviderManager, _RecordingConfigurations],
    ) -> None:
        saved_default = TenantDefaultModel(
            tenant_id="tenant-1",
            model_type=ModelType.LLM,
            provider_name="chosen-provider",
            model_name="chosen-model",
        )
        sqlite_session.add(saved_default)
        sqlite_session.commit()
        commands, manager, _configurations = onboarding

        commands.initialize_default_llm("tenant-1")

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
        onboarding: tuple[ProviderCommands, _RecordingProviderManager, _RecordingConfigurations],
    ) -> None:
        commands, _manager, configurations = onboarding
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
            commands.initialize_default_llm("tenant-1")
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
        sqlite_session: Session,
        sqlite_engine: Engine,
        onboarding: tuple[ProviderCommands, _RecordingProviderManager, _RecordingConfigurations],
    ) -> None:
        commands, _manager, configurations = onboarding
        configurations.models = [_build_available_llm("gpt-4o-mini")]
        with sqlite_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_default_model BEFORE INSERT ON tenant_default_models "
                "BEGIN SELECT RAISE(ABORT, 'default model write rejected'); END"
            )

        with pytest.raises(IntegrityError, match="default model write rejected"):
            commands.initialize_default_llm("tenant-1")

        assert sqlite_session.query(TenantDefaultModel).count() == 0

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
            configurations.models = [_build_available_llm("gpt-4o")]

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
