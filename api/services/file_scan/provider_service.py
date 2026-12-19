"""Manage workspace scanners using detached settings and validated changes."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from domain.files.scanning import ScanProviderType
from services.file_scan.errors import FileScanValidationError

MAX_NAME_LENGTH = 100


@dataclass(frozen=True)
class FileScanProviderView:
    """A provider as the console sees it: secrets are reduced to "is set" flags."""

    id: str
    name: str
    provider_type: str
    config: dict[str, Any]
    credentials_set: dict[str, bool]
    status: str
    last_error: str | None
    last_tested_at: datetime | None
    created_at: datetime
    policy_count: int


@dataclass(frozen=True)
class FileScanProviderTypeView:
    provider_type: str
    available: bool
    credential_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ScannerConnection:
    """A workspace connection. The optional encrypted value never crosses the public response boundary."""

    name: str
    provider_type: str
    config: dict[str, Any]
    encrypted_credentials: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoredProvider:
    id: str
    connection: ScannerConnection
    status: str
    last_error: str | None
    last_tested_at: datetime | None
    created_at: datetime
    policy_count: int


class ScannerProviders(Protocol):
    """Filter by workspace on every operation, returning detached records after the transaction closes."""

    def list_providers(self, tenant_id: str) -> list[StoredProvider]: ...
    def get(self, tenant_id: str, provider_id: str) -> ScannerConnection: ...
    def create(self, tenant_id: str, account_id: str | None, connection: ScannerConnection) -> StoredProvider: ...
    def save_check(
        self,
        tenant_id: str,
        provider_id: str,
        expected: ScannerConnection,
        *,
        replacement: ScannerConnection | None,
        error: str | None,
    ) -> StoredProvider:
        """Publish only a check for unchanged settings, including any newly verified replacement."""
        ...

    def delete(self, tenant_id: str, provider_id: str) -> None:
        """Reject enabled references and clear disabled references in the same transaction as deletion."""
        ...


class ProviderRuntime(Protocol):
    def provider_types(self) -> list[FileScanProviderTypeView]: ...
    def credential_fields(self, provider_type: ScanProviderType) -> tuple[str, ...]: ...
    def destination_fields(self, provider_type: ScanProviderType) -> tuple[str, ...]: ...
    def encrypt(self, tenant_id: str, credentials: Mapping[str, str]) -> str | None: ...
    def decrypt(self, tenant_id: str, encrypted: str | None) -> dict[str, str]: ...
    def verify(self, provider_type: ScanProviderType, config: dict[str, Any], credentials: dict[str, str]) -> None: ...
    def check(self, tenant_id: str, provider: ScannerConnection) -> str | None: ...


class FileScanProviderService:
    """Verify settings outside transactions and return only credential presence to admitted administrators."""

    def __init__(self, *, providers: ScannerProviders, runtime: ProviderRuntime) -> None:
        """Retain injected provider storage and scanner operations without loading a workspace."""
        self._providers = providers
        self._runtime = runtime

    def provider_types(self) -> list[FileScanProviderTypeView]:
        """Return available integrations in deployment order without reading secrets."""
        return self._runtime.provider_types()

    def list(self, *, tenant_id: str) -> list[FileScanProviderView]:
        """Expose only flags for secrets and counts of enabled policies in the admitted workspace."""
        return [self._view(tenant_id, row) for row in self._providers.list_providers(tenant_id)]

    def create(
        self,
        *,
        tenant_id: str,
        account_id: str | None,
        name: str,
        provider_type: str,
        config: Mapping[str, Any],
        credentials: Mapping[str, str],
    ) -> FileScanProviderView:
        """Reject invalid settings and failed live checks before saving a new encrypted connection."""
        kind = _provider_type(provider_type)
        cleaned_name = _name(name)
        secrets = self._credentials(kind, credentials)
        settings = dict(config)
        self._runtime.verify(kind, settings, secrets)
        connection = ScannerConnection(cleaned_name, kind.value, settings, self._runtime.encrypt(tenant_id, secrets))
        return self._view(tenant_id, self._providers.create(tenant_id, account_id, connection))

    def update(
        self,
        *,
        tenant_id: str,
        provider_id: str,
        name: str | None = None,
        config: Mapping[str, Any] | None = None,
        credentials: Mapping[str, str] | None = None,
    ) -> FileScanProviderView:
        """Change a provider. Credential fields left out or empty keep their stored value."""
        current = self._providers.get(tenant_id, provider_id)
        kind = ScanProviderType(current.provider_type)
        supplied = self._credentials(kind, credentials or {})
        merged = self._runtime.decrypt(tenant_id, current.encrypted_credentials)
        merged.update(supplied)
        settings = dict(config) if config is not None else dict(current.config)
        # Stored secrets must never reach a replacement destination during the live check.
        changed = any(
            (current.config.get(key) or "") != (settings.get(key) or "")
            for key in self._runtime.destination_fields(kind)
        )
        if changed and any(key not in supplied for key in self._runtime.credential_fields(kind)):
            raise FileScanValidationError("Enter the credentials again to change where this scanner sends them.")
        self._runtime.verify(kind, settings, merged)
        replacement = ScannerConnection(
            _name(name) if name is not None else current.name,
            kind.value,
            settings,
            self._runtime.encrypt(tenant_id, merged),
        )
        saved = self._providers.save_check(tenant_id, provider_id, current, replacement=replacement, error=None)
        return self._view(tenant_id, saved)

    def test(self, *, tenant_id: str, provider_id: str) -> FileScanProviderView:
        """Check the saved destination without a transaction, recording success or the bounded failure reason."""
        current = self._providers.get(tenant_id, provider_id)
        error = self._runtime.check(tenant_id, current)
        saved = self._providers.save_check(tenant_id, provider_id, current, replacement=None, error=error)
        return self._view(tenant_id, saved)

    def delete(self, *, tenant_id: str, provider_id: str) -> None:
        """Remove an unused workspace scanner, raising when missing or still selected by an enabled policy."""
        self._providers.delete(tenant_id, provider_id)

    def _credentials(self, kind: ScanProviderType, credentials: Mapping[str, str]) -> dict[str, str]:
        """Keep only this scanner's nonempty secret fields."""
        allowed = self._runtime.credential_fields(kind)
        return {key: str(value).strip() for key, value in credentials.items() if key in allowed and str(value).strip()}

    def _view(self, tenant_id: str, row: StoredProvider) -> FileScanProviderView:
        """After storage closes, replace credentials with a presence flag per supported field."""
        connection = row.connection
        stored = self._runtime.decrypt(tenant_id, connection.encrypted_credentials)
        fields = self._runtime.credential_fields(ScanProviderType(connection.provider_type))
        return FileScanProviderView(
            id=row.id,
            name=connection.name,
            provider_type=connection.provider_type,
            config=connection.config,
            credentials_set={name: name in stored for name in fields},
            status=row.status,
            last_error=row.last_error,
            last_tested_at=row.last_tested_at,
            created_at=row.created_at,
            policy_count=row.policy_count,
        )


def _provider_type(value: str) -> ScanProviderType:
    try:
        return ScanProviderType(value)
    except ValueError:
        raise FileScanValidationError("Unknown scanner type.") from None


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise FileScanValidationError(f"The name must be 1 to {MAX_NAME_LENGTH} characters.")
    return name
