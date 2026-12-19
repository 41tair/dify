"""MCP network operations on detached provider snapshots."""

import hashlib
import json
import logging
from urllib.parse import urlparse

from clients.mcp.auth.auth_flow import auth, handle_callback
from clients.mcp.auth_client import MCPClientWithAuthRetry
from clients.mcp.error import MCPAuthError, MCPError, MCPRefreshTokenError
from clients.mcp.mcp_client import MCPClient
from clients.mcp.provider import MCPProviderEntity
from core.helper import encrypter
from runtime_contracts.mcp.provider import (
    UNCHANGED_SERVER_URL_PLACEHOLDER,
    AuthResult,
    ProviderUrlValidationData,
    ReconnectResult,
    ServerUrlValidationResult,
)
from runtime_contracts.mcp.types import OAuthTokens, Tool
from services.tools.mcp_providers import AuthorizationFailedError, ProviderKey

logger = logging.getLogger(__name__)


class MCPRemote:
    """Perform discovery and OAuth without retaining a database session."""

    @staticmethod
    def validate_server_url_standalone(
        *,
        tenant_id: str,
        new_server_url: str,
        validation_data: ProviderUrlValidationData,
    ) -> ServerUrlValidationResult:
        """
        Validate server URL change by attempting to connect to the new server.
        This method performs network operations and MUST be called OUTSIDE of any database session
        to avoid holding locks during network I/O.

        Args:
            tenant_id: Tenant ID for encryption
            new_server_url: The new server URL to validate
            validation_data: Scoped snapshot with the submitted replacement headers resolved.

        Returns:
            ServerUrlValidationResult: Validation result with connection status and tools if successful
        """
        # Handle hidden/unchanged URL
        if UNCHANGED_SERVER_URL_PLACEHOLDER in new_server_url:
            return ServerUrlValidationResult(needs_validation=False)

        # Validate URL format
        parsed = urlparse(new_server_url)
        if not all([parsed.scheme, parsed.netloc]) or parsed.scheme not in ["http", "https"]:
            raise ValueError("Server URL is not valid.")

        # Always encrypt and hash the URL
        encrypted_server_url = encrypter.encrypt_token(tenant_id, new_server_url)
        new_server_url_hash = hashlib.sha256(new_server_url.encode()).hexdigest()

        # Check if URL is actually different
        if new_server_url_hash == validation_data.current_server_url_hash:
            # URL hasn't changed, but still return the encrypted data
            return ServerUrlValidationResult(
                needs_validation=False,
                encrypted_server_url=encrypted_server_url,
                server_url_hash=new_server_url_hash,
            )

        # Perform network validation - this is the expensive operation that should be outside session
        headers = validation_data.headers.get_secret_value()
        try:
            reconnect_result = MCPRemote.reconnect(
                server_url=new_server_url,
                headers=headers.copy(),
                timeout=validation_data.timeout,
                sse_read_timeout=validation_data.sse_read_timeout,
            )
        except ValueError:
            # A remote error can include part of an authorization header, even without its scheme.
            if headers:
                raise ValueError("Failed to re-connect MCP server") from None
            raise
        return ServerUrlValidationResult(
            needs_validation=True,
            validation_passed=True,
            reconnect_result=reconnect_result,
            encrypted_server_url=encrypted_server_url,
            server_url_hash=new_server_url_hash,
        )

    @staticmethod
    def reconnect(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout: float | None,
        sse_read_timeout: float | None,
    ) -> ReconnectResult:
        """
        Attempt to connect to MCP server with given URL.
        This is a static method that performs network I/O without database access.
        """

        try:
            with MCPClient(
                server_url=server_url,
                headers=headers,
                timeout=timeout,
                sse_read_timeout=sse_read_timeout,
            ) as mcp_client:
                tools = mcp_client.list_tools()
                # Ensure tool descriptions are non-null in payload
                tools_payload = []
                for t in tools:
                    d = t.model_dump()
                    if d.get("description") is None:
                        d["description"] = ""
                    tools_payload.append(d)
                return ReconnectResult(
                    authed=True,
                    tools=json.dumps(tools_payload),
                    encrypted_credentials="{}",
                )
        except MCPAuthError:
            return ReconnectResult(authed=False, tools="[]", encrypted_credentials="{}")
        except MCPError as e:
            raise ValueError(f"Failed to re-connect MCP server: {e}") from e

    @staticmethod
    def tools(provider: MCPProviderEntity) -> list[Tool]:
        """Fetch remote tools with the stored headers and token after the provider read has closed."""
        headers = provider.decrypt_headers()
        tokens = provider.retrieve_tokens()
        if tokens:
            headers["Authorization"] = f"{tokens.token_type.capitalize()} {tokens.access_token}"
        server_url = provider.decrypt_server_url()
        try:
            with MCPClientWithAuthRetry(
                server_url=server_url,
                headers=headers,
                timeout=provider.timeout,
                sse_read_timeout=provider.sse_read_timeout,
                provider_entity=provider,
            ) as client:
                return client.list_tools()
        except MCPError as error:
            raise ValueError(f"Failed to connect to MCP server: {error}") from error

    @staticmethod
    def authorize(provider: MCPProviderEntity, code: str | None) -> AuthResult | None:
        """Probe stored credentials and pass discovery hints through OAuth. None indicates direct success."""
        server_url = provider.decrypt_server_url()
        headers = provider.decrypt_authentication()
        try:
            with MCPClient(
                server_url=server_url,
                headers=headers,
                timeout=provider.timeout,
                sse_read_timeout=provider.sse_read_timeout,
            ):
                return None
        except MCPAuthError as challenge:
            try:
                return auth(
                    provider,
                    code,
                    resource_metadata_url=challenge.resource_metadata_url,
                    scope_hint=challenge.scope_hint,
                )
            except MCPRefreshTokenError as error:
                raise AuthorizationFailedError(
                    f"Failed to refresh token, please try to authorize again: {error}"
                ) from error
        except (MCPError, ValueError) as error:
            parsed = urlparse(server_url)
            logger.warning(
                "MCP authorization failed for provider %s (url=%s)",
                provider.id,
                f"{parsed.scheme}://{parsed.hostname}{parsed.path}",
                exc_info=True,
            )
            raise AuthorizationFailedError(f"Failed to connect to MCP server: {error}") from error

    @staticmethod
    def callback(state: str, code: str) -> tuple[ProviderKey, str, OAuthTokens]:
        """Exchange trusted state for the provider key, original URL digest and tokens."""
        target, tokens = handle_callback(state, code)
        return (
            ProviderKey(target.tenant_id, target.provider_id),
            hashlib.sha256(target.server_url.encode()).hexdigest(),
            tokens,
        )
