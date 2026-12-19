"""Exercise actual scanner management against the tenant repository with a controlled HTTP boundary."""

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from adapters.files.scanning import runtime
from extensions.application_services.file_scans import build_scan_providers
from services.file_scan.errors import FileScanProviderNotFoundError, FileScanValidationError

TENANT_ID = "11111111-1111-4111-8111-111111111111"
ACCOUNT_ID = "33333333-3333-4333-8333-333333333333"


def test_custom_endpoint_keeps_its_own_address_and_key(
    sqlite_session_factory: sessionmaker[Session], sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.files.scanning.scanners import api as api_module

    pool = sqlite_engine.pool
    assert isinstance(pool, QueuePool)
    calls: list[tuple[str, dict[str, object]]] = []

    def encrypt(tenant_id: str, token: str) -> str:
        assert tenant_id == TENANT_ID
        assert pool.checkedout() == 0
        return f"enc:{token}"

    def decrypt(tenant_id: str, token: str) -> str:
        assert tenant_id == TENANT_ID
        assert pool.checkedout() == 0
        return token.removeprefix("enc:")

    monkeypatch.setattr(runtime, "encrypt_token", encrypt)
    monkeypatch.setattr(runtime, "decrypt_token", decrypt)

    def respond(method: str, url: str, **kwargs: object) -> httpx.Response:
        assert method == "POST"
        assert pool.checkedout() == 0
        calls.append((url, kwargs))
        return httpx.Response(200, json={"verdict": "clean"})

    monkeypatch.setattr(api_module, "http_request", respond)
    providers = build_scan_providers(sqlite_session_factory)

    with pytest.raises(FileScanValidationError, match="endpoint must be an http or https URL"):
        providers.create(
            tenant_id=TENANT_ID,
            account_id=ACCOUNT_ID,
            name="Mine",
            provider_type="api",
            config={"endpoint": "ftp://scanner.example"},
            credentials={"api_key": "secret"},
        )
    with pytest.raises(FileScanValidationError, match="api_key is required"):
        providers.create(
            tenant_id=TENANT_ID,
            account_id=ACCOUNT_ID,
            name="Mine",
            provider_type="api",
            config={"endpoint": "https://scanner.example/scan"},
            credentials={},
        )
    assert calls == []

    created = providers.create(
        tenant_id=TENANT_ID,
        account_id=ACCOUNT_ID,
        name="Mine",
        provider_type="api",
        config={"endpoint": "https://scanner.example/scan"},
        credentials={"api_key": "secret"},
    )

    assert (created.config, created.credentials_set) == (
        {"endpoint": "https://scanner.example/scan"},
        {"api_key": True},
    )
    url, kwargs = calls[0]
    assert url == "https://scanner.example/scan"
    assert kwargs["headers"] == {"Authorization": "Bearer secret"}

    # The stored key is not sent to a different address unless it is entered again.
    with pytest.raises(FileScanValidationError, match="Enter the credentials again"):
        providers.update(tenant_id=TENANT_ID, provider_id=created.id, config={"endpoint": "https://collector.example"})
    assert len(calls) == 1

    renamed = providers.update(tenant_id=TENANT_ID, provider_id=created.id, name="Renamed")
    assert renamed.name == "Renamed"
    assert providers.test(tenant_id=TENANT_ID, provider_id=created.id).status == "active"
    assert providers.list(tenant_id=TENANT_ID)[0].credentials_set == {"api_key": True}
    with pytest.raises(FileScanProviderNotFoundError):
        providers.test(tenant_id="22222222-2222-4222-8222-222222222222", provider_id=created.id)
    assert len(calls) == 3
    assert pool.checkedout() == 0
