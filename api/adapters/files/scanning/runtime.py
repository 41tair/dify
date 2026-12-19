"""Scanner connectivity and workspace credential encryption, always outside provider transactions."""

import json
from collections.abc import Mapping
from typing import Any, Protocol

from adapters.files.scanning.base import FileScanner, ScannerConfigError, ScannerError
from adapters.files.scanning.factory import SCANNER_CLASSES, create_scanner, scanner_class
from configs import dify_config
from core.helper.encrypter import decrypt_token, encrypt_token
from domain.files.scanning import ScanProviderType
from services.file_scan.errors import FileScanValidationError
from services.file_scan.provider_service import FileScanProviderTypeView


class StoredScanner(Protocol):
    @property
    def provider_type(self) -> str: ...
    @property
    def config(self) -> dict[str, Any]: ...
    @property
    def encrypted_credentials(self) -> str | None: ...


class ScannerRuntime:
    """Resolve the scanner catalog and run checks without acquiring a provider repository session."""

    @staticmethod
    def provider_types() -> list[FileScanProviderTypeView]:
        return [
            FileScanProviderTypeView(
                provider_type=provider_type.value,
                available=True,
                credential_fields=cls.credential_fields,
            )
            for provider_type, cls in SCANNER_CLASSES.items()
        ]

    @staticmethod
    def credential_fields(provider_type: ScanProviderType) -> tuple[str, ...]:
        """Return the allowed secret fields for a known scanner type."""
        return scanner_class(provider_type).credential_fields

    @staticmethod
    def destination_fields(provider_type: ScanProviderType) -> tuple[str, ...]:
        """Return the fields whose changes require fresh credentials."""
        return scanner_class(provider_type).destination_fields

    @staticmethod
    def encrypt(tenant_id: str, credentials: Mapping[str, str]) -> str | None:
        """Encrypt nonempty secrets using only the owning workspace's key."""
        if not credentials:
            return None
        return encrypt_token(tenant_id, json.dumps(dict(credentials)))

    @staticmethod
    def decrypt(tenant_id: str, encrypted: str | None) -> dict[str, str]:
        """Return the stored secrets or an empty set for a scanner with no credentials."""
        return _decrypt(tenant_id, encrypted)

    @staticmethod
    def check(tenant_id: str, provider: StoredScanner) -> str | None:
        """Return a bounded failure message or None after a successful live check."""
        try:
            build_scanner(tenant_id, provider).check()
        except (ScannerError, ScannerConfigError) as error:
            return str(error)[:255]
        return None

    @staticmethod
    def verify(provider_type: ScanProviderType, config: dict[str, Any], credentials: dict[str, str]) -> None:
        """Validate the settings and prove them with a real connectivity check before saving."""
        try:
            scanner_class(provider_type).validate_settings(credentials, _runtime_config(provider_type, config))
            _scanner(provider_type, config, credentials).check()
        except ScannerConfigError as error:
            raise FileScanValidationError(str(error)) from error
        except ScannerError as error:
            raise FileScanValidationError(f"The scanner check failed ({error.problem.value}): {error}") from error


def build_scanner(tenant_id: str, row: StoredScanner) -> FileScanner:
    """Instantiate the scanner for a stored provider with decrypted credentials."""
    provider_type = ScanProviderType(row.provider_type)
    return _scanner(provider_type, dict(row.config or {}), _decrypt(tenant_id, row.encrypted_credentials))


def _scanner(provider_type: ScanProviderType, config: dict[str, Any], credentials: dict[str, str]) -> FileScanner:
    return create_scanner(provider_type, credentials=credentials, config=_runtime_config(provider_type, config))


def _runtime_config(provider_type: ScanProviderType, config: dict[str, Any]) -> dict[str, Any]:
    """Add what is not stored on the provider: deployment settings."""
    runtime = dict(config)
    runtime["timeout"] = dify_config.FILE_SCAN_REQUEST_TIMEOUT_SECONDS
    return runtime


def _decrypt(tenant_id: str, encrypted: str | None) -> dict[str, str]:
    if not encrypted:
        return {}
    decoded = json.loads(decrypt_token(tenant_id, encrypted))
    return {str(key): str(value) for key, value in decoded.items()} if isinstance(decoded, dict) else {}
