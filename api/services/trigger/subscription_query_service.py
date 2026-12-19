"""Prepare masked console listings and decrypted runtime subscriptions after SQL reads close."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from enums.credentials import CredentialType
from models.provider_ids import TriggerProviderID
from runtime_contracts.provider_entities import BasicProviderConfig
from runtime_contracts.trigger.entities import Subscription
from services.credentials.query import CredentialQuery
from services.trigger.api_entities import TriggerProviderSubscriptionApiEntity
from services.trigger.credential_contracts import TriggerSubscriptionReadCodec

if TYPE_CHECKING:
    from services.trigger.subscription_service import TriggerSubscriptionSnapshot


@dataclass(frozen=True, slots=True)
class TriggerSubscriptionRuntime:
    """Detached, unmasked subscription data for internal event execution only."""

    id: str
    tenant_id: str
    user_id: str
    provider_id: str
    endpoint_id: str
    credential_type: CredentialType
    credentials: Mapping[str, Any] = field(repr=False)
    subscription: Subscription = field(repr=False)


class TriggerSubscriptionRuntimeReader(Protocol):
    def get_for_execution(self, *, tenant_id: str, subscription_id: str) -> TriggerSubscriptionRuntime | None: ...


class TriggerSubscriptionReader(Protocol):
    def get(self, *, tenant_id: str, subscription_id: str) -> TriggerSubscriptionSnapshot | None: ...


@dataclass(frozen=True, slots=True)
class TriggerSubscriptionSchemas:
    credentials: Mapping[CredentialType, list[BasicProviderConfig]]
    properties: list[BasicProviderConfig]


class TriggerSubscriptionSchemaQuery(Protocol):
    def get_subscription_schemas(
        self,
        *,
        tenant_id: str,
        provider_id: TriggerProviderID,
        credential_types: frozenset[CredentialType],
    ) -> TriggerSubscriptionSchemas: ...


class TriggerSubscriptionQueryService:
    """Compose visible records with plugin schemas after the read session closes.

    Credential decryption and caching remain with the shared encryption helpers.
    TODO: Remove the shared RSA key provider's scoped-session dependency when
    tenant key reads return detached values.
    """

    def __init__(
        self,
        *,
        endpoint_url: Callable[[str], str],
        codec: TriggerSubscriptionReadCodec,
        credentials: CredentialQuery,
        schemas: TriggerSubscriptionSchemaQuery,
        subscriptions: TriggerSubscriptionReader,
    ) -> None:
        self._endpoint_url = endpoint_url
        self._codec = codec
        self._credentials = credentials
        self._schemas = schemas
        self._subscriptions = subscriptions

    def get_for_execution(self, *, tenant_id: str, subscription_id: str) -> TriggerSubscriptionRuntime | None:
        """Read an exact workspace subscription; None means missing or outside that workspace.

        Runtime execution uses the stored owner, independently of console list visibility.
        The returned credentials and properties are unmasked and must not be returned by an API.
        """
        if not subscription_id:
            return None
        row = self._subscriptions.get(tenant_id=tenant_id, subscription_id=subscription_id)
        if row is None:
            return None

        provider_id = TriggerProviderID(row.provider_id)
        schemas = self._schemas.get_subscription_schemas(
            tenant_id=row.tenant_id,
            provider_id=provider_id,
            credential_types=frozenset({row.credential_type}),
        )
        credential_encrypter = self._codec.for_credentials(
            tenant_id=row.tenant_id,
            provider_id=str(provider_id),
            subscription_id=row.id,
            schema=schemas.credentials[row.credential_type],
        )
        credentials = credential_encrypter.decrypt(row.credentials)
        properties_encrypter = self._codec.for_properties(
            tenant_id=row.tenant_id,
            provider_id=str(provider_id),
            subscription_id=row.id,
            schema=schemas.properties,
        )
        return TriggerSubscriptionRuntime(
            id=row.id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            provider_id=row.provider_id,
            endpoint_id=row.endpoint_id,
            credential_type=row.credential_type,
            credentials=dict(credentials),
            subscription=Subscription(
                expires_at=row.expires_at,
                endpoint=self._endpoint_url(row.endpoint_id),
                parameters=row.parameters,
                properties=dict(properties_encrypter.decrypt(row.properties)),
            ),
        )

    def list(
        self, *, tenant_id: str, account_id: str, provider_id: TriggerProviderID
    ) -> builtins.list[TriggerProviderSubscriptionApiEntity]:
        rows = self._credentials.list_trigger_subscriptions(
            workspace_id=tenant_id,
            provider=str(provider_id),
            actor_id=account_id,
        )
        if not rows:
            return []

        schemas = self._schemas.get_subscription_schemas(
            tenant_id=tenant_id,
            provider_id=provider_id,
            credential_types=frozenset(row.credential_type for row in rows),
        )
        subscriptions: builtins.list[TriggerProviderSubscriptionApiEntity] = []
        for row in rows:
            credential_encrypter = self._codec.for_credentials(
                tenant_id=tenant_id,
                provider_id=str(provider_id),
                subscription_id=row.id,
                schema=schemas.credentials[row.credential_type],
            )
            properties_encrypter = self._codec.for_properties(
                tenant_id=tenant_id,
                provider_id=str(provider_id),
                subscription_id=row.id,
                schema=schemas.properties,
            )
            subscriptions.append(
                TriggerProviderSubscriptionApiEntity(
                    id=row.id,
                    name=row.name,
                    provider=row.provider,
                    credential_type=row.credential_type,
                    credentials=dict(
                        credential_encrypter.mask_credentials(credential_encrypter.decrypt(row.credentials))
                    ),
                    endpoint=self._endpoint_url(row.endpoint_id),
                    parameters=dict(row.parameters),
                    properties=dict(
                        properties_encrypter.mask_credentials(properties_encrypter.decrypt(row.properties))
                    ),
                    workflows_in_use=row.workflows_in_use,
                )
            )
        return subscriptions
