"""Validate workspace defaults against a single catalog before writing the selection."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import TenantDefaultModel
from repositories.model_provider.locking import lock_model_settings
from runtime_contracts.provider_entities import DefaultModelSetting

if TYPE_CHECKING:
    from adapters.model_catalog.models import ProviderConfigurations
    from core.provider_manager import ProviderManager


def default_model_query(tenant_id: str, model_type: ModelType) -> Select[tuple[TenantDefaultModel]]:
    """Scope the unique default to one workspace and model type. Only writers add a row lock."""
    return select(TenantDefaultModel).where(
        TenantDefaultModel.tenant_id == tenant_id, TenantDefaultModel.model_type == model_type
    )


def saved_default_model(session: Session, tenant_id: str, model_type: ModelType) -> tuple[str, str] | None:
    """Read the stored names in the caller's transaction, without discovery or initialization."""
    statement = default_model_query(tenant_id, model_type).with_only_columns(
        TenantDefaultModel.provider_name, TenantDefaultModel.model_name
    )
    row = session.execute(statement).one_or_none()
    return (row.provider_name, row.model_name) if row is not None else None


def load_saved_default_model(
    sessions: sessionmaker[Session], tenant_id: str, model_type: ModelType
) -> tuple[str, str] | None:
    """Release the caller's connection before it discovers available provider models."""
    with sessions() as session:
        return saved_default_model(session, tenant_id, model_type)


class ModelDefaultsRepository:
    def __init__(self, manager: ProviderManager, sessions: sessionmaker[Session]) -> None:
        self._manager = manager
        self._session_maker = sessions

    def initialize_default_llm(self, tenant_id: str, provider: str, model: str) -> bool:
        """Commit a discovered LLM only if no explicit selection won the race during discovery."""
        try:
            with self._session_maker.begin() as session:
                lock_model_settings(session, tenant_id)
                if saved_default_model(session, tenant_id, ModelType.LLM) is not None:
                    return False
                session.add(
                    TenantDefaultModel(
                        tenant_id=tenant_id, model_type=ModelType.LLM, provider_name=provider, model_name=model
                    )
                )
        except IntegrityError:
            # An independently committed selection can also win the unique constraint.
            if load_saved_default_model(self._session_maker, tenant_id, ModelType.LLM) is None:
                raise
            return False
        return True

    def update_default_model_record(self, tenant_id: str, model_type: ModelType, provider: str, model: str) -> None:
        """
        Update default model record.

        :param tenant_id: workspace id
        :param model_type: model type
        :param provider: provider name
        :param model: model name
        :return:
        """
        provider_configurations = self._manager.get_configurations(tenant_id)
        self._validate_default_model(provider_configurations, model_type, provider, model)
        with self._session_maker.begin() as session:
            lock_model_settings(session, tenant_id)
            default_model = session.scalar(default_model_query(tenant_id, model_type).with_for_update())

            # create or update TenantDefaultModel record
            if default_model:
                # update default model
                default_model.provider_name = provider
                default_model.model_name = model
            else:
                # create default model
                default_model = TenantDefaultModel(
                    tenant_id=tenant_id,
                    model_type=model_type,
                    provider_name=provider,
                    model_name=model,
                )
                session.add(default_model)

    def replace_default_model_records(self, tenant_id: str, model_settings: Sequence[DefaultModelSetting]) -> None:
        """Replace a tenant's defaults atomically, deleting model types omitted from the settings."""
        if model_settings:
            provider_configurations = self._manager.get_configurations(tenant_id)
            # Provider resolution can perform external I/O, so validate before opening the write transaction.
            for setting in model_settings:
                self._validate_default_model(
                    provider_configurations, setting.model_type, setting.provider, setting.model
                )

        settings_by_type = {setting.model_type: setting for setting in model_settings}
        with self._session_maker.begin() as session:
            lock_model_settings(session, tenant_id)
            default_models = session.scalars(
                select(TenantDefaultModel).where(TenantDefaultModel.tenant_id == tenant_id).with_for_update()
            )
            for default_model in default_models:
                replacement = settings_by_type.pop(default_model.model_type, None)
                if replacement is None:
                    session.delete(default_model)
                else:
                    default_model.provider_name = replacement.provider
                    default_model.model_name = replacement.model

            session.add_all(
                TenantDefaultModel(
                    tenant_id=tenant_id,
                    model_type=setting.model_type,
                    provider_name=setting.provider,
                    model_name=setting.model,
                )
                for setting in settings_by_type.values()
            )

    @staticmethod
    def _validate_default_model(
        provider_configurations: ProviderConfigurations, model_type: ModelType, provider: str, model: str
    ) -> None:
        """Resolve the selected provider's alias and reject unavailable pairs before any default is written."""
        selected = provider_configurations.get(provider)
        if selected is None:
            raise ValueError(f"Provider {provider} does not exist.")

        available_models = provider_configurations.get_models(
            provider=selected.provider.provider, model_type=model_type, only_active=True
        )
        if not any(entry.model == model for entry in available_models):
            raise ValueError(f"Model {model} does not exist.")
