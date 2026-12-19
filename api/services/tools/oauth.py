"""Workspace tool OAuth authorization with detached callback data and one-use browser contexts."""

from collections.abc import Callable, Mapping
from typing import Protocol

from core.plugin.entities.plugin_daemon import PluginOAuthCredentialsResponse
from domain.plugins.provider_id import normalize_tool_provider_id
from enums.credentials import CredentialType, PermissionEnum
from runtime_contracts.plugin.oauth import PluginOAuthAuthorizationUrlResponse
from services.plugin.dispatch_identity import PluginOAuthClientConfig
from services.tools.builtin_credentials import BuiltinToolCredentials


class ToolOAuthDeniedError(Exception):
    """A missing client or mismatched callback cannot authorize a workspace connection."""


class OAuthContexts(Protocol):
    def create_proxy_context(
        self, *, user_id: str, tenant_id: str, plugin_id: str, provider: str, extra_data: Mapping[str, object]
    ) -> str: ...
    def use_proxy_context(self, context_id: str) -> Mapping[str, str] | None: ...
    def validate_plugin_context(
        self, context: Mapping[str, str], *, plugin_id: str, provider: str, plugin_unique_identifier: str
    ) -> None: ...


class OAuthTransport(Protocol):
    def get_authorization_url(
        self,
        *,
        tenant_id: str,
        user_id: str,
        plugin_id: str,
        provider: str,
        redirect_uri: str,
        system_credentials: Mapping[str, object],
        plugin_unique_identifier: str,
    ) -> PluginOAuthAuthorizationUrlResponse: ...
    def get_credentials_from_raw_request(
        self,
        *,
        tenant_id: str,
        user_id: str,
        plugin_id: str,
        provider: str,
        redirect_uri: str,
        system_credentials: Mapping[str, object],
        plugin_unique_identifier: str,
        raw_request: bytes,
    ) -> PluginOAuthCredentialsResponse: ...


class ClientResolver(Protocol):
    def get_oauth_client(self, tenant_id: str, provider: str) -> PluginOAuthClientConfig | None: ...


def _visibility(value: str | None) -> str:
    """Only explicit team-wide consent changes the personal default, including for legacy contexts."""
    return PermissionEnum.ALL_TEAM.value if value == PermissionEnum.ALL_TEAM else PermissionEnum.ONLY_ME.value


class ToolOAuthService:
    def __init__(
        self,
        *,
        clients: ClientResolver,
        credentials: BuiltinToolCredentials,
        contexts: OAuthContexts,
        transport: Callable[[], OAuthTransport],
        console_api_url: str,
        context_max_age: int,
    ) -> None:
        self._clients = clients
        self._credentials = credentials
        self._contexts = contexts
        self._transport = transport
        self._base = console_api_url
        self.context_max_age = context_max_age

    def _client(self, tenant_id: str, provider: str) -> PluginOAuthClientConfig:
        """Resolve the current package and its workspace or verified system client."""
        client = self._clients.get_oauth_client(tenant_id, provider)
        if client is None:
            raise ToolOAuthDeniedError("no oauth available client config found for this tool provider")
        return client

    def _redirect_uri(self, provider: str) -> str:
        """Keep the original provider spelling for the callback URL registered with the client."""
        return f"{self._base}/console/api/oauth/plugin/{provider}/tool/callback"

    def authorize(
        self, tenant_id: str, user_id: str, provider: str, visibility: str | None
    ) -> tuple[str, PluginOAuthAuthorizationUrlResponse]:
        """Bind admitted user, workspace, package and visibility before opening the authorization page."""
        plugin_id, provider_name = normalize_tool_provider_id(provider).rsplit("/", 1)
        client = self._client(tenant_id, provider)
        context_id = self._contexts.create_proxy_context(
            user_id=user_id,
            tenant_id=tenant_id,
            plugin_id=plugin_id,
            provider=provider_name,
            extra_data={
                "visibility": _visibility(visibility),
                "plugin_unique_identifier": client.plugin_unique_identifier,
            },
        )
        url = self._transport().get_authorization_url(
            tenant_id=tenant_id,
            user_id=user_id,
            plugin_id=plugin_id,
            provider=provider_name,
            redirect_uri=self._redirect_uri(provider),
            system_credentials=dict(client.credentials),
            plugin_unique_identifier=client.plugin_unique_identifier,
        )
        return context_id, url

    def complete(self, context_id: str, provider: str, raw_request: bytes) -> str:
        """Consume one context, verify the installed package and reject empty grants before persisting credentials."""
        context = self._contexts.use_proxy_context(context_id)
        if context is None:
            raise ToolOAuthDeniedError("Invalid context_id")
        plugin_id, provider_name = normalize_tool_provider_id(provider).rsplit("/", 1)
        user_id, tenant_id = context["user_id"], context["tenant_id"]
        client = self._client(tenant_id, provider)
        try:
            self._contexts.validate_plugin_context(
                context,
                plugin_id=plugin_id,
                provider=provider_name,
                plugin_unique_identifier=client.plugin_unique_identifier,
            )
        except ValueError as error:
            raise ToolOAuthDeniedError(str(error)) from error
        result = self._transport().get_credentials_from_raw_request(
            tenant_id=tenant_id,
            user_id=user_id,
            plugin_id=plugin_id,
            provider=provider_name,
            redirect_uri=self._redirect_uri(provider),
            system_credentials=dict(client.credentials),
            plugin_unique_identifier=client.plugin_unique_identifier,
            raw_request=raw_request,
        )
        if not result.credentials:
            raise ToolOAuthDeniedError("The plugin returned no OAuth credentials")
        connection = self._credentials.add_builtin_tool_provider(
            user_id=user_id,
            tenant_id=tenant_id,
            provider=provider,
            credentials=dict(result.credentials),
            expires_at=result.expires_at,
            api_type=CredentialType.OAUTH2,
            visibility=_visibility(context.get("visibility")),
        )
        return connection["id"]
