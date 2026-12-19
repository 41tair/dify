"""A slow connectivity check must not replace a newer scanner's status."""

from sqlalchemy.orm import Session, sessionmaker

from repositories.file.file_scan_provider_repository import FileScanProviderRepository
from services.file_scan.provider_service import ScannerConnection


def test_check_does_not_record_a_failure_for_a_replaced_connection(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    tenant_id = "11111111-1111-4111-8111-111111111111"
    providers = FileScanProviderRepository(sqlite_session_factory)
    original = ScannerConnection("Scanner", "api", {"endpoint": "https://original.example"}, "first")
    provider = providers.create(tenant_id, None, original)
    replacement = ScannerConnection("Scanner", "api", {"endpoint": "https://new.example"}, "second")
    updated = providers.save_check(tenant_id, provider.id, original, replacement=replacement, error=None)
    stale = providers.save_check(tenant_id, provider.id, original, replacement=None, error="Connection failed")

    assert updated.connection == replacement
    assert stale == updated
    assert providers.list_providers(tenant_id) == [updated]
