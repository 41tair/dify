"""Coordinate workspace MCP writes and discovery without retaining a connection during remote work."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from runtime_contracts.mcp.provider import (
    AuthResult,
    IdentityMode,
    MCPAuthentication,
    MCPConfiguration,
    ProviderUrlValidationData,
    ReconnectResult,
    ServerUrlValidationResult,
)
from runtime_contracts.mcp.types import OAuthTokens, Tool

logger = logging.getLogger(__name__)


class ProviderNotFoundError(ValueError):
    """A missing or malformed provider ID in the admitted workspace."""


class ProviderChangedError(ValueError):
    """The connection changed while the remote request was in flight."""

    def __init__(self) -> None:
        super().__init__("MCP provider connection settings changed. Reload and try again.")


class AuthorizationFailedError(ValueError):
    """An unsuccessful connection or refresh that invalidates the stored authorization."""


class ProviderView(Protocol):
    @property
    def id(self) -> str: ...


class ProviderSnapshot(Protocol):
    @property
    def authed(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class ProviderInput:
    """Already parsed fields common to Console and OpenAPI writes."""

    server_url: str
    name: str
    icon: str
    icon_type: str
    icon_background: str
    server_identifier: str
    configuration: MCPConfiguration
    headers: dict[str, str] = field(repr=False)
    authentication: MCPAuthentication | None


@dataclass(frozen=True, slots=True)
class ProviderKey:
    tenant_id: str
    provider_id: str


class Providers[Snapshot, View](Protocol):
    def create(
        self, tenant_id: str, account_id: str, data: ProviderInput, mode: IdentityMode
    ) -> tuple[View, Snapshot]: ...
    def discovery(self, key: ProviderKey, snapshot: Snapshot, result: ReconnectResult) -> View: ...
    def validation_data(self, key: ProviderKey, data: ProviderInput) -> ProviderUrlValidationData: ...
    def update(
        self,
        key: ProviderKey,
        data: ProviderInput,
        validation: ProviderUrlValidationData,
        result: ServerUrlValidationResult,
        mode: IdentityMode | None,
    ) -> None: ...
    def delete(self, key: ProviderKey) -> None: ...
    def describe(self, key: ProviderKey) -> View: ...
    def list_providers(self, tenant_id: str) -> list[View]: ...
    def snapshot(self, key: ProviderKey) -> Snapshot: ...
    def refresh(self, key: ProviderKey, provider: Snapshot, tools: list[Tool]) -> View: ...
    def authorize(self, key: ProviderKey, provider: Snapshot, result: AuthResult | None) -> dict[str, str]: ...
    def clear(self, key: ProviderKey, provider: Snapshot) -> None: ...
    def save_tokens(self, key: ProviderKey, server_url_hash: str, tokens: OAuthTokens) -> None: ...


class Remote[Snapshot](Protocol):
    def reconnect(
        self, *, server_url: str, headers: dict[str, str], timeout: float | None, sse_read_timeout: float | None
    ) -> ReconnectResult: ...
    def validate_server_url_standalone(
        self, *, tenant_id: str, new_server_url: str, validation_data: ProviderUrlValidationData
    ) -> ServerUrlValidationResult: ...
    def tools(self, provider: Snapshot) -> list[Tool]: ...
    def authorize(self, provider: Snapshot, code: str | None) -> AuthResult | None: ...
    def callback(self, state: str, code: str) -> tuple[ProviderKey, str, OAuthTokens]: ...


@dataclass(frozen=True, slots=True)
class MCPProviderService[Snapshot: ProviderSnapshot, View: ProviderView]:
    providers: Providers[Snapshot, View]
    remote: Remote[Snapshot]
    forwarding_enabled: Callable[[], bool]
    callback_url: str

    def create(self, tenant_id: str, account_id: str, data: ProviderInput, requested: IdentityMode | None) -> View:
        """Commit an admitted provider before discovery. A failed initial fetch leaves the saved provider usable."""
        mode = requested if requested and self.forwarding_enabled() else IdentityMode.OFF
        saved, snapshot = self.providers.create(tenant_id, account_id, data, mode)
        try:
            result = self.remote.reconnect(
                server_url=data.server_url,
                headers=data.headers,
                timeout=data.configuration.timeout,
                sse_read_timeout=data.configuration.sse_read_timeout,
            )
            return self.providers.discovery(ProviderKey(tenant_id, saved.id), snapshot, result)
        except Exception:
            logger.warning("Failed to fetch MCP tools after creation", exc_info=True)
            return saved

    def update(self, key: ProviderKey, data: ProviderInput, *, requested: IdentityMode | None, console: bool) -> None:
        """Validate outside both transactions. Only Console can change mode. Omission preserves the locked value
        unless Console must disable forwarding on this deployment.
        """
        validation = self.providers.validation_data(key, data)
        result = self.remote.validate_server_url_standalone(
            tenant_id=key.tenant_id, new_server_url=data.server_url, validation_data=validation
        )
        mode = None
        if console:
            mode = requested if self.forwarding_enabled() else IdentityMode.OFF
        self.providers.update(key, data, validation, result, mode)

    def describe(self, key: ProviderKey) -> View:
        """Return the masked view of an admitted workspace provider or report it missing."""
        return self.providers.describe(key)

    def delete(self, key: ProviderKey) -> None:
        """Remove only the admitted workspace provider, failing on a missing target."""
        self.providers.delete(key)

    def list_providers(self, tenant_id: str) -> list[View]:
        """List the admitted workspace without exposing header or OAuth credentials."""
        return self.providers.list_providers(tenant_id)

    def refresh(self, key: ProviderKey) -> View:
        """Read a detached authorized provider, discover without a session, then persist the new tools."""
        provider = self.providers.snapshot(key)
        if not provider.authed:
            raise ValueError("Please auth the tool first")
        return self.providers.refresh(key, provider, self.remote.tools(provider))

    def authorize(self, key: ProviderKey, code: str | None) -> dict[str, str]:
        """Persist probe or OAuth success and clear failures only while the same connection is configured."""
        provider = self.providers.snapshot(key)
        try:
            result = self.remote.authorize(provider, code)
        except AuthorizationFailedError:
            self.providers.clear(key, provider)
            raise
        if result is not None:
            return self.providers.authorize(key, provider, result)
        try:
            return self.providers.authorize(key, provider, None)
        except ProviderChangedError:
            raise
        except ValueError as error:
            # Only a successful direct probe historically mapped a failed credential update to a connection error.
            self.providers.clear(key, provider)
            raise ValueError(f"Failed to connect to MCP server: {error}") from error

    def callback(self, state: str, code: str) -> str:
        """Exchange trusted state and persist only for the original workspace, provider and URL before redirecting."""
        key, server_url_hash, tokens = self.remote.callback(state, code)
        self.providers.save_tokens(key, server_url_hash, tokens)
        return self.callback_url
