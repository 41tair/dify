import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import Select, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from clients.mcp.provider import MCPProviderEntity
from core.helper import encrypter
from core.helper.provider_cache import NoOpProviderCredentialCache
from core.tools.entities.api_entities import ToolProviderApiEntity
from core.tools.utils.encryption import ProviderConfigEncrypter
from models.tools import MCPToolProvider
from repositories.file.upload_file_repository import lock_and_validate_owned_upload_files_in_session
from runtime_contracts.mcp.provider import (
    AuthActionType,
    AuthResult,
    IdentityMode,
    MCPAuthentication,
    MCPConfiguration,
    ProviderUrlValidationData,
    ReconnectResult,
    ServerUrlValidationResult,
)
from runtime_contracts.mcp.types import OAuthTokens
from runtime_contracts.mcp.types import Tool as MCPTool
from services.tools.mcp_providers import ProviderChangedError, ProviderInput, ProviderKey, ProviderNotFoundError
from services.tools.tools_transform_service import ToolTransformService

logger = logging.getLogger(__name__)

# Constants
CLIENT_NAME = "Dify"
EMPTY_TOOLS_JSON = "[]"
EMPTY_CREDENTIALS_JSON = "{}"


class OAuthDataType(StrEnum):
    """Types of OAuth data that can be saved."""

    TOKENS = "tokens"
    CLIENT_INFO = "client_info"
    CODE_VERIFIER = "code_verifier"
    MIXED = "mixed"


class MCPProviderStore:
    """Tenant-scoped SQL operations shared with import and execution in their existing transaction."""

    def __init__(self, session: Session):
        self._session = session

    # ========== Provider CRUD Operations ==========

    def get_provider_by_id(self, *, provider_id: str, tenant_id: str) -> MCPToolProvider:
        """
        Get MCP provider by its primary key.

        Args:
            provider_id: Provider primary key (UUID). Server identifiers are not
                accepted here — use get_provider_by_server_identifier instead.
            tenant_id: Tenant ID

        Returns:
            MCPToolProvider instance

        Raises:
            ValueError: If provider_id is not a UUID, or the provider does not exist
        """
        try:
            uuid.UUID(provider_id)
        except (AttributeError, TypeError, ValueError) as caught_error:
            raise ProviderNotFoundError("expected a valid UUID, but got: " + provider_id) from caught_error

        stmt = select(MCPToolProvider).where(MCPToolProvider.tenant_id == tenant_id, MCPToolProvider.id == provider_id)
        return self._scalar_one_provider(stmt)

    def lock_connection(self, key: ProviderKey, expected: MCPProviderEntity) -> MCPToolProvider:
        """Lock the scoped provider after remote I/O. Never apply an old result to a changed connection."""
        row = self.get_provider_by_id(tenant_id=key.tenant_id, provider_id=key.provider_id)
        self._session.refresh(row, with_for_update=True)
        if (
            row.id != expected.id
            or row.tenant_id != expected.tenant_id
            or row.server_url != expected.server_url
            or row.headers != expected.headers
            or row.credentials != expected.credentials
            or row.authed != expected.authed
        ):
            raise ProviderChangedError()
        return row

    def get_provider_by_server_identifier(self, *, server_identifier: str, tenant_id: str) -> MCPToolProvider:
        """
        Get MCP provider by its tenant-scoped server identifier.

        Args:
            server_identifier: Server identifier (the runtime-facing reference)
            tenant_id: Tenant ID

        Returns:
            MCPToolProvider instance

        Raises:
            ValueError: If provider not found
        """
        stmt = select(MCPToolProvider).where(
            MCPToolProvider.tenant_id == tenant_id, MCPToolProvider.server_identifier == server_identifier
        )
        return self._scalar_one_provider(stmt)

    def _scalar_one_provider(self, stmt: Select[tuple[MCPToolProvider]]) -> MCPToolProvider:
        provider = self._session.scalar(stmt)
        if not provider:
            raise ProviderNotFoundError("MCP tool not found")
        return provider

    def get_provider_entity_by_id(self, *, provider_id: str, tenant_id: str) -> MCPProviderEntity:
        """Get provider entity by primary key."""
        return self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id).to_entity()

    def get_provider_entity_by_server_identifier(self, *, server_identifier: str, tenant_id: str) -> MCPProviderEntity:
        """Get provider entity by server identifier."""
        return self.get_provider_by_server_identifier(
            server_identifier=server_identifier, tenant_id=tenant_id
        ).to_entity()

    def get_provider_by_persisted_reference(self, *, id_or_server_identifier: str, tenant_id: str) -> MCPToolProvider:
        """
        Resolve an MCP provider from a reference persisted in a graph or agent config.

        For backward compatibility. Previously, the id returned by the
        server is non-deterministic, depending on the query parameter,
        so we accept both primary key (id) and server identifier for any existing DSLs

        Raises:
            ValueError: If no provider matches the reference
        """
        try:
            uuid.UUID(id_or_server_identifier)
        except (AttributeError, TypeError, ValueError):
            # Not uuid-shaped, so it can only ever be a server identifier. Skipping
            # the primary-key lookup also keeps its "expected a valid UUID" error,
            # which would misdescribe a legitimate reference, out of this path.
            return self.get_provider_by_server_identifier(
                server_identifier=id_or_server_identifier, tenant_id=tenant_id
            )

        try:
            return self.get_provider_by_id(provider_id=id_or_server_identifier, tenant_id=tenant_id)
        except ValueError:
            # A server identifier is free text, so it may itself look like a uuid.
            return self.get_provider_by_server_identifier(
                server_identifier=id_or_server_identifier, tenant_id=tenant_id
            )

    def get_provider_entity_by_persisted_reference(
        self, *, id_or_server_identifier: str, tenant_id: str
    ) -> MCPProviderEntity:
        """Resolve a provider entity from a persisted graph or agent config reference.

        Accepts both meanings — see get_provider_by_persisted_reference.
        """
        return self.get_provider_by_persisted_reference(
            id_or_server_identifier=id_or_server_identifier, tenant_id=tenant_id
        ).to_entity()

    def create_provider(
        self,
        *,
        tenant_id: str,
        name: str,
        server_url: str,
        user_id: str,
        icon: str,
        icon_type: str,
        icon_background: str,
        server_identifier: str,
        configuration: MCPConfiguration,
        authentication: MCPAuthentication | None = None,
        headers: dict[str, str] | None = None,
        identity_mode: IdentityMode = IdentityMode.OFF,
    ) -> ToolProviderApiEntity:
        """Create a new MCP provider."""
        # Validate URL format
        if not self._is_valid_url(server_url):
            raise ValueError("Server URL is not valid.")

        server_url_hash = hashlib.sha256(server_url.encode()).hexdigest()

        # Check for existing provider
        self._check_provider_exists(tenant_id, name, server_url_hash, server_identifier)

        # Encrypt sensitive data
        encrypted_server_url = encrypter.encrypt_token(tenant_id, server_url)
        encrypted_headers = self._prepare_encrypted_dict(headers, tenant_id) if headers else None
        encrypted_credentials = None
        if authentication is not None and authentication.client_id:
            encrypted_credentials = self._build_and_encrypt_credentials(
                authentication.client_id, authentication.client_secret, tenant_id
            )

        # Create provider
        if icon_type != "emoji" and icon:
            lock_and_validate_owned_upload_files_in_session(
                self._session,
                tenant_id=tenant_id,
                upload_file_ids=(icon,),
            )
        mcp_tool = MCPToolProvider(
            tenant_id=tenant_id,
            name=name,
            server_url=encrypted_server_url,
            server_url_hash=server_url_hash,
            user_id=user_id,
            authed=False,
            tools=EMPTY_TOOLS_JSON,
            icon=self._prepare_icon(icon, icon_type, icon_background),
            server_identifier=server_identifier,
            timeout=configuration.timeout,
            sse_read_timeout=configuration.sse_read_timeout,
            encrypted_headers=encrypted_headers,
            encrypted_credentials=encrypted_credentials,
            identity_mode=identity_mode,
        )

        self._session.add(mcp_tool)
        self._session.flush()

        return self.describe(mcp_tool)

    def describe(self, provider: MCPToolProvider) -> ToolProviderApiEntity:
        """Project a scoped row and its author without opening a global session."""
        user = provider.load_user(self._session)
        return ToolTransformService.mcp_provider_to_user_provider(provider, user_name=user.name if user else "")

    def update_provider(
        self,
        *,
        tenant_id: str,
        provider_id: str,
        name: str,
        server_url: str,
        icon: str,
        icon_type: str,
        icon_background: str,
        server_identifier: str,
        headers: dict[str, str] | None = None,
        configuration: MCPConfiguration,
        authentication: MCPAuthentication | None = None,
        validation_result: ServerUrlValidationResult | None = None,
        identity_mode: IdentityMode | None = IdentityMode.OFF,
    ) -> None:
        """
        Update an MCP provider.

        Args:
            validation_result: Pre-validation result from validate_server_url_standalone.
                              If provided and contains reconnect_result, it will be used
                              instead of performing network operations.
        """
        mcp_provider = self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id)
        self._session.refresh(mcp_provider, with_for_update=True)
        previous_icon = mcp_provider.icon

        # Check for duplicate name (excluding current provider)
        if name != mcp_provider.name:
            stmt = select(MCPToolProvider).where(
                MCPToolProvider.tenant_id == tenant_id,
                MCPToolProvider.name == name,
                MCPToolProvider.id != provider_id,
            )
            existing_provider = self._session.scalar(stmt)
            if existing_provider:
                raise ValueError(f"MCP tool {name} already exists")

        # Get URL update data from validation result
        encrypted_server_url = None
        server_url_hash = None
        reconnect_result = None

        if validation_result and validation_result.encrypted_server_url:
            # Use all data from validation result
            encrypted_server_url = validation_result.encrypted_server_url
            server_url_hash = validation_result.server_url_hash
            reconnect_result = validation_result.reconnect_result

        try:
            # Update basic fields
            mcp_provider.updated_at = datetime.now()
            mcp_provider.name = name
            if icon_type != "emoji" and icon and icon != previous_icon:
                lock_and_validate_owned_upload_files_in_session(
                    self._session,
                    tenant_id=tenant_id,
                    upload_file_ids=(icon,),
                )
            mcp_provider.icon = self._prepare_icon(icon, icon_type, icon_background)
            mcp_provider.server_identifier = server_identifier

            # Update server URL if changed
            if encrypted_server_url and server_url_hash:
                mcp_provider.server_url = encrypted_server_url
                mcp_provider.server_url_hash = server_url_hash

                if reconnect_result:
                    mcp_provider.authed = reconnect_result.authed
                    mcp_provider.tools = reconnect_result.tools
                    mcp_provider.encrypted_credentials = reconnect_result.encrypted_credentials

            # Update optional configuration fields
            self._update_optional_fields(mcp_provider, configuration)

            # Update headers if provided
            if headers is not None:
                mcp_provider.encrypted_headers = self._process_headers(headers, mcp_provider, tenant_id)

            # Update credentials if provided
            if authentication and authentication.client_id:
                mcp_provider.encrypted_credentials = self._process_credentials(authentication, mcp_provider, tenant_id)

            # Resolve omitted mode only on the locked row, after URL discovery.
            if identity_mode is not None:
                mcp_provider.identity_mode = identity_mode

            # Flush changes to database
            self._session.flush()

        except IntegrityError as e:
            self._handle_integrity_error(e, name, server_url, server_identifier)

    def delete_provider(self, *, tenant_id: str, provider_id: str) -> None:
        """Delete an MCP provider."""
        mcp_tool = self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id)
        self._session.delete(mcp_tool)

    def list_providers(self, *, tenant_id: str, include_sensitive: bool = True) -> list[ToolProviderApiEntity]:
        """List all MCP providers for a tenant.

        Args:
            tenant_id: Tenant ID
            include_sensitive: If False, skip expensive decryption operations (default: True for backward compatibility)
        """
        from models.account import Account

        stmt = select(MCPToolProvider).where(MCPToolProvider.tenant_id == tenant_id).order_by(MCPToolProvider.name)
        mcp_providers = self._session.scalars(stmt).all()

        if not mcp_providers:
            return []

        # Batch query all users to avoid N+1 problem
        user_ids = {provider.user_id for provider in mcp_providers}
        users = self._session.scalars(select(Account).where(Account.id.in_(user_ids))).all()
        user_name_map = {user.id: user.name for user in users}

        return [
            ToolTransformService.mcp_provider_to_user_provider(
                provider,
                user_name=user_name_map.get(provider.user_id, ""),
                include_sensitive=include_sensitive,
            )
            for provider in mcp_providers
        ]

    # ========== OAuth and Credentials Operations ==========

    def update_provider_credentials(
        self, *, provider_id: str, tenant_id: str, credentials: dict[str, Any], authed: bool | None = None
    ) -> None:
        """
        Update provider credentials with encryption.

        Args:
            provider_id: Provider ID
            tenant_id: Tenant ID
            credentials: Credentials to save
            authed: Whether provider is authenticated (None means keep current state)
        """
        from adapters.tools.mcp_provider import MCPToolProviderController

        # Get provider from current session
        provider = self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id)

        # Encrypt new credentials
        provider_controller = MCPToolProviderController.from_db(provider)
        tool_configuration = ProviderConfigEncrypter(
            tenant_id=provider.tenant_id,
            config=list(provider_controller.get_credentials_schema()),
            provider_config_cache=NoOpProviderCredentialCache(),
        )
        encrypted_credentials = tool_configuration.encrypt(credentials)

        # Update provider
        provider.updated_at = datetime.now()
        provider.encrypted_credentials = json.dumps({**provider.credentials, **encrypted_credentials})

        if authed is not None:
            provider.authed = authed
            if not authed:
                provider.tools = EMPTY_TOOLS_JSON

        # Flush changes to database
        self._session.flush()

    def save_oauth_data(
        self, provider_id: str, tenant_id: str, data: dict[str, Any], data_type: OAuthDataType = OAuthDataType.MIXED
    ) -> None:
        """
        Save OAuth-related data (tokens, client info, code verifier).

        Args:
            provider_id: Provider ID
            tenant_id: Tenant ID
            data: Data to save (tokens, client info, or code verifier)
            data_type: Type of OAuth data to save
        """
        # Determine if this makes the provider authenticated
        authed = (
            data_type == OAuthDataType.TOKENS or (data_type == OAuthDataType.MIXED and "access_token" in data) or None
        )

        # update_provider_credentials will validate provider existence
        self.update_provider_credentials(provider_id=provider_id, tenant_id=tenant_id, credentials=data, authed=authed)

    def clear_provider_credentials(self, *, provider_id: str, tenant_id: str) -> None:
        """
        Clear all credentials for a provider.

        Args:
            provider_id: Provider ID
            tenant_id: Tenant ID
        """
        # Get provider from current session
        provider = self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id)

        provider.tools = EMPTY_TOOLS_JSON
        provider.encrypted_credentials = EMPTY_CREDENTIALS_JSON
        provider.updated_at = datetime.now()
        provider.authed = False

    # ========== Private Helper Methods ==========

    def _check_provider_exists(self, tenant_id: str, name: str, server_url_hash: str, server_identifier: str) -> None:
        """Check if provider with same attributes already exists."""
        stmt = select(MCPToolProvider).where(
            MCPToolProvider.tenant_id == tenant_id,
            or_(
                MCPToolProvider.name == name,
                MCPToolProvider.server_url_hash == server_url_hash,
                MCPToolProvider.server_identifier == server_identifier,
            ),
        )
        existing_provider = self._session.scalar(stmt)

        if existing_provider:
            if existing_provider.name == name:
                raise ValueError(f"MCP tool {name} already exists")
            if existing_provider.server_url_hash == server_url_hash:
                raise ValueError("MCP tool with this server URL already exists")
            if existing_provider.server_identifier == server_identifier:
                raise ValueError(f"MCP tool {server_identifier} already exists")

    def _prepare_icon(self, icon: str, icon_type: str, icon_background: str) -> str:
        """Prepare icon data for storage."""
        if icon_type == "emoji":
            return json.dumps({"content": icon, "background": icon_background})
        return icon

    def _encrypt_dict_fields(self, data: dict[str, Any], secret_fields: list[str], tenant_id: str) -> Mapping[str, str]:
        """Encrypt specified fields in a dictionary.

        Args:
            data: Dictionary containing data to encrypt
            secret_fields: List of field names to encrypt
            tenant_id: Tenant ID for encryption

        Returns:
            JSON string of encrypted data
        """
        from core.tools.utils.encryption import create_provider_encrypter
        from runtime_contracts.provider_entities import BasicProviderConfig, ProviderConfigType

        # Create config for secret fields
        config = [BasicProviderConfig(type=ProviderConfigType.SECRET_INPUT, name=field) for field in secret_fields]

        encrypter_instance, _ = create_provider_encrypter(
            tenant_id=tenant_id,
            config=config,
            cache=NoOpProviderCredentialCache(),
        )

        encrypted_data = encrypter_instance.encrypt(data)
        return encrypted_data

    def _prepare_encrypted_dict(self, headers: dict[str, str], tenant_id: str) -> str:
        """Encrypt headers and prepare for storage."""
        # All headers are treated as secret
        return json.dumps(self._encrypt_dict_fields(headers, list(headers.keys()), tenant_id))

    _ACTION_TO_OAUTH: dict[AuthActionType, OAuthDataType] = {
        AuthActionType.SAVE_CLIENT_INFO: OAuthDataType.CLIENT_INFO,
        AuthActionType.SAVE_TOKENS: OAuthDataType.TOKENS,
        AuthActionType.SAVE_CODE_VERIFIER: OAuthDataType.CODE_VERIFIER,
    }

    def execute_auth_actions(self, auth_result: AuthResult) -> dict[str, str]:
        """
        Execute the actions returned by the auth function.

        This method processes the AuthResult and performs the necessary database operations.

        Args:
            auth_result: The result from the auth function

        Returns:
            The response from the auth result
        """
        for action in auth_result.actions:
            oauth_type = self._ACTION_TO_OAUTH.get(action.action_type)
            if oauth_type is not None and action.provider_id is not None and action.tenant_id is not None:
                self.save_oauth_data(action.provider_id, action.tenant_id, action.data, oauth_type)

        return auth_result.response

    def get_provider_for_url_validation(self, *, tenant_id: str, provider_id: str) -> ProviderUrlValidationData:
        """
        Get provider data required for URL validation.
        This method performs database read and should be called within a session.

        Returns:
            ProviderUrlValidationData: Data needed for standalone URL validation
        """
        provider = self.get_provider_by_id(provider_id=provider_id, tenant_id=tenant_id)
        provider_entity = provider.to_entity()
        return ProviderUrlValidationData(
            current_server_url_hash=provider.server_url_hash,
            headers=provider_entity.headers,
            timeout=provider_entity.timeout,
            sse_read_timeout=provider_entity.sse_read_timeout,
        )

    def _handle_integrity_error(
        self, error: IntegrityError, name: str, server_url: str, server_identifier: str
    ) -> None:
        """Handle database integrity errors with user-friendly messages."""
        error_msg = str(error.orig)
        if "unique_mcp_provider_name" in error_msg:
            raise ValueError(f"MCP tool {name} already exists")
        if "unique_mcp_provider_server_url" in error_msg:
            raise ValueError(f"MCP tool {server_url} already exists")
        if "unique_mcp_provider_server_identifier" in error_msg:
            raise ValueError(f"MCP tool {server_identifier} already exists")
        raise error

    def _is_valid_url(self, url: str) -> bool:
        """Validate URL format."""
        if not url:
            return False
        try:
            parsed = urlparse(url)
            return all([parsed.scheme, parsed.netloc]) and parsed.scheme in ["http", "https"]
        except (ValueError, TypeError):
            return False

    def _update_optional_fields(self, mcp_provider: MCPToolProvider, configuration: MCPConfiguration) -> None:
        """Update optional configuration fields using setattr for cleaner code."""
        field_mapping = {"timeout": configuration.timeout, "sse_read_timeout": configuration.sse_read_timeout}

        for field, value in field_mapping.items():
            if value is not None:
                setattr(mcp_provider, field, value)

    def _process_headers(self, headers: dict[str, str], mcp_provider: MCPToolProvider, tenant_id: str) -> str | None:
        """Process headers update, handling empty dict to clear headers."""
        if not headers:
            return None

        # Merge with existing headers to preserve masked values
        final_headers = self._merge_headers_with_masked(incoming_headers=headers, mcp_provider=mcp_provider)
        return self._prepare_encrypted_dict(final_headers, tenant_id)

    def _process_credentials(
        self, authentication: MCPAuthentication, mcp_provider: MCPToolProvider, tenant_id: str
    ) -> str:
        """Process credentials update, handling masked values."""
        # Merge with existing credentials
        final_client_id, final_client_secret = self._merge_credentials_with_masked(
            authentication.client_id, authentication.client_secret, mcp_provider
        )

        # Build and encrypt
        return self._build_and_encrypt_credentials(final_client_id, final_client_secret, tenant_id)

    def _merge_headers_with_masked(
        self, incoming_headers: dict[str, str], mcp_provider: MCPToolProvider
    ) -> dict[str, str]:
        """Merge incoming headers with existing ones, preserving unchanged masked values.

        Args:
            incoming_headers: Headers from frontend (may contain masked values)
            mcp_provider: The MCP provider instance

        Returns:
            Final headers dict with proper values (original for unchanged masked, new for changed)
        """
        mcp_provider_entity = mcp_provider.to_entity()
        existing_decrypted = mcp_provider_entity.decrypt_headers()
        existing_masked = mcp_provider_entity.masked_headers()

        return {
            key: (str(existing_decrypted[key]) if key in existing_masked and value == existing_masked[key] else value)
            for key, value in incoming_headers.items()
            if key in existing_decrypted or value != existing_masked.get(key)
        }

    def _merge_credentials_with_masked(
        self,
        client_id: str,
        client_secret: str | None,
        mcp_provider: MCPToolProvider,
    ) -> tuple[
        str,
        str | None,
    ]:
        """Merge incoming credentials with existing ones, preserving unchanged masked values.

        Args:
            client_id: Client ID from frontend (may be masked)
            client_secret: Client secret from frontend (may be masked)
            mcp_provider: The MCP provider instance

        Returns:
            Tuple of (final_client_id, final_client_secret)
        """
        mcp_provider_entity = mcp_provider.to_entity()
        existing_decrypted = mcp_provider_entity.decrypt_credentials()
        existing_masked = mcp_provider_entity.masked_credentials()

        # Check if client_id is masked and unchanged
        final_client_id = client_id
        if existing_masked.get("client_id") and client_id == existing_masked["client_id"]:
            # Use existing decrypted value
            final_client_id = existing_decrypted.get("client_id", client_id)

        # Check if client_secret is masked and unchanged
        final_client_secret = client_secret
        if existing_masked.get("client_secret") and client_secret == existing_masked["client_secret"]:
            # Use existing decrypted value
            final_client_secret = existing_decrypted.get("client_secret", client_secret)

        return final_client_id, final_client_secret

    def _build_and_encrypt_credentials(self, client_id: str, client_secret: str | None, tenant_id: str) -> str:
        """Build credentials and encrypt sensitive fields."""
        # Create a flat structure with all credential data
        credentials_data = {
            "client_id": client_id,
            "client_name": CLIENT_NAME,
            "is_dynamic_registration": False,
        }
        secret_fields = []
        if client_secret is not None:
            credentials_data["encrypted_client_secret"] = client_secret
            secret_fields = ["encrypted_client_secret"]
        client_info = self._encrypt_dict_fields(credentials_data, secret_fields, tenant_id)
        return json.dumps({"client_information": client_info})


@dataclass(frozen=True, slots=True)
class MCPProviders:
    """Each provider operation owns a bounded transaction. No mapped objects escape to discovery or OAuth."""

    sessions: sessionmaker[Session]

    def create(
        self, tenant_id: str, account_id: str, data: ProviderInput, mode: IdentityMode
    ) -> tuple[ToolProviderApiEntity, MCPProviderEntity]:
        """Insert in the caller workspace and capture the connection used for initial discovery before commit."""
        with self.sessions.begin() as session:
            store = MCPProviderStore(session)
            saved = store.create_provider(
                tenant_id=tenant_id,
                user_id=account_id,
                name=data.name,
                server_url=data.server_url,
                icon=data.icon,
                icon_type=data.icon_type,
                icon_background=data.icon_background,
                server_identifier=data.server_identifier,
                configuration=data.configuration,
                headers=data.headers,
                authentication=data.authentication,
                identity_mode=mode,
            )

            return saved, store.get_provider_entity_by_id(tenant_id=tenant_id, provider_id=saved.id)

    def discovery(
        self, key: ProviderKey, snapshot: MCPProviderEntity, result: ReconnectResult
    ) -> ToolProviderApiEntity:
        """Apply initial discovery only while the saved provider still has the same connection."""
        with self.sessions.begin() as session:
            store = MCPProviderStore(session)
            provider = store.lock_connection(key, snapshot)
            provider.authed = result.authed
            provider.tools = result.tools
            return store.describe(provider)

    def validation_data(self, key: ProviderKey) -> ProviderUrlValidationData:
        """Read the workspace provider and detach only URL validation inputs."""
        with self.sessions() as session:
            return MCPProviderStore(session).get_provider_for_url_validation(
                tenant_id=key.tenant_id, provider_id=key.provider_id
            )

    def update(
        self, key: ProviderKey, data: ProviderInput, result: ServerUrlValidationResult, mode: IdentityMode | None
    ) -> None:
        """Apply validation to the locked provider. Keep the current mode when the caller cannot change it."""
        with self.sessions.begin() as session:
            MCPProviderStore(session).update_provider(
                tenant_id=key.tenant_id,
                provider_id=key.provider_id,
                name=data.name,
                server_url=data.server_url,
                icon=data.icon,
                icon_type=data.icon_type,
                icon_background=data.icon_background,
                server_identifier=data.server_identifier,
                configuration=data.configuration,
                headers=data.headers,
                authentication=data.authentication,
                identity_mode=mode,
                validation_result=result,
            )

    def delete(self, key: ProviderKey) -> None:
        """Delete the scoped provider in one transaction or fail with a missing provider."""
        with self.sessions.begin() as session:
            MCPProviderStore(session).delete_provider(tenant_id=key.tenant_id, provider_id=key.provider_id)

    def describe(self, key: ProviderKey) -> ToolProviderApiEntity:
        """Read and mask the scoped provider within one session."""
        with self.sessions() as session:
            store = MCPProviderStore(session)
            return store.describe(store.get_provider_by_id(tenant_id=key.tenant_id, provider_id=key.provider_id))

    def list_providers(self, tenant_id: str) -> list[ToolProviderApiEntity]:
        """Read the scoped catalogue and omit sensitive header and OAuth projections."""
        with self.sessions() as session:
            return MCPProviderStore(session).list_providers(tenant_id=tenant_id, include_sensitive=False)

    def catalog_entries(self, tenant_id: str) -> list[ToolProviderApiEntity]:
        """The mixed Console catalogue includes masked configuration, unlike the lightweight tools list."""
        with self.sessions() as session:
            return MCPProviderStore(session).list_providers(tenant_id=tenant_id, include_sensitive=True)

    def snapshot(self, key: ProviderKey) -> MCPProviderEntity:
        """Detach a scoped provider and its encrypted credentials before any remote call."""
        with self.sessions() as session:
            return MCPProviderStore(session).get_provider_entity_by_id(
                tenant_id=key.tenant_id, provider_id=key.provider_id
            )

    def refresh(self, key: ProviderKey, provider: MCPProviderEntity, tools: list[MCPTool]) -> ToolProviderApiEntity:
        """Publish retrieved tools only to the original authorized server. Preserve the Console refresh projection."""
        with self.sessions.begin() as session:
            row = MCPProviderStore(session).get_provider_by_id(tenant_id=key.tenant_id, provider_id=key.provider_id)
            session.refresh(row, with_for_update=True)
            if not row.authed or row.server_url != provider.server_url or row.headers != provider.headers:
                raise ValueError("Please auth the tool first")
            row.tools = json.dumps([tool.model_dump() | {"description": tool.description or ""} for tool in tools])
            row.updated_at = datetime.now()
            session.flush()
            user = row.load_user(session)
            name = user.name if user else ""
            response = provider.to_api_response(user_name=name)
            response["tools"] = ToolTransformService.mcp_tool_to_user_tool(tools, user_name=name)
            response["plugin_unique_identifier"] = provider.server_identifier
            return ToolProviderApiEntity(**response)

    def authorize(self, key: ProviderKey, provider: MCPProviderEntity, result: AuthResult | None) -> dict[str, str]:
        """After a successful probe, write only to the original locked connection without re-encrypting secrets."""
        with self.sessions.begin() as session:
            store = MCPProviderStore(session)
            row = store.lock_connection(key, provider)
            if result is not None:
                if any(
                    (action.tenant_id is not None and action.tenant_id != key.tenant_id)
                    or (action.provider_id is not None and action.provider_id != key.provider_id)
                    for action in result.actions
                ):
                    raise ProviderNotFoundError("MCP tool not found")
                return store.execute_auth_actions(result)
            row.authed = True
            row.updated_at = datetime.now()
            return {"result": "success"}

    def clear(self, key: ProviderKey, provider: MCPProviderEntity) -> None:
        """Clear a failed connection only if its authorization snapshot is still current."""
        with self.sessions.begin() as session:
            store = MCPProviderStore(session)
            store.lock_connection(key, provider)
            store.clear_provider_credentials(tenant_id=key.tenant_id, provider_id=key.provider_id)

    def save_tokens(self, key: ProviderKey, server_url_hash: str, tokens: OAuthTokens) -> None:
        """Commit callback tokens only while the tenant, provider and original server URL still match."""
        with self.sessions.begin() as session:
            store = MCPProviderStore(session)
            row = store.get_provider_by_id(tenant_id=key.tenant_id, provider_id=key.provider_id)
            session.refresh(row, with_for_update=True)
            if row.server_url_hash != server_url_hash:
                raise ProviderChangedError()
            store.save_oauth_data(key.provider_id, key.tenant_id, tokens.model_dump(), OAuthDataType.TOKENS)
