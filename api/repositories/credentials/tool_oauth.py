"""Workspace and system client snapshots for tool OAuth."""

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from constants.end_user_connections import OAuthClientSource
from models.provider_ids import ToolProviderID
from models.tools import ToolOAuthSystemClient, ToolOAuthTenantClient
from repositories.end_user_connection_repository import EndUserConnectionRepository
from services.tools.oauth_clients import WorkspaceClient


class ToolOAuthClientRepository:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        """Use a short session per read or atomic configuration change."""
        self._sessions = sessions

    @staticmethod
    def _workspace(tenant_id: str, provider: ToolProviderID):
        """Scope client reads and mutations to the exact plugin, provider and tenant."""
        return select(ToolOAuthTenantClient).where(
            ToolOAuthTenantClient.tenant_id == tenant_id,
            ToolOAuthTenantClient.plugin_id == provider.plugin_id,
            ToolOAuthTenantClient.provider == provider.provider_name,
        )

    @staticmethod
    def _snapshot(row: ToolOAuthTenantClient | None) -> WorkspaceClient | None:
        """Return only detached configuration data used for stale write detection."""
        if row is None:
            return None
        return WorkspaceClient(row.id, row.enabled, row.encrypted_oauth_params)

    def workspace(self, tenant_id: str, provider: str) -> WorkspaceClient | None:
        """Return the workspace configuration, including disabled clients for editing."""
        with self._sessions() as session:
            return self._snapshot(session.scalar(self._workspace(tenant_id, ToolProviderID(provider))))

    def system(self, provider: str) -> str | None:
        """Load current encrypted system parameters after caller-side verification."""
        identity = ToolProviderID(provider)
        with self._sessions() as session:
            return session.scalar(
                select(ToolOAuthSystemClient.encrypted_oauth_params).where(
                    ToolOAuthSystemClient.plugin_id == identity.plugin_id,
                    ToolOAuthSystemClient.provider == identity.provider_name,
                )
            )

    @staticmethod
    def _disconnect(session: Session, tenant_id: str, identity: ToolProviderID, client_id: str) -> None:
        """Revoke dependent personal grants in the same transaction as the client change."""
        EndUserConnectionRepository.disconnect_oauth_client_connections(
            session,
            tenant_id=tenant_id,
            provider=str(identity),
            source=OAuthClientSource.WORKSPACE,
            configuration_id=client_id,
        )

    def delete(self, tenant_id: str, provider: str) -> None:
        """Remove the matching client and its grants, succeeding if already absent."""
        identity = ToolProviderID(provider)
        with self._sessions.begin() as session:
            row = session.scalar(self._workspace(tenant_id, identity).with_for_update())
            if row is not None:
                self._disconnect(session, tenant_id, identity, row.id)
                session.delete(row)

    def save(
        self,
        tenant_id: str,
        provider: str,
        expected: WorkspaceClient | None,
        encrypted: str | None,
        enabled: bool | None,
    ) -> None:
        """Apply prepared changes under a lock, rejecting a concurrent rotation of masked fields."""
        identity = ToolProviderID(provider)
        with self._sessions.begin() as session:
            row = session.scalar(self._workspace(tenant_id, identity).with_for_update())
            if self._snapshot(row) != expected:
                raise ValueError("OAuth client changed during update")
            if row is None:
                row = ToolOAuthTenantClient(
                    tenant_id=tenant_id, plugin_id=identity.plugin_id, provider=identity.provider_name
                )
                row.encrypted_oauth_params = "{}"
                session.add(row)
            elif encrypted is not None or (row.enabled and enabled is False):
                self._disconnect(session, tenant_id, identity, row.id)
            if encrypted is not None:
                row.encrypted_oauth_params = encrypted
            if enabled is not None:
                row.enabled = enabled
