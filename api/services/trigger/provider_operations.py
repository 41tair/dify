"""Installed provider discovery and provider-scoped subscription operations."""

import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from constants import HIDDEN_VALUE
from core.plugin.entities.plugin_daemon import PluginDaemonInnerError
from enums.credentials import CredentialType
from machinery.context import RequestContext
from models.provider_ids import TriggerProviderID
from services.trigger.api_entities import (
    SubscriptionBuilderApiEntity,
    TriggerProviderApiEntity,
    TriggerProviderSubscriptionApiEntity,
)
from services.trigger.builder_entities import SubscriptionBuilderUpdater, TriggerCreationMethod
from services.trigger.provider_query import TriggerProviderCatalog
from services.trigger.subscription_service import (
    TriggerSubscriptionInvalidError,
    TriggerSubscriptionNotFoundError,
    TriggerSubscriptionProviderError,
)

logger = logging.getLogger(__name__)


@contextmanager
def _subscription_mutation() -> Generator[None]:
    """Translate only mutation failures. Provider discovery and masked reads have separate error contracts."""
    try:
        yield
    except PluginDaemonInnerError as error:
        logger.warning("Trigger subscription operation failed with plugin code %s", error.code)
        raise TriggerSubscriptionProviderError() from error
    except ValueError as error:
        raise TriggerSubscriptionInvalidError(str(error)) from error


class TriggerProviderLookupError(Exception):
    """The requested provider is invalid or absent in the admitted workspace."""


class TriggerOAuthCredentialsError(Exception):
    """OAuth credentials can only be changed through authorization."""


class _AccountLanguage(Protocol):
    @property
    def interface_language(self) -> str | None: ...


class _Subscriptions(Protocol):
    def list(
        self, *, tenant_id: str, account_id: str, provider_id: TriggerProviderID
    ) -> list[TriggerProviderSubscriptionApiEntity]: ...


class _Builders(Protocol):
    def create_trigger_subscription_builder(
        self, *, tenant_id: str, user_id: str, provider_id: TriggerProviderID, credential_type: CredentialType
    ) -> SubscriptionBuilderApiEntity: ...

    def update_and_verify_builder(
        self,
        *,
        tenant_id: str,
        user_id: str,
        provider_id: TriggerProviderID,
        subscription_builder_id: str,
        subscription_builder_updater: SubscriptionBuilderUpdater,
    ) -> Mapping[str, bool]: ...

    def update_and_build_builder(
        self,
        *,
        tenant_id: str,
        user_id: str,
        provider_id: TriggerProviderID,
        subscription_builder_id: str,
        subscription_builder_updater: SubscriptionBuilderUpdater,
    ) -> None: ...


class _Management(Protocol):
    def update(
        self,
        *,
        tenant_id: str,
        subscription_id: str,
        name: str | None,
        properties: Mapping[str, object] | None,
        parameters: Mapping[str, object] | None,
        credentials: Mapping[str, object] | None,
    ) -> None: ...

    def delete(self, *, tenant_id: str, subscription_id: str) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class TriggerProviderOperations:
    """Use only admitted account and workspace IDs, including when reloading masked results."""

    providers: TriggerProviderCatalog
    subscriptions: _Subscriptions
    builders: _Builders
    management: _Management
    get_account: Callable[[str], _AccountLanguage | None]

    def _language(self, ctx: RequestContext) -> str | None:
        account = self.get_account(ctx.account_id)
        return account.interface_language if account is not None else None

    def list_providers(self, ctx: RequestContext) -> tuple[list[TriggerProviderApiEntity], str | None]:
        """Return installed declarations and the caller's preferred display language."""
        return self.providers.list(tenant_id=ctx.active_workspace_id), self._language(ctx)

    def _provider(self, ctx: RequestContext, provider: str) -> tuple[TriggerProviderID, TriggerProviderApiEntity]:
        try:
            provider_id = TriggerProviderID(provider)
            return provider_id, self.providers.get(tenant_id=ctx.active_workspace_id, provider_id=provider_id)
        except ValueError as error:
            raise TriggerProviderLookupError(str(error)) from error

    def describe(
        self, ctx: RequestContext, provider: str, *, can_read_subscriptions: Callable[[], bool]
    ) -> tuple[TriggerProviderApiEntity, str | None, list[TriggerProviderSubscriptionApiEntity] | None]:
        """Check optional access after provider lookup. None hides both subscriptions and creation hints."""
        provider_id, entity = self._provider(ctx, provider)
        language = self._language(ctx)
        return entity, language, self._list(ctx, provider_id) if can_read_subscriptions() else None

    def _list(self, ctx: RequestContext, provider_id: TriggerProviderID) -> list[TriggerProviderSubscriptionApiEntity]:
        try:
            return self.subscriptions.list(
                tenant_id=ctx.active_workspace_id, account_id=ctx.account_id, provider_id=provider_id
            )
        except ValueError as error:
            raise TriggerProviderLookupError(str(error)) from error

    def list_subscriptions(self, ctx: RequestContext, provider: str) -> list[TriggerProviderSubscriptionApiEntity]:
        """Verify installation even when there are no matching subscriptions."""
        provider_id, _ = self._provider(ctx, provider)
        return self._list(ctx, provider_id)

    def _find(
        self, ctx: RequestContext, provider_id: TriggerProviderID, subscription_id: str
    ) -> TriggerProviderSubscriptionApiEntity:
        for sub in self._list(ctx, provider_id):
            if sub.id == subscription_id:
                return sub
        raise TriggerSubscriptionNotFoundError()

    def get(self, ctx: RequestContext, provider: str, subscription_id: str) -> TriggerProviderSubscriptionApiEntity:
        """Resolve only subscriptions visible for this provider and caller."""
        provider_id, _ = self._provider(ctx, provider)
        return self._find(ctx, provider_id, subscription_id)

    def create(
        self,
        ctx: RequestContext,
        provider: str,
        *,
        updater: SubscriptionBuilderUpdater,
        verify_credentials: bool = False,
    ) -> TriggerProviderSubscriptionApiEntity:
        """Build a manual or API-key subscription and reload its masked representation."""
        provider_id, entity = self._provider(ctx, provider)
        api_key = updater.credentials is not None
        method = TriggerCreationMethod.APIKEY if api_key else TriggerCreationMethod.MANUAL
        if method not in entity.supported_creation_methods:
            label = "API-key" if api_key else "manual"
            raise TriggerSubscriptionInvalidError(f"Provider {provider} does not support {label} subscriptions.")
        with _subscription_mutation():
            builder = self.builders.create_trigger_subscription_builder(
                tenant_id=ctx.active_workspace_id,
                user_id=ctx.account_id,
                provider_id=provider_id,
                credential_type=CredentialType.API_KEY if api_key else CredentialType.UNAUTHORIZED,
            )
            if api_key and verify_credentials:
                self.builders.update_and_verify_builder(
                    tenant_id=ctx.active_workspace_id,
                    user_id=ctx.account_id,
                    provider_id=provider_id,
                    subscription_builder_id=builder.id,
                    subscription_builder_updater=SubscriptionBuilderUpdater(credentials=updater.credentials),
                )
            self.builders.update_and_build_builder(
                tenant_id=ctx.active_workspace_id,
                user_id=ctx.account_id,
                provider_id=provider_id,
                subscription_builder_id=builder.id,
                subscription_builder_updater=updater,
            )
        return self._find(ctx, provider_id, builder.id)

    def update(
        self,
        ctx: RequestContext,
        provider: str,
        subscription_id: str,
        *,
        name: str | None,
        properties: Mapping[str, object] | None,
        parameters: Mapping[str, object] | None,
        credentials: Mapping[str, object] | None,
    ) -> TriggerProviderSubscriptionApiEntity:
        """Validate provider ownership and preserve omitted manual properties before replacement."""
        provider_id, _ = self._provider(ctx, provider)
        sub = self._find(ctx, provider_id, subscription_id)
        if sub.credential_type == CredentialType.OAUTH2 and credentials is not None:
            raise TriggerOAuthCredentialsError()
        if properties is not None and sub.credential_type == CredentialType.UNAUTHORIZED:
            # The mutation service restores hidden fields from the locked snapshot.
            properties = {**dict.fromkeys(sub.properties, HIDDEN_VALUE), **properties}
        with _subscription_mutation():
            self.management.update(
                tenant_id=ctx.active_workspace_id,
                subscription_id=subscription_id,
                name=name,
                properties=properties,
                parameters=parameters,
                credentials=credentials,
            )
        return self._find(ctx, provider_id, subscription_id)

    def delete(self, ctx: RequestContext, provider: str, subscription_id: str) -> None:
        """Check provider visibility before detaching bindings and unregistering the webhook."""
        self.get(ctx, provider, subscription_id)
        with _subscription_mutation():
            self.management.delete(tenant_id=ctx.active_workspace_id, subscription_id=subscription_id)
