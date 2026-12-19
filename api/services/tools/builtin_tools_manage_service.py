import json
import logging
import mimetypes
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from configs import dify_config
from constants import HIDDEN_VALUE, UNKNOWN_VALUE
from core.helper.position_helper import is_filtered
from core.helper.provider_cache import NoOpProviderCredentialCache
from core.plugin.plugin_service import PluginService
from core.tools.builtin_tool.provider import BuiltinToolProviderController
from core.tools.builtin_tool.providers._positions import BuiltinToolProviderSort
from core.tools.entities.api_entities import (
    ToolApiEntity,
    ToolProviderApiEntity,
)
from core.tools.errors import ToolProviderNotFoundError
from core.tools.plugin_tool.provider import PluginToolProviderController
from core.tools.tool_label_manager import ToolLabelManager
from core.tools.tool_manager import ToolManager
from core.tools.utils.encryption import create_provider_encrypter
from core.tools.utils.system_encryption import decrypt_system_params
from domain.plugins.provider_id import InvalidProviderIdError, normalize_tool_provider_id
from enums.credentials import CredentialType
from models.provider_ids import ToolProviderID
from models.tools import BuiltinToolProvider
from services.credentials.query import ToolCredentialRecord, ToolRuntimeCredential
from services.credentials.tool_cache import ToolProviderCredentialsCache
from services.plugin.dispatch_identity import PluginOAuthClientConfig
from services.tools.builtin_contracts import (
    BuiltinProviderRecord,
    ProviderCapabilities,
    ToolProviderCredentialApiEntity,
)
from services.tools.builtin_credentials import CredentialReader, provider_names
from services.tools.oauth_clients import ToolOAuthClients
from services.tools.tools_transform_service import ToolTransformService

logger = logging.getLogger(__name__)


class BuiltinToolManageService:
    def __init__(self, queries: CredentialReader, oauth_clients: ToolOAuthClients):
        self._queries = queries
        self._oauth_clients = oauth_clients

    def delete_custom_oauth_client_params(self, tenant_id: str, provider: str) -> dict[str, str]:
        """Remove a workspace client and disconnect dependent personal grants atomically."""
        self._oauth_clients.delete(tenant_id, provider)
        return {"result": "success"}

    def get_builtin_tool_provider_oauth_client_schema(self, tenant_id: str, provider_name: str):
        """
        get builtin tool provider oauth client schema
        """
        provider = ToolManager.get_builtin_provider(provider_name, tenant_id)
        verified = not isinstance(provider, PluginToolProviderController) or PluginService.is_plugin_verified(
            tenant_id, provider.plugin_unique_identifier
        )

        is_oauth_custom_client_enabled = self.is_oauth_custom_client_enabled(tenant_id, provider_name)
        is_system_oauth_params_exists = verified and self.is_oauth_system_client_exists(provider_name)
        result = {
            "schema": provider.get_oauth_client_schema(),
            "is_oauth_custom_client_enabled": is_oauth_custom_client_enabled,
            "is_system_oauth_params_exists": is_system_oauth_params_exists,
            "client_params": self.get_custom_oauth_client_params(tenant_id, provider_name),
            "redirect_uri": f"{dify_config.CONSOLE_API_URL}/console/api/oauth/plugin/{provider_name}/tool/callback",
        }
        return result

    @staticmethod
    def list_builtin_tool_provider_tools(tenant_id: str, provider: str) -> list[ToolApiEntity]:
        """
        list builtin tool provider tools

        :param tenant_id: the id of the tenant
        :param provider: the name of the provider

        :return: the list of tools
        """
        provider_controller = ToolManager.get_builtin_provider(provider, tenant_id)
        tools = provider_controller.get_tools()

        result: list[ToolApiEntity] = []
        for tool in tools or []:
            result.append(
                ToolTransformService.convert_tool_entity_to_api_entity(
                    tool=tool,
                    tenant_id=tenant_id,
                    labels=ToolLabelManager.get_tool_labels(provider_controller),
                )
            )

        return result

    def get_builtin_tool_provider_info(self, tenant_id: str, provider: str) -> ToolProviderApiEntity:
        """
        get builtin tool provider info
        """
        provider_controller = ToolManager.get_builtin_provider(provider, tenant_id)
        # check if user has added the provider
        builtin_provider = self.get_builtin_provider(provider, tenant_id)
        if builtin_provider is None:
            raise ValueError(f"you have not added provider {provider}")

        entity = ToolTransformService.builtin_provider_to_user_provider(
            provider_controller=provider_controller,
            db_provider=builtin_provider,
            decrypt_credentials=True,
        )

        entity.original_credentials = {}
        return entity

    @staticmethod
    def list_builtin_provider_credentials_schema(provider_name: str, credential_type: CredentialType, tenant_id: str):
        """
        list builtin provider credentials schema

        :param credential_type: credential type
        :param provider_name: the name of the provider
        :param tenant_id: the id of the tenant
        :return: the list of tool providers
        """
        provider = ToolManager.get_builtin_provider(provider_name, tenant_id)
        return provider.get_credentials_schema_by_type(credential_type)

    @staticmethod
    def capabilities(tenant_id: str, provider: str) -> ProviderCapabilities:
        """Read provider metadata without requesting an unsupported credential schema."""
        controller = ToolManager.get_builtin_provider(provider, tenant_id)
        types = controller.get_supported_credential_types()
        return ProviderCapabilities(
            label=controller.entity.identity.label,
            needs_credentials=controller.need_credentials,
            credential_types=types,
            api_key_form=controller.get_credentials_schema_by_type(CredentialType.API_KEY)
            if CredentialType.API_KEY in types
            else [],
        )

    @staticmethod
    def supported_types(tenant_id: str, provider: str) -> list[CredentialType]:
        """Resolve the installed provider and return its declared credential types."""
        return ToolManager.get_builtin_provider(provider, tenant_id).get_supported_credential_types()

    @staticmethod
    def prepare_create(
        tenant_id: str, provider: str, user_id: str, api_type: CredentialType, credentials: dict[str, object]
    ) -> str:
        """Validate and encrypt an unsaved credential without opening a write transaction."""
        controller = ToolManager.get_builtin_provider(provider, tenant_id)
        if not controller.need_credentials:
            raise ValueError(f"provider {provider} does not need credentials")
        if api_type.is_validate_allowed():
            controller.validate_credentials(user_id, credentials)
        encrypter, _ = create_provider_encrypter(
            tenant_id=tenant_id,
            config=[x.to_basic_provider_config() for x in controller.get_credentials_schema_by_type(api_type)],
            cache=NoOpProviderCredentialCache(),
        )
        return json.dumps(encrypter.encrypt(credentials))

    @staticmethod
    def prepare_update(
        stored: ToolRuntimeCredential, user_id: str, credentials: dict[str, object]
    ) -> tuple[str, Callable[[], None]]:
        """Restore masked keys from the detached snapshot and validate before writing."""
        controller = ToolManager.get_builtin_provider(stored.provider, stored.workspace_id)
        if not controller.need_credentials:
            raise ValueError(f"provider {stored.provider} does not need credentials")
        encrypter, cache = BuiltinToolManageService.create_tool_encrypter(
            stored.workspace_id, stored, stored.provider, controller
        )
        original = encrypter.decrypt(json.loads(stored.encrypted_credentials or "{}"))
        replacement = {
            key: value if value != HIDDEN_VALUE else original.get(key, UNKNOWN_VALUE)
            for key, value in credentials.items()
        }
        if CredentialType.of(stored.credential_type).is_validate_allowed():
            controller.validate_credentials(user_id, replacement)
        return json.dumps(encrypter.encrypt(replacement)), cache.delete

    @staticmethod
    def prepare_delete(stored: ToolRuntimeCredential) -> Callable[[], None]:
        """Confirm the provider exists and prepare post-commit cache invalidation."""
        controller = ToolManager.get_builtin_provider(stored.provider, stored.workspace_id)
        _, cache = BuiltinToolManageService.create_tool_encrypter(
            stored.workspace_id, stored, stored.provider, controller
        )
        return cache.delete

    @staticmethod
    def create_tool_encrypter(
        tenant_id: str,
        db_provider: ToolRuntimeCredential | ToolCredentialRecord,
        provider: str,
        provider_controller: BuiltinToolProviderController,
    ):
        encrypter, cache = create_provider_encrypter(
            tenant_id=tenant_id,
            config=[
                x.to_basic_provider_config()
                for x in provider_controller.get_credentials_schema_by_type(db_provider.credential_type)
            ],
            cache=ToolProviderCredentialsCache(tenant_id=tenant_id, provider=provider, credential_id=db_provider.id),
        )
        return encrypter, cache

    @staticmethod
    def mask(tenant_id: str, records: Sequence[ToolCredentialRecord]) -> list[ToolProviderCredentialApiEntity]:
        """Mask a nonempty batch for one provider and preserve the picker's visibility flags."""
        provider_controller = ToolManager.get_builtin_provider(records[0].provider, tenant_id)
        credentials: list[ToolProviderCredentialApiEntity] = []
        for provider in records:
            encrypter, _ = BuiltinToolManageService.create_tool_encrypter(
                tenant_id, provider, provider.provider, provider_controller
            )
            decrypted = encrypter.mask_plugin_credentials(encrypter.decrypt(provider.credentials))
            credentials.append(
                ToolProviderCredentialApiEntity(
                    id=provider.id,
                    name=provider.name,
                    provider=provider.provider,
                    credential_type=provider.credential_type,
                    is_default=provider.is_default,
                    credentials=dict(decrypted),
                    visibility=provider.visibility,
                    created_by=provider.created_by,
                    partial_member_list=list(provider.partial_member_ids),
                    from_other_member=provider.from_other_member,
                )
            )
        return credentials

    def is_oauth_system_client_exists(self, provider_name: str) -> bool:
        """Report configuration availability without exposing system credentials."""
        return self._oauth_clients.system(provider_name) is not None

    def is_oauth_custom_client_enabled(self, tenant_id: str, provider: str) -> bool:
        """Report whether this workspace has enabled its own client."""
        client = self._oauth_clients.workspace(tenant_id, provider)
        return client is not None and client.enabled

    def get_oauth_client(
        self, tenant_id: str, provider: str, *, provider_controller: PluginToolProviderController | None = None
    ) -> PluginOAuthClientConfig | None:
        """Prefer the workspace client. Verify the installed package before reading system secrets."""
        if provider_controller is None:
            provider_controller = ToolManager.get_plugin_provider(provider, tenant_id)
        identifier = provider_controller.plugin_unique_identifier
        client = self._oauth_clients.workspace(tenant_id, provider)
        if client is not None and client.enabled:
            encrypter, _ = create_provider_encrypter(
                tenant_id=tenant_id,
                config=[x.to_basic_provider_config() for x in provider_controller.get_oauth_client_schema()],
                cache=NoOpProviderCredentialCache(),
            )
            return PluginOAuthClientConfig(identifier, dict(encrypter.decrypt(json.loads(client.encrypted or "{}"))))
        if not PluginService.is_plugin_verified(tenant_id, identifier):
            return None
        encrypted = self._oauth_clients.system(provider)
        if encrypted is None:
            return None
        try:
            params = decrypt_system_params(encrypted)
        except Exception as error:
            raise ValueError(f"Error decrypting system oauth params: {error}") from error
        return PluginOAuthClientConfig(identifier, dict(params)) if params is not None else None

    @staticmethod
    def get_builtin_tool_provider_icon(provider: str) -> tuple[bytes, str]:
        """Read a registered hardcoded provider's icon or report the missing asset."""
        controller = ToolManager.get_hardcoded_provider(provider)
        icon = Path(controller.provider_directory) / "_assets" / controller.entity.identity.icon
        if not icon.exists():
            raise ToolProviderNotFoundError(f"builtin provider {provider} icon not found")
        mime_type, _ = mimetypes.guess_type(str(icon))
        return icon.read_bytes(), mime_type or "application/octet-stream"

    @staticmethod
    def list_builtin_tools(user_id: str, tenant_id: str) -> list[ToolProviderApiEntity]:
        """
        list builtin tools
        """
        # get all builtin providers
        provider_controllers = ToolManager.list_builtin_providers(tenant_id)

        # get all user added providers
        db_providers: list[BuiltinToolProvider] = ToolManager.list_default_builtin_providers(tenant_id)

        # rewrite db_providers
        for db_provider in db_providers:
            db_provider.provider = str(ToolProviderID(db_provider.provider))

        # find provider
        def find_provider(provider):
            return next(filter(lambda db_provider: db_provider.provider == provider, db_providers), None)

        result: list[ToolProviderApiEntity] = []

        for provider_controller in provider_controllers:
            try:
                # handle include, exclude
                if is_filtered(
                    include_set=dify_config.POSITION_TOOL_INCLUDES_SET,
                    exclude_set=dify_config.POSITION_TOOL_EXCLUDES_SET,
                    data=provider_controller,
                    name_func=lambda x: x.entity.identity.name,
                ):
                    continue

                # convert provider controller to user provider
                user_builtin_provider = ToolTransformService.builtin_provider_to_user_provider(
                    provider_controller=provider_controller,
                    db_provider=find_provider(provider_controller.entity.identity.name),
                    decrypt_credentials=True,
                )

                # add icon
                ToolTransformService.repack_provider(tenant_id=tenant_id, provider=user_builtin_provider)

                tools = provider_controller.get_tools()
                for tool in tools or []:
                    user_builtin_provider.tools.append(
                        ToolTransformService.convert_tool_entity_to_api_entity(
                            tenant_id=tenant_id,
                            tool=tool,
                            labels=ToolLabelManager.get_tool_labels(provider_controller),
                        )
                    )

                result.append(user_builtin_provider)
            except Exception as e:
                raise e

        return BuiltinToolProviderSort.sort(result)

    def get_builtin_provider(self, provider_name: str, tenant_id: str) -> BuiltinProviderRecord | None:
        """Load the default or oldest saved credential and normalize known provider aliases."""
        record = self._queries.get_tool_credential(
            workspace_id=tenant_id, providers=provider_names(provider_name), credential_id=None
        )
        if record is None:
            return None
        try:
            provider = normalize_tool_provider_id(record.provider)
        except InvalidProviderIdError:
            provider = record.provider
        return BuiltinProviderRecord(
            id=record.id,
            tenant_id=tenant_id,
            provider=provider,
            credential_type=record.credential_type,
            credentials=json.loads(record.encrypted_credentials or "{}"),
        )

    def save_custom_oauth_client_params(
        self,
        tenant_id: str,
        provider: str,
        client_params: dict[str, Any] | None = None,
        enable_oauth_custom_client: bool | None = None,
    ):
        """
        setup oauth custom client
        """
        if client_params is None and enable_oauth_custom_client is None:
            return {"result": "success"}

        provider_controller = ToolManager.get_builtin_provider(provider, tenant_id)
        if not provider_controller:
            raise ToolProviderNotFoundError(f"Provider {provider} not found")

        if not isinstance(provider_controller, (BuiltinToolProviderController, PluginToolProviderController)):
            raise ValueError(f"Provider {provider} is not a builtin or plugin provider")

        client = self._oauth_clients.workspace(tenant_id, provider)
        encrypted = None
        if client_params is not None:
            encrypter, _ = create_provider_encrypter(
                tenant_id=tenant_id,
                config=[x.to_basic_provider_config() for x in provider_controller.get_oauth_client_schema()],
                cache=NoOpProviderCredentialCache(),
            )
            original = encrypter.decrypt(json.loads(client.encrypted or "{}") if client else {})
            params = {
                key: value if value != HIDDEN_VALUE else original.get(key, UNKNOWN_VALUE)
                for key, value in client_params.items()
            }
            if params != original:
                encrypted = json.dumps(encrypter.encrypt(params))
        self._oauth_clients.save(tenant_id, provider, client, encrypted, enable_oauth_custom_client)
        return {"result": "success"}

    def get_custom_oauth_client_params(self, tenant_id: str, provider: str):
        """Return masked parameters after the client query has released its connection."""
        client = self._oauth_clients.workspace(tenant_id, provider)
        if client is None:
            return {}
        controller = ToolManager.get_builtin_provider(provider, tenant_id)
        if not controller:
            raise ToolProviderNotFoundError(f"Provider {provider} not found")
        if not isinstance(controller, BuiltinToolProviderController):
            raise ValueError(f"Provider {provider} is not a builtin or plugin provider")
        encrypter, _ = create_provider_encrypter(
            tenant_id=tenant_id,
            config=[x.to_basic_provider_config() for x in controller.get_oauth_client_schema()],
            cache=NoOpProviderCredentialCache(),
        )
        return encrypter.mask_plugin_credentials(encrypter.decrypt(json.loads(client.encrypted or "{}")))
