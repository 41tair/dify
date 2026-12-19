import contextlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from pydantic import ConfigDict, RootModel, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from constants import HIDDEN_VALUE
from core.db.session_factory import get_session_maker
from core.entities.provider_configuration import ProviderConfiguration
from core.helper import encrypter
from core.helper.model_provider_cache import (
    ProviderCredentialsCache,
    ProviderCredentialsCacheType,
)
from core.model_manager import LBModelManager
from core.plugin.impl.model_runtime_factory import (
    PluginModelAssembly,
    create_plugin_model_assembly,
    create_plugin_provider_manager,
)
from core.provider_manager import ProviderConfigurationCacheSource, ProviderManager
from domain.plugins.model_credentials import secret_variables
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.entities.provider_entities import (
    CredentialFormSchema,
    ModelCredentialSchema,
    ProviderCredentialSchema,
)
from graphon.model_runtime.model_providers.model_provider_factory import ModelProviderFactory
from libs.datetime_utils import naive_utc_now
from models.enums import CredentialSourceType
from models.provider import LoadBalancingModelConfig, ProviderCredential, ProviderModelCredential
from repositories.model_provider.configuration import ProviderSettingsRepository
from repositories.model_provider.locking import lock_model_settings
from services.model_provider.settings import LoadBalancingConfigSummaryDict

logger = logging.getLogger(__name__)


class LoadBalancingCredentials(RootModel[dict[str, str | bool]]):
    """Provider-defined credentials for one load-balancing config.

    Keys come from the provider or model credential schema, not from this service.
    Text, secret, select, and radio fields are strings. Switch fields are booleans.
    That is the mapping graphon's credential validator produces (``dict[str, str | bool]``).
    Strict mode keeps JSON numbers from being coerced into booleans.
    """

    model_config = ConfigDict(strict=True)

    def string_value(self, key: str) -> str | None:
        """Return a text or secret field. Switch booleans are not strings."""
        value = self.root.get(key)
        if isinstance(value, str):
            return value
        return None

    def set(self, key: str, value: str | bool) -> None:
        self.root[key] = value


def _decode_encrypted_config(encrypted_config: str | None) -> LoadBalancingCredentials:
    """Decode a stored load balancing ``encrypted_config``.

    Missing, malformed, non-object, and non ``str | bool`` payloads all decode to empty
    credentials so that one corrupted row cannot break listing or editing the other configs.
    """
    if not encrypted_config:
        return LoadBalancingCredentials({})
    try:
        return LoadBalancingCredentials.model_validate_json(encrypted_config)
    except ValidationError:
        return LoadBalancingCredentials({})


type LoadBalancingCredentialInput = LoadBalancingCredentials | Mapping[str, str | bool]


class LoadBalancingTokenCipher(Protocol):
    """Encrypts and decrypts secret credential values for one tenant."""

    def encrypt_token(self, tenant_id: str, token: str) -> str: ...

    def decrypt_token(self, tenant_id: str, token: str) -> str: ...


class _EncrypterTokenCipher:
    def __init__(
        self,
        encrypt_token: Callable[[str, str], str] = encrypter.encrypt_token,
        decrypt_token: Callable[[str, str], str] = encrypter.decrypt_token,
    ) -> None:
        self._encrypt_token = encrypt_token
        self._decrypt_token = decrypt_token

    def encrypt_token(self, tenant_id: str, token: str) -> str:
        return self._encrypt_token(tenant_id, token)

    def decrypt_token(self, tenant_id: str, token: str) -> str:
        return self._decrypt_token(tenant_id, token)


def encrypter_token_cipher(
    encrypt_token: Callable[[str, str], str] = encrypter.encrypt_token,
    decrypt_token: Callable[[str, str], str] = encrypter.decrypt_token,
) -> LoadBalancingTokenCipher:
    """Build the production cipher, optionally with different encrypt and decrypt functions."""
    return _EncrypterTokenCipher(encrypt_token=encrypt_token, decrypt_token=decrypt_token)


_DEFAULT_TOKEN_CIPHER = encrypter_token_cipher()


def _parse_submitted_credentials(raw: LoadBalancingCredentialInput) -> LoadBalancingCredentials:
    """Parse credentials submitted by a caller into :class:`LoadBalancingCredentials`.

    Already-parsed values are copied. Anything that is not a ``str | bool`` mapping is rejected.
    """
    if isinstance(raw, LoadBalancingCredentials):
        return LoadBalancingCredentials.model_validate(dict(raw.root))
    try:
        return LoadBalancingCredentials.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("Invalid load balancing config credentials") from exc


def _obfuscated_credentials(
    credentials: LoadBalancingCredentials,
    credential_form_schemas: list[CredentialFormSchema],
) -> dict[str, str | bool]:
    """Mask secret fields and parse the obfuscated mapping back into the credential shape."""
    obfuscated = ProviderSettingsRepository.obfuscated_credentials(
        credentials=dict(credentials.root),
        credential_form_schemas=credential_form_schemas,
    )
    return LoadBalancingCredentials.model_validate(obfuscated).root


@dataclass(frozen=True, slots=True)
class _StoredConfig:
    id: str
    name: str
    encrypted_config: str | None
    credential_id: str | None
    enabled: bool

    @classmethod
    def from_record(cls, record: LoadBalancingModelConfig) -> "_StoredConfig":
        return cls(record.id, record.name, record.encrypted_config, record.credential_id, record.enabled)


class ModelLoadBalancingRepository:
    def __init__(
        self,
        provider_manager: ProviderManager | None = None,
        *,
        model_assembly: PluginModelAssembly | None = None,
        sessions: sessionmaker[Session] | None = None,
        token_cipher: LoadBalancingTokenCipher = _DEFAULT_TOKEN_CIPHER,
    ) -> None:
        self._sessions = sessions or get_session_maker()
        self._provider_manager = provider_manager
        self._model_assembly = model_assembly
        self._token_cipher = token_cipher

    def _get_provider_manager(self, tenant_id: str) -> ProviderManager:
        if self._provider_manager is not None:
            return self._provider_manager
        return create_plugin_provider_manager(tenant_id=tenant_id)

    def enable_model_load_balancing(self, tenant_id: str, provider: str, model: str, model_type: str):
        """
        enable model load balancing.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :return:
        """
        # Get all provider configurations of the current workspace
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)

        # Get provider configuration
        provider_configuration = provider_configurations.get(provider)
        if not provider_configuration:
            raise ValueError(f"Provider {provider} does not exist.")

        # Enable model load balancing
        ProviderSettingsRepository(provider_configuration, self._sessions).set_model_flags(
            model=model, model_type=ModelType(model_type), load_balancing_enabled=True
        )

    def disable_model_load_balancing(self, tenant_id: str, provider: str, model: str, model_type: str):
        """
        disable model load balancing.

        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :return:
        """
        # Get all provider configurations of the current workspace
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)

        # Get provider configuration
        provider_configuration = provider_configurations.get(provider)
        if not provider_configuration:
            raise ValueError(f"Provider {provider} does not exist.")

        # disable model load balancing
        ProviderSettingsRepository(provider_configuration, self._sessions).set_model_flags(
            model=model, model_type=ModelType(model_type), load_balancing_enabled=False
        )

    def get_load_balancing_configs(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: str,
        session: Session | None = None,
        config_from: str = "",
    ) -> tuple[bool, list[LoadBalancingConfigSummaryDict]]:
        """
        Get load balancing configurations.
        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :return:
        """
        # Get all provider configurations of the current workspace
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)

        # Get provider configuration
        provider_configuration = provider_configurations.get(provider)
        if not provider_configuration:
            raise ValueError(f"Provider {provider} does not exist.")

        # Convert model type to ModelType
        model_type_enum = ModelType(model_type)

        # Get provider model setting
        provider_model_setting = ProviderSettingsRepository(
            provider_configuration, self._sessions
        ).get_provider_model_setting(
            model_type=model_type_enum,
            model=model,
        )

        is_load_balancing_enabled = False
        if provider_model_setting and provider_model_setting.load_balancing_enabled:
            is_load_balancing_enabled = True

        if config_from == "predefined-model":
            credential_source_type = CredentialSourceType.PROVIDER
        else:
            credential_source_type = CredentialSourceType.CUSTOM_MODEL

        with contextlib.nullcontext(session) if session is not None else self._sessions() as active_session:
            # Get load balancing configurations
            load_balancing_configs = [
                _StoredConfig.from_record(record)
                for record in active_session.scalars(
                    select(LoadBalancingModelConfig)
                    .where(
                        LoadBalancingModelConfig.tenant_id == tenant_id,
                        LoadBalancingModelConfig.provider_name == provider_configuration.provider.provider,
                        LoadBalancingModelConfig.model_type == model_type_enum,
                        LoadBalancingModelConfig.model_name == model,
                        or_(
                            LoadBalancingModelConfig.credential_source_type == credential_source_type,
                            LoadBalancingModelConfig.credential_source_type.is_(None),
                        ),
                    )
                    .order_by(LoadBalancingModelConfig.created_at)
                )
            ]

        if provider_configuration.custom_configuration.provider:
            # The inherit entry precedes every explicit config, including when it was created lazily.
            for i, entry in enumerate(load_balancing_configs):
                if entry.name == "__inherit__":
                    load_balancing_configs.insert(0, load_balancing_configs.pop(i))
                    break
            else:
                load_balancing_configs.insert(
                    0,
                    self._init_inherit_config(
                        tenant_id, provider_configuration.provider.provider, model, model_type_enum
                    ),
                )

        # Get credential form schemas from model credential schema or provider credential schema
        credential_schemas = self._get_credential_schema(provider_configuration)

        # Get decoding context for decrypting credentials
        decoding_context = encrypter.get_decrypt_decoding(tenant_id)

        # fetch status and ttl for each config
        datas: list[LoadBalancingConfigSummaryDict] = []
        for load_balancing_config in load_balancing_configs:
            in_cooldown, ttl = LBModelManager.get_config_in_cooldown_and_ttl(
                tenant_id=tenant_id,
                provider=provider,
                model=model,
                model_type=model_type_enum,
                config_id=load_balancing_config.id,
            )

            credentials = _decode_encrypted_config(load_balancing_config.encrypted_config)

            # Get provider credential secret variables
            credential_secret_variables = secret_variables(credential_schemas.credential_form_schemas)

            # decrypt secret strings; switch booleans are not tokens
            for variable in credential_secret_variables:
                token_value = credentials.string_value(variable)
                if token_value is None:
                    continue
                with contextlib.suppress(ValueError):
                    credentials.set(
                        variable,
                        encrypter.decrypt_token_with_decoding(token_value, decoding_context),
                    )

            revealed = _obfuscated_credentials(
                credentials,
                credential_schemas.credential_form_schemas,
            )

            datas.append(
                {
                    "id": load_balancing_config.id,
                    "name": load_balancing_config.name,
                    "credentials": revealed,
                    "credential_id": load_balancing_config.credential_id,
                    "enabled": load_balancing_config.enabled,
                    "in_cooldown": in_cooldown,
                    "ttl": ttl,
                }
            )

        return is_load_balancing_enabled, datas

    def _init_inherit_config(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: ModelType,
    ) -> _StoredConfig:
        """Recheck after locking. A parallel reader may have initialized the same model."""
        with self._sessions.begin() as session:
            lock_model_settings(session, tenant_id)
            existing = session.scalar(
                select(LoadBalancingModelConfig).where(
                    LoadBalancingModelConfig.tenant_id == tenant_id,
                    LoadBalancingModelConfig.provider_name == provider,
                    LoadBalancingModelConfig.model_type == model_type,
                    LoadBalancingModelConfig.model_name == model,
                    LoadBalancingModelConfig.name == "__inherit__",
                    LoadBalancingModelConfig.credential_source_type.is_(None),
                )
            )
            if existing:
                return _StoredConfig.from_record(existing)

            inherit_config = LoadBalancingModelConfig(
                tenant_id=tenant_id,
                provider_name=provider,
                model_type=model_type,
                model_name=model,
                name="__inherit__",
            )
            session.add(inherit_config)
            session.flush()
            result = _StoredConfig.from_record(inherit_config)

        ProviderManager.invalidate_configurations_cache(
            tenant_id,
            sources=(ProviderConfigurationCacheSource.PROVIDER_LOAD_BALANCING_CONFIGS,),
        )
        return result

    def update_load_balancing_configs(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: str,
        configs: list[dict],
        config_from: str,
        token_cipher: LoadBalancingTokenCipher | None = None,
    ):
        """
        Replace one model's entries atomically. A saved credential supplies both the link and
        ciphertext, even when a client resubmits masked values. Invalid entries leave the list intact.
        :param tenant_id: workspace id
        :param provider: provider name
        :param model: model name
        :param model_type: model type
        :param configs: load balancing configs
        :param config_from: predefined-model or custom-model
        :return:
        """
        # Get all provider configurations of the current workspace
        provider_configurations = self._get_provider_manager(tenant_id).get_configurations(tenant_id)

        # Get provider configuration
        provider_configuration = provider_configurations.get(provider)
        if not provider_configuration:
            raise ValueError(f"Provider {provider} does not exist.")

        # Convert model type to ModelType
        model_type_enum = ModelType(model_type)

        if not isinstance(configs, list):
            raise ValueError("Invalid load balancing configs")

        scope = (
            LoadBalancingModelConfig.tenant_id == tenant_id,
            LoadBalancingModelConfig.provider_name == provider_configuration.provider.provider,
            LoadBalancingModelConfig.model_type == model_type_enum,
            LoadBalancingModelConfig.model_name == model,
        )
        # Hidden keys need the stored ciphertext. Release the connection before using the token cipher.
        existing_ids = [
            str(item["id"])
            for item in configs
            if isinstance(item, dict) and item.get("id") and item.get("credentials") and not item.get("credential_id")
        ]
        originals: dict[str, str | None] = {}
        if existing_ids:
            with self._sessions() as read_session:
                originals = dict(
                    read_session.execute(
                        select(LoadBalancingModelConfig.id, LoadBalancingModelConfig.encrypted_config).where(
                            *scope, LoadBalancingModelConfig.id.in_(existing_ids)
                        )
                    )
                    .tuples()
                    .all()
                )
        encrypted: dict[int, str] = {}
        for index, item in enumerate(configs):
            if not isinstance(item, dict):
                raise ValueError("Invalid load balancing config")
            config_id = str(item["id"]) if item.get("id") else None
            if not item.get("credentials") or item.get("credential_id"):
                continue
            if config_id and config_id not in originals:
                raise ValueError(f"Invalid load balancing config id: {config_id}")
            submitted = _parse_submitted_credentials(item["credentials"])
            if submitted.root:
                encrypted[index] = self._custom_credentials_validate(
                    tenant_id=tenant_id,
                    provider_configuration=provider_configuration,
                    model_type=model_type_enum,
                    model=model,
                    credentials=submitted,
                    stored_config=originals.get(config_id) if config_id else None,
                    validate=False,
                    token_cipher=token_cipher or self._token_cipher,
                ).model_dump_json()

        credential_source = (
            CredentialSourceType.PROVIDER if config_from == "predefined-model" else CredentialSourceType.CUSTOM_MODEL
        )
        # Lock and replace this model's rows as a unit. Failed entries cannot leave a partial list.
        with self._sessions.begin() as active_session:
            lock_model_settings(active_session, tenant_id)
            current_load_balancing_configs = active_session.scalars(
                select(LoadBalancingModelConfig).where(*scope).with_for_update()
            ).all()

            # id as key, config as value
            current_load_balancing_configs_dict = {config.id: config for config in current_load_balancing_configs}
            updated_config_ids: set[str] = set()
            invalidated: set[str] = set()

            for index, config in enumerate(configs):
                config_id = config.get("id")
                name = config.get("name")
                credential_id = config.get("credential_id")
                enabled = config.get("enabled")

                credential_record: ProviderCredential | ProviderModelCredential | None = None

                if credential_id:
                    if config_from == "predefined-model":
                        credential_record = active_session.scalar(
                            select(ProviderCredential)
                            .where(
                                ProviderCredential.id == credential_id,
                                ProviderCredential.tenant_id == tenant_id,
                                ProviderCredential.provider_name == provider_configuration.provider.provider,
                            )
                            .limit(1)
                        )
                    else:
                        credential_record = active_session.scalar(
                            select(ProviderModelCredential)
                            .where(
                                ProviderModelCredential.id == credential_id,
                                ProviderModelCredential.tenant_id == tenant_id,
                                ProviderModelCredential.provider_name == provider_configuration.provider.provider,
                                ProviderModelCredential.model_name == model,
                                ProviderModelCredential.model_type == model_type_enum,
                            )
                            .limit(1)
                        )
                    if not credential_record:
                        raise ValueError(f"Provider credential with id {credential_id} not found")
                    name = credential_record.credential_name

                if not name:
                    raise ValueError("Invalid load balancing config name")

                if enabled is None:
                    raise ValueError("Invalid load balancing config enabled")

                # is config exists
                if config_id:
                    config_id = str(config_id)

                    if config_id not in current_load_balancing_configs_dict:
                        raise ValueError(f"Invalid load balancing config id: {config_id}")

                    updated_config_ids.add(config_id)

                    load_balancing_config = current_load_balancing_configs_dict[config_id]

                    if credential_record is not None:
                        load_balancing_config.credential_id = credential_record.id
                        load_balancing_config.credential_source_type = credential_source
                        load_balancing_config.encrypted_config = credential_record.encrypted_config
                    elif index in encrypted:
                        if load_balancing_config.encrypted_config != originals[config_id]:
                            raise ValueError(f"Load balancing config {config_id} changed during update.")
                        load_balancing_config.encrypted_config = encrypted[index]

                    load_balancing_config.name = name
                    load_balancing_config.enabled = enabled
                    load_balancing_config.updated_at = naive_utc_now()
                    active_session.flush()

                    invalidated.add(config_id)
                else:
                    # create load balancing config
                    if name == "__inherit__":
                        raise ValueError("Invalid load balancing config name")

                    if credential_record is not None:
                        load_balancing_model_config = LoadBalancingModelConfig(
                            tenant_id=tenant_id,
                            provider_name=provider_configuration.provider.provider,
                            model_type=model_type_enum,
                            model_name=model,
                            name=credential_record.credential_name,
                            enabled=enabled,
                            encrypted_config=credential_record.encrypted_config,
                            credential_id=credential_id,
                            credential_source_type=credential_source,
                        )
                    else:
                        if index not in encrypted:
                            raise ValueError("Invalid load balancing config credentials")

                        # create load balancing config
                        load_balancing_model_config = LoadBalancingModelConfig(
                            tenant_id=tenant_id,
                            provider_name=provider_configuration.provider.provider,
                            model_type=model_type_enum,
                            model_name=model,
                            name=name,
                            enabled=enabled,
                            encrypted_config=encrypted[index],
                        )

                    active_session.add(load_balancing_model_config)
                    active_session.flush()

            # get deleted config ids
            deleted_config_ids = set(current_load_balancing_configs_dict.keys()) - updated_config_ids
            for config_id in deleted_config_ids:
                active_session.delete(current_load_balancing_configs_dict[config_id])
                invalidated.add(config_id)

        if configs or deleted_config_ids:
            ProviderManager.invalidate_configurations_cache(
                tenant_id, sources=(ProviderConfigurationCacheSource.PROVIDER_LOAD_BALANCING_CONFIGS,)
            )
        for config_id in invalidated:
            self._clear_credentials_cache(tenant_id, config_id)

    def validate_load_balancing_credentials(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: str,
        credentials: LoadBalancingCredentialInput,
        config_id: str | None = None,
        token_cipher: LoadBalancingTokenCipher | None = None,
        model_assembly: PluginModelAssembly | None = None,
    ):
        """
        Validate load balancing credentials.
        :param tenant_id: workspace id
        :param provider: provider name
        :param model_type: model type
        :param model: model name
        :param credentials: credentials
        :param config_id: load balancing config id
        :return:
        """
        assembly = (
            model_assembly
            if model_assembly is not None
            else (
                self._model_assembly
                if self._model_assembly is not None
                else create_plugin_model_assembly(tenant_id=tenant_id)
            )
        )
        cipher = token_cipher if token_cipher is not None else self._token_cipher
        provider_configurations = assembly.provider_manager.get_configurations(tenant_id)

        # Get provider configuration
        provider_configuration = provider_configurations.get(provider)
        if not provider_configuration:
            raise ValueError(f"Provider {provider} does not exist.")

        # Convert model type to ModelType
        model_type_enum = ModelType(model_type)

        with self._sessions() as active_session:
            stored_config = None
            if config_id:
                # Get load balancing config
                record = active_session.execute(
                    select(LoadBalancingModelConfig.encrypted_config)
                    .where(
                        LoadBalancingModelConfig.tenant_id == tenant_id,
                        LoadBalancingModelConfig.provider_name == provider,
                        LoadBalancingModelConfig.model_type == model_type_enum,
                        LoadBalancingModelConfig.model_name == model,
                        LoadBalancingModelConfig.id == config_id,
                    )
                    .limit(1)
                ).one_or_none()
                if record is None:
                    raise ValueError(f"Load balancing config {config_id} does not exist.")
                stored_config = record.encrypted_config

        # Validate custom provider config
        self._custom_credentials_validate(
            tenant_id=tenant_id,
            provider_configuration=provider_configuration,
            model_type=model_type_enum,
            model=model,
            credentials=_parse_submitted_credentials(credentials),
            stored_config=stored_config,
            model_provider_factory=assembly.model_provider_factory,
            token_cipher=cipher,
        )

    def _custom_credentials_validate(
        self,
        tenant_id: str,
        provider_configuration: ProviderConfiguration,
        model_type: ModelType,
        model: str,
        credentials: LoadBalancingCredentials,
        stored_config: str | None = None,
        model_provider_factory: ModelProviderFactory | None = None,
        validate: bool = True,
        token_cipher: LoadBalancingTokenCipher = _DEFAULT_TOKEN_CIPHER,
    ) -> LoadBalancingCredentials:
        """
        Validate custom credentials.
        :param tenant_id: workspace id
        :param provider_configuration: provider configuration
        :param model_type: model type
        :param model: model name
        :param credentials: credentials
        :param stored_config: encrypted credentials for hidden values
        :param model_provider_factory: model provider factory sharing the active runtime
        :param validate: validate credentials
        :return:
        """
        # Get credential form schemas from model credential schema or provider credential schema
        credential_schemas = self._get_credential_schema(provider_configuration)

        # Get provider credential secret variables
        provider_credential_secret_variables = secret_variables(credential_schemas.credential_form_schemas)

        credentials = LoadBalancingCredentials.model_validate(dict(credentials.root))

        if stored_config:
            # fix origin data
            original_credentials = _decode_encrypted_config(stored_config)

            for key, value in credentials.root.items():
                if key not in provider_credential_secret_variables or value != HIDDEN_VALUE:
                    continue
                # A hidden secret is replaced with the previously stored token.
                original = original_credentials.string_value(key)
                if original is None:
                    continue
                credentials.set(key, token_cipher.decrypt_token(tenant_id, original))

        if validate:
            assert model_provider_factory is not None
            if isinstance(credential_schemas, ModelCredentialSchema):
                validated = model_provider_factory.model_credentials_validate(
                    provider=provider_configuration.provider.provider,
                    model_type=model_type,
                    model=model,
                    credentials=credentials.root,
                )
            else:
                validated = model_provider_factory.provider_credentials_validate(
                    provider=provider_configuration.provider.provider,
                    credentials=credentials.root,
                )
            credentials = LoadBalancingCredentials.model_validate(validated)

        for key in provider_credential_secret_variables:
            token = credentials.string_value(key)
            if token is None:
                continue
            credentials.set(key, token_cipher.encrypt_token(tenant_id, token))

        return credentials

    def _get_credential_schema(
        self, provider_configuration: ProviderConfiguration
    ) -> ModelCredentialSchema | ProviderCredentialSchema:
        """Get form schemas."""
        if provider_configuration.provider.model_credential_schema:
            return provider_configuration.provider.model_credential_schema
        elif provider_configuration.provider.provider_credential_schema:
            return provider_configuration.provider.provider_credential_schema
        else:
            raise ValueError("No credential schema found")

    def _clear_credentials_cache(self, tenant_id: str, config_id: str):
        """
        Clear credentials cache.
        :param tenant_id: workspace id
        :param config_id: load balancing config id
        :return:
        """
        provider_model_credentials_cache = ProviderCredentialsCache(
            tenant_id=tenant_id, identity_id=config_id, cache_type=ProviderCredentialsCacheType.LOAD_BALANCING_MODEL
        )

        provider_model_credentials_cache.delete()
