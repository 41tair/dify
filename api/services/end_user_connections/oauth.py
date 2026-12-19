"""Personal OAuth grants with one-use attempts and revision-conditional reauthorization."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from constants.end_user_connections import ConnectionCredentialType, OAuthClientSource
from services.end_user_connections.contracts import (
    ConnectionOAuthAttempt,
    ConnectionOAuthCompletion,
    ConnectionOAuthGrant,
    ConnectionOAuthStart,
    ConnectionSummary,
    ConnectionTargetInput,
    ConnectionTargetResolver,
    ResolvedOAuthClient,
    StartConnectionOAuthInput,
    StoredConnection,
)
from services.end_user_connections.entities import ConnectionMutationGuard, ConnectionOAuthClient, WebConnectionContext
from services.end_user_connections.errors import (
    ConnectionConfigurationError,
    ConnectionConflictError,
    ConnectionNotFoundError,
    ConnectionOAuthError,
    ConnectionReauthorizationRequiredError,
    ConnectionRevisionChangedError,
)
from services.end_user_connections.management import ConnectionCipher
from services.end_user_connections.policy import (
    connection_mutation_guard,
    require_creation_target,
    require_owned_connection,
    require_personal_connection_access,
)
from services.end_user_connections.revision import (
    ConnectionProviderRevisions,
    ConnectionRevisionAcceptance,
    OAuthClientContractSnapshot,
)


class ConnectionOAuthAttempts(Protocol):
    @property
    def max_age(self) -> int:
        """Return the lifetime in seconds of a stored continuation and its browser cookie."""
        ...

    def save(self, attempt: ConnectionOAuthAttempt) -> str: ...

    def consume(self, context_id: str) -> ConnectionOAuthAttempt: ...

    def callback_url(self, state: str, provider: str) -> str | None: ...


class ConnectionOAuthGateway(Protocol):
    def resolve_grant_client(
        self, tenant_id: str, provider: str, reference: ConnectionOAuthClient
    ) -> ResolvedOAuthClient: ...

    def resolve_client(self, tenant_id: str, provider: str, source: OAuthClientSource) -> ResolvedOAuthClient: ...

    def authorization_url(self, context: WebConnectionContext, provider: str, client: ResolvedOAuthClient) -> str: ...

    def exchange(
        self, context: WebConnectionContext, provider: str, client: ResolvedOAuthClient, query_string: bytes
    ) -> ConnectionOAuthGrant: ...


class ConnectionOAuthStore(Protocol):
    def find(self, context: WebConnectionContext, connection_id: str) -> StoredConnection | None: ...

    def validate_oauth_context(self, attempt: ConnectionOAuthAttempt) -> None: ...

    def save_oauth(
        self,
        attempt: ConnectionOAuthAttempt,
        *,
        encrypted_credentials: str,
        expires_at: datetime | None,
        account_label: str | None,
        revision_acceptance: ConnectionRevisionAcceptance,
    ) -> ConnectionSummary:
        """Revalidate identity, Client snapshot, graph or revision in one bounded transaction."""
        ...


class OAuthConnectionService:
    def __init__(
        self,
        *,
        allow_anonymous: Callable[[], bool],
        store: ConnectionOAuthStore,
        targets: ConnectionTargetResolver,
        gateway: ConnectionOAuthGateway,
        attempts: ConnectionOAuthAttempts,
        app_web_url: Callable[[], str],
        cipher: ConnectionCipher,
        revisions: ConnectionProviderRevisions,
    ) -> None:
        """Bind dependencies without I/O. Recheck the current Guest policy at each protected operation."""
        self._allow_anonymous = allow_anonymous
        self._store = store
        self._targets = targets
        self._gateway = gateway
        self._attempts = attempts
        self._app_web_url = app_web_url
        self._cipher = cipher
        self._revisions = revisions

    def start_oauth(
        self, context: WebConnectionContext, command: StartConnectionOAuthInput, *, callback_url: str
    ) -> ConnectionOAuthStart:
        require_personal_connection_access(context, allow_anonymous=self._allow_anonymous)
        target = self._targets.resolve(context, command)
        if target.oauth_client_source is None:
            raise ConnectionConfigurationError()
        client = self._gateway.resolve_client(context.tenant_id, target.provider, target.oauth_client_source)
        require_creation_target(
            context,
            workflow_id=target.workflow_id,
            node_id=command.node_id,
            credential_type=ConnectionCredentialType.OAUTH2,
            target=replace(target, oauth_client=client.snapshot),
        )
        return self._start(
            context,
            target.provider,
            client,
            callback_url=callback_url,
            target=ConnectionTargetInput(connection_revision=command.connection_revision, node_id=command.node_id),
            target_workflow_id=target.workflow_id,
            name=command.name,
            guard=None,
            connection_revision=command.connection_revision,
        )

    def reauthorize_oauth(
        self, context: WebConnectionContext, connection_id: str, *, callback_url: str, connection_revision: str
    ) -> ConnectionOAuthStart:
        record = self._load(context, connection_id)
        reference = record.access.oauth_client
        assert reference is not None
        self._revisions.require(
            context, record.access.provider, connection_revision, oauth_client_source=reference.source
        )
        client = self._gateway.resolve_client(context.tenant_id, record.access.provider, reference.source)
        return self._start(
            context,
            record.access.provider,
            client,
            callback_url=callback_url,
            target=None,
            target_workflow_id=None,
            name=None,
            guard=connection_mutation_guard(context, record.access),
            connection_revision=connection_revision,
        )

    def _start(
        self,
        context: WebConnectionContext,
        provider: str,
        client: ResolvedOAuthClient,
        *,
        callback_url: str,
        target: ConnectionTargetInput | None,
        target_workflow_id: str | None,
        name: str | None,
        guard: ConnectionMutationGuard | None,
        connection_revision: str,
    ) -> ConnectionOAuthStart:
        admitted = self._revisions.require(
            context, provider, connection_revision, oauth_client_source=client.snapshot.source
        )
        configuration = OAuthClientContractSnapshot(
            source=client.snapshot.source,
            configuration_id=client.snapshot.configuration_id,
            fingerprint=client.snapshot.fingerprint,
        )
        if (
            client.snapshot.plugin_unique_identifier != admitted.plugin_unique_identifier
            or configuration not in admitted.oauth_clients
        ):
            raise ConnectionRevisionChangedError()
        url = self._gateway.authorization_url(context, provider, client)
        self._revisions.require(context, provider, connection_revision, oauth_client_source=client.snapshot.source)
        try:
            parsed = urlsplit(url)
            # urlsplit validates the port only when this property is accessed.
            _ = parsed.port
        except ValueError:
            raise ConnectionOAuthError() from None
        states = parse_qs(parsed.query, keep_blank_values=True).get("state", [])
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or len(states) != 1 or not states[0]:
            raise ConnectionOAuthError()
        attempt = ConnectionOAuthAttempt(
            context=context,
            callback_url=f"{callback_url}/{provider}/callback",
            provider=provider,
            client=client.snapshot,
            state_digest=sha256(states[0].encode()).hexdigest(),
            target=target,
            target_workflow_id=target_workflow_id,
            name=name,
            guard=guard,
            connection_revision=connection_revision,
        )
        return ConnectionOAuthStart(
            authorization_url=url, context_id=self._attempts.save(attempt), context_max_age=self._attempts.max_age
        )

    def callback_url(self, state: str, provider: str) -> str | None:
        return self._attempts.callback_url(state, provider)

    def complete_oauth(self, context_id: str, *, provider: str, query_string: bytes) -> ConnectionOAuthCompletion:
        """Consume the one-use browser continuation before validating the provider and state.

        A denied, invalid or replayed callback cannot exchange a code. Reconfirm ownership and the
        current authorization contract around external I/O. Return the saved connection only after commit.
        """
        attempt = self._attempts.consume(context_id)
        if attempt.provider != provider:
            raise ConnectionOAuthError()
        context = attempt.context
        try:
            query = parse_qs(query_string.decode("utf-8"), keep_blank_values=True)
        except UnicodeError:
            raise ConnectionOAuthError() from None
        states = query.get("state", [])
        if (
            "error" in query
            or len(states) != 1
            or not compare_digest(sha256(states[0].encode()).hexdigest(), attempt.state_digest)
        ):
            raise ConnectionOAuthError()
        require_personal_connection_access(context, allow_anonymous=self._allow_anonymous)
        self._store.validate_oauth_context(attempt)
        if attempt.guard is not None:
            record = self._load(context, attempt.guard.connection_id)
            if connection_mutation_guard(context, record.access) != attempt.guard:
                raise ConnectionConflictError()
        else:
            if attempt.target is None:
                raise ConnectionOAuthError()
            target = self._targets.resolve(context, attempt.target)
            if target.provider != attempt.provider or target.oauth_client_source != attempt.client.source:
                raise ConnectionConfigurationError()
            require_creation_target(
                context,
                workflow_id=target.workflow_id,
                node_id=attempt.target.node_id,
                credential_type=ConnectionCredentialType.OAUTH2,
                target=replace(target, oauth_client=attempt.client),
            )
        revision = attempt.connection_revision
        admitted = self._revisions.require(
            context, attempt.provider, revision, oauth_client_source=attempt.client.source
        )
        client = self._gateway.resolve_client(context.tenant_id, attempt.provider, attempt.client.source)
        if client.snapshot.plugin_unique_identifier != admitted.plugin_unique_identifier:
            raise ConnectionRevisionChangedError()
        if not attempt.client.same_credentials(client.snapshot):
            raise ConnectionReauthorizationRequiredError()
        if client.snapshot != attempt.client:
            if not client.plugin_is_trusted:
                raise ConnectionRevisionChangedError()
            client = self._gateway.resolve_grant_client(context.tenant_id, attempt.provider, attempt.client)
        grant = self._gateway.exchange(context, attempt.provider, client, query_string)
        if not grant.credentials:
            raise ConnectionOAuthError()
        admitted = self._revisions.require(
            context, attempt.provider, revision, oauth_client_source=attempt.client.source
        )
        if attempt.target is not None:
            target = self._targets.resolve(context, attempt.target)
            attempt = replace(attempt, target_workflow_id=target.workflow_id)
        encrypted = self._cipher.encrypt(context.tenant_id, grant.credentials)
        connection = self._store.save_oauth(
            attempt,
            encrypted_credentials=encrypted,
            expires_at=grant.expires_at,
            account_label=grant.account_label,
            revision_acceptance=self._revisions.acceptance(context, attempt.provider, revision, admitted),
        )
        return ConnectionOAuthCompletion(connection=connection, app_web_url=self._app_web_url())

    def _load(self, context: WebConnectionContext, connection_id: str) -> StoredConnection:
        require_personal_connection_access(context, allow_anonymous=self._allow_anonymous)
        record = self._store.find(context, connection_id)
        if record is None or record.access.id != connection_id:
            raise ConnectionNotFoundError()
        require_owned_connection(context, record.access)
        if record.access.credential_type != ConnectionCredentialType.OAUTH2:
            raise ConnectionConfigurationError()
        return record
