"""Built-in provider credentials for the console and admitted OpenAPI accounts."""

from collections.abc import Callable, Sequence
from typing import Protocol

from domain.plugins.provider_id import InvalidProviderIdError, normalize_tool_provider_id
from enums.credentials import CredentialType, PermissionEnum
from machinery.context import RequestContext
from services.credentials.query import ToolCredentialRecord, ToolRuntimeCredential
from services.tools.builtin_contracts import (
    ApiKeyUnsupportedError,
    CredentialNotVisibleError,
    CredentialSummary,
    CredentialWriteError,
    NewToolCredential,
    ProviderCapabilities,
    ProviderDetails,
    ToolProviderCredentialApiEntity,
    ToolProviderCredentialInfoApiEntity,
)


class CredentialReader(Protocol):
    def list_tools(
        self, *, workspace_id: str, provider: str, actor_id: str, include_credential_ids: Sequence[str] = ()
    ) -> Sequence[ToolCredentialRecord]: ...

    def get_tool_credential(
        self, *, workspace_id: str, providers: tuple[str, ...], credential_id: str | None
    ) -> ToolRuntimeCredential | None: ...


class CredentialWriter(Protocol):
    def create(self, value: NewToolCredential, *, limit: int) -> str: ...
    def update(self, stored: ToolRuntimeCredential, *, name: str | None, ciphertext: str | None) -> None: ...
    def delete(self, stored: ToolRuntimeCredential) -> None: ...
    def set_default(self, stored: ToolRuntimeCredential) -> None: ...


class CredentialProvider(Protocol):
    def capabilities(self, tenant_id: str, provider: str) -> ProviderCapabilities: ...
    def supported_types(self, tenant_id: str, provider: str) -> list[CredentialType]: ...
    def is_oauth_custom_client_enabled(self, tenant_id: str, provider: str) -> bool: ...
    def mask(
        self, tenant_id: str, records: Sequence[ToolCredentialRecord]
    ) -> list[ToolProviderCredentialApiEntity]: ...
    def prepare_create(
        self, tenant_id: str, provider: str, user_id: str, api_type: CredentialType, credentials: dict[str, object]
    ) -> str: ...
    def prepare_update(
        self, stored: ToolRuntimeCredential, user_id: str, credentials: dict[str, object]
    ) -> tuple[str, Callable[[], None]]: ...
    def prepare_delete(self, stored: ToolRuntimeCredential) -> Callable[[], None]: ...


def provider_names(provider: str) -> tuple[str, ...]:
    """Include short names for first-party plugins and preserve unparseable hardcoded IDs."""
    try:
        organization, _, short = normalize_tool_provider_id(provider).split("/")
    except InvalidProviderIdError:
        return (provider,)
    return (provider, short) if organization == "langgenius" and short != provider else (provider,)


class BuiltinToolCredentials:
    """Manage credentials in an admitted workspace. Only the console accepts borrowed picker IDs."""

    MAX_CREDENTIALS = 100

    def __init__(self, *, queries: CredentialReader, writer: CredentialWriter, providers: CredentialProvider):
        self._queries = queries
        self._writer = writer
        self._providers = providers

    def get_builtin_tool_provider_credentials(
        self, tenant_id: str, provider_name: str, user_id: str, include_credential_ids: Sequence[str] | None = None
    ) -> list[ToolProviderCredentialApiEntity]:
        """Return masked selectable credentials, including explicitly referenced borrowed rows."""
        records = self._queries.list_tools(
            workspace_id=tenant_id,
            provider=provider_name,
            actor_id=user_id,
            include_credential_ids=include_credential_ids or (),
        )
        return self._providers.mask(tenant_id, records) if records else []

    def get_builtin_tool_provider_credential_info(
        self, tenant_id: str, provider: str, user_id: str, include_credential_ids: Sequence[str] | None = None
    ) -> ToolProviderCredentialInfoApiEntity:
        """Resolve the provider before listing credentials and the workspace OAuth setting."""
        types = self._providers.supported_types(tenant_id, provider)
        credentials = self.get_builtin_tool_provider_credentials(tenant_id, provider, user_id, include_credential_ids)
        return ToolProviderCredentialInfoApiEntity(
            supported_credential_types=types,
            credentials=credentials,
            is_oauth_custom_client_enabled=self._providers.is_oauth_custom_client_enabled(tenant_id, provider),
        )

    def add_builtin_tool_provider(
        self,
        user_id: str,
        api_type: CredentialType,
        tenant_id: str,
        provider: str,
        credentials: dict[str, object],
        expires_at: int | None = -1,
        name: str | None = None,
        visibility: str | None = None,
    ) -> dict[str, str]:
        """Validate before taking the creation lock. Return only the committed ID and result."""
        try:
            encrypted = self._providers.prepare_create(tenant_id, provider, user_id, api_type, credentials)
            scope = PermissionEnum(visibility) if visibility else PermissionEnum.ALL_TEAM
            if scope == PermissionEnum.PARTIAL_TEAM:
                raise ValueError("partial_members visibility is no longer supported for plugin credentials")
            value = NewToolCredential(
                tenant_id=tenant_id,
                user_id=user_id,
                provider=provider,
                credential_type=api_type,
                encrypted_credentials=encrypted,
                name=name,
                expires_at=expires_at if expires_at is not None else -1,
                visibility=scope,
            )
            credential_id = self._writer.create(value, limit=self.MAX_CREDENTIALS)
        except Exception as exc:
            raise CredentialWriteError(str(exc)) from exc
        return {"result": "success", "id": credential_id}

    def _stored(self, tenant_id: str, provider: str, credential_id: str) -> ToolRuntimeCredential | None:
        """Return detached state so plugin validation never holds the read transaction."""
        return self._queries.get_tool_credential(
            workspace_id=tenant_id, providers=provider_names(provider), credential_id=credential_id
        )

    def update_builtin_tool_provider(
        self,
        user_id: str,
        tenant_id: str,
        provider: str,
        credential_id: str,
        credentials: dict[str, object] | None = None,
        name: str | None = None,
    ) -> dict[str, str]:
        """Preserve visibility and non-editable secrets. Invalidate only after a committed rotation."""
        stored = self._stored(tenant_id, provider, credential_id)
        if stored is None:
            raise CredentialWriteError(f"you have not added provider {provider}")
        invalidate = None
        ciphertext = None
        try:
            if CredentialType.of(stored.credential_type).is_editable() and credentials:
                ciphertext, invalidate = self._providers.prepare_update(stored, user_id, credentials)
            self._writer.update(stored, name=name, ciphertext=ciphertext)
        except Exception as exc:
            raise CredentialWriteError(str(exc)) from exc
        if invalidate is not None:
            invalidate()
        return {"result": "success"}

    def delete_builtin_tool_provider(self, tenant_id: str, provider: str, credential_id: str) -> dict[str, str]:
        """Resolve the provider before deleting. Invalidate both credential caches after commit."""
        stored = self._stored(tenant_id, provider, credential_id)
        if stored is None:
            raise ValueError(f"you have not added provider {provider}")
        invalidate = self._providers.prepare_delete(stored)
        self._writer.delete(stored)
        invalidate()
        return {"result": "success"}

    def set_default_provider(self, tenant_id: str, provider: str, id: str) -> dict[str, str]:
        """Require a workspace provider credential before atomically switching its default."""
        stored = self._stored(tenant_id, provider, id)
        if stored is None:
            raise ValueError("provider not found")
        self._writer.set_default(stored)
        return {"result": "success"}

    def _summaries(self, ctx: RequestContext, provider: str) -> list[CredentialSummary]:
        """Return account-visible names and selection metadata without exposing any secrets."""
        rows = self.get_builtin_tool_provider_credentials(
            tenant_id=ctx.active_workspace_id, provider_name=provider, user_id=ctx.account_id
        )
        return [CredentialSummary(c.id, c.name, c.is_default, c.credential_type) for c in rows]

    def describe(self, ctx: RequestContext, provider: str) -> ProviderDetails:
        """Distinguish workspace configuration from the caller's visible default."""
        workspace = ctx.active_workspace_id
        capabilities = self._providers.capabilities(workspace, provider)
        saved = self._summaries(ctx, provider)
        configured = (
            not capabilities.needs_credentials
            or self._queries.get_tool_credential(
                workspace_id=workspace, providers=provider_names(provider), credential_id=None
            )
            is not None
        )
        return ProviderDetails(capabilities, configured, saved, next((c for c in saved if c.is_default), None))

    def _visible(self, ctx: RequestContext, provider: str, credential_id: str) -> CredentialSummary:
        """Reject hidden and missing credentials identically before any OpenAPI mutation."""
        for credential in self._summaries(ctx, provider):
            if credential.id == credential_id:
                return credential
        raise CredentialNotVisibleError()

    def create_api_key(
        self, ctx: RequestContext, provider: str, credentials: dict[str, object], name: str | None
    ) -> CredentialSummary:
        """Require API-key support and return the new visible selection after commit."""
        if CredentialType.API_KEY not in self._providers.supported_types(ctx.active_workspace_id, provider):
            raise ApiKeyUnsupportedError()
        saved = self.add_builtin_tool_provider(
            ctx.account_id, CredentialType.API_KEY, ctx.active_workspace_id, provider, credentials, name=name
        )
        return self._visible(ctx, provider, saved["id"])

    def replace_api_key(
        self, ctx: RequestContext, provider: str, credential_id: str, credentials: dict[str, object], name: str | None
    ) -> CredentialSummary:
        """Only visible API keys may be rotated. Read back the persisted selection."""
        if self._visible(ctx, provider, credential_id).credential_type != CredentialType.API_KEY:
            raise ApiKeyUnsupportedError()
        self.update_builtin_tool_provider(
            ctx.account_id, ctx.active_workspace_id, provider, credential_id, credentials, name
        )
        return self._visible(ctx, provider, credential_id)

    def delete_visible(self, ctx: RequestContext, provider: str, credential_id: str) -> None:
        """Remove an OpenAPI caller's visible credential, including OAuth credentials."""
        self._visible(ctx, provider, credential_id)
        self.delete_builtin_tool_provider(ctx.active_workspace_id, provider, credential_id)
