"""Credential and model writes bound to a workspace runtime snapshot and short sessions."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from json import JSONDecodeError
from typing import Any

from sqlalchemy import String, func, literal, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import BindParameter

from constants import HIDDEN_VALUE
from core.entities.provider_configuration import ProviderConfiguration
from core.helper import encrypter
from core.helper.model_provider_cache import (
    ProviderCredentialsCache,
    ProviderCredentialsCacheType,
)
from domain.plugins.model_credentials import configured_provider_names, secret_variables
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.entities.provider_entities import (
    CredentialFormSchema,
)
from libs.datetime_utils import naive_utc_now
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
from repositories.credentials.query_repository import CredentialQueryRepository
from repositories.model_provider.locking import lock_model_settings

logger = logging.getLogger(__name__)


def _model_type_db_values(model_type: ModelType) -> tuple[str, ...]:
    """Return DB values that may represent ``model_type`` after pre-1.15 upgrades.

    SQL equality against the canonical value misses unmigrated rows, so legacy
    lookups need to match both the current and provider-native spellings.
    """
    values = [model_type.value]
    origin = model_type.to_origin_model_type()
    if origin not in values:
        values.append(origin)
    return tuple(values)


def _model_type_db_literals(model_type: ModelType) -> tuple[BindParameter[str], ...]:
    """Return string-typed literals for legacy-aware model type filters.

    ``EnumText`` rejects legacy spellings during normal binding so they cannot
    be written back. Explicit string literals bypass that bind processor only
    for compatibility lookups of rows that predate the canonical enum values.
    """
    return tuple(literal(value, type_=String) for value in _model_type_db_values(model_type))


@dataclass(frozen=True)
class ModelFlags:
    enabled: bool
    load_balancing_enabled: bool


class ProviderSettingsRepository:
    """The runtime snapshot identifies the provider. Never keep a session across plugin validation."""

    def __init__(self, configuration: ProviderConfiguration, sessions: sessionmaker[Session]) -> None:
        self.configuration = configuration
        self.tenant_id = configuration.tenant_id
        self.provider = configuration.provider
        self._sessions = sessions

    @contextmanager
    def _write(self) -> Generator[tuple[Session, list[tuple[str, ProviderCredentialsCacheType]]]]:
        """Commit the whole change before evicting secrets from the shared cache."""
        invalidations: list[tuple[str, ProviderCredentialsCacheType]] = []
        with self._sessions.begin() as session:
            lock_model_settings(session, self.tenant_id)
            yield session, invalidations
        for identity_id, cache_type in invalidations:
            ProviderCredentialsCache(tenant_id=self.tenant_id, identity_id=identity_id, cache_type=cache_type).delete()

    def _get_provider_record(self, session: Session) -> Provider | None:
        """
        Get custom provider record.
        """
        stmt = select(Provider).where(
            Provider.tenant_id == self.tenant_id,
            Provider.provider_type == ProviderType.CUSTOM,
            Provider.provider_name.in_(configured_provider_names(self.provider.provider)),
        )

        return session.execute(stmt).scalar_one_or_none()

    def _stored_provider_credentials(self, credential_id: str) -> str | None:
        return CredentialQueryRepository(session_factory=self._sessions).get_model_credential_config(
            workspace_id=self.tenant_id,
            providers=configured_provider_names(self.provider.provider),
            credential_id=credential_id,
        )

    def _get_specific_provider_credential(self, credential_id: str) -> dict[str, Any] | None:
        """
        Get a specific provider credential by ID.
        :param credential_id: Credential ID
        :return:
        """
        # Extract secret variables from provider credential schema
        credential_secret_variables = secret_variables(
            self.provider.provider_credential_schema.credential_form_schemas
            if self.provider.provider_credential_schema
            else []
        )

        encrypted_config = self._stored_provider_credentials(credential_id)
        if not encrypted_config:
            raise ValueError(f"Credential with id {credential_id} not found.")

        try:
            credentials = json.loads(encrypted_config)
        except JSONDecodeError:
            credentials = {}

        # Decrypt secret variables
        for key in credential_secret_variables:
            if key in credentials and credentials[key] is not None:
                try:
                    credentials[key] = encrypter.decrypt_token(tenant_id=self.tenant_id, token=credentials[key])
                except Exception:
                    logger.exception("Failed to decrypt credential secret variable %s", key)

        return self.obfuscated_credentials(
            credentials=credentials,
            credential_form_schemas=self.provider.provider_credential_schema.credential_form_schemas
            if self.provider.provider_credential_schema
            else [],
        )

    def _check_provider_credential_name_exists(
        self, credential_name: str, session: Session, exclude_id: str | None = None
    ) -> bool:
        """
        not allowed same name when create or update a credential
        """
        stmt = select(ProviderCredential.id).where(
            ProviderCredential.tenant_id == self.tenant_id,
            ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            ProviderCredential.credential_name == credential_name,
        )
        if exclude_id:
            stmt = stmt.where(ProviderCredential.id != exclude_id)
        return session.execute(stmt).scalar_one_or_none() is not None

    def get_provider_credential(self, credential_id: str | None = None) -> dict[str, Any] | None:
        """
        Get provider credentials.

        :param credential_id: if provided, return the specified credential
        :return:
        """
        if credential_id:
            return self._get_specific_provider_credential(credential_id)

        # Default behavior: return current active provider credentials
        credentials = (
            self.configuration.custom_configuration.provider.credentials
            if self.configuration.custom_configuration.provider
            else {}
        )

        return self.obfuscated_credentials(
            credentials=credentials,
            credential_form_schemas=self.provider.provider_credential_schema.credential_form_schemas
            if self.provider.provider_credential_schema
            else [],
        )

    def validate_provider_credentials(self, credentials: dict[str, Any], credential_id: str = ""):
        """
        Validate custom credentials.
        :param credentials: provider credentials
        :param credential_id: (Optional)If provided, can use existing credential's hidden api key to validate
        :return:
        """
        provider_credential_secret_variables = secret_variables(
            self.provider.provider_credential_schema.credential_form_schemas
            if self.provider.provider_credential_schema
            else []
        )

        if credential_id:
            encrypted_config = self._stored_provider_credentials(credential_id)
            try:
                if encrypted_config and not encrypted_config.startswith("{"):
                    original_credentials = {"openai_api_key": encrypted_config}
                else:
                    original_credentials = json.loads(encrypted_config) if encrypted_config else {}
            except JSONDecodeError:
                original_credentials = {}

            for key, value in credentials.items():
                if key in provider_credential_secret_variables:
                    if value == HIDDEN_VALUE and key in original_credentials:
                        credentials[key] = encrypter.decrypt_token(
                            tenant_id=self.tenant_id, token=original_credentials[key]
                        )

        model_provider_factory = self.configuration.get_model_provider_factory()
        validated_credentials = model_provider_factory.provider_credentials_validate(
            provider=self.provider.provider, credentials=credentials
        )

        for key, value in validated_credentials.items():
            if key in provider_credential_secret_variables and isinstance(value, str):
                validated_credentials[key] = encrypter.encrypt_token(self.tenant_id, value)

        return validated_credentials

    def _generate_provider_credential_name(self, session) -> str:
        """
        Generate a unique credential name for provider.
        :return: credential name
        """
        return self._generate_next_api_key_name(
            session=session,
            query_factory=lambda: select(ProviderCredential).where(
                ProviderCredential.tenant_id == self.tenant_id,
                ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            ),
        )

    def _generate_custom_model_credential_name(self, model: str, model_type: ModelType, session) -> str:
        """
        Generate a unique credential name for custom model.
        :return: credential name
        """
        return self._generate_next_api_key_name(
            session=session,
            query_factory=lambda: select(ProviderModelCredential).where(
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type == model_type,
            ),
        )

    def _generate_next_api_key_name(self, session, query_factory) -> str:
        """
        Generate next available API KEY name by finding the highest numbered suffix.
        :param session: database session
        :param query_factory: function that returns the SQLAlchemy query
        :return: next available API KEY name
        """
        try:
            stmt = query_factory()
            credential_records = session.execute(stmt).scalars().all()

            if not credential_records:
                return "API KEY 1"

            # Extract numbers from API KEY pattern using list comprehension
            pattern = re.compile(r"^API KEY\s+(\d+)$")
            numbers = [
                int(match.group(1))
                for cr in credential_records
                if cr.credential_name and (match := pattern.match(cr.credential_name.strip()))
            ]

            # Return next sequential number
            next_number = max(numbers, default=0) + 1
            return f"API KEY {next_number}"

        except Exception:
            logger.warning("Error generating next credential name", exc_info=True)
            return "API KEY 1"

    def _invalidate_provider_configuration_cache(
        self,
        *,
        provider_models: bool = False,
        preferred_model_providers: bool = False,
        provider_model_settings: bool = False,
        provider_model_credentials: bool = False,
        provider_credentials: bool = False,
        provider_load_balancing_configs: bool = False,
    ) -> None:
        """Invalidate tenant-scoped provider snapshots after committing configuration writes."""
        from core.provider_manager import ProviderConfigurationCacheSource, ProviderManager

        sources: list[ProviderConfigurationCacheSource] = []
        if provider_models:
            sources.append(ProviderConfigurationCacheSource.PROVIDER_MODELS)
        if preferred_model_providers:
            sources.append(ProviderConfigurationCacheSource.PREFERRED_MODEL_PROVIDERS)
        if provider_model_settings:
            sources.append(ProviderConfigurationCacheSource.PROVIDER_MODEL_SETTINGS)
        if provider_model_credentials:
            sources.append(ProviderConfigurationCacheSource.PROVIDER_MODEL_CREDENTIALS)
        if provider_credentials:
            sources.append(ProviderConfigurationCacheSource.PROVIDER_CREDENTIALS)
        if provider_load_balancing_configs:
            sources.append(ProviderConfigurationCacheSource.PROVIDER_LOAD_BALANCING_CONFIGS)

        if not sources:
            logger.warning("No provider configuration cache source selected for invalidation")
            return

        ProviderManager.invalidate_configurations_cache(self.tenant_id, sources=sources)

    def create_provider_credential(self, credentials: dict[str, Any], credential_name: str | None) -> str:
        """
        Add custom provider credentials.
        :param credentials: provider credentials
        :param credential_name: credential name
        :return:
        """
        with self._sessions() as pre_session:
            if credential_name:
                if self._check_provider_credential_name_exists(credential_name=credential_name, session=pre_session):
                    raise ValueError(f"Credential with name '{credential_name}' already exists.")
            else:
                credential_name = self._generate_provider_credential_name(pre_session)

        credentials = self.validate_provider_credentials(credentials=credentials)

        preferred_model_providers_changed = False
        with self._write() as (session, invalidations):
            if credential_name:
                if self._check_provider_credential_name_exists(credential_name=credential_name, session=session):
                    raise ValueError(f"Credential with name '{credential_name}' already exists.")
            provider_record = self._get_provider_record(session)
            new_record = ProviderCredential(
                tenant_id=self.tenant_id,
                provider_name=self.provider.provider,
                encrypted_config=json.dumps(credentials),
                credential_name=credential_name,
            )
            session.add(new_record)
            session.flush()
            new_credential_id = new_record.id

            if not provider_record:
                provider_record = Provider(
                    tenant_id=self.tenant_id,
                    provider_name=self.provider.provider,
                    provider_type=ProviderType.CUSTOM,
                    is_valid=True,
                    credential_id=new_record.id,
                )
                session.add(provider_record)
                session.flush()

                invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))

                preferred_model_providers_changed = self.switch_preferred_provider_type(
                    provider_type=ProviderType.CUSTOM, session=session
                )
            else:
                provider_record.is_valid = True

                if provider_record.credential_id is None:
                    provider_record.credential_id = new_record.id
                    provider_record.updated_at = naive_utc_now()

                    invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))

                    preferred_model_providers_changed = self.switch_preferred_provider_type(
                        provider_type=ProviderType.CUSTOM, session=session
                    )

        self._invalidate_provider_configuration_cache(
            preferred_model_providers=preferred_model_providers_changed,
            provider_credentials=True,
        )
        return new_credential_id

    def update_provider_credential(
        self,
        credentials: dict[str, Any],
        credential_id: str,
        credential_name: str | None,
    ):
        """
        update a saved provider credential (by credential_id).

        :param credentials: provider credentials
        :param credential_id: credential id
        :param credential_name: credential name
        :return:
        """
        with self._sessions() as pre_session:
            if credential_name and self._check_provider_credential_name_exists(
                credential_name=credential_name, session=pre_session, exclude_id=credential_id
            ):
                raise ValueError(f"Credential with name '{credential_name}' already exists.")

        credentials = self.validate_provider_credentials(credentials=credentials, credential_id=credential_id)

        with self._write() as (session, invalidations):
            if credential_name and self._check_provider_credential_name_exists(
                credential_name=credential_name, session=session, exclude_id=credential_id
            ):
                raise ValueError(f"Credential with name '{credential_name}' already exists.")
            provider_record = self._get_provider_record(session)
            stmt = select(ProviderCredential).where(
                ProviderCredential.id == credential_id,
                ProviderCredential.tenant_id == self.tenant_id,
                ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            )

            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")
            credential_record.encrypted_config = json.dumps(credentials)
            credential_record.updated_at = naive_utc_now()
            if credential_name:
                credential_record.credential_name = credential_name

            if provider_record and provider_record.credential_id == credential_id:
                invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))

            updated_ids = self._update_load_balancing_configs_with_credential(
                credential_id=credential_id,
                credential_record=credential_record,
                credential_source=CredentialSourceType.PROVIDER,
                session=session,
            )
            invalidations.extend(
                (config_id, ProviderCredentialsCacheType.LOAD_BALANCING_MODEL) for config_id in updated_ids
            )
        self._invalidate_provider_configuration_cache(
            provider_credentials=True,
            provider_load_balancing_configs=bool(updated_ids),
        )

    def _update_load_balancing_configs_with_credential(
        self,
        credential_id: str,
        credential_record: ProviderCredential | ProviderModelCredential,
        credential_source: str,
        session: Session,
    ) -> list[str]:
        """
        Update load balancing configurations that reference the given credential_id.

        :param credential_id: credential id
        :param credential_record: the encrypted_config and credential_name
        :param credential_source: the credential comes from the provider_credential(`provider`)
            or the provider_model_credential(`custom_model`)
        :param session: the database session
        :return:
        """
        stmt = select(LoadBalancingModelConfig).where(
            LoadBalancingModelConfig.tenant_id == self.tenant_id,
            LoadBalancingModelConfig.provider_name.in_(configured_provider_names(self.provider.provider)),
            LoadBalancingModelConfig.credential_id == credential_id,
            LoadBalancingModelConfig.credential_source_type == credential_source,
        )
        updated_ids = []
        for lb_config in session.scalars(stmt):
            lb_config.encrypted_config = credential_record.encrypted_config
            lb_config.name = credential_record.credential_name
            lb_config.updated_at = naive_utc_now()
            updated_ids.append(lb_config.id)
        return updated_ids

    def delete_provider_credential(self, credential_id: str):
        """
        Delete a saved provider credential (by credential_id).

        :param credential_id: credential id
        :return:
        """
        preferred_model_providers_changed = False
        load_balancing_configs_changed = False
        with self._write() as (session, invalidations):
            stmt = select(ProviderCredential).where(
                ProviderCredential.id == credential_id,
                ProviderCredential.tenant_id == self.tenant_id,
                ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            )

            # Get the credential record to update
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")

            # Check if this credential is used in load balancing configs
            lb_stmt = select(LoadBalancingModelConfig).where(
                LoadBalancingModelConfig.tenant_id == self.tenant_id,
                LoadBalancingModelConfig.provider_name.in_(configured_provider_names(self.provider.provider)),
                LoadBalancingModelConfig.credential_id == credential_id,
                LoadBalancingModelConfig.credential_source_type == CredentialSourceType.PROVIDER,
            )
            lb_configs_using_credential = session.execute(lb_stmt).scalars().all()
            load_balancing_configs_changed = bool(lb_configs_using_credential)
            for lb_config in lb_configs_using_credential:
                invalidations.append((lb_config.id, ProviderCredentialsCacheType.LOAD_BALANCING_MODEL))
                session.delete(lb_config)

            # Check if this is the currently active credential
            provider_record = self._get_provider_record(session)

            # Check available credentials count BEFORE deleting
            # if this is the last credential, we need to delete the provider record
            count_stmt = select(func.count(ProviderCredential.id)).where(
                ProviderCredential.tenant_id == self.tenant_id,
                ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            )
            available_credentials_count = session.execute(count_stmt).scalar() or 0
            session.delete(credential_record)

            if provider_record and available_credentials_count <= 1:
                # If all credentials are deleted, delete the provider record
                session.delete(provider_record)

                invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))
                preferred_model_providers_changed = self.switch_preferred_provider_type(
                    provider_type=ProviderType.SYSTEM, session=session
                )
            elif provider_record and provider_record.credential_id == credential_id:
                provider_record.credential_id = None
                provider_record.updated_at = naive_utc_now()

                invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))
                preferred_model_providers_changed = self.switch_preferred_provider_type(
                    provider_type=ProviderType.SYSTEM, session=session
                )

        self._invalidate_provider_configuration_cache(
            preferred_model_providers=preferred_model_providers_changed,
            provider_credentials=True,
            provider_load_balancing_configs=load_balancing_configs_changed,
        )

    def switch_active_provider_credential(self, credential_id: str):
        """
        Switch active provider credential (copy the selected one into current active snapshot).

        :param credential_id: credential id
        :return:
        """
        preferred_model_providers_changed = False
        with self._write() as (session, invalidations):
            stmt = select(ProviderCredential).where(
                ProviderCredential.id == credential_id,
                ProviderCredential.tenant_id == self.tenant_id,
                ProviderCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            )
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")

            provider_record = self._get_provider_record(session)
            if not provider_record:
                raise ValueError("Provider record not found.")

            provider_record.credential_id = credential_record.id
            provider_record.updated_at = naive_utc_now()

            invalidations.append((provider_record.id, ProviderCredentialsCacheType.PROVIDER))
            preferred_model_providers_changed = self.switch_preferred_provider_type(
                ProviderType.CUSTOM, session=session
            )
        if preferred_model_providers_changed:
            self._invalidate_provider_configuration_cache(preferred_model_providers=True)

    def _get_custom_model_record(
        self,
        model_type: ModelType,
        model: str,
        session: Session,
    ) -> ProviderModel | None:
        """
        Get custom model credentials.
        """
        # get provider model

        provider_names = configured_provider_names(self.provider.provider)
        stmt = select(ProviderModel).where(
            ProviderModel.tenant_id == self.tenant_id,
            ProviderModel.provider_name.in_(provider_names),
            ProviderModel.model_name == model,
            ProviderModel.model_type.in_(_model_type_db_literals(model_type)),
        )

        return session.execute(stmt).scalar_one_or_none()

    def _get_specific_custom_model_credential(
        self, model_type: ModelType, model: str, credential_id: str
    ) -> dict[str, Any] | None:
        """
        Get a specific provider credential by ID.
        :param credential_id: Credential ID
        :return:
        """
        model_credential_secret_variables = secret_variables(
            self.provider.model_credential_schema.credential_form_schemas
            if self.provider.model_credential_schema
            else []
        )

        with self._sessions() as session:
            stmt = select(
                ProviderModelCredential.id,
                ProviderModelCredential.credential_name,
                ProviderModelCredential.encrypted_config,
            ).where(
                ProviderModelCredential.id == credential_id,
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type.in_(_model_type_db_literals(model_type)),
            )
            record = session.execute(stmt).one_or_none()
            if not record or not record.encrypted_config:
                raise ValueError(f"Credential with id {credential_id} not found.")
            current_credential_id, current_credential_name, ciphertext = record

        try:
            credentials = json.loads(ciphertext)
        except JSONDecodeError:
            credentials = {}

        # Decrypt secret variables
        for key in model_credential_secret_variables:
            if key in credentials and credentials[key] is not None:
                try:
                    credentials[key] = encrypter.decrypt_token(tenant_id=self.tenant_id, token=credentials[key])
                except Exception:
                    logger.exception("Failed to decrypt model credential secret variable %s", key)

        credentials = self.obfuscated_credentials(
            credentials=credentials,
            credential_form_schemas=self.provider.model_credential_schema.credential_form_schemas
            if self.provider.model_credential_schema
            else [],
        )

        return {
            "current_credential_id": current_credential_id,
            "current_credential_name": current_credential_name,
            "credentials": credentials,
        }

    def _check_custom_model_credential_name_exists(
        self, model_type: ModelType, model: str, credential_name: str, session: Session, exclude_id: str | None = None
    ) -> bool:
        """
        not allowed same name when create or update a credential
        """
        stmt = select(ProviderModelCredential).where(
            ProviderModelCredential.tenant_id == self.tenant_id,
            ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
            ProviderModelCredential.model_name == model,
            ProviderModelCredential.model_type == model_type,
            ProviderModelCredential.credential_name == credential_name,
        )
        if exclude_id:
            stmt = stmt.where(ProviderModelCredential.id != exclude_id)
        return session.execute(stmt).scalar_one_or_none() is not None

    def get_custom_model_credential(
        self, model_type: ModelType, model: str, credential_id: str | None
    ) -> dict[str, Any] | None:
        """
        Get custom model credentials.

        :param model_type: model type
        :param model: model name
        :return:
        """
        # If credential_id is provided, return the specific credential
        if credential_id:
            return self._get_specific_custom_model_credential(
                model_type=model_type, model=model, credential_id=credential_id
            )

        for model_configuration in self.configuration.custom_configuration.models:
            if (
                model_configuration.model_type == model_type
                and model_configuration.model == model
                and model_configuration.credentials
            ):
                current_credential_id = model_configuration.current_credential_id
                current_credential_name = model_configuration.current_credential_name

                credentials = self.obfuscated_credentials(
                    credentials=model_configuration.credentials,
                    credential_form_schemas=self.provider.model_credential_schema.credential_form_schemas
                    if self.provider.model_credential_schema
                    else [],
                )
                return {
                    "current_credential_id": current_credential_id,
                    "current_credential_name": current_credential_name,
                    "credentials": credentials,
                }
        return None

    def validate_custom_model_credentials(
        self,
        model_type: ModelType,
        model: str,
        credentials: dict[str, Any],
        credential_id: str = "",
    ):
        """
        Validate custom model credentials.

        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :param credential_id: (Optional)If provided, can use existing credential's hidden api key to validate
        :return:
        """
        provider_credential_secret_variables = secret_variables(
            self.provider.model_credential_schema.credential_form_schemas
            if self.provider.model_credential_schema
            else []
        )

        if credential_id:
            with self._sessions() as session:
                try:
                    stmt = select(ProviderModelCredential).where(
                        ProviderModelCredential.id == credential_id,
                        ProviderModelCredential.tenant_id == self.tenant_id,
                        ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                        ProviderModelCredential.model_name == model,
                        ProviderModelCredential.model_type == model_type,
                    )
                    credential_record = session.execute(stmt).scalar_one_or_none()
                    original_credentials = (
                        json.loads(credential_record.encrypted_config)
                        if credential_record and credential_record.encrypted_config
                        else {}
                    )
                except JSONDecodeError:
                    original_credentials = {}

            for key, value in credentials.items():
                if key in provider_credential_secret_variables:
                    if value == HIDDEN_VALUE and key in original_credentials:
                        credentials[key] = encrypter.decrypt_token(
                            tenant_id=self.tenant_id, token=original_credentials[key]
                        )

        model_provider_factory = self.configuration.get_model_provider_factory()
        validated_credentials = model_provider_factory.model_credentials_validate(
            provider=self.provider.provider, model_type=model_type, model=model, credentials=credentials
        )

        for key, value in validated_credentials.items():
            if key in provider_credential_secret_variables and isinstance(value, str):
                validated_credentials[key] = encrypter.encrypt_token(self.tenant_id, value)

        return validated_credentials

    def create_custom_model_credential(
        self, model_type: ModelType, model: str, credentials: dict[str, Any], credential_name: str | None
    ) -> str:
        """
        Create a custom model credential.

        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :return:
        """
        with self._sessions() as pre_session:
            if credential_name:
                if self._check_custom_model_credential_name_exists(
                    model=model, model_type=model_type, credential_name=credential_name, session=pre_session
                ):
                    raise ValueError(f"Model credential with name '{credential_name}' already exists for {model}.")
            else:
                credential_name = self._generate_custom_model_credential_name(
                    model=model, model_type=model_type, session=pre_session
                )

        credentials = self.validate_custom_model_credentials(
            model_type=model_type, model=model, credentials=credentials
        )

        with self._write() as (session, invalidations):
            if credential_name:
                if self._check_custom_model_credential_name_exists(
                    model=model, model_type=model_type, credential_name=credential_name, session=session
                ):
                    raise ValueError(f"Model credential with name '{credential_name}' already exists for {model}.")
            provider_model_record = self._get_custom_model_record(model_type=model_type, model=model, session=session)

            credential = ProviderModelCredential(
                tenant_id=self.tenant_id,
                provider_name=self.provider.provider,
                model_name=model,
                model_type=model_type,
                encrypted_config=json.dumps(credentials),
                credential_name=credential_name,
            )
            session.add(credential)
            session.flush()
            new_credential_id = credential.id

            if not provider_model_record:
                provider_model_record = ProviderModel(
                    tenant_id=self.tenant_id,
                    provider_name=self.provider.provider,
                    model_name=model,
                    model_type=model_type,
                    credential_id=credential.id,
                    is_valid=True,
                )
                session.add(provider_model_record)
                session.flush()

            invalidations.append((provider_model_record.id, ProviderCredentialsCacheType.MODEL))
        self._invalidate_provider_configuration_cache(
            provider_models=True,
            provider_model_credentials=True,
        )
        return new_credential_id

    def update_custom_model_credential(
        self,
        model_type: ModelType,
        model: str,
        credentials: dict[str, Any],
        credential_name: str | None,
        credential_id: str,
    ) -> None:
        """
        Update a custom model credential.

        :param model_type: model type
        :param model: model name
        :param credentials: model credentials dict
        :param credential_name: credential name
        :param credential_id: credential id
        :return:
        """
        with self._sessions() as pre_session:
            if credential_name and self._check_custom_model_credential_name_exists(
                model=model,
                model_type=model_type,
                credential_name=credential_name,
                session=pre_session,
                exclude_id=credential_id,
            ):
                raise ValueError(f"Model credential with name '{credential_name}' already exists for {model}.")

        credentials = self.validate_custom_model_credentials(
            model_type=model_type,
            model=model,
            credentials=credentials,
            credential_id=credential_id,
        )

        with self._write() as (session, invalidations):
            if credential_name and self._check_custom_model_credential_name_exists(
                model=model,
                model_type=model_type,
                credential_name=credential_name,
                session=session,
                exclude_id=credential_id,
            ):
                raise ValueError(f"Model credential with name '{credential_name}' already exists for {model}.")
            provider_model_record = self._get_custom_model_record(model_type=model_type, model=model, session=session)

            stmt = select(ProviderModelCredential).where(
                ProviderModelCredential.id == credential_id,
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type == model_type,
            )
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")

            credential_record.encrypted_config = json.dumps(credentials)
            credential_record.updated_at = naive_utc_now()
            if credential_name:
                credential_record.credential_name = credential_name

            if provider_model_record and provider_model_record.credential_id == credential_id:
                invalidations.append((provider_model_record.id, ProviderCredentialsCacheType.MODEL))

            updated_ids = self._update_load_balancing_configs_with_credential(
                credential_id=credential_id,
                credential_record=credential_record,
                credential_source=CredentialSourceType.CUSTOM_MODEL,
                session=session,
            )
            invalidations.extend(
                (config_id, ProviderCredentialsCacheType.LOAD_BALANCING_MODEL) for config_id in updated_ids
            )
        self._invalidate_provider_configuration_cache(
            provider_models=True,
            provider_model_credentials=True,
            provider_load_balancing_configs=bool(updated_ids),
        )

    def delete_custom_model_credential(self, model_type: ModelType, model: str, credential_id: str):
        """
        Delete a saved provider credential (by credential_id).

        :param credential_id: credential id
        :return:
        """
        load_balancing_configs_changed = False
        with self._write() as (session, invalidations):
            stmt = select(ProviderModelCredential).where(
                ProviderModelCredential.id == credential_id,
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type.in_(_model_type_db_literals(model_type)),
            )
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                fallback_stmt = select(ProviderModelCredential).where(
                    ProviderModelCredential.id == credential_id,
                    ProviderModelCredential.tenant_id == self.tenant_id,
                    ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                )
                credential_record = session.execute(fallback_stmt).scalar_one_or_none()
                if not credential_record:
                    raise ValueError("Credential record not found.")

                model = credential_record.model_name
                model_type = ModelType(credential_record.model_type)

            lb_stmt = select(LoadBalancingModelConfig).where(
                LoadBalancingModelConfig.tenant_id == self.tenant_id,
                LoadBalancingModelConfig.provider_name.in_(configured_provider_names(self.provider.provider)),
                LoadBalancingModelConfig.credential_id == credential_id,
                LoadBalancingModelConfig.credential_source_type == CredentialSourceType.CUSTOM_MODEL,
            )
            lb_configs_using_credential = session.execute(lb_stmt).scalars().all()
            load_balancing_configs_changed = bool(lb_configs_using_credential)

            for lb_config in lb_configs_using_credential:
                invalidations.append((lb_config.id, ProviderCredentialsCacheType.LOAD_BALANCING_MODEL))
                session.delete(lb_config)

            # Check if this is the currently active credential
            provider_model_record = self._get_custom_model_record(model_type, model, session=session)

            # Check available credentials count BEFORE deleting
            # if this is the last credential, we need to delete the custom model record
            count_stmt = select(func.count(ProviderModelCredential.id)).where(
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type.in_(_model_type_db_literals(model_type)),
            )
            available_credentials_count = session.execute(count_stmt).scalar() or 0
            session.delete(credential_record)

            model_credentials_cache_identity_id: str | None = None
            if provider_model_record and (
                available_credentials_count <= 1 or provider_model_record.credential_id == credential_id
            ):
                model_credentials_cache_identity_id = provider_model_record.id

            if provider_model_record and available_credentials_count <= 1:
                # If all credentials are deleted, delete the custom model record
                session.delete(provider_model_record)
            elif provider_model_record and provider_model_record.credential_id == credential_id:
                provider_model_record.credential_id = None
                provider_model_record.updated_at = naive_utc_now()

            if model_credentials_cache_identity_id:
                invalidations.append((model_credentials_cache_identity_id, ProviderCredentialsCacheType.MODEL))

        self._invalidate_provider_configuration_cache(
            provider_models=True,
            provider_model_credentials=True,
            provider_load_balancing_configs=load_balancing_configs_changed,
        )

    def add_model_credential_to_model(self, model_type: ModelType, model: str, credential_id: str):
        """
        if model list exist this custom model, switch the custom model credential.
        if model list not exist this custom model, use the credential to add a new custom model record.

        :param model_type: model type
        :param model: model name
        :param credential_id: credential id
        :return:
        """
        with self._write() as (session, invalidations):
            stmt = select(ProviderModelCredential).where(
                ProviderModelCredential.id == credential_id,
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type == model_type,
            )
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")

            # validate custom model config
            provider_model_record = self._get_custom_model_record(model_type=model_type, model=model, session=session)

            if not provider_model_record:
                # create provider model record
                provider_model_record = ProviderModel(
                    tenant_id=self.tenant_id,
                    provider_name=self.provider.provider,
                    model_name=model,
                    model_type=model_type,
                    is_valid=True,
                    credential_id=credential_id,
                )
            else:
                if provider_model_record.credential_id == credential_record.id:
                    raise ValueError("Can't add same credential")
                provider_model_record.credential_id = credential_record.id
                provider_model_record.updated_at = naive_utc_now()

                # clear cache
                invalidations.append((provider_model_record.id, ProviderCredentialsCacheType.MODEL))

            session.add(provider_model_record)
        self._invalidate_provider_configuration_cache(provider_models=True)

    def switch_custom_model_credential(self, model_type: ModelType, model: str, credential_id: str):
        """
        switch the custom model credential.

        :param model_type: model type
        :param model: model name
        :param credential_id: credential id
        :return:
        """
        with self._write() as (session, invalidations):
            stmt = select(ProviderModelCredential).where(
                ProviderModelCredential.id == credential_id,
                ProviderModelCredential.tenant_id == self.tenant_id,
                ProviderModelCredential.provider_name.in_(configured_provider_names(self.provider.provider)),
                ProviderModelCredential.model_name == model,
                ProviderModelCredential.model_type == model_type,
            )
            credential_record = session.execute(stmt).scalar_one_or_none()
            if not credential_record:
                raise ValueError("Credential record not found.")

            provider_model_record = self._get_custom_model_record(model_type=model_type, model=model, session=session)
            if not provider_model_record:
                raise ValueError("The custom model record not found.")

            provider_model_record.credential_id = credential_record.id
            provider_model_record.updated_at = naive_utc_now()
            session.add(provider_model_record)

            # clear cache
            invalidations.append((provider_model_record.id, ProviderCredentialsCacheType.MODEL))
        self._invalidate_provider_configuration_cache(provider_models=True)

    def delete_custom_model(self, model_type: ModelType, model: str):
        """
        Delete custom model.
        :param model_type: model type
        :param model: model name
        :return:
        """
        provider_models_changed = False
        with self._write() as (session, invalidations):
            # get provider model
            provider_model_record = self._get_custom_model_record(model_type=model_type, model=model, session=session)

            # delete provider model
            if provider_model_record:
                session.delete(provider_model_record)
                provider_models_changed = True

                invalidations.append((provider_model_record.id, ProviderCredentialsCacheType.MODEL))
        if provider_models_changed:
            self._invalidate_provider_configuration_cache(provider_models=True)

    def _get_provider_model_setting(
        self, model_type: ModelType, model: str, session: Session
    ) -> ProviderModelSetting | None:
        """
        Get provider model setting.
        """
        stmt = select(ProviderModelSetting).where(
            ProviderModelSetting.tenant_id == self.tenant_id,
            ProviderModelSetting.provider_name.in_(configured_provider_names(self.provider.provider)),
            ProviderModelSetting.model_type.in_(_model_type_db_literals(model_type)),
            ProviderModelSetting.model_name == model,
        )
        return session.execute(stmt).scalars().first()

    def get_provider_model_setting(self, model_type: ModelType, model: str) -> ModelFlags | None:
        with self._sessions() as session:
            row = self._get_provider_model_setting(model_type, model, session)
            return ModelFlags(row.enabled, row.load_balancing_enabled) if row else None

    def set_model_flags(
        self,
        model_type: ModelType,
        model: str,
        *,
        enabled: bool | None = None,
        load_balancing_enabled: bool | None = None,
    ) -> None:
        with self._sessions.begin() as session:
            lock_model_settings(session, self.tenant_id)
            if load_balancing_enabled:
                stmt = select(func.count(LoadBalancingModelConfig.id)).where(
                    LoadBalancingModelConfig.tenant_id == self.tenant_id,
                    LoadBalancingModelConfig.provider_name.in_(configured_provider_names(self.provider.provider)),
                    LoadBalancingModelConfig.model_type == model_type,
                    LoadBalancingModelConfig.model_name == model,
                )
                if (session.scalar(stmt) or 0) <= 1:
                    raise ValueError("Model load balancing configuration must be more than 1.")

            setting = self._get_provider_model_setting(model_type, model, session)
            if setting is None:
                setting = ProviderModelSetting(
                    tenant_id=self.tenant_id,
                    provider_name=self.provider.provider,
                    model_type=model_type,
                    model_name=model,
                )
                session.add(setting)
            else:
                setting.updated_at = naive_utc_now()
            if enabled is not None:
                setting.enabled = enabled
            if load_balancing_enabled is not None:
                setting.load_balancing_enabled = load_balancing_enabled

        self._invalidate_provider_configuration_cache(provider_model_settings=True)

    def switch_preferred_provider_type(self, provider_type: ProviderType, session: Session | None = None) -> bool:
        """
        Switch preferred provider type.
        :param provider_type:
        :return:
        """
        if provider_type == self.configuration.preferred_provider_type:
            return False

        if provider_type == ProviderType.SYSTEM and not self.configuration.system_configuration.enabled:
            return False

        def _switch(s: Session) -> bool:
            stmt = select(TenantPreferredModelProvider).where(
                TenantPreferredModelProvider.tenant_id == self.tenant_id,
                TenantPreferredModelProvider.provider_name.in_(configured_provider_names(self.provider.provider)),
            )
            preferred_model_provider = s.execute(stmt).scalars().first()

            if preferred_model_provider:
                preferred_model_provider.preferred_provider_type = provider_type
            else:
                preferred_model_provider = TenantPreferredModelProvider(
                    tenant_id=self.tenant_id,
                    provider_name=self.provider.provider,
                    preferred_provider_type=provider_type,
                )
                s.add(preferred_model_provider)
            s.flush()
            return True

        if session:
            return _switch(session)
        else:
            with self._sessions.begin() as session:
                lock_model_settings(session, self.tenant_id)
                changed = _switch(session)
            if changed:
                self._invalidate_provider_configuration_cache(preferred_model_providers=True)
            return changed

    @staticmethod
    def obfuscated_credentials(credentials: dict[str, Any], credential_form_schemas: list[CredentialFormSchema]):
        """
        Obfuscated credentials.

        :param credentials: credentials
        :param credential_form_schemas: credential form schemas
        :return:
        """
        # Get provider credential secret variables
        credential_secret_variables = secret_variables(credential_form_schemas)

        # Obfuscate provider credentials
        copy_credentials = credentials.copy()
        for key, value in copy_credentials.items():
            if key in credential_secret_variables:
                copy_credentials[key] = encrypter.obfuscated_token(value)

        return copy_credentials
